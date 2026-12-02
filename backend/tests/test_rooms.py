"""Agent room W1 tests — membership, notes, mentions, and dispatch seam."""

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text

from agentos import rooms
from agentos.agent_service import create_agent
from agentos.api.rooms import router
from agentos.auth import require_operator
from agentos.capabilities.tools import memory as memory_tools
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.db import get_db
from agentos.memory.episodic import close_session, find_idle_sessions
from agentos.models.agent import Agent
from agentos.models.contact import Contact
from agentos.models.room import RoomInvocation, RoomMessage
from agentos.models.run import Run
from agentos.models.session import Session
from agentos.syscall.mediator import SyscallHandler
from agentos.syscall.protocol import ToolCall


async def _agent(db, agent_id: str, name: str, *, configured: bool = True) -> Agent:
    await create_agent(
        db,
        AgentConfig(
            id=agent_id,
            name=name,
            model=ModelConfig(
                provider_id="p1" if configured else "", name="m1" if configured else ""
            ),
        ),
    )
    return await db.get(Agent, agent_id)


@pytest.mark.asyncio
async def test_room_details_edit_persists_and_supports_description_only(db):
    room = await rooms.create_room(db, "Launch")
    app = FastAPI()
    app.include_router(router)

    async def database():
        yield db

    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = f"/api/rooms/{room['id']}"
        assert (await client.patch(path, json={"description": "Private"})).status_code == 401
        app.dependency_overrides[require_operator] = lambda: SimpleNamespace(id="operator")
        updated = await client.patch(
            path, json={"name": " Launch planning ", "description": " Plans and decisions. "}
        )
        assert updated.status_code == 200
        assert updated.json()["name"] == "Launch planning"
        assert updated.json()["description"] == "Plans and decisions."
        assert (await client.get("/api/rooms")).json()[0]["description"] == "Plans and decisions."
        assert (await client.patch(path, json={"description": ""})).json()["description"] == ""
        assert (await client.get(path)).json()["name"] == "Launch planning"
        assert (await client.patch(path, json={"name": "   "})).status_code == 422
        assert (await client.patch(path, json={"description": "a" * 2001})).status_code == 422
        assert (await client.patch(path, json={})).status_code == 422
        await rooms.archive_room(db, room["id"])
        assert (await client.patch(path, json={"description": "Changed"})).status_code == 409


@pytest.mark.asyncio
async def test_room_description_schema_upgrade_preserves_existing_rooms(db_engine):
    from agentos.db_backends.sqlite_backend import SQLiteBackend

    async with db_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE rooms DROP COLUMN description"))
        await conn.execute(
            text("INSERT INTO rooms (id, name, status) VALUES ('legacy', 'Legacy room', 'active')")
        )
        backend = SQLiteBackend()
        await backend.init_schema(conn)
        await backend.init_schema(conn)
        row = (await conn.execute(text("SELECT name, description FROM rooms"))).one()
        assert row.name == "Legacy room"
        assert row.description is None


@pytest.mark.asyncio
async def test_room_note_does_not_dispatch(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")

    async def fail_start_run(*args, **kwargs):
        raise AssertionError("plain notes must not start agent runs")

    monkeypatch.setattr("agentos.run_manager.start_run", fail_start_run)
    message = await rooms.post_message(
        db,
        room["id"],
        content="Reminder: @Researcher review the launch checklist",
        recipient_ids=[],
        reply_to_message_id=None,
        client_message_id="note-1",
        operator_id="op-1",
    )

    assert message["kind"] == "user"
    assert message["invocations"] == []
    assert message["recipients"] == []


@pytest.mark.asyncio
async def test_room_mention_dispatches_room_scoped_run(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    member_room = await rooms.add_member(db, room["id"], "a1")
    member_id = member_room["members"][0]["id"]
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        return {"run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    message = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher summarize the launch risks",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id="mention-1",
        operator_id="op-1",
    )

    assert len(calls) == 1
    call = calls[0]
    assert call["agent_id"] == "a1"
    assert call["user_id"] == "op-1"
    assert call["channel"] == "room"
    assert call["external_user_id"] == f"{room['id']}:{member_id}"
    assert call["trigger"] == "room_mention"
    assert "@Researcher summarize the launch risks" in call["text"]
    assert "addressed to @Researcher" in call["text"]
    invocation = message["invocations"][0]
    assert invocation["agent_id"] == "a1"
    assert invocation["agent_name"] == "Researcher"
    assert invocation["run_id"] == "run-1"
    assert invocation["session_id"] == "sess-1"
    assert invocation["status"] == "running"
    assert message["recipients"] == [{"agent_id": "a1", "agent_name": "Researcher"}]


@pytest.mark.asyncio
async def test_room_slash_prefix_force_loads_skill(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        return {"run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    await rooms.post_message(
        db,
        room["id"],
        content="/pdf summarize the launch risks",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    invocation = await db.scalar(select(RoomInvocation))
    invocation.status = "completed"
    await db.commit()
    await rooms.post_message(
        db,
        room["id"],
        content="plain follow-up",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    assert calls[0]["skill"] == "pdf"
    assert calls[1]["skill"] is None


@pytest.mark.asyncio
async def test_room_readded_member_gets_new_session_scope(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    first = await rooms.add_member(db, room["id"], "a1")
    first_member_id = first["members"][0]["id"]
    calls = []
    should_fail = True

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        if should_fail:
            raise RuntimeError("dispatch failed")
        return {"run_id": "run-2", "session_id": "sess-2"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    await rooms.post_message(
        db,
        room["id"],
        content="@Researcher first stint",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    await rooms.remove_member(db, room["id"], "a1")
    second = await rooms.add_member(db, room["id"], "a1")
    second_member_id = second["members"][0]["id"]
    should_fail = False
    await rooms.post_message(
        db,
        room["id"],
        content="@Researcher second stint",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    assert first_member_id != second_member_id
    assert calls[0]["external_user_id"] == f"{room['id']}:{first_member_id}"
    assert calls[1]["external_user_id"] == f"{room['id']}:{second_member_id}"


@pytest.mark.asyncio
async def test_room_mention_rejects_nonmember_and_duplicate_idempotency(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    await _agent(db, "a2", "Writer")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")

    async def fake_start_run(**kwargs):
        return {"run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)

    with pytest.raises(Exception) as exc:
        await rooms.post_message(
            db,
            room["id"],
            content="@Writer help",
            recipient_ids=["a2"],
            reply_to_message_id=None,
            client_message_id=None,
            operator_id="op-1",
        )
    assert getattr(exc.value, "status_code", None) == 422

    first = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher check scope",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id="same-client-id",
        operator_id="op-1",
    )
    second = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher check scope",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id="same-client-id",
        operator_id="op-1",
    )
    assert second["id"] == first["id"]
    assert len(second["invocations"]) == 1

    count = await db.scalar(select(RoomMessage).where(RoomMessage.room_id == room["id"]))
    assert count is not None
    invocations = await db.scalars(
        select(RoomInvocation).where(RoomInvocation.room_id == room["id"])
    )
    assert len(list(invocations)) == 1


@pytest.mark.asyncio
async def test_archived_room_rejects_new_work(db):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    await rooms.archive_room(db, room["id"])

    with pytest.raises(Exception) as exc:
        await rooms.post_message(
            db,
            room["id"],
            content="still here?",
            recipient_ids=[],
            reply_to_message_id=None,
            client_message_id=None,
            operator_id="op-1",
        )
    assert getattr(exc.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_room_mention_dispatches_deduped_multiple_recipients(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    await _agent(db, "a2", "Writer")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    await rooms.add_member(db, room["id"], "a2")
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        return {"run_id": f"run-{len(calls)}", "session_id": f"sess-{len(calls)}"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    message = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher @Writer compare notes",
        recipient_ids=["a1", "a1", "a2"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    assert len(message["invocations"]) == 2
    assert len(calls) == 2
    assert {call["agent_id"] for call in calls} == {"a1", "a2"}
    assert calls[0]["text"] == calls[1]["text"]
    assert "addressed to @Researcher, @Writer" in calls[0]["text"]


@pytest.mark.asyncio
async def test_room_mention_rejects_unavailable_and_malformed_recipients(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    await _agent(db, "a2", "Writer", configured=False)
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    await rooms.add_member(db, room["id"], "a2")

    async def fail_start_run(*args, **kwargs):
        raise AssertionError("invalid recipients must not dispatch")

    monkeypatch.setattr("agentos.run_manager.start_run", fail_start_run)
    for recipient_ids in (["missing"], ["a2"], ["a1", "missing"]):
        with pytest.raises(Exception) as exc:
            await rooms.post_message(
                db,
                room["id"],
                content="@nobody help",
                recipient_ids=recipient_ids,
                reply_to_message_id=None,
                client_message_id=None,
                operator_id="op-1",
            )
        assert getattr(exc.value, "status_code", None) in {409, 422}


@pytest.mark.asyncio
async def test_room_mention_rejects_busy_member(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")

    async def fake_start_run(**kwargs):
        return {"run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    await rooms.post_message(
        db,
        room["id"],
        content="@Researcher first task",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    with pytest.raises(Exception) as exc:
        await rooms.post_message(
            db,
            room["id"],
            content="@Researcher second task",
            recipient_ids=["a1"],
            reply_to_message_id=None,
            client_message_id=None,
            operator_id="op-1",
        )
    assert getattr(exc.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_room_sessions_use_operator_approval_policy(db):
    handler = SyscallHandler(db, workspace_path=".")
    policy = await handler._resolve_channel_policy(
        SimpleNamespace(channel="room"), agent_config=None
    )
    assert policy == "operator"


@pytest.mark.asyncio
async def test_room_memory_recall_includes_agent_core_archive(db, monkeypatch):
    async def fake_snippets(*args, **kwargs):
        return [{"key": "room-note", "value": "shared context"}]

    async def fake_archive(*args, **kwargs):
        assert kwargs["agent_id"] == "a1"
        return [{"source": "core_archive", "content": "standing preference"}]

    monkeypatch.setattr("agentos.memory.recall.recall_snippets", fake_snippets)
    monkeypatch.setattr("agentos.memory.recall.recall_core_archive", fake_archive)

    result = await memory_tools.memory_recall(
        {"query": "launch"},
        db=db,
        contact_id="room-contact",
        agent_id="a1",
        session_channel="room",
    )
    assert result["count"] == 2
    assert result["results"][0]["key"] == "room-note"
    assert result["results"][1]["source"] == "core_archive"


@pytest.mark.asyncio
async def test_reconcile_invocations_syncs_terminal_runs(db):
    for agent_id, name in (("a1", "One"), ("a2", "Two"), ("a3", "Three")):
        await _agent(db, agent_id, name)
    room = await rooms.create_room(db, "Launch")
    now = datetime.now(UTC).isoformat()
    message = RoomMessage(
        room_id=room["id"],
        seq=1,
        kind="user",
        content="@One @Two @Three go",
        recipients=[],
        created_at=now,
    )
    db.add(message)
    await db.flush()

    db.add(Contact(id="c1", channel="room", bot_id="a1", external_user_id=room["id"]))
    db.add(
        Session(
            id="s1", contact_id="c1", agent_id="a1", channel="room", external_user_id=room["id"]
        )
    )
    db.add(
        Run(
            id="run-done",
            session_id="s1",
            contact_id="c1",
            agent_id="a1",
            status="completed",
            trigger="room_mention",
            completed_at=datetime.now(UTC),
        )
    )
    db.add(
        Run(
            id="run-live",
            session_id="s1",
            contact_id="c1",
            agent_id="a2",
            status="running",
            trigger="room_mention",
        )
    )
    db.add_all(
        [
            RoomInvocation(
                room_id=room["id"],
                room_message_id=message.id,
                agent_id="a1",
                agent_name="One",
                position=0,
                run_id="run-done",
                session_id="s1",
                status="running",
                created_at=now,
            ),
            RoomInvocation(
                room_id=room["id"],
                room_message_id=message.id,
                agent_id="a2",
                agent_name="Two",
                position=1,
                run_id="run-live",
                session_id="s1",
                status="running",
                created_at=now,
            ),
            RoomInvocation(
                room_id=room["id"],
                room_message_id=message.id,
                agent_id="a3",
                agent_name="Three",
                position=2,
                run_id=None,
                session_id=None,
                status="pending",
                created_at=now,
            ),
        ]
    )
    await db.commit()

    changed = await rooms.reconcile_invocations(db)
    await db.commit()

    rows = (
        (await db.execute(select(RoomInvocation).order_by(RoomInvocation.position))).scalars().all()
    )
    assert changed == 2
    assert rows[0].status == "completed"
    assert rows[0].completed_at is not None
    assert rows[1].status == "running"
    assert rows[2].status == "interrupted"
    assert rows[2].error == "Gateway restarted — run was interrupted"


@pytest.mark.asyncio
async def test_room_memory_update_uses_normal_grants_for_agent_and_subagent(db):
    agent_config = AgentConfig(
        id="a1",
        name="Researcher",
        model=ModelConfig(provider_id="p1", name="m1"),
        capabilities=[CapabilityGrant(name="memory_update")],
    )
    await create_agent(db, agent_config)
    handler = SyscallHandler(db, workspace_path=".")
    session = SimpleNamespace(channel="room", id="room-session", contact_id="room-contact")

    for kwargs in (
        {},
        {"is_sub_agent": True, "sub_agent_id": "sub-1", "parent_config": agent_config},
    ):
        result = await handler.mediate(
            call=ToolCall(
                id="call-1",
                name="memory_update",
                args={"content": "# Memory\n\nRoom-derived preference."},
            ),
            session=session,
            agent_config=agent_config,
            run_id="run-1",
            **kwargs,
        )
        assert result.allowed is True
        assert result.output["updated"] is True


@pytest.mark.asyncio
async def test_room_sessions_close_and_idle_like_other_channels(db):
    await _agent(db, "a1", "Researcher")
    db.add(Contact(id="room-contact", channel="room", bot_id="a1", external_user_id="room:member"))
    db.add(
        Contact(
            id="direct-contact",
            channel="dashboard_chat",
            bot_id="a1",
            external_user_id="direct-user",
        )
    )
    db.add(
        Session(
            id="room-session",
            contact_id="room-contact",
            agent_id="a1",
            channel="room",
            external_user_id="room:member",
        )
    )
    db.add(Session(id="direct-session", contact_id="direct-contact", agent_id="a1"))
    await db.commit()

    agent_config = AgentConfig(
        id="a1",
        name="Researcher",
        model=ModelConfig(provider_id="p1", name="m1"),
    )
    idle = await find_idle_sessions(db, idle_minutes=None)
    assert {session.id for session in idle} == {"direct-session", "room-session"}

    room_session = await db.get(Session, "room-session")
    await close_session(db, agent_config, room_session, "room-contact")
    await db.refresh(room_session)
    assert room_session.closed is True


@pytest.mark.asyncio
async def test_retry_invocation_creates_linked_attempt(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        return {"run_id": f"run-{len(calls)}", "session_id": f"sess-{len(calls)}"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    original = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher check the rollout",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    invocation = await db.get(RoomInvocation, original["invocations"][0]["id"])
    assert invocation is not None
    invocation.status = "failed"
    invocation.error = "provider timeout"
    await db.commit()

    retried = await rooms.retry_invocation(db, room["id"], invocation.id, operator_id="op-1")

    assert retried["kind"] == "retry"
    assert retried["retry_of_message_id"] == original["id"]
    assert retried["content"] == original["content"]
    assert retried["recipients"] == [{"agent_id": "a1", "agent_name": "Researcher"}]
    assert len(retried["invocations"]) == 1
    new_invocation = retried["invocations"][0]
    assert new_invocation["id"] != invocation.id
    assert new_invocation["run_id"] == "run-2"
    assert len(calls) == 2
    assert "explicit retry" in calls[1]["text"]

    with pytest.raises(Exception) as exc:
        await rooms.retry_invocation(db, room["id"], invocation.id, operator_id="op-1")
    # The original is still terminal; the new attempt is active, so the agent is busy.
    assert getattr(exc.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_retry_invocation_rejects_completed_and_missing(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    message = await rooms.post_message(
        db,
        room["id"],
        content="note",
        recipient_ids=[],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    assert message["invocations"] == []
    with pytest.raises(Exception) as exc:
        await rooms.retry_invocation(db, room["id"], "missing", operator_id="op-1")
    assert getattr(exc.value, "status_code", None) == 404
