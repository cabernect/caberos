"""D06 channel lifecycle states and registry ownership release (v0.2.10 W2.4)."""

import asyncio

import pytest

from agentos.channels.base import Channel
from agentos.channels.registry import (
    _active_channels,
    list_active_channels,
    register_channel_class,
    reload_channel,
    remove_channel,
)
from agentos.models.channel_config import ChannelConfig
from agentos.secret_store import encrypt

PLATFORM = "lifecycle_fake"
AGENT = "lifecycle-agent"


class LifecycleFakeChannel(Channel):
    platform = PLATFORM
    created: list["LifecycleFakeChannel"] = []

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
    register_channel_class(PLATFORM, LifecycleFakeChannel)
    yield
    LifecycleFakeChannel.created.clear()
    _active_channels.pop((PLATFORM, AGENT), None)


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
