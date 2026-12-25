"""Schedules API — versioned scheduled work (v0.2 W8).

Endpoints:
  GET    /api/schedules                    — list (managed heartbeats included, flagged)
  POST   /api/schedules                    — create (writes revision 1)
  GET    /api/schedules/{id}               — detail + current config + preview + history
  PUT    /api/schedules/{id}               — edit → new revision (active runs keep theirs)
  POST   /api/schedules/{id}/pause         — freeze next_fire_at
  POST   /api/schedules/{id}/resume        — re-enable; missed policy decides the gap
  POST   /api/schedules/{id}/duplicate     — copy config to a new disabled schedule
  DELETE /api/schedules/{id}               — archive (tombstone); ?hard=true deletes
                                             an already-archived row + history for good
  POST   /api/schedules/{id}/unarchive     — restore (paused); ?archived=true lists them
  POST   /api/schedules/{id}/run-now       — ad-hoc occurrence, real run
  POST   /api/schedules/{id}/test-run      — ad-hoc occurrence, scripted pipeline
  POST   /api/schedules/preview            — next N instants for a trigger+timezone
  GET    /api/schedules/{id}/occurrences   — paged history
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import scheduler as svc
from ..agent_service import get_active_config
from ..auth import require_operator
from ..db import get_db, retry_locked_transaction
from ..models.operator import Operator
from ..models.schedule import Schedule, ScheduleOccurrence, ScheduleRevision

router = APIRouter(prefix="/api/schedules", tags=["schedules"])


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.isoformat() + "Z"
    return dt.isoformat()


class TriggerSpec(BaseModel):
    kind: str  # once | interval | cron
    at: str | None = None
    every_seconds: float | None = None
    cron: str | None = None
    timezone: str | None = None


class FailurePolicy(BaseModel):
    mode: str = "no_retry"  # no_retry | bounded_retry
    max_attempts: int = 0
    backoff_seconds: int = 60


class PoliciesSpec(BaseModel):
    missed: str = "run_once"  # skip | run_once | catch_up
    overlap: str = "skip"  # skip | queue | cancel_previous | allow_parallel
    failure: FailurePolicy = FailurePolicy()


class ScheduleConfigRequest(BaseModel):
    """The revision payload — full replacement on PUT (config is small)."""

    agent_id: str
    name: str = ""
    enabled: bool = True
    trigger: TriggerSpec
    task_prompt: str
    policies: PoliciesSpec = PoliciesSpec()
    auto_approve: list[str] = []
    max_cost: float | None = None
    plan_revision_id: str | None = None
    model_override: dict[str, str] | None = None
    skill: str | None = None
    # Optional channel result delivery: {"channel_config_id", "chat_id",
    # optional bounded "reply_address" thread routing}. None keeps results
    # local (dashboard + notification only).
    result_destination: dict | None = None


def _cfg_dict(req: ScheduleConfigRequest) -> dict:
    # W5.1: the same normalizer the mediated schedule tools use — one
    # canonical revision shape for operator UI and conversation proposals.
    return svc.build_revision_config(
        trigger=req.trigger.model_dump(exclude_none=True),
        task_prompt=req.task_prompt,
        policies=req.policies.model_dump(),
        auto_approve=req.auto_approve,
        max_cost=req.max_cost,
        plan_revision_id=req.plan_revision_id,
        model_override=req.model_override,
        skill=req.skill,
        result_destination=req.result_destination,
    )


def _schedule_out(sched: Schedule, rev: ScheduleRevision | None, agent_name: str) -> dict:
    cfg = svc._rev_config(rev) if rev else {}
    return {
        "id": sched.id,
        "agent_id": sched.agent_id,
        "agent_name": agent_name,
        "name": sched.name,
        "enabled": sched.enabled,
        "managed": sched.managed,
        "revision_number": rev.revision_number if rev else 0,
        "trigger": cfg.get("trigger"),
        "task_prompt": cfg.get("task_prompt"),
        "policies": cfg.get("policies"),
        "auto_approve": cfg.get("auto_approve") or [],
        "max_cost": (cfg.get("limits") or {}).get("max_cost"),
        "plan_revision_id": cfg.get("plan_revision_id"),
        "model_override": cfg.get("model_override"),
        "skill": cfg.get("skill"),
        "result_destination": cfg.get("result_destination"),
        "next_fire_at": _iso(sched.next_fire_at),
        "last_fired_at": _iso(sched.last_fired_at),
        "last_status": sched.last_status,
        "last_error": sched.last_error,
        "consecutive_failures": sched.consecutive_failures,
        "archived": sched.archived_at is not None,
        "created_at": _iso(sched.created_at),
    }


def _occurrence_out(occ: ScheduleOccurrence) -> dict:
    return {
        "id": occ.id,
        "schedule_id": occ.schedule_id,
        "revision_id": occ.revision_id,
        "run_id": occ.run_id,
        "scheduled_for": _iso(occ.scheduled_for),
        "status": occ.status,
        "attempt": occ.attempt,
        "retry_of": occ.retry_of,
        "started_at": _iso(occ.started_at),
        "finished_at": _iso(occ.finished_at),
        "error": occ.error,
        "delivery_status": occ.delivery_status,
        "delivery_error": occ.delivery_error,
        "delivery_receipt": occ.delivery_receipt,
    }


async def _get_schedule(db: AsyncSession, schedule_id: str) -> Schedule:
    sched = await db.get(Schedule, schedule_id)
    if sched is None or sched.archived_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return sched


async def _get_schedule_any(db: AsyncSession, schedule_id: str) -> Schedule:
    sched = await db.get(Schedule, schedule_id)
    if sched is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return sched


def _reject_managed(sched: Schedule) -> None:
    if sched.managed:
        raise HTTPException(
            status_code=400,
            detail="Managed schedule — edit it via the heartbeat config",
        )


async def _agent_name(db: AsyncSession, agent_id: str) -> str:
    config = await get_active_config(db, agent_id)
    return config.name if config else agent_id


@router.get("")
async def list_schedules(
    archived: bool = Query(False),
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    result = await db.execute(
        # User-created schedules only — managed heartbeat projections are
        # served by the heartbeat facade, never by this listing.
        select(Schedule)
        .where(
            Schedule.managed.is_(None),
            Schedule.archived_at.is_not(None) if archived else Schedule.archived_at.is_(None),
        )
        .order_by(Schedule.created_at.desc())
    )
    out = []
    for sched in result.scalars().all():
        rev = await svc.current_revision(db, sched)
        out.append(_schedule_out(sched, rev, await _agent_name(db, sched.agent_id)))
    return out


@router.post("", status_code=201)
async def create_schedule(
    req: ScheduleConfigRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if await get_active_config(db, req.agent_id) is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    cfg = _cfg_dict(req)
    if errors := svc.validate_config(cfg):
        raise HTTPException(status_code=400, detail=errors)
    if dest_error := await svc.validate_result_destination(
        db, req.agent_id, cfg.get("result_destination")
    ):
        raise HTTPException(status_code=400, detail=dest_error)

    async def _create() -> tuple[Schedule, ScheduleRevision]:
        # Re-stage inside the retry — a lock rollback discards pending rows.
        sched = Schedule(agent_id=req.agent_id, name=req.name or "Schedule", enabled=req.enabled)
        db.add(sched)
        await db.flush()
        rev = await svc.write_revision(db, sched, cfg, change_summary="created")
        sched.next_fire_at = svc.next_fire(cfg["trigger"], svc._now()) if sched.enabled else None
        await db.commit()
        return sched, rev

    sched, rev = await retry_locked_transaction(_create, db, "create schedule")
    return _schedule_out(sched, rev, await _agent_name(db, sched.agent_id))


@router.get("/{schedule_id}")
async def get_schedule(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    rev = await svc.current_revision(db, sched)
    out = _schedule_out(sched, rev, await _agent_name(db, sched.agent_id))
    if rev is not None:
        cfg = svc._rev_config(rev)
        out["preview"] = svc.preview_occurrences(cfg["trigger"], 5)
    result = await db.execute(
        select(ScheduleOccurrence)
        .where(ScheduleOccurrence.schedule_id == sched.id)
        .order_by(ScheduleOccurrence.scheduled_for.desc())
        .limit(20)
    )
    out["occurrences"] = [_occurrence_out(o) for o in result.scalars().all()]
    return out


@router.put("/{schedule_id}")
async def update_schedule(
    schedule_id: str,
    req: ScheduleConfigRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    _reject_managed(sched)
    cfg = _cfg_dict(req)
    if errors := svc.validate_config(cfg):
        raise HTTPException(status_code=400, detail=errors)
    if dest_error := await svc.validate_result_destination(
        db, sched.agent_id, cfg.get("result_destination")
    ):
        raise HTTPException(status_code=400, detail=dest_error)

    schedule_id_for_op = sched.id

    async def _update() -> tuple[Schedule, ScheduleRevision | None]:
        # Re-fetch inside the retry — a lock rollback expires ORM state and
        # discards the staged revision, so fetch + mutate + sweep re-apply.
        row = await db.get(Schedule, schedule_id_for_op, populate_existing=True)
        if row is None:
            raise HTTPException(status_code=404, detail="Schedule not found")

        rev = await svc.current_revision(db, row)
        trigger_changed = rev is None or svc._rev_config(rev).get("trigger") != cfg["trigger"]
        if rev is None or svc._rev_config(rev) != cfg:
            rev = await svc.write_revision(db, row, cfg, change_summary="edited")
        row.name = req.name or row.name
        was_enabled = row.enabled
        row.enabled = req.enabled
        if not req.enabled:
            pass  # next_fire_at stays frozen — resume computes the gap from it
        elif trigger_changed:
            # New trigger → fresh anchor; sweeping old-trigger instants is meaningless
            row.next_fire_at = svc.next_fire(cfg["trigger"], svc._now())
        elif not was_enabled:
            # Resume under the same trigger — the missed policy decides the gap
            await svc._sweep_schedule(db, row, svc._now())
        await db.commit()
        return row, rev

    sched, rev = await retry_locked_transaction(_update, db, "update schedule")
    return _schedule_out(sched, rev, await _agent_name(db, sched.agent_id))


@router.post("/{schedule_id}/pause")
async def pause_schedule(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    _reject_managed(sched)
    schedule_id_for_op = sched.id

    async def _pause() -> None:
        row = await db.get(Schedule, schedule_id_for_op, populate_existing=True)
        if row is not None:
            row.enabled = False
        await db.commit()

    await retry_locked_transaction(_pause, db, "pause schedule")
    return {"id": sched.id, "enabled": False}


@router.post("/{schedule_id}/resume")
async def resume_schedule(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    _reject_managed(sched)
    schedule_id_for_op = sched.id

    async def _resume() -> None:
        # Re-fetch inside the retry — a lock rollback expires ORM state.
        row = await db.get(Schedule, schedule_id_for_op, populate_existing=True)
        if row is not None:
            row.enabled = True
            # Frozen next_fire_at + now define the gap — the missed policy applies
            await svc._sweep_schedule(db, row, svc._now())
        await db.commit()

    await retry_locked_transaction(_resume, db, "resume schedule")
    rev = await svc.current_revision(db, sched)
    return _schedule_out(sched, rev, await _agent_name(db, sched.agent_id))


@router.post("/{schedule_id}/duplicate")
async def duplicate_schedule(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    rev = await svc.current_revision(db, sched)
    source_cfg = svc._rev_config(rev) if rev is not None else None
    agent_id = sched.agent_id
    source_id = sched.id

    async def _duplicate() -> tuple[Schedule, ScheduleRevision | None]:
        # Re-stage inside the retry — a lock rollback discards pending rows.
        clone = Schedule(
            agent_id=agent_id,
            name=f"{sched.name} copy",
            enabled=False,  # duplicates start off — arming is a deliberate act
        )
        db.add(clone)
        await db.flush()
        clone_rev = None
        if source_cfg is not None:
            await svc.write_revision(
                db, clone, source_cfg, change_summary=f"duplicated from {source_id}"
            )
            clone_rev = await svc.current_revision(db, clone)
        await db.commit()
        return clone, clone_rev

    clone, clone_rev = await retry_locked_transaction(_duplicate, db, "duplicate schedule")
    return _schedule_out(clone, clone_rev, await _agent_name(db, clone.agent_id))


@router.delete("/{schedule_id}")
async def delete_schedule(
    schedule_id: str,
    hard: bool = Query(False),
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule_any(db, schedule_id)
    _reject_managed(sched)
    from datetime import UTC, datetime

    if hard:
        # Permanent delete is a second step — the row must be archived first,
        # so an active schedule can't be destroyed by a single call.
        if sched.archived_at is None:
            raise HTTPException(
                status_code=400, detail="Archive the schedule before deleting it permanently"
            )

        async def _hard_delete() -> None:
            # Re-run the deletes inside the retry — a lock rollback expires
            # ORM state and discards the staged deletes.
            await db.execute(
                delete(ScheduleOccurrence).where(ScheduleOccurrence.schedule_id == schedule_id)
            )
            await db.execute(
                delete(ScheduleRevision).where(ScheduleRevision.schedule_id == schedule_id)
            )
            row = await db.get(Schedule, schedule_id, populate_existing=True)
            if row is not None:
                await db.delete(row)
            await db.commit()

        await retry_locked_transaction(_hard_delete, db, "hard delete schedule")
        return {"id": sched.id, "deleted": True}

    if sched.archived_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    schedule_id_for_op = sched.id

    async def _archive() -> None:
        row = await db.get(Schedule, schedule_id_for_op, populate_existing=True)
        if row is not None:
            row.enabled = False
            row.next_fire_at = None
            row.archived_at = datetime.now(UTC)
        await db.commit()

    await retry_locked_transaction(_archive, db, "archive schedule")
    return {"id": sched.id, "archived": True}


@router.post("/{schedule_id}/unarchive")
async def unarchive_schedule(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule_any(db, schedule_id)
    _reject_managed(sched)
    if sched.archived_at is None:
        raise HTTPException(status_code=400, detail="Schedule is not archived")
    # Restores paused — archive cleared `enabled`, so the operator re-enables
    # explicitly. next_fire_at recomputes on that toggle.
    schedule_id_for_op = sched.id

    async def _unarchive() -> None:
        row = await db.get(Schedule, schedule_id_for_op, populate_existing=True)
        if row is not None:
            row.archived_at = None
        await db.commit()

    await retry_locked_transaction(_unarchive, db, "unarchive schedule")
    rev = await svc.current_revision(db, sched)
    return _schedule_out(sched, rev, await _agent_name(db, sched.agent_id))


@router.post("/{schedule_id}/run-now")
async def run_schedule_now(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    # Release the request session's read snapshot before the (long) run —
    # an open txn pins WAL frames for the run's whole duration.
    await db.commit()
    try:
        return await svc.run_now(sched.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/{schedule_id}/test-run")
async def test_run_schedule(
    schedule_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    await db.commit()
    try:
        return await svc.run_now(sched.id, is_test=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


class PreviewRequest(BaseModel):
    trigger: TriggerSpec
    count: int = 5


@router.post("/preview")
async def preview(
    req: PreviewRequest,
    operator: Operator = Depends(require_operator),
) -> dict:
    cfg = {"trigger": req.trigger.model_dump(exclude_none=True)}
    errors = svc.validate_config(
        {**cfg, "task_prompt": "preview"}  # trigger-only validation
    )
    errors = [e for e in errors if not e.startswith("task_prompt")]
    if errors:
        raise HTTPException(status_code=400, detail=errors)
    return {
        "timezone": req.trigger.timezone or "UTC",
        "occurrences": svc.preview_occurrences(cfg["trigger"], min(max(1, req.count), 50)),
    }


@router.get("/{schedule_id}/occurrences")
async def list_occurrences(
    schedule_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sched = await _get_schedule(db, schedule_id)
    result = await db.execute(
        select(ScheduleOccurrence)
        .where(ScheduleOccurrence.schedule_id == sched.id)
        .order_by(ScheduleOccurrence.scheduled_for.desc())
        .limit(limit)
        .offset(offset)
    )
    total = await db.scalar(
        select(func.count())
        .select_from(ScheduleOccurrence)
        .where(ScheduleOccurrence.schedule_id == sched.id)
    )
    return {
        "occurrences": [_occurrence_out(o) for o in result.scalars().all()],
        "total": total,
    }


@router.post("/occurrences/{occurrence_id}/redeliver")
async def redeliver_occurrence(
    occurrence_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Resend an occurrence's recorded result to its configured destination.

    Delivery-only: never reruns the agent work. If the previous attempt may
    have reached the provider (status ``uncertain``), the resend can produce
    a duplicate — the UI warns before calling this.
    """
    occ = await db.get(ScheduleOccurrence, occurrence_id)
    if occ is None:
        raise HTTPException(status_code=404, detail="Occurrence not found")
    sched = await db.get(Schedule, occ.schedule_id)
    if sched is None or sched.archived_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    rev = await db.get(ScheduleRevision, occ.revision_id)
    dest = (svc._rev_config(rev) if rev else {}).get("result_destination")
    if not dest:
        raise HTTPException(status_code=400, detail="This occurrence has no result destination")
    if occ.status != "completed" or not occ.run_id:
        raise HTTPException(
            status_code=409,
            detail="Only completed occurrences with a recorded result can be redelivered",
        )
    await db.commit()  # release the read txn before network I/O
    await svc._deliver_result(occurrence_id, resend=True)
    await db.refresh(occ)
    return _occurrence_out(occ)
