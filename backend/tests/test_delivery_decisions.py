"""v0.2.8 — scheduled result delivery and channel decision replies.

Covers the shared contracts: destination validation never widens channel
allow-lists, delivery records sent/failed/uncertain without rerunning work,
and text commands resolve pending approvals/elicitations for any chat the
channel's access policy lets through.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select

from agentos import scheduler as svc
from agentos.channels import admission as admission_module
from agentos.channels.admission import admit, claim_next
from agentos.channels.base import Channel, OutboundMessage
from agentos.channels.decisions import (
    chat_may_decide,
    decision_ref,
    format_approval_prompt,
    format_elicitation_prompt,
    maybe_handle_decision,
    try_channel_decision,
)
from agentos.channels.registry import _active_channels
from agentos.channels.telegram import TelegramChannel
from agentos.models.agent import Agent
from agentos.models.approval import ApprovalRequest
from agentos.models.channel_admission import ChannelAdmission
from agentos.models.channel_config import ChannelConfig
from agentos.models.contact import Contact
from agentos.models.elicitation import ElicitationRequest
from agentos.models.run import Message, Run
from agentos.models.schedule import Schedule, ScheduleOccurrence
from agentos.models.session import Session
from agentos.syscall.approval_registry import approval_registry
from agentos.syscall.elicitation_registry import elicitation_registry

AGENT_ID = "deliv-agent"
PLATFORM = "telegram"
CHAT = "chat-1"
OTHER_CHAT = "chat-2"
OUTSIDER_CHAT = "chat-3"


class _FakeChannel(Channel):
    platform = PLATFORM

    def __init__(self, agent_id: str):
        super().__init__("token", agent_id)
        self.delivered: list[OutboundMessage] = []

    async def receive(self, raw_payload):
        return None

    async def deliver(self, outbound: OutboundMessage) -> dict:
        self.delivered.append(outbound)
        return {"success": True, "error": None}


@pytest_asyncio.fixture
async def env(db, monkeypatch):
    """Agent + restricted channel config + fake active channel."""
    db.add(Agent(id=AGENT_ID, name="Delivery Agent", enabled=True))
    db.add(
        ChannelConfig(
            id="chan-1",
            platform=PLATFORM,
            agent_id=AGENT_ID,
            encrypted_bot_token="x",
            enabled=True,
            extra_config=json.dumps({"allowed_chat_ids": [CHAT, OTHER_CHAT]}),
        )
    )
    await db.commit()

    ch = _FakeChannel(AGENT_ID)
    ch.channel_config_id = "chan-1"
    _active_channels[(PLATFORM, AGENT_ID)] = ch
    yield ch
    _active_channels.pop((PLATFORM, AGENT_ID), None)


async def _seed_run(db, *, session_channel: str | None = None) -> tuple[Run, Session]:
    contact = Contact(
        id="c1",
        channel=session_channel or "dashboard_chat",
        bot_id=AGENT_ID,
        external_user_id=CHAT,
    )
    session = Session(
        id="s1",
        agent_id=AGENT_ID,
        contact_id="c1",
        channel=session_channel,
        external_user_id=CHAT if session_channel else None,
    )
    run = Run(
        id="r1",
        session_id="s1",
        contact_id="c1",
        agent_id=AGENT_ID,
        status="completed",
        trigger="schedule",
    )
    db.add_all([contact, session, run])
    await db.commit()
    return run, session


# --- chat_may_decide -------------------------------------------------------------


def test_chat_may_decide_follows_channel_policy():
    # Open channel (no allow-list) → anyone who can chat can decide.
    assert chat_may_decide(None, "anyone") is True
    assert chat_may_decide("{}", "anyone") is True
    assert chat_may_decide(json.dumps({"allowed_chat_ids": None}), "anyone") is True
    # Restricted channel → only listed chats.
    cfg = json.dumps({"allowed_chat_ids": ["a", 2]})
    assert chat_may_decide(cfg, "a") is True
    assert chat_may_decide(cfg, "2") is True
    assert chat_may_decide(cfg, "b") is False
    assert chat_may_decide(json.dumps({"allowed_chat_ids": []}), "a") is False
    # Bad shapes fail closed.
    assert chat_may_decide("not json", "a") is False
    assert chat_may_decide(json.dumps({"allowed_chat_ids": "a"}), "a") is False


def test_decision_ref_is_short_prefix():
    assert decision_ref("abcdef12-3456") == "abcdef12"


# --- validate_result_destination ----------------------------------------------


@pytest.mark.asyncio
async def test_validate_destination_accepts_none(db):
    assert await svc.validate_result_destination(db, AGENT_ID, None) is None


@pytest.mark.asyncio
async def test_validate_destination_rejects_bad_shape(db, env):
    assert await svc.validate_result_destination(db, AGENT_ID, "x")
    assert await svc.validate_result_destination(db, AGENT_ID, {})
    assert await svc.validate_result_destination(db, AGENT_ID, {"channel_config_id": "chan-1"})


@pytest.mark.asyncio
async def test_validate_destination_rejects_unknown_channel(db, env):
    err = await svc.validate_result_destination(
        db,
        AGENT_ID,
        {"channel_config_id": "nope", "chat_id": CHAT},
    )
    assert "not found" in err


@pytest.mark.asyncio
async def test_validate_destination_rejects_chat_outside_allowlist(db, env):
    err = await svc.validate_result_destination(
        db,
        AGENT_ID,
        {"channel_config_id": "chan-1", "chat_id": "unlisted"},
    )
    assert "allowed_chat_ids" in err


@pytest.mark.asyncio
async def test_validate_destination_rejects_foreign_agent(db, env):
    err = await svc.validate_result_destination(
        db,
        "other-agent",
        {"channel_config_id": "chan-1", "chat_id": CHAT},
    )
    assert "other agent" in err


@pytest.mark.asyncio
async def test_validate_destination_accepts_listed_chat(db, env):
    assert (
        await svc.validate_result_destination(
            db,
            AGENT_ID,
            {"channel_config_id": "chan-1", "chat_id": CHAT},
        )
        is None
    )


@pytest.mark.asyncio
async def test_validate_destination_reply_address_shape(db, env):
    valid = {
        "channel_config_id": "chan-1",
        "chat_id": CHAT,
        "reply_address": {"chat_id": CHAT, "thread_id": "topic-9"},
    }
    assert await svc.validate_result_destination(db, AGENT_ID, valid) is None

    mismatch = dict(valid)
    mismatch["reply_address"] = {"chat_id": OTHER_CHAT, "thread_id": "topic-9"}
    err = await svc.validate_result_destination(db, AGENT_ID, mismatch)
    assert "must match" in err

    bad_shape = dict(valid)
    bad_shape["reply_address"] = "topic-9"
    assert "must be an object" in await svc.validate_result_destination(db, AGENT_ID, bad_shape)

    unknown_key = dict(valid)
    unknown_key["reply_address"] = {"chat_id": CHAT, "workspace": "T1"}
    err = await svc.validate_result_destination(db, AGENT_ID, unknown_key)
    assert "not supported" in err

    composite = dict(valid)
    composite["chat_id"] = "slack:chan-1:T1:C1:root-1"
    err = await svc.validate_result_destination(db, AGENT_ID, composite)
    assert "composite conversation key" in err


@pytest.mark.asyncio
async def test_validate_destination_slack_requires_explicit_allowed_target(db):
    db.add(
        ChannelConfig(
            id="chan-slack",
            platform="slack",
            agent_id=AGENT_ID,
            encrypted_bot_token="x",
            enabled=True,
            extra_config=None,
        )
    )
    await db.commit()
    err = await svc.validate_result_destination(
        db,
        AGENT_ID,
        {"channel_config_id": "chan-slack", "chat_id": "C123"},
    )
    assert "explicitly allowed" in err

    cfg = await db.get(ChannelConfig, "chan-slack")
    cfg.extra_config = json.dumps({"allowed_chat_ids": ["C123"]})
    await db.commit()
    assert (
        await svc.validate_result_destination(
            db,
            AGENT_ID,
            {
                "channel_config_id": "chan-slack",
                "chat_id": "C123",
                "reply_address": {"chat_id": "C123", "thread_id": "1710000000.0001"},
            },
        )
        is None
    )


@pytest.mark.asyncio
async def test_validate_destination_open_channel_accepts_any_chat(db):
    db.add(Agent(id="open-agent", name="Open Agent", enabled=True))
    db.add(
        ChannelConfig(
            id="chan-open",
            platform=PLATFORM,
            agent_id="open-agent",
            encrypted_bot_token="x",
            enabled=True,
            extra_config=None,
        )
    )
    await db.commit()
    assert (
        await svc.validate_result_destination(
            db,
            "open-agent",
            {"channel_config_id": "chan-open", "chat_id": "any-chat"},
        )
        is None
    )


# --- _deliver_result ------------------------------------------------------------


async def _seed_occurrence(
    db, *, with_answer: bool = True, destination: dict | None = None
) -> ScheduleOccurrence:
    await _seed_run(db)
    sched = Schedule(agent_id=AGENT_ID, name="s", enabled=True)
    db.add(sched)
    await db.flush()
    cfg = {
        "trigger": {"kind": "interval", "every_seconds": 3600},
        "task_prompt": "report",
        "result_destination": destination or {"channel_config_id": "chan-1", "chat_id": CHAT},
    }
    rev = await svc.write_revision(db, sched, cfg)
    if with_answer:
        db.add(Message(run_id="r1", role="assistant", content="the report", seq=1))
    occ = ScheduleOccurrence(
        id="occ-1",
        schedule_id=sched.id,
        revision_id=rev.id,
        run_id="r1",
        scheduled_for=datetime.now(UTC),
        status="completed",
    )
    db.add(occ)
    await db.commit()
    return occ


@pytest.mark.asyncio
async def test_deliver_result_sends_final_answer(db, env):
    occ = await _seed_occurrence(db)
    await svc._deliver_result("occ-1")
    await db.refresh(occ)
    assert occ.delivery_status == "sent"
    assert occ.delivery_error is None
    assert len(env.delivered) == 1
    assert env.delivered[0].chat_id == CHAT
    assert env.delivered[0].text == "the report"


@pytest.mark.asyncio
async def test_deliver_result_carries_explicit_thread_reply_address(db, env):
    reply_address = {"chat_id": CHAT, "thread_id": "topic-9"}
    occ = await _seed_occurrence(
        db,
        destination={
            "channel_config_id": "chan-1",
            "chat_id": CHAT,
            "reply_address": reply_address,
        },
    )
    await svc._deliver_result("occ-1")
    await db.refresh(occ)
    assert occ.delivery_status == "sent"
    assert env.delivered[0].chat_id == CHAT
    assert env.delivered[0].reply_address == reply_address


@pytest.mark.asyncio
async def test_deliver_result_legacy_destination_has_no_reply_address(db, env):
    await _seed_occurrence(db)
    await svc._deliver_result("occ-1")
    assert env.delivered[0].reply_address is None


@pytest.mark.asyncio
async def test_deliver_result_slack_open_channel_fails_closed(db, env):
    db.add(
        ChannelConfig(
            id="chan-slack-open",
            platform="slack",
            agent_id=AGENT_ID,
            encrypted_bot_token="x",
            enabled=True,
            extra_config=None,
        )
    )
    await db.commit()
    _active_channels[("slack", AGENT_ID)] = env
    try:
        occ = await _seed_occurrence(
            db,
            destination={"channel_config_id": "chan-slack-open", "chat_id": "C123"},
        )
        await svc._deliver_result("occ-1")
    finally:
        _active_channels.pop(("slack", AGENT_ID), None)
    await db.refresh(occ)
    assert occ.delivery_status == "failed"
    assert "explicitly allowed" in occ.delivery_error
    assert env.delivered == []


@pytest.mark.asyncio
async def test_deliver_result_fails_without_answer(db, env):
    occ = await _seed_occurrence(db, with_answer=False)
    await svc._deliver_result("occ-1")
    await db.refresh(occ)
    assert occ.delivery_status == "failed"
    assert "no result text" in occ.delivery_error
    assert env.delivered == []


@pytest.mark.asyncio
async def test_deliver_result_fails_when_channel_disconnected(db, env, monkeypatch):
    occ = await _seed_occurrence(db)
    _active_channels.pop((PLATFORM, AGENT_ID))
    await svc._deliver_result("occ-1")
    await db.refresh(occ)
    assert occ.delivery_status == "failed"
    assert "not connected" in occ.delivery_error


@pytest.mark.asyncio
async def test_deliver_result_skips_without_destination(db, env):
    await _seed_run(db)
    sched = Schedule(agent_id=AGENT_ID, name="s", enabled=True)
    db.add(sched)
    await db.flush()
    rev = await svc.write_revision(
        db, sched, {"trigger": {"kind": "interval", "every_seconds": 60}}
    )
    occ = ScheduleOccurrence(
        id="occ-2",
        schedule_id=sched.id,
        revision_id=rev.id,
        run_id="r1",
        scheduled_for=datetime.now(UTC),
        status="completed",
    )
    db.add(occ)
    await db.commit()
    await svc._deliver_result("occ-2")
    await db.refresh(occ)
    assert occ.delivery_status is None
    assert env.delivered == []


@pytest.mark.asyncio
async def test_deliver_result_rejects_chat_removed_from_allowlist(db, env):
    """Creation-time validation is not enough — the chat may be delisted
    afterwards. Dispatch must re-check the channel's current policy."""
    occ = await _seed_occurrence(db)
    cfg = await db.get(ChannelConfig, "chan-1")
    cfg.extra_config = json.dumps({"allowed_chat_ids": [OTHER_CHAT]})
    await db.commit()

    await svc._deliver_result("occ-1")
    await db.refresh(occ)
    assert occ.delivery_status == "failed"
    assert "allow-list" in occ.delivery_error
    assert env.delivered == []


@pytest.mark.asyncio
async def test_deliver_result_claim_sends_once_and_resend_reclaims(db, env):
    occ = await _seed_occurrence(db)
    # Two concurrent dispatches — exactly one may claim and send.
    await asyncio.gather(svc._deliver_result("occ-1"), svc._deliver_result("occ-1"))
    await db.refresh(occ)
    assert occ.delivery_status == "sent"
    assert len(env.delivered) == 1

    # The automatic path never re-claims a settled delivery.
    await svc._deliver_result("occ-1")
    assert len(env.delivered) == 1

    # Explicit resend may.
    await svc._deliver_result("occ-1", resend=True)
    assert len(env.delivered) == 2


@pytest.mark.asyncio
async def test_deliver_result_does_not_steal_inflight_claim(db, env):
    occ = await _seed_occurrence(db)
    occ.delivery_status = "sending"
    await db.commit()

    await svc._deliver_result("occ-1")
    await svc._deliver_result("occ-1", resend=True)
    assert env.delivered == []
    await db.refresh(occ)
    assert occ.delivery_status == "sending"


@pytest.mark.asyncio
async def test_deliver_result_sends_complete_answer(db, env):
    """Long reports must reach the adapter whole — chunking is the
    adapter's job, not a silent 3900-char slice."""
    await _seed_occurrence(db)
    msg = await db.scalar(select(Message).where(Message.run_id == "r1"))
    answer = "y" * 5000 + "TAIL"
    msg.content = answer
    await db.commit()

    await svc._deliver_result("occ-1")
    assert env.delivered[0].text == answer


@pytest.mark.asyncio
async def test_deliver_result_pre_claim_error_cannot_settle(db, env, monkeypatch):
    """An invocation that fails before acquiring the claim must not touch
    another sender's active 'sending' claim."""
    occ = await _seed_occurrence(db)
    occ.delivery_status = "sending"
    await db.commit()

    def _boom(rev):
        raise RuntimeError("revision config exploded")

    monkeypatch.setattr(svc, "_rev_config", _boom)
    await svc._deliver_result("occ-1")
    await svc._deliver_result("occ-1", resend=True)

    await db.refresh(occ)
    assert occ.delivery_status == "sending"
    assert env.delivered == []


@pytest.mark.asyncio
async def test_deliver_result_cancelled_claim_settles_uncertain(db, env, monkeypatch):
    """The claim holder's own cancellation settles its claim to uncertain —
    the send may have reached the provider."""
    occ = await _seed_occurrence(db)

    async def _cancel(outbound):
        raise asyncio.CancelledError()

    monkeypatch.setattr(env, "deliver", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await svc._deliver_result("occ-1")

    await db.refresh(occ)
    assert occ.delivery_status == "uncertain"
    assert env.delivered == []


@pytest.mark.asyncio
async def test_channel_chats_survives_session_history(db, env):
    """ChannelChatOut.last_active is a datetime — the picker endpoint must
    not raise a Pydantic ValidationError once a chat has session history."""
    from agentos.api.channels import list_channel_chats

    db.add(Contact(id="c-tg", channel=PLATFORM, bot_id=AGENT_ID, external_user_id=CHAT))
    db.add(
        Session(
            id="s-tg",
            agent_id=AGENT_ID,
            contact_id="c-tg",
            channel=PLATFORM,
            external_user_id=CHAT,
        )
    )
    await db.commit()

    out = await list_channel_chats("chan-1", db, None)
    chats = {c.chat_id: c for c in out["chats"]}
    assert chats[CHAT].last_active is not None
    assert chats[CHAT].model_dump()["last_active"] is not None


@pytest.mark.asyncio
async def test_channel_chats_returns_distinct_thread_reply_addresses(db, env):
    from agentos.api.channels import list_channel_chats

    db.add(Contact(id="c-picker", channel=PLATFORM, bot_id=AGENT_ID, external_user_id=CHAT))
    db.add(
        Session(
            id="s-picker",
            agent_id=AGENT_ID,
            contact_id="c-picker",
            channel=PLATFORM,
            external_user_id=CHAT,
        )
    )
    for run_id, thread_id in (("r-picker-a", "topic-a"), ("r-picker-b", "topic-b")):
        db.add(
            Run(
                id=run_id,
                session_id="s-picker",
                contact_id="c-picker",
                agent_id=AGENT_ID,
                status="completed",
                trigger="user_message",
                reply_address=json.dumps({"chat_id": CHAT, "thread_id": thread_id}),
            )
        )
    await db.commit()

    out = await list_channel_chats("chan-1", db, None)
    rows = [
        c
        for c in out["chats"]
        if c.chat_id == CHAT and c.reply_address and c.reply_address.get("thread_id")
    ]
    assert {c.reply_address["thread_id"] for c in rows} == {"topic-a", "topic-b"}
    assert all(c.reply_address["chat_id"] == CHAT for c in rows)
    assert all(c.chat_id == CHAT for c in rows)


# --- channel decision commands ---------------------------------------------------


class _Inbound:
    def __init__(
        self,
        text: str,
        chat_id: str = CHAT,
        *,
        actor_id: str | None = None,
        conversation_key: str | None = None,
        reply_address: dict | None = None,
    ):
        self.text = text
        self.external_user_id = chat_id
        self.session_id = "s1"
        self.message_id = "m1"
        self.actor_id = actor_id
        self.conversation_key = conversation_key
        self.reply_address = reply_address


@pytest.mark.asyncio
async def test_decision_ignores_normal_text(db, env):
    assert (
        await try_channel_decision(
            platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text="hello there"
        )
        is None
    )


@pytest.mark.asyncio
async def test_decision_rejects_chat_outside_allowlist(db, env):
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=OUTSIDER_CHAT, text="approve abc12345"
    )
    assert "cannot send decisions" in reply


@pytest.mark.asyncio
async def test_decision_allows_any_chat_on_open_channel(db, monkeypatch):
    db.add(
        ChannelConfig(
            id="chan-open",
            platform=PLATFORM,
            agent_id="open-agent",
            encrypted_bot_token="x",
            enabled=True,
            extra_config=None,  # open channel — no allow-list
        )
    )
    db.add(Agent(id="open-agent", name="Open Agent", enabled=True))
    await db.commit()
    channel = _FakeChannel("open-agent")
    channel.channel_config_id = "chan-open"
    monkeypatch.setitem(_active_channels, (PLATFORM, "open-agent"), channel)
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id="open-agent", chat_id="stranger", text="approve deadbeef"
    )
    assert "cannot send decisions" not in reply


@pytest.mark.asyncio
async def test_decision_approve_resolves_pending(db, env):
    await _seed_run(db)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-1",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})

    ref = decision_ref(approval.id)
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text=f"approve {ref}"
    )
    assert "approved" in reply

    await db.refresh(approval)
    assert approval.status == "approved"
    assert approval.decided_by == f"{PLATFORM}:{CHAT}"

    # Duplicate command reports the recorded outcome — never re-decides.
    reply2 = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text=f"reject {ref}"
    )
    assert "already approved" in reply2
    await db.refresh(approval)
    assert approval.status == "approved"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_decision_records_verified_actor_when_available(db, env):
    await _seed_run(db, session_channel=PLATFORM)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-actor",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})

    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {approval.id[:8]}",
        actor_id="platform-user-99",
    )
    assert reply is not None and reply.startswith("Approval")
    await db.refresh(approval)
    assert approval.decided_by == f"{PLATFORM}:platform-user-99"
    approval_registry.cleanup(approval.id)


async def _seed_scoped_channel_run(
    db,
    *,
    suffix: str,
    conversation_key: str,
    thread_id: str | None = None,
) -> tuple[Run, Session]:
    contact = Contact(
        id=f"c-{suffix}",
        channel=PLATFORM,
        bot_id=AGENT_ID,
        external_user_id=CHAT,
    )
    reply = {"chat_id": CHAT}
    if thread_id:
        reply["thread_id"] = thread_id
    session = Session(
        id=f"s-{suffix}",
        agent_id=AGENT_ID,
        contact_id=contact.id,
        channel=PLATFORM,
        external_user_id=CHAT,
        channel_config_id="chan-1",
        conversation_key=conversation_key,
        reply_address=json.dumps(reply),
    )
    run = Run(
        id=f"r-{suffix}",
        session_id=session.id,
        contact_id=contact.id,
        agent_id=AGENT_ID,
        status="awaiting_approval",
        trigger="user_message",
        channel_config_id="chan-1",
        conversation_key=conversation_key,
        reply_address=json.dumps(reply),
    )
    db.add_all([contact, session, run])
    await db.commit()
    return run, session


async def _add_pending_approval(db, run_id: str, suffix: str) -> ApprovalRequest:
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id=run_id,
        call_id=f"call-{suffix}",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})
    return approval


@pytest.mark.asyncio
async def test_thread_scoped_decision_resolves_only_in_same_thread(db, env):
    key = f"{PLATFORM}:chan-1:{CHAT}:root-1"
    run, _session = await _seed_scoped_channel_run(
        db, suffix="thread-match", conversation_key=key, thread_id="root-1"
    )
    approval = await _add_pending_approval(db, run.id, "thread-match")
    ref = decision_ref(approval.id)

    cross_thread = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {ref}",
        conversation_key=key,
        reply_address={"chat_id": CHAT, "thread_id": "root-2"},
    )
    assert "No approval matching" in cross_thread
    await db.refresh(approval)
    assert approval.status == "pending"

    same_thread = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {ref}",
        conversation_key=key,
        reply_address={"chat_id": CHAT, "thread_id": "root-1"},
    )
    assert "approved" in same_thread
    await db.refresh(approval)
    assert approval.status == "approved"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_root_decision_does_not_inherit_newer_session_thread(db, env):
    key = f"{PLATFORM}:chan-1:{CHAT}"
    run, session = await _seed_scoped_channel_run(
        db, suffix="root-stable", conversation_key=key, thread_id=None
    )
    session.reply_address = json.dumps({"chat_id": CHAT, "thread_id": "newer-thread"})
    await db.commit()
    approval = await _add_pending_approval(db, run.id, "root-stable")
    ref = decision_ref(approval.id)

    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {ref}",
        conversation_key=key,
        reply_address={"chat_id": CHAT},
    )
    assert "approved" in reply
    await db.refresh(approval)
    assert approval.status == "approved"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_decision_reference_does_not_escape_conversation_or_workspace_scope(db, env):
    key = "slack:chan-1:T1:C1:root-1"
    run, _session = await _seed_scoped_channel_run(
        db, suffix="scope-escape", conversation_key=key, thread_id="root-1"
    )
    approval = await _add_pending_approval(db, run.id, "scope-escape")
    ref = decision_ref(approval.id)

    for bad_key, bad_reply in (
        ("slack:chan-1:T2:C1:root-1", {"chat_id": CHAT, "thread_id": "root-1"}),
        ("slack:chan-1:T1:C2:root-1", {"chat_id": CHAT, "thread_id": "root-1"}),
        ("slack:chan-1:T1:C1:root-9", {"chat_id": CHAT, "thread_id": "root-9"}),
    ):
        reply = await try_channel_decision(
            platform=PLATFORM,
            agent_id=AGENT_ID,
            chat_id=CHAT,
            text=f"reject {ref}",
            conversation_key=bad_key,
            reply_address=bad_reply,
        )
        assert "No approval matching" in reply
        await db.refresh(approval)
        assert approval.status == "pending"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_thread_scoped_answer_resolves_only_in_same_thread(db, env):
    key = f"{PLATFORM}:chan-1:{CHAT}:root-answer"
    run, _session = await _seed_scoped_channel_run(
        db, suffix="answer-thread", conversation_key=key, thread_id="root-answer"
    )
    elicitation = ElicitationRequest(
        id=str(uuid.uuid4()),
        run_id=run.id,
        call_id="call-answer-thread",
        question="Which market?",
        status="pending",
    )
    db.add(elicitation)
    await db.commit()
    elicitation_registry.register(elicitation.id)
    ref = decision_ref(elicitation.id)

    cross = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"answer {ref} Vietnam",
        conversation_key=key,
        reply_address={"chat_id": CHAT},
    )
    assert "No question matching" in cross
    await db.refresh(elicitation)
    assert elicitation.status == "pending"

    same = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"answer {ref} Vietnam",
        conversation_key=key,
        reply_address={"chat_id": CHAT, "thread_id": "root-answer"},
    )
    assert "accepted" in same
    await db.refresh(elicitation)
    assert elicitation.status == "answered"
    elicitation_registry.cleanup(elicitation.id)


@pytest.mark.asyncio
async def test_reply_only_scope_does_not_cross_chats(db, env):
    await _seed_run(db, session_channel=PLATFORM)
    approval = await _add_pending_approval(db, "r1", "reply-only-scope")
    ref = decision_ref(approval.id)

    cross_chat = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=OTHER_CHAT,
        text=f"approve {ref}",
        reply_address={"chat_id": OTHER_CHAT},
    )
    assert "No approval matching" in cross_chat
    await db.refresh(approval)
    assert approval.status == "pending"

    same_chat = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {ref}",
        reply_address={"chat_id": CHAT},
    )
    assert "approved" in same_chat
    await db.refresh(approval)
    assert approval.status == "approved"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_scoped_channel_decision_cannot_resolve_dashboard_or_unscoped_run(db, env):
    await _seed_run(db)  # legacy/session-less shape: no channel or conversation key
    approval = await _add_pending_approval(db, "r1", "dashboard-scope")
    ref = decision_ref(approval.id)

    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {ref}",
        conversation_key=f"{PLATFORM}:chan-1:{CHAT}",
        reply_address={"chat_id": CHAT},
    )
    assert "No approval matching" in reply
    await db.refresh(approval)
    assert approval.status == "pending"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_decision_revalidates_current_channel_config(db, env):
    await _seed_run(db)
    approval = await _add_pending_approval(db, "r1", "config-revalidation")
    cfg = await db.get(ChannelConfig, "chan-1")
    cfg.extra_config = json.dumps({"allowed_chat_ids": [OTHER_CHAT]})
    await db.commit()

    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {decision_ref(approval.id)}",
    )
    assert "cannot send decisions" in reply
    await db.refresh(approval)
    assert approval.status == "pending"

    cfg.extra_config = json.dumps({"allowed_chat_ids": [CHAT]})
    cfg.enabled = False
    await db.commit()
    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"approve {decision_ref(approval.id)}",
    )
    assert "cannot send decisions" in reply
    await db.refresh(approval)
    assert approval.status == "pending"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_decision_revalidates_authority_after_thread_lookup(db, env, monkeypatch):
    await _seed_run(db)
    approval = await _add_pending_approval(db, "r1", "decision-authority-race")
    cfg = await db.get(ChannelConfig, "chan-1")
    cfg.extra_config = json.dumps({"allowed_chat_ids": ["parent-1"]})
    await db.commit()

    async def verifier(chat_id, allowed):
        cfg.enabled = False
        await db.commit()
        _active_channels.pop((PLATFORM, AGENT_ID), None)
        return True

    monkeypatch.setattr(env, "chat_allowed_verified", verifier)

    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id="thread-1",
        text=f"approve {decision_ref(approval.id)}",
    )

    assert "cannot send decisions" in reply
    await db.refresh(approval)
    assert approval.status == "pending"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_notify_pending_decision_revalidates_before_prompt(db, env, monkeypatch):
    from agentos.channels.decisions import notify_pending_decision

    await _seed_run(db, session_channel=PLATFORM)
    cfg = await db.get(ChannelConfig, "chan-1")
    cfg.extra_config = json.dumps({"allowed_chat_ids": ["parent-1"]})
    await db.commit()

    async def verifier(chat_id, allowed):
        cfg.enabled = False
        await db.commit()
        _active_channels.pop((PLATFORM, AGENT_ID), None)
        return True

    monkeypatch.setattr(env, "chat_allowed_verified", verifier)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-notify-race",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()

    await notify_pending_decision(run_id="r1", request_id=approval.id, kind="approval")

    assert env.delivered == []


@pytest.mark.asyncio
async def test_decision_bypasses_queued_admissions_without_new_run(db, env, monkeypatch):
    """D05: a waiting run remains resolvable while ordinary work is queued.

    The first ordinary admission is already leased (the lane is busy), a
    second is accepted behind it, and the deterministic decision still
    resolves immediately without entering admission or creating another run.
    """
    run, _session = await _seed_run(db, session_channel=PLATFORM)
    run.status = "awaiting_approval"
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id=run.id,
        call_id="call-bypass",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})

    key = f"{PLATFORM}:chan-1:{CHAT}"
    for i in range(2):
        row, duplicate = await admit(
            platform=PLATFORM,
            channel_config_id="chan-1",
            agent_id=AGENT_ID,
            conversation_key=key,
            actor_id="actor-1",
            event_id=f"ordinary-{i}",
            dedup_key=f"ordinary-{i}",
            payload={"chat_id": CHAT, "message_id": f"m-{i}", "text": "ordinary"},
        )
        assert row is not None and duplicate is False
    claimed = await claim_next(key)
    assert claimed is not None and claimed.state == "processing"

    admission_calls = []

    def forbidden_admit_and_drain(**kwargs):
        admission_calls.append(kwargs)
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(admission_module, "admit_and_drain", forbidden_admit_and_drain)

    channel = TelegramChannel("token", AGENT_ID)
    channel.channel_config_id = "chan-1"
    ref = decision_ref(approval.id)
    before_runs = len((await db.execute(select(Run))).scalars().all())

    await channel._process_update(
        {
            "update_id": 999,
            "message": {
                "message_id": 999,
                "chat": {"id": CHAT},
                "from": {"id": 111},
                "text": f"approve {ref}",
            },
        }
    )

    await db.refresh(approval)
    assert approval.status == "approved"
    assert env.delivered and "approved" in env.delivered[0].text
    assert admission_calls == []
    assert len((await db.execute(select(Run))).scalars().all()) == before_runs
    states = [row.state for row in (await db.execute(select(ChannelAdmission))).scalars().all()]
    assert states == ["processing", "accepted"]
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_media_caption_cannot_authorize_decision(db, env, monkeypatch):
    run, _session = await _seed_run(db, session_channel=PLATFORM)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id=run.id,
        call_id="call-caption",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})

    admission_calls = []

    def fake_admit_and_drain(**kwargs):
        admission_calls.append(kwargs)
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(admission_module, "admit_and_drain", fake_admit_and_drain)
    channel = TelegramChannel("token", AGENT_ID)
    channel.channel_config_id = "chan-1"

    await channel._process_update(
        {
            "update_id": 1000,
            "message": {
                "message_id": 1000,
                "chat": {"id": CHAT},
                "from": {"id": 111},
                "caption": f"approve {decision_ref(approval.id)}",
                "photo": [
                    {
                        "file_id": "photo-file",
                        "file_unique_id": "photo-unique",
                        "width": 90,
                        "height": 90,
                        "file_size": 100,
                    }
                ],
            },
        }
    )

    await db.refresh(approval)
    assert approval.status == "pending"
    assert admission_calls
    assert not env.delivered
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_decision_reject_pending(db, env):
    await _seed_run(db)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-2",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})

    ref = decision_ref(approval.id)
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text=f"reject {ref}"
    )
    assert "rejected" in reply
    await db.refresh(approval)
    assert approval.status == "rejected"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_decision_answer_elicitation(db, env):
    await _seed_run(db)
    elicitation = ElicitationRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-3",
        question="Which market?",
        options=json.dumps([{"label": "VN"}, {"label": "US"}]),
        status="pending",
    )
    db.add(elicitation)
    await db.commit()
    elicitation_registry.register(elicitation.id)

    ref = decision_ref(elicitation.id)
    reply = await try_channel_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        chat_id=CHAT,
        text=f"answer {ref} Vietnam",
    )
    assert "accepted" in reply
    await db.refresh(elicitation)
    assert elicitation.status == "answered"
    assert elicitation.response == "Vietnam"
    elicitation_registry.cleanup(elicitation.id)


@pytest.mark.asyncio
async def test_decision_usage_errors(db, env):
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text="answer abc12345"
    )
    assert "Usage" in reply
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text="approve abc12345 extra"
    )
    assert "Usage" in reply
    reply = await try_channel_decision(
        platform=PLATFORM, agent_id=AGENT_ID, chat_id=CHAT, text="approve deadbeef"
    )
    assert "No approval" in reply


@pytest.mark.asyncio
async def test_maybe_handle_decision_propagates_inbound_actor(db, env):
    await _seed_run(db, session_channel=PLATFORM)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-inbound-actor",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()
    approval_registry.register(approval.id, session_id="s1", capability="terminal", args={})

    consumed = await maybe_handle_decision(
        platform=PLATFORM,
        agent_id=AGENT_ID,
        inbound=_Inbound(
            f"approve {approval.id[:8]}",
            actor_id="inbound-user-7",
            conversation_key=f"{PLATFORM}:chan-1:{CHAT}",
            reply_address={"chat_id": CHAT},
        ),
    )
    assert consumed is True
    await db.refresh(approval)
    assert approval.decided_by == f"{PLATFORM}:inbound-user-7"
    approval_registry.cleanup(approval.id)


@pytest.mark.asyncio
async def test_maybe_handle_decision_delivers_reply(db, env):
    consumed = await maybe_handle_decision(
        platform=PLATFORM, agent_id=AGENT_ID, inbound=_Inbound("approve deadbeef")
    )
    assert consumed is True
    assert len(env.delivered) == 1
    assert "No approval" in env.delivered[0].text

    consumed = await maybe_handle_decision(
        platform=PLATFORM, agent_id=AGENT_ID, inbound=_Inbound("just chatting")
    )
    assert consumed is False
    assert len(env.delivered) == 1


@pytest.mark.asyncio
async def test_chatid_command_replies_with_chat_id(db, env):
    for text in ("chatid", "/chatid", "myid"):
        env.delivered.clear()
        consumed = await maybe_handle_decision(
            platform=PLATFORM, agent_id=AGENT_ID, inbound=_Inbound(text)
        )
        assert consumed is True
        assert len(env.delivered) == 1
        assert CHAT in env.delivered[0].text
        assert PLATFORM in env.delivered[0].text


# --- notify_pending_decision -----------------------------------------------------


@pytest.mark.asyncio
async def test_notify_pending_decision_posts_to_linked_chat(db, env):
    from agentos.channels.decisions import notify_pending_decision

    await _seed_run(db, session_channel=PLATFORM)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-9",
        capability_name="terminal",
        args='{"cmd": "rm -rf /tmp/x"}',
        status="pending",
    )
    db.add(approval)
    await db.commit()

    await notify_pending_decision(run_id="r1", request_id=approval.id, kind="approval")
    assert len(env.delivered) == 1
    text = env.delivered[0].text
    assert f"approve {decision_ref(approval.id)}" in text
    assert "terminal" in text


@pytest.mark.asyncio
async def test_notify_pending_decision_uses_session_reply_address(db, env):
    from agentos.channels.decisions import notify_pending_decision

    await _seed_run(db, session_channel=PLATFORM)
    session = await db.get(Session, "s1")
    session.reply_address = json.dumps(
        {"chat_id": CHAT, "thread_id": "topic-7", "reply_to_message_id": "m-9"}
    )
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-thread",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()

    await notify_pending_decision(run_id="r1", request_id=approval.id, kind="approval")

    assert env.delivered[0].chat_id == CHAT
    assert env.delivered[0].reply_address == {
        "chat_id": CHAT,
        "thread_id": "topic-7",
        "reply_to_message_id": "m-9",
    }


@pytest.mark.asyncio
async def test_notify_pending_decision_uses_platform_thread_verifier(db, env, monkeypatch):
    from agentos.channels.decisions import notify_pending_decision

    cfg = await db.get(ChannelConfig, "chan-1")
    cfg.extra_config = json.dumps({"allowed_chat_ids": ["parent-1"]})
    await _seed_run(db, session_channel=PLATFORM)

    async def verifier(chat_id, allowed):
        return chat_id == CHAT and "parent-1" in allowed

    monkeypatch.setattr(env, "chat_allowed_verified", verifier)
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r1",
        call_id="call-thread-verified",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()

    await notify_pending_decision(run_id="r1", request_id=approval.id, kind="approval")

    assert len(env.delivered) == 1


@pytest.mark.asyncio
async def test_notify_pending_decision_skips_undecidable_chat(db, env):
    from agentos.channels.decisions import notify_pending_decision

    # Session chat is outside the allow-list — it could never have created a
    # session in practice, but the gate must still fail closed.
    contact = Contact(id="c2", channel=PLATFORM, bot_id=AGENT_ID, external_user_id=OUTSIDER_CHAT)
    session = Session(
        id="s2",
        agent_id=AGENT_ID,
        contact_id="c2",
        channel=PLATFORM,
        external_user_id=OUTSIDER_CHAT,
    )
    run = Run(
        id="r2",
        session_id="s2",
        contact_id="c2",
        agent_id=AGENT_ID,
        status="running",
        trigger="user_message",
    )
    db.add_all([contact, session, run])
    approval = ApprovalRequest(
        id=str(uuid.uuid4()),
        run_id="r2",
        call_id="call-10",
        capability_name="terminal",
        args="{}",
        status="pending",
    )
    db.add(approval)
    await db.commit()

    await notify_pending_decision(run_id="r2", request_id=approval.id, kind="approval")
    assert env.delivered == []


# --- prompt formatting ------------------------------------------------------------


def test_format_approval_prompt_includes_ref_and_deadline():
    approval = ApprovalRequest(
        id="abcdef12-0000",
        run_id="r",
        call_id="c",
        capability_name="terminal",
        args="{}",
        status="pending",
        deadline_at=datetime(2030, 1, 1, tzinfo=UTC),
    )
    text = format_approval_prompt(approval, '{"cmd": "ls"}')
    assert "Approval abcdef12" in text
    assert "terminal" in text
    assert "approve abcdef12" in text
    assert "Expires" in text


def test_format_elicitation_prompt_lists_options():
    elicitation = ElicitationRequest(
        id="1234abcd-0000",
        run_id="r",
        call_id="c",
        question="Which market?",
        options=json.dumps([{"label": "VN"}, {"label": "US"}]),
        status="pending",
    )
    text = format_elicitation_prompt(elicitation)
    assert "Question 1234abcd" in text
    assert "VN / US" in text
    assert "answer 1234abcd" in text
