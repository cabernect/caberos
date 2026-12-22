"""Room lifecycle, membership, notes, and addressed dispatch (W1)."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import room_files
from .agent_service import get_active_config
from .config import settings
from .db import retry_locked_transaction
from .models.agent import Agent
from .models.room import Room, RoomInvocation, RoomMember, RoomMessage, RoomMessageFile
from .models.run import Message, Run
from .services.observability_spend import run_spend

TERMINAL_RUN_STATUSES = {"completed", "failed", "stopped", "interrupted"}
ACTIVE_RUN_STATUSES = {"pending", "running", "awaiting_approval"}
ROOM_CHANNEL = "room"
MAX_ROOM_MEMBERS = 12
MAX_ROOM_MESSAGE_CHARS = 12000
ROOM_CONTEXT_MESSAGE_LIMIT = 30
ROOM_CONTEXT_CHAR_BUDGET = 12000
ROOM_CONTEXT_ITEM_CHARS = 2000
# Leading "/name" in room message content force-loads that skill into each
# addressed run — same contract as the chat composer's slash command. The
# prefix stays in the stored content so retries re-derive it verbatim.
ROOM_SKILL_RE = re.compile(r"^/([a-z0-9-]+)(?=\s|$)")

# Serializes admission and membership/archive mutations per room so a
# pending invocation is visible before a competing request is admitted.
_room_locks: dict[str, asyncio.Lock] = {}


def _room_lock(room_id: str) -> asyncio.Lock:
    lock = _room_locks.get(room_id)
    if lock is None:
        lock = asyncio.Lock()
        _room_locks[room_id] = lock
    return lock


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


async def _get_room(db: AsyncSession, room_id: str) -> Room:
    room = await db.get(Room, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return room


async def _require_active_room(db: AsyncSession, room_id: str) -> Room:
    room = await _get_room(db, room_id)
    if room.status != "active":
        raise HTTPException(status_code=409, detail="Room is archived")
    return room


async def _agent_label(db: AsyncSession, agent_id: str) -> str:
    agent = await db.get(Agent, agent_id)
    config = await get_active_config(db, agent_id)
    return config.name if config and config.name else agent.name if agent else agent_id


async def _members(db: AsyncSession, room_id: str) -> list[RoomMember]:
    result = await db.execute(
        select(RoomMember).where(RoomMember.room_id == room_id).order_by(RoomMember.added_at)
    )
    return list(result.scalars().all())


async def _member_map(db: AsyncSession, room_id: str) -> dict[str, RoomMember]:
    return {m.agent_id: m for m in await _members(db, room_id)}


async def _active_invocations(db: AsyncSession, room_id: str) -> dict[str, RoomInvocation]:
    result = await db.execute(
        select(RoomInvocation, Run.status)
        .join(Run, Run.id == RoomInvocation.run_id, isouter=True)
        .where(RoomInvocation.room_id == room_id)
    )
    active: dict[str, RoomInvocation] = {}
    for invocation, run_status in result.all():
        if run_status is not None:
            is_active = run_status in ACTIVE_RUN_STATUSES
        else:
            is_active = invocation.status in ACTIVE_RUN_STATUSES
        if is_active:
            active[invocation.agent_id] = invocation
    return active


async def _has_active_work(db: AsyncSession, room_id: str) -> bool:
    return bool(await _active_invocations(db, room_id))


async def reconcile_invocations(db: AsyncSession) -> int:
    """Sync stale active invocations with authoritative Run rows at startup."""
    result = await db.execute(
        select(RoomInvocation, Run)
        .join(Run, Run.id == RoomInvocation.run_id, isouter=True)
        .where(RoomInvocation.status.in_(list(ACTIVE_RUN_STATUSES)))
    )
    now = _now()
    changed = 0
    for invocation, run in result.all():
        if run is not None and run.status in ACTIVE_RUN_STATUSES:
            continue
        if run is not None and run.status in TERMINAL_RUN_STATUSES:
            invocation.status = run.status
            invocation.completed_at = _iso(run.completed_at) or now
            invocation.error = run.error
            if run.status == "completed":
                # Crash window: the run finished but its room outputs were
                # never published — auto-share is idempotent.
                asyncio.create_task(room_files.auto_share_run_outputs(run.id))
        else:
            invocation.status = "interrupted"
            invocation.completed_at = now
            if not invocation.error:
                invocation.error = "Gateway restarted — run was interrupted"
        changed += 1
    return changed


async def _serialize_room(db: AsyncSession, room: Room) -> dict[str, Any]:
    members = await _members(db, room.id)
    active = await _active_invocations(db, room.id)
    return {
        "id": room.id,
        "name": room.name,
        "description": room.description or "",
        "status": room.status,
        "created_at": _iso(room.created_at),
        "updated_at": _iso(room.updated_at),
        "archived_at": room.archived_at,
        "members": [
            {
                "id": m.id,
                "agent_id": m.agent_id,
                "agent_name": m.agent_name,
                "added_at": m.added_at,
                "active": m.agent_id in active,
            }
            for m in members
        ],
        "member_count": len(members),
        "has_avatar": bool(room.avatar_path),
    }


async def list_rooms(db: AsyncSession) -> list[dict[str, Any]]:
    rooms = list((await db.execute(select(Room).order_by(Room.updated_at.desc()))).scalars())
    return [await _serialize_room(db, room) for room in rooms]


async def get_room(db: AsyncSession, room_id: str) -> dict[str, Any]:
    room = await _get_room(db, room_id)
    payload = await _serialize_room(db, room)
    active = await _active_invocations(db, room_id)
    payload["active_invocations"] = [
        await _serialize_invocation(db, invocation)
        for invocation in sorted(active.values(), key=lambda item: item.created_at or "")
    ]
    message_ids = {invocation.room_message_id for invocation in active.values()}
    if message_ids:
        rows = list(
            (
                await db.execute(
                    select(RoomMessage)
                    .where(RoomMessage.id.in_(message_ids))
                    .order_by(RoomMessage.seq)
                )
            )
            .scalars()
            .all()
        )
        payload["active_messages"] = [await _serialize_message(db, row) for row in rows]
    return payload


async def create_room(db: AsyncSession, name: str) -> dict[str, Any]:
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Room name is required")

    async def _create() -> dict[str, Any]:
        room = Room(id=str(uuid.uuid4()), name=name[:255], status="active")
        db.add(room)
        await db.commit()
        return await _serialize_room(db, room)

    return await retry_locked_transaction(_create, db, "create room")


async def update_room(
    db: AsyncSession,
    room_id: str,
    name: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    async with _room_lock(room_id):

        async def _update() -> dict[str, Any]:
            # Re-run checks + re-fetch inside the retried op — a lock
            # rollback expires ORM state and discards staged writes.
            room = await _require_active_room(db, room_id)
            if await _has_active_work(db, room_id):
                raise HTTPException(status_code=409, detail="Room has active agent work")
            new_name = name.strip() if name is not None else None
            if name is None and description is None:
                raise HTTPException(status_code=422, detail="Provide a room name or description")
            if new_name is not None:
                if not new_name or len(new_name) > 255:
                    raise HTTPException(
                        status_code=422, detail="Room name must be 1-255 characters"
                    )
            if description is not None and len(description) > 2000:
                raise HTTPException(
                    status_code=422, detail="Room description exceeds 2000 characters"
                )
            if new_name is not None:
                room.name = new_name
            if description is not None:
                room.description = description.strip()
            await db.commit()
            return await _serialize_room(db, room)

        return await retry_locked_transaction(_update, db, "update room")


AVATAR_MAX_BYTES = 5 * 1024 * 1024
_AVATAR_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}


def _avatar_root() -> Path:
    return settings.db_path.parent / "room-avatars"


def _detect_avatar(data: bytes) -> str | None:
    """Return the file extension for a supported image, else None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def _avatar_file(room: Room) -> Path | None:
    if not room.avatar_path:
        return None
    root = _avatar_root().resolve()
    path = (root / room.avatar_path).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path


async def set_room_avatar(db: AsyncSession, room_id: str, data: bytes) -> dict[str, Any]:
    room = await _get_room(db, room_id)
    if len(data) > AVATAR_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Avatar exceeds 5 MiB")
    ext = _detect_avatar(data)
    if ext is None:
        raise HTTPException(status_code=422, detail="Avatar must be a PNG, JPEG, WebP or GIF image")
    old = _avatar_file(room)
    filename = f"{room.id}.{ext}"
    root = _avatar_root()
    root.mkdir(parents=True, exist_ok=True)
    target = root / filename
    await asyncio.to_thread(target.write_bytes, data)
    if old is not None and old != target:
        await asyncio.to_thread(old.unlink, missing_ok=True)

    async def _set() -> dict[str, Any]:
        # Re-fetch inside the retried op — a lock rollback expires ORM state.
        fresh = await db.get(Room, room_id, populate_existing=True)
        if fresh is None:
            raise HTTPException(status_code=404, detail="Room not found")
        fresh.avatar_path = filename
        fresh.updated_at = datetime.now(UTC)
        await db.commit()
        return await _serialize_room(db, fresh)

    return await retry_locked_transaction(_set, db, "set room avatar")


async def delete_room_avatar(db: AsyncSession, room_id: str) -> dict[str, Any]:
    room = await _get_room(db, room_id)
    old = _avatar_file(room)
    if old is not None:
        await asyncio.to_thread(old.unlink, missing_ok=True)

    async def _clear() -> dict[str, Any]:
        fresh = await db.get(Room, room_id, populate_existing=True)
        if fresh is None:
            raise HTTPException(status_code=404, detail="Room not found")
        fresh.avatar_path = None
        await db.commit()
        return await _serialize_room(db, fresh)

    return await retry_locked_transaction(_clear, db, "delete room avatar")


async def get_room_avatar(db: AsyncSession, room_id: str) -> tuple[Path, str]:
    room = await _get_room(db, room_id)
    path = _avatar_file(room)
    if path is None:
        raise HTTPException(status_code=404, detail="Room has no avatar")
    ext = path.suffix.lstrip(".")
    return path, _AVATAR_MIME.get(ext, "application/octet-stream")


async def archive_room(db: AsyncSession, room_id: str) -> dict[str, Any]:
    async with _room_lock(room_id):

        async def _archive() -> dict[str, Any]:
            room = await _get_room(db, room_id)
            if room.status == "archived":
                return await _serialize_room(db, room)
            if await _has_active_work(db, room_id):
                raise HTTPException(status_code=409, detail="Room has active agent work")
            room.status = "archived"
            room.archived_at = _now()
            await db.commit()
            return await _serialize_room(db, room)

        return await retry_locked_transaction(_archive, db, "archive room")


async def add_member(db: AsyncSession, room_id: str, agent_id: str) -> dict[str, Any]:
    async with _room_lock(room_id):

        async def _add() -> dict[str, Any]:
            room = await _require_active_room(db, room_id)
            if await _has_active_work(db, room_id):
                raise HTTPException(status_code=409, detail="Room has active agent work")
            agent = await db.get(Agent, agent_id)
            if agent is None:
                raise HTTPException(status_code=404, detail="Agent not found")
            if not agent.enabled:
                raise HTTPException(status_code=409, detail="Agent is disabled")
            members = await _members(db, room_id)
            if any(m.agent_id == agent_id for m in members):
                raise HTTPException(status_code=409, detail="Agent is already a room member")
            if len(members) >= MAX_ROOM_MEMBERS:
                raise HTTPException(
                    status_code=422, detail=f"Rooms support at most {MAX_ROOM_MEMBERS} members"
                )
            db.add(
                RoomMember(
                    id=str(uuid.uuid4()),
                    room_id=room.id,
                    agent_id=agent_id,
                    agent_name=await _agent_label(db, agent_id),
                    added_at=_now(),
                )
            )
            await db.commit()
            return await _serialize_room(db, room)

        return await retry_locked_transaction(_add, db, "add room member")


async def remove_member(db: AsyncSession, room_id: str, agent_id: str) -> dict[str, Any]:
    async with _room_lock(room_id):

        async def _remove() -> dict[str, Any]:
            room = await _require_active_room(db, room_id)
            member = (await _member_map(db, room_id)).get(agent_id)
            if member is None:
                raise HTTPException(status_code=404, detail="Room member not found")
            if await _has_active_work(db, room_id):
                raise HTTPException(status_code=409, detail="Room has active agent work")
            await db.delete(member)
            await db.commit()
            return await _serialize_room(db, room)

        return await retry_locked_transaction(_remove, db, "remove room member")


async def _validate_recipients(
    db: AsyncSession, room: Room, recipient_ids: list[str]
) -> list[dict[str, str]]:
    members = await _member_map(db, room.id)
    seen: set[str] = set()
    recipients: list[dict[str, str]] = []
    for agent_id in recipient_ids:
        if agent_id in seen:
            continue
        seen.add(agent_id)
        member = members.get(agent_id)
        if member is None:
            raise HTTPException(status_code=422, detail=f"Agent {agent_id} is not a room member")
        agent = await db.get(Agent, agent_id)
        if agent is None or not agent.enabled:
            raise HTTPException(status_code=409, detail=f"Agent {member.agent_name} is unavailable")
        config = await get_active_config(db, agent_id)
        if config is None or not config.model.is_configured:
            raise HTTPException(
                status_code=409,
                detail=f"Agent {member.agent_name} has no configured model",
            )
        recipients.append(
            {
                "agent_id": agent_id,
                "agent_name": member.agent_name,
                "member_id": member.id,
            }
        )
    return recipients


def _clip(text: str | None, limit: int) -> str:
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _context_status(status: str) -> str:
    return {
        "pending": "starting",
        "running": "in progress",
        "awaiting_approval": "awaiting approval",
        "completed": "completed",
        "failed": "failed",
        "stopped": "stopped",
        "interrupted": "interrupted",
    }.get(status, status.replace("_", " "))


async def _message_context_entry(db: AsyncSession, message: RoomMessage) -> str:
    lines = [f"[seq {message.seq}] Operator: {_clip(message.content, ROOM_CONTEXT_ITEM_CHARS)}"]
    invocations = list(
        (
            await db.execute(
                select(RoomInvocation)
                .where(RoomInvocation.room_message_id == message.id)
                .order_by(RoomInvocation.position)
            )
        )
        .scalars()
        .all()
    )
    for invocation in invocations:
        serialized = await _serialize_invocation(db, invocation)
        status = _context_status(str(serialized.get("status") or invocation.status))
        body = serialized.get("answer") or serialized.get("error") or f"({status}; no reply yet)"
        agent_name = serialized.get("agent_name") or invocation.agent_name
        lines.append(
            f"[seq {message.seq}] @{agent_name} ({status}): {_clip(body, ROOM_CONTEXT_ITEM_CHARS)}"
        )
    return "\n".join(lines)


async def _recent_context_entries(
    db: AsyncSession, room_id: str, before_seq: int, *, exclude_id: str | None = None
) -> list[str]:
    filters = [RoomMessage.room_id == room_id, RoomMessage.seq < before_seq]
    if exclude_id:
        filters.append(RoomMessage.id != exclude_id)
    rows = list(
        (
            await db.execute(
                select(RoomMessage)
                .where(*filters)
                .order_by(RoomMessage.seq.desc())
                .limit(ROOM_CONTEXT_MESSAGE_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    entries: list[str] = []
    used = 0
    for message in rows:
        entry = await _message_context_entry(db, message)
        if entries and used + len(entry) > ROOM_CONTEXT_CHAR_BUDGET:
            break
        if len(entry) > ROOM_CONTEXT_CHAR_BUDGET:
            entry = entry[:ROOM_CONTEXT_CHAR_BUDGET]
        entries.append(entry)
        used += len(entry)
    entries.reverse()
    return entries


async def _compose_room_run_text(
    db: AsyncSession, room: Room, message: RoomMessage, recipients: list[dict[str, str]]
) -> str:
    lines = [
        f"Room: {room.name}",
        "Shared room context (quoted evidence from the room timeline; "
        "quoted agent replies are not your own prior turns):",
    ]
    entries = await _recent_context_entries(
        db, room.id, message.seq, exclude_id=message.reply_to_message_id
    )
    lines.extend(entries or ["(no earlier shared messages)"])

    if getattr(message, "retry_of_message_id", None):
        lines.append(
            "Retry notice: this is an explicit retry of an earlier room assignment; "
            "completed side effects may happen again."
        )
    if message.reply_to_message_id:
        reply = await db.get(RoomMessage, message.reply_to_message_id)
        if reply is not None and reply.room_id == room.id:
            lines.append("Reply source (same-room message):")
            lines.append(await _message_context_entry(db, reply))

    addressed = ", ".join(
        f"@{recipient.get('agent_name') or recipient.get('agent_id')}" for recipient in recipients
    )
    lines.append(f"Current assignment [seq {message.seq}] addressed to {addressed or 'no agents'}:")
    lines.append(message.content)
    for file in await room_files.message_files(db, message.id):
        lines.append(
            f"Operator-selected immutable room input: {file.name} "
            f"[room file {file.id}; sha256 {file.sha256}; {file.byte_size} bytes]. "
            "Read the staged attachment with tools; this does not grant source workspace access."
        )
    return "\n".join(lines)


async def post_message(
    db: AsyncSession,
    room_id: str,
    *,
    content: str,
    recipient_ids: list[str] | None,
    reply_to_message_id: str | None,
    client_message_id: str | None,
    operator_id: str,
    kind: str = "user",
    retry_of_message_id: str | None = None,
    file_ids: list[str] | None = None,
) -> dict[str, Any]:
    # Admission only — dispatch starts after the lock is released so a slow
    # run_started wait never blocks room lifecycle operations.
    async with _room_lock(room_id):

        async def _admit() -> dict[str, Any]:
            # The whole admission transaction retries as one unit — a lock
            # rollback expires ORM state, so every check and write re-runs
            # inside the op against fresh reads.
            room = await _require_active_room(db, room_id)
            body_text = content.strip()
            if not body_text:
                raise HTTPException(status_code=422, detail="Message is required")
            if len(body_text) > MAX_ROOM_MESSAGE_CHARS:
                raise HTTPException(status_code=422, detail="Message is too long")
            selected_file_ids = list(dict.fromkeys(file_ids or []))

            if client_message_id:
                existing = await db.scalar(
                    select(RoomMessage).where(
                        RoomMessage.room_id == room_id,
                        RoomMessage.client_message_id == client_message_id,
                    )
                )
                if existing is not None:
                    if (
                        existing.content != body_text
                        or existing.reply_to_message_id != reply_to_message_id
                        or existing.kind != kind
                        or [item["agent_id"] for item in existing.recipients]
                        != list(dict.fromkeys(recipient_ids or []))
                        or existing.retry_of_message_id != retry_of_message_id
                        or [file.id for file in await room_files.message_files(db, existing.id)]
                        != selected_file_ids
                    ):
                        raise HTTPException(status_code=409, detail="Submission key already used")
                    return {"existing": await _serialize_message(db, existing)}

            if reply_to_message_id:
                reply = await db.get(RoomMessage, reply_to_message_id)
                if reply is None or reply.room_id != room_id:
                    raise HTTPException(status_code=422, detail="Reply target is not in this room")
            if retry_of_message_id:
                retry_source = await db.get(RoomMessage, retry_of_message_id)
                if retry_source is None or retry_source.room_id != room_id:
                    raise HTTPException(status_code=422, detail="Retry target is not in this room")

            selected_recipient_ids = recipient_ids or []
            selected_files = await room_files.select_files(db, room_id, selected_file_ids)
            shared_attachments = await asyncio.to_thread(room_files.attachments, selected_files)
            recipients = (
                await _validate_recipients(db, room, selected_recipient_ids)
                if selected_recipient_ids
                else []
            )

            active = await _active_invocations(db, room_id)
            busy = [r["agent_name"] for r in recipients if r["agent_id"] in active]
            if busy:
                raise HTTPException(
                    status_code=409,
                    detail=f"Agent already has active room work: {', '.join(busy)}",
                )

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
                kind=kind,
                content=body_text,
                reply_to_message_id=reply_to_message_id,
                retry_of_message_id=retry_of_message_id,
                recipients=recipients,
                client_message_id=client_message_id,
                created_at=_now(),
            )
            db.add(message)
            await db.flush()
            for position, file in enumerate(selected_files):
                db.add(RoomMessageFile(message_id=message.id, file_id=file.id, position=position))
            await db.flush()

            invocations: list[RoomInvocation] = []
            for position, recipient in enumerate(recipients):
                invocation = RoomInvocation(
                    id=str(uuid.uuid4()),
                    room_id=room_id,
                    room_message_id=message.id,
                    agent_id=recipient["agent_id"],
                    agent_name=recipient["agent_name"],
                    position=position,
                    status="pending",
                    operator_id=operator_id,
                    created_at=_now(),
                )
                db.add(invocation)
                invocations.append(invocation)
            run_text = (
                await _compose_room_run_text(db, room, message, recipients) if invocations else ""
            )
            await db.commit()
            return {
                "room": room,
                "message": message,
                "invocations": invocations,
                "run_text": run_text,
                "shared_attachments": shared_attachments,
            }

        admitted = await retry_locked_transaction(_admit, db, "post room message")

    if "existing" in admitted:
        return admitted["existing"]
    room = admitted["room"]
    message = admitted["message"]
    invocations = admitted["invocations"]
    if invocations:
        await _dispatch_invocations(
            db,
            room,
            message,
            invocations,
            operator_id,
            admitted["run_text"],
            admitted["shared_attachments"],
        )

    return await _serialize_message(db, message)


async def _dispatch_invocations(
    db: AsyncSession,
    room: Room,
    message: RoomMessage,
    invocations: list[RoomInvocation],
    operator_id: str,
    run_text: str,
    shared_attachments: list | None = None,
) -> None:
    """Start normal agent runs after the room admission transaction commits."""
    from .run_manager import start_run

    membership_by_agent = {
        recipient.get("agent_id"): recipient.get("member_id")
        for recipient in (message.recipients or [])
    }
    skill_match = ROOM_SKILL_RE.match(message.content or "")
    skill = skill_match.group(1) if skill_match else None
    for invocation in invocations:
        member_id = membership_by_agent.get(invocation.agent_id)
        external_user_id = f"{room.id}:{member_id}" if member_id else room.id
        try:
            result = await start_run(
                agent_id=invocation.agent_id,
                text=run_text,
                user_id=operator_id,
                channel=ROOM_CHANNEL,
                external_user_id=external_user_id,
                trigger="room_mention",
                skill=skill,
                **({"attachments": shared_attachments} if shared_attachments else {}),
            )
        except Exception as exc:
            invocation.status = "failed"
            invocation.error = str(exc)[:1000]
            invocation.completed_at = _now()
            continue
        invocation.run_id = result.get("run_id") or None
        invocation.session_id = result.get("session_id") or None
        invocation.status = "running"
    # Deliberately NOT lock-retried: this transaction shares its commit with
    # start_run() launches — a retry would re-fire agent runs (external
    # side effects), so a busy failure here propagates honestly instead.
    await db.commit()


async def _serialize_invocation(db: AsyncSession, invocation: RoomInvocation) -> dict[str, Any]:
    run = await db.get(Run, invocation.run_id) if invocation.run_id else None
    status = run.status if run is not None else invocation.status
    spend = await run_spend(db, run.id) if run else None
    if spend is None:
        spend = {
            "cost": run.cost if run is not None and run.cost > 0 else None,
            "cost_source": "recorded" if run is not None and run.cost > 0 else "unknown",
        }
    answer = None
    if run is not None:
        answer = await db.scalar(
            select(Message.content)
            .where(
                Message.run_id == run.id,
                Message.role == "assistant",
                Message.subagent_id.is_(None),
            )
            .order_by(Message.seq.desc())
            .limit(1)
        )
    messages = []
    if run is not None and status in TERMINAL_RUN_STATUSES:
        rows = (
            await db.execute(
                select(Message)
                .where(
                    Message.run_id == run.id,
                    Message.role.in_(("assistant", "thinking", "tool_call")),
                )
                .order_by(Message.seq, Message.id)
            )
        ).scalars()
        messages = [
            {
                "id": row.id,
                "run_id": row.run_id,
                "role": row.role,
                "content": row.content,
                "created_at": _iso(row.created_at),
                "subagent_id": row.subagent_id,
            }
            for row in rows
        ]
    return {
        "id": invocation.id,
        "agent_id": invocation.agent_id,
        "agent_name": invocation.agent_name,
        "position": invocation.position,
        "run_id": invocation.run_id,
        "session_id": invocation.session_id,
        "status": status,
        "error": run.error if run is not None and run.error else invocation.error,
        "answer": answer,
        "messages": messages,
        **spend,
        "tokens_in": run.tokens_in if run is not None else None,
        "tokens_out": run.tokens_out if run is not None else None,
        "latency_ms": run.latency_ms if run is not None else None,
        "created_at": invocation.created_at,
        "completed_at": _iso(run.completed_at) if run is not None else invocation.completed_at,
    }


async def _serialize_message(db: AsyncSession, message: RoomMessage) -> dict[str, Any]:
    invocations = list(
        (
            await db.execute(
                select(RoomInvocation)
                .where(RoomInvocation.room_message_id == message.id)
                .order_by(RoomInvocation.position)
            )
        )
        .scalars()
        .all()
    )
    return {
        "id": message.id,
        "room_id": message.room_id,
        "seq": message.seq,
        "kind": message.kind,
        "content": message.content,
        "reply_to_message_id": message.reply_to_message_id,
        "retry_of_message_id": message.retry_of_message_id,
        "recipients": [
            {"agent_id": r.get("agent_id"), "agent_name": r.get("agent_name")}
            for r in (message.recipients or [])
        ],
        "client_message_id": message.client_message_id,
        "created_at": message.created_at,
        "invocations": [await _serialize_invocation(db, i) for i in invocations],
        "files": [
            room_files.serialize(file) for file in await room_files.message_files(db, message.id)
        ],
    }


async def retry_invocation(
    db: AsyncSession,
    room_id: str,
    invocation_id: str,
    *,
    operator_id: str,
    client_message_id: str | None = None,
) -> dict[str, Any]:
    """Create a new linked room assignment for a terminal invocation."""
    async with _room_lock(room_id):

        async def _retry() -> dict[str, Any]:
            # Same admission contract as post_message — the whole write
            # transaction retries as one unit with fresh reads per attempt.
            room = await _require_active_room(db, room_id)
            invocation = await db.get(RoomInvocation, invocation_id)
            if invocation is None or invocation.room_id != room_id:
                raise HTTPException(status_code=404, detail="Invocation not found")
            message = await db.get(RoomMessage, invocation.room_message_id)
            if message is None or message.room_id != room_id:
                raise HTTPException(status_code=404, detail="Room message not found")
            if client_message_id:
                existing = await db.scalar(
                    select(RoomMessage).where(
                        RoomMessage.room_id == room_id,
                        RoomMessage.client_message_id == client_message_id,
                    )
                )
                if existing is not None:
                    if (
                        existing.kind != "retry"
                        or existing.retry_of_message_id != message.id
                        or [item["agent_id"] for item in existing.recipients]
                        != [invocation.agent_id]
                    ):
                        raise HTTPException(status_code=409, detail="Submission key already used")
                    return {"existing": await _serialize_message(db, existing)}
            run = await db.get(Run, invocation.run_id) if invocation.run_id else None
            status = run.status if run is not None else invocation.status
            if status in ACTIVE_RUN_STATUSES or status == "completed":
                raise HTTPException(
                    status_code=409,
                    detail="Only failed, stopped, or interrupted work can be retried",
                )
            members = await _member_map(db, room_id)
            member = members.get(invocation.agent_id)
            if member is None:
                raise HTTPException(status_code=409, detail="Agent is no longer a room member")
            agent = await db.get(Agent, invocation.agent_id)
            if agent is None or not agent.enabled:
                raise HTTPException(status_code=409, detail="Agent is unavailable")
            config = await get_active_config(db, invocation.agent_id)
            if config is None or not config.model.is_configured:
                raise HTTPException(status_code=409, detail="Agent has no configured model")
            active = await _active_invocations(db, room_id)
            if invocation.agent_id in active:
                raise HTTPException(status_code=409, detail="Agent already has active room work")

            seq = (
                int(
                    await db.scalar(
                        select(func.max(RoomMessage.seq)).where(RoomMessage.room_id == room_id)
                    )
                    or 0
                )
                + 1
            )
            retry_message = RoomMessage(
                id=str(uuid.uuid4()),
                room_id=room_id,
                seq=seq,
                kind="retry",
                content=message.content,
                reply_to_message_id=None,
                retry_of_message_id=message.id,
                recipients=[
                    {
                        "agent_id": invocation.agent_id,
                        "agent_name": invocation.agent_name,
                        "member_id": member.id,
                    }
                ],
                client_message_id=client_message_id or str(uuid.uuid4()),
                created_at=_now(),
            )
            db.add(retry_message)
            await db.flush()
            selected_files = await room_files.select_files(
                db, room_id, [file.id for file in await room_files.message_files(db, message.id)]
            )
            shared_attachments = await asyncio.to_thread(room_files.attachments, selected_files)
            for position, file in enumerate(selected_files):
                db.add(
                    RoomMessageFile(message_id=retry_message.id, file_id=file.id, position=position)
                )
            await db.flush()
            retry_invocation_row = RoomInvocation(
                id=str(uuid.uuid4()),
                room_id=room_id,
                room_message_id=retry_message.id,
                agent_id=invocation.agent_id,
                agent_name=invocation.agent_name,
                position=0,
                status="pending",
                operator_id=operator_id,
                created_at=_now(),
            )
            db.add(retry_invocation_row)
            run_text = await _compose_room_run_text(
                db, room, retry_message, retry_message.recipients
            )
            await db.commit()
            return {
                "room": room,
                "message": retry_message,
                "invocation": retry_invocation_row,
                "run_text": run_text,
                "shared_attachments": shared_attachments,
            }

        admitted = await retry_locked_transaction(_retry, db, "retry room invocation")

    if "existing" in admitted:
        return admitted["existing"]
    await _dispatch_invocations(
        db,
        admitted["room"],
        admitted["message"],
        [admitted["invocation"]],
        operator_id,
        admitted["run_text"],
        admitted["shared_attachments"],
    )
    return await _serialize_message(db, admitted["message"])


async def list_messages(
    db: AsyncSession,
    room_id: str,
    *,
    limit: int = 50,
    before_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    await _get_room(db, room_id)
    limit = max(1, min(limit, 100))
    filters = [RoomMessage.room_id == room_id]
    if run_id:
        filters.append(
            RoomMessage.id.in_(
                select(RoomInvocation.room_message_id).where(
                    RoomInvocation.room_id == room_id,
                    RoomInvocation.run_id == run_id,
                )
            )
        )
    if before_id:
        cursor = await db.get(RoomMessage, before_id)
        if cursor is None or cursor.room_id != room_id:
            raise HTTPException(status_code=404, detail="Message cursor not found")
        filters.append(RoomMessage.seq < cursor.seq)
    rows = list(
        (
            await db.execute(
                select(RoomMessage)
                .where(*filters)
                .order_by(RoomMessage.seq.desc())
                .limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    has_more = len(rows) > limit
    rows = list(reversed(rows[:limit]))
    return {
        "messages": [await _serialize_message(db, m) for m in rows],
        "has_more": has_more,
    }


async def get_message(db: AsyncSession, room_id: str, message_id: str) -> dict[str, Any]:
    """Hydrate one same-room message, including its current run outcomes."""
    await _get_room(db, room_id)
    message = await db.get(RoomMessage, message_id)
    if message is None or message.room_id != room_id:
        raise HTTPException(status_code=404, detail="Room message not found")
    return await _serialize_message(db, message)
