"""Channel outbound file selections — snapshot, delivery, receipts (v0.2.8/W6).

The mediated ``channel_send_file`` capability validates the source path,
destination and run binding, then calls :func:`register_snapshot` to pin
immutable bytes under ``data/channel-outbound/`` beside the DB and record a
``ChannelOutboundFile`` row. Delivery paths (:func:`deliver_run_reply`,
``scheduler._deliver_result``) load those snapshots — never the live path —
and record per-file outcomes back onto the rows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .models.channel_outbound import ChannelOutboundFile
from .redaction import exception_text

if TYPE_CHECKING:
    from .channels.base import OutboundFile

log = logging.getLogger(__name__)


def storage_root() -> Path:
    return settings.db_path.parent / "channel-outbound"


def snapshot_path(file_id: str) -> Path:
    return storage_root() / file_id


async def register_snapshot(
    db: AsyncSession,
    *,
    data: bytes,
    agent_id: str,
    run_id: str,
    session_id: str,
    channel: str,
    chat_id: str,
    channel_config_id: str | None,
    schedule_occurrence_id: str | None,
    source_path: str,
    filename: str,
    mime_type: str,
    caption: str | None,
    reply_address: dict[str, Any] | None = None,
) -> ChannelOutboundFile:
    """Persist immutable snapshot bytes + the selection row.

    The caller has already validated size/limits; this pins sha256 and size
    so delivery can prove it sends exactly what was selected.
    """
    import asyncio
    import uuid

    file_id = str(uuid.uuid4())
    root = storage_root()
    target = root / file_id

    def _write() -> None:
        root.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
        except BaseException:
            try:
                os.unlink(target)
            except OSError:
                pass
            raise

    await asyncio.to_thread(_write)
    row = ChannelOutboundFile(
        id=file_id,
        run_id=run_id,
        session_id=session_id,
        agent_id=agent_id,
        channel=channel,
        chat_id=chat_id,
        channel_config_id=channel_config_id,
        schedule_occurrence_id=schedule_occurrence_id,
        source_path=source_path,
        filename=filename[:255],
        mime_type=mime_type[:120],
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        caption=caption,
        reply_address=json.dumps(reply_address) if reply_address else None,
        status="pending",
        created_at=datetime.now(UTC),
    )
    db.add(row)
    return row


async def files_for_run(
    db: AsyncSession, run_id: str, *, statuses: tuple[str, ...] = ("pending",)
) -> list[ChannelOutboundFile]:
    result = await db.execute(
        select(ChannelOutboundFile)
        .where(
            ChannelOutboundFile.run_id == run_id,
            ChannelOutboundFile.status.in_(statuses),
        )
        .order_by(ChannelOutboundFile.created_at)
    )
    return list(result.scalars().all())


async def files_for_occurrence(db: AsyncSession, occurrence_id: str) -> list[ChannelOutboundFile]:
    """All selections bound to a schedule occurrence — any status, so an
    explicit redeliver resends the same retained bytes."""
    result = await db.execute(
        select(ChannelOutboundFile)
        .where(ChannelOutboundFile.schedule_occurrence_id == occurrence_id)
        .order_by(ChannelOutboundFile.created_at)
    )
    return list(result.scalars().all())


def load_payload(row: ChannelOutboundFile) -> OutboundFile:
    """Read the pinned snapshot for delivery. Raises MediaError when the
    retained bytes are missing or no longer match the recorded hash/size —
    delivery fails visibly rather than substituting anything else."""
    from .channels.base import OutboundFile
    from .channels.media import MediaError

    path = snapshot_path(row.id)
    if not path.is_file():
        raise MediaError(f"snapshot for {row.filename} is unavailable")
    data = path.read_bytes()
    if len(data) != row.size or hashlib.sha256(data).hexdigest() != row.sha256:
        raise MediaError(f"snapshot for {row.filename} failed integrity check")
    return OutboundFile(
        id=row.id,
        filename=row.filename,
        mime_type=row.mime_type,
        data=data,
        caption=row.caption,
    )


def _part_statuses(result: dict[str, Any]) -> dict[str, str]:
    """file_id → sent|failed|uncertain from a channel deliver() receipt."""
    statuses: dict[str, str] = {}
    for part in result.get("parts") or []:
        if part.get("kind") == "file" and part.get("file_id"):
            statuses[part["file_id"]] = str(part.get("status") or "failed")
    return statuses


async def apply_delivery_result(
    db: AsyncSession, rows: list[ChannelOutboundFile], result: dict[str, Any]
) -> None:
    """Write per-file delivery outcomes back onto the selection rows.

    Only rows the channel actually reported on are touched — a row absent
    from ``parts`` keeps its current status/error (e.g. a snapshot that
    failed integrity before dispatch must not lose its reason).
    """
    statuses = _part_statuses(result)
    errors = {
        p.get("file_id"): p.get("error")
        for p in result.get("parts") or []
        if p.get("kind") == "file" and p.get("error")
    }
    for row in rows:
        if row.id not in statuses:
            continue
        row.status = statuses[row.id]
        row.last_error = (errors.get(row.id) or "")[:500] or None


async def mark_failed(db: AsyncSession, rows: list[ChannelOutboundFile], error: str) -> None:
    """Definitive failure for rows the delivery path never reported on."""
    for row in rows:
        if row.status == "pending":
            row.status = "failed"
            row.last_error = error[:500]


async def mark_uncertain(db: AsyncSession, rows: list[ChannelOutboundFile], error: str) -> None:
    """A transport exception means the provider may have accepted the file —
    never claim failure, and never blind-resend."""
    for row in rows:
        row.status = "uncertain"
        row.last_error = error[:500]


async def collect_reply_payload(
    db: AsyncSession, *, run_id: str
) -> tuple[str | None, list[OutboundFile], list[ChannelOutboundFile], dict[str, str]]:
    """Final assistant text + loadable file snapshots for one run.

    Returns (answer, outbound_files, rows, file_errors). Snapshots that fail
    integrity checks are reported in file_errors and excluded — delivery
    proceeds for the rest and the failure stays visible in the receipt.
    """
    from .channels.media import MediaError
    from .models.run import Message, Run

    answer = await db.scalar(
        select(Message.content)
        .join(Run, Message.run_id == Run.id)
        .where(Run.id == run_id, Message.role == "assistant")
        .order_by(Message.seq.desc())
        .limit(1)
    )
    rows = await files_for_run(db, run_id)
    files: list[OutboundFile] = []
    file_errors: dict[str, str] = {}
    for row in rows:
        try:
            files.append(load_payload(row))
        except MediaError as exc:
            file_errors[row.id] = str(exc)
            row.status = "failed"
            row.last_error = str(exc)[:500]
    return answer, files, rows, file_errors


async def deliver_run_reply(
    channel: Any,
    *,
    run_id: str,
    session_id: str,
    chat_id: str,
    reply_to_message_id: str | None = None,
    reply_address: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deliver a completed run's final answer plus its selected files.

    Shared by polling and webhook ingress. Delivery-only: reads recorded
    bytes, never reruns tools or rereads workspace paths.
    """
    from .channels.base import OutboundMessage
    from .db import async_session_factory, retry_locked_transaction

    async with async_session_factory() as db:
        answer, files, rows, file_errors = await collect_reply_payload(db, run_id=run_id)
        if not answer and not files:

            async def _persist_failures() -> None:
                # Re-apply the integrity-failure marks inside the retried op —
                # a lock rollback discards the mutations collect_reply_payload
                # staged on these rows.
                for row in rows:
                    if row.id in file_errors:
                        row.status = "failed"
                        row.last_error = file_errors[row.id][:500]
                await db.commit()

            await retry_locked_transaction(_persist_failures, db, "outbound failure marks")
            file_error = "; ".join(str(error) for error in file_errors.values())
            result = {
                "success": False,
                "error": file_error or "nothing to deliver",
                "skipped": not file_errors,
            }
            if file_errors:
                result["file_errors"] = file_errors
            return result
        address = dict(reply_address or {})
        outbound = OutboundMessage(
            session_id=session_id,
            text=answer or "",
            chat_id=str(address.get("chat_id") or chat_id),
            reply_to_message_id=reply_to_message_id,
            reply_address=address or None,
            files=files,
        )
        try:
            result = await channel.deliver(outbound)
        except Exception as exc:
            # Ambiguous acceptance — mark uncertain, never claim sent/failed.
            redacter = getattr(channel, "_redact_exception", None)
            safe = (redacter(exc) if redacter else exception_text(exc))[:300]
            uncertain_error = f"{type(exc).__name__}: {safe}"

            async def _mark_uncertain() -> None:
                await mark_uncertain(db, rows, uncertain_error)
                await db.commit()

            await retry_locked_transaction(_mark_uncertain, db, "outbound uncertain marks")
            return {"success": False, "error": uncertain_error, "uncertain": True}
        await apply_delivery_result(db, rows, result)
        uncovered = [r for r in rows if r.status == "pending"]
        if file_errors:
            result = dict(result)
            result["file_errors"] = file_errors

        async def _persist_receipts() -> None:
            await apply_delivery_result(db, rows, result)
            for row in uncovered:
                # Rows untouched by apply_delivery_result stay expired after
                # a rollback — refresh so mark_failed's pending check reads
                # live state.
                await db.refresh(row)
            if uncovered:
                await mark_failed(db, uncovered, "no delivery receipt for this file")
            await db.commit()

        await retry_locked_transaction(_persist_receipts, db, "outbound delivery receipts")
        return result


def delivery_receipt(result: dict[str, Any], file_errors: dict[str, str] | None = None) -> str:
    """Compact JSON receipt persisted on schedule occurrences — per-part
    outcomes plus any snapshots that failed before dispatch."""
    return json.dumps(
        {
            "parts": result.get("parts") or [],
            "message_id": result.get("message_id"),
            "error": result.get("error"),
            "file_errors": file_errors or {},
        }
    )
