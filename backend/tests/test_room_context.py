"""Agent room W2 tests — frozen shared context, atomic admission, handoffs."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from agentos import rooms
from agentos.agent_service import create_agent
from agentos.config_schema import AgentConfig, ModelConfig
from agentos.models.contact import Contact
from agentos.models.room import RoomInvocation, RoomMessage
from agentos.models.run import Message, Run
from agentos.models.session import Session


async def _agent(db, agent_id: str, name: str) -> None:
    await create_agent(
        db,
        AgentConfig(
            id=agent_id,
            name=name,
            model=ModelConfig(provider_id="p1", name="m1"),
        ),
    )


async def _message_count(db, room_id: str) -> int:
    return int(
        await db.scalar(
            select(func.count()).select_from(RoomMessage).where(RoomMessage.room_id == room_id)
        )
    )


async def _invocation_count(db, room_id: str) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(RoomInvocation)
            .where(RoomInvocation.room_id == room_id)
        )
    )


async def _record_completed_answer(
    db,
    *,
    run_id: str,
    agent_id: str,
    answer: str,
    room_id: str,
    member_id: str | None = None,
) -> None:
    contact_id = f"contact-{run_id}"
    session_id = f"session-{run_id}"
    external_user_id = f"{room_id}:{member_id or agent_id}"
    db.add(
        Contact(id=contact_id, channel="room", bot_id=agent_id, external_user_id=external_user_id)
    )
    db.add(
        Session(
            id=session_id,
            contact_id=contact_id,
            agent_id=agent_id,
            channel="room",
            external_user_id=external_user_id,
        )
    )
    db.add(
        Run(
            id=run_id,
            session_id=session_id,
            contact_id=contact_id,
            agent_id=agent_id,
            status="completed",
            trigger="room_mention",
            completed_at=datetime.now(UTC),
        )
    )
    db.add(Message(run_id=run_id, role="assistant", content=answer, seq=1))
    await db.commit()


@pytest.mark.asyncio
async def test_multi_recipient_siblings_share_frozen_input(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    await _agent(db, "a2", "Writer")
    room = await rooms.create_room(db, "Launch")
    first = await rooms.add_member(db, room["id"], "a1")
    second = await rooms.add_member(db, room["id"], "a2")
    member_ids = {m["agent_id"]: m["id"] for m in first["members"] + second["members"]}
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        if kwargs["agent_id"] == "a1":
            await _record_completed_answer(
                db,
                run_id="run-a1",
                agent_id="a1",
                answer="SIBLING_ANSWER_MUST_NOT_LEAK",
                room_id=room["id"],
                member_id=member_ids["a1"],
            )
        return {"run_id": f"run-{kwargs['agent_id']}", "session_id": f"sess-{kwargs['agent_id']}"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    await rooms.post_message(
        db,
        room["id"],
        content="Shared note: launch checklist",
        recipient_ids=[],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    message = await rooms.post_message(
        db,
        room["id"],
        content="Compare notes",
        recipient_ids=["a1", "a2"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    assert len(message["invocations"]) == 2
    assert len(calls) == 2
    assert calls[0]["text"] == calls[1]["text"]
    text = calls[0]["text"]
    assert "Shared note: launch checklist" in text
    assert "Operator:" in text
    assert "addressed to @Researcher, @Writer" in text
    assert "Compare notes" in text
    assert "SIBLING_ANSWER_MUST_NOT_LEAK" not in text
    assert {call["external_user_id"] for call in calls} == {
        f"{room['id']}:{member_ids['a1']}",
        f"{room['id']}:{member_ids['a2']}",
    }


@pytest.mark.asyncio
async def test_busy_or_invalid_second_recipient_blocks_all_preflight(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    await _agent(db, "a2", "Writer")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    await rooms.add_member(db, room["id"], "a2")
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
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

    with pytest.raises(Exception) as busy_exc:
        await rooms.post_message(
            db,
            room["id"],
            content="@Researcher @Writer second task",
            recipient_ids=["a1", "a2"],
            reply_to_message_id=None,
            client_message_id=None,
            operator_id="op-1",
        )
    assert getattr(busy_exc.value, "status_code", None) == 409
    assert await _message_count(db, room["id"]) == 1
    assert await _invocation_count(db, room["id"]) == 1
    assert len(calls) == 1

    with pytest.raises(Exception) as invalid_exc:
        await rooms.post_message(
            db,
            room["id"],
            content="@Researcher @Ghost third task",
            recipient_ids=["a1", "missing"],
            reply_to_message_id=None,
            client_message_id=None,
            operator_id="op-1",
        )
    assert getattr(invalid_exc.value, "status_code", None) == 422
    assert await _message_count(db, room["id"]) == 1
    assert await _invocation_count(db, room["id"]) == 1
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_reply_handoff_quotes_same_room_source_and_excludes_private(db, monkeypatch):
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
    first = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher find launch risks",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    await _record_completed_answer(
        db,
        run_id="run-1",
        agent_id="a1",
        answer="Finding: launch risk",
        room_id=room["id"],
    )

    db.add(
        Contact(
            id="private-contact",
            channel="dashboard_chat",
            bot_id="a2",
            external_user_id="private-user",
        )
    )
    db.add(
        Session(
            id="private-session",
            contact_id="private-contact",
            agent_id="a2",
            channel="dashboard_chat",
            external_user_id="private-user",
        )
    )
    db.add(
        Run(
            id="private-run",
            session_id="private-session",
            contact_id="private-contact",
            agent_id="a2",
            status="completed",
            trigger="user_message",
            completed_at=datetime.now(UTC),
        )
    )
    db.add(Message(run_id="private-run", role="assistant", content="PRIVATE_SENTINEL", seq=1))
    await db.commit()

    await rooms.post_message(
        db,
        room["id"],
        content="@Writer continue from that",
        recipient_ids=["a2"],
        reply_to_message_id=first["id"],
        client_message_id=None,
        operator_id="op-1",
    )

    assert len(calls) == 2
    text = calls[1]["text"]
    assert "Reply source (same-room message):" in text
    assert "@Researcher (completed): Finding: launch risk" in text
    assert "Current assignment" in text
    assert "@Writer continue from that" in text
    assert "PRIVATE_SENTINEL" not in text
    assert await _message_count(db, room["id"]) == 2


@pytest.mark.asyncio
async def test_reply_target_must_be_same_room(db):
    room_one = await rooms.create_room(db, "One")
    room_two = await rooms.create_room(db, "Two")
    source = await rooms.post_message(
        db,
        room_one["id"],
        content="note",
        recipient_ids=[],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    with pytest.raises(Exception) as exc:
        await rooms.post_message(
            db,
            room_two["id"],
            content="forged reply",
            recipient_ids=[],
            reply_to_message_id=source["id"],
            client_message_id=None,
            operator_id="op-1",
        )
    assert getattr(exc.value, "status_code", None) == 422


@pytest.mark.asyncio
async def test_room_context_is_bounded_to_recent_messages(db, monkeypatch):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")
    calls = []

    async def fake_start_run(**kwargs):
        calls.append(kwargs)
        return {"run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    for index in range(35):
        await rooms.post_message(
            db,
            room["id"],
            content=f"note-{index + 1}",
            recipient_ids=[],
            reply_to_message_id=None,
            client_message_id=None,
            operator_id="op-1",
        )
    await rooms.post_message(
        db,
        room["id"],
        content="@Researcher summarize",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )

    text = calls[0]["text"]
    assert "note-35" in text
    assert "note-5" not in text
