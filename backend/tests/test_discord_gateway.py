"""W3 Discord Gateway protocol, access and delivery regression coverage."""

import asyncio
import json
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from agentos.channels import admission
from agentos.channels import discord as discord_module
from agentos.channels.discord import (
    DISCORD_GATEWAY_INTENTS,
    DISCORD_GATEWAY_RECONNECT_CLOSE_CODE,
    DiscordAPIError,
    DiscordChannel,
    DiscordGatewayFatal,
    _GatewayInvalidSession,
    _GatewayReconnect,
)
from agentos.channels.registry import _active_channels
from agentos.models.channel_config import ChannelConfig
from agentos.secret_store import encrypt


class FakeWebSocket:
    def __init__(self, frames=()):
        self.frames = deque(json.dumps(frame) for frame in frames)
        self.sent = []
        self.closed = False
        self.close_code = None
        self.close_reason = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def recv(self):
        if self.frames:
            return self.frames.popleft()
        await asyncio.Future()

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self, code=1000, reason=""):
        self.closed = True
        self.close_code = code
        self.close_reason = reason


def _message(**overrides):
    data = {
        "id": "msg-1",
        "channel_id": "thread-1",
        "guild_id": "guild-1",
        "type": 0,
        "author": {"id": "user-1", "username": "alice", "bot": False},
        "content": "hello gateway",
        "attachments": [],
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_real_gateway_dispatch_normalizes_message_metadata():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"

    inbound = await ch.receive({"op": 0, "t": "MESSAGE_CREATE", "s": 42, "d": _message()})

    assert inbound is not None
    assert inbound.external_user_id == "thread-1"
    assert inbound.actor_id == "user-1"
    assert inbound.event_id == "msg-1"
    assert inbound.conversation_key == "discord:cfg-discord:guild-1:thread-1"
    assert inbound.reply_address["chat_id"] == "thread-1"
    assert inbound.reply_address["reply_to_message_id"] == "msg-1"


@pytest.mark.asyncio
async def test_gateway_message_filters_bot_webhook_own_and_system_messages():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.lifecycle_identity = {"id": "bot-1"}

    assert (
        await ch.receive(
            {"op": 0, "t": "MESSAGE_CREATE", "d": _message(author={"id": "u", "bot": True})}
        )
        is None
    )
    assert (
        await ch.receive({"op": 0, "t": "MESSAGE_CREATE", "d": _message(webhook_id="hook-1")})
        is None
    )
    assert (
        await ch.receive(
            {"op": 0, "t": "MESSAGE_CREATE", "d": _message(author={"id": "bot-1", "bot": False})}
        )
        is None
    )
    assert await ch.receive({"op": 0, "t": "MESSAGE_CREATE", "d": _message(type=18)}) is None
    assert await ch.receive({"op": 0, "t": "MESSAGE_UPDATE", "d": _message()}) is None


@pytest.mark.asyncio
async def test_malformed_gateway_message_shapes_are_dropped_not_admitted(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"
    admitted = []

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    assert await ch.receive({"op": 0, "t": "MESSAGE_CREATE", "d": []}) is None
    assert await ch.receive({"op": 0, "t": "MESSAGE_CREATE", "d": _message(author=[])}) is None
    assert (
        await ch.receive({"op": 0, "t": "MESSAGE_CREATE", "d": _message(attachments="bad")}) is None
    )
    await ch._process_gateway_message([])
    assert admitted == []


@pytest.mark.asyncio
async def test_gateway_connect_identifies_with_required_intents_and_ready_state(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ws = FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {
                "op": 0,
                "s": 7,
                "t": "READY",
                "d": {
                    "session_id": "session-1",
                    "resume_gateway_url": "wss://resume.example",
                    "user": {"id": "bot-1", "username": "CaberBot"},
                },
            },
        ]
    )
    urls = []

    async def fake_api(path, body=None):
        assert path == "/gateway/bot"
        return {"url": "wss://gateway.example", "session_start_limit": {"remaining": 10}}

    def fake_connect(url, **kwargs):
        urls.append((url, kwargs))
        return ws

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", fake_connect)

    task = asyncio.create_task(ch._gateway_connect_once())
    for _ in range(100):
        if ch.lifecycle_state == "ready":
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert ch.lifecycle_state == "ready"
    assert ch._gateway_session_id == "session-1"
    assert ch._gateway_resume_url == "wss://resume.example"
    assert ch._gateway_sequence == 7
    assert urls[0][0].startswith("wss://gateway.example/?v=10&encoding=json")
    identify = ws.sent[0]
    assert identify["op"] == 2
    assert identify["d"]["token"] == "token"
    assert identify["d"]["intents"] == DISCORD_GATEWAY_INTENTS == 37376


@pytest.mark.asyncio
async def test_new_gateway_connection_resets_stale_heartbeat_ack(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch._gateway_heartbeat_ack = False
    ws = FakeWebSocket([{"op": 10, "d": {"heartbeat_interval": 45000}}])

    async def fake_api(path, body=None):
        return {"url": "wss://gateway.example", "session_start_limit": {"remaining": 10}}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", lambda *a, **kw: ws)

    task = asyncio.create_task(ch._gateway_connect_once())
    for _ in range(100):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    assert ch._gateway_heartbeat_ack is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_gateway_resume_uses_session_and_sequence(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch._gateway_session_id = "session-1"
    ch._gateway_resume_url = "wss://resume.example"
    ch._gateway_sequence = 19
    ws = FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {"op": 0, "s": 20, "t": "RESUMED", "d": {}},
        ]
    )

    async def fake_api(path, body=None):
        return {"url": "wss://gateway.example", "session_start_limit": {"remaining": 10}}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", lambda *a, **kw: ws)

    task = asyncio.create_task(ch._gateway_connect_once())
    for _ in range(100):
        if ch.lifecycle_state == "ready":
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert ws.sent[0]["op"] == 6
    assert ws.sent[0]["d"] == {"token": "token", "session_id": "session-1", "seq": 19}
    assert ch._gateway_sequence == 20


@pytest.mark.asyncio
async def test_gateway_frame_tracking_reconnect_invalid_session_and_ack():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ws = FakeWebSocket()

    await ch._handle_gateway_frame({"op": 1, "s": 33}, ws)
    assert ws.sent[-1] == {"op": 1, "d": 33}
    assert ch._gateway_sequence == 33
    assert ch._gateway_heartbeat_ack is False

    await ch._handle_gateway_frame({"op": 11}, ws)
    assert ch._gateway_heartbeat_ack is True

    with pytest.raises(_GatewayReconnect):
        await ch._handle_gateway_frame({"op": 7, "d": None}, ws)

    with pytest.raises(_GatewayInvalidSession) as invalid:
        await ch._handle_gateway_frame({"op": 9, "d": False}, ws)
    assert invalid.value.resumable is False


@pytest.mark.asyncio
async def test_gateway_reconnect_opcode_closes_with_resumable_code(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ws = FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {
                "op": 0,
                "s": 8,
                "t": "READY",
                "d": {
                    "session_id": "session-1",
                    "resume_gateway_url": "wss://resume.example",
                    "user": {"id": "bot-1"},
                },
            },
            {"op": 7, "d": None},
        ]
    )

    async def fake_api(path, body=None):
        return {"url": "wss://gateway.example", "session_start_limit": {"remaining": 10}}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", lambda *a, **kw: ws)

    with pytest.raises(_GatewayReconnect):
        await ch._gateway_connect_once()

    assert ws.close_code == DISCORD_GATEWAY_RECONNECT_CLOSE_CODE
    assert ch._gateway_session_id == "session-1"


@pytest.mark.asyncio
async def test_gateway_ingress_overflow_closes_with_resumable_code(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch._gateway_ingress_queue = asyncio.Queue(maxsize=1)
    ch._gateway_ingress_queue.put_nowait({"id": "blocked"})
    ch._gateway_ingress_task = asyncio.create_task(asyncio.Event().wait())
    ws = FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {"op": 0, "s": 9, "t": "MESSAGE_CREATE", "d": _message(id="overflow")},
        ]
    )

    async def fake_api(path, body=None):
        return {"url": "wss://gateway.example", "session_start_limit": {"remaining": 10}}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", lambda *a, **kw: ws)

    try:
        with pytest.raises(_GatewayReconnect, match="backlog is full"):
            await ch._gateway_connect_once()
        assert ws.close_code == DISCORD_GATEWAY_RECONNECT_CLOSE_CODE
        assert ch._gateway_sequence is None
    finally:
        ch._gateway_ingress_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ch._gateway_ingress_task
        ch._gateway_ingress_task = None
        ch._gateway_ingress_queue = None


@pytest.mark.asyncio
async def test_heartbeat_ack_timeout_closes_zombie_connection(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ws = FakeWebSocket()
    monkeypatch.setattr("agentos.channels.discord.random.random", lambda: 0.0)

    await ch._gateway_heartbeat_loop(ws, 0.01)

    assert ws.sent[0]["op"] == 1
    assert ws.closed is True
    assert ws.close_code == 1008
    assert "heartbeat" in ws.close_reason


@pytest.mark.asyncio
async def test_gateway_ingress_preserves_socket_order(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    queue = asyncio.Queue()
    ch._gateway_ingress_queue = queue
    release_first = asyncio.Event()
    started = []
    finished = []

    async def fake_process(data):
        started.append(data["id"])
        if data["id"] == "msg-1":
            await release_first.wait()
        finished.append(data["id"])

    monkeypatch.setattr(ch, "_process_gateway_message", fake_process)
    ch._gateway_ingress_task = asyncio.create_task(ch._gateway_ingress_loop())
    try:
        ws = FakeWebSocket()
        await ch._handle_gateway_frame(
            {"op": 0, "t": "MESSAGE_CREATE", "s": 1, "d": _message(id="msg-1")}, ws
        )
        await ch._handle_gateway_frame(
            {"op": 0, "t": "MESSAGE_CREATE", "s": 2, "d": _message(id="msg-2")}, ws
        )
        for _ in range(10):
            await asyncio.sleep(0)
        assert started == ["msg-1"]
        release_first.set()
        await queue.join()
        assert finished == ["msg-1", "msg-2"]
        assert ch._gateway_sequence == 2
    finally:
        ch._gateway_ingress_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ch._gateway_ingress_task


@pytest.mark.asyncio
async def test_full_gateway_ingress_reconnects_before_advancing_sequence(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    queue = asyncio.Queue(maxsize=1)
    ch._gateway_ingress_queue = queue
    ch._gateway_sequence = 10
    release_first = asyncio.Event()

    async def fake_process(data):
        if data["id"] == "msg-1":
            await release_first.wait()

    monkeypatch.setattr(ch, "_process_gateway_message", fake_process)
    ch._gateway_ingress_task = asyncio.create_task(ch._gateway_ingress_loop())
    try:
        ws = FakeWebSocket()
        await ch._handle_gateway_frame(
            {"op": 0, "t": "MESSAGE_CREATE", "s": 11, "d": _message(id="msg-1")}, ws
        )
        for _ in range(5):
            await asyncio.sleep(0)
        await ch._handle_gateway_frame(
            {"op": 0, "t": "MESSAGE_CREATE", "s": 12, "d": _message(id="msg-2")}, ws
        )
        with pytest.raises(_GatewayReconnect, match="backlog is full"):
            await ch._handle_gateway_frame(
                {"op": 0, "t": "MESSAGE_CREATE", "s": 13, "d": _message(id="msg-3")}, ws
            )
        assert ch._gateway_sequence == 12
    finally:
        release_first.set()
        ch._gateway_ingress_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ch._gateway_ingress_task


@pytest.mark.asyncio
async def test_legacy_webhook_mode_fails_visibly(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")

    async def handshake():
        raise AssertionError("legacy mode must fail before platform access")

    monkeypatch.setattr(ch, "handshake", handshake)
    await ch.start("webhook")

    assert ch.lifecycle_state == "error"
    assert "Gateway mode" in ch.lifecycle_error


def test_invalid_sequence_close_requires_fresh_identify():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    for code in (4007, 4009):
        exc = ConnectionClosedError(Close(code, "invalid or timed-out session"), None)

        error = ch._gateway_close_error(exc)

        assert isinstance(error, _GatewayInvalidSession)
        assert error.resumable is False


def test_fatal_gateway_close_has_actionable_intent_error():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    exc = ConnectionClosedError(Close(4014, "disallowed intents"), None)

    error = ch._gateway_close_error(exc)

    assert isinstance(error, DiscordGatewayFatal)
    assert "Message Content Intent" in str(error)


@pytest.mark.asyncio
async def test_over_count_attachments_fail_visibly_before_cdn_download(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    attachments = [
        {
            "url": f"https://cdn.discordapp.com/attachments/1/{index}/file.txt",
            "filename": f"file-{index}.txt",
            "content_type": "text/plain",
            "size": 1,
        }
        for index in range(9)
    ]
    inbound = await ch.receive(
        {"op": 0, "t": "MESSAGE_CREATE", "d": _message(content="", attachments=attachments)}
    )
    assert inbound is not None
    assert len(inbound.attachments) == 9

    async def forbidden_download(*args, **kwargs):
        raise AssertionError("CDN download must not start after count validation fails")

    monkeypatch.setattr("agentos.channels.discord.download_bounded", forbidden_download)
    await ch.materialize_attachments(inbound)

    assert inbound.attachments == []
    assert "at most 8 files" in (inbound.notice or "")


@pytest.mark.asyncio
async def test_malformed_attachment_items_are_skipped_without_crashing():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    inbound = await ch.receive(
        {
            "op": 0,
            "t": "MESSAGE_CREATE",
            "d": _message(
                attachments=[
                    {"url": "https://cdn.discordapp.com/a.txt", "size": "bad"},
                    {"url": {"bad": "shape"}, "size": 1},
                ]
            ),
        }
    )

    assert inbound is not None
    assert inbound.attachments is None


@pytest.mark.asyncio
async def test_thread_parent_allowance_is_verified_before_admission(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"
    ch.allowed_chat_ids = {"parent-1"}
    admitted = []
    api_paths = []

    async def fake_api(path, body=None):
        api_paths.append(path)
        return {"type": 11, "parent_id": "parent-1"}

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    await ch._process_gateway_message(_message())

    assert api_paths == ["/channels/thread-1"]
    assert len(admitted) == 1
    call = admitted[0]
    assert call["conversation_key"] == "discord:cfg-discord:guild-1:thread-1"
    assert call["dedup_key"] == "discord:cfg-discord:msg-1"
    assert call["payload"]["text"] == "hello gateway"


@pytest.mark.asyncio
async def test_wrong_thread_parent_and_lookup_failure_do_not_admit(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"
    ch.allowed_chat_ids = {"parent-1"}
    admitted = []

    async def fake_api(path, body=None):
        return {"type": 11, "parent_id": "parent-2"}

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)
    await ch._process_gateway_message(_message())
    assert admitted == []

    async def failing_api(path, body=None):
        raise RuntimeError("discord unavailable")

    monkeypatch.setattr(ch, "_call_api", failing_api)
    ch._thread_parent_cache.clear()
    await ch._process_gateway_message(_message(id="msg-2"))
    assert admitted == []


@pytest.mark.asyncio
async def test_admission_revalidation_uses_verified_thread_parent(db, monkeypatch):
    config = ChannelConfig(
        id="cfg-discord",
        platform="discord",
        agent_id="agent-1",
        encrypted_bot_token=encrypt("token"),
        enabled=True,
        mode="gateway",
        extra_config='{"allowed_chat_ids":["parent-1"]}',
    )
    db.add(config)
    await db.commit()
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"
    monkeypatch.setitem(_active_channels, ("discord", "agent-1"), ch)

    async def fake_api(path, body=None):
        return {"type": 11, "parent_id": "parent-1"}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    row = SimpleNamespace(
        channel_config_id="cfg-discord",
        platform="discord",
        agent_id="agent-1",
    )

    assert await admission._authorized_channel(row, "thread-1") is ch
    _active_channels.pop(("discord", "agent-1"), None)


@pytest.mark.asyncio
async def test_authorized_channel_revalidates_after_thread_lookup(db, monkeypatch):
    config = ChannelConfig(
        id="cfg-discord-race",
        platform="discord",
        agent_id="agent-race",
        encrypted_bot_token=encrypt("token"),
        enabled=True,
        mode="gateway",
        extra_config='{"allowed_chat_ids":["parent-1"]}',
    )
    db.add(config)
    await db.commit()
    ch = DiscordChannel(bot_token="token", agent_id="agent-race")
    ch.channel_config_id = "cfg-discord-race"
    monkeypatch.setitem(_active_channels, ("discord", "agent-race"), ch)

    async def fake_api(path, body=None):
        assert path == "/channels/thread-race"
        config.enabled = False
        await db.commit()
        _active_channels.pop(("discord", "agent-race"), None)
        return {"type": 11, "parent_id": "parent-1"}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    row = SimpleNamespace(
        channel_config_id="cfg-discord-race",
        platform="discord",
        agent_id="agent-race",
    )

    assert await admission._authorized_channel(row, "thread-race") is None


@pytest.mark.asyncio
async def test_thread_decision_access_uses_platform_verifier(db, monkeypatch):
    from agentos.channels.decisions import try_channel_decision

    config = ChannelConfig(
        id="cfg-discord",
        platform="discord",
        agent_id="agent-1",
        encrypted_bot_token=encrypt("token"),
        enabled=True,
        mode="gateway",
        extra_config='{"allowed_chat_ids":["parent-1"]}',
    )
    db.add(config)
    await db.commit()
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"
    verifier = AsyncMock(return_value=True)
    monkeypatch.setattr(ch, "chat_allowed_verified", verifier)
    monkeypatch.setitem(_active_channels, ("discord", "agent-1"), ch)

    reply = await try_channel_decision(
        platform="discord",
        agent_id="agent-1",
        chat_id="thread-1",
        text="approve abcd",
        conversation_key="discord:cfg-discord:guild-1:thread-1",
    )

    assert verifier.await_args.args == ("thread-1", {"parent-1"})
    assert reply == "No approval matching 'abcd'."
    _active_channels.pop(("discord", "agent-1"), None)


@pytest.mark.asyncio
async def test_delivery_reference_and_mentions_are_safe(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    calls = []

    async def fake_api(path, body):
        calls.append((path, body))
        return {"id": "reply-1"}

    monkeypatch.setattr(ch, "_call_api", fake_api)
    from agentos.channels.base import OutboundMessage

    result = await ch.deliver(
        OutboundMessage(
            session_id="s1",
            text="hello @everyone",
            chat_id="thread-1",
            reply_to_message_id="msg-1",
        )
    )

    assert result["success"] is True
    body = calls[0][1]
    assert body["message_reference"] == {"message_id": "msg-1", "fail_if_not_exists": False}
    assert body["allowed_mentions"] == {"parse": [], "replied_user": False}


@pytest.mark.asyncio
async def test_delivery_distinguishes_rejected_from_ambiguous(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    from agentos.channels.base import OutboundMessage

    monkeypatch.setattr(
        ch,
        "_call_api",
        AsyncMock(side_effect=DiscordAPIError(403, "Discord API 403: Missing Access")),
    )
    rejected = await ch.deliver(OutboundMessage(session_id="s", text="x", chat_id="c"))
    assert rejected["parts"][0]["status"] == "failed"
    assert rejected["uncertain"] is False

    monkeypatch.setattr(ch, "_call_api", AsyncMock(side_effect=TimeoutError("network timed out")))
    ambiguous = await ch.deliver(OutboundMessage(session_id="s", text="x", chat_id="c"))
    assert ambiguous["parts"][0]["status"] == "uncertain"
    assert ambiguous["uncertain"] is True


@pytest.mark.asyncio
async def test_discord_api_sends_required_user_agent(monkeypatch):
    seen = {}

    class FakeResponse:
        status_code = 200
        text = "{}"
        headers = {}

        def json(self):
            return {"id": "bot-1"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            seen["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(discord_module.httpx, "AsyncClient", FakeClient)
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")

    assert await ch._call_api("/users/@me") == {"id": "bot-1"}
    assert seen["headers"]["User-Agent"].startswith("DiscordBot (")


@pytest.mark.asyncio
async def test_legacy_discord_webhook_mode_is_honestly_unsupported():
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")

    await ch.start("webhook")

    assert ch.lifecycle_status()["state"] == "error"
    assert "switch this channel to Gateway mode" in ch.lifecycle_status()["error"]


@pytest.mark.asyncio
async def test_gateway_start_waits_for_ready_and_stop_releases_socket(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ws = FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {
                "op": 0,
                "s": 3,
                "t": "READY",
                "d": {
                    "session_id": "session-1",
                    "resume_gateway_url": "wss://resume.example",
                    "user": {"id": "bot-1", "username": "CaberBot"},
                },
            },
        ]
    )

    async def fake_api(path, body=None):
        if path == "/users/@me":
            return {"id": "bot-1", "username": "CaberBot"}
        if path == "/gateway/bot":
            return {"url": "wss://gateway.example", "session_start_limit": {"remaining": 10}}
        raise AssertionError(path)

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", lambda *a, **kw: ws)

    await asyncio.wait_for(ch.start("gateway"), timeout=2)
    assert ch.lifecycle_status()["ready"] is True

    await ch.stop()

    assert ch.lifecycle_status()["state"] == "disabled"
    assert ws.closed is True
    assert ws.close_code == 1000
    assert ch._gateway_task is None


@pytest.mark.asyncio
async def test_nonresumable_invalid_session_clears_resume_state_before_backoff(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch._gateway_session_id = "session-1"
    ch._gateway_resume_url = "wss://resume.example"
    ch._gateway_sequence = 44

    async def invalid_once():
        raise _GatewayInvalidSession(resumable=False)

    async def stop_at_backoff(delay):
        assert delay >= 1
        raise asyncio.CancelledError

    monkeypatch.setattr(ch, "_gateway_connect_once", invalid_once)
    monkeypatch.setattr(asyncio, "sleep", stop_at_backoff)

    with pytest.raises(asyncio.CancelledError):
        await ch._gateway_loop()

    assert ch._gateway_session_id == ""
    assert ch._gateway_resume_url == ""
    assert ch._gateway_sequence is None
    assert ch.lifecycle_state == "reconnecting"


@pytest.mark.asyncio
async def test_session_start_limit_is_backed_off_before_identify(monkeypatch):
    ch = DiscordChannel(bot_token="token", agent_id="agent-1")

    async def fake_api(path, body=None):
        return {
            "url": "wss://gateway.example",
            "session_start_limit": {"remaining": 0, "reset_after": 12000},
        }

    def forbidden_connect(*args, **kwargs):
        raise AssertionError("must not open a socket when no identify remains")

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr("agentos.channels.discord.websocket_connect", forbidden_connect)

    with pytest.raises(RuntimeError, match="session-start limit") as limited:
        await ch._gateway_connect_once()
    assert limited.value.retry_after == 12.0


@pytest.mark.asyncio
async def test_gateway_replay_uses_message_id_dedup(db, monkeypatch):
    from sqlalchemy import select

    from agentos.models.channel_admission import ChannelAdmission

    ch = DiscordChannel(bot_token="token", agent_id="agent-1")
    ch.channel_config_id = "cfg-discord"
    monkeypatch.setattr(admission, "poke_drain", lambda conversation_key, task_factory: None)

    await ch._process_gateway_message(_message())
    await ch._process_gateway_message(_message())

    rows = (await db.execute(select(ChannelAdmission))).scalars().all()
    assert len(rows) == 1
    assert rows[0].dedup_key == "discord:cfg-discord:msg-1"
    assert rows[0].conversation_key == "discord:cfg-discord:guild-1:thread-1"
