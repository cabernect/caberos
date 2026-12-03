"""W0 probes for the v0.2.7 decision-lifecycle contract.

These tests pin the *desired* end-state, not the current behavior. They are
marked ``xfail(strict=True)`` so the suite stays green today and flips to
XPASS (a hard failure) the moment W1 lands the fix — at which point the marker
must be removed.

Covered defects (see docs/plans/v0.2.7/01-decision-lifecycle.md):

- D-ELICIT-1: an elicitation that times out must not be persisted as
  ``answered`` with an empty response and ``outcome="ok"``.
- D-ELICIT-2: responding to a pending row whose waiter is gone must not
  persist ``answered`` and must not 500 — it should be rejected honestly.
"""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from agentos.api.elicitation import ElicitationResponse, respond_to_elicitation
from agentos.config import settings
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.models.agent import Agent
from agentos.models.audit import AuditRecord
from agentos.models.contact import Contact
from agentos.models.elicitation import ElicitationRequest
from agentos.models.run import Run
from agentos.models.session import Session
from agentos.syscall.mediator import SyscallHandler
from agentos.syscall.protocol import ToolCall


class _FakeSession:
    id = "probe-session-1"
    contact_id = "probe-contact-1"


_AGENT_CONFIG = AgentConfig(
    id="decision-probe-agent",
    name="Decision Probe",
    model=ModelConfig(provider_id="test", name="scripted"),
    soul="Test soul.",
    capabilities=[CapabilityGrant(name="agent_ask_user", require_approval=False)],
)


async def _seed_run(db, *, run_id: str) -> None:
    db.add(Agent(id=_AGENT_CONFIG.id, name="Decision Probe"))
    db.add(
        Contact(
            id="probe-contact-1",
            channel="dashboard_chat",
            bot_id=_AGENT_CONFIG.id,
            external_user_id="probe-user",
        )
    )
    db.add(
        Session(
            id=_FakeSession.id,
            agent_id=_AGENT_CONFIG.id,
            contact_id="probe-contact-1",
        )
    )
    db.add(
        Run(
            id=run_id,
            session_id=_FakeSession.id,
            contact_id="probe-contact-1",
            agent_id=_AGENT_CONFIG.id,
            status="running",
            trigger="user_message",
        )
    )
    await db.commit()


async def _wait_for_pending_elicitation(db, timeout: float = 5.0) -> ElicitationRequest:
    from agentos.db import async_session_factory

    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        async with async_session_factory() as fresh:
            result = await fresh.execute(
                select(ElicitationRequest).order_by(ElicitationRequest.created_at.desc())
            )
            row = result.scalars().first()
            if row is not None and row.status == "pending":
                return row
        await asyncio.sleep(0.05)
    raise AssertionError("no pending ElicitationRequest appeared")


@pytest.mark.asyncio
async def test_timed_out_elicitation_is_not_marked_answered(db, tmp_path, monkeypatch):
    """A timed-out clarifying question must surface as expired, not answered."""
    monkeypatch.setattr(settings, "hitl_timeout", 0.05)
    await _seed_run(db, run_id="probe-run-timeout")

    handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
    call = ToolCall(
        id="call-timeout",
        name="agent_ask_user",
        args={"question": "Proceed?", "options": ["yes", "no"]},
    )
    result = await asyncio.wait_for(
        handler.mediate(
            call=call,
            session=_FakeSession(),
            agent_config=_AGENT_CONFIG,
            run_id="probe-run-timeout",
        ),
        timeout=5.0,
    )
    assert result.allowed is True

    from agentos.db import async_session_factory

    async with async_session_factory() as fresh:
        elicit = (
            await fresh.execute(
                select(ElicitationRequest).where(ElicitationRequest.run_id == "probe-run-timeout")
            )
        ).scalar_one()
        assert elicit.status == "expired"
        assert elicit.response is None
        assert elicit.responded_by == "system_timeout"

        audits = (
            (
                await fresh.execute(
                    select(AuditRecord).where(AuditRecord.run_id == "probe-run-timeout")
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
        assert audits[0].outcome == "expired"


@pytest.mark.asyncio
async def test_respond_to_elicitation_with_dead_waiter_is_rejected(db, monkeypatch):
    """A pending row with no live waiter must not be marked answered."""
    from types import SimpleNamespace

    await _seed_run(db, run_id="probe-run-dead")
    db.add(
        ElicitationRequest(
            id="probe-elicit-dead",
            run_id="probe-run-dead",
            question="Still there?",
            status="pending",
            created_at=datetime.now(UTC),
        )
    )
    await db.commit()

    operator = SimpleNamespace(id="probe-operator")
    with pytest.raises(HTTPException) as excinfo:
        await respond_to_elicitation(
            "probe-elicit-dead",
            ElicitationResponse(response="yes"),
            db=db,
            operator=operator,
        )

    assert excinfo.value.status_code == 409

    refreshed = await db.get(ElicitationRequest, "probe-elicit-dead")
    assert refreshed is not None
    assert refreshed.status == "pending"
    assert refreshed.response is None


def test_reminder_offsets_bounded_and_gated():
    """W1.6: reminders only for long waits, at most two, deterministic."""
    from agentos.syscall.decision_lifecycle import (
        MIN_REMINDER_TIMEOUT_SECONDS,
        reminder_offsets,
        snapshot_wait_policy,
    )

    assert reminder_offsets(0) == []
    assert reminder_offsets(MIN_REMINDER_TIMEOUT_SECONDS - 1) == []
    assert reminder_offsets(300) == [150.0, 240.0]

    policy_json, deadline_iso = snapshot_wait_policy(300)
    policy = json.loads(policy_json)
    assert policy["action"] == "expire"
    assert policy["reminder_offsets_seconds"] == [150, 240]
    assert deadline_iso is not None

    policy_json, deadline_iso = snapshot_wait_policy(0)
    policy = json.loads(policy_json)
    assert policy["action"] == "keep_waiting"
    assert "reminder_offsets_seconds" not in policy
    assert deadline_iso is None


@pytest.mark.asyncio
async def test_decision_reminder_routes_room_origin_runs_to_the_room(db, tmp_path):
    """W2.7: a reminder for a room-origin decision deep-links into the room,
    not the agent's dashboard chat."""
    from agentos.models.notification import Notification
    from agentos.models.room import Room, RoomInvocation, RoomMessage

    await _seed_run(db, run_id="probe-run-room")
    now = datetime.now(UTC).isoformat()
    room = Room(id="probe-room", name="Probe Room", status="active")
    message = RoomMessage(
        id="probe-room-msg",
        room_id=room.id,
        seq=1,
        kind="user",
        content="@Decision Probe go",
        recipients=[],
        created_at=now,
    )
    db.add_all(
        [
            room,
            message,
            RoomInvocation(
                id="probe-invocation",
                room_id=room.id,
                room_message_id=message.id,
                agent_id=_AGENT_CONFIG.id,
                agent_name="Decision Probe",
                position=0,
                run_id="probe-run-room",
                session_id=_FakeSession.id,
                status="running",
                created_at=now,
            ),
        ]
    )
    await db.commit()

    handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
    task = handler._schedule_decision_reminders(
        asyncio.Event(),
        [0.01],
        notification_type="approval_reminder",
        title="Approval still waiting",
        message="still waiting",
        action_path="/agents/decision-probe-agent/chat?session=probe-session-1",
        entity_id="probe-run-room",
        agent_id=_AGENT_CONFIG.id,
    )
    assert task is not None
    await asyncio.wait_for(task, timeout=5.0)

    from agentos.db import async_session_factory

    async with async_session_factory() as fresh:
        note = (
            await fresh.execute(
                select(Notification).where(
                    Notification.notification_type == "approval_reminder"
                )
            )
        ).scalar_one()
        assert note.action_path == "/rooms/probe-room#run-probe-run-room"


@pytest.mark.asyncio
async def test_decision_reminder_keeps_chat_path_for_dashboard_runs(db, tmp_path):
    """W2.7 control: a non-room run keeps the agent chat deep link."""
    from agentos.models.notification import Notification

    await _seed_run(db, run_id="probe-run-dashboard")
    handler = SyscallHandler(db=db, workspace_path=str(tmp_path / "ws"))
    task = handler._schedule_decision_reminders(
        asyncio.Event(),
        [0.01],
        notification_type="elicitation_reminder",
        title="Agent still waiting for input",
        message="still waiting",
        action_path="/agents/decision-probe-agent/chat?session=probe-session-1",
        entity_id="probe-run-dashboard",
        agent_id=_AGENT_CONFIG.id,
    )
    assert task is not None
    await asyncio.wait_for(task, timeout=5.0)

    from agentos.db import async_session_factory

    async with async_session_factory() as fresh:
        note = (
            await fresh.execute(
                select(Notification).where(
                    Notification.notification_type == "elicitation_reminder"
                )
            )
        ).scalar_one()
        assert note.action_path == "/agents/decision-probe-agent/chat?session=probe-session-1"
