"""Tests for durable channel admission + FIFO drain (v0.2.10 W2/D05)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from agentos.channels.admission import (
    PER_CONVERSATION_BACKLOG,
    AdmissionOverload,
    admit,
    admit_and_drain,
    claim_next,
    drain_conversation,
    encode_payload,
    prune_tombstones,
    recover_interrupted,
    serialize_inbound_payload,
    settle,
)
from agentos.models.channel_admission import ChannelAdmission


def _kwargs(key="conv-1", dedup="dedup-1", text="hello"):
    return {
        "platform": "telegram",
        "channel_config_id": "cfg-1",
        "agent_id": "agent-1",
        "conversation_key": key,
        "actor_id": "actor-1",
        "event_id": "evt-1",
        "dedup_key": dedup,
        "payload": {"chat_id": "chat-1", "message_id": "m-1", "text": text},
    }


async def _states(db, key="conv-1"):
    rows = (
        (
            await db.execute(
                select(ChannelAdmission)
                .where(ChannelAdmission.conversation_key == key)
                .order_by(ChannelAdmission.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [(r.state, r.dedup_key) for r in rows]


class TestAdmit:
    async def test_dedup_key_conflict_is_noop(self, db):
        row, dup = await admit(**_kwargs())
        assert row is not None and dup is False
        row2, dup2 = await admit(**_kwargs())
        assert row2 is None and dup2 is True

    async def test_distinct_keys_admit_independently(self, db):
        await admit(**_kwargs(dedup="a"))
        row, dup = await admit(**_kwargs(dedup="b"))
        assert row is not None and dup is False

    async def test_conversation_backlog_cap(self, db):
        for i in range(PER_CONVERSATION_BACKLOG):
            await admit(**_kwargs(dedup=f"d{i}"))
        with pytest.raises(AdmissionOverload):
            await admit(**_kwargs(dedup="overflow"))
        # A different conversation is unaffected.
        row, dup = await admit(**_kwargs(key="other", dedup="other-1"))
        assert row is not None

    async def test_payload_never_carries_media_bytes(self, db):
        row, _ = await admit(**_kwargs())
        assert len(row.payload_json) <= 8000


class TestClaimAndSettle:
    async def test_claim_order_is_acceptance_order(self, db):
        await admit(**_kwargs(dedup="first", text="one"))
        await admit(**_kwargs(dedup="second", text="two"))
        row1 = await claim_next("conv-1")
        row2 = await claim_next("conv-1")
        assert json.loads(row1.payload_json)["text"] == "one"
        assert json.loads(row2.payload_json)["text"] == "two"
        assert await claim_next("conv-1") is None

    async def test_wrong_owner_cannot_settle(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        ok = await settle(row.id, "not-the-owner", state="completed")
        assert ok is False
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "processing"
        ok2 = await settle(row.id, row.lease_owner, state="completed")
        assert ok2 is True

    async def test_unrelated_conversations_claim_independently(self, db):
        await admit(**_kwargs(key="lane-a", dedup="a"))
        await admit(**_kwargs(key="lane-b", dedup="b"))
        ra = await claim_next("lane-a")
        rb = await claim_next("lane-b")
        assert ra is not None and rb is not None


class TestRecovery:
    async def test_processing_resets_to_accepted(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        assert row.state == "processing"
        count = await recover_interrupted()
        assert count == 1
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "accepted"
        assert fresh.lease_owner is None

    async def test_run_linked_becomes_uncertain_never_rerun(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        await settle(row.id, row.lease_owner, state="run_linked", run_id="run-1")
        await recover_interrupted()
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "uncertain"
        assert fresh.run_id == "run-1"

    async def test_terminal_tombstones_pruned_after_retention(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        await settle(row.id, row.lease_owner, state="completed")
        old = datetime.now(UTC) - timedelta(hours=73)
        from sqlalchemy import update as sql_update

        await db.execute(
            sql_update(ChannelAdmission).where(ChannelAdmission.id == row.id).values(updated_at=old)
        )
        await db.commit()
        assert await prune_tombstones() == 1
        assert await db.get(ChannelAdmission, row.id) is None


class _FakeChannel:
    def __init__(self):
        self.delivered: list[str] = []
        self.allowed = True

    def chat_allowed(self, chat_id):
        return self.allowed

    async def materialize_attachments(self, inbound):
        return None

    async def send_typing(self, chat_id):
        return None

    async def deliver(self, outbound):
        self.delivered.append(outbound.text)
        return {"success": True}


class TestDrain:
    async def test_lane_processes_fifo_and_completes(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            return {"run_id": f"run-{kwargs['text']}", "session_id": "s-1"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr(
            "agentos.channel_outbound.deliver_run_reply",
            AsyncMock(return_value={"success": True}),
        )

        await admit(**_kwargs(dedup="one", text="one"))
        await admit(**_kwargs(dedup="two", text="two"))
        await drain_conversation("conv-1")

        states = await _states(db)
        assert [s for s, _ in states] == ["completed", "completed"]
        rows = (
            (await db.execute(select(ChannelAdmission).order_by(ChannelAdmission.created_at)))
            .scalars()
            .all()
        )
        assert rows[0].run_id == "run-one"
        assert rows[1].run_id == "run-two"

    async def test_revoked_access_kills_queued_work(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        fake.allowed = False
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        await admit(**_kwargs())
        await drain_conversation("conv-1")
        states = await _states(db)
        assert states[0][0] == "failed"

    async def test_delivery_failure_is_uncertain_not_resent(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        monkeypatch.setattr(
            "agentos.run_manager.start_run",
            AsyncMock(return_value={"run_id": "r-1", "session_id": "s-1"}),
        )
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr(
            "agentos.channel_outbound.deliver_run_reply",
            AsyncMock(return_value={"success": False, "error": "network down"}),
        )
        await admit(**_kwargs())
        await drain_conversation("conv-1")
        states = await _states(db)
        assert states[0][0] == "uncertain"

    async def test_slow_first_delivery_cannot_be_overtaken_by_second(self, db, monkeypatch):
        """D05/W2.3: final-result dispatch is a per-conversation barrier.

        The first reply is deliberately blocked inside delivery. The second
        run may already be admitted behind it, but its delivery must not
        start until the first terminal receipt is written.
        """
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            return {"run_id": f"run-{kwargs['text']}", "session_id": "s-1"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        first_delivery_started = asyncio.Event()
        release_first = asyncio.Event()
        deliveries: list[str] = []

        async def slow_deliver(*args, **kwargs):
            run_id = kwargs["run_id"]
            deliveries.append(run_id)
            if run_id == "run-one":
                first_delivery_started.set()
                await release_first.wait()
            return {"success": True}

        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", slow_deliver)
        await admit(**_kwargs(dedup="one", text="one"))
        await admit(**_kwargs(dedup="two", text="two"))

        task = asyncio.create_task(drain_conversation("conv-1"))
        await asyncio.wait_for(first_delivery_started.wait(), timeout=1)
        await asyncio.sleep(0.05)

        assert deliveries == ["run-one"]
        states = await _states(db)
        assert [state for state, _ in states] == ["run_linked", "accepted"]

        release_first.set()
        await asyncio.wait_for(task, timeout=2)

        assert deliveries == ["run-one", "run-two"]
        assert [state for state, _ in await _states(db)] == ["completed", "completed"]

    async def test_blocked_lane_does_not_block_unrelated_conversation(self, db, monkeypatch):
        """D05/W2.3: the FIFO barrier is scoped to one conversation key."""
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        blocked_started = asyncio.Event()
        release_blocked = asyncio.Event()

        # Make lane identity visible in the fake run ids/sessions.
        async def fake_start_run(**kwargs):
            lane = kwargs["provenance"]["conversation_key"]
            return {"run_id": f"run-{lane}", "session_id": lane}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)

        async def deliver(*args, **kwargs):
            if kwargs["session_id"] == "lane-a":
                blocked_started.set()
                await release_blocked.wait()
            return {"success": True}

        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)
        await admit(**_kwargs(key="lane-a", dedup="a"))
        await admit(**_kwargs(key="lane-b", dedup="b"))

        task_a = asyncio.create_task(drain_conversation("lane-a"))
        await asyncio.wait_for(blocked_started.wait(), timeout=1)
        await asyncio.wait_for(drain_conversation("lane-b"), timeout=2)

        assert (await _states(db, "lane-b"))[0][0] == "completed"
        assert (await _states(db, "lane-a"))[0][0] == "run_linked"

        release_blocked.set()
        await asyncio.wait_for(task_a, timeout=2)
        assert (await _states(db, "lane-a"))[0][0] == "completed"

    async def test_admit_and_drain_end_to_end(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        monkeypatch.setattr(
            "agentos.run_manager.start_run",
            AsyncMock(return_value={"run_id": "r-1", "session_id": "s-1"}),
        )
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr(
            "agentos.channel_outbound.deliver_run_reply",
            AsyncMock(return_value={"success": True}),
        )
        await admit_and_drain(**_kwargs())
        # The lane runs in its own task — wait for it to finish.
        for _ in range(50):
            states = await _states(db)
            if states and states[0][0] == "completed":
                break
            await asyncio.sleep(0.05)
        assert (await _states(db))[0][0] == "completed"


class TestPayload:
    def test_serialize_bounds_text_and_drops_nothing_structural(self):
        from agentos.pipeline import Attachment, InboundMessage

        inbound = InboundMessage(
            channel="telegram",
            bot_id="a",
            external_user_id="chat-9",
            text="x" * 9000,
            message_id="m-9",
            session_id=None,
            new_session=False,
            attachments=[
                Attachment(
                    type="image",
                    mime_type="image/jpeg",
                    data="bytes-must-not-be-persisted",
                    filename="p.jpg",
                    remote={"file_id": "tg-file", "declared_size": 100},
                )
            ],
        )
        payload = serialize_inbound_payload(inbound)
        assert len(payload["text"]) == 8000  # serializer input bound
        assert payload["attachments"][0]["remote"]["file_id"] == "tg-file"
        assert payload["attachments"][0]["data"] == ""
        encoded = encode_payload(payload)
        assert len(encoded) <= 8000
        assert json.loads(encoded)["text"]  # valid JSON, never a truncated string

    def test_serialize_redacts_configured_secret_material_before_persistence(self):
        from agentos.pipeline import Attachment, InboundMessage

        inbound = InboundMessage(
            channel="slack",
            bot_id="a",
            external_user_id="C123",
            text="token xapp-unit-test-secret and xoxb-unit-test-secret",
            message_id="m-secret",
            session_id=None,
            new_session=False,
            reply_address={"channel": "C123", "token": "xapp-unit-test-secret"},
            attachments=[
                Attachment(
                    type="file",
                    mime_type="text/plain",
                    data="",
                    filename="secret.txt",
                    remote={"url": "https://files.example/xoxb-unit-test-secret"},
                )
            ],
        )

        payload = serialize_inbound_payload(
            inbound, ("xoxb-unit-test-secret", "xapp-unit-test-secret", "t")
        )
        encoded = json.dumps(payload)

        assert "xapp-unit-test-secret" not in encoded
        assert "xoxb-unit-test-secret" not in encoded
        assert payload["reply_address"]["token"] == "***"


async def test_telegram_receive_populates_d03_metadata_without_moving_legacy_key():
    from agentos.channels.telegram import TelegramChannel

    channel = TelegramChannel(bot_token="tok", agent_id="agent-1")
    channel.channel_config_id = "cfg-1"
    inbound = await channel.receive(
        {
            "update_id": 991,
            "message": {
                "message_id": 77,
                "message_thread_id": 555,
                "from": {"id": 1234},
                "chat": {"id": 42},
                "text": "hello thread",
            },
        }
    )

    assert inbound is not None
    assert inbound.channel_config_id == "cfg-1"
    assert inbound.actor_id == "1234"
    assert inbound.event_id == "991"
    # Telegram keeps the pre-D03 conversation route exactly; thread metadata
    # rides the reply address rather than splitting the legacy session key.
    assert inbound.conversation_key == "telegram:cfg-1:42"
    assert inbound.reply_address == {
        "chat_id": "42",
        "thread_id": "555",
        "reply_to_message_id": "77",
    }


async def test_drain_carries_d03_provenance_into_run_and_delivery(db, monkeypatch):
    from agentos.channels import registry
    from agentos.pipeline import InboundMessage

    fake = _FakeChannel()
    monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
    starts: list[dict] = []

    async def fake_start_run(**kwargs):
        starts.append(kwargs)
        return {"run_id": "run-d03", "session_id": "s-d03"}

    monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
    monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
    deliver = AsyncMock(return_value={"success": True})
    monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)

    reply_address = {"chat_id": "chat-1", "thread_id": "topic-9", "reply_to_message_id": "m-1"}
    inbound = InboundMessage(
        channel="telegram",
        bot_id="agent-1",
        external_user_id="chat-1",
        text="hello",
        message_id="m-1",
        session_id=None,
        new_session=False,
        reply_address=reply_address,
    )
    kwargs = _kwargs()
    kwargs["payload"] = serialize_inbound_payload(inbound)
    await admit(**kwargs)
    await drain_conversation("conv-1")

    assert starts[0]["provenance"] == {
        "channel_config_id": "cfg-1",
        "actor_id": "actor-1",
        "conversation_key": "conv-1",
        "event_id": "evt-1",
        "reply_address": reply_address,
    }
    assert deliver.await_args.kwargs["reply_address"] == reply_address
