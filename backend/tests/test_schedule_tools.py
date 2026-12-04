"""W5 conversational scheduling — opt-in grants, proposal-bound mutations,
dedup receipts, freshness rechecks, recursion guard and approval policy.
"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from agentos import scheduler as svc
from agentos.capabilities.builtin import register_builtin_capabilities
from agentos.capabilities.catalog import SCHEDULE_CAPABILITY_NAMES, is_capability_granted
from agentos.capabilities.registry import registry
from agentos.capabilities.tools import schedule as tools
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.models.agent import Agent
from agentos.models.schedule import (
    Schedule,
    ScheduleMutation,
    ScheduleOccurrence,
)


@pytest.fixture(autouse=True)
def _setup_caps():
    registry._caps.clear()
    register_builtin_capabilities()
    yield
    registry._caps.clear()


def _config(agent_id="sched-agent", caps=None, **overrides):
    kwargs = {
        "id": agent_id,
        "name": "Scheduler Agent",
        "model": ModelConfig(provider_id="p1", name="m1"),
    }
    if caps is not None:
        kwargs["capabilities"] = [CapabilityGrant(name=c) for c in caps]
    kwargs.update(overrides)
    return AgentConfig(**kwargs)


async def _seed_agent(db, agent_id="sched-agent", caps=None, **overrides):
    config = _config(agent_id, caps=caps, **overrides)
    db.add(Agent(id=agent_id, name="Scheduler Agent", enabled=True))
    await db.commit()
    return config


def _kwargs(db, config, **extra):
    return {
        "db": db,
        "agent_id": config.id,
        "agent_config": config,
        "run_id": "run-1",
        "session_id": "sess-1",
        "session_channel": "dashboard_chat",
        "trigger": "user_message",
        **extra,
    }


def _interval_trigger(seconds=3600):
    return {"kind": "interval", "every_seconds": seconds, "timezone": "UTC"}


async def _propose_create(db, config, **overrides):
    args = {
        "op": "create",
        "trigger": _interval_trigger(),
        "task_prompt": "Check the deploy status",
        "name": "Deploy check",
    }
    args.update(overrides)
    return await tools.schedule_propose(args, **_kwargs(db, config))


class TestOptInGrant:
    def test_schedule_caps_never_join_legacy_all_tools(self):
        config = _config(caps=None)  # capabilities=None → legacy all-tools
        for name in SCHEDULE_CAPABILITY_NAMES:
            assert is_capability_granted(config, name) is False

    def test_explicit_grant_enables_only_named_caps(self):
        config = _config(caps=["schedule_list", "schedule_create"])
        assert is_capability_granted(config, "schedule_list") is True
        assert is_capability_granted(config, "schedule_create") is True
        assert is_capability_granted(config, "schedule_get") is False
        assert is_capability_granted(config, "schedule_update") is False


class TestProposalAndCreate:
    async def test_propose_create_then_create_persists_exact_config(self, db):
        config = await _seed_agent(db, caps=["schedule_propose", "schedule_create"])
        proposed = await _propose_create(db, config)
        assert proposed["ok"] is True
        proposal = proposed["proposal"]
        assert proposal["op"] == "create"
        assert proposal["payload_hash"]
        assert len(proposal["preview"]) == 5
        assert "dashboard notification" in proposal["delivery"]
        # Nothing persisted yet — preview/propose never activate.
        assert (await db.scalar(select(Schedule))) is None

        created = await tools.schedule_create(
            {"proposal": proposal, "idempotency_key": "create-1"},
            **_kwargs(db, config),
        )
        assert created["ok"] is True
        assert created["enabled"] is True
        assert created["revision_number"] == 1
        assert created["next_fire_at"] is not None
        assert created["schedules_url"] == "/scheduler"

        sched = await db.get(Schedule, created["schedule_id"])
        assert sched.agent_id == config.id
        rev = await svc.current_revision(db, sched)
        cfg = svc._rev_config(rev)
        assert cfg["task_prompt"] == "Check the deploy status"
        assert cfg["trigger"]["every_seconds"] == 3600
        mutation = await db.scalar(select(ScheduleMutation))
        assert mutation.op == "create"
        assert mutation.schedule_id == sched.id

    async def test_create_replay_returns_receipt_without_duplicate(self, db):
        config = await _seed_agent(db, caps=["schedule_propose", "schedule_create"])
        proposal = (await _propose_create(db, config))["proposal"]
        args = {"proposal": proposal, "idempotency_key": "create-1"}
        first = await tools.schedule_create(args, **_kwargs(db, config))
        second = await tools.schedule_create(args, **_kwargs(db, config))
        assert second["deduplicated"] is True
        assert second["schedule_id"] == first["schedule_id"]
        schedules = (await db.scalars(select(Schedule))).all()
        assert len(schedules) == 1
        assert len((await db.scalars(select(ScheduleMutation))).all()) == 1

    async def test_idempotency_key_conflict_on_different_payload(self, db):
        config = await _seed_agent(db, caps=["schedule_propose", "schedule_create"])
        proposal = (await _propose_create(db, config))["proposal"]
        await tools.schedule_create(
            {"proposal": proposal, "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        other = (await _propose_create(db, config, task_prompt="Different task"))["proposal"]
        result = await tools.schedule_create(
            {"proposal": other, "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert "different proposal" in result["error"]

    async def test_tampered_proposal_rejected_before_any_write(self, db):
        config = await _seed_agent(db, caps=["schedule_propose", "schedule_create"])
        proposal = dict((await _propose_create(db, config))["proposal"])
        tampered = dict(proposal)
        tampered["config"] = dict(proposal["config"])
        tampered["config"]["task_prompt"] = "rm -rf everything"
        result = await tools.schedule_create(
            {"proposal": tampered, "idempotency_key": "k1"}, **_kwargs(db, config)
        )
        assert result["ok"] is False
        assert "altered" in result["error"]
        assert (await db.scalar(select(Schedule))) is None

    async def test_disabled_agent_is_disclosed_in_readiness(self, db):
        config = await _seed_agent(db, caps=["schedule_propose"])
        agent = await db.get(Agent, config.id)
        agent.enabled = False
        await db.commit()
        proposed = await _propose_create(db, config)
        assert proposed["ok"] is True
        assert proposed["proposal"]["readiness"]["agent_enabled"] is False

    async def test_invalid_config_errors_at_propose(self, db):
        config = await _seed_agent(db, caps=["schedule_propose"])
        result = await _propose_create(db, config, trigger={"kind": "interval", "every_seconds": 5})
        assert result["ok"] is False
        assert "every_seconds" in str(result["errors"])


class TestUpdateResumePause:
    async def _created(self, db, config, **over):
        proposed = await _propose_create(db, config, **over)
        proposal = proposed["proposal"]
        created = await tools.schedule_create(
            {"proposal": proposal, "idempotency_key": "c1"}, **_kwargs(db, config)
        )
        return created["schedule_id"]

    async def test_update_writes_new_revision_and_rejects_stale(self, db):
        config = await _seed_agent(
            db, caps=["schedule_propose", "schedule_create", "schedule_update"]
        )
        schedule_id = await self._created(db, config)
        sched = await db.get(Schedule, schedule_id)
        rev = await svc.current_revision(db, sched)
        assert rev.revision_number == 1

        proposed = await tools.schedule_propose(
            {
                "op": "update",
                "schedule_id": schedule_id,
                "expected_revision": 1,
                "task_prompt": "Check deploy AND uptime",
            },
            **_kwargs(db, config),
        )
        assert proposed["ok"] is True
        proposal = proposed["proposal"]
        assert proposal["config"]["task_prompt"] == "Check deploy AND uptime"

        # External edit bumps the revision before our mutation lands.
        await svc.write_revision(db, sched, svc._rev_config(rev), change_summary="external")
        await db.commit()

        stale = await tools.schedule_update(
            {"proposal": proposal, "idempotency_key": "u1"}, **_kwargs(db, config)
        )
        assert stale["ok"] is False
        assert "changed since" in stale["error"]
        assert stale["current_revision"] == 2

    async def test_update_without_expected_revision_pins_current_and_marks(self, db):
        config = await _seed_agent(
            db, caps=["schedule_propose", "schedule_create", "schedule_update"]
        )
        schedule_id = await self._created(db, config)
        proposed = await tools.schedule_propose(
            {"op": "update", "schedule_id": schedule_id, "enabled": False},
            **_kwargs(db, config),
        )
        assert proposed["ok"] is True
        proposal = proposed["proposal"]
        assert proposal["expected_revision"] == 1
        assert proposal["revision_unverified"] is True

        applied = await tools.schedule_update(
            {"proposal": proposal, "idempotency_key": "u-norev"},
            **_kwargs(db, config),
        )
        assert applied["ok"] is True
        assert applied["enabled"] is False

    async def test_pause_then_resume_materializes_missed_work(self, db):
        config = await _seed_agent(
            db,
            caps=["schedule_propose", "schedule_create", "schedule_update"],
        )
        schedule_id = await self._created(db, config)
        sched = await db.get(Schedule, schedule_id)
        # Simulate a long pause: push the frozen fire instant into the past.
        sched.next_fire_at = svc._now() - timedelta(hours=3)
        await db.commit()

        async def _propose_update(**over):
            rev = await svc.current_revision(db, sched)
            args = {
                "op": "update",
                "schedule_id": schedule_id,
                "expected_revision": rev.revision_number,
            }
            args.update(over)
            return await tools.schedule_propose(args, **_kwargs(db, config))

        paused_proposal = (await _propose_update(enabled=False))["proposal"]
        paused = await tools.schedule_update(
            {"proposal": paused_proposal, "idempotency_key": "p1"},
            **_kwargs(db, config),
        )
        assert paused["ok"] is True and paused["enabled"] is False

        proposed = await _propose_update(enabled=True)
        assert proposed["ok"] is True
        window = proposed["proposal"]["missed_window"]
        assert window["missed_count"] >= 1
        assert window["policy"] == "run_once"
        assert window["will_materialize"] == 1

        resumed = await tools.schedule_update(
            {
                "proposal": proposed["proposal"],
                "idempotency_key": "r1",
            },
            **_kwargs(db, config),
        )
        assert resumed["ok"] is True
        assert resumed["enabled"] is True
        assert resumed["missed_window"]["will_materialize"] == 1
        occs = (
            await db.scalars(
                select(ScheduleOccurrence).where(ScheduleOccurrence.schedule_id == schedule_id)
            )
        ).all()
        assert any(o.status == "queued" for o in occs)

    async def test_foreign_and_managed_schedules_rejected(self, db):
        config = await _seed_agent(db, caps=["schedule_propose", "schedule_create"])
        foreign = Schedule(agent_id="other-agent", name="Foreign", enabled=True)
        db.add(foreign)
        await db.flush()
        rev_cfg = svc.build_revision_config(trigger=_interval_trigger(), task_prompt="foreign task")
        await svc.write_revision(db, foreign, rev_cfg)
        managed = Schedule(agent_id=config.id, name="Heartbeat", enabled=True, managed="heartbeat")
        db.add(managed)
        await db.flush()
        await svc.write_revision(db, managed, rev_cfg)
        await db.commit()

        for sid in (foreign.id, managed.id, "missing-id"):
            result = await tools.schedule_propose(
                {
                    "op": "update",
                    "schedule_id": sid,
                    "expected_revision": 1,
                },
                **_kwargs(db, config),
            )
            assert result["ok"] is False

    async def test_pause_deduplicates(self, db):
        config = await _seed_agent(
            db, caps=["schedule_propose", "schedule_create", "schedule_update"]
        )
        schedule_id = await self._created(db, config)
        sched = await db.get(Schedule, schedule_id)
        rev = await svc.current_revision(db, sched)
        proposed = await tools.schedule_propose(
            {
                "op": "update",
                "schedule_id": schedule_id,
                "expected_revision": rev.revision_number,
                "enabled": False,
            },
            **_kwargs(db, config),
        )
        assert proposed["ok"] is True
        args = {"proposal": proposed["proposal"], "idempotency_key": "p1"}
        first = await tools.schedule_update(args, **_kwargs(db, config))
        second = await tools.schedule_update(args, **_kwargs(db, config))
        assert first["ok"] and second.get("deduplicated") is True


class TestAutoApproveCeiling:
    async def test_auto_approve_must_stay_inside_agent_grants(self, db):
        config = await _seed_agent(db, caps=["schedule_propose"])
        bad = await _propose_create(db, config, auto_approve=["terminal"])
        assert bad["ok"] is False
        assert "not granted" in str(bad["errors"])

        self_ref = await _propose_create(db, config, auto_approve=["schedule_create"])
        assert self_ref["ok"] is False
        assert "schedule tool" in str(self_ref["errors"])

        granted = await _seed_agent(db, "sched-agent2", caps=["schedule_propose", "terminal"])
        ok = await _propose_create(db, granted, auto_approve=["terminal"])
        # Different agent id → propose for that agent.
        assert ok["ok"] is True
        assert ok["proposal"]["config"]["auto_approve"] == ["terminal"]


class TestMediatorGuard:
    async def test_scheduled_trigger_cannot_mutate_schedules(self, db, tmp_path):
        from types import SimpleNamespace

        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        await _seed_agent(db, caps=["schedule_create"])
        config = _config("sched-agent", caps=["schedule_create"])
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="s1", contact_id="c1", channel="schedule")
        result = await handler.mediate(
            call=ToolCall(id="c1", name="schedule_create", args={}),
            session=session,
            agent_config=config,
            run_id="run-sched",
            trigger="schedule",
        )
        assert result.allowed is False
        assert "operator conversation" in (result.denied_reason or "")

    async def test_sub_agent_cannot_mutate_schedules(self, db, tmp_path):
        from types import SimpleNamespace

        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        config = _config("sched-agent", caps=["schedule_update"])
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        session = SimpleNamespace(id="s1", contact_id="c1", channel=None)
        result = await handler.mediate(
            call=ToolCall(
                id="c1",
                name="schedule_update",
                args={"proposal": {}, "idempotency_key": "k"},
            ),
            session=session,
            agent_config=config,
            run_id="run-sub",
            is_sub_agent=True,
            trigger="user_message",
        )
        assert result.allowed is False

    async def test_legacy_delegated_schedule_uses_normal_test_policy(self, db, tmp_path):
        """Old configs retain the normal headless test approval policy."""
        from types import SimpleNamespace

        from agentos.models.audit import AuditRecord
        from agentos.syscall.mediator import SyscallHandler
        from agentos.syscall.protocol import ToolCall

        config = _config(
            "sched-agent",
            capabilities=[CapabilityGrant(name="schedule_create", require_approval=True)],
            autonomy_mode="delegated",
        )
        handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
        handler._is_test_run = True
        session = SimpleNamespace(id="s1", contact_id="c1", channel=None)
        result = await handler.mediate(
            call=ToolCall(
                id="c1",
                name="schedule_create",
                args={"proposal": {}, "idempotency_key": "k"},
            ),
            session=session,
            agent_config=config,
            run_id="run-del",
            trigger="user_message",
        )
        # The tool ran and reported the missing proposal after test policy.
        assert result.allowed is True
        audits = (
            (await db.execute(select(AuditRecord).where(AuditRecord.run_id == "run-del")))
            .scalars()
            .all()
        )
        assert audits and audits[0].gate_reason == "test_run"
