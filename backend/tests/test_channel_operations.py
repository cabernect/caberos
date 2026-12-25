"""W2.9 operational regression coverage for legacy channel ingress paths."""

import hashlib
import json

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from agentos.channels import admission
from agentos.channels.registry import _active_channels
from agentos.channels.telegram import TelegramChannel
from agentos.channels.zalo_bot import ZaloBotChannel
from agentos.channels.zalo_oa import ZaloOAChannel
from agentos.db import get_db
from agentos.main import app
from agentos.models.channel_admission import ChannelAdmission
from agentos.models.channel_config import ChannelConfig
from agentos.secret_store import encrypt


def _telegram_update(update_id: int = 100, text: str = "hello") -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id + 1,
            "chat": {"id": 123},
            "from": {"id": 111, "first_name": "Test"},
            "text": text,
            "date": 1700000000,
        },
    }


@pytest.mark.asyncio
async def test_telegram_polling_update_enters_durable_admission(monkeypatch):
    channel = TelegramChannel(bot_token="telegram-token", agent_id="agent-poll")
    channel.channel_config_id = "cfg-telegram-poll"
    calls = []

    async def fake_admit_and_drain(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    await channel._process_update(_telegram_update(update_id=100))

    assert len(calls) == 1
    call = calls[0]
    assert call["platform"] == "telegram"
    assert call["channel_config_id"] == "cfg-telegram-poll"
    assert call["agent_id"] == "agent-poll"
    assert call["conversation_key"] == "telegram:cfg-telegram-poll:123"
    assert call["actor_id"] == "111"
    assert call["event_id"] == "100"
    assert call["dedup_key"] == "telegram:cfg-telegram-poll:100"
    assert call["payload"]["text"] == "hello"


@pytest.mark.asyncio
async def test_zalo_polling_update_enters_durable_admission(monkeypatch):
    channel = ZaloBotChannel(bot_token="bot-id:zalo-secret", agent_id="agent-zalo-poll")
    channel.channel_config_id = "cfg-zalo-poll"
    calls = []

    async def fake_admit_and_drain(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    await channel._process_update(
        {
            "update_id": "z-update-1",
            "event_name": "message.text.received",
            "message": {
                "chat": {"id": "chat-1", "chat_type": "PRIVATE"},
                "message_id": "msg-1",
                "from": {"id": "user-1", "is_bot": False},
                "text": "hello zalo",
                "date": 1775362520302,
            },
        }
    )

    assert len(calls) == 1
    call = calls[0]
    assert call["platform"] == "zalo_bot"
    assert call["channel_config_id"] == "cfg-zalo-poll"
    assert call["agent_id"] == "agent-zalo-poll"
    assert call["conversation_key"] == "zalo_bot:cfg-zalo-poll:chat-1"
    assert call["actor_id"] == "user-1"
    assert call["event_id"] == "z-update-1"
    assert call["dedup_key"] == "zalo_bot:cfg-zalo-poll:z-update-1"
    assert call["payload"]["text"] == "hello zalo"


async def _prepare_telegram_webhook(
    db,
    monkeypatch,
    *,
    agent_id: str,
    config_id: str,
    token: str,
) -> ChannelConfig:
    config = ChannelConfig(
        id=config_id,
        platform="telegram",
        agent_id=agent_id,
        encrypted_bot_token=encrypt(token),
        webhook_secret="webhook-secret",
        enabled=True,
        mode="webhook",
    )
    db.add(config)
    await db.commit()

    channel = TelegramChannel(
        bot_token=token,
        agent_id=agent_id,
        webhook_secret="webhook-secret",
    )
    channel.channel_config_id = config.id
    channel._set_lifecycle("ready")
    monkeypatch.setitem(_active_channels, ("telegram", agent_id), channel)
    return config


@pytest.mark.asyncio
async def test_webhook_secret_admission_replay_dedup_and_cross_agent_isolation(db, monkeypatch):
    first = await _prepare_telegram_webhook(
        db,
        monkeypatch,
        agent_id="agent-webhook-one",
        config_id="cfg-telegram-webhook-one",
        token="telegram-webhook-token-one",
    )
    second = await _prepare_telegram_webhook(
        db,
        monkeypatch,
        agent_id="agent-webhook-two",
        config_id="cfg-telegram-webhook-two",
        token="telegram-webhook-token-two",
    )
    monkeypatch.setattr(admission, "poke_drain", lambda conversation_key, task_factory: None)

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = {"X-Webhook-Secret": "webhook-secret"}
            first_path = "/api/channels/telegram/webhook?agent_id=agent-webhook-one"
            denied = await client.post(first_path, json=_telegram_update(update_id=100))
            assert denied.status_code == 401

            accepted = await client.post(
                first_path, json=_telegram_update(update_id=100), headers=headers
            )
            assert accepted.status_code == 200
            assert accepted.json()["status"] == "accepted"

            replay = await client.post(
                first_path, json=_telegram_update(update_id=100), headers=headers
            )
            assert replay.status_code == 200
            assert replay.json()["status"] == "accepted"

            second_path = "/api/channels/telegram/webhook?agent_id=agent-webhook-two"
            other_agent = await client.post(
                second_path, json=_telegram_update(update_id=100), headers=headers
            )
            assert other_agent.status_code == 200
            assert other_agent.json()["status"] == "accepted"
    finally:
        app.dependency_overrides.pop(get_db, None)

    rows = (await db.execute(select(ChannelAdmission))).scalars().all()
    assert len(rows) == 2
    by_agent = {row.agent_id: row for row in rows}
    assert set(by_agent) == {"agent-webhook-one", "agent-webhook-two"}

    row = by_agent["agent-webhook-one"]
    assert row.state == "accepted"
    assert row.channel_config_id == first.id
    assert row.dedup_key == f"telegram:{first.id}:100"
    assert row.conversation_key == f"telegram:{first.id}:123"
    assert row.actor_id == "111"
    assert row.event_id == "100"

    other = by_agent["agent-webhook-two"]
    assert other.channel_config_id == second.id
    assert other.dedup_key == f"telegram:{second.id}:100"
    assert other.conversation_key == f"telegram:{second.id}:123"
    assert other.dedup_key != row.dedup_key

    for persisted in rows:
        payload = json.loads(persisted.payload_json)
        assert payload["text"] == "hello"
        assert "telegram-webhook-token-one" not in persisted.payload_json
        assert "telegram-webhook-token-two" not in persisted.payload_json
        assert "webhook-secret" not in persisted.payload_json


@pytest.mark.asyncio
async def test_webhook_overload_is_refused_before_ack_or_admission(db, monkeypatch):
    await _prepare_telegram_webhook(
        db,
        monkeypatch,
        agent_id="agent-webhook-overload",
        config_id="cfg-telegram-webhook-overload",
        token="telegram-webhook-token-overload",
    )

    async def overloaded(**kwargs):
        raise admission.AdmissionOverload("conversation cap reached")

    monkeypatch.setattr(admission, "admit_and_drain", overloaded)

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/channels/telegram/webhook?agent_id=agent-webhook-overload",
                json=_telegram_update(update_id=100),
                headers={"X-Webhook-Secret": "webhook-secret"},
            )
            assert response.status_code == 503
            assert "overloaded" in response.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)

    count = (await db.execute(select(func.count()).select_from(ChannelAdmission))).scalar_one()
    assert count == 0


@pytest.mark.asyncio
async def test_discord_public_webhook_is_rejected_before_parsing(db):
    config = ChannelConfig(
        id="cfg-discord-webhook-reject",
        platform="discord",
        agent_id="agent-discord-webhook-reject",
        encrypted_bot_token=encrypt("discord-token"),
        webhook_secret="",
        enabled=True,
        mode="gateway",
    )
    db.add(config)
    await db.commit()

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/channels/discord/webhook?agent_id=agent-discord-webhook-reject",
                content=b"not-json",
                headers={"Content-Type": "application/json", "X-Webhook-Secret": "forged"},
            )
            assert response.status_code == 410
            assert "Gateway" in response.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)

    count = (await db.execute(select(func.count()).select_from(ChannelAdmission))).scalar_one()
    assert count == 0


@pytest.mark.asyncio
async def test_zalo_oa_platform_signature_admission(db, monkeypatch):
    config = ChannelConfig(
        id="cfg-zalo-oa-webhook",
        platform="zalo_oa",
        agent_id="agent-zalo-oa-webhook",
        encrypted_bot_token=encrypt("zalo-oa-access-token"),
        webhook_secret="oa-secret-key",
        enabled=True,
        mode="webhook",
    )
    db.add(config)
    await db.commit()

    channel = ZaloOAChannel(
        bot_token="zalo-oa-access-token",
        agent_id="agent-zalo-oa-webhook",
        webhook_secret="oa-secret-key",
    )
    channel.channel_config_id = config.id
    channel._set_lifecycle("ready")
    monkeypatch.setitem(_active_channels, ("zalo_oa", "agent-zalo-oa-webhook"), channel)
    monkeypatch.setattr(admission, "poke_drain", lambda conversation_key, task_factory: None)

    body = (
        '{"app_id":"app-1","sender":{"id":"user-1"},'
        '"recipient":{"id":"oa-1"},"event_name":"user_send_text",'
        '"message":{"text":"hello oa","msg_id":"msg-oa-1"},"timestamp":"12345"}'
    )
    digest = hashlib.sha256(("app-1" + body + "12345oa-secret-key").encode()).hexdigest()

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/channels/zalo_oa/webhook?agent_id=agent-zalo-oa-webhook"
            wrong = await client.post(
                path,
                content=body,
                headers={"Content-Type": "application/json", "X-ZEvent-Signature": "mac=bad"},
            )
            assert wrong.status_code == 401

            accepted = await client.post(
                path,
                content=body,
                headers={"Content-Type": "application/json", "X-ZEvent-Signature": f"mac={digest}"},
            )
            assert accepted.status_code == 200
            assert accepted.json()["status"] == "accepted"

            legacy_body = body.replace("msg-oa-1", "msg-oa-legacy").replace(
                "hello oa", "hello legacy"
            )
            legacy = await client.post(
                path + "&webhook_secret=oa-secret-key",
                content=legacy_body,
                headers={"Content-Type": "application/json"},
            )
            assert legacy.status_code == 200
            assert legacy.json()["status"] == "accepted"
    finally:
        app.dependency_overrides.pop(get_db, None)

    rows = (await db.execute(select(ChannelAdmission))).scalars().all()
    assert len(rows) == 2
    row = next(row for row in rows if row.event_id == "msg-oa-1")
    legacy_row = next(row for row in rows if row.event_id == "msg-oa-legacy")
    assert row.platform == "zalo_oa"
    assert row.channel_config_id == config.id
    assert row.agent_id == "agent-zalo-oa-webhook"
    assert row.dedup_key == f"zalo_oa:{config.id}:msg-oa-1"
    assert row.conversation_key == f"zalo_oa:{config.id}:user-1"
    assert json.loads(row.payload_json)["text"] == "hello oa"
    assert legacy_row.dedup_key == f"zalo_oa:{config.id}:msg-oa-legacy"
    assert json.loads(legacy_row.payload_json)["text"] == "hello legacy"
    for persisted in rows:
        assert "oa-secret-key" not in persisted.payload_json
        assert "zalo-oa-access-token" not in persisted.payload_json


@pytest.mark.asyncio
async def test_zalo_oa_valid_signature_inactive_channel_is_not_authentication_failure(
    db, monkeypatch
):
    config = ChannelConfig(
        id="cfg-zalo-oa-inactive",
        platform="zalo_oa",
        agent_id="agent-zalo-oa-inactive",
        encrypted_bot_token=encrypt("zalo-oa-access-token"),
        webhook_secret="oa-secret-key",
        enabled=True,
        mode="webhook",
    )
    db.add(config)
    await db.commit()

    body = (
        '{"app_id":"app-1","sender":{"id":"user-1"},'
        '"recipient":{"id":"oa-1"},"event_name":"user_send_text",'
        '"message":{"text":"hello oa","msg_id":"msg-inactive"},"timestamp":"12345"}'
    )
    digest = hashlib.sha256(("app-1" + body + "12345oa-secret-key").encode()).hexdigest()

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/channels/zalo_oa/webhook?agent_id=agent-zalo-oa-inactive",
                content=body,
                headers={"Content-Type": "application/json", "X-ZEvent-Signature": f"mac={digest}"},
            )
            # Authentication must not depend on the active listener object: a
            # valid platform signature reaches the readiness failure, which is
            # retryable rather than a misleading permanent-auth rejection.
            assert response.status_code == 503
            assert "not running yet" in response.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)
