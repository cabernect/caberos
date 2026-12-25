"""Shared Knowledge Vault API — ingest, list, search, and delete documents,
plus the RAG index-management surface (embedding resource, generations,
retrieval profile, repair)."""

import asyncio
import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..auth import require_operator
from ..config import settings
from ..db import get_db, retry_locked_transaction
from ..knowledge.embeddings import EmbeddingUnavailable, probe_dimensions, provider_is_local
from ..knowledge.indexing import (
    RebuildInProgress,
    activate_generation,
    delete_generation,
    get_active_generation,
    get_active_profile,
    rebuild_index,
    repair_index,
)
from ..knowledge.ingest import delete_document, ingest_document, list_documents
from ..knowledge.retrieval import retrieve
from ..models.agent import Agent
from ..models.document import Document, DocumentChunk, DocumentRow, DocumentSheet
from ..models.knowledge_index import EmbeddingResource, IndexGeneration, RetrievalProfile
from ..models.model_call import ModelCall
from ..models.operator import Operator, OperatorAuditLog
from ..models.provider import Provider
from ..sandbox.workspace import WorkspaceAmbiguousError, WorkspaceManager

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])
# Large-PDF friendly while still bounding disk usage; uploads stream to disk
# so the cap doesn't sit in memory.
_MAX_UPLOAD_BYTES = 250 * 1024 * 1024
_SUPPORTED_SUFFIXES = {".md", ".markdown", ".txt", ".pdf", ".docx", ".csv", ".xlsx"}
# .xls (legacy binary) stays refused — openpyxl can't read it and an
# approximated conversion would misreport the corpus. CSV/XLSX are supported
# through the row layer in knowledge/tabular.py (W4).
_TABULAR_SUFFIXES = {".xls"}


def _check_supported(file_name: str) -> None:
    suffix = Path(file_name).suffix.lower()
    if suffix in _TABULAR_SUFFIXES:
        raise HTTPException(
            status_code=400, detail="Legacy .xls is not supported — save as .xlsx or .csv first"
        )
    if suffix not in _SUPPORTED_SUFFIXES:
        raise HTTPException(status_code=400, detail="Unsupported document format")


async def _stream_upload(file: UploadFile, target: Path) -> int:
    """Write an upload to disk in bounded chunks; 413 if it exceeds the cap."""
    total = 0
    try:
        with target.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > _MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="File exceeds the 250 MB upload limit",
                    )
                out.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    return total


class IngestRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    session_id: str | None = None


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)
    include_trace: bool = False


class EmbeddingResourceRequest(BaseModel):
    provider_id: str = Field(min_length=1)
    model_name: str = Field(min_length=1, max_length=255)
    egress_allowed: bool = False


class RetrievalProfileRequest(BaseModel):
    fusion: str = Field(default="lexical", pattern="^(lexical|hybrid)$")
    parent_tokens: int = Field(default=450, ge=50, le=4000)
    child_tokens: int = Field(default=120, ge=20, le=1000)
    child_overlap: int = Field(default=20, ge=0)
    rrf_k: int = Field(default=60, ge=1, le=1000)
    max_parents: int = Field(default=4, ge=0, le=20)
    table_row_limit: int = Field(default=150, ge=1, le=10000)


def _audit(db: AsyncSession, operator: Operator, action: str, target: str) -> None:
    db.add(
        OperatorAuditLog(
            id=str(uuid.uuid4()),
            operator_id=operator.id,
            action=action,
            target=target,
        )
    )


async def _resolve_scope(scope: str, db: AsyncSession) -> str | None:
    """Resolve a public scope to a stored agent ID."""
    if scope == "shared":
        return None
    agent = await db.scalar(select(Agent).where(Agent.id == scope))
    if agent is None:
        raise HTTPException(status_code=404, detail="Knowledge scope not found")
    return agent.id


async def _unlink_unless_owned(db: AsyncSession, target: Path, agent_id: str | None) -> None:
    """Delete a failed upload's file unless a document row already owns it.

    ``ingest_document`` commits the corpus write before the embed phase, so
    a failure after that commit leaves a persisted document whose
    ``storage_path`` is this file — deleting it would orphan the row.
    """
    persisted = await db.scalar(
        select(Document.id).where(
            Document.agent_id == agent_id,
            Document.storage_path == target.name,
        )
    )
    if not persisted:
        target.unlink(missing_ok=True)


async def _document_chunk_count(db: AsyncSession, document_id: str) -> int:
    count = await db.scalar(
        select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == document_id)
    )
    return int(count or 0)


def _remove_document_file(document) -> None:
    """Remove a Vault file without allowing storage paths to escape the Vault."""
    root = Path(settings.knowledge_root).resolve()
    scope_root = root / (
        "shared" if document.agent_id is None else Path("agents") / document.agent_id
    )
    for candidate_root in (scope_root, root):
        candidate_root = candidate_root.resolve()
        candidate = (candidate_root / document.storage_path).resolve()
        try:
            candidate.relative_to(candidate_root)
        except ValueError:
            continue
        if candidate.is_file():
            candidate.unlink()
            return


def _document_response(document, chunk_count: int | None = None) -> dict:
    response = {
        "id": document.id,
        "agent_id": document.agent_id,
        "source_path": document.source_path,
        "storage_path": document.storage_path,
        "display_name": document.display_name,
        "mime_type": document.mime_type,
        "content_hash": document.content_hash,
        "size_bytes": document.size_bytes,
        "status": document.status,
        "error": document.error,
        "indexed_at": document.indexed_at.isoformat() if document.indexed_at else None,
        "structure": json.loads(document.structure_json or "{}"),
    }
    if chunk_count is not None:
        response["chunk_count"] = chunk_count
    return response


@router.get("/documents")
async def get_documents(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """List all documents in the shared Vault."""
    documents = await list_documents(db)
    return {"documents": [_document_response(document) for document in documents]}


@router.post("/documents/upload")
async def upload(
    file: UploadFile = File(...),
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Save and index one dropped or selected file in the shared Vault."""
    filename = file.filename or ""
    file_path = Path(filename)
    if not filename or file_path.is_absolute() or file_path.name != filename:
        raise HTTPException(status_code=400, detail="File name must be a simple file name")
    _check_supported(filename)

    vault_root = (Path(settings.knowledge_root) / "shared").resolve()
    vault_root.mkdir(parents=True, exist_ok=True)
    target = vault_root / f"{uuid.uuid4().hex}{file_path.suffix.lower()}"
    await _stream_upload(file, target)
    try:
        document = await ingest_document(db, target, vault_root, filename)
        # Capture scalars BEFORE the op — a lock rollback expires ORM state
        # and would reload the pre-flush semantic_state.
        doc_id = document.id
        semantic_state = document.semantic_state

        async def _finalize() -> None:
            # ingest_document already committed the corpus write; this op
            # persists only the display-name override + semantic_state it
            # flushed. Re-fetch inside the retry since a lock rollback
            # expires ORM state.
            row = await db.get(Document, doc_id, populate_existing=True)
            if row is not None:
                row.display_name = filename
                row.semantic_state = semantic_state
            await db.commit()

        await retry_locked_transaction(_finalize, db, "finalize document ingest")
    except (ValueError, UnicodeError) as error:
        await db.rollback()
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Document could not be indexed") from error
    except Exception:
        await db.rollback()
        await _unlink_unless_owned(db, target, agent_id=None)
        raise
    return _document_response(document, await _document_chunk_count(db, document.id))


@router.get("/overview")
async def overview(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return document and chunk totals for Shared and every agent."""
    agents = (await db.execute(select(Agent).order_by(Agent.name))).scalars().all()
    rows = []
    for scope_id, name, agent_id in [
        ("shared", "Shared Knowledge", None),
        *[(a.id, a.name, a.id) for a in agents],
    ]:
        document_count = await db.scalar(
            select(func.count(Document.id)).where(Document.agent_id == agent_id)
        )
        chunk_count = await db.scalar(
            select(func.count(DocumentChunk.id)).join(Document).where(Document.agent_id == agent_id)
        )
        rows.append(
            {
                "id": scope_id,
                "name": name,
                "document_count": document_count or 0,
                "chunk_count": chunk_count or 0,
            }
        )
    return {"scopes": rows}


@router.get("/scopes/{scope}/documents")
async def get_scope_documents(
    scope: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """List documents in Shared or one agent's private scope."""
    agent_id = await _resolve_scope(scope, db)
    documents = list(
        (
            await db.execute(
                select(Document)
                .where(Document.agent_id == agent_id)
                .options(selectinload(Document.chunks))
                .order_by(Document.display_name)
            )
        )
        .scalars()
        .all()
    )
    return {
        "documents": [_document_response(document, len(document.chunks)) for document in documents]
    }


_CHUNK_PREVIEW_CHARS = 400


def _corpus_version(document: Document) -> str:
    """Marker that changes whenever the document's chunk corpus mutates —
    re-ingest/reindex bumps ``indexed_at``; chunk rows carry no timestamps."""
    stamp = document.indexed_at.isoformat() if document.indexed_at else "pending"
    return f"{document.content_hash}:{stamp}"


@router.get("/scopes/{scope}/documents/{document_id}/chunks")
async def get_document_chunks(
    scope: str,
    document_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
    parent_id: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    """Bounded, cursor-paged inspection of a document's persisted chunks.

    ``parent_id`` loads one branch lazily; absent = top level (parents and
    flat chunks). The cursor pins a corpus version — a re-ingested document
    rejects stale pages with 409 instead of mixing corpora.
    """
    agent_id = await _resolve_scope(scope, db)
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.agent_id == agent_id)
    )
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")

    version = _corpus_version(document)
    cursor_seq: int | None = None
    if cursor:
        try:
            cursor_version, raw_seq = cursor.rsplit(":", 1)
            cursor_seq = int(raw_seq)
        except ValueError:
            raise HTTPException(status_code=400, detail="Malformed cursor") from None
        if cursor_version != version:
            raise HTTPException(
                status_code=409,
                detail="Document was re-indexed — reload the inspection",
            )

    query = select(DocumentChunk).where(DocumentChunk.document_id == document_id)
    if parent_id:
        parent = await db.get(DocumentChunk, parent_id)
        if parent is None or parent.document_id != document_id:
            raise HTTPException(status_code=404, detail="Chunk parent not found")
        query = query.where(DocumentChunk.parent_id == parent_id)
    else:
        query = query.where(DocumentChunk.parent_id.is_(None))
    if cursor_seq is not None:
        query = query.where(DocumentChunk.seq > cursor_seq)

    rows = list(
        (await db.execute(query.order_by(DocumentChunk.seq).limit(limit + 1))).scalars().all()
    )
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = f"{version}:{rows[-1].seq}"

    # Children exist? One grouped count — no N+1 when rendering chevrons.
    has_children: set[str] = set()
    if rows:
        counts = await db.execute(
            select(DocumentChunk.parent_id, func.count(DocumentChunk.id))
            .where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.parent_id.in_([r.id for r in rows]),
            )
            .group_by(DocumentChunk.parent_id)
        )
        has_children = {pid for pid, _ in counts.all() if pid}

    items = []
    for row in rows:
        text = row.text or ""
        items.append(
            {
                "id": row.id,
                "kind": row.kind,
                "parent_id": row.parent_id,
                "seq": row.seq,
                "heading_path": json.loads(row.heading_path or "[]"),
                "page_number": row.page_number,
                "source_location": row.source_location,
                "block_type": row.block_type,
                "token_count": row.token_count,
                "has_children": row.id in has_children,
                "preview": text[:_CHUNK_PREVIEW_CHARS],
                "preview_truncated": len(text) > _CHUNK_PREVIEW_CHARS,
            }
        )

    return {
        "document_id": document.id,
        "corpus_version": version,
        "status": document.status,
        "chunk_count": await _document_chunk_count(db, document_id),
        "preview_chars": _CHUNK_PREVIEW_CHARS,
        "items": items,
        "next_cursor": next_cursor,
    }


async def _scoped_document(db: AsyncSession, scope: str, document_id: str) -> Document:
    agent_id = await _resolve_scope(scope, db)
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.agent_id == agent_id)
    )
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return document


@router.get("/scopes/{scope}/documents/{document_id}/sheets")
async def get_document_sheets(
    scope: str,
    document_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """List parsed sheets (headers, kinds, warnings) for a tabular document."""
    document = await _scoped_document(db, scope, document_id)
    sheets = list(
        (
            await db.execute(
                select(DocumentSheet)
                .where(DocumentSheet.document_id == document.id)
                .order_by(DocumentSheet.sheet_index)
            )
        )
        .scalars()
        .all()
    )
    return {
        "document_id": document.id,
        "corpus_version": _corpus_version(document),
        "sheets": [
            {
                "id": s.id,
                "name": s.name,
                "sheet_index": s.sheet_index,
                "row_count": s.row_count,
                "columns": json.loads(s.columns_json or "[]"),
                "warnings": json.loads(s.warnings_json or "[]"),
            }
            for s in sheets
        ],
    }


@router.get("/scopes/{scope}/documents/{document_id}/rows")
async def get_document_rows(
    scope: str,
    document_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
    sheet: str | None = None,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    """Bounded, corpus-versioned row inspection — same cursor contract as
    the chunks endpoint (stale cursor → 409)."""
    document = await _scoped_document(db, scope, document_id)
    version = _corpus_version(document)
    after_row = 0
    if cursor:
        try:
            cursor_version, raw = cursor.rsplit(":", 1)
            after_row = int(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Malformed cursor") from None
        if cursor_version != version:
            raise HTTPException(
                status_code=409,
                detail="Document was re-indexed — reload the inspection",
            )

    sheet_q = select(DocumentSheet).where(DocumentSheet.document_id == document.id)
    if sheet:
        sheet_q = sheet_q.where(DocumentSheet.name == sheet)
    sheets = list((await db.execute(sheet_q.order_by(DocumentSheet.sheet_index))).scalars())
    if not sheets:
        raise HTTPException(
            status_code=404,
            detail=f"Sheet not found: '{sheet}'" if sheet else "No sheets persisted",
        )
    if len(sheets) > 1:
        raise HTTPException(status_code=400, detail="Multiple sheets — pass 'sheet'")

    target = sheets[0]
    rows = list(
        (
            await db.execute(
                select(DocumentRow)
                .where(DocumentRow.sheet_id == target.id, DocumentRow.row_number > after_row)
                .order_by(DocumentRow.row_number)
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = f"{version}:{rows[-1].row_number}"
    return {
        "document_id": document.id,
        "corpus_version": version,
        "sheet": target.name,
        "columns": json.loads(target.columns_json or "[]"),
        "items": [
            {"row_number": r.row_number, "coord": r.coord, "cells": json.loads(r.cells_json)}
            for r in rows
        ],
        "next_cursor": next_cursor,
    }


@router.post("/scopes/{scope}/documents/{document_id}/reindex")
async def reindex_scope_document(
    scope: str,
    document_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Re-extract and index an existing document without replacing its file."""
    agent_id = await _resolve_scope(scope, db)
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.agent_id == agent_id)
    )
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    knowledge_root = Path(settings.knowledge_root).resolve()
    scope_root = (
        knowledge_root / ("shared" if agent_id is None else Path("agents") / agent_id)
    ).resolve()
    source = (scope_root / document.storage_path).resolve()
    try:
        scope_root.relative_to(knowledge_root)
        source.relative_to(scope_root)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Document storage path is invalid") from error
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Document file is missing")
    try:
        document = await ingest_document(db, source, scope_root, document.source_path, agent_id)
        doc_id = document.id
        semantic_state = document.semantic_state

        async def _finalize() -> None:
            # Persist only the flushed semantic_state — capture happened
            # before the op so a rollback can't reload a stale value.
            row = await db.get(Document, doc_id, populate_existing=True)
            if row is not None:
                row.semantic_state = semantic_state
            await db.commit()

        await retry_locked_transaction(_finalize, db, "finalize document reindex")
    except (ValueError, UnicodeError) as error:
        await db.rollback()
        raise HTTPException(status_code=400, detail="Document could not be indexed") from error
    return _document_response(document, await _document_chunk_count(db, document.id))


@router.post("/scopes/{scope}/search")
async def search_scope(
    scope: str,
    request: SearchRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Preview documents in one scope — full retrieval trace for operators."""
    agent_id = await _resolve_scope(scope, db)
    return await retrieve(
        db, request.query, request.limit, agent_id, include_trace=request.include_trace
    )


@router.post("/scopes/{scope}/documents/upload")
async def upload_scope(
    scope: str,
    file: UploadFile = File(...),
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Upload a document into Shared or one agent's private scope."""
    agent_id = await _resolve_scope(scope, db)
    filename = file.filename or ""
    file_path = Path(filename)
    if not filename or file_path.is_absolute() or file_path.name != filename:
        raise HTTPException(status_code=400, detail="File name must be a simple file name")
    _check_supported(filename)
    knowledge_root = Path(settings.knowledge_root).resolve()
    vault_root = knowledge_root / ("shared" if agent_id is None else Path("agents") / agent_id)
    vault_root = vault_root.resolve()
    try:
        vault_root.relative_to(knowledge_root)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid knowledge scope path") from error
    vault_root.mkdir(parents=True, exist_ok=True)
    vault_root_resolved = vault_root.resolve()
    storage_name = f"{uuid.uuid4().hex}{file_path.suffix.lower()}"
    target = vault_root_resolved / storage_name
    await _stream_upload(file, target)
    try:
        document = await ingest_document(db, target, vault_root_resolved, filename, agent_id)
        doc_id = document.id
        semantic_state = document.semantic_state
        keep_name = document.storage_path == storage_name

        async def _finalize() -> None:
            row = await db.get(Document, doc_id, populate_existing=True)
            if row is not None:
                if keep_name:
                    row.display_name = filename
                row.semantic_state = semantic_state
            await db.commit()

        await retry_locked_transaction(_finalize, db, "finalize scoped document ingest")
        if not keep_name:
            target.unlink(missing_ok=True)
    except (ValueError, UnicodeError) as error:
        await db.rollback()
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Document could not be indexed") from error
    except Exception:
        await db.rollback()
        await _unlink_unless_owned(db, target, agent_id)
        raise
    return _document_response(document, await _document_chunk_count(db, document.id))


@router.delete("/scopes/{scope}/documents/{document_id}", status_code=204)
async def remove_scope(
    scope: str,
    document_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a document from one scope."""
    agent_id = await _resolve_scope(scope, db)
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.agent_id == agent_id)
    )
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    _remove_document_file(document)

    async def _delete() -> None:
        # delete_document re-runs its chunk/FTS/document deletes by id —
        # idempotent inside the retry. The Vault file was already removed.
        await delete_document(db, document_id)
        await db.commit()

    await retry_locked_transaction(_delete, db, "delete scoped document")


@router.post("/from-workspace/{agent_id}")
async def ingest_workspace_file(
    agent_id: str,
    request: IngestRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Copy and index an existing agent workspace file into the shared Vault."""
    wm = WorkspaceManager()
    try:
        workspace = (await wm.resolve_api_root(db, agent_id, request.session_id)).resolve()
    except LookupError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except WorkspaceAmbiguousError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    source = Path(wm.validate_path(str(workspace), request.path))
    if not source.is_file():
        raise HTTPException(status_code=400, detail="Document does not exist")
    _check_supported(source.name)
    vault_root = Path(settings.knowledge_root).resolve()
    vault_root.mkdir(parents=True, exist_ok=True)
    target = vault_root / f"{uuid.uuid4().hex}{source.suffix.lower()}"
    await asyncio.to_thread(shutil.copyfile, source, target)
    try:
        document = await ingest_document(db, target, vault_root, request.path)
        doc_id = document.id
        semantic_state = document.semantic_state

        async def _finalize() -> None:
            row = await db.get(Document, doc_id, populate_existing=True)
            if row is not None:
                row.display_name = source.name
                row.semantic_state = semantic_state
            await db.commit()

        await retry_locked_transaction(_finalize, db, "finalize workspace ingest")
    except (ValueError, UnicodeError) as error:
        await db.rollback()
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Document could not be indexed") from error
    except Exception:
        await db.rollback()
        await _unlink_unless_owned(db, target, agent_id=None)
        raise
    return _document_response(document, await _document_chunk_count(db, document.id))


@router.post("/search")
async def search(
    request: SearchRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Search the whole Vault across all scopes — operator-only view."""
    return await retrieve(
        db,
        request.query,
        request.limit,
        None,
        include_trace=request.include_trace,
        all_scopes=True,
    )


@router.delete("/documents/{document_id}", status_code=204)
async def remove(
    document_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a document, its indexed chunks, and its stored Vault file."""
    document = await db.scalar(select(Document).where(Document.id == document_id))
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    _remove_document_file(document)

    async def _delete() -> None:
        await delete_document(db, document_id)
        await db.commit()

    await retry_locked_transaction(_delete, db, "delete document")


# ---------------------------------------------------------------------------
# Index management (RAG v2)
# ---------------------------------------------------------------------------


def _resource_response(resource: EmbeddingResource | None, provider: Provider | None) -> dict:
    if resource is None:
        return {"configured": False}
    return {
        "configured": True,
        "id": resource.id,
        "provider_id": resource.provider_id,
        "provider_name": provider.name if provider else None,
        "provider_type": provider.type if provider else None,
        "model_name": resource.model_name,
        "dimensions": resource.dimensions,
        "status": resource.status,
        "last_error": resource.last_error,
        "last_validated_at": (
            resource.last_validated_at.isoformat() if resource.last_validated_at else None
        ),
        "egress_allowed": resource.egress_allowed,
        "provider_local": provider_is_local(provider) if provider else None,
    }


_GENERATION_OPS = ("index", "ingest", "repair")


async def _generation_spend_map(db: AsyncSession) -> dict[str, dict]:
    """Cost/tokens attributed to each generation's vector set — index,
    ingest, and repair calls only; query embeds are per-search spend."""
    gen = ModelCall.detail["generation_id"].as_string()
    op = ModelCall.detail["operation"].as_string()
    rows = (
        await db.execute(
            select(
                gen,
                func.coalesce(func.sum(ModelCall.cost), 0.0),
                func.coalesce(func.sum(ModelCall.tokens_in), 0),
            )
            .where(
                ModelCall.kind == "embedding",
                gen.is_not(None),
                op.in_(_GENERATION_OPS),
            )
            .group_by(gen)
        )
    ).all()
    return {
        generation_id: {"cost": float(cost), "tokens_in": int(tokens)}
        for generation_id, cost, tokens in rows
    }


def _generation_response(generation: IndexGeneration, spend: dict | None = None) -> dict:
    response = {
        "id": generation.id,
        "revision": generation.revision,
        "status": generation.status,
        "profile_revision": generation.profile_revision,
        "embedding_model": generation.embedding_model,
        "dimensions": generation.dimensions,
        "adapter": generation.adapter,
        "stats": json.loads(generation.stats_json or "{}"),
        "error": generation.error,
        "activated_at": (generation.activated_at.isoformat() if generation.activated_at else None),
        "created_at": generation.created_at.isoformat() if generation.created_at else None,
    }
    if spend is not None:
        response["cost"] = spend["cost"]
        response["tokens_in"] = spend["tokens_in"]
    return response


@router.get("/index")
async def index_overview(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Index overview: active generation, embedding resource, profile, counts."""
    profile = await get_active_profile(db)
    active = await get_active_generation(db)
    resource = await db.scalar(
        select(EmbeddingResource).order_by(EmbeddingResource.created_at).limit(1)
    )
    provider = (
        await db.scalar(select(Provider).where(Provider.id == resource.provider_id))
        if resource
        else None
    )
    pending = await db.scalar(
        select(func.count(Document.id)).where(Document.semantic_state == "pending")
    )
    building = await db.scalar(
        select(IndexGeneration).where(IndexGeneration.status == "building").limit(1)
    )
    spend_map = await _generation_spend_map(db)
    spend_totals = (
        await db.execute(
            select(
                func.count(ModelCall.id),
                func.coalesce(func.sum(ModelCall.tokens_in), 0),
                func.coalesce(func.sum(ModelCall.cost), 0.0),
            ).where(ModelCall.kind == "embedding")
        )
    ).one()
    return {
        "profile": {
            "id": profile.id,
            "revision": profile.revision,
            "config": json.loads(profile.config_json or "{}"),
        },
        "embedding_resource": _resource_response(resource, provider),
        "active_generation": (
            _generation_response(active, spend_map.get(active.id)) if active else None
        ),
        "building_generation": (
            _generation_response(building, spend_map.get(building.id)) if building else None
        ),
        "documents": {
            "pending": pending or 0,
        },
        "embedding_spend": {
            "calls": spend_totals[0],
            "tokens_in": int(spend_totals[1]),
            "cost": float(spend_totals[2]),
        },
    }


@router.put("/embedding-resource")
async def put_embedding_resource(
    request: EmbeddingResourceRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Configure the embedding resource. Remote providers stay `unvalidated`
    until the operator explicitly enables egress — vault text leaving the
    machine is an audited, opt-in decision."""
    provider = await db.scalar(select(Provider).where(Provider.id == request.provider_id))
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    remote = not provider_is_local(provider)

    async def _save() -> EmbeddingResource:
        # Re-read inside the retry — a lock rollback expires ORM state and
        # discards the staged resource write + audit row.
        row = await db.scalar(
            select(EmbeddingResource).order_by(EmbeddingResource.created_at).limit(1)
        )
        if row is None:
            row = EmbeddingResource(provider_id=request.provider_id, model_name="")
            db.add(row)
        row.provider_id = request.provider_id
        row.model_name = request.model_name
        row.status = "unvalidated"
        row.dimensions = None
        row.last_error = None
        if remote and request.egress_allowed and not row.egress_allowed:
            _audit(db, operator, "knowledge.embedding_egress_enabled", row.provider_id)
        row.egress_allowed = request.egress_allowed or not remote
        await db.commit()
        return row

    resource = await retry_locked_transaction(_save, db, "put embedding resource")
    return _resource_response(resource, provider)


@router.post("/embedding-resource/validate")
async def validate_embedding_resource(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Bounded probe embedding — learns dimensions, refuses remote egress
    without explicit opt-in."""
    resource = await db.scalar(
        select(EmbeddingResource).order_by(EmbeddingResource.created_at).limit(1)
    )
    if resource is None:
        raise HTTPException(status_code=404, detail="No embedding resource configured")
    provider = await db.scalar(select(Provider).where(Provider.id == resource.provider_id))
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    if not provider_is_local(provider) and not resource.egress_allowed:
        raise HTTPException(
            status_code=403,
            detail="Remote embedding requires egress_allowed — vault text would leave this machine",
        )
    resource_id = resource.id
    try:
        dimensions = await probe_dimensions(db, resource)
        outcome = ("ready", dimensions, None, datetime.now(UTC))
    except EmbeddingUnavailable as error:
        outcome = ("error", None, str(error), None)

    async def _save() -> None:
        # The provider probe already returned — this op is DB-only. Capture
        # happened outside so a lock rollback can't lose the probe result.
        row = await db.get(EmbeddingResource, resource_id, populate_existing=True)
        if row is not None:
            status, dims, err, validated_at = outcome
            row.dimensions = dims
            row.status = status
            row.last_error = err
            if validated_at is not None:
                row.last_validated_at = validated_at
        await db.commit()

    await retry_locked_transaction(_save, db, "validate embedding resource")
    response = _resource_response(resource, provider)
    if resource.status == "ready":
        profile = await get_active_profile(db)
        if json.loads(profile.config_json or "{}").get("fusion") == "lexical":
            response["hint"] = (
                "embedding resource ready — set retrieval profile fusion='hybrid' "
                "and rebuild the index to enable semantic retrieval"
            )
    return response


@router.post("/index/rebuild")
async def rebuild(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Synchronous re-embed of the canonical chunk set into a new generation,
    then atomic activation."""
    try:
        generation = await rebuild_index(db)
    except RebuildInProgress:
        raise HTTPException(status_code=409, detail="An index rebuild is already running")

    async def _audit_commit() -> None:
        # rebuild_index committed its own generations internally — this op
        # persists only the audit row.
        _audit(db, operator, "knowledge.index_rebuild", generation.id)
        await db.commit()

    await retry_locked_transaction(_audit_commit, db, "index rebuild audit")
    spend_map = await _generation_spend_map(db)
    return _generation_response(generation, spend_map.get(generation.id))


@router.post("/index/repair")
async def repair(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Targeted sweep: embed only the chunks missing vectors in the active
    generation. Rebuild is for wrong indexes; repair is for incomplete ones."""
    report = await repair_index(db)
    # Bare commit — repair_index leaves flushed-but-uncommitted embed tail
    # rows + semantic-state updates that can't be replayed inside a retry
    # (re-running would re-issue paid embedding calls). Same rationale as
    # the embed commits in indexing.py.
    _audit(db, operator, "knowledge.index_repair", "active")
    await db.commit()
    return report


@router.get("/index/generations")
async def list_generations(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """All generations, newest first — superseded ones persist for rollback."""
    rows = (
        (await db.execute(select(IndexGeneration).order_by(IndexGeneration.revision.desc())))
        .scalars()
        .all()
    )
    spend_map = await _generation_spend_map(db)
    return {"generations": [_generation_response(row, spend_map.get(row.id)) for row in rows]}


@router.post("/index/generations/{generation_id}/activate")
async def activate(
    generation_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Rollback: sweep the revived generation's gaps, then atomically activate."""
    try:
        generation = await activate_generation(db, generation_id)
    except RebuildInProgress:
        raise HTTPException(status_code=409, detail="An index rebuild is still running")
    except ValueError:
        raise HTTPException(status_code=404, detail="Generation not found")

    # Bare commit — activate_generation leaves flushed-but-uncommitted embed
    # tail rows, stats_json and the _activate flip that can't be replayed
    # inside a retry (re-running would re-issue paid embedding calls). Same
    # rationale as the embed commits in indexing.py.
    _audit(db, operator, "knowledge.generation_activated", generation.id)
    await db.commit()
    spend_map = await _generation_spend_map(db)
    response = _generation_response(generation, spend_map.get(generation.id))
    pending = await db.scalar(
        select(func.count(Document.id)).where(Document.semantic_state == "pending")
    )
    if pending:
        response["degraded"] = f"{pending} documents pending semantic coverage"
    return response


@router.delete("/index/generations/{generation_id}", status_code=204)
async def remove_generation(
    generation_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a superseded/failed generation and its vectors."""

    async def _delete() -> bool:
        # delete_generation re-runs its embedding-row delete + generation
        # delete by id — idempotent inside the retry.
        deleted = await delete_generation(db, generation_id)
        await db.commit()
        return deleted

    deleted = await retry_locked_transaction(_delete, db, "delete index generation")
    if not deleted:
        raise HTTPException(status_code=404, detail="Generation not found or still active")


@router.get("/retrieval-profile")
async def get_profile(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    profile = await get_active_profile(db)
    return {
        "id": profile.id,
        "name": profile.name,
        "revision": profile.revision,
        "config": json.loads(profile.config_json or "{}"),
    }


@router.put("/retrieval-profile")
async def put_profile(
    request: RetrievalProfileRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Update retrieval tuning — bumps revision; generations snapshot it."""
    config = request.model_dump()
    if config["child_overlap"] >= config["child_tokens"]:
        raise HTTPException(
            status_code=400, detail="child_overlap must be smaller than child_tokens"
        )

    async def _save() -> RetrievalProfile:
        # Re-fetch inside the retry — a lock rollback expires ORM state and
        # discards the revision bump + audit row.
        row = await get_active_profile(db)
        row.config_json = json.dumps(config)
        row.revision += 1
        _audit(db, operator, "knowledge.retrieval_profile_updated", row.id)
        await db.commit()
        return row

    profile = await retry_locked_transaction(_save, db, "update retrieval profile")
    return {"id": profile.id, "revision": profile.revision, "config": config}
