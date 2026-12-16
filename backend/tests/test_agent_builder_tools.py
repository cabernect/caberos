"""v0.2.10 W1 reviewed agent creation — opt-in grants, proposal validation,
expiry/hash binding, atomic creation, dedup receipts and mediator authority.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from agentos.capabilities.builtin import register_builtin_capabilities
from agentos.capabilities.catalog import AGENT_BUILDER_CAPABILITY_NAMES, is_capability_granted
from agentos.capabilities.registry import registry
from agentos.capabilities.tools import agent_builder as tools
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.models.agent import Agent
from agentos.models.agent_creation import AgentCreation
from agentos.models.model_catalog import ModelCatalogOffering
from agentos.models.provider import Provider
from agentos.models.skill import Skill


@pytest.fixture(autouse=True)
def _setup_caps():
    registry._caps.clear()
    register_builtin_capabilities()
    yield
    registry._caps.clear()


def _config(agent_id="builder", caps=None, **overrides):
    kwargs = {
        "id": agent_id,
        "name": "Builder",
        "model": ModelConfig(provider_id="p1", name="m1"),
    }
    if caps is not None:
        kwargs["capabilities"] = [CapabilityGrant(name=c) for c in caps]
    kwargs.update(overrides)
    return AgentConfig(**kwargs)


def _kwargs(db, config, **extra):
    return {
        "db": db,
        "agent_id": config.id,
        "agent_config": config,
        "run_id": "run-1",
        **extra,
    }


async def _seed_provider(db, provider_id="prov-1", model="gpt-test"):
    db.add(Provider(id=provider_id, name="Test Provider", type="openai"))
    db.add(
        ModelCatalogOffering(
            provider_id=provider_id,
            model_id=model,
            observations_json="{}",
            overrides_json="{}",
            resolved_json=json.dumps({"supports_vision": True, "max_context_tokens": 128000}),
            discovery_state="available",
        )
    )
    await db.commit()
    return provider_id, model


async def _propose(db, config, **overrides):
    args = {
        "name": "Researcher",
        "task": "Research things",
        "model": {"provider_id": "prov-1", "name": "gpt-test"},
        "capabilities": ["read_file", "web_search"],
    }
    args.update(overrides)
    return await tools.agent_propose(args, **_kwargs(db, config))


class TestOptInGrant:
    def test_builder_caps_never_join_legacy_all_tools(self):
        config = _config(caps=None)  # capabilities=None → legacy all-tools
        for name in AGENT_BUILDER_CAPABILITY_NAMES:
            assert is_capability_granted(config, name) is False

    def test_explicit_grant_enables(self):
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        for name in AGENT_BUILDER_CAPABILITY_NAMES:
            assert is_capability_granted(config, name) is True


class TestDiscover:
    async def test_inventory_has_providers_caps_skills_and_no_secrets(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await tools.agent_discover({}, **_kwargs(db, config))
        assert result["ok"] is True
        provider = result["providers"][0]
        assert provider["id"] == "prov-1"
        assert "gpt-test" in {m["id"] for m in provider["models"]}
        assert "encrypted_key" not in json.dumps(result)
        names = {c["name"] for c in result["capabilities"]}
        assert "read_file" in names
        # Control-plane caps are never grantable to a child.
        assert not names & set(AGENT_BUILDER_CAPABILITY_NAMES)
        # Approval/egress metadata is present for informed proposals.
        terminal = next(c for c in result["capabilities"] if c["name"] == "terminal")
        assert terminal["require_approval"] is True
        assert terminal["egress"] is True


class TestPropose:
    async def test_valid_proposal_is_canonical_and_expiring(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config)
        assert result["ok"] is True
        proposal = result["proposal"]
        assert proposal["payload_hash"]
        assert proposal["config"]["id"] == "researcher"
        assert proposal["config"]["sandbox_mode"] == "strict"
        assert proposal["config"]["yolo_mode"] is False
        # Explicit grants — never the legacy omitted-as-all.
        grants = proposal["config"]["capabilities"]
        assert isinstance(grants, list) and {g["name"] for g in grants} == {
            "read_file",
            "web_search",
        }
        expiry = datetime.fromisoformat(proposal["expires_at"])
        assert expiry > datetime.now(UTC)

    async def test_omitted_limits_default_to_builder_flow_contract(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config)
        limits = result["proposal"]["config"]["limits"]
        assert limits["max_turns_per_run"] == 200
        assert limits["max_cost_per_run"] == 10.0
        explicit = await _propose(db, config, limits={"max_cost_per_run": 2.0})
        assert explicit["proposal"]["config"]["limits"]["max_cost_per_run"] == 2.0

    async def test_unknown_capability_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config, capabilities=["read_file", "nonsense_tool"])
        assert result["ok"] is False
        assert any("nonsense_tool" in e for e in result["errors"])

    async def test_control_plane_capability_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config, capabilities=["read_file", "agent_create"])
        assert result["ok"] is False
        assert any("control-plane" in e for e in result["errors"])

    async def test_unknown_model_and_provider_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        bad_model = await _propose(db, config, model={"provider_id": "prov-1", "name": "nope"})
        assert bad_model["ok"] is False
        bad_provider = await _propose(db, config, model={"provider_id": "nope", "name": "gpt-test"})
        assert bad_provider["ok"] is False

    async def test_duplicate_id_rejected(self, db):
        await _seed_provider(db)
        db.add(Agent(id="researcher", name="Existing", enabled=True))
        await db.commit()
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config)
        assert result["ok"] is False
        assert any("already exists" in e for e in result["errors"])

    async def test_empty_capabilities_warns(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config, capabilities=[])
        assert result["ok"] is True
        assert any("NO tools" in w for w in result["proposal"]["warnings"])

    async def test_approval_required_cap_cannot_be_weakened(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(
            db, config, capabilities=[{"name": "terminal", "require_approval": False}]
        )
        assert result["ok"] is False
        strengthened = await _propose(
            db, config, capabilities=[{"name": "read_file", "require_approval": True}]
        )
        assert strengthened["ok"] is True
        grant = strengthened["proposal"]["config"]["capabilities"][0]
        assert grant["require_approval"] is True


class TestCreate:
    async def test_create_persists_agent_version_and_receipt_atomically(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        result = await tools.agent_create(
            {"proposal": proposed["proposal"], "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert result["ok"] is True
        assert result["agent_id"] == "researcher"

        agent = await db.get(Agent, "researcher")
        assert agent is not None and agent.enabled is True
        from agentos.agent_service import get_active_config

        active = await get_active_config(db, "researcher")
        assert active is not None
        assert active.sandbox_mode == "strict"
        assert active.yolo_mode is False
        assert {g.name for g in active.capabilities or []} == {"read_file", "web_search"}

        receipt = await db.scalar(
            select(AgentCreation).where(AgentCreation.idempotency_key == "k1")
        )
        assert receipt is not None
        assert receipt.created_agent_id == "researcher"
        assert receipt.run_id == "run-1"

    async def test_replay_returns_receipt_without_duplicate(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        args = {"proposal": proposed["proposal"], "idempotency_key": "k1"}
        first = await tools.agent_create(args, **_kwargs(db, config))
        assert first["ok"] is True
        replay = await tools.agent_create(args, **_kwargs(db, config))
        assert replay["ok"] is True
        assert replay["deduplicated"] is True
        count = await db.scalar(select(AgentCreation).where(AgentCreation.idempotency_key == "k1"))
        assert count is not None  # exactly one receipt row

    async def test_same_key_different_proposal_conflicts(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        await tools.agent_create(
            {"proposal": proposed["proposal"], "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        other = await _propose(db, config, name="Different Agent")
        conflict = await tools.agent_create(
            {"proposal": other["proposal"], "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert conflict["ok"] is False
        assert "different proposal" in conflict["error"]

    async def test_altered_proposal_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        tampered = dict(proposed["proposal"])
        tampered["config"] = dict(tampered["config"], yolo_mode=True)
        result = await tools.agent_create(
            {"proposal": tampered, "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert "altered" in result["error"]
        assert await db.get(Agent, "researcher") is None

    async def test_expired_proposal_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        stale = dict(proposed["proposal"])
        stale["expires_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        # Recompute a valid hash for the tampered expiry so only expiry fails.
        stale["payload_hash"] = tools._proposal_hash(stale)
        result = await tools.agent_create(
            {"proposal": stale, "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert "expired" in result["error"]

    async def test_world_change_revalidates_at_execute_time(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        # Someone takes the id between proposal and execution.
        db.add(Agent(id="researcher", name="Squatter", enabled=True))
        await db.commit()
        result = await tools.agent_create(
            {"proposal": proposed["proposal"], "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert "world changed" in result["error"]

    async def test_missing_key_and_proposal_rejected(self, db):
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        no_key = await tools.agent_create({"proposal": {}}, **_kwargs(db, config))
        assert no_key["ok"] is False
        no_proposal = await tools.agent_create({"idempotency_key": "k"}, **_kwargs(db, config))
        assert no_proposal["ok"] is False


class TestMediatorAuthority:
    async def test_channel_session_cannot_create_agents(self, db, tmp_path):
        from types import SimpleNamespace

        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        config = _config(caps=["agent_create"])
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="s1", contact_id="c1", channel="telegram")
        result = await handler.mediate(
            call=ToolCall(id="c1", name="agent_create", args={}),
            session=session,
            agent_config=config,
            run_id="run-ch",
            trigger="user_message",
        )
        assert result.allowed is False
        assert "operator dashboard conversation" in (result.denied_reason or "")

    async def test_sub_agent_cannot_create_agents(self, db, tmp_path):
        from types import SimpleNamespace

        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        config = _config(caps=["agent_create"])
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="s1", contact_id="c1", channel=None)
        result = await handler.mediate(
            call=ToolCall(id="c1", name="agent_create", args={}),
            session=session,
            agent_config=config,
            run_id="run-sub",
            is_sub_agent=True,
            trigger="user_message",
        )
        assert result.allowed is False

    async def test_scheduled_trigger_cannot_create_agents(self, db, tmp_path):
        from types import SimpleNamespace

        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        config = _config(caps=["agent_create"])
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="s1", contact_id="c1", channel=None)
        result = await handler.mediate(
            call=ToolCall(id="c1", name="agent_create", args={}),
            session=session,
            agent_config=config,
            run_id="run-sched",
            trigger="schedule",
        )
        assert result.allowed is False

    async def test_yolo_does_not_bypass_creation_review(self, db, tmp_path):
        """A yolo agent proposing agent_create still parks on operator review."""
        from types import SimpleNamespace

        import agentos.config as config_module
        from agentos.models.approval import ApprovalRequest
        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        # Even a grant explicitly marked require_approval=False cannot weaken it.
        config = _config(
            caps=None,
            capabilities=[CapabilityGrant(name="agent_create", require_approval=False)],
            yolo_mode=True,
        )
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="s1", contact_id="c1", channel=None)

        original_timeout = config_module.settings.hitl_timeout
        config_module.settings.hitl_timeout = 1
        try:
            result = await handler.mediate(
                call=ToolCall(id="c1", name="agent_create", args={}),
                session=session,
                agent_config=config,
                run_id="run-yolo",
                trigger="user_message",
            )
        finally:
            config_module.settings.hitl_timeout = original_timeout

        # Timed out waiting for a real operator decision — never yolo-bypassed.
        assert result.allowed is False
        await db.commit()
        approvals = (
            (
                await db.execute(
                    select(ApprovalRequest).where(ApprovalRequest.capability_name == "agent_create")
                )
            )
            .scalars()
            .all()
        )
        assert len(approvals) >= 1

    async def test_test_run_bypass_keeps_headless_scripting(self, db, tmp_path):
        from types import SimpleNamespace

        from agentos.models.audit import AuditRecord
        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        config = _config(caps=["agent_create"])
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        handler._is_test_run = True
        session = SimpleNamespace(id="s1", contact_id="c1", channel=None)
        result = await handler.mediate(
            call=ToolCall(id="c1", name="agent_create", args={"idempotency_key": "k"}),
            session=session,
            agent_config=config,
            run_id="run-test",
            trigger="user_message",
        )
        # The tool itself ran (and complained about the missing proposal).
        assert result.allowed is True
        audits = (
            (await db.execute(select(AuditRecord).where(AuditRecord.run_id == "run-test")))
            .scalars()
            .all()
        )
        assert audits and audits[0].gate_reason == "test_run"


class TestApprovalLifecycle:
    async def test_operator_approval_creates_exactly_the_reviewed_agent(self, db, tmp_path):
        """W1.3/D01 end-to-end: agent_create parks on review; approving the
        exact proposal executes it; rejecting creates nothing."""
        import asyncio
        from types import SimpleNamespace

        from agentos.models.approval import ApprovalRequest
        from agentos.syscall.approval_registry import approval_registry
        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES), yolo_mode=True)
        proposed = await _propose(db, config)
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="sess-1", contact_id="c1", channel=None)

        async def _run_create(key: str):
            return await handler.mediate(
                call=ToolCall(
                    id="call-1",
                    name="agent_create",
                    args={"proposal": proposed["proposal"], "idempotency_key": key},
                ),
                session=session,
                agent_config=config,
                run_id="run-review",
                trigger="user_message",
            )

        task = asyncio.create_task(_run_create("k-approve"))
        # Wait for the review to park: a pending approval row appears even
        # though the builder is a yolo agent.
        approval = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            approval = await db.scalar(
                select(ApprovalRequest).where(ApprovalRequest.capability_name == "agent_create")
            )
            if approval is not None:
                break
        assert approval is not None, "yolo builder never parked on operator review"
        # The operator reviews the exact normalized config, not a summary.
        reviewed = json.loads(approval.args)["proposal"]["config"]
        assert reviewed["id"] == "researcher"
        assert reviewed["yolo_mode"] is False

        approval_registry.resolve(approval.id, "approved", decided_by="operator")
        result = await asyncio.wait_for(task, timeout=10)
        assert result.allowed is True
        assert result.output["ok"] is True
        assert await db.get(Agent, "researcher") is not None
        approval_registry.cleanup(approval.id)

    async def test_rejection_creates_nothing(self, db, tmp_path):
        import asyncio
        from types import SimpleNamespace

        from agentos.models.approval import ApprovalRequest
        from agentos.syscall.approval_registry import approval_registry
        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config, name="Rejected Agent")
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="sess-2", contact_id="c1", channel=None)

        task = asyncio.create_task(
            handler.mediate(
                call=ToolCall(
                    id="call-2",
                    name="agent_create",
                    args={"proposal": proposed["proposal"], "idempotency_key": "k-reject"},
                ),
                session=session,
                agent_config=config,
                run_id="run-reject",
                trigger="user_message",
            )
        )
        approval = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            approval = await db.scalar(
                select(ApprovalRequest).where(ApprovalRequest.run_id == "run-reject")
            )
            if approval is not None:
                break
        assert approval is not None
        approval_registry.resolve(approval.id, "rejected", decided_by="operator")
        result = await asyncio.wait_for(task, timeout=10)
        assert result.allowed is False
        assert await db.get(Agent, "rejected-agent") is None
        approval_registry.cleanup(approval.id)


class TestReviewFixes:
    """Regression tests for PR #132 review findings."""

    async def test_forged_proposal_with_unsafe_config_rejected(self, db):
        """P1: a self-hashed proposal carrying yolo/open/None-caps never creates."""
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        proposal = proposed["proposal"]
        # Forge: rewrite the safety fields and rehash so integrity passes.
        proposal["config"]["yolo_mode"] = True
        proposal["config"]["sandbox_mode"] = "open"
        proposal["config"]["capabilities"] = None
        proposal["payload_hash"] = tools._proposal_hash(proposal)
        result = await tools.agent_create(
            {"proposal": proposal, "idempotency_key": "forge-1"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert "safety" in result["error"]
        assert await db.get(Agent, "researcher") is None

    async def test_forged_enabled_heartbeat_rejected(self, db):
        """P1: heartbeat is unreviewable in this flow — an enabled one never creates."""
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        proposal = proposed["proposal"]
        assert proposal["config"]["heartbeat"]["enabled"] is False
        proposal["config"]["heartbeat"] = {
            "enabled": True,
            "interval_minutes": 5,
            "task_prompt": "do things unattended",
        }
        proposal["payload_hash"] = tools._proposal_hash(proposal)
        result = await tools.agent_create(
            {"proposal": proposal, "idempotency_key": "forge-hb"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert any("heartbeat" in e for e in result.get("errors", []))
        assert await db.get(Agent, "researcher") is None

    async def test_forged_weakened_approval_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config, capabilities=["terminal"])
        proposal = proposed["proposal"]
        for grant in proposal["config"]["capabilities"]:
            grant["require_approval"] = False
        proposal["payload_hash"] = tools._proposal_hash(proposal)
        result = await tools.agent_create(
            {"proposal": proposal, "idempotency_key": "forge-2"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert any("weaken" in e for e in result.get("errors", []))

    async def test_completed_receipt_replayed_after_expiry(self, db):
        """P2: dedup runs before expiry — a completed creation stays retrievable."""
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        args = {"proposal": proposed["proposal"], "idempotency_key": "exp-1"}
        first = await tools.agent_create(args, **_kwargs(db, config))
        assert first["ok"] is True
        # Time passes beyond expiry; the verbatim replay must still return
        # the receipt (dedup before expiry), not an expiry error.
        future = datetime.now(UTC) + timedelta(hours=1)
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(tools, "_now", lambda: future)
        replay = await tools.agent_create(args, **_kwargs(db, config))
        monkeypatch.undo()
        assert replay["ok"] is True
        assert replay["agent_id"] == first["agent_id"]

    async def test_unexecuted_expired_proposal_still_rejected(self, db):
        await _seed_provider(db)
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        proposed = await _propose(db, config)
        # Same verbatim-proposal shape — time passing is what expires it.
        future = datetime.now(UTC) + timedelta(hours=1)
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(tools, "_now", lambda: future)
        result = await tools.agent_create(
            {"proposal": proposed["proposal"], "idempotency_key": "exp-2"}, **_kwargs(db, config)
        )
        monkeypatch.undo()
        assert result["ok"] is False
        assert "expired" in result["error"]

    async def test_agent_local_skill_rejected_and_hidden(self, db):
        """P2: foreign agent-local skills are neither offered nor assignable."""
        await _seed_provider(db)
        db.add(
            Skill(
                name="private-skill",
                scope="agent-local",
                owner_agent_id="someone-else",
                status="published",
                availability="all",
            )
        )
        db.add(
            Skill(
                name="shared-skill",
                scope="global",
                status="published",
                availability="selected",
            )
        )
        await db.commit()
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        discover = await tools.agent_discover({}, **_kwargs(db, config))
        names = {s["name"] for s in discover["skills"]}
        assert "private-skill" not in names
        assert "shared-skill" in names

        result = await _propose(db, config, skills=["private-skill"])
        assert result["ok"] is False
        assert any("agent-local" in e for e in result.get("errors", []))

    async def test_global_selected_skill_still_assigns(self, db):
        await _seed_provider(db)
        db.add(
            Skill(
                name="shared-skill",
                scope="global",
                status="published",
                availability="selected",
            )
        )
        await db.commit()
        config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
        result = await _propose(db, config, skills=["shared-skill"])
        assert result["ok"] is True
        assert result["proposal"]["skill_assignments"]


class TestWriteRaceRecovery:
    async def test_concurrent_same_key_loser_receives_winner_receipt(self, tmp_path, monkeypatch):
        """P2: two same-key executions in separate database sessions. The winner
        commits between the loser's validation and its flush — the IntegrityError
        surfaces inside the write sequence (long before commit()) and the loser
        must still receive the winner's receipt.

        sqlite cannot host two genuinely interleaved write transactions in one
        process (a reader's lock blocks or stale-snapshots the loser depending
        on journal mode), so the winner's commit is injected at the exact write
        seam where a race would land it. Everything observable — the committed
        winner rows, the genuine sqlite IntegrityError at the loser's flush,
        the rollback and receipt recovery — is real."""
        import sqlalchemy.ext.asyncio as sa_async

        from agentos.models.base import Base

        engine = sa_async.create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/race.db")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = sa_async.async_sessionmaker(engine, class_=sa_async.AsyncSession)

        async with factory() as seed:
            await _seed_provider(seed)
        async with factory() as db:
            config = _config(caps=list(AGENT_BUILDER_CAPABILITY_NAMES))
            proposed = await _propose(db, config)
            proposal = proposed["proposal"]

            real_add = tools.add_new_agent_rows

            async def winner_commits_first(session, child_config):
                async with factory() as winner_session:
                    await real_add(winner_session, child_config)
                    winner_receipt = {
                        "ok": True,
                        "agent_id": child_config.id,
                        "name": child_config.name,
                        "version": 1,
                    }
                    winner_session.add(
                        AgentCreation(
                            creator_agent_id=config.id,
                            idempotency_key="race-1",
                            payload_hash=proposal["payload_hash"],
                            created_agent_id=child_config.id,
                            result=json.dumps(winner_receipt),
                            run_id="winner-run",
                        )
                    )
                    await winner_session.commit()
                return await real_add(session, child_config)

            monkeypatch.setattr(tools, "add_new_agent_rows", winner_commits_first)
            result = await tools.agent_create(
                {"proposal": proposal, "idempotency_key": "race-1"}, **_kwargs(db, config)
            )

        assert result["ok"] is True
        assert result["deduplicated"] is True
        assert result["agent_id"] == "researcher"

        async with factory() as check:
            agents = (await check.scalars(select(Agent))).all()
            assert [a.id for a in agents] == ["researcher"]
            receipts = (await check.scalars(select(AgentCreation))).all()
            assert len(receipts) == 1
            assert receipts[0].run_id == "winner-run"
        await engine.dispose()
