"""Conversational schedule management tools (v0.2.7 W5).

 mediated through the same scheduler service the operator API uses —
no HTTP hop, no duplicated scheduling logic. Mutations are proposal-bound:
``schedule_propose`` normalizes + validates and returns a canonical
proposal with a payload hash; the mutation tools accept only that exact
proposal, re-verify the hash, re-check revision freshness at execute
time, and record a durable ``ScheduleMutation`` receipt in the same
transaction so retries deduplicate honestly.
"""

import hashlib
import json
from typing import Any

from sqlalchemy import select

from ... import scheduler as svc
from ...models.schedule import Schedule, ScheduleMutation, ScheduleOccurrence
from ..catalog import is_capability_granted

SCHEDULES_URL = "/scheduler"
_MUTATION_CAPS = frozenset(
    {"schedule_create", "schedule_update", "schedule_pause", "schedule_resume"}
)
_PROPOSAL_FIELDS = ("op", "schedule_id", "expected_revision", "name", "enabled", "config")


def _err(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


def _proposal_hash(proposal: dict[str, Any]) -> str:
    payload = {k: proposal.get(k) for k in _PROPOSAL_FIELDS}
    return hashlib.sha256(svc.canonical_config(payload).encode()).hexdigest()


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.isoformat() + "Z"
    return dt.isoformat()


def _schedule_brief(sched: Schedule, rev) -> dict[str, Any]:
    cfg = svc._rev_config(rev) if rev else {}
    return {
        "id": sched.id,
        "name": sched.name,
        "enabled": sched.enabled,
        "managed": sched.managed,
        "revision_number": rev.revision_number if rev else 0,
        "trigger": cfg.get("trigger"),
        "task_prompt": cfg.get("task_prompt"),
        "auto_approve": cfg.get("auto_approve") or [],
        "next_fire_at": _iso(sched.next_fire_at),
        "last_fired_at": _iso(sched.last_fired_at),
        "last_status": sched.last_status,
        "last_error": sched.last_error,
        "consecutive_failures": sched.consecutive_failures,
    }


async def _owned_schedule(
    db, agent_id: str, schedule_id: str, *, for_mutation: bool = False
) -> tuple[Schedule | None, dict[str, Any] | None]:
    """Fetch a schedule owned by this agent. Foreign ids are
    indistinguishable from missing ones — no cross-agent reads."""
    sched = await db.get(Schedule, str(schedule_id))
    if sched is None or sched.archived_at is not None or sched.agent_id != agent_id:
        return None, _err("schedule not found")
    if for_mutation and sched.managed:
        return None, _err("managed schedule — it is edited through the agent's heartbeat config")
    return sched, None


async def _revision_number(db, sched: Schedule) -> int:
    rev = await svc.current_revision(db, sched)
    return rev.revision_number if rev else 0


def _check_auto_approve(agent_config, names: list[str]) -> list[str]:
    """auto_approve may only name capabilities inside this agent's own
    ceiling — and never schedule mutations themselves."""
    errors = []
    for name in names:
        if name in _MUTATION_CAPS:
            errors.append(f"auto_approve cannot include schedule tool {name!r}")
        elif not is_capability_granted(agent_config, name):
            errors.append(f"auto_approve names {name!r} which this agent is not granted")
    return errors


async def _readiness(db, agent_config) -> dict[str, Any]:
    """Honest readiness note for proposals — a schedule for a disabled
    agent or missing provider will not run until fixed."""
    from ...models.agent import Agent
    from ...models.provider import Provider

    agent = await db.get(Agent, agent_config.id)
    provider = (
        await db.get(Provider, agent_config.model.provider_id)
        if agent_config.model and agent_config.model.provider_id
        else None
    )
    return {
        "agent_enabled": bool(agent and agent.enabled),
        "model_provider_configured": provider is not None,
    }


def _missed_window(sched: Schedule, cfg: dict) -> dict[str, Any]:
    """What resume would do with the frozen gap — disclosed before the
    operator confirms, recomputed honestly at execute time by the sweep."""
    trigger = (cfg.get("trigger") or {}) if cfg else {}
    anchor = svc._as_utc(sched.next_fire_at) if sched.next_fire_at else None
    if anchor is None:
        return {"missed_count": 0, "policy": None, "will_materialize": 0}
    now = svc._now()
    count = 0
    cursor = anchor
    while cursor < now and count < svc.CATCH_UP_MAX:
        count += 1
        cursor = svc.next_fire(trigger, cursor) or now
    if trigger.get("kind") == "once" and count:
        count = 1
    policies = cfg.get("policies") or {}
    missed_policy = policies.get("missed") or "run_once"
    will = (
        0
        if missed_policy == "skip" or count == 0
        else (count if missed_policy == "catch_up" else 1)
    )
    return {
        "missed_count": count,
        "policy": missed_policy,
        "will_materialize": will,
    }


# -- read tools ---------------------------------------------------------------


async def schedule_list(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    db = kwargs["db"]
    agent_id = kwargs["agent_id"]
    result = await db.execute(
        select(Schedule)
        .where(Schedule.agent_id == agent_id, Schedule.archived_at.is_(None))
        .order_by(Schedule.created_at.desc())
    )
    out = []
    for sched in result.scalars().all():
        rev = await svc.current_revision(db, sched)
        out.append(_schedule_brief(sched, rev))
    return {"ok": True, "schedules": out, "count": len(out), "schedules_url": SCHEDULES_URL}


async def schedule_get(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    db = kwargs["db"]
    sched, err = await _owned_schedule(db, kwargs["agent_id"], args.get("schedule_id"))
    if err:
        return err
    rev = await svc.current_revision(db, sched)
    cfg = svc._rev_config(rev) if rev else {}
    occ_result = await db.execute(
        select(ScheduleOccurrence)
        .where(ScheduleOccurrence.schedule_id == sched.id)
        .order_by(ScheduleOccurrence.scheduled_for.desc())
        .limit(10)
    )
    occurrences = [
        {
            "scheduled_for": _iso(o.scheduled_for),
            "status": o.status,
            "attempt": o.attempt,
            "run_id": o.run_id,
            "error": o.error,
        }
        for o in occ_result.scalars().all()
    ]
    return {
        "ok": True,
        "schedule": _schedule_brief(sched, rev),
        "policies": cfg.get("policies"),
        "limits": cfg.get("limits"),
        "preview": svc.preview_occurrences(cfg.get("trigger") or {}, 5) if cfg else [],
        "occurrences": occurrences,
        "schedules_url": SCHEDULES_URL,
    }


async def schedule_preview(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Read-only: next instants for a trigger spec. Persists nothing and
    grants nothing."""
    trigger = args.get("trigger") or {}
    cfg = svc.build_revision_config(trigger=trigger, task_prompt="preview")
    errors = [e for e in svc.validate_config(cfg) if not e.startswith("task_prompt")]
    if errors:
        return _err("invalid trigger", errors=errors)
    count = min(max(int(args.get("count") or 5), 1), 50)
    return {
        "ok": True,
        "timezone": trigger.get("timezone") or svc.DEFAULT_TZ,
        "occurrences": svc.preview_occurrences(trigger, count),
    }


# -- proposal -----------------------------------------------------------------


async def schedule_propose(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Normalize a mutation into a canonical proposal. Persists nothing;
    the returned proposal is the exact payload the mutation tools accept."""
    db = kwargs["db"]
    agent_config = kwargs["agent_config"]
    agent_id = kwargs["agent_id"]
    op = str(args.get("op") or "")
    if op not in ("create", "update", "resume"):
        return _err("op must be create|update|resume")

    proposal: dict[str, Any] = {
        "op": op,
        "schedule_id": None,
        "expected_revision": None,
        "name": "",
        "enabled": True,
        "config": None,
    }

    if op in ("update", "resume"):
        sched, err = await _owned_schedule(db, agent_id, args.get("schedule_id"), for_mutation=True)
        if err:
            return err
        expected = args.get("expected_revision")
        current = await _revision_number(db, sched)
        if expected is None or int(expected) != current:
            return _err(
                "expected_revision does not match the schedule's current revision",
                current_revision=current,
            )
        proposal["schedule_id"] = sched.id
        proposal["expected_revision"] = current
        rev = await svc.current_revision(db, sched)
        proposal["name"] = str(args.get("name") or sched.name)
        proposal["enabled"] = bool(args.get("enabled", sched.enabled))
        base_cfg = svc._rev_config(rev) if rev else {}

        if op == "resume":
            proposal["enabled"] = True
            proposal["missed_window"] = _missed_window(sched, base_cfg)
        else:
            cfg = _build_config_from_args(args, base_cfg)
            errors = svc.validate_config(cfg)
            errors += _check_auto_approve(agent_config, cfg.get("auto_approve") or [])
            if errors:
                return _err("invalid schedule config", errors=errors)
            proposal["config"] = cfg
            proposal["preview"] = svc.preview_occurrences(cfg["trigger"], 5)
    else:  # create
        cfg = _build_config_from_args(args, None)
        errors = svc.validate_config(cfg)
        errors += _check_auto_approve(agent_config, cfg.get("auto_approve") or [])
        if errors:
            return _err("invalid schedule config", errors=errors)
        proposal["config"] = cfg
        proposal["name"] = str(args.get("name") or "") or "Schedule"
        proposal["enabled"] = bool(args.get("enabled", True))
        proposal["preview"] = svc.preview_occurrences(cfg["trigger"], 5)

    proposal["readiness"] = await _readiness(db, agent_config)
    proposal["payload_hash"] = _proposal_hash(proposal)
    proposal["delivery"] = (
        "Results arrive as a dashboard notification linking to the run "
        "(`/scheduler` shows occurrence history). No external channel "
        "delivery exists yet — do not promise the user one."
    )
    return {"ok": True, "proposal": proposal}


def _build_config_from_args(args: dict[str, Any], base: dict | None) -> dict:
    """Full-replacement config for create/update. Update args may omit
    fields to keep the current revision's values."""
    base = base or {}
    trigger = args.get("trigger") or base.get("trigger") or {}
    policies = args.get("policies") or base.get("policies")
    return svc.build_revision_config(
        trigger=trigger,
        task_prompt=str(args.get("task_prompt") or base.get("task_prompt") or ""),
        policies=policies,
        auto_approve=args.get("auto_approve")
        if args.get("auto_approve") is not None
        else base.get("auto_approve"),
        max_cost=args.get("max_cost")
        if args.get("max_cost") is not None
        else (base.get("limits") or {}).get("max_cost"),
        plan_revision_id=args.get("plan_revision_id", base.get("plan_revision_id")),
        model_override=args.get("model_override", base.get("model_override")),
        skill=args.get("skill", base.get("skill")),
    )


# -- mutations ---------------------------------------------------------------


async def _dedup_lookup(db, agent_id: str, key: str, payload_hash: str) -> dict[str, Any] | None:
    existing = await db.scalar(
        select(ScheduleMutation).where(
            ScheduleMutation.agent_id == agent_id,
            ScheduleMutation.idempotency_key == key,
        )
    )
    if existing is None:
        return None
    if existing.payload_hash != payload_hash:
        return _err(
            "idempotency_key was already used with a different proposal — "
            "use a new key for a new change"
        )
    stored = json.loads(existing.result)
    stored["deduplicated"] = True
    return stored


async def _record_mutation(
    db,
    *,
    agent_id: str,
    op: str,
    key: str,
    payload_hash: str,
    schedule_id: str | None,
    result: dict[str, Any],
    run_id: str | None,
) -> None:
    db.add(
        ScheduleMutation(
            agent_id=agent_id,
            op=op,
            idempotency_key=key,
            payload_hash=payload_hash,
            schedule_id=schedule_id,
            result=json.dumps(result),
            run_id=run_id,
        )
    )


async def _verified_proposal(args: dict[str, Any], op: str) -> tuple[dict | None, dict | None]:
    proposal = args.get("proposal")
    if not isinstance(proposal, dict):
        return None, _err("proposal is required — call schedule_propose first")
    if proposal.get("op") != op:
        return None, _err(f"proposal op is {proposal.get('op')!r}, expected {op!r}")
    if proposal.get("payload_hash") != _proposal_hash(proposal):
        return None, _err("proposal was altered after scheduling — call schedule_propose again")
    return proposal, None


async def schedule_create(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    db = kwargs["db"]
    agent_id = kwargs["agent_id"]
    key = str(args.get("idempotency_key") or "").strip()
    if not key:
        return _err("idempotency_key is required")
    proposal, err = await _verified_proposal(args, "create")
    if err:
        return err
    cfg = proposal.get("config") or {}
    errors = svc.validate_config(cfg)
    errors += _check_auto_approve(kwargs["agent_config"], cfg.get("auto_approve") or [])
    if errors:
        return _err("invalid schedule config", errors=errors)

    async with kwargs.get("db_lock") or _null_lock():
        prior = await _dedup_lookup(db, agent_id, key, proposal["payload_hash"])
        if prior is not None:
            return prior

        sched = Schedule(
            agent_id=agent_id,
            name=proposal.get("name") or "Schedule",
            enabled=bool(proposal.get("enabled", True)),
        )
        db.add(sched)
        await db.flush()
        rev = await svc.write_revision(db, sched, cfg, change_summary="created via conversation")
        sched.next_fire_at = svc.next_fire(cfg["trigger"], svc._now()) if sched.enabled else None
        result = {
            "ok": True,
            "schedule_id": sched.id,
            "name": sched.name,
            "enabled": sched.enabled,
            "revision_number": rev.revision_number,
            "next_fire_at": _iso(sched.next_fire_at),
            "auto_approve": cfg.get("auto_approve") or [],
            "schedules_url": SCHEDULES_URL,
            "delivery": proposal.get("delivery"),
        }
        await _record_mutation(
            db,
            agent_id=agent_id,
            op="create",
            key=key,
            payload_hash=proposal["payload_hash"],
            schedule_id=sched.id,
            result=result,
            run_id=kwargs.get("run_id"),
        )
        await db.commit()
    return result


async def schedule_update(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    db = kwargs["db"]
    agent_id = kwargs["agent_id"]
    key = str(args.get("idempotency_key") or "").strip()
    if not key:
        return _err("idempotency_key is required")
    proposal, err = await _verified_proposal(args, "update")
    if err:
        return err
    cfg = proposal.get("config") or {}
    errors = svc.validate_config(cfg)
    errors += _check_auto_approve(kwargs["agent_config"], cfg.get("auto_approve") or [])
    if errors:
        return _err("invalid schedule config", errors=errors)

    async with kwargs.get("db_lock") or _null_lock():
        prior = await _dedup_lookup(db, agent_id, key, proposal["payload_hash"])
        if prior is not None:
            return prior

        sched, err = await _owned_schedule(
            db, agent_id, proposal.get("schedule_id"), for_mutation=True
        )
        if err:
            return err
        # Freshness recheck at execute time — the world may have moved
        # between proposal, approval and now.
        current = await _revision_number(db, sched)
        if current != int(proposal.get("expected_revision") or -1):
            return _err(
                "schedule changed since the proposal was made — call schedule_propose again",
                current_revision=current,
            )

        rev = await svc.current_revision(db, sched)
        old_cfg = svc._rev_config(rev) if rev else {}
        if old_cfg != cfg:
            rev = await svc.write_revision(db, sched, cfg, change_summary="edited via conversation")
        sched.name = proposal.get("name") or sched.name
        was_enabled = sched.enabled
        sched.enabled = bool(proposal.get("enabled", was_enabled))
        if not sched.enabled:
            pass  # next_fire_at stays frozen — resume sweeps the gap
        elif old_cfg.get("trigger") != cfg.get("trigger"):
            sched.next_fire_at = svc.next_fire(cfg["trigger"], svc._now())
        elif not was_enabled:
            await svc._sweep_schedule(db, sched, svc._now())
        await db.flush()

        result = {
            "ok": True,
            "schedule_id": sched.id,
            "name": sched.name,
            "enabled": sched.enabled,
            "revision_number": rev.revision_number if rev else current,
            "next_fire_at": _iso(sched.next_fire_at),
            "schedules_url": SCHEDULES_URL,
            "delivery": proposal.get("delivery"),
        }
        await _record_mutation(
            db,
            agent_id=agent_id,
            op="update",
            key=key,
            payload_hash=proposal["payload_hash"],
            schedule_id=sched.id,
            result=result,
            run_id=kwargs.get("run_id"),
        )
        await db.commit()
    return result


async def schedule_pause(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Freeze future fires without deleting anything. Safe direction —
    no approval gate; still deduplicated and agent-scoped."""
    db = kwargs["db"]
    agent_id = kwargs["agent_id"]
    key = str(args.get("idempotency_key") or "").strip()
    if not key:
        return _err("idempotency_key is required")
    payload_hash = hashlib.sha256(
        svc.canonical_config(
            {"op": "pause", "schedule_id": str(args.get("schedule_id") or "")}
        ).encode()
    ).hexdigest()

    async with kwargs.get("db_lock") or _null_lock():
        prior = await _dedup_lookup(db, agent_id, key, payload_hash)
        if prior is not None:
            return prior
        sched, err = await _owned_schedule(db, agent_id, args.get("schedule_id"), for_mutation=True)
        if err:
            return err
        sched.enabled = False
        await db.flush()
        result = {
            "ok": True,
            "schedule_id": sched.id,
            "enabled": False,
            "next_fire_at": _iso(sched.next_fire_at),
            "note": (
                "Paused — the frozen fire time is kept; resume applies "
                "the missed-run policy to the gap."
            ),
            "schedules_url": SCHEDULES_URL,
        }
        await _record_mutation(
            db,
            agent_id=agent_id,
            op="pause",
            key=key,
            payload_hash=payload_hash,
            schedule_id=sched.id,
            result=result,
            run_id=kwargs.get("run_id"),
        )
        await db.commit()
    return result


async def schedule_resume(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    db = kwargs["db"]
    agent_id = kwargs["agent_id"]
    key = str(args.get("idempotency_key") or "").strip()
    if not key:
        return _err("idempotency_key is required")
    proposal, err = await _verified_proposal(args, "resume")
    if err:
        return err

    async with kwargs.get("db_lock") or _null_lock():
        prior = await _dedup_lookup(db, agent_id, key, proposal["payload_hash"])
        if prior is not None:
            return prior
        sched, err = await _owned_schedule(
            db, agent_id, proposal.get("schedule_id"), for_mutation=True
        )
        if err:
            return err
        current = await _revision_number(db, sched)
        if current != int(proposal.get("expected_revision") or -1):
            return _err(
                "schedule changed since the proposal was made — call schedule_propose again",
                current_revision=current,
            )
        was_enabled = sched.enabled
        sched.enabled = True
        # Frozen next_fire_at + now define the gap — the missed policy
        # decides what actually launches. This is the same sweep the
        # operator resume endpoint runs.
        await svc._sweep_schedule(db, sched, svc._now())
        await db.flush()
        rev = await svc.current_revision(db, sched)
        result = {
            "ok": True,
            "schedule_id": sched.id,
            "enabled": True,
            "was_enabled": was_enabled,
            "revision_number": rev.revision_number if rev else current,
            "next_fire_at": _iso(sched.next_fire_at),
            "missed_window": proposal.get("missed_window"),
            "schedules_url": SCHEDULES_URL,
            "delivery": proposal.get("delivery"),
        }
        await _record_mutation(
            db,
            agent_id=agent_id,
            op="resume",
            key=key,
            payload_hash=proposal["payload_hash"],
            schedule_id=sched.id,
            result=result,
            run_id=kwargs.get("run_id"),
        )
        await db.commit()
    return result


class _null_lock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
