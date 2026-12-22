"""Tests for dashboard chat recovery metadata."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from agentos.api.chat import delete_session, get_session_messages, list_sessions
from agentos.models.agent import Agent
from agentos.models.contact import Contact
from agentos.models.execution_manifest import ExecutionManifest
from agentos.models.model_call import ModelCall
from agentos.models.run import Message, Run
from agentos.models.session import Session
from agentos.models.source import RunSource
from agentos.models.web_source import WebSource


@pytest.mark.asyncio
async def test_list_sessions_exposes_active_run_for_reconnect(db):
    agent_id = "chat-recovery-agent"
    session_id = "chat-recovery-session"
    run_id = "chat-recovery-run"
    now = datetime.now(UTC)

    db.add(Agent(id=agent_id, name="Recovery Agent"))
    db.add(
        Contact(
            id="chat-recovery-contact",
            channel="dashboard_chat",
            bot_id=agent_id,
            external_user_id="operator-1",
        )
    )
    db.add(
        Session(
            id=session_id,
            agent_id=agent_id,
            contact_id="chat-recovery-contact",
            status="active",
            last_activity_at=now,
        )
    )
    db.add(
        Run(
            id=run_id,
            session_id=session_id,
            contact_id="chat-recovery-contact",
            agent_id=agent_id,
            status="running",
            trigger="user_message",
            started_at=now,
        )
    )
    await db.commit()

    sessions = await list_sessions(
        agent_id,
        operator=SimpleNamespace(id="operator-1"),
        db=db,
    )

    assert sessions == [
        {
            "id": session_id,
            "title": "New conversation",
            "status": "active",
            "started_at": sessions[0]["started_at"],
            "last_activity_at": sessions[0]["last_activity_at"],
            "message_count": 0,
            "channel": None,
            "external_user_id": None,
            "read_only": False,
            "active_run_id": run_id,
            "active_run_status": "running",
            "workspace_path": None,
            "learning": False,
            "summary": None,
        }
    ]


@pytest.mark.asyncio
async def test_list_sessions_prefers_live_run_over_newer_pending(db):
    """Queued pending work must not hide the currently active run (W2.3)."""
    agent_id = "chat-pending-agent"
    session_id = "chat-pending-session"
    now = datetime.now(UTC)

    db.add(Agent(id=agent_id, name="Pending Agent"))
    db.add(
        Contact(
            id="chat-pending-contact",
            channel="dashboard_chat",
            bot_id=agent_id,
            external_user_id="operator-1",
        )
    )
    db.add(
        Session(
            id=session_id,
            agent_id=agent_id,
            contact_id="chat-pending-contact",
            status="active",
            last_activity_at=now,
        )
    )
    db.add_all(
        [
            Run(
                id="live-run",
                session_id=session_id,
                contact_id="chat-pending-contact",
                agent_id=agent_id,
                status="awaiting_approval",
                trigger="user_message",
                started_at=now,
            ),
            Run(
                id="queued-run",
                session_id=session_id,
                contact_id="chat-pending-contact",
                agent_id=agent_id,
                status="pending",
                trigger="user_message",
                started_at=now + timedelta(microseconds=1),
            ),
        ]
    )
    await db.commit()

    sessions = await list_sessions(agent_id, operator=SimpleNamespace(id="op"), db=db)

    assert sessions[0]["active_run_id"] == "live-run"
    assert sessions[0]["active_run_status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_list_sessions_marks_non_dashboard_contacts_read_only(db):
    """Schedule/heartbeat/system-contact sessions are viewable but can't be
    continued from the dashboard — a send would reroute to another session."""
    agent_id = "chat-readonly-agent"
    now = datetime.now(UTC)

    db.add(Agent(id=agent_id, name="ReadOnly Agent"))
    db.add(
        Contact(
            id="sched-contact",
            channel="schedule",
            bot_id=agent_id,
            external_user_id="system",
        )
    )
    db.add(
        Session(
            id="sched-session",
            agent_id=agent_id,
            contact_id="sched-contact",
            status="active",
            last_activity_at=now,
        )
    )
    await db.commit()

    sessions = await list_sessions(
        agent_id,
        operator=SimpleNamespace(id="operator-1"),
        db=db,
    )

    assert sessions[0]["read_only"] is True


@pytest.mark.asyncio
async def test_delete_session_removes_full_run_cascade(db):
    """B4: session delete must clear every run child — manifests, model
    calls, run/web sources — plus the standalone messages_fts rows."""
    agent_id = "delete-cascade-agent"
    session_id = "delete-cascade-session"
    run_id = "delete-cascade-run"

    db.add(Agent(id=agent_id, name="Cascade Agent"))
    db.add(
        Contact(
            id="delete-cascade-contact",
            channel="dashboard_chat",
            bot_id=agent_id,
            external_user_id="operator-1",
        )
    )
    db.add(
        Session(
            id=session_id,
            agent_id=agent_id,
            contact_id="delete-cascade-contact",
            status="active",
        )
    )
    db.add(
        Run(
            id=run_id,
            session_id=session_id,
            contact_id="delete-cascade-contact",
            agent_id=agent_id,
            status="completed",
            trigger="user_message",
        )
    )
    db.add(Message(id="delete-cascade-msg", run_id=run_id, role="user", content="hi"))
    db.add(ExecutionManifest(id="delete-cascade-man", run_id=run_id))
    db.add(ModelCall(id="delete-cascade-call", run_id=run_id, agent_id=agent_id))
    db.add(
        RunSource(
            id="delete-cascade-src",
            run_id=run_id,
            message_id="delete-cascade-msg",
            chunk_id="c1",
            document_id="d1",
            source_path="p",
            storage_path="s",
            excerpt="e",
        )
    )
    db.add(
        WebSource(
            id="delete-cascade-web",
            run_id=run_id,
            message_id="delete-cascade-msg",
            url="https://example.com",
        )
    )
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO messages_fts (message_id, run_id, session_id, agent_id, content) "
            "VALUES ('delete-cascade-msg', :rid, :sid, :aid, 'hi')"
        ),
        {"rid": run_id, "sid": session_id, "aid": agent_id},
    )
    await db.commit()

    result = await delete_session(
        agent_id,
        session_id,
        operator=SimpleNamespace(id="operator-1"),
        db=db,
    )
    assert result == {"deleted": True}

    remaining_runs = await db.execute(select(Run).where(Run.id == run_id))
    assert remaining_runs.scalars().all() == []
    for model in (Message, ExecutionManifest, ModelCall, RunSource, WebSource):
        remaining = await db.execute(select(model).where(model.run_id == run_id))
        assert remaining.scalars().all() == [], model.__name__
    remaining_fts = await db.execute(
        text("SELECT COUNT(*) FROM messages_fts WHERE run_id = :rid"), {"rid": run_id}
    )
    assert remaining_fts.scalar() == 0
    remaining_sessions = await db.execute(select(Session).where(Session.id == session_id))
    assert remaining_sessions.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_session_messages_limit_returns_newest(db):
    """ASC + LIMIT pinned the list to the session's first `limit` rows — once
    a session outgrew it, every new reply vanished from the chatview (B44)."""
    agent_id = "limit-agent"
    session_id = "limit-session"
    db.add(Agent(id=agent_id, name="Limit Agent"))
    db.add(
        Contact(
            id="limit-contact",
            channel="dashboard_chat",
            bot_id=agent_id,
            external_user_id="operator-1",
        )
    )
    db.add(
        Session(
            id=session_id,
            agent_id=agent_id,
            contact_id="limit-contact",
            status="active",
        )
    )
    # Five runs × two messages each — seq resets per run. started_at is
    # explicit because same-commit rows can share a timestamp.
    base = datetime.now(UTC)
    for i in range(5):
        run_id = f"limit-run-{i}"
        db.add(
            Run(
                id=run_id,
                session_id=session_id,
                contact_id="limit-contact",
                agent_id=agent_id,
                status="completed",
                trigger="user_message",
                started_at=base.replace(second=i),
            )
        )
        db.add(Message(id=f"{run_id}-u", run_id=run_id, role="user", content=f"q{i}", seq=0))
        db.add(Message(id=f"{run_id}-a", run_id=run_id, role="assistant", content=f"a{i}", seq=1))
    await db.commit()

    page = await get_session_messages(
        agent_id, session_id, operator=SimpleNamespace(id="operator-1"), db=db, limit=4
    )
    # The newest four messages, still chronological — and older rows remain.
    assert page["has_more"] is True
    assert [m["content"] for m in page["messages"]] == ["q3", "a3", "q4", "a4"]

    # Page upward: everything strictly before the oldest loaded message.
    older = await get_session_messages(
        agent_id,
        session_id,
        operator=SimpleNamespace(id="operator-1"),
        db=db,
        limit=4,
        before_id=page["messages"][0]["id"],
    )
    assert [m["content"] for m in older["messages"]] == ["q1", "a1", "q2", "a2"]
    assert older["has_more"] is True

    oldest = await get_session_messages(
        agent_id,
        session_id,
        operator=SimpleNamespace(id="operator-1"),
        db=db,
        limit=4,
        before_id=older["messages"][0]["id"],
    )
    assert [m["content"] for m in oldest["messages"]] == ["q0", "a0"]
    assert oldest["has_more"] is False


@pytest.mark.asyncio
async def test_session_messages_expose_channel_provenance(db):
    agent_id = "chat-prov-agent"
    db.add(Agent(id=agent_id, name="Provenance Agent"))
    db.add(
        Contact(
            id="chat-prov-contact",
            channel="telegram",
            bot_id=agent_id,
            external_user_id="chat-42",
        )
    )
    db.add(
        Session(
            id="chat-prov-session",
            agent_id=agent_id,
            contact_id="chat-prov-contact",
            channel="telegram",
            external_user_id="chat-42",
        )
    )
    db.add(
        Run(
            id="chat-prov-run",
            session_id="chat-prov-session",
            contact_id="chat-prov-contact",
            agent_id=agent_id,
            status="completed",
            trigger="user_message",
            started_at=datetime.now(UTC),
            channel_config_id="cfg-1",
            actor_id="user-99",
            event_id="evt-99",
            conversation_key="telegram:cfg-1:chat-42",
            reply_address='{"chat_id":"chat-42","thread_id":"topic-7"}',
        )
    )
    db.add(
        Message(
            id="chat-prov-message",
            run_id="chat-prov-run",
            role="user",
            content="hello",
            seq=0,
        )
    )
    await db.commit()

    result = await get_session_messages(
        agent_id,
        "chat-prov-session",
        operator=SimpleNamespace(id="operator-1"),
        db=db,
    )

    row = result["messages"][0]
    assert row["channel_config_id"] == "cfg-1"
    assert row["actor_id"] == "user-99"
    assert row["event_id"] == "evt-99"
    assert row["conversation_key"] == "telegram:cfg-1:chat-42"
    assert row["reply_address"] == {"chat_id": "chat-42", "thread_id": "topic-7"}


async def _seed_retry_close_session(db, *, closed=False, retry_state=None, idle=False):
    agent_id = "retry-close-agent"
    session_id = "retry-close-session"
    now = datetime.now(UTC)
    last_activity = now - timedelta(days=2) if idle else now
    db.add(Agent(id=agent_id, name="Retry Close Agent"))
    db.add(
        Contact(
            id="retry-close-contact",
            channel="dashboard_chat",
            bot_id=agent_id,
            external_user_id="operator-1",
        )
    )
    db.add(
        Session(
            id=session_id,
            agent_id=agent_id,
            contact_id="retry-close-contact",
            status="closed" if closed else "active",
            closed=closed,
            last_activity_at=last_activity,
            close_retry_state=retry_state,
        )
    )
    await db.commit()
    return agent_id, session_id


@pytest.mark.asyncio
async def test_retry_close_rejects_active_session(db):
    """W5.8 guard: an open, recently-active session with no prior failed
    close is not close-eligible — the endpoint must not close live work."""
    from fastapi import HTTPException

    from agentos.api.chat import retry_session_close

    agent_id, session_id = await _seed_retry_close_session(db)
    with pytest.raises(HTTPException) as exc:
        await retry_session_close(
            agent_id,
            session_id,
            operator=SimpleNamespace(id="operator-1"),
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_retry_close_allows_failed_attempt(db):
    """A persisted failed/exhausted close_retry_state makes the session
    eligible for an operator-forced retry."""
    from agentos.api.chat import retry_session_close

    agent_id, session_id = await _seed_retry_close_session(
        db, retry_state='{"attempts": 6, "exhausted": true}'
    )
    result = await retry_session_close(
        agent_id,
        session_id,
        operator=SimpleNamespace(id="operator-1"),
    )
    assert result == {"status": "retry_scheduled"}


@pytest.mark.asyncio
async def test_retry_close_allows_idle_session(db):
    """A session already past the idle timeout is eligible even without a
    prior failed attempt — the sweeper would close it anyway."""
    from agentos.agent_service import create_agent
    from agentos.api.chat import retry_session_close
    from agentos.config_schema import AgentConfig, ModelConfig

    config = AgentConfig(
        id="retry-close-idle-agent",
        name="Idle Agent",
        model=ModelConfig(provider_id="p", name="m"),
    )
    await create_agent(db, config)
    session_id = "retry-close-idle-session"
    db.add(
        Contact(
            id="retry-close-idle-contact",
            channel="dashboard_chat",
            bot_id=config.id,
            external_user_id="operator-1",
        )
    )
    db.add(
        Session(
            id=session_id,
            agent_id=config.id,
            contact_id="retry-close-idle-contact",
            status="active",
            last_activity_at=datetime.now(UTC) - timedelta(days=2),
        )
    )
    await db.commit()

    result = await retry_session_close(
        config.id,
        session_id,
        operator=SimpleNamespace(id="operator-1"),
    )
    assert result == {"status": "retry_scheduled"}


@pytest.mark.asyncio
async def test_retry_close_rejects_closed_session(db):
    from fastapi import HTTPException

    from agentos.api.chat import retry_session_close

    agent_id, session_id = await _seed_retry_close_session(db, closed=True)
    with pytest.raises(HTTPException) as exc:
        await retry_session_close(
            agent_id,
            session_id,
            operator=SimpleNamespace(id="operator-1"),
        )
    assert exc.value.status_code == 409
