"""Tests for durable channel admission + FIFO drain (v0.2.10 W2/D05)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import agentos.channels.admission as admission_module
from agentos.channels.admission import (
    PER_CONVERSATION_BACKLOG,
    AdmissionOverload,
    admit,
    admit_and_drain,
    adopt_orphaned_links,
    claim_next,
    drain_conversation,
    encode_payload,
    prune_tombstones,
    recover_interrupted,
    resume_accepted_lanes,
    resume_expired_lease_lanes,
    serialize_inbound_payload,
    settle,
)
from agentos.models.channel_admission import ChannelAdmission
from agentos.models.channel_config import ChannelConfig
from agentos.models.notification import Notification
from agentos.models.run import Run


@pytest_asyncio.fixture(autouse=True)
async def admission_default_config(db):
    if await db.get(ChannelConfig, "cfg-1") is None:
        db.add(
            ChannelConfig(
                id="cfg-1",
                platform="telegram",
                agent_id="agent-1",
                encrypted_bot_token="encrypted",
                enabled=True,
            )
        )
        await db.commit()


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


async def _seed_run(
    db,
    *,
    run_id: str,
    session_id: str = "s-1",
    agent_id: str = "agent-1",
    status: str = "completed",
    event_id: str = "evt-1",
    conversation_key: str = "conv-1",
) -> None:
    """Drain tests use fake run-manager doubles; the durable row still has
    to exist because production admission never treats an untracked run id
    as deliverable."""
    db.add(
        Run(
            id=run_id,
            session_id=session_id,
            contact_id="contact-1",
            agent_id=agent_id,
            status=status,
            event_id=event_id,
            conversation_key=conversation_key,
        )
    )
    await db.commit()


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

    async def test_platform_replay_after_completion_is_ackable_duplicate(self, db):
        row, dup = await admit(**_kwargs())
        assert row is not None and dup is False
        claimed = await claim_next("conv-1")
        assert await settle(claimed.id, claimed.lease_owner, state="completed") is True

        replay, replay_dup = await admit(**_kwargs())
        assert replay is None and replay_dup is True
        count = await db.scalar(select(func.count()).select_from(ChannelAdmission))
        assert count == 1

    async def test_payload_never_carries_media_bytes(self, db):
        row, _ = await admit(**_kwargs())
        assert len(row.payload_json) <= 8000

    async def test_run_linked_work_counts_toward_conversation_backlog(self, db, monkeypatch):
        monkeypatch.setattr(admission_module, "_notify_overload", AsyncMock())
        await admit(**_kwargs(dedup="linked"))
        row = await claim_next("conv-1")
        await settle(row.id, row.lease_owner, state="run_linked", run_id="run-linked")
        for i in range(PER_CONVERSATION_BACKLOG - 1):
            await admit(**_kwargs(dedup=f"queued-{i}"))
        with pytest.raises(AdmissionOverload):
            await admit(**_kwargs(dedup="one-too-many"))

    async def test_concurrent_global_cap_cannot_be_exceeded(self, db, monkeypatch):
        monkeypatch.setattr(admission_module, "GLOBAL_UNLINKED_CAP", 2)
        monkeypatch.setattr(admission_module, "_notify_overload", AsyncMock())

        async def attempt(index: int) -> bool:
            try:
                await admit(**_kwargs(key=f"lane-{index}", dedup=f"concurrent-{index}"))
                return True
            except AdmissionOverload:
                return False

        results = await asyncio.gather(*(attempt(i) for i in range(8)))
        assert sum(results) == 2
        count = await db.scalar(select(func.count()).select_from(ChannelAdmission))
        assert count == 2

    async def test_oversize_payload_refusal_is_operator_visible(self, db):
        kwargs = _kwargs(dedup="oversize")
        kwargs["payload"] = {
            "chat_id": "chat-1",
            "message_id": "m-1",
            "text": "",
            "metadata": {f"k{i}": "x" * 1000 for i in range(12)},
        }
        with pytest.raises(AdmissionOverload):
            await admit(**kwargs)
        note = await db.scalar(
            select(Notification).where(
                Notification.notification_type == "channel_admission_overload"
            )
        )
        assert note is not None
        assert "payload ceiling" in note.message

    async def test_overload_is_operator_visible_and_deduped_hourly(self, db, monkeypatch):
        monkeypatch.setattr(admission_module, "PER_CONVERSATION_BACKLOG", 1)
        await admit(**_kwargs(dedup="held"))
        for dedup in ("refused-1", "refused-2"):
            with pytest.raises(AdmissionOverload):
                await admit(**_kwargs(dedup=dedup))
        rows = (
            (
                await db.execute(
                    select(Notification).where(
                        Notification.notification_type == "channel_admission_overload"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].severity == "warning"
        assert "event is lost rather than exactly-once" in rows[0].message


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

    async def test_expired_lease_with_dead_owner_is_recovered_in_place(self, db):
        await admit(**_kwargs())

        async def crashed_claimer():
            return await claim_next("conv-1")

        crashed = asyncio.create_task(crashed_claimer())
        first = await crashed
        assert first is not None
        async with admission_module.async_session_factory() as write_db:
            stored = await write_db.get(ChannelAdmission, first.id)
            stored.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await write_db.commit()

        recovered = await claim_next("conv-1")
        assert recovered is not None
        assert recovered.id == first.id
        assert recovered.lease_owner != first.lease_owner
        count = await db.scalar(select(func.count()).select_from(ChannelAdmission))
        assert count == 1

        # The cancelled/dead owner is now a loser: it cannot settle or
        # redirect the admission claimed by the recovering worker.
        assert await settle(first.id, first.lease_owner, state="failed", error="loser") is False
        fresh = await db.get(ChannelAdmission, first.id)
        assert fresh.state == "processing"
        assert fresh.lease_owner == recovered.lease_owner

    async def test_live_owner_lease_is_renewed_not_duplicated(self, db):
        await admit(**_kwargs())
        first = await claim_next("conv-1")
        assert first is not None
        async with admission_module.async_session_factory() as write_db:
            stored = await write_db.get(ChannelAdmission, first.id)
            stored.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await write_db.commit()

        # This test task is the live owner, so expiry must renew rather than
        # admit a duplicate worker for the same row.
        assert await claim_next("conv-1") is None
        fresh = await db.get(ChannelAdmission, first.id)
        assert fresh.state == "processing"
        assert fresh.lease_owner == first.lease_owner
        assert fresh.lease_expires_at > datetime.now(UTC)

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

    async def test_run_linked_stays_resumable_without_rerun(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        await settle(row.id, row.lease_owner, state="run_linked", run_id="run-1")
        await recover_interrupted()
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "run_linked"
        assert fresh.run_id == "run-1"
        assert fresh.lease_owner is None

    async def test_delivering_becomes_uncertain_never_resent(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        await settle(row.id, row.lease_owner, state="run_linked", run_id="run-1")
        await settle(row.id, row.lease_owner, state="delivering")
        await recover_interrupted()
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "uncertain"
        assert fresh.run_id == "run-1"
        assert "interrupted during reply delivery" in (fresh.error or "")
        note = await db.scalar(
            select(Notification).where(
                Notification.notification_type == "channel_admission_uncertain",
                Notification.entity_id == row.id,
            )
        )
        assert note is not None
        assert "not automatically resent" in note.message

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

    async def test_restart_recovery_is_operator_visible(self, db):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        await settle(row.id, row.lease_owner, state="run_linked", run_id="run-1")
        await settle(row.id, row.lease_owner, state="delivering")
        await recover_interrupted()
        note = await db.scalar(
            select(Notification).where(
                Notification.notification_type == "channel_admission_recovery"
            )
        )
        assert note is not None
        assert "not replayed" in note.message
        assert "not automatically resent" in note.message

    async def test_expired_lease_maintenance_pokes_lane(self, db, monkeypatch):
        await admit(**_kwargs())

        async def crashed_claimer():
            return await claim_next("conv-1")

        crashed = asyncio.create_task(crashed_claimer())
        row = await crashed
        async with admission_module.async_session_factory() as write_db:
            stored = await write_db.get(ChannelAdmission, row.id)
            stored.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await write_db.commit()
        poked: list[str] = []
        monkeypatch.setattr(
            admission_module,
            "poke_drain",
            lambda key, factory: poked.append(key),
        )
        assert await resume_expired_lease_lanes() == 1
        assert poked == ["conv-1"]

    async def test_expired_lease_maintenance_renews_live_owner_without_poke(self, db, monkeypatch):
        await admit(**_kwargs())
        row = await claim_next("conv-1")
        async with admission_module.async_session_factory() as write_db:
            stored = await write_db.get(ChannelAdmission, row.id)
            stored.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await write_db.commit()
        poked: list[str] = []
        monkeypatch.setattr(
            admission_module,
            "poke_drain",
            lambda key, factory: poked.append(key),
        )
        assert await resume_expired_lease_lanes() == 0
        assert poked == []
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "processing"
        assert fresh.lease_expires_at > datetime.now(UTC)

    async def test_accepted_lanes_resume_after_restart(self, db, monkeypatch):
        await admit(**_kwargs(key="lane-a", dedup="a"))
        await admit(**_kwargs(key="lane-b", dedup="b"))
        poked: list[str] = []

        def fake_poke(key, factory):
            poked.append(key)

        monkeypatch.setattr(admission_module, "poke_drain", fake_poke)
        assert await resume_accepted_lanes() == 2
        assert set(poked) == {"lane-a", "lane-b"}


class _FakeChannel:
    def __init__(self, channel_config_id="cfg-1"):
        self.delivered: list[str] = []
        self.allowed = True
        self.channel_config_id = channel_config_id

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
            run_id = f"run-{kwargs['text']}"
            await _seed_run(db, run_id=run_id, event_id=kwargs["provenance"]["event_id"])
            return {"run_id": run_id, "session_id": "s-1"}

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

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="r-1")
            return {"run_id": "r-1", "session_id": "s-1"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr(
            "agentos.channel_outbound.deliver_run_reply",
            AsyncMock(return_value={"success": False, "error": "network down", "uncertain": True}),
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
            run_id = f"run-{kwargs['text']}"
            await _seed_run(db, run_id=run_id, event_id=kwargs["provenance"]["event_id"])
            return {"run_id": run_id, "session_id": "s-1"}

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
        assert [state for state, _ in states] == ["delivering", "accepted"]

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
            run_id = f"run-{lane}"
            await _seed_run(
                db,
                run_id=run_id,
                session_id=lane,
                event_id=kwargs["provenance"]["event_id"],
                conversation_key=lane,
            )
            return {"run_id": run_id, "session_id": lane}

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
        assert (await _states(db, "lane-a"))[0][0] == "delivering"

        release_blocked.set()
        await asyncio.wait_for(task_a, timeout=2)
        assert (await _states(db, "lane-a"))[0][0] == "completed"

    async def test_admit_and_drain_end_to_end(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="r-1")
            return {"run_id": "r-1", "session_id": "s-1"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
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

    async def test_notice_only_delivery_failure_is_uncertain_not_completed(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        fake.deliver = AsyncMock(return_value={"success": False, "error": "send failed"})
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        kwargs = _kwargs()
        kwargs["payload"] = {
            "chat_id": "chat-1",
            "message_id": "m-1",
            "text": "",
            "notice": "This media type is not supported.",
        }
        await admit(**kwargs)
        await drain_conversation("conv-1")

        state, _ = (await _states(db))[0]
        assert state == "uncertain"
        note = await db.scalar(
            select(Notification).where(
                Notification.notification_type == "channel_admission_uncertain"
            )
        )
        assert note is not None
        assert "not automatically resent" in note.message

    async def test_missing_run_id_fails_before_linkage(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            return {"run_id": None, "session_id": "s-missing"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        await admit(**_kwargs())
        await drain_conversation("conv-1")

        state, _ = (await _states(db))[0]
        assert state == "failed"
        row = (
            await db.execute(
                select(ChannelAdmission).where(ChannelAdmission.dedup_key == "dedup-1")
            )
        ).scalar_one()
        assert row.run_id is None
        assert "no durable run id" in (row.error or "")

    async def test_definitive_delivery_rejection_is_failed_not_uncertain(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="r-rejected")
            return {"run_id": "r-rejected", "session_id": "s-1"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr(
            "agentos.channel_outbound.deliver_run_reply",
            AsyncMock(return_value={"success": False, "error": "chat not found"}),
        )
        await admit(**_kwargs())
        await drain_conversation("conv-1")

        state, _ = (await _states(db))[0]
        assert state == "failed"
        note = await db.scalar(
            select(Notification).where(Notification.notification_type == "channel_admission_failed")
        )
        assert note is not None
        assert "chat not found" in note.message

    async def test_terminal_notification_redacts_configured_channel_secrets(self, db, monkeypatch):
        from agentos.channels import registry
        from agentos.models.channel_config import ChannelConfig
        from agentos.secret_store import encrypt

        token = "telegram-secret-token-123456789"
        webhook_secret = "webhook-secret-123456789"
        config = await db.get(ChannelConfig, "cfg-1")
        config.encrypted_bot_token = encrypt(token)
        config.webhook_secret = webhook_secret
        await db.commit()

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="r-secret")
            return {"run_id": "r-secret", "session_id": "s-1"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr(
            "agentos.channel_outbound.deliver_run_reply",
            AsyncMock(
                return_value={
                    "success": False,
                    "error": f"send failed for {token} with webhook {webhook_secret}",
                    "uncertain": True,
                }
            ),
        )
        await admit(**_kwargs())
        await drain_conversation("conv-1")

        note = await db.scalar(
            select(Notification).where(
                Notification.notification_type == "channel_admission_uncertain"
            )
        )
        assert note is not None
        assert token not in note.message
        assert webhook_secret not in note.message
        assert "***" in note.message

    async def test_failed_run_is_visible_failed_and_not_delivered(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="run-failed", status="failed")
            return {"run_id": "run-failed", "session_id": "s-1"}

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)

        await admit(**_kwargs())
        await drain_conversation("conv-1")

        state, _ = (await _states(db))[0]
        assert state == "failed"
        deliver.assert_not_called()
        note = await db.scalar(
            select(Notification).where(Notification.notification_type == "channel_admission_failed")
        )
        assert note is not None
        assert note.severity == "error"
        assert "not replayed" in note.message

    async def test_stopped_run_fails_without_deadlocking_lane(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def cancelled_work():
            await asyncio.sleep(10)

        cancelled_task = asyncio.create_task(cancelled_work())
        cancelled_task.cancel()
        try:
            await cancelled_task
        except asyncio.CancelledError:
            pass

        class StoppedContext:
            status = "stopped"
            task = cancelled_task

        async def fake_start_run(**kwargs):
            if kwargs["text"] == "stop-me":
                await _seed_run(db, run_id="run-stopped", status="stopped")
                return {"run_id": "run-stopped", "session_id": "s-stop"}
            await _seed_run(db, run_id="run-after", status="completed")
            return {"run_id": "run-after", "session_id": "s-after"}

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr(
            "agentos.run_manager.get_run",
            lambda rid: StoppedContext() if rid == "run-stopped" else None,
        )
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)

        await admit(**_kwargs(dedup="stopped", text="stop-me"))
        await admit(**_kwargs(dedup="after", text="after"))
        await drain_conversation("conv-1")

        assert [state for state, _ in await _states(db)] == ["failed", "completed"]
        deliver.assert_awaited_once()
        assert deliver.await_args.kwargs["run_id"] == "run-after"

    async def test_lane_cancellation_does_not_cancel_linked_run(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        run_started = asyncio.Event()

        async def running_work():
            run_started.set()
            await asyncio.sleep(30)

        run_task = asyncio.create_task(running_work())

        class RunningContext:
            status = "running"
            task = run_task

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="run-live", status="running")
            return {"run_id": "run-live", "session_id": "s-live"}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: RunningContext())

        await admit(**_kwargs())
        lane = asyncio.create_task(drain_conversation("conv-1"))
        await asyncio.wait_for(run_started.wait(), timeout=1)
        for _ in range(50):
            if (await _states(db))[0][0] == "run_linked":
                break
            await asyncio.sleep(0.02)

        lane.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lane
        assert not run_task.done()

        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

    async def test_recovered_runlinked_completed_run_delivers_without_rerun(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        row, duplicate = await admit(**_kwargs())
        assert row is not None and duplicate is False
        claimed = await claim_next("conv-1")
        assert await settle(
            claimed.id,
            claimed.lease_owner,
            state="run_linked",
            run_id="run-restart",
            session_id="s-restart",
        )
        assert await recover_interrupted() == 1
        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "run_linked"
        assert fresh.lease_owner is None
        await _seed_run(db, run_id="run-restart", session_id="s-restart", status="completed")

        async def forbidden_start_run(**kwargs):
            raise AssertionError("run-linked recovery must finish the exact run, not replay it")

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", forbidden_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)

        await drain_conversation("conv-1")

        fresh = await db.get(ChannelAdmission, row.id)
        await db.refresh(fresh)
        assert fresh.state == "completed"
        assert fresh.run_id == "run-restart"
        deliver.assert_awaited_once()
        assert deliver.await_args.kwargs["run_id"] == "run-restart"

    async def test_recovered_linked_result_keeps_fifo_before_newer_admission(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        await admit(**_kwargs(dedup="first", text="first"))
        await admit(**_kwargs(dedup="second", text="second"))
        first = await claim_next("conv-1")
        assert await settle(
            first.id,
            first.lease_owner,
            state="run_linked",
            run_id="run-first",
            session_id="s-first",
        )
        assert await recover_interrupted() == 1
        await _seed_run(db, run_id="run-first", session_id="s-first", status="completed")

        async def fake_start_run(**kwargs):
            assert kwargs["text"] == "second"
            await _seed_run(db, run_id="run-second", session_id="s-second", status="completed")
            return {"run_id": "run-second", "session_id": "s-second"}

        deliveries: list[str] = []

        async def record_delivery(*args, **kwargs):
            deliveries.append(kwargs["run_id"])
            return {"success": True}

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", record_delivery)

        await drain_conversation("conv-1")

        assert deliveries == ["run-first", "run-second"]
        assert [state for state, _ in await _states(db)] == ["completed", "completed"]

    async def test_adopted_prelink_completed_run_delivers_without_rerun(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        row, duplicate = await admit(**_kwargs())
        assert row is not None and duplicate is False
        await _seed_run(db, run_id="run-orphan", session_id="s-orphan")

        assert await adopt_orphaned_links() == 1
        linked = await db.get(ChannelAdmission, row.id)
        assert linked.run_id == "run-orphan"
        assert linked.session_id == "s-orphan"
        assert linked.state == "accepted"

        async def forbidden_start_run(**kwargs):
            raise AssertionError("adopted pre-link run must not be replayed")

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", forbidden_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)

        await drain_conversation("conv-1")

        await db.refresh(linked)
        fresh = linked
        assert fresh.state == "completed"
        assert fresh.run_id == "run-orphan"
        deliver.assert_awaited_once()
        assert deliver.await_args.kwargs["run_id"] == "run-orphan"

    async def test_adopted_interrupted_run_is_failed_not_rerun_or_resent(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        row, _ = await admit(**_kwargs())
        await _seed_run(db, run_id="run-orphan", status="interrupted")
        assert await adopt_orphaned_links() == 1

        async def forbidden_start_run(**kwargs):
            raise AssertionError("interrupted linked run must not be replayed")

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", forbidden_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)

        await drain_conversation("conv-1")

        fresh = await db.get(ChannelAdmission, row.id)
        assert fresh.state == "failed"
        assert "ended interrupted" in (fresh.error or "")
        assert "not replayed" in (fresh.error or "")
        deliver.assert_not_called()


class TestAdmissionReviewRegressions:
    async def test_duplicate_replay_is_ackable_when_backlog_is_full(self, db, monkeypatch):
        monkeypatch.setattr(admission_module, "PER_CONVERSATION_BACKLOG", 1)
        monkeypatch.setattr(admission_module, "_notify_overload", AsyncMock())
        row, duplicate = await admit(**_kwargs())
        assert row is not None and duplicate is False

        replay, replay_duplicate = await admit(**_kwargs())

        assert replay is None and replay_duplicate is True
        with pytest.raises(AdmissionOverload):
            await admit(**_kwargs(dedup="new-work"))

    @pytest.mark.parametrize("active_state", ["run_linked", "delivering"])
    async def test_global_cap_includes_active_linked_workers(self, db, monkeypatch, active_state):
        monkeypatch.setattr(admission_module, "GLOBAL_UNLINKED_CAP", 1)
        monkeypatch.setattr(admission_module, "_notify_overload", AsyncMock())
        row, _ = await admit(**_kwargs(key="lane-a", dedup="active"))
        claimed = await claim_next("lane-a")
        assert claimed is not None
        assert await settle(
            claimed.id,
            claimed.lease_owner,
            state=active_state,
            run_id="run-active",
            session_id="s-active",
        )

        with pytest.raises(AdmissionOverload):
            await admit(**_kwargs(key="lane-b", dedup="would-exceed"))

    async def test_replacement_connection_does_not_inherit_deleted_config_work(
        self, db, monkeypatch
    ):
        from agentos.channels import registry

        old_config = await db.get(ChannelConfig, "cfg-1")
        await db.delete(old_config)
        await db.flush()
        db.add(
            ChannelConfig(
                id="cfg-2",
                platform="telegram",
                agent_id="agent-1",
                encrypted_bot_token="encrypted-replacement",
                enabled=True,
            )
        )
        await db.commit()
        replacement = _FakeChannel("cfg-2")
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), replacement)
        start = AsyncMock(return_value={"run_id": "run-replaced", "session_id": "s-replaced"})
        monkeypatch.setattr("agentos.run_manager.start_run", start)

        await admit(**_kwargs())
        await drain_conversation("conv-1")

        start.assert_not_called()
        state, _ = (await _states(db))[0]
        assert state == "failed"

    async def test_disabled_channel_during_run_is_not_delivered(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        release_run = asyncio.Event()

        async def wait_for_release():
            await release_run.wait()

        class LiveContext:
            status = "completed"
            task = asyncio.create_task(wait_for_release())

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="run-live", status="running")
            return {"run_id": "run-live", "session_id": "s-live"}

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: LiveContext())
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)
        admitted, _ = await admit(**_kwargs())
        lane = asyncio.create_task(drain_conversation("conv-1"))
        for _ in range(50):
            if (await _states(db))[0][0] == "run_linked":
                break
            await asyncio.sleep(0.02)

        config = await db.get(ChannelConfig, "cfg-1")
        config.enabled = False
        await db.commit()
        registry._active_channels.pop(("telegram", "agent-1"), None)
        release_run.set()
        await asyncio.wait_for(lane, timeout=2)

        deliver.assert_not_called()
        state, _ = (await _states(db))[0]
        assert state == "failed"
        stored = await db.get(ChannelAdmission, admitted.id)
        assert "before delivery" in (stored.error or "")

    async def test_delisted_chat_during_run_is_not_delivered(self, db, monkeypatch):
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)
        release_run = asyncio.Event()

        async def wait_for_release():
            await release_run.wait()

        class LiveContext:
            status = "completed"
            task = asyncio.create_task(wait_for_release())

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="run-live", status="running")
            return {"run_id": "run-live", "session_id": "s-live"}

        deliver = AsyncMock(return_value={"success": True})
        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: LiveContext())
        monkeypatch.setattr("agentos.channel_outbound.deliver_run_reply", deliver)
        await admit(**_kwargs())
        lane = asyncio.create_task(drain_conversation("conv-1"))
        for _ in range(50):
            if (await _states(db))[0][0] == "run_linked":
                break
            await asyncio.sleep(0.02)

        config = await db.get(ChannelConfig, "cfg-1")
        config.extra_config = json.dumps({"allowed_chat_ids": []})
        await db.commit()
        release_run.set()
        await asyncio.wait_for(lane, timeout=2)

        deliver.assert_not_called()
        state, _ = (await _states(db))[0]
        assert state == "failed"

    async def test_snapshot_file_failure_makes_admission_failed(self, db, monkeypatch):
        from agentos.channel_outbound import register_snapshot, snapshot_path
        from agentos.channels import registry

        fake = _FakeChannel()
        monkeypatch.setitem(registry._active_channels, ("telegram", "agent-1"), fake)

        async def fake_start_run(**kwargs):
            await _seed_run(db, run_id="run-file-only")
            return {"run_id": "run-file-only", "session_id": "s-file"}

        selection = await register_snapshot(
            db,
            data=b"report bytes",
            agent_id="agent-1",
            run_id="run-file-only",
            session_id="s-file",
            channel="telegram",
            chat_id="chat-1",
            channel_config_id="cfg-1",
            schedule_occurrence_id=None,
            source_path="report.pdf",
            filename="report.pdf",
            mime_type="application/pdf",
            caption=None,
        )
        await db.commit()
        snapshot_path(selection.id).unlink()

        monkeypatch.setattr("agentos.run_manager.start_run", fake_start_run)
        monkeypatch.setattr("agentos.run_manager.get_run", lambda rid: None)
        await admit(**_kwargs())
        await drain_conversation("conv-1")

        state, _ = (await _states(db))[0]
        assert state == "failed"
        assert fake.delivered == []
        await db.refresh(selection)
        assert selection.status == "failed"
        assert "unavailable" in (selection.last_error or "")
        admission_row = (await db.execute(select(ChannelAdmission))).scalar_one()
        assert "file delivery failed" in (admission_row.error or "")
        assert "report.pdf" in (admission_row.error or "")
        note = await db.scalar(
            select(Notification).where(Notification.notification_type == "channel_admission_failed")
        )
        assert note is not None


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


async def test_traffic_triggered_tombstone_prune_runs_at_most_hourly(db, monkeypatch):
    prune = AsyncMock(return_value=0)
    monkeypatch.setattr(admission_module, "prune_tombstones", prune)
    monkeypatch.setattr(admission_module, "_last_prune_at", None)

    await admit(**_kwargs(dedup="first"))
    await admit(**_kwargs(dedup="second"))

    assert prune.await_count == 1


async def test_telegram_overload_refusal_replies_visibly(db, monkeypatch):
    from agentos.channels.telegram import TelegramChannel

    def overloaded(**kwargs):
        raise AdmissionOverload("conversation backlog cap 100")

    monkeypatch.setattr(admission_module, "admit_and_drain", overloaded)
    channel = TelegramChannel(bot_token="tok", agent_id="agent-1")
    channel.channel_config_id = "cfg-1"
    channel.deliver = AsyncMock(return_value={"success": True})

    await channel._process_update(
        {
            "update_id": 992,
            "message": {
                "message_id": 78,
                "from": {"id": 1234},
                "chat": {"id": 42},
                "text": "hello",
            },
        }
    )

    outbound = channel.deliver.await_args.args[0]
    assert outbound.chat_id == "42"
    assert "overloaded" in outbound.text
    assert "try again" in outbound.text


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
        await _seed_run(db, run_id="run-d03", session_id="s-d03")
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
