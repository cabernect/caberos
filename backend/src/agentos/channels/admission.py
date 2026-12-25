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
import weakref
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..db import async_session_factory, retry_locked_transaction
from ..models.channel_admission import ChannelAdmission
from ..redaction import exception_text, redact_json_with_secrets, redact_with_secrets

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
PRUNE_INTERVAL_SECONDS = 3600
LEASE_SWEEP_SECONDS = 60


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
# Admission cap checks and inserts are one critical section in this daemon.
# Keying the primitive by running loop keeps pytest loop rotation from binding
# production state to a dead loop; production uses one gateway loop.
_admission_locks = weakref.WeakKeyDictionary()
# Lease owner -> task currently processing it. Liveness lets a long-running
# pre-link worker renew its lease; a dead/absent owner makes expired work
# recoverable without waiting for process restart.
_owner_tasks: dict[str, asyncio.Task] = {}
_last_prune_at: datetime | None = None


def _admission_write_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _admission_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _admission_locks[loop] = lock
    return lock


class AdmissionOverload(Exception):
    """Refusing admission before ACK — documented loss, never silent."""


async def _write_operator_notification(
    db,
    *,
    notification_type: str,
    severity: str,
    title: str,
    message: str,
    event_id: str,
    agent_id: str | None = None,
    entity_id: str | None = None,
    entity_type: str | None = None,
) -> None:
    from ..notifications import create_notification

    await create_notification(
        db,
        notification_type=notification_type,
        severity=severity,
        title=title,
        message=message,
        action_path="/channels",
        entity_id=entity_id,
        entity_type=entity_type,
        agent_id=agent_id,
        event_id=event_id,
    )


async def _operator_notification(
    *,
    notification_type: str,
    severity: str,
    title: str,
    message: str,
    event_id: str,
    agent_id: str | None = None,
    entity_id: str | None = None,
    entity_type: str | None = None,
) -> None:
    """Best-effort operator visibility for events without an admission row."""
    try:
        async with async_session_factory() as db:

            async def _notify() -> None:
                await _write_operator_notification(
                    db,
                    notification_type=notification_type,
                    severity=severity,
                    title=title,
                    message=message,
                    event_id=event_id,
                    agent_id=agent_id,
                    entity_id=entity_id,
                    entity_type=entity_type,
                )
                await db.commit()

            await retry_locked_transaction(_notify, db, "channel operator notification")
    except Exception:
        log.exception("channel admission operator notification failed")


async def _notify_overload(
    *,
    platform: str,
    channel_config_id: str | None,
    agent_id: str,
    reason: str,
) -> None:
    # One operator alert per channel per UTC hour; the rejecting platform
    # interaction remains the immediate user-visible path.
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat()
    await _operator_notification(
        notification_type="channel_admission_overload",
        severity="warning",
        title=f"Channel admission overloaded — {platform}",
        message=(
            f"A message was refused before acknowledgement because {reason}. "
            "The platform may retry only within its own replay policy; outside "
            "that window the event is lost rather than exactly-once."
        ),
        event_id=f"channel_admission_overload:{platform}:{channel_config_id or '-'}:{hour}",
        agent_id=agent_id,
        entity_id=channel_config_id,
        entity_type="channel",
    )


async def _write_terminal_admission_notification(db, admission_id: str, state: str) -> None:
    if state not in ("failed", "uncertain"):
        return
    row = await db.get(ChannelAdmission, admission_id)
    if row is None:
        return
    error = row.error or "no detail recorded"
    secrets: list[str] = []
    if row.channel_config_id:
        from ..models.channel_config import ChannelConfig
        from ..secret_store import decrypt

        config = await db.get(ChannelConfig, row.channel_config_id)
        if config is not None:
            secrets.append(config.webhook_secret or "")
            for encrypted in (config.encrypted_bot_token, config.encrypted_app_token):
                if encrypted:
                    try:
                        secrets.append(decrypt(encrypted))
                    except Exception:
                        pass
    error = redact_with_secrets(error, secrets)
    if state == "uncertain":
        title = f"Channel reply uncertain — {row.platform}"
        prefix = (
            "CaberOS could not prove whether the external reply was accepted. "
            "The linked run was not replayed and the uncertain reply was not automatically resent."
        )
    else:
        title = f"Channel message failed — {row.platform}"
        prefix = (
            "Accepted channel work reached a terminal failure and was not automatically retried."
        )
    await _write_operator_notification(
        db,
        notification_type=f"channel_admission_{state}",
        severity="warning" if state == "uncertain" else "error",
        title=title,
        message=f"{prefix} Detail: {error[:360]}",
        event_id=f"channel_admission_{state}:{admission_id}",
        agent_id=row.agent_id,
        entity_id=admission_id,
        entity_type="channel_admission",
    )


async def _write_restart_recovery_notification(
    db, *, uncertain_count: int, reset_count: int
) -> None:
    if not uncertain_count and not reset_count:
        return
    parts = []
    if reset_count:
        parts.append(f"{reset_count} admission(s) resumed without starting another run")
    if uncertain_count:
        parts.append(f"{uncertain_count} linked reply outcome(s) marked uncertain")
    await _write_operator_notification(
        db,
        notification_type="channel_admission_recovery",
        severity="warning" if uncertain_count else "info",
        title="Channel admission recovery after restart",
        message=(
            "; ".join(parts)
            + ". Linked agent runs were not replayed, and uncertain external "
            + "replies were not automatically resent."
        ),
        event_id=f"channel_admission_recovery:{uuid.uuid4()}",
    )


async def prune_due() -> bool:
    """Prune terminal dedup tombstones at most hourly while traffic continues.

    Startup pruning covers quiet installations; traffic-triggered pruning
    bounds growth for a gateway that stays up for months. Failures are logged
    and never make an already-committed admission look refused.
    """
    global _last_prune_at
    now = datetime.now(UTC)
    if (
        _last_prune_at is not None
        and (now - _last_prune_at).total_seconds() < PRUNE_INTERVAL_SECONDS
    ):
        return False
    _last_prune_at = now
    try:
        pruned = await prune_tombstones()
        if pruned:
            log.info("channel admission cleanup pruned %d tombstone(s)", pruned)
    except Exception:
        log.exception("channel admission tombstone cleanup failed")
    return True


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
    envelope and does nothing else. Overload raises before any commit. The
    process-local critical section keeps concurrent webhook/poll admissions
    from both observing space under a cap and then exceeding it together.
    """
    overload_reason: str | None = None
    outcome: tuple[ChannelAdmission | None, bool] | None = None
    try:
        encoded_payload = encode_payload(payload)
    except AdmissionOverload as exc:
        overload_reason = str(exc)
    if overload_reason is None:
        async with _admission_write_lock():
            async with async_session_factory() as db:
                existing = await db.scalar(
                    select(ChannelAdmission.id)
                    .where(ChannelAdmission.dedup_key == dedup_key)
                    .limit(1)
                )
                if existing is not None:
                    outcome = (None, True)
                else:
                    active_states = ["accepted", "processing", "run_linked", "delivering"]
                    backlog_count = await db.scalar(
                        select(func.count())
                        .select_from(ChannelAdmission)
                        .where(
                            ChannelAdmission.conversation_key == conversation_key,
                            ChannelAdmission.state.in_(active_states),
                        )
                    )
                    if (backlog_count or 0) >= PER_CONVERSATION_BACKLOG:
                        overload_reason = f"conversation backlog cap {PER_CONVERSATION_BACKLOG}"
                    else:
                        active_count = await db.scalar(
                            select(func.count())
                            .select_from(ChannelAdmission)
                            .where(ChannelAdmission.state.in_(active_states))
                        )
                        if (active_count or 0) >= GLOBAL_UNLINKED_CAP:
                            overload_reason = f"global admission cap {GLOBAL_UNLINKED_CAP}"

                if overload_reason is None and outcome is None:
                    row = ChannelAdmission(
                        platform=platform,
                        channel_config_id=channel_config_id,
                        agent_id=agent_id,
                        conversation_key=conversation_key,
                        actor_id=actor_id,
                        event_id=event_id,
                        dedup_key=dedup_key,
                        state="accepted",
                        payload_json=encoded_payload,
                    )

                    async def _insert_admission() -> None:
                        # Re-add inside the op — a lock rollback expunges the
                        # pending row, and only the committed attempt persists.
                        db.add(row)
                        await db.commit()

                    try:
                        await retry_locked_transaction(
                            _insert_admission, db, "admit channel message"
                        )
                    except IntegrityError:
                        await db.rollback()
                        outcome = (None, True)
                    else:
                        outcome = (row, False)

    if overload_reason is not None:
        await _notify_overload(
            platform=platform,
            channel_config_id=channel_config_id,
            agent_id=agent_id,
            reason=overload_reason,
        )
        raise AdmissionOverload(overload_reason)
    if outcome is None:  # defensive; the branches above always set it
        raise RuntimeError("admission critical section produced no outcome")
    row, duplicate = outcome
    if not duplicate:
        await prune_due()
    return row, duplicate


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


async def _recover_expired_leases(db, conversation_key: str) -> int:
    """Recover or renew expired pre-link leases for one conversation lane.

    An owner task that is still alive is authoritative proof the worker did
    not crash, so its lease is renewed. A dead/unknown owner is safe to
    recover. If it created a run in the crash window before linkage, exact
    event/conversation adoption binds that run instead of starting another.
    """
    from ..models.run import Run

    now = datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(ChannelAdmission).where(
                    ChannelAdmission.conversation_key == conversation_key,
                    ChannelAdmission.state == "processing",
                    ChannelAdmission.lease_expires_at.is_not(None),
                    ChannelAdmission.lease_expires_at <= now,
                )
            )
        )
        .scalars()
        .all()
    )
    recovered = 0
    for row in rows:
        owner = row.lease_owner or ""
        owner_task = _owner_tasks.get(owner)
        if owner_task is not None and not owner_task.done():
            row.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
            continue

        run = None
        if row.event_id:
            run = (
                await db.execute(
                    select(Run)
                    .where(
                        Run.event_id == row.event_id,
                        Run.conversation_key == row.conversation_key,
                        Run.agent_id == row.agent_id,
                    )
                    .order_by(Run.started_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        if run is not None:
            row.run_id = run.id
            row.session_id = run.session_id
        row.state = "accepted"
        row.lease_owner = None
        row.lease_expires_at = None
        recovered += 1
        log.warning("recovered expired admission lease for %s", row.id)
    return recovered


async def claim_next(conversation_key: str) -> ChannelAdmission | None:
    """Claim the oldest accepted admission for this lane with a lease.

    Owner-bound: later state transitions must carry the same owner token,
    so a cancelled loser cannot settle another worker's admission.
    """
    owner = uuid.uuid4().hex
    lease_until = datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS)
    async with async_session_factory() as db:

        async def _claim() -> ChannelAdmission | None:
            # The whole recover→select→lease→commit span re-runs on a lock
            # retry — recovery is conditional UPDATEs and the claim select
            # is deterministic, so only the committed attempt persists.
            await _recover_expired_leases(db, conversation_key)
            row = (
                await db.execute(
                    select(ChannelAdmission)
                    .where(
                        ChannelAdmission.conversation_key == conversation_key,
                        or_(
                            ChannelAdmission.state == "accepted",
                            # A restarted run-linked row has its dead lease
                            # cleared. That state proves delivery had not
                            # begun, so this lane may finish the
                            # already-linked run before newer work.
                            (ChannelAdmission.state == "run_linked")
                            & ChannelAdmission.lease_owner.is_(None),
                        ),
                    )
                    .order_by(ChannelAdmission.created_at)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is None:
                # Lease recovery above may have renewed a live owner's lease
                # even when no accepted row is claimable; that recovery must
                # commit.
                await db.commit()
                return None
            row.state = "processing"
            row.lease_owner = owner
            row.lease_expires_at = lease_until
            await db.commit()
            return row

        row = await retry_locked_transaction(_claim, db, "claim channel admission")
        if row is None:
            return None
        task = asyncio.current_task()
        if task is not None:
            _owner_tasks[owner] = task

            def _drop_owner(done: asyncio.Task, *, owner_token: str = owner) -> None:
                if _owner_tasks.get(owner_token) is done:
                    _owner_tasks.pop(owner_token, None)

            task.add_done_callback(_drop_owner)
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

        async def _settle() -> bool:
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
            succeeded = result.rowcount == 1
            if succeeded:
                try:
                    await _write_terminal_admission_notification(db, admission_id, state)
                except Exception:
                    # Terminal admission truth must not roll back because the
                    # operator-visible projection failed.
                    log.exception("channel admission terminal notification failed")
            await db.commit()
            return succeeded

        succeeded = await retry_locked_transaction(_settle, db, "settle admission")
    if succeeded:
        # Only retire liveness after the transition is durable. A failed
        # commit must not make a still-active worker look like a dead owner.
        _owner_tasks.pop(owner, None)
    return succeeded


async def lane_idle(conversation_key: str) -> bool:
    """True when no nonterminal work remains for the lane."""
    async with async_session_factory() as db:
        row = (
            await db.execute(
                select(ChannelAdmission.id)
                .where(
                    ChannelAdmission.conversation_key == conversation_key,
                    ChannelAdmission.state.in_(
                        ["accepted", "processing", "run_linked", "delivering"]
                    ),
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

    State is precise about whether delivery could have started:

    - ``processing`` rows had not reached delivery; reset them to ``accepted``.
    - ``run_linked`` rows had a linked run but had not entered reply dispatch;
      clear their dead leases and leave them resumable so recovery can finish
      that exact run without starting another one.
    - ``delivering`` rows may have dispatched some or all of the external reply;
      mark them ``uncertain`` and never blind-resend them.
    """
    async with async_session_factory() as db:

        async def _recover() -> tuple[int, int]:
            delivering_ids = list(
                (
                    await db.execute(
                        select(ChannelAdmission.id).where(ChannelAdmission.state == "delivering")
                    )
                )
                .scalars()
                .all()
            )
            uncertain = await db.execute(
                update(ChannelAdmission)
                .where(ChannelAdmission.state == "delivering")
                .values(
                    state="uncertain",
                    error="interrupted during reply delivery",
                    lease_owner=None,
                )
            )
            reset = await db.execute(
                update(ChannelAdmission)
                .where(ChannelAdmission.state == "processing")
                .values(state="accepted", lease_owner=None, lease_expires_at=None)
            )
            linked = await db.execute(
                update(ChannelAdmission)
                .where(ChannelAdmission.state == "run_linked")
                .values(lease_owner=None, lease_expires_at=None)
            )
            reset_count = (reset.rowcount or 0) + (linked.rowcount or 0)
            uncertain_count = uncertain.rowcount or 0
            count = reset_count + uncertain_count
            for admission_id in delivering_ids:
                try:
                    # The aggregate restart summary says recovery happened;
                    # the per-admission row is what lets the operator identify
                    # which external reply must be checked manually.
                    await _write_terminal_admission_notification(db, admission_id, "uncertain")
                except Exception:
                    log.exception("channel admission restart uncertainty notification failed")
            if count:
                try:
                    await _write_restart_recovery_notification(
                        db,
                        uncertain_count=uncertain_count,
                        reset_count=reset_count,
                    )
                except Exception:
                    log.exception("channel admission recovery notification failed")
            await db.commit()
            return reset_count, uncertain_count

        # The whole recovery re-runs on a lock retry — every write is a
        # state-conditional UPDATE or a notification insert, both safe to
        # re-apply after rollback.
        reset_count, uncertain_count = await retry_locked_transaction(
            _recover, db, "recover interrupted admissions"
        )
        count = reset_count + uncertain_count
        if count:
            log.warning(
                "channel admission recovery: %d reset/resumable, %d uncertain",
                reset_count,
                uncertain_count,
            )
    return count


async def adopt_orphaned_links() -> int:
    """Bind runs created in the crash window before the admission-link commit.

    The drain cannot have started delivery before that commit, so an exact
    event/conversation match is safe to finish through the normal lane. The
    row intentionally stays ``accepted``; unlike a pre-crash ``run_linked``
    row, this state proves delivery had not begun and therefore does not
    become an automatic resend of an uncertain result.
    """
    from ..models.run import Run

    async with async_session_factory() as db:

        async def _adopt() -> int:
            adopted = 0
            rows = (
                (
                    await db.execute(
                        select(ChannelAdmission)
                        .where(
                            ChannelAdmission.state == "accepted",
                            ChannelAdmission.run_id.is_(None),
                        )
                        .order_by(ChannelAdmission.created_at)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                if not row.event_id:
                    continue
                run = (
                    await db.execute(
                        select(Run)
                        .where(
                            Run.event_id == row.event_id,
                            Run.conversation_key == row.conversation_key,
                            Run.agent_id == row.agent_id,
                        )
                        .order_by(Run.started_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if run is None:
                    continue
                row.run_id = run.id
                row.session_id = run.session_id
                adopted += 1
            await db.commit()
            return adopted

        # Re-selects and re-links inside the retry — rollback discards the
        # prior attempt's row mutations, so the whole scan re-runs.
        adopted = await retry_locked_transaction(_adopt, db, "adopt orphaned links")
    if adopted:
        log.warning("channel admission recovery adopted %d pre-link run(s)", adopted)
    return adopted


async def resume_expired_lease_lanes() -> int:
    """Maintain expired pre-link leases and poke lanes with recoverable work.

    The owner-task liveness check runs here, not only when a lane happens to
    claim again: a live busy owner is renewed; a dead owner's row is exact-run
    adopted/reset and its lane is restarted. Runtime recovery therefore does
    not depend on another message arriving in the same chat.
    """
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        keys = (
            (
                await db.execute(
                    select(ChannelAdmission.conversation_key)
                    .where(
                        ChannelAdmission.state == "processing",
                        ChannelAdmission.lease_expires_at.is_not(None),
                        ChannelAdmission.lease_expires_at <= now,
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )

    recovered_keys: list[str] = []
    for key in keys:
        async with async_session_factory() as db:

            async def _maintain() -> int:
                recovered = await _recover_expired_leases(db, key)
                await db.commit()
                return recovered

            recovered = await retry_locked_transaction(
                _maintain, db, "resume expired admission leases"
            )
        if recovered:
            poke_drain(key, lambda key=key: drain_conversation(key))
            recovered_keys.append(key)
    if recovered_keys:
        log.warning("channel admission lease maintenance recovered %d lane(s)", len(recovered_keys))
    return len(recovered_keys)


async def resume_accepted_lanes() -> int:
    """Restart drain lanes for accepted/not-yet-delivering linked admissions."""
    async with async_session_factory() as db:
        keys = (
            (
                await db.execute(
                    select(ChannelAdmission.conversation_key)
                    .where(ChannelAdmission.state.in_(["accepted", "run_linked"]))
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
    for key in keys:
        poke_drain(key, lambda key=key: drain_conversation(key))
    if keys:
        log.warning("channel admission recovery resumed %d conversation lane(s)", len(keys))
    return len(keys)


async def prune_tombstones() -> int:
    """Drop terminal admissions older than the replay-retention window."""
    cutoff = datetime.now(UTC) - timedelta(hours=TOMBSTONE_HOURS)
    async with async_session_factory() as db:

        async def _prune() -> int:
            rows = (
                (
                    await db.execute(
                        select(ChannelAdmission).where(
                            ChannelAdmission.state.in_(
                                [
                                    "completed",
                                    "failed",
                                    "uncertain",
                                    "consumed_decision",
                                ]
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

        # Re-selects inside the retry — rollback restores the rows the
        # failed attempt deleted, so the prune scan re-runs cleanly.
        return await retry_locked_transaction(_prune, db, "prune admission tombstones")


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


async def _persisted_run_status(run_id: str) -> str | None:
    from ..models.run import Run

    async with async_session_factory() as db:
        return await db.scalar(select(Run.status).where(Run.id == run_id).limit(1))


def _admission_access(extra_config: str | None) -> tuple[bool, frozenset[str] | None] | None:
    try:
        extra = json.loads(extra_config or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(extra, dict):
        return None
    allowed = extra.get("allowed_chat_ids")
    if allowed is None:
        return True, None
    if not isinstance(allowed, list):
        return None
    return True, frozenset(str(item) for item in allowed)


async def _admission_config_snapshot(
    row: ChannelAdmission,
) -> tuple[str, str, frozenset[str] | None] | None:
    from ..models.channel_config import ChannelConfig

    if not row.channel_config_id:
        return None
    async with async_session_factory() as db:
        config = await db.get(ChannelConfig, row.channel_config_id)
        if config is None:
            return None
        if not config.enabled or config.platform != row.platform or config.agent_id != row.agent_id:
            return None
        access = _admission_access(config.extra_config)
        if access is None:
            return None
        return config.platform, config.agent_id, access[1]


def _admission_registry_channel(row: ChannelAdmission) -> Any | None:
    from .registry import get_channel

    channel = get_channel(row.platform, row.agent_id)
    if channel is None or getattr(channel, "channel_config_id", None) != row.channel_config_id:
        return None
    return channel


async def _authorized_channel(row: ChannelAdmission, chat_id: str) -> Any | None:
    """Current owning config + registry object, or None when authority is gone."""
    for _ in range(3):
        snapshot = await _admission_config_snapshot(row)
        if snapshot is None:
            return None
        channel = _admission_registry_channel(row)
        if channel is None:
            return None
        allowed = snapshot[2]
        if allowed is None:
            return channel
        verifier = getattr(channel, "chat_allowed_verified", None)
        if verifier is None:
            return None
        if not await verifier(chat_id, allowed):
            return None
        post_snapshot = await _admission_config_snapshot(row)
        post_channel = _admission_registry_channel(row) if post_snapshot is not None else None
        if post_snapshot == snapshot and post_channel is channel:
            return channel
    return None


async def drain_conversation(conversation_key: str) -> None:
    """Process this lane's admissions in acceptance order until empty.

    Each admission: claim (lease) -> revalidate access -> materialize media
    -> start run -> link transactionally with owner check -> await -> deliver
    -> terminal state. A lost lease or terminal failure never blocks later
    admissions — ordering is per-admission terminal, not a deadlock.
    """
    from ..channel_outbound import deliver_run_reply
    from ..run_manager import get_run, start_run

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

        channel = await _authorized_channel(row, chat_id)
        if channel is None:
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
                if not await settle(row.id, owner, state="delivering"):
                    log.warning("admission %s lease lost before notice delivery", row.id)
                    return
                channel = await _authorized_channel(row, chat_id)
                if channel is None:
                    await settle(
                        row.id,
                        owner,
                        state="failed",
                        error="channel disabled or access revoked before delivery",
                    )
                    continue
                notice_delivery = await channel.deliver(
                    OutboundMessage(session_id="", text=inbound.notice or "", chat_id=chat_id)
                )
                if notice_delivery.get("success"):
                    await settle(row.id, owner, state="completed", error="media notice only")
                else:
                    await settle(
                        row.id,
                        owner,
                        state="uncertain",
                        error=_redact_for_channel(
                            channel, notice_delivery.get("error") or "media notice delivery failed"
                        )[:400],
                    )
                continue

            if row.run_id:
                # Recovery adopted a run created before the pre-restart link
                # commit. Delivery had not begun, so finishing that exact run
                # is safe; starting another run would duplicate the work.
                run_id = row.run_id
                session_id = row.session_id
            else:
                channel = await _authorized_channel(row, chat_id)
                if channel is None:
                    await settle(
                        row.id,
                        owner,
                        state="failed",
                        error="channel disabled or access revoked before execution",
                    )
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

            if not run_id:
                await settle(
                    row.id,
                    owner,
                    state="failed",
                    error="run start returned no durable run id; admission was not replayed",
                )
                continue

            # Link must commit before the run is awaited — and if the lease
            # was lost, this worker is dead: stop touching the admission.
            if not await settle(
                row.id, owner, state="run_linked", run_id=run_id, session_id=session_id
            ):
                log.warning("admission %s lease lost at linkage — abandoning", row.id)
                return

            run_status: str | None = None
            if run_id:
                ctx = get_run(run_id)
                if ctx:
                    try:
                        # Shield the run: cancelling/shutting down a delivery
                        # lane must not cancel the linked agent run through
                        # task-await propagation.
                        await asyncio.shield(ctx.task)
                    except asyncio.CancelledError:
                        # Operator Stop cancels the run task, not this drain
                        # lane. A lane cancellation must still propagate.
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                    except Exception:
                        pass  # terminal state read from the context/row, not the task
                    run_status = ctx.status
                else:
                    run_status = await _persisted_run_status(run_id)

            if not run_id or run_status is None:
                await settle(
                    row.id,
                    owner,
                    state="failed",
                    error="linked run is missing; admission was not replayed",
                )
                continue
            if run_status != "completed":
                await settle(
                    row.id,
                    owner,
                    state="failed",
                    error=f"linked run ended {run_status}; admission was not replayed",
                )
                continue

            # From this transition onward a crash is reply-dispatch ambiguity.
            # Before it, run_linked proves delivery had not begun and restart
            # recovery may safely finish the already-linked run's outcome.
            if not await settle(row.id, owner, state="delivering"):
                log.warning("admission %s lease lost before delivery — abandoning", row.id)
                return

            channel = await _authorized_channel(row, chat_id)
            if channel is None:
                await settle(
                    row.id,
                    owner,
                    state="failed",
                    error="channel disabled or access revoked before delivery",
                )
                continue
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
            notice_failed = None
            if inbound.notice:
                notice_delivery = await channel.deliver(
                    OutboundMessage(session_id="", text=inbound.notice, chat_id=chat_id)
                )
                if not notice_delivery.get("success"):
                    notice_failed = _redact_for_channel(
                        channel, notice_delivery.get("error") or "media notice delivery failed"
                    )[:300]

            if notice_failed:
                await settle(
                    row.id,
                    owner,
                    state="uncertain",
                    error=f"reply sent but media notice outcome uncertain: {notice_failed}"[:400],
                )
            else:
                file_errors = delivery.get("file_errors") or {}
                file_parts = [
                    part for part in delivery.get("parts") or [] if part.get("kind") == "file"
                ]
                file_failed = bool(file_errors) or any(
                    part.get("status") == "failed" for part in file_parts
                )
                file_uncertain = any(part.get("status") == "uncertain" for part in file_parts)
                if delivery.get("success") and not file_failed and not file_uncertain:
                    await settle(row.id, owner, state="completed")
                elif delivery.get("skipped") and not file_failed and not file_uncertain:
                    await settle(row.id, owner, state="completed", error="nothing to deliver")
                else:
                    file_error = "; ".join(str(error) for error in file_errors.values())
                    delivery_error = _redact_for_channel(
                        channel,
                        f"selected file delivery failed: {file_error}"
                        if file_error
                        else delivery.get("error") or "delivery failed",
                    )[:400]
                    part_uncertain = any(
                        part.get("status") == "uncertain" for part in delivery.get("parts") or []
                    )
                    if delivery.get("uncertain") or part_uncertain:
                        await settle(row.id, owner, state="uncertain", error=delivery_error)
                    else:
                        await settle(row.id, owner, state="failed", error=delivery_error)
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
