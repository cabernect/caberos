"""Scheduler v2 — persistent, policy-driven schedules (W8).

One tick loop materializes occurrences from persisted ``next_fire_at``
instants, so restart/sleep recovery is a DB read, not in-memory guesswork.
Each occurrence pins the schedule revision it was launched with; edits
create new revisions and never mutate active work.

Trigger kinds: once | interval | cron (IANA timezone stored separately —
croniter computes aware instants; DST ambiguous/nonexistent wall times
collapse to one execution each).

Policies:
  missed:  skip | run_once | catch_up   — what a late engine does with a gap
  overlap: skip | queue | cancel_previous | allow_parallel
  failure: no_retry | bounded_retry(max_attempts, backoff_seconds)

The agent heartbeat is a facade over a managed Schedule (managed="heartbeat")
— the existing /api/scheduler/heartbeat endpoints and UI keep working.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import db as _db_module
from .agent_service import get_active_config, get_agent
from .models.schedule import Schedule, ScheduleOccurrence, ScheduleRevision
from .redaction import exception_text


# runner is resolved lazily: capabilities.tools.schedule (loaded via
# pipeline → builtin) reuses this module, and an eager runner import here
# would close an import cycle back into pipeline. The module-level wrapper
# keeps ``scheduler.run_agent`` patchable in tests.
async def run_agent(*args, **kwargs):
    from .runner import run_agent as _impl

    return await _impl(*args, **kwargs)


log = logging.getLogger("agentos.scheduler")

TICK_SECONDS = 15.0
CATCH_UP_MAX = 25  # cap materialized missed occurrences per sweep
DEFAULT_TZ = "UTC"

_main_task: asyncio.Task | None = None
_running_tasks: dict[str, asyncio.Task] = {}  # occurrence_id -> run task


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(dt: datetime) -> datetime:
    """SQLite reads DateTime back naive; instants here are always UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def canonical_config(cfg: dict) -> str:
    return json.dumps(cfg, sort_keys=True, separators=(",", ":"))


def _content_hash(cfg: dict) -> str:
    return hashlib.sha256(canonical_config(cfg).encode()).hexdigest()


def _rev_config(rev: ScheduleRevision) -> dict:
    return json.loads(rev.config)


def default_policies() -> dict:
    """The spec's safe defaults: run-once after resume, skip overlap, bounded retry."""
    return {
        "missed": "run_once",
        "overlap": "skip",
        "failure": {"mode": "no_retry", "max_attempts": 0, "backoff_seconds": 60},
    }


def build_revision_config(
    *,
    trigger: dict,
    task_prompt: str,
    policies: dict | None = None,
    auto_approve: list[str] | None = None,
    max_cost: float | None = None,
    plan_revision_id: str | None = None,
    model_override: dict | None = None,
    skill: str | None = None,
    result_destination: dict | None = None,
) -> dict:
    """Normalize a schedule spec into the canonical revision config.

    Shared by the operator API and the mediated schedule tools (W5) so a
    proposal approved through conversation persists byte-identical config —
    no HTTP hop, no duplicated shape logic.
    """
    merged_policies = default_policies()
    if policies:
        merged_policies.update({k: v for k, v in policies.items() if v is not None})
        if isinstance(merged_policies.get("failure"), dict):
            merged_failure = {**default_policies()["failure"], **merged_policies["failure"]}
            merged_policies["failure"] = merged_failure
    return {
        "trigger": {k: v for k, v in dict(trigger).items() if v is not None},
        "task_prompt": task_prompt,
        "policies": merged_policies,
        "auto_approve": list(auto_approve or []),
        "limits": {"max_cost": max_cost},
        "plan_revision_id": plan_revision_id,
        "model_override": model_override,
        "skill": skill,
        "result_destination": result_destination,
    }


async def validate_result_destination(
    db: AsyncSession, agent_id: str, dest: dict | None
) -> str | None:
    """Validate a ``result_destination`` for a schedule owned by ``agent_id``.

    Returns an error string, or None when valid. The destination must name an
    enabled ChannelConfig belonging to the same agent, and the chat must pass
    the channel's inbound access policy — an open channel accepts any chat ID,
    a restricted channel only its allow-list. Delivery never widens who the
    channel talks to.
    """
    if dest is None:
        return None
    if not isinstance(dest, dict):
        return "result_destination must be an object"
    file_policy = dest.get("file_policy")
    if file_policy is not None and file_policy != "selected":
        return "result_destination.file_policy must be 'selected' when present"
    channel_config_id = str(dest.get("channel_config_id") or "")
    chat_id = str(dest.get("chat_id") or "")
    if not channel_config_id or not chat_id:
        return "result_destination needs channel_config_id and chat_id"
    if ":" in chat_id:
        return (
            "result_destination chat_id must be the platform-native chat/channel ID — "
            "put thread or reply routing in reply_address, not a composite conversation key"
        )

    reply_address = dest.get("reply_address")
    if reply_address is not None:
        if not isinstance(reply_address, dict):
            return "result_destination.reply_address must be an object"
        allowed_reply_keys = {"chat_id", "thread_id", "reply_to_message_id"}
        for key, value in reply_address.items():
            if key not in allowed_reply_keys:
                return f"result_destination.reply_address.{key} is not supported"
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                return f"result_destination.reply_address.{key} must be a string"
            if not str(value).strip() or len(str(value)) > 255:
                return (
                    f"result_destination.reply_address.{key} must be non-empty "
                    "and at most 255 chars"
                )
        if str(reply_address.get("chat_id") or chat_id) != chat_id:
            return "result_destination.reply_address.chat_id must match chat_id"

    from .models.channel_config import ChannelConfig

    cfg = await db.get(ChannelConfig, channel_config_id)
    if cfg is None or not cfg.enabled or cfg.agent_id != agent_id:
        return "result_destination channel not found, disabled, or owned by another agent"
    from .channels.decisions import schedule_chat_may_deliver

    if not schedule_chat_may_deliver(cfg.platform, cfg.extra_config, chat_id):
        if cfg.platform == "slack":
            return (
                "slack result_destination requires an explicitly allowed chat_id "
                "in the channel's allowed_chat_ids"
            )
        return (
            "result_destination chat_id is not in the channel's allowed_chat_ids "
            "(channel settings) — delivery never targets unlisted chats"
        )
    if file_policy == "selected":
        # W6: file delivery requires a channel that actually implements it —
        # the flag is the audited support matrix, not an assumption.
        from .channels.registry import _channel_classes

        cls = _channel_classes.get(cfg.platform)
        if cls is None or not getattr(cls, "supports_outbound_files", False):
            return (
                f"{cfg.platform} does not support file delivery — "
                "file_policy 'selected' requires a channel with outbound file support"
            )
    return None


def validate_config(cfg: dict) -> list[str]:
    """Return validation errors for a revision config; [] means valid."""
    errors: list[str] = []
    trigger = cfg.get("trigger") or {}
    kind = trigger.get("kind")
    if kind == "once":
        try:
            at = datetime.fromisoformat(str(trigger.get("at", "")).replace("Z", "+00:00"))
            _as_utc(at)
        except ValueError:
            errors.append("trigger.at must be an ISO-8601 datetime")
    elif kind == "interval":
        secs = trigger.get("every_seconds")
        if not isinstance(secs, (int, float)) or secs < 60:
            errors.append("trigger.every_seconds must be a number >= 60")
    elif kind == "cron":
        expr = str(trigger.get("cron") or "")
        if not croniter.is_valid(expr):
            errors.append(f"invalid cron expression: {expr!r}")
    else:
        errors.append("trigger.kind must be once|interval|cron")

    tz_name = trigger.get("timezone") or DEFAULT_TZ
    try:
        ZoneInfo(str(tz_name))
    except Exception:
        errors.append(f"unknown timezone: {tz_name!r}")

    policies = cfg.get("policies") or {}
    if policies.get("missed") not in ("skip", "run_once", "catch_up", None):
        errors.append("policies.missed must be skip|run_once|catch_up")
    if policies.get("overlap") not in ("skip", "queue", "cancel_previous", "allow_parallel", None):
        errors.append("policies.overlap must be skip|queue|cancel_previous|allow_parallel")
    failure = policies.get("failure") or {}
    if failure.get("mode") not in ("no_retry", "bounded_retry", None):
        errors.append("policies.failure.mode must be no_retry|bounded_retry")
    if failure.get("mode") == "bounded_retry":
        if int(failure.get("max_attempts") or 0) < 1:
            errors.append("policies.failure.max_attempts must be >= 1 for bounded_retry")

    if not str(cfg.get("task_prompt") or "").strip():
        errors.append("task_prompt is required")
    return errors


# -- trigger math -------------------------------------------------------------


def next_fire(trigger: dict, after: datetime) -> datetime | None:
    """Next UTC instant strictly after ``after`` for the given trigger."""
    after = _as_utc(after)
    kind = trigger.get("kind")
    if kind == "once":
        at = _as_utc(datetime.fromisoformat(str(trigger["at"]).replace("Z", "+00:00")))
        return at if at > after else None
    if kind == "interval":
        return after + _interval_delta(trigger)
    if kind == "cron":
        tz = ZoneInfo(str(trigger.get("timezone") or DEFAULT_TZ))
        itr = croniter(str(trigger["cron"]), after.astimezone(tz))
        nxt = itr.get_next(datetime)
        # DST semantics: a nonexistent wall time fires once at the first valid
        # instant after the gap (croniter shifts forward). An ambiguous wall
        # time must also execute only once — croniter yields both fold instants,
        # so if the candidate has the same local wall-clock time as the anchor
        # we are on the fold's second pass: skip to the following instant.
        if nxt.astimezone(tz).replace(tzinfo=None) == after.astimezone(tz).replace(tzinfo=None):
            nxt = itr.get_next(datetime)
        return _as_utc(nxt)
    return None


def _interval_delta(trigger: dict):
    return timedelta(seconds=float(trigger["every_seconds"]))


def preview_occurrences(trigger: dict, count: int = 5, after: datetime | None = None) -> list[str]:
    """Compute upcoming UTC instants for the preview/DST-check API."""
    out: list[str] = []
    cursor = _as_utc(after) if after else _now()
    for _ in range(count):
        nxt = next_fire(trigger, cursor)
        if nxt is None:
            break
        out.append(nxt.isoformat())
        cursor = nxt
    return out


# -- revision helpers ---------------------------------------------------------


async def write_revision(
    db: AsyncSession, schedule: Schedule, cfg: dict, change_summary: str | None = None
) -> ScheduleRevision:
    """Append a new immutable revision and point the schedule at it."""
    result = await db.execute(
        select(func.max(ScheduleRevision.revision_number)).where(
            ScheduleRevision.schedule_id == schedule.id
        )
    )
    number = (result.scalar() or 0) + 1
    rev = ScheduleRevision(
        schedule_id=schedule.id,
        revision_number=number,
        content_hash=_content_hash(cfg),
        change_summary=change_summary,
        config=canonical_config(cfg),
    )
    db.add(rev)
    await db.flush()
    schedule.current_revision_id = rev.id
    await db.flush()
    return rev


async def current_revision(db: AsyncSession, schedule: Schedule) -> ScheduleRevision | None:
    if not schedule.current_revision_id:
        return None
    result = await db.execute(
        select(ScheduleRevision).where(ScheduleRevision.id == schedule.current_revision_id)
    )
    return result.scalar_one_or_none()


async def get_managed_heartbeat(db: AsyncSession, agent_id: str) -> Schedule | None:
    result = await db.execute(
        select(Schedule).where(Schedule.agent_id == agent_id, Schedule.managed == "heartbeat")
    )
    return result.scalar_one_or_none()


async def sync_heartbeat_schedule(db: AsyncSession, agent_id: str) -> Schedule:
    """Materialize/maintain the managed schedule backing an agent's heartbeat.

    The heartbeat config on AgentConfig stays the authoring surface; this
    projects it onto the schedule engine so one engine owns all timing.
    """
    config = await get_active_config(db, agent_id)
    if config is None:
        raise ValueError(f"Agent not found: {agent_id}")
    hb = config.heartbeat

    cfg = {
        "trigger": {"kind": "interval", "every_seconds": max(60, hb.interval_minutes * 60)},
        "task_prompt": hb.task_prompt,
        "policies": default_policies(),
        "auto_approve": [],
        "limits": {"max_cost": hb.max_cost_per_heartbeat},
    }

    sched = await get_managed_heartbeat(db, agent_id)
    is_new = sched is None
    trigger_changed = is_new
    if is_new:
        sched = Schedule(
            agent_id=agent_id, name="Heartbeat", enabled=hb.enabled, managed="heartbeat"
        )
        db.add(sched)
        await db.flush()
        await write_revision(db, sched, cfg, change_summary="heartbeat config")
    else:
        rev = await current_revision(db, sched)
        if rev is None or _content_hash(_rev_config(rev)) != _content_hash(cfg):
            trigger_changed = rev is not None and _rev_config(rev).get("trigger") != cfg["trigger"]
            await write_revision(db, sched, cfg, change_summary="heartbeat config")
        sched.enabled = hb.enabled

    if sched.enabled:
        # Re-anchor only on create, trigger change, or a lost instant — a
        # restart must keep the persisted fire time so the missed-run sweep
        # sees the true gap.
        if trigger_changed or sched.next_fire_at is None:
            sched.next_fire_at = next_fire(cfg["trigger"], _now())
    else:
        sched.next_fire_at = None
    await db.flush()
    return sched


# -- engine -------------------------------------------------------------------


async def start_scheduler() -> None:
    global _main_task
    for step in (_migrate_heartbeats, _reconcile_stale_occurrences, _sweep_missed):
        try:
            await step()
        except Exception:
            log.exception("scheduler startup step %s failed", step.__name__)
    _main_task = asyncio.create_task(_loop())
    log.info("Scheduler started")


async def stop_scheduler() -> None:
    global _main_task
    for task in _running_tasks.values():
        if not task.done():
            task.cancel()
    if _main_task and not _main_task.done():
        _main_task.cancel()
        try:
            await _main_task
        except asyncio.CancelledError:
            pass
    _running_tasks.clear()
    log.info("Scheduler stopped")


async def _migrate_heartbeats() -> None:
    """Project enabled heartbeat configs onto managed schedules at startup."""
    from .models.agent import Agent

    async with _db_module.async_session_factory() as db:

        async def _op() -> None:
            result = await db.execute(select(Agent).where(Agent.enabled))
            for agent in result.scalars().all():
                config = await get_active_config(db, agent.id)
                if config is None:
                    continue
                # Every agent gets a managed heartbeat projection (disabled rows
                # included) — the Schedules surface lists all agents, matching the
                # heartbeat tab's mental model. Sync is content-hash-gated: a no-op
                # when unchanged, so the persisted next_fire_at survives for the
                # missed-run sweep.
                await sync_heartbeat_schedule(db, agent.id)
            await db.commit()

        await _db_module.retry_locked_transaction(_op, db, "migrate heartbeats")


async def _reconcile_stale_occurrences() -> None:
    """A dead process leaves running occurrences orphaned — close them honestly."""
    async with _db_module.async_session_factory() as db:

        async def _op() -> int:
            result = await db.execute(
                select(ScheduleOccurrence).where(ScheduleOccurrence.status == "running")
            )
            stale = result.scalars().all()
            for occ in stale:
                occ.status = "cancelled"
                occ.finished_at = _now()
                restart_reason = "Gateway restarted during execution"
                occ.error = f"{occ.error}; {restart_reason}" if occ.error else restart_reason
            if stale:
                await db.commit()
            return len(stale)

        reconciled = await _db_module.retry_locked_transaction(
            _op, db, "reconcile stale occurrences"
        )
        if reconciled:
            log.info("Reconciled %d stale running occurrence(s)", reconciled)


async def _loop() -> None:
    while True:
        try:
            await _tick(_now())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Scheduler tick failed")
        await asyncio.sleep(TICK_SECONDS)


async def _tick(now: datetime) -> None:
    # Two-phase: mutate + commit first, then spawn run tasks — _execute reads
    # its occurrence in a fresh session, so the rows must be committed first.
    # The whole mutation runs inside one lock-retried transaction; the
    # launch list is built inside the op and returned, so a retry can never
    # double-append an occurrence.
    async with _db_module.async_session_factory() as db:

        async def _op() -> list[str]:
            launch_ids: list[str] = []
            # 1. Drain due queued occurrences whose schedule has no running
            #    work. Retries queue with a future scheduled_for (backoff) —
            #    the time filter keeps them parked until their instant.
            result = await db.execute(
                select(ScheduleOccurrence)
                .where(
                    ScheduleOccurrence.status == "queued",
                    ScheduleOccurrence.scheduled_for <= now,
                )
                .order_by(ScheduleOccurrence.scheduled_for)
            )
            for occ in result.scalars().all():
                if await _running_occurrence(db, occ.schedule_id) is not None:
                    continue
                occ.status = "running"
                occ.started_at = now
                launch_ids.append(occ.id)

            # 2. Fire due schedules
            result = await db.execute(
                select(Schedule).where(
                    Schedule.enabled.is_(True),
                    Schedule.next_fire_at.is_not(None),
                    Schedule.next_fire_at <= now,
                )
            )
            for sched in result.scalars().all():
                occ = await _fire_due(db, sched, now)
                if occ is not None:
                    launch_ids.append(occ.id)
            await db.commit()
            return launch_ids

        launch_ids = await _db_module.retry_locked_transaction(_op, db, "scheduler tick")

    for occ_id in launch_ids:
        _launch(occ_id)


async def _running_occurrence(db: AsyncSession, schedule_id: str) -> ScheduleOccurrence | None:
    result = await db.execute(
        select(ScheduleOccurrence).where(
            ScheduleOccurrence.schedule_id == schedule_id,
            ScheduleOccurrence.status == "running",
        )
    )
    return result.scalars().first()


async def _open_occurrence(db: AsyncSession, schedule_id: str) -> ScheduleOccurrence | None:
    result = await db.execute(
        select(ScheduleOccurrence)
        .where(
            ScheduleOccurrence.schedule_id == schedule_id,
            ScheduleOccurrence.status.in_(("queued", "running")),
        )
        .order_by(ScheduleOccurrence.status.desc())  # running before queued
    )
    return result.scalars().first()


async def _fire_due(db: AsyncSession, sched: Schedule, now: datetime) -> ScheduleOccurrence | None:
    """Handle one schedule whose next_fire_at is due. Returns the occurrence
    to launch, or None when the overlap policy consumed the instant."""
    rev = await current_revision(db, sched)
    if rev is None:
        sched.next_fire_at = None
        return None
    cfg = _rev_config(rev)
    trigger = cfg["trigger"]
    policies = {**default_policies(), **(cfg.get("policies") or {})}
    due_instant = _as_utc(sched.next_fire_at)

    open_occ = await _open_occurrence(db, sched.id)
    if open_occ is not None:
        mode = policies["overlap"]
        if mode == "skip":
            await _record_occurrence(db, sched, rev, due_instant, status="skipped_overlap")
            sched.next_fire_at = next_fire(trigger, due_instant)
            return None
        if mode == "queue":
            await _record_occurrence(db, sched, rev, due_instant, status="queued")
            sched.next_fire_at = next_fire(trigger, due_instant)
            return None
        if mode == "cancel_previous":
            await _cancel_occurrence(db, open_occ)
        # allow_parallel falls through to firing

    occ = await _record_occurrence(db, sched, rev, due_instant, status="running")
    occ.started_at = now
    sched.last_fired_at = now
    sched.next_fire_at = next_fire(trigger, due_instant)
    return occ


async def _record_occurrence(
    db: AsyncSession,
    sched: Schedule,
    rev: ScheduleRevision,
    scheduled_for: datetime,
    *,
    status: str,
    attempt: int = 1,
    retry_of: str | None = None,
    error: str | None = None,
) -> ScheduleOccurrence:
    occ = ScheduleOccurrence(
        schedule_id=sched.id,
        revision_id=rev.id,
        scheduled_for=scheduled_for,
        status=status,
        attempt=attempt,
        retry_of=retry_of,
        error=error,
    )
    db.add(occ)
    await db.flush()
    return occ


async def _cancel_occurrence(db: AsyncSession, occ: ScheduleOccurrence) -> None:
    """cancel_previous overlap — stop the run if it's still ours, then mark."""
    task = _running_tasks.get(occ.id)
    if task is not None and not task.done():
        task.cancel()
    elif occ.run_id:
        from .run_manager import stop_run

        await stop_run(occ.run_id)
    occ.status = "cancelled"
    occ.finished_at = _now()
    occ.error = occ.error or "cancelled by overlap policy"
    await db.flush()


def _launch(occurrence_id: str) -> None:
    """Spawn the run task for a committed running occurrence."""
    _running_tasks[occurrence_id] = asyncio.create_task(_execute(occurrence_id))


async def _execute(occurrence_id: str, *, is_test: bool = False) -> None:
    """Run an occurrence, holding a DB connection only for short phases.

    Phase 1 loads the occurrence/schedule/revision and releases its session —
    holding it across run_agent would occupy a pool connection (and a read
    txn pinning WAL frames) for the run's whole duration. Phase 2 writes the
    outcome on a fresh session, so a cancelled or crashed run still marks the
    occurrence instead of orphaning it at "running".
    """
    # Phase 1 — load, validate, release.
    try:
        async with _db_module.async_session_factory() as db:
            occ = await db.get(ScheduleOccurrence, occurrence_id)
            if occ is None or occ.status != "running":
                return
            sched = await db.get(Schedule, occ.schedule_id)
            rev = await db.get(ScheduleRevision, occ.revision_id)
            if sched is None or rev is None:
                return
            cfg = _rev_config(rev)
            schedule_id, agent_id, managed = sched.id, sched.agent_id, sched.managed
            revision_id = rev.id
    except Exception:
        log.exception("Scheduled run preamble failed (occurrence %s)", occurrence_id)
        await _mark_occurrence_failed(occurrence_id, "scheduler internal error")
        _running_tasks.pop(occurrence_id, None)
        return

    trigger = "heartbeat" if managed == "heartbeat" else "schedule"
    run_id: str | None = None
    cancelled = False
    try:
        # Register the run in run_manager so /runs/{id}/events streams for
        # scheduled runs too — without a RunContext the SSE endpoint 404s and
        # approval cards can never render for schedule/heartbeat HITL.
        from . import run_manager

        buffered: list[tuple[str, dict]] = []
        current_rid: str | None = None
        ctx_holder: dict[str, run_manager.RunContext] = {}

        async def _event_cb(event_type: str, payload: dict) -> None:
            nonlocal current_rid
            rid = payload.get("run_id") or current_rid
            if event_type == "run_started" and payload.get("run_id"):
                current_rid = payload["run_id"]
                rid = current_rid
                if rid not in run_manager._active_runs:
                    ctx = run_manager.RunContext(
                        run_id=rid,
                        session_id=payload.get("session_id") or "",
                        agent_id=agent_id,
                        task=task,
                    )
                    run_manager._active_runs[rid] = ctx
                    ctx_holder["ctx"] = ctx
                    for et, pl in buffered:
                        ctx.append_event(et, pl)
                    buffered.clear()
            ctx = run_manager._active_runs.get(rid) if rid else None
            if ctx is None:
                if len(buffered) < 1024:
                    buffered.append((event_type, payload))
                return
            if event_type == "tool_call" and payload.get("run_status") in (
                "running",
                "awaiting_approval",
            ):
                ctx.status = payload["run_status"]
            if event_type == "tool_call" and payload.get("status") == "pending_approval":
                ctx.status = payload.get("run_status", "awaiting_approval")
            if event_type == "message_complete":
                ctx.status = payload.get("status", "completed")
            ctx.append_event(event_type, payload)

        async def _run() -> dict:
            return await run_agent(
                agent_id=agent_id,
                text=cfg.get("task_prompt", ""),
                user_id="system",
                is_test=is_test,
                trigger=trigger,
                channel=trigger,
                new_session=True,
                model_override=cfg.get("model_override"),
                skill=cfg.get("skill"),
                event_callback=_event_cb,
                schedule_context={
                    "schedule_id": schedule_id,
                    "revision_id": revision_id,
                    "occurrence_id": occurrence_id,
                    "auto_approve": cfg.get("auto_approve") or [],
                    "max_cost": (cfg.get("limits") or {}).get("max_cost"),
                    "plan_revision_id": cfg.get("plan_revision_id"),
                },
            )

        task = asyncio.create_task(_run())

        def _on_done(t: asyncio.Task) -> None:
            ctx = ctx_holder.get("ctx")
            if ctx is None:
                return
            if ctx.status == "running":
                ctx.status = "completed"

            async def _cleanup() -> None:
                await asyncio.sleep(60)
                run_manager._active_runs.pop(ctx.run_id, None)

            asyncio.create_task(_cleanup())

        task.add_done_callback(_on_done)

        result = await task
        status = result.get("status", "failed")
        run_id = result.get("run_id") or None
        occ_status = "completed" if status == "completed" else "failed"
        occ_error = result.get("error")
    except asyncio.CancelledError:
        occ_status, occ_error, cancelled = "cancelled", "cancelled", True
    except Exception as e:
        log.exception("Scheduled run failed (schedule %s)", schedule_id)
        occ_status, occ_error = "failed", str(e)
    finally:
        _running_tasks.pop(occurrence_id, None)

    # Phase 2 — persist outcome, counters, retry/notification on a fresh
    # session, inside one lock-retried transaction (occurrence outcome +
    # schedule counters + retry row + notification rows commit together).
    try:
        async with _db_module.async_session_factory() as db:

            async def _op() -> None:
                # populate_existing: a lock-retry rolls back and expires these
                # rows — force a fresh SELECT so mutations never read stale
                # expired attributes.
                occ = await db.get(ScheduleOccurrence, occurrence_id, populate_existing=True)
                sched = await db.get(Schedule, schedule_id, populate_existing=True)
                if occ is not None:
                    occ.run_id = run_id
                    occ.status = occ_status
                    # Preserve a materialization note (e.g. "N earlier occurrence(s)
                    # skipped" from run_once) when the run itself has no error.
                    occ.error = occ_error or occ.error
                    occ.finished_at = _now()
                if sched is not None:
                    sched.last_status = occ_status
                    sched.last_error = occ_error or (occ.error if occ else None)
                    if occ_status == "completed":
                        sched.consecutive_failures = 0
                        if sched.managed != "heartbeat" and not is_test and occ is not None:
                            await _notify_completion(db, sched, occ)
                    else:
                        sched.consecutive_failures += 1
                        if occ is not None:
                            await _maybe_retry(db, sched, occ, cfg)
                        if not is_test:
                            await _notify_failure(db, sched)
                await db.commit()

            await _db_module.retry_locked_transaction(_op, db, "occurrence outcome")
    except Exception:
        log.exception("Failed to persist occurrence outcome (%s)", occurrence_id)

    # Result delivery (v0.2.8): send the recorded final answer to the
    # destination pinned on the occurrence's revision — never reruns work.
    if occ_status == "completed" and run_id and not is_test:
        await _deliver_result(occurrence_id)

    if cancelled:
        raise asyncio.CancelledError()


async def _deliver_result(occurrence_id: str, *, resend: bool = False) -> None:
    """Deliver an occurrence's recorded final answer to its configured
    channel destination. Updates ``delivery_status``/``delivery_error`` on
    the occurrence; a transport exception records ``uncertain`` because the
    provider may have accepted the message.

    ``resend=True`` is the explicit operator redelivery path: it may claim
    any settled state (``sent``/``failed``/``uncertain``) but never a
    ``sending`` claim held by another dispatch. The automatic post-run call
    only claims a NULL status, so a duplicated completion path cannot
    double-send.
    """
    from .channel_outbound import (
        apply_delivery_result,
        delivery_receipt,
        files_for_occurrence,
        load_payload,
        mark_failed,
        mark_uncertain,
    )
    from .channels.base import OutboundMessage
    from .channels.media import MediaError
    from .channels.registry import get_channel
    from .models.channel_config import ChannelConfig
    from .models.run import Message, Run
    from .models.schedule import ScheduleRevision

    claimed = False
    try:
        async with _db_module.async_session_factory() as db:
            occ = await db.get(ScheduleOccurrence, occurrence_id)
            if occ is None or occ.run_id is None or occ.status != "completed":
                return
            rev = await db.get(ScheduleRevision, occ.revision_id)
            dest = (_rev_config(rev) if rev else {}).get("result_destination")
            if not dest:
                return

            # Atomic dispatch claim: exactly one caller moves the occurrence
            # into "sending" before any further work. A crash mid-send leaves
            # "sending" behind; startup reconciliation marks it "uncertain"
            # rather than guessing sent/failed or blindly resending. Every
            # status write below is owned by this claim — a competing
            # invocation that loses the claim returns without touching the
            # row, and only the claim holder may settle an interruption.
            claim_cond = (
                or_(
                    ScheduleOccurrence.delivery_status.is_(None),
                    ScheduleOccurrence.delivery_status != "sending",
                )
                if resend
                else ScheduleOccurrence.delivery_status.is_(None)
            )

            async def _claim() -> bool:
                claim = await db.execute(
                    update(ScheduleOccurrence)
                    .where(ScheduleOccurrence.id == occurrence_id, claim_cond)
                    .values(delivery_status="sending", delivery_error=None)
                )
                if claim.rowcount != 1:
                    return False
                await db.commit()
                return True

            if not await _db_module.retry_locked_transaction(_claim, db, "delivery claim"):
                return
            claimed = True
            await db.refresh(occ)

            sched = await db.get(Schedule, occ.schedule_id)
            channel_cfg = await db.get(ChannelConfig, str(dest.get("channel_config_id") or ""))
            if (
                sched is None
                or channel_cfg is None
                or not channel_cfg.enabled
                or channel_cfg.agent_id != sched.agent_id
            ):

                async def _mark_invalid() -> None:
                    occ.delivery_status = "failed"
                    occ.delivery_error = "destination channel is disabled or no longer valid"
                    await db.commit()

                await _db_module.retry_locked_transaction(_mark_invalid, db, "delivery fail mark")
                return

            # Send-time revalidation: creation-time validation is not enough —
            # the chat may have been removed from the allow-list since. The
            # channel's current access policy is authoritative at dispatch.
            from .channels.decisions import schedule_chat_may_deliver

            platform = channel_cfg.platform
            if not schedule_chat_may_deliver(
                platform, channel_cfg.extra_config, str(dest.get("chat_id") or "")
            ):
                delivery_error = (
                    "slack destination requires an explicitly allowed chat_id"
                    if platform == "slack"
                    else "destination chat is no longer on the channel allow-list"
                )

                async def _mark_denied() -> None:
                    occ.delivery_status = "failed"
                    occ.delivery_error = delivery_error
                    await db.commit()

                await _db_module.retry_locked_transaction(_mark_denied, db, "delivery fail mark")
                return

            # W6: files only flow when the pinned revision explicitly opted
            # in via result_destination.file_policy == "selected". Selections
            # are bound to this occurrence at tool time; delivery resends the
            # retained snapshot bytes — never the live workspace path.
            files: list = []
            file_rows: list = []
            file_errors: dict[str, str] = {}
            if dest.get("file_policy") == "selected":
                file_rows = await files_for_occurrence(db, occurrence_id)
                for row in file_rows:
                    try:
                        files.append(load_payload(row))
                    except MediaError as exc:
                        file_errors[row.id] = str(exc)
                        row.status = "failed"
                        row.last_error = str(exc)[:500]

            answer = await db.scalar(
                select(Message.content)
                .join(Run, Message.run_id == Run.id)
                .where(Run.id == occ.run_id, Message.role == "assistant")
                .order_by(Message.seq.desc())
                .limit(1)
            )
            channel = get_channel(channel_cfg.platform, sched.agent_id)
            has_files = bool(files)
            if not answer and not has_files:
                occ.delivery_status = "failed"
                occ.delivery_error = "run produced no result text or deliverable files"
            elif channel is None:
                occ.delivery_status = "failed"
                occ.delivery_error = "destination channel is not connected"
                if file_rows:
                    await mark_uncertain(db, file_rows, occ.delivery_error)
            elif not getattr(channel, "supports_outbound_files", False) and file_rows:
                occ.delivery_status = "failed"
                occ.delivery_error = f"{channel_cfg.platform} does not support file delivery"
                await mark_uncertain(db, file_rows, occ.delivery_error)
            else:
                try:
                    raw_reply_address = dest.get("reply_address")
                    reply_address = (
                        dict(raw_reply_address) if isinstance(raw_reply_address, dict) else None
                    )
                    if reply_address is not None:
                        reply_address["chat_id"] = str(dest.get("chat_id") or "")
                    result = await channel.deliver(
                        OutboundMessage(
                            session_id=occ.run_id,
                            # Full answer — adapters chunk per their own
                            # output constraints; slicing here silently
                            # dropped report endings.
                            text=answer or "",
                            chat_id=str(dest.get("chat_id") or ""),
                            reply_address=reply_address,
                            files=files,
                        )
                    )
                    occ.delivery_receipt = delivery_receipt(result, file_errors)
                    if file_rows:
                        await apply_delivery_result(db, file_rows, result)
                        # Rows the channel never reported on get no receipt —
                        # pending would falsely imply deliverable.
                        await mark_failed(
                            db,
                            [r for r in file_rows if r.status == "pending"],
                            "no delivery receipt for this file",
                        )
                    # Snapshot failures are part of the delivery outcome: a
                    # text-only success must not read "sent" while selected
                    # files never left the building.
                    file_note = (
                        f"; {len(file_errors)} selected file(s) failed to load"
                        if file_errors
                        else ""
                    )
                    if result.get("success", True):
                        if file_errors:
                            occ.delivery_status = "failed"
                            occ.delivery_error = (
                                "text delivered; selected file(s) unavailable" + file_note
                            )[:500]
                        else:
                            occ.delivery_status = "sent"
                            occ.delivery_error = None
                    elif result.get("uncertain"):
                        occ.delivery_status = "uncertain"
                        occ.delivery_error = (
                            str(result.get("error") or "delivery uncertain") + file_note
                        )[:500]
                        if file_rows:
                            await mark_uncertain(db, file_rows, occ.delivery_error)
                    else:
                        occ.delivery_status = "failed"
                        occ.delivery_error = (
                            str(result.get("error") or "delivery rejected") + file_note
                        )[:500]
                except Exception as e:
                    occ.delivery_status = "uncertain"
                    redacter = getattr(channel, "_redact_exception", None)
                    safe_error = redacter(e) if redacter else exception_text(e)
                    occ.delivery_error = f"{type(e).__name__}: {safe_error}"[:500]
                    if file_rows:
                        await mark_uncertain(db, file_rows, occ.delivery_error)
            await db.commit()
    except asyncio.CancelledError:
        log.warning("Result delivery cancelled for occurrence %s", occurrence_id)
        if claimed:
            await _settle_interrupted_delivery(occurrence_id)
        raise
    except Exception:
        log.exception("Result delivery failed for occurrence %s", occurrence_id)
        if claimed:
            await _settle_interrupted_delivery(occurrence_id)


async def _settle_interrupted_delivery(occurrence_id: str) -> None:
    """A claimed "sending" row must not linger — the send may or may not
    have reached the provider, so settle it as uncertain now rather than
    waiting for the next restart reconciliation."""
    try:
        async with _db_module.async_session_factory() as db:

            async def _op() -> None:
                await db.execute(
                    update(ScheduleOccurrence)
                    .where(
                        ScheduleOccurrence.id == occurrence_id,
                        ScheduleOccurrence.delivery_status == "sending",
                    )
                    .values(
                        delivery_status="uncertain",
                        delivery_error="delivery interrupted before outcome was recorded",
                    )
                )
                await db.commit()

            await _db_module.retry_locked_transaction(_op, db, "settle interrupted delivery")
    except Exception:
        log.exception("Failed to settle interrupted delivery %s", occurrence_id)


async def _mark_occurrence_failed(occurrence_id: str, error: str) -> None:
    """Best-effort failure mark when _execute dies before its run starts."""
    try:
        async with _db_module.async_session_factory() as db:

            async def _op() -> None:
                occ = await db.get(ScheduleOccurrence, occurrence_id, populate_existing=True)
                if occ is not None and occ.status == "running":
                    occ.status = "failed"
                    occ.error = error
                    occ.finished_at = _now()
                    await db.commit()

            await _db_module.retry_locked_transaction(_op, db, "mark occurrence failed")
    except Exception:
        log.exception("Failed to mark occurrence %s as failed", occurrence_id)


async def _maybe_retry(
    db: AsyncSession, sched: Schedule, occ: ScheduleOccurrence, cfg: dict
) -> None:
    failure = (cfg.get("policies") or {}).get("failure") or {}
    if failure.get("mode") != "bounded_retry":
        return
    max_attempts = int(failure.get("max_attempts") or 0)
    if occ.attempt >= max_attempts:
        return
    backoff = float(failure.get("backoff_seconds") or 60) * occ.attempt
    rev = await db.get(ScheduleRevision, occ.revision_id)
    await _record_occurrence(
        db,
        sched,
        rev,
        _now() + timedelta(seconds=backoff),
        status="queued",
        attempt=occ.attempt + 1,
        retry_of=occ.id,
    )


async def _notify_completion(db: AsyncSession, sched: Schedule, occ: ScheduleOccurrence) -> None:
    """Ping the operator when a user-created schedule fire completes.

    Managed heartbeats stay quiet — they fire hourly and have their own
    failure-streak alerting. event_id keys on the occurrence so every fire
    notifies once; the body carries the tail of the reply so the ping
    itself says what the run produced.
    """
    from .models.run import Message, Run
    from .notifications import create_notification, one_line

    session_id = await db.scalar(select(Run.session_id).where(Run.id == occ.run_id))
    last = await db.scalar(
        select(Message.content)
        .where(Message.run_id == occ.run_id, Message.role == "assistant")
        .order_by(Message.seq.desc())
        .limit(1)
    )
    await create_notification(
        db,
        notification_type="schedule_completed",
        severity="info",
        title=f"Schedule ran — {sched.name}",
        message=one_line(last) if last else "Scheduled run completed.",
        action_path=(
            f"/agents/{sched.agent_id}/chat?session={session_id}" if session_id else "/scheduler"
        ),
        entity_id=sched.id,
        entity_type="schedule",
        agent_id=sched.agent_id,
        event_id=f"schedule_completed:{occ.id}",
    )


async def _notify_failure(db: AsyncSession, sched: Schedule) -> None:
    threshold = await _failure_threshold(db, sched)
    if sched.consecutive_failures < threshold:
        return
    from .notifications import create_notification

    agent = await get_agent(db, sched.agent_id)
    # Dedupe per the schedule's own calendar day (its configured zone) — a
    # streak spanning local midnight still counts as one day, UTC doesn't.
    day = _now().date()
    rev = await current_revision(db, sched)
    if rev is not None:
        try:
            tz_name = (_rev_config(rev).get("trigger") or {}).get("timezone")
            if tz_name:
                day = _now().astimezone(ZoneInfo(str(tz_name))).date()
        except Exception:
            pass
    await create_notification(
        db,
        notification_type="schedule_failed",
        severity="warning",
        title=f"Schedule failed {sched.consecutive_failures}× — {sched.name}",
        message=sched.last_error or "scheduled run failed",
        action_path="/scheduler",
        entity_id=sched.id,
        entity_type="schedule",
        agent_id=sched.agent_id,
        # Deterministic daily key — an identical error on a NEW streak still
        # notifies (the content-hash fallback would dedup it away).
        event_id=f"schedule_failed:{sched.id}:{day.isoformat()}",
    )
    log.warning(
        "Schedule %s (%s) failed %d times (threshold=%d) — %s",
        sched.id,
        agent.name if agent else sched.agent_id,
        sched.consecutive_failures,
        threshold,
        sched.last_error,
    )


async def _failure_threshold(db: AsyncSession, sched: Schedule) -> int:
    if sched.managed == "heartbeat":
        config = await get_active_config(db, sched.agent_id)
        if config is not None:
            return config.heartbeat.consecutive_failure_threshold
    # User schedules alert on the first failure — the daily event_id key
    # still caps it at one ping per schedule per day while it stays broken.
    return 1


# -- missed-run sweep (startup / resume) ---------------------------------------


async def _sweep_missed(now: datetime | None = None) -> None:
    """Apply the missed-run policy to instants that passed while we couldn't fire.

    next_fire_at < now means the engine never observed the instant — gateway
    down, machine asleep, or the schedule was paused. Queued retries are
    excluded (their scheduled_for is a retry time, not a missed fire).
    """
    now = now or _now()
    async with _db_module.async_session_factory() as db:

        async def _op() -> None:
            result = await db.execute(
                select(Schedule).where(
                    Schedule.enabled.is_(True),
                    Schedule.next_fire_at.is_not(None),
                    Schedule.next_fire_at < now,
                )
            )
            for sched in result.scalars().all():
                await _sweep_schedule(db, sched, now)
            await db.commit()

        await _db_module.retry_locked_transaction(_op, db, "missed-run sweep")


async def _sweep_schedule(db: AsyncSession, sched: Schedule, now: datetime) -> None:
    rev = await current_revision(db, sched)
    if rev is None:
        return
    cfg = _rev_config(rev)
    trigger = cfg["trigger"]
    if sched.next_fire_at is None:
        # No anchor (created disabled / trigger exhausted) — nothing to sweep,
        # resume just starts from the next fresh instant.
        sched.next_fire_at = next_fire(trigger, now)
        await db.flush()
        return
    policies = {**default_policies(), **(cfg.get("policies") or {})}
    missed = policies["missed"]

    # Collect missed instants (bounded)
    instants: list[datetime] = []
    cursor = _as_utc(sched.next_fire_at)
    while cursor < now and len(instants) < CATCH_UP_MAX:
        instants.append(cursor)
        cursor = next_fire(trigger, cursor) or now
    if trigger.get("kind") == "once" and instants:
        instants = instants[:1]

    if not instants:
        return

    if missed == "skip":
        await _record_occurrence(
            db,
            sched,
            rev,
            instants[-1],
            status="skipped_missed",
            error=f"{len(instants)} occurrence(s) missed while inactive",
        )
    elif missed == "run_once":
        occ = await _record_occurrence(
            db,
            sched,
            rev,
            instants[-1],
            status="queued",
        )
        if len(instants) > 1:
            occ.error = f"{len(instants) - 1} earlier occurrence(s) skipped"
    elif missed == "catch_up":
        for instant in instants:
            await _record_occurrence(db, sched, rev, instant, status="queued")

    # cursor is the first instant >= now (keeps interval phase); if the
    # trigger is exhausted (once already fired), there is no next.
    sched.next_fire_at = cursor if cursor > now else next_fire(trigger, now)
    await db.flush()


# -- manual actions ------------------------------------------------------------


async def run_now(schedule_id: str, *, is_test: bool = False) -> dict:
    """Materialize an ad-hoc occurrence and run it immediately."""
    async with _db_module.async_session_factory() as db:

        async def _op() -> str:
            sched = await db.get(Schedule, schedule_id, populate_existing=True)
            if sched is None or sched.archived_at is not None:
                raise ValueError("Schedule not found")
            rev = await current_revision(db, sched)
            if rev is None:
                raise ValueError("Schedule has no revision")
            if not str(_rev_config(rev).get("task_prompt") or "").strip():
                raise ValueError("Schedule has no task prompt")
            occ = await _record_occurrence(
                db,
                sched,
                rev,
                _now(),
                status="running",
            )
            occ.started_at = _now()
            await db.commit()
            return occ.id

        occ_id = await _db_module.retry_locked_transaction(_op, db, "run_now occurrence")

    await _execute(occ_id, is_test=is_test)
    async with _db_module.async_session_factory() as db:
        occ = await db.get(ScheduleOccurrence, occ_id)
        return {
            "run_id": occ.run_id,
            "status": occ.status,
            "error": occ.error,
        }


# -- heartbeat facade (keeps /api/scheduler/heartbeat working) ------------------


@dataclass
class HeartbeatState:
    agent_id: str
    last_fired: datetime | None = None
    last_status: str | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    next_fire: datetime | None = None


@dataclass
class SchedulerAlert:
    agent_id: str
    agent_name: str
    consecutive_failures: int
    threshold: int
    last_error: str | None
    timestamp: datetime = field(default_factory=_now)


async def heartbeat_states(db: AsyncSession, agent_ids: list[str]) -> dict[str, HeartbeatState]:
    """View of managed schedules in the old HeartbeatState shape."""
    if not agent_ids:
        return {}
    result = await db.execute(
        select(Schedule).where(Schedule.agent_id.in_(agent_ids), Schedule.managed == "heartbeat")
    )
    out: dict[str, HeartbeatState] = {}
    for sched in result.scalars().all():
        out[sched.agent_id] = HeartbeatState(
            agent_id=sched.agent_id,
            last_fired=sched.last_fired_at,
            last_status=sched.last_status,
            last_error=sched.last_error,
            consecutive_failures=sched.consecutive_failures,
            next_fire=sched.next_fire_at,
        )
    return out


async def get_alerts(db: AsyncSession) -> list[SchedulerAlert]:
    result = await db.execute(select(Schedule).where(Schedule.consecutive_failures > 0))
    alerts: list[SchedulerAlert] = []
    for sched in result.scalars().all():
        threshold = await _failure_threshold(db, sched)
        if sched.consecutive_failures < threshold:
            continue
        agent = await get_agent(db, sched.agent_id)
        alerts.append(
            SchedulerAlert(
                agent_id=sched.agent_id,
                agent_name=(agent.name if agent else sched.agent_id)
                + ("" if sched.managed == "heartbeat" else f" · {sched.name}"),
                consecutive_failures=sched.consecutive_failures,
                threshold=threshold,
                last_error=sched.last_error,
            )
        )
    return alerts


async def clear_alert(db: AsyncSession, agent_id: str) -> None:
    async def _op() -> None:
        await db.execute(
            update(Schedule).where(Schedule.agent_id == agent_id).values(consecutive_failures=0)
        )
        await db.commit()

    await _db_module.retry_locked_transaction(_op, db, "clear schedule alert")


async def fire_now(agent_id: str) -> dict:
    """Heartbeat facade — run the managed schedule immediately."""
    async with _db_module.async_session_factory() as db:

        async def _op() -> str:
            config = await get_active_config(db, agent_id)
            if config is None:
                raise ValueError(f"Agent not found: {agent_id}")
            if not config.heartbeat.task_prompt.strip():
                raise ValueError("No task prompt configured for heartbeat")
            sched = await sync_heartbeat_schedule(db, agent_id)
            await db.commit()
            return sched.id

        schedule_id = await _db_module.retry_locked_transaction(_op, db, "fire_now sync")
    return await run_now(schedule_id)
