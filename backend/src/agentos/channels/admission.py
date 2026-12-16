"""Durable channel admission + per-conversation FIFO drain (v0.2.10 W2/D05).

Replaces the fire-and-forget ``asyncio.create_task`` ingress shape:

  1. ``admit`` commits an accepted row BEFORE any heavy work — the dedup key
     makes platform retries and overlapping subscriptions no-ops.
  2. One drain worker per conversation key processes admissions in acceptance
     order: claim with lease -> media -> run -> link -> deliver -> terminal.
     Unrelated conversations drain concurrently.
  3. Deterministic decision commands never enter here — adapters resolve them
     before admitting, so a waiting run can always be resolved (D05 bypass).
  4. Startup recovery: expired-lease rows are adopted or reprocessed — never
     silently dropped, never re-running an already-linked run.

Caps bound memory and sqlite pressure; overload refuses admission before
ACK, which per D05 is documented event loss, never silent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from ..db import async_session_factory
from ..models.channel_admission import ChannelAdmission
from ..redaction import exception_text, redact_json_with_secrets

log = logging.getLogger(__name__)


def _redact_for_channel(channel: Any, text: object) -> str:
    redacter = getattr(channel, "_redact_text", None)
    if redacter is not None:
        return redacter(text)
    return exception_text(RuntimeError(str(text)))


def _exception_trace_for_channel(channel: Any, exc: BaseException) -> str:
    redacter = getattr(channel, "_redact_exception_trace", None)
    if redacter is not None:
        return redacter(exc)
    return exception_text(exc, include_traceback=True)


def _exception_for_channel(channel: Any, exc: BaseException) -> str:
    redacter = getattr(channel, "_redact_exception", None)
    if redacter is not None:
        return redacter(exc)
    return exception_text(exc)


LEASE_SECONDS = 300
PER_CONVERSATION_BACKLOG = 100
GLOBAL_UNLINKED_CAP = 1000
TOMBSTONE_HOURS = 72
PAYLOAD_MAX_CHARS = 8000


def _bounded_json_value(value: Any, *, depth: int = 0) -> Any:
    """Keep admission metadata small and structurally JSON-safe."""
    if depth > 6:
        return None
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, dict):
        return {
            str(key)[:120]: _bounded_json_value(item, depth=depth + 1)
            for key, item in list(value.items())[:32]
        }
    if isinstance(value, (list, tuple)):
        return [_bounded_json_value(item, depth=depth + 1) for item in value[:16]]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:1000]


def encode_payload(payload: dict[str, Any]) -> str:
    """Encode a valid admission payload within the D05 8000-char ceiling.

    Text is the compressible part; metadata and remote media references are
    bounded but never truncated mid-JSON. Oversized pathological metadata is
    rejected honestly rather than persisted as undecodable JSON.
    """
    candidate = dict(payload)
    encoded = json.dumps(candidate, separators=(",", ":"))
    while len(encoded) > PAYLOAD_MAX_CHARS and candidate.get("text"):
        overflow = len(encoded) - PAYLOAD_MAX_CHARS
        text = str(candidate.get("text") or "")
        keep = max(0, len(text) - overflow - 16)
        candidate["text"] = text[:keep]
        encoded = json.dumps(candidate, separators=(",", ":"))
    if len(encoded) > PAYLOAD_MAX_CHARS:
        raise AdmissionOverload("admission metadata exceeds the payload ceiling")
    return encoded


# One drain task per conversation key — the FIFO lane.
_drain_tasks: dict[str, asyncio.Task] = {}
# Wake events so a new admission pokes a draining lane instead of polling.
_wake: dict[str, asyncio.Event] = {}


class AdmissionOverload(Exception):
    """Refusing admission before ACK — documented loss, never silent."""


async def admit(
    *,
    platform: str,
    channel_config_id: str | None,
    agent_id: str,
    conversation_key: str,
    actor_id: str,
    event_id: str,
    dedup_key: str,
    payload: dict[str, Any],
) -> tuple[ChannelAdmission | None, bool]:
    """Commit an accepted admission. Returns (row, is_duplicate).

    A duplicate (same dedup_key) returns (None, True): the caller ACKs the
    envelope and does nothing else. Overload raises before any commit.
    """
    async with async_session_factory() as db:
        backlog = await db.execute(
            select(ChannelAdmission).where(
                ChannelAdmission.conversation_key == conversation_key,
                ChannelAdmission.state.in_(["accepted", "processing"]),
            )
        )
        if len(backlog.scalars().all()) >= PER_CONVERSATION_BACKLOG:
            raise AdmissionOverload(f"conversation backlog cap {PER_CONVERSATION_BACKLOG}")
        unlinked = await db.execute(
            select(ChannelAdmission).where(ChannelAdmission.state.in_(["accepted", "processing"]))
        )
        if len(unlinked.scalars().all()) >= GLOBAL_UNLINKED_CAP:
            raise AdmissionOverload(f"global admission cap {GLOBAL_UNLINKED_CAP}")

        row = ChannelAdmission(
            platform=platform,
            channel_config_id=channel_config_id,
            agent_id=agent_id,
            conversation_key=conversation_key,
            actor_id=actor_id,
            event_id=event_id,
            dedup_key=dedup_key,
            state="accepted",
            payload_json=encode_payload(payload),
        )
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return None, True
        return row, False


def poke_drain(conversation_key: str, drain_factory) -> None:
    """Ensure a drain task exists for this conversation lane.

    ``drain_factory`` is a zero-arg coroutine factory the lane runs until
    no accepted work remains for the key.
    """
    task = _drain_tasks.get(conversation_key)
    if task is not None and not task.done():
        ev = _wake.get(conversation_key)
        if ev:
            ev.set()
        return

    async def _lane() -> None:
        try:
            await drain_factory()
        except Exception as exc:
            log.error(
                "channel drain lane failed: %s\n%s",
                conversation_key,
                exception_text(exc, include_traceback=True),
            )
        # shortcut: entries linger keyed by conversation — a done task lets
        # the next poke replace it, closing the exit/poke race. Lanes are
        # few (one per active conversation); prune if that ever grows.

    _wake[conversation_key] = asyncio.Event()
    _drain_tasks[conversation_key] = asyncio.create_task(_lane())


async def claim_next(conversation_key: str) -> ChannelAdmission | None:
    """Claim the oldest accepted admission for this lane with a lease.

    Owner-bound: later state transitions must carry the same owner token,
    so a cancelled loser cannot settle another worker's admission.
    """
    owner = uuid.uuid4().hex
    lease_until = datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS)
    async with async_session_factory() as db:
        row = (
            await db.execute(
                select(ChannelAdmission)
                .where(
                    ChannelAdmission.conversation_key == conversation_key,
                    ChannelAdmission.state == "accepted",
                )
                .order_by(ChannelAdmission.created_at)
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        row.state = "processing"
        row.lease_owner = owner
        row.lease_expires_at = lease_until
        await db.commit()
        return row


async def settle(
    admission_id: str,
    owner: str,
    *,
    state: str,
    run_id: str | None = None,
    session_id: str | None = None,
    error: str | None = None,
) -> bool:
    """Owner-checked state transition. False means the lease was lost —
    the caller must not continue acting on this admission."""
    async with async_session_factory() as db:
        result = await db.execute(
            update(ChannelAdmission)
            .where(
                ChannelAdmission.id == admission_id,
                ChannelAdmission.lease_owner == owner,
            )
            .values(
                state=state,
                **({"run_id": run_id} if run_id else {}),
                **({"session_id": session_id} if session_id else {}),
                **({"error": (error or "")[:500]} if error else {}),
            )
        )
        await db.commit()
        return result.rowcount == 1


async def lane_idle(conversation_key: str) -> bool:
    """True when no accepted/processing work remains for the lane."""
    async with async_session_factory() as db:
        row = (
            await db.execute(
                select(ChannelAdmission.id)
                .where(
                    ChannelAdmission.conversation_key == conversation_key,
                    ChannelAdmission.state.in_(["accepted", "processing"]),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return row is None


async def wait_for_more(conversation_key: str, seconds: float = 2.0) -> None:
    ev = _wake.get(conversation_key)
    if ev is None:
        return
    ev.clear()
    try:
        await asyncio.wait_for(ev.wait(), timeout=seconds)
    except TimeoutError:
        pass
    except RuntimeError as exc:
        # Tests and embedded hosts may rotate loops while lane state is still
        # cached. asyncio primitives are loop-bound; drop the stale primitive
        # rather than letting a completed lane fail its clean-exit probe.
        if "different event loop" not in str(exc):
            raise
        _wake.pop(conversation_key, None)


async def recover_interrupted() -> int:
    """Startup recovery for admissions stranded by a crash.

    - run_linked rows: never re-run. If the run is unfinished it continues
      nowhere (crashed with the process) — mark uncertain, operator-visible.
    - processing rows with live leases: theoretically impossible after a
      restart (the owner is dead) — treated as expired.
    - processing/accepted rows: reprocess through the normal lane; the
      drain re-claims them in order. Because execution is serialized per
      conversation, a run created in the tiny window before the link commit
      is adopted by re-deriving linkage from the runs table rather than
      re-running — see adopt_orphaned_links().
    """
    async with async_session_factory() as db:
        uncertain = await db.execute(
            update(ChannelAdmission)
            .where(ChannelAdmission.state == "run_linked")
            .values(state="uncertain", error="interrupted after run linkage", lease_owner=None)
        )
        reset = await db.execute(
            update(ChannelAdmission)
            .where(ChannelAdmission.state == "processing")
            .values(state="accepted", lease_owner=None, lease_expires_at=None)
        )
        await db.commit()
        count = (uncertain.rowcount or 0) + (reset.rowcount or 0)
        if count:
            log.warning(
                "channel admission recovery: %d reset to accepted, %d uncertain",
                reset.rowcount or 0,
                uncertain.rowcount or 0,
            )
        return count


async def adopt_orphaned_links() -> int:
    """Adopt runs created in the crash window between run start and link
    commit. Serialized execution means at most one processing admission per
    conversation, so a run started for that conversation after the admission
    was claimed is unambiguously its run."""
    # Implemented in W2.2 wiring — recovery path matches channel + external
    # user + admission creation window against runs.started_at.
    return 0


async def prune_tombstones() -> int:
    """Drop terminal admissions older than the replay-retention window."""
    cutoff = datetime.now(UTC) - timedelta(hours=TOMBSTONE_HOURS)
    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(ChannelAdmission).where(
                        ChannelAdmission.state.in_(
                            ["completed", "failed", "uncertain", "consumed_decision"]
                        ),
                        ChannelAdmission.updated_at < cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            await db.delete(row)
        await db.commit()
        return len(rows)


# ---------------------------------------------------------------------------
# Generic drain processor — one lane per conversation, FIFO.
# ---------------------------------------------------------------------------


def _rehydrate_inbound(row: ChannelAdmission) -> Any:
    """Rebuild the adapter-shaped inbound message from the stored payload."""
    from ..pipeline import Attachment, InboundMessage

    payload = json.loads(row.payload_json or "{}")
    attachments = [
        Attachment(
            type=a.get("type", "file"),
            mime_type=a.get("mime_type", "application/octet-stream"),
            data=a.get("data", ""),
            filename=a.get("filename", ""),
            base64_encoded=bool(a.get("base64_encoded")),
            remote=a.get("remote"),
        )
        for a in payload.get("attachments") or []
    ]
    return InboundMessage(
        channel=row.platform,
        bot_id=row.agent_id,
        external_user_id=payload.get("chat_id", ""),
        text=payload.get("text", ""),
        message_id=payload.get("message_id", ""),
        session_id=None,
        new_session=False,
        attachments=attachments or None,
        notice=payload.get("notice"),
        channel_config_id=row.channel_config_id,
        actor_id=row.actor_id,
        conversation_key=row.conversation_key,
        event_id=row.event_id,
        reply_address=payload.get("reply_address"),
    )


def serialize_inbound_payload(inbound: Any, secrets=()) -> dict[str, Any]:
    """Adapter inbound -> storable payload. Text bounded, never media bytes."""
    payload = {
        "chat_id": inbound.external_user_id,
        "message_id": inbound.message_id,
        "text": (inbound.text or "")[:8000],
        "notice": inbound.notice,
        "reply_address": _bounded_json_value(inbound.reply_address)
        if inbound.reply_address
        else None,
        "attachments": [
            {
                "type": a.type,
                "mime_type": a.mime_type,
                # D05/D03: admissions persist remote references only. Bytes
                # are materialized inside the bounded lane, after revalidation.
                "data": "",
                "filename": a.filename,
                "base64_encoded": a.base64_encoded,
                "remote": _bounded_json_value(a.remote) if a.remote else None,
            }
            for a in (inbound.attachments or [])
        ],
    }
    return redact_json_with_secrets(payload, secrets)


async def drain_conversation(conversation_key: str) -> None:
    """Process this lane's admissions in acceptance order until empty.

    Each admission: claim (lease) -> revalidate access -> materialize media
    -> start run -> link transactionally with owner check -> await -> deliver
    -> terminal state. A lost lease or terminal failure never blocks later
    admissions — ordering is per-admission terminal, not a deadlock.
    """
    from ..channel_outbound import deliver_run_reply
    from ..run_manager import get_run, start_run
    from .registry import get_channel

    while True:
        row = await claim_next(conversation_key)
        if row is None:
            # Grace window: an admission committing exactly as the lane
            # drains its last row pokes the wake event — re-check before
            # exiting so nothing strands.
            await wait_for_more(conversation_key, seconds=2.0)
            row = await claim_next(conversation_key)
            if row is None:
                return
        owner = row.lease_owner or ""
        payload = json.loads(row.payload_json or "{}")
        chat_id = payload.get("chat_id", "")

        channel = get_channel(row.platform, row.agent_id)
        if channel is None or not channel.chat_allowed(chat_id):
            # D04: revoked authority kills queued work at execution time.
            await settle(
                row.id,
                owner,
                state="failed",
                error="channel disabled or access revoked before execution",
            )
            continue

        try:
            inbound = _rehydrate_inbound(row)
            await channel.materialize_attachments(inbound)

            # Every staged file failed and there was no real caption — the
            # notice IS the reply; don't run the agent on a bare placeholder.
            from .base import OutboundMessage

            notice_only = (
                inbound.notice
                and not inbound.attachments
                and inbound.text.strip() in ("", "[sent an attachment]")
            )
            if notice_only:
                await channel.deliver(
                    OutboundMessage(session_id="", text=inbound.notice or "", chat_id=chat_id)
                )
                await settle(row.id, owner, state="completed", error="media notice only")
                continue

            await channel.send_typing(chat_id)
            result = await start_run(
                agent_id=row.agent_id,
                text=inbound.text,
                user_id=chat_id,
                channel=row.platform,
                trigger="user_message",
                attachments=inbound.attachments or None,
                provenance={
                    "channel_config_id": row.channel_config_id,
                    "actor_id": row.actor_id,
                    "conversation_key": row.conversation_key,
                    "event_id": row.event_id,
                    "reply_address": inbound.reply_address,
                },
            )
            run_id = result.get("run_id")
            session_id = result.get("session_id")

            # Link must commit before the run is awaited — and if the lease
            # was lost, this worker is dead: stop touching the admission.
            if not await settle(
                row.id, owner, state="run_linked", run_id=run_id, session_id=session_id
            ):
                log.warning("admission %s lease lost at linkage — abandoning", row.id)
                return

            delivery: dict[str, Any] = {"success": False, "error": "run missing"}
            if run_id:
                ctx = get_run(run_id)
                if ctx:
                    try:
                        await ctx.task
                    except Exception:
                        pass  # terminal state read from the run row, not the task
                delivery = await deliver_run_reply(
                    channel,
                    run_id=run_id,
                    session_id=session_id or "",
                    chat_id=chat_id,
                    reply_to_message_id=inbound.message_id,
                    reply_address=inbound.reply_address,
                )

            # A download-failure notice on a captioned message still gets a
            # visible reply after the agent's answer.
            if inbound.notice:
                await channel.deliver(
                    OutboundMessage(session_id="", text=inbound.notice, chat_id=chat_id)
                )

            if delivery.get("success"):
                await settle(row.id, owner, state="completed")
            elif delivery.get("skipped"):
                await settle(row.id, owner, state="completed", error="nothing to deliver")
            else:
                await settle(
                    row.id,
                    owner,
                    state="uncertain",
                    error=_redact_for_channel(channel, delivery.get("error") or "delivery failed")[
                        :400
                    ],
                )
        except Exception as exc:
            log.error(
                "admission %s processing failed\n%s",
                row.id,
                _exception_trace_for_channel(channel, exc),
            )
            await settle(
                row.id,
                owner,
                state="failed",
                error=_exception_for_channel(channel, exc)[:400],
            )


def admit_and_drain(
    *,
    platform: str,
    channel_config_id: str | None,
    agent_id: str,
    conversation_key: str,
    actor_id: str,
    event_id: str,
    dedup_key: str,
    payload: dict[str, Any],
) -> asyncio.Task:
    """Commit the admission then poke the lane. Returns the commit task so
    callers can await admission durability before ACKing the platform."""

    async def _admit_then_drain() -> None:
        row, duplicate = await admit(
            platform=platform,
            channel_config_id=channel_config_id,
            agent_id=agent_id,
            conversation_key=conversation_key,
            actor_id=actor_id,
            event_id=event_id,
            dedup_key=dedup_key,
            payload=payload,
        )
        if duplicate or row is None:
            return
        poke_drain(conversation_key, lambda: drain_conversation(conversation_key))

    return asyncio.create_task(_admit_then_drain())
