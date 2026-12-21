"""Platform spend reads the call ledger, never estimates from run totals."""

from datetime import datetime

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.model_call import ModelCall
from ..models.run import Run


async def run_spend(db: AsyncSession, run_id: str) -> dict | None:
    """Project one run's call receipts, preserving unpriced calls and real zeroes."""
    calls = (
        await db.execute(
            select(ModelCall.cost, ModelCall.detail).where(
                or_(ModelCall.run_id == run_id, ModelCall.budget_run_id == run_id)
            )
        )
    ).all()
    if not calls:
        return None
    sources = []
    for cost, detail in calls:
        source = (detail or {}).get("cost_source")
        if source == "unknown" or (
            source not in ("provider", "litellm", "models_dev", "user_rate", "provider_rate")
            and cost <= 0
        ):
            return {"cost": None, "cost_source": "unknown"}
        sources.append(source)
    source = (
        "reported"
        if all(item == "provider" for item in sources)
        else (
            "estimated"
            if all(item in ("models_dev", "user_rate", "provider_rate") for item in sources)
            else "recorded"
        )
    )
    return {"cost": sum(cost for cost, _ in calls), "cost_source": source}


# Session-lifecycle calls carry a session-anchor run_id, not the run that
# caused them — counting them would inflate whichever run happened to be
# the anchor. They belong to the session, so per-run spend excludes them.
SESSION_LIFECYCLE_OPS = ("session_close_summary", "memory_extract", "session_title")


async def runs_ledger_cost(db: AsyncSession, run_ids: list[str]) -> dict[str, tuple[float, bool]]:
    """run_id → (ledger cost, has_any_calls) for per-run spend display.

    Sums every model_call attributed to the run except session-lifecycle
    operations. ``has_any_calls`` lets callers fall back to the recorded
    ``Run.cost`` for pre-ledger runs that have no call rows at all.
    """
    if not run_ids:
        return {}
    operation = ModelCall.detail["operation"].as_string()
    budget_key = func.coalesce(ModelCall.budget_run_id, ModelCall.run_id)
    rows = (
        await db.execute(
            select(
                budget_key,
                func.coalesce(func.sum(ModelCall.cost), 0.0),
                func.count(ModelCall.id),
            )
            .where(
                or_(
                    ModelCall.run_id.in_(run_ids),
                    ModelCall.budget_run_id.in_(run_ids),
                ),
                or_(operation.is_(None), operation.not_in(SESSION_LIFECYCLE_OPS)),
            )
            .group_by(budget_key)
        )
    ).all()
    return {rid: (cost or 0.0, True) for rid, cost, _ in rows if rid is not None}


async def lifecycle_spend(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    agent_id: str | None = None,
) -> dict:
    """Spend on session-lifecycle calls (close summary, memory extraction,
    session title) inside a window.

    These calls anchor to a session's latest run rather than the work that
    caused them, so per-run cost excludes them — this bucket keeps the
    remainder visible instead of letting run rows silently under-sum.
    """
    operation = ModelCall.detail["operation"].as_string()
    filters = [
        ModelCall.created_at >= since,
        operation.in_(SESSION_LIFECYCLE_OPS),
        or_(Run.id.is_(None), Run.is_test.is_(False)),
    ]
    if until is not None:
        filters.append(ModelCall.created_at < until)
    if agent_id is not None:
        filters.append(ModelCall.agent_id == agent_id)
    total_cost, call_count = (
        await db.execute(
            select(
                func.coalesce(func.sum(ModelCall.cost), 0.0),
                func.count(ModelCall.id),
            )
            .outerjoin(Run, ModelCall.run_id == Run.id)
            .where(*filters)
        )
    ).one()
    by_operation = dict(
        (
            await db.execute(
                select(operation, func.coalesce(func.sum(ModelCall.cost), 0.0))
                .outerjoin(Run, ModelCall.run_id == Run.id)
                .where(*filters)
                .group_by(operation)
            )
        ).all()
    )
    return {
        "cost": total_cost or 0.0,
        "calls": call_count or 0,
        "by_operation": by_operation,
    }


async def platform_spend(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    agent_id: str | None = None,
    provider_id: str | None = None,
    model: str | None = None,
    purpose: str | None = None,
    kind: str | None = None,
) -> dict:
    """Aggregate ledger values without estimating missing prices or token usage."""
    filters = [
        ModelCall.created_at >= since,
        or_(Run.id.is_(None), Run.is_test.is_(False)),
    ]
    if until is not None:
        filters.append(ModelCall.created_at < until)
    for column, value in (
        (ModelCall.agent_id, agent_id),
        (ModelCall.provider_id, provider_id),
        (ModelCall.model_name, model),
        (ModelCall.purpose, purpose),
        (ModelCall.kind, kind),
    ):
        if value is not None:
            filters.append(column == value)
    cost_source = ModelCall.detail["cost_source"].as_string()
    # Legacy zeroes have no pricing provenance. Positive legacy costs retain
    # their recorded value; an explicitly unknown source remains unpriced.
    priced = case(
        (cost_source == "unknown", 0),
        (cost_source.in_(("provider", "litellm", "models_dev", "user_rate", "provider_rate")), 1),
        (ModelCall.cost > 0, 1),
        else_=0,
    )
    calls = (
        select(
            ModelCall.id,
            ModelCall.run_id,
            ModelCall.agent_id,
            ModelCall.provider_id,
            ModelCall.model_name,
            ModelCall.kind,
            ModelCall.tokens_in,
            ModelCall.tokens_out,
            ModelCall.thinking_tokens,
            ModelCall.cached_tokens,
            ModelCall.cost,
            ModelCall.latency_ms,
            priced.label("priced"),
        )
        .outerjoin(Run, ModelCall.run_id == Run.id)
        .where(*filters)
        .subquery()
    )
    aggregates = (
        func.coalesce(func.sum(calls.c.cost), 0.0).label("total_cost"),
        func.count(calls.c.id).label("call_count"),
        func.count(func.distinct(calls.c.run_id)).label("run_count"),
        func.coalesce(func.sum(calls.c.tokens_in), 0).label("tokens_in"),
        func.coalesce(func.sum(calls.c.tokens_out), 0).label("tokens_out"),
        func.sum(calls.c.thinking_tokens).label("thinking_tokens"),
        func.sum(calls.c.cached_tokens).label("cached_tokens"),
        func.coalesce(func.sum(calls.c.latency_ms), 0).label("latency_ms"),
        func.coalesce(func.sum(calls.c.priced), 0).label("priced_calls"),
        func.count(calls.c.thinking_tokens).label("thinking_reported_calls"),
    )
    total = dict((await db.execute(select(*aggregates))).mappings().one())

    async def breakdown(*columns) -> list[dict]:
        rows = await db.execute(select(*columns, *aggregates).group_by(*columns).order_by(*columns))
        result = []
        for row in rows.mappings():
            item = dict(row)
            item["unpriced_calls"] = item["call_count"] - item["priced_calls"]
            result.append(item)
        return result

    return {
        "scope": "platform",
        "since": since.isoformat(),
        "until": until.isoformat() if until is not None else None,
        "total_cost": total["total_cost"],
        "total_calls": total["call_count"],
        "total_runs": total["run_count"],
        "total_tokens_in": total["tokens_in"],
        "total_tokens_out": total["tokens_out"],
        "thinking_tokens": total["thinking_tokens"],
        "cached_tokens": total["cached_tokens"],
        "latency_ms": total["latency_ms"],
        "priced_calls": total["priced_calls"],
        "unpriced_calls": total["call_count"] - total["priced_calls"],
        "thinking_reported_calls": total["thinking_reported_calls"],
        "by_kind": await breakdown(calls.c.kind),
        "by_provider": await breakdown(calls.c.provider_id),
        "by_model": await breakdown(calls.c.provider_id, calls.c.model_name),
        # A null agent bucket is explicit: unattributed work is not hidden.
        "by_agent": await breakdown(calls.c.agent_id),
    }
