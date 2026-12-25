"""Channel file-send capability (v0.2.8/W6).

``channel_send_file`` is the ONLY way an agent queues a file for external
delivery — a mediated selection, never a path scraped from prose. It
validates the source inside the run's workspace policy, resolves the
authorized destination (the originating channel chat, or a schedule
occurrence whose pinned revision explicitly allows files), snapshots the
bytes with sha256, and records a durable ``ChannelOutboundFile`` row. The
channel's delivery path sends those retained bytes after the run completes.
"""

import asyncio
import hashlib
import json
import mimetypes
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ...models.channel_config import ChannelConfig
from ...models.channel_outbound import ChannelOutboundFile
from ...models.run import Run
from ...models.schedule import ScheduleOccurrence, ScheduleRevision
from ...models.session import Session
from ...sandbox.workspace import WorkspaceManager

_MAX_FILES_PER_RUN = 8
_MAX_TOTAL_BYTES_PER_RUN = 40 * 1024 * 1024
_NON_CHANNELS = frozenset({"", "dashboard_chat", "heartbeat", "schedule", "reflection"})


def _err(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


async def _destination_for_session(
    db,
    *,
    agent_id: str,
    run_id: str | None,
    session_id: str | None,
    session_channel: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Interactive reply destination — the chat this run is answering."""
    from ...channels.decisions import chat_may_decide

    if not session_id:
        return None, _err("no session context — cannot resolve a channel destination")
    session = await db.get(Session, session_id)
    channel_name = (session.channel if session else None) or session_channel
    if not channel_name or channel_name in _NON_CHANNELS:
        return None, _err(
            "this run is not replying to a channel conversation — "
            "channel_send_file only works inside a channel chat"
        )
    chat_id = session.external_user_id if session else None
    if not chat_id:
        return None, _err("session has no channel chat to deliver to")
    cfg = await db.scalar(
        select(ChannelConfig).where(
            ChannelConfig.platform == channel_name,
            ChannelConfig.agent_id == agent_id,
        )
    )
    if cfg is None or not cfg.enabled:
        return None, _err(f"{channel_name} channel is not configured or disabled")
    if not chat_may_decide(cfg.extra_config, chat_id):
        return None, _err("destination chat is not in the channel's allowed chats")
    reply_address = None
    run = await db.get(Run, run_id) if run_id else None
    for raw_reply_address in (
        run.reply_address if run is not None else None,
        session.reply_address if session is not None else None,
    ):
        if not raw_reply_address:
            continue
        try:
            parsed = json.loads(raw_reply_address)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            reply_address = parsed
            break
    return {
        "channel": channel_name,
        "chat_id": chat_id,
        "channel_config_id": cfg.id,
        "schedule_occurrence_id": None,
        "reply_address": reply_address,
    }, None


async def _destination_for_schedule(
    db, *, agent_id: str, schedule_context: dict | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Schedule destination — only when the pinned revision's
    ``result_destination.file_policy`` is explicitly ``"selected"``."""
    from ...channels.decisions import schedule_chat_may_deliver

    ctx = schedule_context or {}
    occurrence_id = ctx.get("occurrence_id")
    if not occurrence_id:
        return None, _err("schedule run has no occurrence binding")
    occ = await db.get(ScheduleOccurrence, str(occurrence_id))
    if occ is None:
        return None, _err("schedule occurrence not found")
    rev = await db.get(ScheduleRevision, occ.revision_id)
    dest = (json.loads(rev.config) if rev and rev.config else {}).get("result_destination") or {}
    if dest.get("file_policy") != "selected":
        return None, _err(
            "this schedule does not deliver files — set "
            "result_destination.file_policy to 'selected' to allow it"
        )
    cfg = await db.get(ChannelConfig, str(dest.get("channel_config_id") or ""))
    chat_id = str(dest.get("chat_id") or "")
    if cfg is None or not cfg.enabled or cfg.agent_id != agent_id or not chat_id:
        return None, _err("schedule destination channel is no longer valid")
    if not schedule_chat_may_deliver(cfg.platform, cfg.extra_config, chat_id):
        return None, _err("schedule destination chat is not in the channel's allowed chats")
    raw_reply_address = dest.get("reply_address")
    reply_address = dict(raw_reply_address) if isinstance(raw_reply_address, dict) else None
    if reply_address is not None:
        reply_address["chat_id"] = chat_id
    return {
        "channel": cfg.platform,
        "chat_id": chat_id,
        "channel_config_id": cfg.id,
        "schedule_occurrence_id": occ.id,
        "reply_address": reply_address,
    }, None


async def _check_channel_support(channel: str, agent_id: str) -> str | None:
    from ...channels.registry import _channel_classes, get_channel

    cls = _channel_classes.get(channel)
    if cls is None or not getattr(cls, "supports_outbound_files", False):
        return f"{channel} does not support file delivery"
    if get_channel(channel, agent_id) is None:
        return f"{channel} channel is not connected"
    return None


async def channel_send_file(args: dict[str, Any], workspace_path: str, **kwargs: Any) -> dict:
    # Lazy imports: agentos.channels.__init__ pulls in adapters that import
    # the pipeline, which imports this module — a top-level import cycles.
    from ...channel_outbound import register_snapshot
    from ...channels.media import CAPTION_MAX_CHARS, max_bytes_for, sanitize_filename

    db = kwargs["db"]
    agent_id = kwargs["agent_id"]
    run_id = kwargs["run_id"]
    session_id = kwargs.get("session_id")
    schedule_context = kwargs.get("schedule_context")

    rel = str(args.get("path") or "").strip()
    if not rel:
        return _err("path is required — a workspace-relative file path")
    caption = str(args.get("caption") or "").strip()[:CAPTION_MAX_CHARS] or None

    wm = WorkspaceManager()
    try:
        target = Path(wm.validate_path(workspace_path, rel, kwargs.get("sandbox_mode", "strict")))
    except ValueError as exc:
        return _err(str(exc))
    if not target.is_file():
        return _err(f"not a regular file: {rel}")
    size = target.stat().st_size
    if size == 0:
        return _err("file is empty")
    mime_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    limit = max_bytes_for(mime_type)
    if size > limit:
        kind = "image" if mime_type.startswith("image/") else "file"
        return _err(f"{kind} exceeds the {limit // (1024 * 1024)} MiB channel limit")

    if schedule_context:
        dest, err = await _destination_for_schedule(
            db, agent_id=agent_id, schedule_context=schedule_context
        )
    else:
        dest, err = await _destination_for_session(
            db,
            agent_id=agent_id,
            run_id=run_id,
            session_id=session_id,
            session_channel=kwargs.get("session_channel"),
        )
    if err:
        return err
    if support_err := await _check_channel_support(dest["channel"], agent_id):
        return _err(support_err)

    async with kwargs.get("db_lock") or _null_lock():
        existing = (
            await db.scalars(
                select(ChannelOutboundFile).where(
                    ChannelOutboundFile.run_id == run_id,
                    ChannelOutboundFile.status == "pending",
                )
            )
        ).all()
        if len(existing) >= _MAX_FILES_PER_RUN:
            return _err(f"run already queued the {_MAX_FILES_PER_RUN}-file channel limit")
        total = sum(r.size for r in existing) + size
        if total > _MAX_TOTAL_BYTES_PER_RUN:
            return _err(
                f"queued channel files would exceed the "
                f"{_MAX_TOTAL_BYTES_PER_RUN // (1024 * 1024)} MiB per-run limit"
            )

        data = await asyncio.to_thread(target.read_bytes)
        if len(data) != size:
            return _err("file changed while being read — retry")
        digest = hashlib.sha256(data).hexdigest()

        row = await register_snapshot(
            db,
            data=data,
            agent_id=agent_id,
            run_id=run_id,
            session_id=session_id or "",
            channel=dest["channel"],
            chat_id=dest["chat_id"],
            channel_config_id=dest["channel_config_id"],
            schedule_occurrence_id=dest["schedule_occurrence_id"],
            source_path=rel,
            filename=sanitize_filename(target.name),
            mime_type=mime_type,
            caption=caption,
            reply_address=dest.get("reply_address"),
        )

        async def _commit_row() -> None:
            # Re-add the pending row inside the retry — the snapshot bytes
            # are already on disk (register_snapshot ran once), and the row
            # id is a stable client-side uuid.
            db.add(row)
            await db.commit()

        from ...db import retry_locked_transaction

        await retry_locked_transaction(_commit_row, db, "queue channel file")

    return {
        "ok": True,
        "file_id": row.id,
        "filename": row.filename,
        "mime_type": row.mime_type,
        "size": row.size,
        "sha256": digest,
        "destination": {"channel": row.channel, "chat_id": row.chat_id},
        "status": "queued — delivered when this run completes",
    }


class _null_lock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
