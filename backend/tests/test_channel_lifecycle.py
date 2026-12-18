"""D06 channel lifecycle states and registry ownership release (v0.2.10 W2.4)."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from agentos.channels.base import Channel
from agentos.channels.registry import (
    _active_channels,
    _listener_owners,
    list_active_channels,
    register_channel_class,
    reload_channel,
    remove_channel,
    stop_all_channels,
)
from agentos.models.channel_config import ChannelConfig
from agentos.secret_store import encrypt

PLATFORM = "lifecycle_fake"
AGENT = "lifecycle-agent"


class LifecycleFakeChannel(Channel):
    platform = PLATFORM
    created: list["LifecycleFakeChannel"] = []
    start_error: Exception | None = None

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        self.listener_started = False
        self.listener_stopped = False
        self.stop_started = False
        self.stop_blocker: asyncio.Event | None = None
        self.handshake_error: Exception | None = None
        LifecycleFakeChannel.created.append(self)

    async def handshake(self):
        if self.handshake_error:
            raise self.handshake_error
        return {"id": "bot-1", "username": "fakebot"}

    async def start_polling(self):
        if LifecycleFakeChannel.start_error:
            raise LifecycleFakeChannel.start_error
        self.listener_started = True

    async def stop_polling(self):
        self.stop_started = True
        if self.stop_blocker is not None:
            await self.stop_blocker.wait()
        self.listener_stopped = True

    async def receive(self, raw_payload):
        return None

    async def deliver(self, outbound):
        return {"success": True}


@pytest.fixture(autouse=True)
def cleanup():
    LifecycleFakeChannel.created.clear()
    LifecycleFakeChannel.start_error = None
    _listener_owners.clear()
    register_channel_class(PLATFORM, LifecycleFakeChannel)
    yield
    LifecycleFakeChannel.created.clear()
    LifecycleFakeChannel.start_error = None
    _active_channels.pop((PLATFORM, AGENT), None)
    _active_channels.pop((PLATFORM, "other-agent"), None)
    _listener_owners.clear()


@pytest.mark.asyncio
async def test_ready_requires_successful_handshake_before_listener():
    ch = LifecycleFakeChannel("secret-token", AGENT)
    ch.handshake_error = RuntimeError("bad secret-token")

    await ch.start("polling")

    status = ch.lifecycle_status()
    assert status["state"] == "error"
    assert status["ready"] is False
    assert ch.listener_started is False
    assert "secret-token" not in (status["error"] or "")
    assert "***" in (status["error"] or "")


def test_lifecycle_error_never_projects_blank_transport_failure():
    ch = LifecycleFakeChannel("secret-token", AGENT)
    try:
        raise ConnectionResetError(54, "Connection reset by peer")
    except ConnectionResetError as inner:
        outer = RuntimeError("")
        outer.__cause__ = inner

    projected = ch._redact_lifecycle_error(outer)

    assert projected
    assert "Connection reset by peer" in projected


@pytest.mark.asyncio
async def test_successful_start_is_ready_and_stop_disables():
    ch = LifecycleFakeChannel("token", AGENT)

    await ch.start("polling")

    status = ch.lifecycle_status()
    assert status["state"] == "ready"
    assert status["ready"] is True
    assert status["identity"]["username"] == "fakebot"
    assert status["transition_at"]
    assert status["last_ready_at"]
    assert ch.listener_started is True

    await ch.stop()
    assert ch.lifecycle_status()["state"] == "disabled"
    assert ch.listener_stopped is True


@pytest.mark.asyncio
async def test_registry_reports_lifecycle_not_instance_presence():
    ch = LifecycleFakeChannel("token", AGENT)
    _active_channels[(PLATFORM, AGENT)] = ch

    rows = list_active_channels()

    row = next(r for r in rows if r["platform"] == PLATFORM and r["agent_id"] == AGENT)
    assert row["connected"] is False
    assert row["lifecycle"]["state"] == "disabled"
    _active_channels.pop((PLATFORM, AGENT), None)


@pytest.mark.asyncio
async def test_reload_awaits_old_listener_release_before_replacement(db):
    old = LifecycleFakeChannel("old-token", AGENT)
    old.stop_blocker = asyncio.Event()
    _active_channels[(PLATFORM, AGENT)] = old
    config = ChannelConfig(
        id="lifecycle-cfg",
        platform=PLATFORM,
        agent_id=AGENT,
        encrypted_bot_token=encrypt("new-token"),
        encrypted_app_token=encrypt("xapp-secondary-secret"),
        enabled=True,
        mode="polling",
    )

    reload_task = asyncio.create_task(reload_channel(config))
    await asyncio.sleep(0.05)

    assert old.stop_started is True
    assert old.listener_stopped is False
    assert (PLATFORM, AGENT) not in _active_channels
    assert len(LifecycleFakeChannel.created) == 1  # no replacement yet

    old.stop_blocker.set()
    new = await asyncio.wait_for(reload_task, timeout=2)

    assert new is not None
    assert new.app_token == "xapp-secondary-secret"
    assert _active_channels[(PLATFORM, AGENT)] is new
    assert old.listener_stopped is True
    assert len(LifecycleFakeChannel.created) == 2
    for _ in range(50):
        if new.lifecycle_status()["ready"]:
            break
        await asyncio.sleep(0.01)
    assert new.lifecycle_status()["ready"] is True

    await remove_channel(PLATFORM, AGENT)


def test_enabled_config_without_running_instance_projects_error():
    from agentos.api.channels import _config_to_out

    config = ChannelConfig(
        id="missing-owner-cfg",
        platform=PLATFORM,
        agent_id=AGENT,
        encrypted_bot_token=encrypt("token"),
        enabled=True,
        mode="polling",
    )

    projection = _config_to_out(config)

    assert projection.lifecycle is not None
    assert projection.lifecycle["state"] == "error"
    assert projection.lifecycle["ready"] is False
    assert "not running" in projection.lifecycle["error"]


@pytest.mark.asyncio
async def test_duplicate_verified_listener_identity_never_starts_second_listener(db):
    first_config = ChannelConfig(
        id="owner-cfg-1",
        platform=PLATFORM,
        agent_id=AGENT,
        encrypted_bot_token=encrypt("same-bot-token"),
        enabled=True,
        mode="polling",
    )
    second_config = ChannelConfig(
        id="owner-cfg-2",
        platform=PLATFORM,
        agent_id="other-agent",
        encrypted_bot_token=encrypt("same-bot-token"),
        enabled=True,
        mode="polling",
    )

    first = await reload_channel(first_config)
    assert first is not None
    for _ in range(50):
        if first.lifecycle_status()["ready"]:
            break
        await asyncio.sleep(0.01)
    assert first.lifecycle_status()["ready"] is True

    second = await reload_channel(second_config)
    assert second is not None
    for _ in range(50):
        if second.lifecycle_status()["state"] == "error":
            break
        await asyncio.sleep(0.01)

    status = second.lifecycle_status()
    assert status["state"] == "error"
    assert "duplicate listener identity" in (status["error"] or "")
    assert second.listener_started is False
    assert first.lifecycle_status()["ready"] is True

    await remove_channel(PLATFORM, AGENT)
    await remove_channel(PLATFORM, "other-agent")


@pytest.mark.asyncio
async def test_stop_all_channels_awaits_listener_release_on_shutdown(db):
    configs = [
        ChannelConfig(
            id=f"shutdown-cfg-{agent}",
            platform=PLATFORM,
            agent_id=agent,
            encrypted_bot_token=encrypt(f"shutdown-token-{agent}"),
            enabled=True,
            mode="polling",
        )
        for agent in (AGENT, "other-agent")
    ]
    # Give the second instance a distinct verified identity: shutdown coverage
    # is about release, while duplicate prevention is covered separately.
    original_handshake = LifecycleFakeChannel.handshake
    identities = iter(("bot-shutdown-1", "bot-shutdown-2"))

    async def handshake(self):
        return {"id": next(identities), "username": "fakebot"}

    LifecycleFakeChannel.handshake = handshake
    try:
        first = await reload_channel(configs[0])
        second = await reload_channel(configs[1])
        assert first is not None and second is not None
        for _ in range(50):
            if first.lifecycle_status()["ready"] and second.lifecycle_status()["ready"]:
                break
            await asyncio.sleep(0.01)

        assert first.lifecycle_status()["ready"] is True
        assert second.lifecycle_status()["ready"] is True

        await stop_all_channels()

        assert first.listener_stopped is True
        assert second.listener_stopped is True
        assert first.lifecycle_status()["state"] == "disabled"
        assert second.lifecycle_status()["state"] == "disabled"
        assert (PLATFORM, AGENT) not in _active_channels
        assert (PLATFORM, "other-agent") not in _active_channels
        assert _listener_owners == {}
    finally:
        LifecycleFakeChannel.handshake = original_handshake


@pytest.mark.asyncio
async def test_failed_listener_start_releases_ownership_claim(db):
    LifecycleFakeChannel.start_error = RuntimeError("listener unavailable")
    config = ChannelConfig(
        id="owner-cfg-failed-listener",
        platform=PLATFORM,
        agent_id=AGENT,
        encrypted_bot_token=encrypt("same-bot-token"),
        enabled=True,
        mode="polling",
    )

    channel = await reload_channel(config)
    assert channel is not None
    for _ in range(50):
        if channel.lifecycle_status()["state"] == "error":
            break
        await asyncio.sleep(0.01)

    assert channel.lifecycle_status()["state"] == "error"
    assert channel.listener_started is False
    assert _listener_owners == {}

    LifecycleFakeChannel.start_error = None
    replacement = await reload_channel(config)
    assert replacement is not None
    for _ in range(50):
        if replacement.lifecycle_status()["ready"]:
            break
        await asyncio.sleep(0.01)
    assert replacement.lifecycle_status()["ready"] is True

    await remove_channel(PLATFORM, AGENT)


@pytest.mark.asyncio
async def test_listener_ownership_is_released_for_token_rotation(db):
    first_config = ChannelConfig(
        id="owner-cfg-rotate",
        platform=PLATFORM,
        agent_id=AGENT,
        encrypted_bot_token=encrypt("old-token"),
        enabled=True,
        mode="polling",
    )
    first = await reload_channel(first_config)
    assert first is not None
    for _ in range(50):
        if first.lifecycle_status()["ready"]:
            break
        await asyncio.sleep(0.01)
    assert first.lifecycle_status()["ready"] is True

    # Rotating the credential must not leave the old verified identity owner
    # registered — otherwise the replacement rejects itself as a duplicate.
    first_config.encrypted_bot_token = encrypt("rotated-token")
    replacement = await reload_channel(first_config)
    assert replacement is not None
    for _ in range(50):
        if replacement.lifecycle_status()["ready"]:
            break
        await asyncio.sleep(0.01)

    assert replacement is not first
    assert first.listener_stopped is True
    assert replacement.bot_token == "rotated-token"
    assert replacement.lifecycle_status()["ready"] is True
    assert "duplicate" not in (replacement.lifecycle_status()["error"] or "")

    await remove_channel(PLATFORM, AGENT)


def test_exact_secret_is_redacted_before_lifecycle_error_truncation():
    ch = LifecycleFakeChannel("unusual-token-shape", AGENT)
    error = RuntimeError(("x" * 280) + " unusual-token-shape" + ("y" * 200))

    projected = ch._redact_lifecycle_error(error)

    assert "unusual-token-shape" not in projected
    assert "***" in projected


def test_app_token_is_redacted_from_lifecycle_error():
    ch = LifecycleFakeChannel("bot-secret", AGENT, webhook_secret="hook-secret")
    ch.app_token = "xapp-secondary-secret"

    projected = ch._redact_lifecycle_error(RuntimeError("bad xapp-secondary-secret hook-secret"))

    assert "xapp-secondary-secret" not in projected
    assert "hook-secret" not in projected
    assert "***" in projected


@pytest.mark.asyncio
async def test_verified_identity_projection_redacts_echoed_secret_material():
    ch = LifecycleFakeChannel("unusual-token-shape", AGENT, webhook_secret="hook-secret")
    ch.app_token = "xapp-secondary-secret"

    async def leaky_handshake():
        return {
            "id": "bot-1",
            "username": "fakebot",
            "echo": "unusual-token-shape",
            "nested": {"app": "xapp-secondary-secret", "hook": "hook-secret"},
        }

    ch.handshake = leaky_handshake
    await ch.start("webhook")

    identity = ch.lifecycle_status()["identity"]
    assert identity["echo"] == "***"
    assert identity["nested"]["app"] == "***"
    assert identity["nested"]["hook"] == "***"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["polling", "webhook"])
async def test_webhook_does_not_accept_events_before_verified_ready(db, mode):
    config = ChannelConfig(
        id=f"webhook-ready-cfg-{mode}",
        platform=PLATFORM,
        agent_id=AGENT,
        encrypted_bot_token=encrypt("token"),
        enabled=True,
        mode=mode,
    )
    db.add(config)
    await db.commit()
    channel = LifecycleFakeChannel("token", AGENT)
    _active_channels[(PLATFORM, AGENT)] = channel

    from httpx import ASGITransport, AsyncClient

    from agentos.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/channels/{PLATFORM}/webhook?agent_id={AGENT}",
            json={"update_id": "evt-1"},
        )
        assert resp.status_code == 503

        channel._set_lifecycle("ready")
        resp = await client.post(
            f"/api/channels/{PLATFORM}/webhook?agent_id={AGENT}",
            json={"update_id": "evt-1"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

    _active_channels.pop((PLATFORM, AGENT), None)


@pytest.mark.asyncio
async def test_slack_handshake_verifies_workspace_identity_before_socket_error():
    from agentos.channels.slack import SlackChannel

    channel = SlackChannel("xoxb-test-token", AGENT)
    response = {
        "ok": True,
        "user_id": "U123",
        "user": "caberbot",
        "team_id": "T123",
        "team": "Test Workspace",
        "bot_id": "B123",
    }
    with patch.object(channel, "_call_api", new=AsyncMock(return_value=response)):
        identity = await channel.handshake()
        assert identity["team_id"] == "T123"
        assert identity["username"] == "caberbot"

        await channel.start("socket")

    status = channel.lifecycle_status()
    assert channel.listener_owner_key() == "T123:B123"
    assert status["state"] == "error"
    assert status["ready"] is False
    assert "socket mode is not implemented" in (status["error"] or "")
    assert status["identity"]["team_id"] == "T123"


@pytest.mark.asyncio
async def test_lifecycle_transitions_broadcast_channel_activity():
    from agentos import channel_activity

    ch = LifecycleFakeChannel("secret-token", AGENT)
    ch.channel_config_id = "cfg-1"
    queue = channel_activity.subscribe()
    try:
        await ch.start("polling")
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        states = [e["lifecycle"]["state"] for e in events]
        assert states[0] == "connecting"
        assert states[-1] == "ready"
        last = events[-1]
        assert last["type"] == "channel_lifecycle"
        assert last["id"] == "cfg-1"
        assert last["platform"] == PLATFORM
        assert last["agent_id"] == AGENT
        assert last["lifecycle"]["ready"] is True
        assert last["lifecycle"]["identity"] == {"id": "bot-1", "username": "fakebot"}
    finally:
        channel_activity.unsubscribe(queue)
        await ch.stop()


@pytest.mark.asyncio
async def test_lifecycle_error_broadcast_redacts_secrets():
    from agentos import channel_activity

    ch = LifecycleFakeChannel("secret-token", AGENT)
    ch.channel_config_id = "cfg-2"
    queue = channel_activity.subscribe()
    try:
        await ch.start("polling")
        while not queue.empty():
            queue.get_nowait()
        ch._set_lifecycle("error", RuntimeError("boom secret-token"))
        payload = queue.get_nowait()
        assert payload["lifecycle"]["state"] == "error"
        assert "secret-token" not in (payload["lifecycle"]["error"] or "")
    finally:
        channel_activity.unsubscribe(queue)
        await ch.stop()


@pytest.mark.asyncio
async def test_channel_lifecycle_stream_endpoint_hello():
    from types import SimpleNamespace

    from agentos.api.channels import channel_lifecycle_stream

    resp = await channel_lifecycle_stream(_op=SimpleNamespace())
    assert resp.media_type == "text/event-stream"
    stream = resp.body_iterator
    first = await stream.__anext__()
    assert '"type": "hello"' in first
    await stream.aclose()
