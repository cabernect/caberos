"""Agent room API routes (v0.2.6 W1)."""

import asyncio
import hashlib
import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .. import previews, room_files
from .. import rooms as room_service
from ..auth import require_operator
from ..db import get_db
from ..models.operator import Operator

router = APIRouter(prefix="/api/rooms", tags=["rooms"])


class CreateRoomRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class UpdateRoomRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)


class AddMemberRequest(BaseModel):
    agent_id: str = Field(min_length=1, max_length=36)


class PostRoomMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=12000)
    recipient_ids: list[str] = Field(default_factory=list, max_length=12)
    reply_to_message_id: str | None = None
    client_message_id: str | None = Field(default=None, max_length=128)
    file_ids: list[str] = Field(default_factory=list, max_length=8)


class ShareOutputRequest(BaseModel):
    invocation_id: str = Field(min_length=1, max_length=36)
    path: str | None = Field(default=None, max_length=1024)
    artifact_id: str | None = Field(default=None, max_length=36)
    revision_id: str | None = Field(default=None, max_length=36)
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class RetryRoomInvocationRequest(BaseModel):
    client_message_id: str | None = Field(default=None, max_length=128)


@router.get("")
async def list_rooms(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await room_service.list_rooms(db)


@router.post("")
async def create_room(
    body: CreateRoomRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.create_room(db, body.name)


@router.get("/{room_id}")
async def get_room(
    room_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.get_room(db, room_id)


@router.patch("/{room_id}")
async def update_room(
    room_id: str,
    body: UpdateRoomRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.update_room(db, room_id, body.name, body.description)


@router.post("/{room_id}/archive")
async def archive_room(
    room_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.archive_room(db, room_id)


@router.post("/{room_id}/members")
async def add_member(
    room_id: str,
    body: AddMemberRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.add_member(db, room_id, body.agent_id)


@router.delete("/{room_id}/members/{agent_id}")
async def remove_member(
    room_id: str,
    agent_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.remove_member(db, room_id, agent_id)


@router.get("/{room_id}/messages")
async def list_room_messages(
    room_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    before_id: str | None = None,
    run_id: str | None = None,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.list_messages(
        db, room_id, limit=limit, before_id=before_id, run_id=run_id
    )


@router.post("/{room_id}/messages")
async def post_room_message(
    room_id: str,
    body: PostRoomMessageRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.post_message(
        db,
        room_id,
        content=body.content,
        recipient_ids=body.recipient_ids,
        reply_to_message_id=body.reply_to_message_id,
        client_message_id=body.client_message_id,
        operator_id=operator.id,
        file_ids=body.file_ids,
    )


@router.put("/{room_id}/avatar")
async def upload_room_avatar(
    room_id: str,
    request: Request,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    data = await request.body()
    return await room_service.set_room_avatar(db, room_id, data)


@router.delete("/{room_id}/avatar")
async def delete_room_avatar(
    room_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.delete_room_avatar(db, room_id)


@router.get("/{room_id}/avatar")
async def get_room_avatar(
    room_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from fastapi.responses import FileResponse

    path, mime = await room_service.get_room_avatar(db, room_id)
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, max-age=60"})


@router.get("/{room_id}/files")
async def list_room_files(
    room_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await room_files.list_files(db, room_id)


@router.post("/{room_id}/files/upload")
async def upload_room_file(
    room_id: str,
    request: Request,
    filename: str = Query(min_length=1, max_length=255),
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await room_service._require_active_room(db, room_id)
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > room_files.MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Shared file exceeds 20 MiB")
        chunks.append(chunk)
    return await room_files.publish(
        db,
        room_id,
        name=filename,
        data=b"".join(chunks),
        operator_id=operator.id,
    )


@router.post("/{room_id}/files/from-output")
async def share_room_output(
    room_id: str,
    body: ShareOutputRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_files.publish(
        db,
        room_id,
        name="",
        data=b"",
        operator_id=operator.id,
        **body.model_dump(),
    )


@router.get("/{room_id}/files/{file_id}/preview")
async def preview_room_file(
    room_id: str,
    file_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    file = await room_files.get_file(db, room_id, file_id)
    data = await asyncio.to_thread(room_files.read_bytes, file)
    payload = await asyncio.to_thread(previews.preview_bytes, data, file.name)
    payload["path"] = file.name
    # Frozen room bytes — the hash lets the panel offer revision-bound
    # exports (deck → pptx/pdf) against exactly what is displayed.
    payload["source"] = {
        "kind": "room_file",
        "artifact_id": file.artifact_id,
        "revision_id": file.revision_id,
        "sha256": file.sha256,
    }
    return payload


@router.get("/{room_id}/files/{file_id}/raw")
async def download_room_file(
    room_id: str,
    file_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> Response:
    file = await room_files.get_file(db, room_id, file_id)
    data = await asyncio.to_thread(room_files.read_bytes, file)
    return Response(
        data,
        media_type=file.mime_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{room_id}/files/{file_id}/pdf-page/{page}")
async def room_file_pdf_page(
    room_id: str,
    file_id: str,
    page: int,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> Response:
    file = await room_files.get_file(db, room_id, file_id)
    if not file.name.lower().endswith(".pdf"):
        raise HTTPException(status_code=422, detail="Not a PDF")
    data = await asyncio.to_thread(room_files.read_bytes, file)
    try:
        png = await asyncio.to_thread(previews.render_pdf_page, data, page)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="PDF page unavailable") from exc
    return Response(png, media_type="image/png")


async def _room_deck_snapshot(
    db: AsyncSession,
    room_id: str,
    file_id: str,
    expected_sha256: str,
):
    """Resolve a shared .deck.json's frozen bytes into an export spec."""
    from ..artifacts.deck_spec import normalize

    file = await room_files.get_file(db, room_id, file_id)
    data = await asyncio.to_thread(room_files.read_bytes, file)
    sha = hashlib.sha256(data).hexdigest()
    if sha != expected_sha256:
        raise HTTPException(409, "File changed; refresh the preview before exporting")
    if not file.name.lower().endswith(".deck.json"):
        raise HTTPException(400, "Not a presentation source")
    try:
        raw = json.loads(data)
        spec = {**normalize(raw), "assets": raw.get("assets", [])}
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    stem = file.name[: -len(".deck.json")]
    return spec, sha, file.revision_id, stem


@router.get("/{room_id}/files/{file_id}/deck-export-plan")
async def room_deck_export_plan(
    room_id: str,
    file_id: str,
    expected_sha256: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from ..artifacts import deck_exports

    spec, sha, _, _ = await _room_deck_snapshot(db, room_id, file_id, expected_sha256)
    try:
        return await asyncio.to_thread(deck_exports.plan, spec, sha)
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/{room_id}/files/{file_id}/deck-export.pdf")
async def room_deck_export_pdf(
    room_id: str,
    file_id: str,
    expected_sha256: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from ..artifacts import deck_exports

    spec, sha, revision_id, stem = await _room_deck_snapshot(db, room_id, file_id, expected_sha256)
    try:
        content = await deck_exports.pdf(spec, source_sha256=sha, revision_id=revision_id)
    except (ValueError, OSError, TimeoutError) as exc:
        raise HTTPException(422, str(exc) or "Presentation rendering timed out") from exc
    return Response(
        content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(stem + '.pdf', safe='')}",
            "Cache-Control": "no-store",
            "X-Source-SHA256": sha,
            "X-Export-Mode": "react-fixed-pages",
        },
    )


@router.get("/{room_id}/files/{file_id}/deck-export.pptx")
async def room_deck_export_pptx(
    room_id: str,
    file_id: str,
    expected_sha256: str,
    allow_fallback: bool = False,
    expected_plan: str | None = None,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from ..artifacts import deck_exports

    spec, sha, revision_id, stem = await _room_deck_snapshot(db, room_id, file_id, expected_sha256)
    try:
        content, assessment = await deck_exports.pptx(
            spec,
            source_sha256=sha,
            revision_id=revision_id,
            allow_fallback=allow_fallback,
            expected_plan=expected_plan,
        )
    except (ValueError, OSError, TimeoutError) as exc:
        raise HTTPException(422, str(exc)) from exc
    filename = f"{stem}.pptx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "Cache-Control": "no-store",
            "X-Source-SHA256": sha,
            "X-Export-Mode": "native-with-image-fallbacks"
            if assessment["image_fallbacks"]
            else "native-objects",
        },
    )


@router.get("/{room_id}/messages/{message_id}")
async def get_room_message(
    room_id: str,
    message_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.get_message(db, room_id, message_id)


@router.post("/{room_id}/invocations/{invocation_id}/retry")
async def retry_room_invocation(
    room_id: str,
    invocation_id: str,
    body: RetryRoomInvocationRequest | None = None,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await room_service.retry_invocation(
        db,
        room_id,
        invocation_id,
        operator_id=operator.id,
        client_message_id=body.client_message_id if body else None,
    )
