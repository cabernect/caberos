"""W5.9–W5.12 — ledger-authoritative run budgets, reservations, and the
unknown-price policy."""

import json
import uuid
from types import SimpleNamespace

import pytest

from agentos.config_schema import AgentConfig, Limits, ModelConfig
from agentos.harness.loop import Harness
from agentos.harness.scripted_model import ScriptedModel, ScriptedResponse
from agentos.models.model_call import ModelCall
from agentos.services import run_budget
from agentos.syscall.protocol import SyscallResult


def _call(
    run_id: str,
    cost: float,
    *,
    cost_source: str | None = "provider",
    operation: str | None = None,
    budget_run_id: str | None = None,
    sub_agent_id: str | None = None,
    kind: str = "chat",
    purpose: str = "reasoning",
) -> ModelCall:
    detail = {}
    if cost_source is not None:
        detail["cost_source"] = cost_source
    if operation is not None:
        detail["operation"] = operation
    return ModelCall(
        id=str(uuid.uuid4()),
        run_id=run_id,
        budget_run_id=budget_run_id,
        sub_agent_id=sub_agent_id,
        kind=kind,
        purpose=purpose,
        cost=cost,
        detail=detail or None,
    )


@pytest.mark.asyncio
async def test_settled_spend_sums_priced_non_lifecycle_calls(db):
    rid = str(uuid.uuid4())
    db.add_all(
        [
            _call(rid, 0.10),
            _call(rid, 0.05, kind="image", purpose="image"),
            _call(rid, 0.20, sub_agent_id="sub-1"),
            # Session lifecycle anchored to the run — excluded.
            _call(rid, 9.99, operation="session_close_summary"),
            _call(rid, 9.99, operation="memory_extract"),
            _call(rid, 9.99, operation="session_title"),
            # Compaction counts toward the run that triggered it.
            _call(
                str(uuid.uuid4()),
                0.03,
                operation="compaction_summary",
                budget_run_id=rid,
            ),
        ]
    )
    await db.commit()

    spend = await run_budget.settled_run_spend(db, rid)
    assert spend.known == pytest.approx(0.38)
    assert spend.calls == 4
    assert spend.unpriced_calls == 0


@pytest.mark.asyncio
async def test_settled_spend_scopes_to_sub_agent(db):
    rid = str(uuid.uuid4())
    db.add_all(
        [
            _call(rid, 0.10),
            _call(rid, 0.20, sub_agent_id="sub-a"),
            _call(rid, 0.30, sub_agent_id="sub-b"),
        ]
    )
    await db.commit()

    scoped = await run_budget.settled_run_spend(db, rid, sub_agent_id="sub-a")
    assert scoped.known == pytest.approx(0.20)
    pool = await run_budget.settled_run_spend(db, rid)
    assert pool.known == pytest.approx(0.60)


@pytest.mark.asyncio
async def test_settled_spend_counts_unpriced_without_treating_as_free(db):
    rid = str(uuid.uuid4())
    db.add_all(
        [
            _call(rid, 0.10),
            _call(rid, 0.0, cost_source="unknown"),
        ]
    )
    await db.commit()

    spend = await run_budget.settled_run_spend(db, rid)
    assert spend.known == pytest.approx(0.10)
    assert spend.unpriced_calls == 1
    assert spend.unenforceable


@pytest.mark.asyncio
async def test_estimate_call_cost_uses_frozen_rates():
    accounting = SimpleNamespace(pricing_json=json.dumps({"input": 3.0, "output": 15.0}))
    # $3/1M input, $15/1M output: 1000 in + 500 out bound.
    estimate = run_budget.estimate_call_cost(accounting, input_tokens=1000, max_output_tokens=500)
    assert estimate == pytest.approx(1000 * 3e-6 + 500 * 15e-6)

    # No rate authority → unbounded → no reservation.
    assert run_budget.estimate_call_cost(None, input_tokens=1000, max_output_tokens=500) is None
    assert (
        run_budget.estimate_call_cost(
            SimpleNamespace(pricing_json="null"),
            input_tokens=1000,
            max_output_tokens=500,
        )
        is None
    )


def test_reservations_are_bounded_and_owner_scoped():
    rid = f"res-{uuid.uuid4()}"
    try:
        run_budget.reserve(rid, "owner-a", 0.20)
        run_budget.reserve(rid, "owner-b", 0.05)
        assert run_budget.outstanding(rid) == pytest.approx(0.25)
        assert run_budget.outstanding_for(rid, "owner-a") == pytest.approx(0.20)

        run_budget.settle(rid, "owner-a", 0.20)
        assert run_budget.outstanding(rid) == pytest.approx(0.05)

        run_budget.release_owner(rid, "owner-b")
        assert run_budget.outstanding(rid) == 0.0
    finally:
        run_budget.clear_run(rid)


def _gate_ctx(run_id: str, *, sub_agent_id: str | None = None, owner: str | None = None):
    return SimpleNamespace(
        budget_run_id=run_id,
        run_id=owner or run_id,
        result=SimpleNamespace(total_cost=0.0),
        last_unpriced_calls=0,
        syscall_handler=SimpleNamespace(_sub_agent_id=sub_agent_id),
    )


@pytest.mark.asyncio
async def test_cost_gate_blocks_when_ledger_spend_hits_ceiling(db):
    """Pre-existing ledger spend (e.g. an image call from an earlier turn)
    counts against the ceiling before the next dispatch."""
    rid = str(uuid.uuid4())
    db.add(_call(rid, 0.5, kind="image", purpose="image"))
    await db.commit()

    harness = Harness(model=ScriptedModel([]))
    ctx = _gate_ctx(rid)
    error = await harness._cost_limit_error(
        ctx, max_cost=0.4, envelope_ceiling=0.4, is_budget_owner=True
    )
    assert error is not None

    # Below the ceiling → dispatch allowed.
    ok_ctx = _gate_ctx(rid)
    assert (
        await harness._cost_limit_error(
            ok_ctx, max_cost=0.6, envelope_ceiling=0.6, is_budget_owner=True
        )
        is None
    )


@pytest.mark.asyncio
async def test_cost_gate_counts_in_flight_reservations(db):
    rid = str(uuid.uuid4())
    try:
        run_budget.reserve(rid, "other-owner", 0.3)
        harness = Harness(model=ScriptedModel([]))
        ctx = _gate_ctx(rid)
        # 0.3 settled-equivalent reservation + 0.2 estimate > 0.5 ceiling.
        error = await harness._cost_limit_error(
            ctx,
            max_cost=0.5,
            envelope_ceiling=0.5,
            is_budget_owner=True,
            extra=0.2,
        )
        assert error is not None
    finally:
        run_budget.clear_run(rid)


@pytest.mark.asyncio
async def test_parallel_owners_share_one_envelope(db):
    """W5.12: two in-flight dispatches (e.g. parallel sub-agents) hold
    reservations against the SAME budget pool — the second cannot pass
    the gate on spend the first hasn't settled yet."""
    rid = str(uuid.uuid4())
    try:
        run_budget.reserve(rid, "owner-a", 0.30)
        run_budget.reserve(rid, "owner-b", 0.30)
        harness = Harness(model=ScriptedModel([]))
        ctx = _gate_ctx(rid, owner="owner-c")
        # 0.6 outstanding + 0.1 estimate >= 0.65 ceiling → denied even
        # though settled ledger spend is zero.
        error = await harness._cost_limit_error(
            ctx,
            max_cost=0.65,
            envelope_ceiling=0.65,
            is_budget_owner=True,
            extra=0.1,
        )
        assert error is not None
        # After owner-a settles, owner-b's reservation alone fits.
        run_budget.settle(rid, "owner-a", 0.30)
        assert (
            await harness._cost_limit_error(
                ctx,
                max_cost=0.65,
                envelope_ceiling=0.65,
                is_budget_owner=True,
                extra=0.1,
            )
            is None
        )
    finally:
        run_budget.clear_run(rid)


@pytest.mark.asyncio
async def test_cost_gate_sub_agent_envelope_includes_siblings(db):
    """A sub-agent's dispatch is denied when the PARENT pool (its own +
    sibling spend) reaches the parent ceiling, even under its own cap."""
    rid = str(uuid.uuid4())
    db.add_all(
        [
            _call(rid, 0.4, sub_agent_id="sub-a"),
            _call(rid, 0.4, sub_agent_id="sub-b"),
        ]
    )
    await db.commit()

    harness = Harness(model=ScriptedModel([]))
    ctx = _gate_ctx(rid, sub_agent_id="sub-b")
    # Own scoped spend 0.4 < own cap 0.5, but pool 0.8 >= parent 0.5.
    error = await harness._cost_limit_error(
        ctx, max_cost=0.5, envelope_ceiling=0.5, is_budget_owner=False
    )
    assert "Parent run cost limit" in error


@pytest.mark.asyncio
async def test_run_blocks_dispatch_on_ledger_spend(db):
    """End-to-end: ledger spend attributed to the run id stops the first
    model dispatch — no provider call is made."""
    rid = str(uuid.uuid4())
    db.add(_call(rid, 0.5))
    await db.commit()

    class Handler:
        def __init__(self):
            self.db = db

        async def mediate(self, call, **kwargs):
            return SyscallResult(output={"ok": True}, allowed=True)

    model = ScriptedModel([ScriptedResponse(content="never reached")])
    config = AgentConfig(
        id="budget-test",
        name="Budget",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_cost_per_run=0.4),
    )
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="go",
        syscall_handler=Handler(),
        run_id=rid,
    )
    assert result.status == "limit_exceeded"
    assert len(model.seen_calls) == 0


@pytest.mark.asyncio
async def test_image_call_mid_run_counts_toward_next_gate(db):
    """W5.12: chat below limit, then an image-kind ledger write (as a
    tool would produce) pushes settled spend over — the NEXT dispatch
    is denied even though total_cost never saw the image call."""
    rid = str(uuid.uuid4())

    class ImageHandler:
        def __init__(self):
            self.db = db
            self.mediated = False

        async def mediate(self, call, **kwargs):
            if not self.mediated:
                self.mediated = True
                # Simulate the image tool's ledger write — attributed to
                # the run, kind="image", priced.
                db.add(_call(rid, 0.45, kind="image", purpose="image"))
                await db.commit()
            return SyscallResult(output={"ok": True}, allowed=True)

    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "t1", "name": "image_generate", "args": {}}],
                cost=0.10,
                cost_source="provider",
            ),
            ScriptedResponse(content="never reached"),
        ]
    )
    config = AgentConfig(
        id="img-budget",
        name="Img",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_cost_per_run=0.5),
    )
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="make an image",
        syscall_handler=ImageHandler(),
        run_id=rid,
    )
    # 0.10 chat + 0.45 image = 0.55 >= 0.5 → second dispatch blocked.
    assert result.status == "limit_exceeded"
    assert len(model.seen_calls) == 1


@pytest.mark.asyncio
async def test_charged_failed_call_still_counts(db):
    """W5.12: a provider call that errored AFTER billing (status=error,
    cost>0) still counts toward settled spend."""
    rid = str(uuid.uuid4())
    failed = _call(rid, 0.5)
    failed.status = "error"
    db.add(failed)
    await db.commit()

    harness = Harness(model=ScriptedModel([]))
    error = await harness._cost_limit_error(
        _gate_ctx(rid), max_cost=0.4, envelope_ceiling=0.4, is_budget_owner=True
    )
    assert error is not None


@pytest.mark.asyncio
async def test_cost_gate_exact_boundary_and_zero_ceiling(db):
    """Spend == ceiling blocks (>=, not >); a zero ceiling blocks any
    billable dispatch outright."""
    rid = str(uuid.uuid4())
    db.add(_call(rid, 0.5))
    await db.commit()

    harness = Harness(model=ScriptedModel([]))
    # Exact boundary: 0.5 settled + 0 extra >= 0.5 → blocked.
    assert (
        await harness._cost_limit_error(
            _gate_ctx(rid), max_cost=0.5, envelope_ceiling=0.5, is_budget_owner=True
        )
        is not None
    )
    # Zero ceiling with any positive spend → blocked.
    assert (
        await harness._cost_limit_error(
            _gate_ctx(rid), max_cost=0.0, envelope_ceiling=0.0, is_budget_owner=True
        )
        is not None
    )


@pytest.mark.asyncio
async def test_run_reports_unpriced_calls(db):
    """A call with unknown cost marks the run's budget as not fully
    enforceable — disclosed, never treated as zero-cost-free."""

    class Handler:
        def __init__(self):
            self.db = db

        async def mediate(self, call, **kwargs):
            return SyscallResult(output={"ok": True}, allowed=True)

    model = ScriptedModel([ScriptedResponse(content="done", cost=0.01, cost_source="unknown")])
    config = AgentConfig(
        id="unpriced-test",
        name="Unpriced",
        model=ModelConfig(provider_id="p", name="m"),
    )
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="go",
        syscall_handler=Handler(),
        run_id=str(uuid.uuid4()),
    )
    assert result.status == "completed"
    assert result.budget_unpriced_calls >= 1


@pytest.mark.asyncio
async def test_billable_tool_denied_before_execution(db):
    """W5.12/D09 (review): a cost-bearing capability is gated BEFORE the
    tool body runs — settled spend + its per-dispatch estimate vs the
    ceiling marks the call budget_denial, and the mediator produces the
    terminal denied result (barrier + audit intact, no execution)."""
    from agentos.capabilities.builtin import register_builtin_capabilities

    register_builtin_capabilities()
    rid = str(uuid.uuid4())
    db.add(_call(rid, 0.30))
    await db.commit()

    class Handler:
        def __init__(self):
            self.db = db
            self.mediated = 0
            self.denial_seen = None

        async def mediate(self, call, **kwargs):
            self.mediated += 1
            # Emulate the mediator's budget_denial path: terminal denied
            # result, never executes the capability body.
            if call.budget_denial:
                self.denial_seen = call.budget_denial
                return SyscallResult(
                    allowed=False,
                    status="denied",
                    denied_reason=call.budget_denial,
                    output=call.budget_denial,
                )
            return SyscallResult(output={"ok": True}, allowed=True)

    handler = Handler()
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[{"id": "t1", "name": "image_generate", "args": {}}],
                cost=0.001,
                cost_source="provider",
            ),
            ScriptedResponse(content="done", cost=0.001, cost_source="provider"),
        ]
    )
    config = AgentConfig(
        id="billable-gate",
        name="Billable",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_cost_per_run=0.40),
    )
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="make an image",
        syscall_handler=handler,
        run_id=rid,
    )
    # 0.30 settled + 0.001 turn + 0.25 image estimate = 0.551 >= 0.40 →
    # denied. The call still reaches mediate (marked) so the approval
    # barrier and audit path stay intact.
    assert result.status == "completed"
    assert handler.mediated == 1
    assert handler.denial_seen is not None
    assert result.tool_calls_made[0]["allowed"] is False
    assert result.tool_calls_made[0]["status"] == "denied"


@pytest.mark.asyncio
async def test_parallel_billable_calls_share_one_reservation(db):
    """Two image calls in ONE batch: the first holds a 0.25 reservation,
    the second sees it as outstanding spend and is denied — the batch
    cannot overshoot the envelope."""
    from agentos.capabilities.builtin import register_builtin_capabilities

    register_builtin_capabilities()
    rid = str(uuid.uuid4())

    class Handler:
        def __init__(self):
            self.db = db
            self.mediated = 0

        async def mediate(self, call, **kwargs):
            self.mediated += 1
            if call.budget_denial:
                return SyscallResult(
                    allowed=False,
                    status="denied",
                    denied_reason=call.budget_denial,
                    output=call.budget_denial,
                )
            # Like the real image tool: the charge lands in the ledger
            # inside the mediated call, before it returns.
            db.add(_call(rid, 0.20, kind="image", purpose="image"))
            await db.commit()
            return SyscallResult(output={"ok": True}, allowed=True)

    handler = Handler()
    model = ScriptedModel(
        [
            ScriptedResponse(
                tool_calls=[
                    {"id": "a", "name": "image_generate", "args": {}},
                    {"id": "b", "name": "image_generate", "args": {}},
                ],
                cost=0.001,
                cost_source="provider",
            ),
            ScriptedResponse(content="done", cost=0.001, cost_source="provider"),
        ]
    )
    config = AgentConfig(
        id="billable-batch",
        name="Batch",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_cost_per_run=0.30),
    )
    result = await Harness(model=model).run(
        agent_config=config,
        session=None,
        message="two images",
        syscall_handler=handler,
        run_id=rid,
    )
    # First: 0.001 + 0 + 0.25 < 0.30 → executes, settles $0.20. Second sees
    # either the held reservation or the settled charge — both put it over
    # 0.30 → denied via the mediator path. Both calls reach mediate; only
    # one billable dispatch actually executes.
    assert handler.mediated == 2
    statuses = sorted(t["status"] for t in result.tool_calls_made)
    assert statuses == ["denied", "ok"]


@pytest.mark.asyncio
async def test_reservation_held_until_ledger_write(db, monkeypatch):
    """The estimate reservation must still be outstanding while
    _record_model_call writes the ledger — releasing it at response time
    opens a phantom-headroom window for parallel dispatches."""
    monkeypatch.setattr(run_budget, "estimate_call_cost", lambda *a, **k: 0.10)
    rid = str(uuid.uuid4())

    class Handler:
        def __init__(self):
            self.db = db

        async def mediate(self, call, **kwargs):
            return SyscallResult(output={"ok": True}, allowed=True)

    harness = Harness(
        model=ScriptedModel([ScriptedResponse(content="done", cost=0.01, cost_source="provider")])
    )
    seen: dict[str, float] = {}
    orig = harness._record_model_call

    async def spy(*args, **kwargs):
        seen["outstanding"] = run_budget.outstanding(rid)
        return await orig(*args, **kwargs)

    harness._record_model_call = spy
    await harness.run(
        agent_config=AgentConfig(
            id="reserve-hold",
            name="Reserve",
            model=ModelConfig(provider_id="p", name="m"),
        ),
        session=None,
        message="go",
        syscall_handler=Handler(),
        run_id=rid,
    )
    assert seen["outstanding"] == pytest.approx(0.10)
    assert run_budget.outstanding(rid) == 0.0


def test_parent_cost_ceiling_uses_effective_parent_limit():
    """A heartbeat parent's heartbeat ceiling — not the regular per-run
    limit — bounds delegated spend; nested sub-agents inherit the
    tightest ceiling up the chain."""
    from agentos.capabilities.tools.subagent import _parent_cost_ceiling
    from agentos.config_schema import HeartbeatConfig

    cfg = AgentConfig(
        id="ceil",
        name="Ceil",
        model=ModelConfig(provider_id="p", name="m"),
        limits=Limits(max_cost_per_run=1.0),
        heartbeat=HeartbeatConfig(max_cost_per_heartbeat=0.03),
    )
    assert _parent_cost_ceiling(cfg, "heartbeat", None) == 0.03
    assert _parent_cost_ceiling(cfg, "user_message", None) == 1.0

    class _Handler:
        _parent_cost_ceiling = 0.02

    assert _parent_cost_ceiling(cfg, "user_message", _Handler()) == 0.02


@pytest.mark.asyncio
async def test_spawn_context_carries_parent_trigger(db):
    """run_subagent derives the parent's effective ceiling from the spawn
    context — the harness must publish its real trigger there (the
    mediator does not inject kwargs['trigger'] for tool calls)."""

    class Handler:
        def __init__(self):
            self.db = db
            self._spawn_context = {}

        async def mediate(self, call, **kwargs):
            return SyscallResult(output={"ok": True}, allowed=True)

    handler = Handler()
    await Harness(model=ScriptedModel([ScriptedResponse(content="done", cost=0.001)])).run(
        agent_config=AgentConfig(
            id="spawn-ctx",
            name="Spawn",
            model=ModelConfig(provider_id="p", name="m"),
        ),
        session=None,
        message="go",
        syscall_handler=handler,
        run_id=str(uuid.uuid4()),
        trigger="heartbeat",
    )
    assert handler._spawn_context["trigger"] == "heartbeat"


@pytest.mark.asyncio
async def test_compaction_run_rollup_sums_own_rows_only(db):
    """The rollup feeds standalone compaction Run rows their trace totals:
    the run's own ledger rows (tokens always, priced cost only) — never the
    parent conversation run's rows, even though those share budget
    attribution in the other direction."""
    compaction_rid = str(uuid.uuid4())
    parent_rid = str(uuid.uuid4())
    priced = _call(compaction_rid, 0.07, purpose="compaction")
    priced.tokens_in, priced.tokens_out = 5647, 7798
    unpriced = _call(compaction_rid, 0.0, cost_source="unknown", purpose="compaction")
    unpriced.tokens_in, unpriced.tokens_out = 7736, 1000
    # Parent-side rows must never leak into the compaction run's rollup.
    parent_row = _call(parent_rid, 0.42)
    parent_row.tokens_in, parent_row.tokens_out = 100, 50
    # Session-close housekeeping anchored to the run stays out of its
    # totals — it sits outside the run's recorded window by design.
    housekeeping = _call(compaction_rid, 9.99, operation="session_close_summary")
    housekeeping.tokens_in, housekeeping.tokens_out = 7205, 512
    db.add_all([priced, unpriced, parent_row, housekeeping])
    await db.flush()

    tokens_in, tokens_out, cost = await run_budget.compaction_run_rollup(db, compaction_rid)
    assert tokens_in == 5647 + 7736
    assert tokens_out == 7798 + 1000
    assert cost == pytest.approx(0.07)  # unpriced row contributes nothing

    empty = await run_budget.compaction_run_rollup(db, str(uuid.uuid4()))
    assert empty == (0, 0, 0.0)
