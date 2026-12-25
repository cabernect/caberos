"""Immutable room inputs and explicit publication; never a shared workspace."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import previews
from .artifacts.service import evidence_root as artifact_evidence_root
from .artifacts.service import storage_root as artifact_storage_root
from .config import settings
from .models.agent import Agent
from .models.artifact import Artifact, ArtifactRevision
from .models.room import RoomFile, RoomInvocation, RoomMember, RoomMessage, RoomMessageFile
from .models.run import Run
from .sandbox.workspace import resolve_within

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_ROOM_FILES = 100
MAX_ROOM_BYTES = 100 * 1024 * 1024
MAX_SELECTED_FILES = 8
MAX_SELECTED_BYTES = 40 * 1024 * 1024


def storage_root() -> Path:
    return settings.db_path.parent / "room-files"


@contextmanager
def _contained_file(root: Path, relative: str, *, write: bool = False) -> Iterator[BinaryIO]:
    """Pin parent directories on POSIX; never traverse a symlink supplied by an agent."""
    parts = relative.split("/")
    if not relative or "\\" in relative or any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid relative file path")
    root = root.resolve(strict=True)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                if write:
                    try:
                        os.mkdir(part, dir_fd=directory)
                    except FileExistsError:
                        pass
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                os.close(directory)
                directory = child
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if write else os.O_RDONLY | os.O_NONBLOCK
            descriptor = os.open(parts[-1], flags | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(descriptor, "wb" if write else "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Not a regular file")
                yield stream
        finally:
            os.close(directory)
    else:
        target = resolve_within(root, relative)
        candidate = root
        for part in parts:
            candidate /= part
            if candidate.is_symlink() or getattr(candidate, "is_junction", lambda: False)():
                raise ValueError("Linked paths cannot be shared")
        if write:
            target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb" if write else "rb") as stream:
            current = resolve_within(root, relative).stat()
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or (current.st_dev, current.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                raise ValueError("File identity changed")
            yield stream


def _read(root: Path, relative: str) -> bytes:
    with _contained_file(root, relative) as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Shared file exceeds 20 MiB")
        data = stream.read(MAX_FILE_BYTES + 1)
        after = os.fstat(stream.fileno())
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Shared file exceeds 20 MiB")
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise HTTPException(status_code=409, detail="Source changed; select it again")
        return data


def stage(workspace: str, file_id: str, name: str, data: bytes) -> str:
    """Create a distinct ordinary input copy, with no source-workspace authority."""
    relative = f"attachments/shared-{file_id}-{uuid.uuid4().hex}/{name}"
    _write(Path(workspace), relative, data)
    return relative


def _write(root: Path, relative: str, data: bytes, durable: bool = False) -> None:
    with _contained_file(root, relative, write=True) as stream:
        stream.write(data)
        if durable:
            stream.flush()
            os.fsync(stream.fileno())


def _name(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    if not name or name in (".", "..") or len(name) > 255 or any(ord(c) < 32 for c in name):
        raise HTTPException(status_code=422, detail="Invalid shared filename")
    return name


def _blob_name(file: RoomFile) -> str:
    return f"{file.room_id}/{file.id}/bytes"


def read_bytes(file: RoomFile) -> bytes:
    try:
        data = _read(storage_root(), _blob_name(file))
    except (OSError, ValueError, HTTPException) as exc:
        raise HTTPException(status_code=410, detail="Shared file bytes are unavailable") from exc
    if len(data) != file.byte_size or hashlib.sha256(data).hexdigest() != file.sha256:
        raise HTTPException(status_code=410, detail="Shared file bytes failed verification")
    return data


def serialize(file: RoomFile) -> dict:
    available = False
    try:
        with _contained_file(storage_root(), _blob_name(file)) as stream:
            available = os.fstat(stream.fileno()).st_size == file.byte_size
    except (OSError, ValueError):
        pass
    return {
        "id": file.id,
        "room_id": file.room_id,
        "name": file.name,
        "mime_type": file.mime_type,
        "byte_size": file.byte_size,
        "sha256": file.sha256,
        "source_kind": file.source_kind,
        "source_agent_id": file.source_agent_id,
        "source_agent_name": file.source_agent_name,
        "source_run_id": file.source_run_id,
        "source_path": file.source_path,
        "artifact_id": file.artifact_id,
        "revision_id": file.revision_id,
        "published_by": file.published_by,
        "created_at": file.created_at,
        "available": available,
    }


async def get_file(db: AsyncSession, room_id: str, file_id: str) -> RoomFile:
    from .rooms import _get_room

    await _get_room(db, room_id)
    file = await db.get(RoomFile, file_id)
    if file is None or file.room_id != room_id:
        raise HTTPException(status_code=404, detail="Shared file not found")
    return file


async def list_files(db: AsyncSession, room_id: str) -> list[dict]:
    from .rooms import _get_room

    await _get_room(db, room_id)
    rows = await db.scalars(
        select(RoomFile)
        .where(RoomFile.room_id == room_id)
        .order_by(RoomFile.created_at, RoomFile.id)
    )
    return [serialize(file) for file in rows]


async def message_files(db: AsyncSession, message_id: str) -> list[RoomFile]:
    return list(
        (
            await db.scalars(
                select(RoomFile)
                .join(RoomMessageFile, RoomMessageFile.file_id == RoomFile.id)
                .where(RoomMessageFile.message_id == message_id)
                .order_by(RoomMessageFile.position)
            )
        ).all()
    )


async def select_files(db: AsyncSession, room_id: str, file_ids: list[str]) -> list[RoomFile]:
    file_ids = list(dict.fromkeys(file_ids))
    if len(file_ids) > MAX_SELECTED_FILES:
        raise HTTPException(status_code=413, detail="Select at most 8 shared files")
    files = [await get_file(db, room_id, file_id) for file_id in file_ids]
    if sum(file.byte_size for file in files) > MAX_SELECTED_BYTES:
        raise HTTPException(status_code=413, detail="Selected files exceed 40 MiB")
    return files


def attachments(files: list[RoomFile]) -> list:
    from .pipeline import Attachment

    return [
        Attachment(
            type="image" if file.mime_type.startswith("image/") else "file",
            mime_type=file.mime_type,
            filename=file.name,
            data=base64.b64encode(read_bytes(file)).decode("ascii"),
            base64_encoded=True,
            room_file_id=file.id,
        )
        for file in files
    ]


async def publish(
    db: AsyncSession,
    room_id: str,
    *,
    name: str,
    data: bytes,
    operator_id: str,
    invocation_id: str | None = None,
    path: str | None = None,
    artifact_id: str | None = None,
    revision_id: str | None = None,
    expected_sha256: str | None = None,
) -> dict:
    from .rooms import _now, _require_active_room, _room_lock

    async with _room_lock(room_id):
        await _require_active_room(db, room_id)
        provenance = {}
        if invocation_id:
            invocation = await db.get(RoomInvocation, invocation_id)
            if invocation is None or invocation.room_id != room_id:
                raise HTTPException(status_code=404, detail="Source invocation not found")
            member = await db.scalar(
                select(RoomMember).where(
                    RoomMember.room_id == room_id, RoomMember.agent_id == invocation.agent_id
                )
            )
            agent = await db.get(Agent, invocation.agent_id)
            run = await db.get(Run, invocation.run_id) if invocation.run_id else None
            if member is None or agent is None:
                raise HTTPException(status_code=409, detail="Source is no longer a room member")
            if (
                run is None
                or run.agent_id != invocation.agent_id
                or not run.workspace_path
                or run.status not in ("completed", "failed", "stopped", "interrupted")
            ):
                raise HTTPException(status_code=409, detail="Source run is not available")
            provenance = {
                "source_agent_id": invocation.agent_id,
                "source_agent_name": invocation.agent_name,
                "source_run_id": run.id,
            }
            try:
                if artifact_id or revision_id:
                    if path or not (artifact_id and revision_id):
                        raise HTTPException(status_code=422, detail="Select one exact revision")
                    artifact = await db.get(Artifact, artifact_id)
                    revision = await db.get(ArtifactRevision, revision_id)
                    if (
                        artifact is None
                        or revision is None
                        or revision.artifact_id != artifact.id
                        or artifact.workspace_id != invocation.agent_id
                    ):
                        raise HTTPException(status_code=404, detail="Artifact revision not found")
                    artifact_root = artifact.workspace_path or await artifact_evidence_root(
                        db, artifact
                    )
                    if (
                        not artifact_root
                        or Path(artifact_root).resolve() != Path(run.workspace_path).resolve()
                    ):
                        raise HTTPException(status_code=409, detail="Artifact workspace mismatch")
                    data = await asyncio.to_thread(
                        _read, artifact_storage_root(), revision.storage_path
                    )
                    if hashlib.sha256(data).hexdigest() != revision.content_hash:
                        raise HTTPException(
                            status_code=410, detail="Revision bytes failed verification"
                        )
                    name = artifact.current_path.split("/")[-1]
                    provenance.update(artifact_id=artifact.id, revision_id=revision.id)
                    provenance["source_run_id"] = revision.source_run_id
                else:
                    if not path or len(path) > 1024:
                        raise HTTPException(
                            status_code=422, detail="Relative output path is required"
                        )
                    data = await asyncio.to_thread(_read, Path(run.workspace_path), path)
                    name = PurePosixPath(path).name
                    provenance["source_path"] = path
            except (OSError, ValueError) as exc:
                raise HTTPException(
                    status_code=422, detail="Output is missing or not a safe file"
                ) from exc
        elif path or artifact_id or revision_id:
            raise HTTPException(status_code=422, detail="Source invocation is required")

        name = _name(name)
        mime_type = previews.media_type(name)
        if len(data) > MAX_FILE_BYTES or (
            mime_type.startswith("image/") and len(data) > MAX_IMAGE_BYTES
        ):
            raise HTTPException(status_code=413, detail="Shared file exceeds the size limit")
        sha256 = hashlib.sha256(data).hexdigest()
        if expected_sha256 and sha256 != expected_sha256:
            raise HTTPException(status_code=409, detail="Source changed; select it again")
        count, size = (
            await db.execute(
                select(
                    func.count(RoomFile.id), func.coalesce(func.sum(RoomFile.byte_size), 0)
                ).where(RoomFile.room_id == room_id)
            )
        ).one()
        if count >= MAX_ROOM_FILES or size + len(data) > MAX_ROOM_BYTES:
            raise HTTPException(status_code=413, detail="Room shared-file limit reached")
        file = RoomFile(
            id=str(uuid.uuid4()),
            room_id=room_id,
            name=name,
            mime_type=mime_type,
            byte_size=len(data),
            sha256=sha256,
            published_by=operator_id,
            created_at=datetime.now(UTC).isoformat(),
            source_kind="artifact_revision"
            if artifact_id
            else ("workspace_snapshot" if invocation_id else "upload"),
            **provenance,
        )
        storage_root().mkdir(parents=True, exist_ok=True)
        try:
            await asyncio.to_thread(_write, storage_root(), _blob_name(file), data, True)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Could not retain shared bytes") from exc

        async def _publish() -> None:
            # The whole row span re-runs on a lock retry — rollback
            # discards the pending file/message rows, and the seq is
            # re-read so a competing share can't reuse it.
            db.add(file)
            await db.flush()
            seq = (
                int(
                    await db.scalar(
                        select(func.max(RoomMessage.seq)).where(RoomMessage.room_id == room_id)
                    )
                    or 0
                )
                + 1
            )
            message = RoomMessage(
                id=str(uuid.uuid4()),
                room_id=room_id,
                seq=seq,
                kind="file_share",
                content=f"Shared file: {name}",
                recipients=[],
                created_at=_now(),
            )
            db.add(message)
            await db.flush()
            db.add(RoomMessageFile(message_id=message.id, file_id=file.id, position=0))
            await db.commit()

        from .db import retry_locked_transaction

        await retry_locked_transaction(_publish, db, "publish room file")
        return serialize(file)


async def auto_share_run_outputs(run_id: str) -> int:
    """Publish artifact revisions a completed room run produced.

    Idempotent — a revision already present as a room file (manual or
    automatic share) is skipped, so retries and reconcile passes never
    duplicate. Non-room runs, unfinished runs and archived rooms are
    ignored; per-file publish failures (limits, removed members) skip
    that file only.
    """
    from .db import async_session_factory
    from .models.room import Room

    async with async_session_factory() as db:
        invocation = await db.scalar(select(RoomInvocation).where(RoomInvocation.run_id == run_id))
        if invocation is None:
            return 0
        room = await db.get(Room, invocation.room_id)
        run = await db.get(Run, run_id)
        if room is None or room.status != "active" or run is None or run.status != "completed":
            return 0
        revisions = list(
            (
                await db.scalars(
                    select(ArtifactRevision)
                    .where(ArtifactRevision.source_run_id == run_id)
                    .order_by(ArtifactRevision.revision_number)
                )
            ).all()
        )
        latest: dict[str, ArtifactRevision] = {}
        for revision in revisions:
            latest[revision.artifact_id] = revision
        shared = 0
        for artifact_id, revision in latest.items():
            if await db.scalar(
                select(RoomFile.id).where(RoomFile.revision_id == revision.id).limit(1)
            ):
                continue
            if await db.get(Artifact, artifact_id) is None:
                continue
            try:
                await publish(
                    db,
                    room.id,
                    name="",
                    data=b"",
                    operator_id=invocation.operator_id or "room",
                    invocation_id=invocation.id,
                    artifact_id=artifact_id,
                    revision_id=revision.id,
                )
                shared += 1
            except HTTPException:
                continue
        return shared
