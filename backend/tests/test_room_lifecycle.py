"""Agent room W3 tests — lifecycle projection, retry lineage, reconciliation."""

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from agentos import rooms
from agentos.agent_service import create_agent
from agentos.config_schema import AgentConfig, ModelConfig
from agentos.event_persistence import RunEventPersister
from agentos.main import reconcile_pending_elicitations
from agentos.models.contact import Contact
from agentos.models.elicitation import ElicitationRequest
from agentos.models.model_call import ModelCall
from agentos.models.room import RoomInvocation, RoomMessage
from agentos.models.run import Message, Run
from agentos.models.session import Session
from agentos.notifications import create_notification


async def _agent(db, agent_id: str, name: str) -> None:
    await create_agent(
        db,
        AgentConfig(
            id=agent_id,
            name=name,
            model=ModelConfig(provider_id="p1", name="m1"),
        ),
    )


async def _room_with_invocation(db, monkeypatch, *, run_status: str):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    await rooms.add_member(db, room["id"], "a1")

    async def fake_start_run(**kwargs):
        return {"run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    message = await rooms.post_message(
        db,
        room["id"],
        content="@Researcher go",
        recipient_ids=["a1"],
        reply_to_message_id=None,
        client_message_id=None,
        operator_id="op-1",
    )
    invocation = await db.get(RoomInvocation, message["invocations"][0]["id"])
    assert invocation is not None
    contact_id = "c1"
    db.add(Contact(id=contact_id, channel="room", bot_id="a1", external_user_id="room:member"))
    db.add(
        Session(
            id="sess-1",
            contact_id=contact_id,
            agent_id="a1",
            channel="room",
            external_user_id="room:member",
        )
    )
    db.add(
        Run(
            id="run-1",
            session_id="sess-1",
            contact_id=contact_id,
            agent_id="a1",
            status=run_status,
            trigger="room_mention",
            cost=0.0123,
            tokens_in=120,
            tokens_out=45,
            latency_ms=678,
            error="boom" if run_status == "failed" else None,
            completed_at=datetime.now(UTC) if run_status != "running" else None,
        )
    )
    if run_status == "completed":
        db.add(Message(run_id="run-1", role="assistant", content="final answer", seq=1))
    await db.commit()
    return room, message, invocation


@pytest.mark.asyncio
async def test_invocation_projection_uses_run_truth(db, monkeypatch):
    room, message, _ = await _room_with_invocation(db, monkeypatch, run_status="completed")

    page = await rooms.list_messages(db, room["id"])
    invocation = page["messages"][0]["invocations"][0]
    assert invocation["status"] == "completed"
    assert invocation["answer"] == "final answer"
    assert invocation["cost"] == 0.0123
    assert invocation["tokens_in"] == 120
    assert invocation["tokens_out"] == 45
    assert invocation["latency_ms"] == 678
    assert message["invocations"][0]["run_id"] == "run-1"

    detail = await rooms.get_room(db, room["id"])
    assert detail["active_invocations"] == []


@pytest.mark.asyncio
async def test_terminal_history_keeps_tool_output_and_excludes_subagent_answer(db, monkeypatch):
    room, _, _ = await _room_with_invocation(db, monkeypatch, run_status="completed")
    db.add_all(
        [
            Message(
                run_id="run-1",
                role="tool_call",
                seq=0,
                content='{"id":"call-1","capability":"datetime_now","status":"complete","args":{}}',
            ),
            Message(
                run_id="run-1",
                role="assistant",
                seq=2,
                content="nested answer",
                subagent_id="sub-1",
            ),
        ]
    )
    await db.commit()

    page = await rooms.list_messages(db, room["id"])
    invocation = page["messages"][0]["invocations"][0]
    assert invocation["answer"] == "final answer"
    assert [item["role"] for item in invocation["messages"]] == [
        "tool_call",
        "assistant",
        "assistant",
    ]
    assert invocation["messages"][-1]["subagent_id"] == "sub-1"


@pytest.mark.asyncio
async def test_get_room_hydrates_active_invocations(db, monkeypatch):
    room, message, _ = await _room_with_invocation(db, monkeypatch, run_status="running")

    detail = await rooms.get_room(db, room["id"])
    active = detail["active_invocations"]
    assert len(active) == 1
    assert active[0]["run_id"] == "run-1"
    assert active[0]["session_id"] == "sess-1"
    assert active[0]["status"] == "running"
    assert detail["active_messages"][0]["id"] == message["id"]

    for seq in range(2, 53):
        db.add(
            RoomMessage(
                room_id=room["id"],
                seq=seq,
                kind="user",
                content=f"Note {seq}",
                recipients=[],
                created_at=datetime.now(UTC).isoformat(),
            )
        )
    await db.commit()
    page = await rooms.list_messages(db, room["id"])
    assert message["id"] not in {item["id"] for item in page["messages"]}
    assert (await rooms.get_room(db, room["id"]))["active_messages"][0]["id"] == message["id"]

    run = await db.get(Run, "run-1")
    run.status = "stopped"
    await db.commit()
    assert (await rooms.get_message(db, room["id"], message["id"]))["invocations"][0][
        "status"
    ] == "stopped"

    other_room = await rooms.create_room(db, "Other")
    with pytest.raises(HTTPException) as exc:
        await rooms.get_message(db, other_room["id"], message["id"])
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_failed_invocation_surfaces_error_and_allows_retry(db, monkeypatch):
    room, message, invocation = await _room_with_invocation(db, monkeypatch, run_status="failed")

    page = await rooms.list_messages(db, room["id"])
    projected = page["messages"][0]["invocations"][0]
    assert projected["status"] == "failed"
    assert projected["error"] == "boom"

    retry_calls = []

    async def fake_retry_run(**kwargs):
        retry_calls.append(kwargs)
        return {"run_id": "run-2", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_retry_run)
    retried = await rooms.retry_invocation(db, room["id"], invocation.id, operator_id="op-1")
    assert retried["kind"] == "retry"
    assert retried["retry_of_message_id"] == message["id"]
    assert retried["invocations"][0]["run_id"] == "run-2"
    assert len(retry_calls) == 1
    assert "explicit retry" in retry_calls[0]["text"]


@pytest.mark.asyncio
async def test_retry_transport_replay_starts_only_one_new_attempt(db, monkeypatch):
    room, _, invocation = await _room_with_invocation(db, monkeypatch, run_status="failed")
    starts = []

    async def start(**kwargs):
        starts.append(kwargs)
        return {"run_id": "retry-run", "session_id": "sess-1"}

    monkeypatch.setattr("agentos.run_manager.start_run", start)
    first = await rooms.retry_invocation(
        db, room["id"], invocation.id, operator_id="op-1", client_message_id="retry-key"
    )
    second = await rooms.retry_invocation(
        db, room["id"], invocation.id, operator_id="op-1", client_message_id="retry-key"
    )
    assert first["id"] == second["id"]
    assert len(starts) == 1

    with pytest.raises(HTTPException) as exc:
        await rooms.post_message(
            db,
            room["id"],
            content="Different message",
            recipient_ids=[],
            reply_to_message_id=None,
            client_message_id="retry-key",
            operator_id="op-1",
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_parallel_approval_status_resumes_only_after_every_call_settles(db, monkeypatch):
    _, _, _ = await _room_with_invocation(db, monkeypatch, run_status="running")
    run = await db.get(Run, "run-1")
    events = []
    persister = RunEventPersister(
        db,
        run,
        agent_id="a1",
        session_id="sess-1",
        event_emitter=lambda event, data: events.append((event, data)),
    )
    for call in ("first", "second"):
        await persister.emit(
            "tool_call",
            {
                "id": call,
                "capability": "datetime_now",
                "status": "pending_approval",
            },
        )
    await persister.emit(
        "tool_call",
        {
            "id": "first",
            "capability": "datetime_now",
            "status": "denied",
        },
    )
    assert run.status == "awaiting_approval"
    await persister.emit(
        "tool_call",
        {
            "id": "second",
            "capability": "datetime_now",
            "status": "running",
        },
    )
    assert run.status == "running"
    assert events[-1][1]["run_status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,amount,expected",
    [
        ("provider", 0.0, 0.0),
        ("models_dev", 0.2, 0.2),
        ("unknown", 0.3, None),
        (None, 0.0, None),
    ],
)
async def test_room_cost_reads_call_provenance_not_a_default_zero(
    db, monkeypatch, source, amount, expected
):
    room, _, _ = await _room_with_invocation(db, monkeypatch, run_status="completed")
    db.add(ModelCall(run_id="run-1", cost=amount, detail={"cost_source": source}))
    await db.commit()
    page = await rooms.list_messages(db, room["id"])
    assert page["messages"][0]["invocations"][0]["cost"] == expected


@pytest.mark.asyncio
async def test_room_notification_and_run_link_resolve_the_exact_message(db, monkeypatch):
    room, message, _ = await _room_with_invocation(db, monkeypatch, run_status="completed")
    notification = await create_notification(
        db,
        notification_type="run_completed",
        severity="info",
        title="Complete",
        message="Done",
        entity_type="run",
        entity_id="run-1",
        action_path="/agents/a1/chat?session=sess-1",
    )
    assert notification.action_path == f"/rooms/{room['id']}#run-run-1"
    linked = await rooms.list_messages(db, room["id"], run_id="run-1")
    assert [item["id"] for item in linked["messages"]] == [message["id"]]
    other = await rooms.create_room(db, "Other")
    assert (await rooms.list_messages(db, other["id"], run_id="run-1"))["messages"] == []


@pytest.mark.asyncio
async def test_partial_checkpoint_survives_before_completion_without_duplicate_rows(
    db, monkeypatch
):
    await _room_with_invocation(db, monkeypatch, run_status="running")
    run = await db.get(Run, "run-1")
    persister = RunEventPersister(db, run, agent_id="a1", session_id="sess-1")
    await persister.emit("token", {"content": "Durable partial"})
    rows = list(
        (
            await db.scalars(
                select(Message).where(Message.run_id == run.id, Message.role == "assistant")
            )
        ).all()
    )
    assert [row.content for row in rows] == ["Durable partial"]
    await persister.emit("token", {"content": " narration"})
    await persister.emit(
        "tool_call",
        {
            "id": "call-1",
            "capability": "datetime_now",
            "status": "complete",
        },
    )
    rows = list(
        (
            await db.scalars(
                select(Message).where(Message.run_id == run.id, Message.role == "assistant")
            )
        ).all()
    )
    assert [row.content for row in rows] == ["Durable partial narration"]


@pytest.mark.asyncio
async def test_reconcile_marks_orphaned_pending_invocation_interrupted(db):
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Launch")
    now = datetime.now(UTC).isoformat()
    message = RoomMessage(
        room_id=room["id"],
        seq=1,
        kind="user",
        content="@Researcher go",
        recipients=[],
        created_at=now,
    )
    db.add(message)
    await db.flush()
    db.add(
        RoomInvocation(
            room_id=room["id"],
            room_message_id=message.id,
            agent_id="a1",
            agent_name="Researcher",
            position=0,
            status="pending",
            created_at=now,
        )
    )
    await db.commit()

    changed = await rooms.reconcile_invocations(db)
    await db.commit()

    row = (await db.execute(select(RoomInvocation))).scalar_one()
    assert changed == 1
    assert row.status == "interrupted"
    assert row.error == "Gateway restarted — run was interrupted"


@pytest.mark.asyncio
async def test_restart_cancels_questions_once_without_answering_them(db, monkeypatch):
    room, _, _ = await _room_with_invocation(db, monkeypatch, run_status="interrupted")
    question = ElicitationRequest(
        id="question-1",
        run_id="run-1",
        call_id="call-1",
        sub_agent_id="sub-1",
        question="Which environment?",
        status="pending",
    )
    answered = ElicitationRequest(
        id="question-2",
        run_id="run-1",
        call_id="call-2",
        question="Already answered?",
        status="answered",
        response="yes",
    )
    db.add_all([question, answered])
    await db.commit()

    assert await reconcile_pending_elicitations(db) == 1
    await db.commit()
    assert await reconcile_pending_elicitations(db) == 0
    assert question.status == "cancelled"
    assert question.response is None
    assert answered.status == "answered"
    page = await rooms.list_messages(db, room["id"])
    history = page["messages"][0]["invocations"][0]["messages"]
    assert len(history) == 1
    assert history[0]["subagent_id"] == "sub-1"
    assert '"status": "interrupted"' in history[0]["content"]
