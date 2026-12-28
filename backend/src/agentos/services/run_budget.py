"""Effective run-budget accounting — W5.9–W5.12.

The model-call ledger is the single authority for what a run spent.
``result.total_cost`` only accumulates the harness's own reasoning
responses; image/media calls, sub-agent turns, and compaction summary
calls all write ledger rows that the old in-memory counter never saw.

This module projects settled spend from ``model_calls`` (reasoning +
image + sub-agent + compaction, minus session-lifecycle operations),
keeps bounded known-cost reservations for in-flight dispatches, and
prices a worst-case estimate for the next call so parallel work cannot
all pass the same stale check.

Unknown-price policy (pending the W0.7 contract decision, implemented
conservatively): a call whose cost assessment is ``unknown`` contributes
nothing to ``known`` spend — it is never treated as free — but it also
cannot be bounded, so it does not block dispatch. The run is marked
``budget_unenforceable`` via ``RunSpend.unpriced_calls`` so surfaces can
disclose that the ceiling was not fully enforceable.
"""

import asyncio
import json
import logging
import math
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.model_call import ModelCall
from .observability_spend import SESSION_LIFECYCLE_OPS

log = logging.getLogger(__name__)

_MILLION = 1_000_000.0
# Fallback output bound when the agent config leaves max_tokens unset —
# reservations are estimates, not charges; this only bounds the guess.
_DEFAULT_MAX_OUTPUT_TOKENS = 8192


@dataclass(frozen=True)
class RunSpend:
    """Settled ledger spend for one budget run."""

    known: float
    unpriced_calls: int
    calls: int = 0

    @property
    def unenforceable(self) -> bool:
        return self.unpriced_calls > 0


async def settled_run_spend(
    db: AsyncSession, run_id: str, *, sub_agent_id: str | None = None
) -> RunSpend:
    """Sum priced ledger spend attributed to ``run_id``.

    Attribution is ``run_id = X OR budget_run_id = X`` so compaction
    summaries (traced on their own Run row) still count against the run
    that triggered them. Session-lifecycle operations anchored to a run
    are excluded — they belong to the session, not the run.
    ``sub_agent_id`` scopes the projection to one sub-agent's calls.
    """
    operation = ModelCall.detail["operation"].as_string()
    cost_source = ModelCall.detail["cost_source"].as_string()
    filters = [
        or_(ModelCall.run_id == run_id, ModelCall.budget_run_id == run_id),
        or_(operation.is_(None), operation.not_in(SESSION_LIFECYCLE_OPS)),
    ]
    if sub_agent_id is not None:
        filters.append(ModelCall.sub_agent_id == sub_agent_id)
    rows = (await db.execute(select(ModelCall.cost, cost_source).where(*filters))).all()
    known = 0.0
    unpriced = 0
    for cost, source in rows:
        if source == "unknown":
            unpriced += 1
        else:
            known += cost or 0.0
    return RunSpend(known=known, unpriced_calls=unpriced, calls=len(rows))


async def compaction_run_rollup(db: AsyncSession, run_id: str) -> tuple[int, int, float]:
    """Sum a standalone compaction run's own ledger rows — ``run_id`` only,
    never ``budget_run_id``: the parent attribution already counts these
    calls against the conversation run's budget, and this rollup exists to
    give the compaction run's own trace honest token/cost totals."""
    cost_source = ModelCall.detail["cost_source"].as_string()
    operation = ModelCall.detail["operation"].as_string()
    rows = (
        await db.execute(
            select(ModelCall.tokens_in, ModelCall.tokens_out, ModelCall.cost, cost_source).where(
                ModelCall.run_id == run_id,
                # Session-close housekeeping anchored to the run sits outside
                # its recorded window — visible in the trace, never in totals.
                or_(operation.is_(None), operation.not_in(SESSION_LIFECYCLE_OPS)),
            )
        )
    ).all()
    tokens_in = sum(int(r[0] or 0) for r in rows)
    tokens_out = sum(int(r[1] or 0) for r in rows)
    # Priced rows only — unpriced spend is unknown, never zero.
    cost = sum(float(r[2] or 0.0) for r in rows if r[3] != "unknown")
    return tokens_in, tokens_out, cost


# --- In-process reservations -------------------------------------------
#
# asyncio is single-threaded and none of these helpers await, so
# check-and-set is atomic within the event loop. Reservations are keyed
# by the budget run id with a per-harness owner so a sub-agent's cleanup
# can never release the parent's in-flight estimate. They are process
# state only: a restart drops them, which is safe because reservations
# are re-derived per dispatch and settled spend always comes from the
# durable ledger.

_RESERVATIONS: dict[str, dict[str, float]] = {}


def reserve(budget_run_id: str, owner: str, amount: float) -> None:
    if amount <= 0:
        return
    owners = _RESERVATIONS.setdefault(budget_run_id, {})
    owners[owner] = owners.get(owner, 0.0) + amount


def settle(budget_run_id: str, owner: str, amount: float) -> None:
    """Release ``amount`` of ``owner``'s reservation (actual cost lands
    in the ledger separately — a reservation is never a charge)."""
    owners = _RESERVATIONS.get(budget_run_id)
    if not owners:
        return
    remaining = owners.get(owner, 0.0) - amount
    if remaining <= 1e-9:
        owners.pop(owner, None)
    else:
        owners[owner] = remaining
    if not owners:
        _RESERVATIONS.pop(budget_run_id, None)


def release_owner(budget_run_id: str, owner: str) -> None:
    owners = _RESERVATIONS.get(budget_run_id)
    if owners is not None:
        owners.pop(owner, None)
        if not owners:
            _RESERVATIONS.pop(budget_run_id, None)


def outstanding(budget_run_id: str) -> float:
    return sum(_RESERVATIONS.get(budget_run_id, {}).values())


def outstanding_for(budget_run_id: str, owner: str) -> float:
    return _RESERVATIONS.get(budget_run_id, {}).get(owner, 0.0)


def clear_run(budget_run_id: str) -> None:
    _RESERVATIONS.pop(budget_run_id, None)
    lock = _ENVELOPE_LOCKS.get(budget_run_id)
    # Only drop an idle lock — a held lock must stay canonical or a second
    # lock could let two dispatches check+reserve concurrently. The
    # get/check/pop sequence has no await, so it is atomic in the loop.
    if lock is not None and not lock.locked():
        _ENVELOPE_LOCKS.pop(budget_run_id, None)


# Check-then-reserve is NOT atomic on its own: the gate reads settled
# spend through an awaited DB query, so two sibling dispatches (parallel
# sub-agents, an image batch) could both observe headroom before either
# reserves. Reservations are in-process state, so a per-envelope
# asyncio.Lock makes the read-check-reserve section atomic within this
# process. Cross-process spend is arbitrated by the durable ledger,
# which every gate re-reads while holding the lock.
_ENVELOPE_LOCKS: dict[str, asyncio.Lock] = {}


def envelope_lock(budget_run_id: str) -> asyncio.Lock:
    lock = _ENVELOPE_LOCKS.get(budget_run_id)
    if lock is None:
        lock = asyncio.Lock()
        _ENVELOPE_LOCKS[budget_run_id] = lock
    return lock


async def settle_guarded(budget_run_id: str, owner: str, amount: float) -> None:
    """Release a reservation under the envelope lock.

    Settlement must be serialized with check+reserve: a gate holding the
    lock reads settled spend and outstanding reservations as one pair —
    if a sibling could release its reservation mid-read, the gate could
    observe stale settled spend together with zero reservations and
    dispatch over the ceiling (W5 review)."""
    async with envelope_lock(budget_run_id):
        settle(budget_run_id, owner, amount)


async def release_owner_guarded(budget_run_id: str, owner: str) -> None:
    async with envelope_lock(budget_run_id):
        release_owner(budget_run_id, owner)


# --- Pre-dispatch estimate ----------------------------------------------


def _rate_per_token(value: object) -> float | None:
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return f / _MILLION


def estimate_call_cost(
    accounting: object,
    *,
    input_tokens: int,
    max_output_tokens: int | None,
) -> float | None:
    """Worst-case known-cost estimate for one chat dispatch.

    Uses the frozen rate snapshot captured at run start — never a live
    catalog lookup, so the estimate cannot drift mid-run. Returns None
    when no usable rate authority exists (the call is then unbounded and
    simply unreserved; its settled cost still lands in the ledger).
    """
    pricing_raw = getattr(accounting, "pricing_json", None)
    if not pricing_raw:
        return None
    try:
        pricing = json.loads(pricing_raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(pricing, dict):
        return None
    in_rate = _rate_per_token(pricing.get("input"))
    out_candidates = [
        r
        for r in (
            _rate_per_token(pricing.get("output")),
            _rate_per_token(pricing.get("reasoning")),
        )
        if r is not None
    ]
    if in_rate is None or not out_candidates:
        return None
    out_rate = max(out_candidates)
    bound = (
        max_output_tokens
        if max_output_tokens and max_output_tokens > 0
        else _DEFAULT_MAX_OUTPUT_TOKENS
    )
    return input_tokens * in_rate + bound * out_rate
