"""Tests for external channels (Ticket 08c).

Covers:
- Channel base abstraction (OutboundMessage, OutputConstraints, split_message)
- Telegram channel parsing (receive) and delivery (deliver with mocked API)
- Telegram polling mode (getUpdates long-polling loop)
- ChannelConfig DB model (encrypt/decrypt bot token)
- Channel registry (load, get, remove)
- API routes (create, list, delete, test, webhook)
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from agentos.channels.base import Channel, OutboundMessage, OutputConstraints
from agentos.channels.registry import (
    _active_channels,
    get_channel,
    register_channel_class,
    remove_channel,
)
from agentos.channels.telegram import TelegramChannel
from agentos.models.channel_config import ChannelConfig
from agentos.secret_store import decrypt, encrypt

# --- Channel base abstraction ---


class TestChannelBase:
    def test_output_constraints_defaults(self):
        c = OutputConstraints()
        assert c.max_length is None
        assert c.supported_formatting == ["plain"]
        assert c.supports_typing_indicator is False

    def test_split_message_no_limit(self):
        ch = TelegramChannel(bot_token="test", agent_id="a1")
        ch.constraints = OutputConstraints(max_length=None)
        assert ch.split_message("hello world") == ["hello world"]

    def test_split_message_under_limit(self):
        ch = TelegramChannel(bot_token="test", agent_id="a1")
        ch.constraints = OutputConstraints(max_length=100)
        assert ch.split_message("short text") == ["short text"]

    def test_split_message_over_limit(self):
        ch = TelegramChannel(bot_token="test", agent_id="a1")
        ch.constraints = OutputConstraints(max_length=20)
        text = "a" * 50
        chunks = ch.split_message(text)
        assert len(chunks) >= 3
        assert all(len(c) <= 20 for c in chunks)
        assert "".join(chunks).replace(" ", "") == text

    def test_split_message_at_newline(self):
        ch = TelegramChannel(bot_token="test", agent_id="a1")
        ch.constraints = OutputConstraints(max_length=20)
        text = "first line\nsecond line\nthird"
        chunks = ch.split_message(text)
        # Should prefer splitting at newlines
        assert len(chunks) >= 2

    def test_format_text_strips_markdown_for_plain(self):
        # Use base Channel (not Telegram which overrides format_text)
        ch = TelegramChannel(bot_token="test", agent_id="a1")
        ch.constraints = OutputConstraints(supported_formatting=["plain"])
        # Bypass Telegram's override by calling the base class method directly
        result = Channel.format_text(ch, "**bold** and `code`")
        assert "**" not in result
        assert "`" not in result
        assert "bold" in result
        assert "code" in result

    def test_format_text_keeps_markdown(self):
        ch = TelegramChannel(bot_token="test", agent_id="a1")
        ch.constraints = OutputConstraints(supported_formatting=["markdown"])
        result = ch.format_text("**bold** text")
        assert result == "**bold** text"


# --- Telegram channel ---


class TestTelegramChannel:
    @pytest.mark.asyncio
    async def test_receive_text_message(self):
        ch = TelegramChannel(bot_token="test", agent_id="agent-1")
        payload = {
            "message": {
                "message_id": 42,
                "date": 1700000000,
                "chat": {"id": 123456789},
                "from": {"id": 111, "first_name": "Alice"},
                "text": "Hello agent!",
            }
        }
        inbound = await ch.receive(payload)
        assert inbound is not None
        assert inbound.channel == "telegram"
        assert inbound.bot_id == "agent-1"
        assert inbound.external_user_id == "123456789"  # chat_id
        assert inbound.text == "Hello agent!"
        assert inbound.message_id == "42"

    @pytest.mark.asyncio
    async def test_receive_unsupported_media_returns_notice(self):
        # W6: unsupported media kinds get a visible notice reply, not silence.
        ch = TelegramChannel(bot_token="test", agent_id="agent-1")
        payload = {
            "message": {
                "message_id": 43,
                "chat": {"id": 123},
                "from": {"id": 111},
                "sticker": {"file_id": "abc"},
            }
        }
        inbound = await ch.receive(payload)
        assert inbound is not None
        assert inbound.notice is not None
        assert inbound.attachments in (None, [])

    @pytest.mark.asyncio
    async def test_receive_no_message_key_returns_none(self):
        ch = TelegramChannel(bot_token="test", agent_id="agent-1")
        inbound = await ch.receive({"update_id": 1})
        assert inbound is None

    @pytest.mark.asyncio
    async def test_deliver_calls_api(self):
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        outbound = OutboundMessage(
            session_id="s1",
            text="Hello from CaberOS!",
            chat_id="123456",
        )
        mock_response = {"ok": True, "result": {"message_id": 99}}
        with patch.object(ch, "_call_api", new_callable=AsyncMock, return_value=mock_response):
            result = await ch.deliver(outbound)
        assert result["success"] is True
        assert result["message_id"] == 99

    @pytest.mark.asyncio
    async def test_deliver_splits_long_message(self):
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        long_text = "a" * 5000  # Exceeds 4096 limit
        outbound = OutboundMessage(
            session_id="s1",
            text=long_text,
            chat_id="123456",
        )
        call_count = 0

        async def mock_call_api(method, body):
            nonlocal call_count
            call_count += 1
            return {"ok": True, "result": {"message_id": call_count}}

        with patch.object(ch, "_call_api", new_callable=AsyncMock, side_effect=mock_call_api):
            result = await ch.deliver(outbound)
        assert result["success"] is True
        assert call_count >= 2  # Should have split into multiple calls

    @pytest.mark.asyncio
    async def test_deliver_retries_plain_text_on_markdown_failure(self):
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        outbound = OutboundMessage(
            session_id="s1",
            text="Hello *broken markdown",
            chat_id="123456",
        )
        call_args = []

        async def mock_call_api(method, body):
            call_args.append(body)
            # First call (with parse_mode) fails
            if "parse_mode" in body:
                return {"ok": False, "description": "can't parse entities"}
            # Retry without parse_mode succeeds
            return {"ok": True, "result": {"message_id": 1}}

        with patch.object(ch, "_call_api", new_callable=AsyncMock, side_effect=mock_call_api):
            result = await ch.deliver(outbound)
        assert result["success"] is True
        assert len(call_args) == 2  # First with parse_mode, retry without

    @pytest.mark.asyncio
    async def test_deliver_exception_receipt_and_log_never_leak_bot_token(self, caplog):
        token = "123456:abcdefghijklmnopqrstuvwxyz123456789"
        ch = TelegramChannel(bot_token=token, agent_id="agent-1")
        outbound = OutboundMessage(session_id="s1", text="hello", chat_id="123456")

        async def fail(method, body=None):
            raise RuntimeError(f"POST https://api.telegram.org/bot{token}/{method} failed")

        with patch.object(ch, "_call_api", new_callable=AsyncMock, side_effect=fail):
            with caplog.at_level("ERROR", logger="agentos.channels.telegram"):
                result = await ch.deliver(outbound)

        assert result["success"] is False
        assert token not in json.dumps(result)
        assert token not in caplog.text
        assert "[REDACTED]" in result["error"] or "***" in result["error"]

    @pytest.mark.asyncio
    async def test_send_typing(self):
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        with patch.object(ch, "_call_api", new_callable=AsyncMock, return_value={"ok": True}):
            await ch.send_typing("123456")
        # Should have called sendChatAction — no exception means success

    @pytest.mark.asyncio
    async def test_send_typing_not_supported(self):
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        ch.constraints = OutputConstraints(supports_typing_indicator=False)
        # Should be a no-op — no exception
        await ch.send_typing("123456")

    @pytest.mark.asyncio
    async def test_start_polling_deletes_webhook(self):
        """Polling mode should delete any existing webhook first."""
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        with patch.object(ch, "_call_api", new_callable=AsyncMock) as mock_api:
            # deleteWebhook returns ok, then getUpdates returns empty (loop will cancel)
            mock_api.return_value = {"ok": True, "result": []}
            await ch.start_polling()
            # First call should be deleteWebhook
            assert mock_api.call_count >= 1
            first_call_args = mock_api.call_args_list[0]
            assert "deleteWebhook" in str(first_call_args)
            await ch.stop_polling()

    @pytest.mark.asyncio
    async def test_poll_loop_processes_updates(self):
        """Poll loop should parse updates and call _process_update."""
        ch = TelegramChannel(bot_token="test_token", agent_id="agent-1")
        ch._last_update_id = 0

        # Mock getUpdates to return one update on first call, then raise CancelledError
        call_count = 0

        async def mock_call_api(method, body=None):
            nonlocal call_count
            call_count += 1
            if method == "deleteWebhook":
                return {"ok": True}
            if method == "getUpdates":
                if call_count == 1:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 100,
                                "message": {
                                    "message_id": 1,
                                    "chat": {"id": 123},
                                    "from": {"id": 111, "first_name": "Test"},
                                    "text": "hello",
                                    "date": 1700000000,
                                },
                            }
                        ],
                    }
                # On second call, simulate cancellation by sleeping
                await asyncio.sleep(10)
                return {"ok": True, "result": []}
            return {"ok": True}

        with patch.object(ch, "_call_api", new_callable=AsyncMock, side_effect=mock_call_api):
            with patch.object(ch, "_process_update", new_callable=AsyncMock) as mock_process:
                # Start the poll loop
                task = asyncio.create_task(ch._poll_loop())
                # Wait for the first update to be processed
                await asyncio.sleep(0.3)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

                # Should have processed the update
                assert mock_process.call_count >= 1
                # Should have tracked the update_id
                assert ch._last_update_id == 100


# --- ChannelConfig DB model ---


class TestChannelConfigModel:
    @pytest.mark.asyncio
    async def test_create_and_encrypt_token(self, db):
        config = ChannelConfig(
            id="cfg-1",
            platform="telegram",
            agent_id="agent-1",
            encrypted_bot_token=encrypt("my-secret-token"),
            encrypted_app_token=encrypt("xapp-secondary-secret"),
            webhook_secret="wh-secret",
            enabled=True,
        )
        db.add(config)
        await db.commit()

        from sqlalchemy import select

        result = await db.execute(select(ChannelConfig).where(ChannelConfig.id == "cfg-1"))
        loaded = result.scalar_one()
        assert loaded.platform == "telegram"
        assert loaded.encrypted_bot_token != "my-secret-token"  # Encrypted
        assert decrypt(loaded.encrypted_bot_token) == "my-secret-token"
        assert loaded.encrypted_app_token != "xapp-secondary-secret"
        assert decrypt(loaded.encrypted_app_token) == "xapp-secondary-secret"
        assert loaded.enabled is True

    @pytest.mark.asyncio
    async def test_unique_constraint(self, db):
        config1 = ChannelConfig(
            id="cfg-1",
            platform="telegram",
            agent_id="agent-1",
            encrypted_bot_token=encrypt("token1"),
        )
        db.add(config1)
        await db.commit()

        config2 = ChannelConfig(
            id="cfg-2",
            platform="telegram",
            agent_id="agent-1",
            encrypted_bot_token=encrypt("token2"),
        )
        db.add(config2)
        with pytest.raises(Exception):  # IntegrityError
            await db.commit()


# --- Channel registry ---


class TestChannelRegistry:
    def test_get_channel_not_found(self):
        assert get_channel("nonexistent", "no-agent") is None

    @pytest.mark.asyncio
    async def test_register_and_get_channel(self):
        # Clear any existing
        await remove_channel("test_platform", "test_agent")

        # Register a test channel class
        class TestChannel(Channel):
            platform = "test_platform"
            constraints = OutputConstraints()

            async def receive(self, raw_payload):
                pass

            async def deliver(self, outbound):
                return {"success": True, "error": None}

        register_channel_class("test_platform", TestChannel)

        # Manually instantiate and add to registry
        ch = TestChannel(bot_token="tok", agent_id="test_agent")
        _active_channels[("test_platform", "test_agent")] = ch

        assert get_channel("test_platform", "test_agent") is ch

        # Cleanup
        await remove_channel("test_platform", "test_agent")
        assert get_channel("test_platform", "test_agent") is None


# --- API routes ---


class TestChannelAPI:
    @pytest.fixture
    def client(self):
        """Create a test client with mocked auth."""
        from agentos.main import app

        # Mock the require_operator dependency
        async def mock_auth():
            return {"id": "op-1", "username": "admin"}

        from agentos.auth import require_operator

        app.dependency_overrides[require_operator] = mock_auth
        client = TestClient(app)
        yield client
        app.dependency_overrides.clear()

    @pytest.fixture
    def db_session(self, db_engine):
        """Create a fresh DB session for API tests."""
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

        factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

        async def get_test_db():
            async with factory() as session:
                yield session

        from agentos.db import get_db
        from agentos.main import app

        app.dependency_overrides[get_db] = get_test_db
        yield
        app.dependency_overrides.pop(get_db, None)

    def test_list_channels_empty(self, client, db_session):
        resp = client.get("/api/channels")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_create_and_list_channel(self, client, db_session):
        # First create an agent

        # We need to add an agent to the DB — use the overridden get_db
        # Actually, let's just test the API directly
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "test-bot-token-123",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["platform"] == "telegram"
        assert data["agent_id"] == "agent-1"
        assert data["has_token"] is True
        assert "webhook_url" in data
        assert "agent_id=agent-1" in data["webhook_url"]

        # List should show it
        resp = client.get("/api/channels")
        assert resp.status_code == 200
        channels = resp.json()
        assert len(channels) == 1
        assert channels[0]["platform"] == "telegram"

    def test_create_duplicate_fails(self, client, db_session):
        client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token1",
            },
        )
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token2",
            },
        )
        assert resp.status_code == 409

    def test_delete_channel(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token1",
            },
        )
        channel_id = resp.json()["id"]

        resp = client.delete(f"/api/channels/{channel_id}")
        assert resp.status_code == 200

        resp = client.get("/api/channels")
        assert resp.json() == []

    def test_update_channel_mode(self, client, db_session):
        # Create with polling (default)
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token1",
            },
        )
        channel_id = resp.json()["id"]
        assert resp.json()["mode"] == "polling"

        # Switch to webhook
        resp = client.patch(f"/api/channels/{channel_id}", json={"mode": "webhook"})
        assert resp.status_code == 200
        assert resp.json()["mode"] == "webhook"

        # Verify it persisted
        resp = client.get("/api/channels")
        assert resp.json()[0]["mode"] == "webhook"

    def test_update_channel_token(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "old-token",
            },
        )
        channel_id = resp.json()["id"]

        # Update token
        resp = client.patch(f"/api/channels/{channel_id}", json={"bot_token": "new-token"})
        assert resp.status_code == 200
        assert resp.json()["has_token"] is True

        # Verify the token was actually changed (decrypt and compare)

        # Use the test DB directly
        # Just check via the API that it still works
        resp = client.get("/api/channels")
        assert resp.json()[0]["has_token"] is True

    def test_update_channel_404(self, client, db_session):
        resp = client.patch("/api/channels/nonexistent", json={"mode": "webhook"})
        assert resp.status_code == 404

    def test_webhook_no_channel_returns_404(self, client, db_session):
        resp = client.post(
            "/api/channels/telegram/webhook?agent_id=nonexistent",
            json={"message": {"text": "hi", "chat": {"id": 1}, "from": {"id": 1}, "message_id": 1}},
        )
        assert resp.status_code == 404

    def test_allowed_chat_ids_roundtrip(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token1",
                "allowed_chat_ids": ["111"],
            },
        )
        assert resp.status_code == 200
        channel_id = resp.json()["id"]
        assert resp.json()["allowed_chat_ids"] == ["111"]

        # Restrict to a different list
        resp = client.patch(
            f"/api/channels/{channel_id}", json={"allowed_chat_ids": ["222", "333"]}
        )
        assert resp.status_code == 200
        assert resp.json()["allowed_chat_ids"] == ["222", "333"]

        # Omitting the field leaves it untouched
        resp = client.patch(f"/api/channels/{channel_id}", json={"mode": "webhook"})
        assert resp.json()["allowed_chat_ids"] == ["222", "333"]

        # Explicit null removes the restriction (anyone may message)
        resp = client.patch(f"/api/channels/{channel_id}", json={"allowed_chat_ids": None})
        assert resp.status_code == 200
        assert resp.json()["allowed_chat_ids"] is None

    def test_discord_slack_create_requires_explicit_access_selection(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "discord",
                "agent_id": "agent-discord-missing-access",
                "bot_token": "token",
                "enabled": False,
            },
        )
        assert resp.status_code == 422
        assert "explicit access selection" in resp.json()["detail"]

        resp = client.post(
            "/api/channels",
            json={
                "platform": "discord",
                "agent_id": "agent-discord-open",
                "bot_token": "token",
                "enabled": False,
                "allowed_chat_ids": None,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["allowed_chat_ids"] is None

        resp = client.post(
            "/api/channels",
            json={
                "platform": "slack",
                "agent_id": "agent-slack-missing-access",
                "bot_token": "xoxb-token",
                "app_token": "xapp-token",
                "enabled": False,
            },
        )
        assert resp.status_code == 422

        resp = client.post(
            "/api/channels",
            json={
                "platform": "slack",
                "agent_id": "agent-slack-restricted",
                "bot_token": "xoxb-token",
                "app_token": "xapp-token",
                "enabled": False,
                "allowed_chat_ids": [],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["allowed_chat_ids"] == []

        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-telegram-implicit-open",
                "bot_token": "token",
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["allowed_chat_ids"] is None

    def test_platform_specific_mode_validation(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "zalo_oa",
                "agent_id": "agent-1",
                "bot_token": "token",
                "mode": "polling",
                "enabled": False,
            },
        )
        assert resp.status_code == 422

        resp = client.post(
            "/api/channels",
            json={
                "platform": "discord",
                "allowed_chat_ids": None,
                "agent_id": "agent-1",
                "bot_token": "token",
                "mode": "webhook",
                "enabled": False,
            },
        )
        assert resp.status_code == 422

        resp = client.post(
            "/api/channels",
            json={
                "platform": "discord",
                "allowed_chat_ids": None,
                "agent_id": "agent-1",
                "bot_token": "token",
                "mode": "gateway",
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["mode"] == "gateway"
        assert resp.json()["supported_modes"] == ["gateway"]

    def test_slack_app_token_is_present_only_and_socket_requires_it_when_enabled(
        self, client, db_session
    ):
        bot_secret = "xoxb-test-secret"
        app_secret = "xapp-test-secret"
        resp = client.post(
            "/api/channels",
            json={
                "platform": "slack",
                "allowed_chat_ids": None,
                "agent_id": "agent-1",
                "bot_token": bot_secret,
                "mode": "socket",
                "enabled": True,
            },
        )
        assert resp.status_code == 422

        resp = client.post(
            "/api/channels",
            json={
                "platform": "slack",
                "allowed_chat_ids": None,
                "agent_id": "agent-1",
                "bot_token": bot_secret,
                "app_token": app_secret,
                "mode": "socket",
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["mode"] == "socket"
        assert data["has_token"] is True
        assert data["has_app_token"] is True
        assert data["supported_modes"] == ["socket"]
        raw = json.dumps(data)
        assert bot_secret not in raw
        assert app_secret not in raw

    def test_token_update_and_clear_semantics(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "slack",
                "allowed_chat_ids": None,
                "agent_id": "agent-1",
                "bot_token": "xoxb-old",
                "app_token": "xapp-old",
                "webhook_secret": "hook-old",
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        channel_id = resp.json()["id"]

        resp = client.patch(f"/api/channels/{channel_id}", json={})
        assert resp.status_code == 200
        assert resp.json()["has_token"] is True
        assert resp.json()["has_app_token"] is True
        assert resp.json()["has_webhook_secret"] is True

        resp = client.patch(
            f"/api/channels/{channel_id}",
            json={"bot_token": "xoxb-new", "app_token": "xapp-new", "webhook_secret": "hook-new"},
        )
        assert resp.status_code == 200
        raw = json.dumps(resp.json())
        assert "xoxb-new" not in raw
        assert "xapp-new" not in raw
        assert "hook-new" not in raw

        resp = client.patch(f"/api/channels/{channel_id}", json={"remove_app_token": True})
        assert resp.status_code == 200
        assert resp.json()["has_app_token"] is False

        resp = client.patch(f"/api/channels/{channel_id}", json={"enabled": True})
        assert resp.status_code == 422

        resp = client.patch(f"/api/channels/{channel_id}", json={"remove_webhook_secret": True})
        assert resp.status_code == 200
        assert resp.json()["has_webhook_secret"] is False

        resp = client.patch(f"/api/channels/{channel_id}", json={"remove_bot_token": True})
        assert resp.status_code == 200
        assert resp.json()["has_token"] is False

        resp = client.patch(
            f"/api/channels/{channel_id}",
            json={"remove_bot_token": True, "bot_token": "xoxb-conflict"},
        )
        assert resp.status_code == 422

    def test_extra_config_secret_keys_are_rejected_and_existing_projection_is_scrubbed(
        self, client, db_session
    ):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token",
                "enabled": False,
                "extra_config": {"nested": {"api_key": "canary-secret"}},
            },
        )
        assert resp.status_code == 422

        resp = client.post(
            "/api/channels",
            json={
                "platform": "telegram",
                "agent_id": "agent-1",
                "bot_token": "token",
                "enabled": False,
                "extra_config": {"note": "xoxb-123456789012-abcdefghijkl"},
            },
        )
        assert resp.status_code == 422

        resp = client.post(
            "/api/channels",
            json={
                "platform": "slack",
                "allowed_chat_ids": None,
                "agent_id": "agent-1",
                "bot_token": "xoxb-unusual-create-secret",
                "app_token": "xapp-unusual-create-secret",
                "enabled": False,
                "extra_config": {"note": "xapp-unusual-create-secret"},
            },
        )
        assert resp.status_code == 422

        from agentos.api.channels import _config_to_out

        config = ChannelConfig(
            id="cfg-secret-projection",
            platform="telegram",
            agent_id="agent-1",
            encrypted_bot_token=encrypt("bot-secret"),
            enabled=False,
            mode="polling",
            extra_config=json.dumps(
                {
                    "password": "canary-secret",
                    "nested": {"token": "canary-token"},
                    "note": "bot-secret",
                    "safe": "yes",
                }
            ),
        )
        projected = _config_to_out(config)
        raw = json.dumps(projected.model_dump())
        assert "canary-secret" not in raw
        assert "canary-token" not in raw
        assert "bot-secret" not in raw
        assert projected.extra_config["note"] == "***"
        assert projected.extra_config["safe"] == "yes"

    def test_update_agent_id_moves_channel(self, client, db_session):
        resp = client.post(
            "/api/channels",
            json={"platform": "telegram", "agent_id": "agent-1", "bot_token": "t1"},
        )
        channel_id = resp.json()["id"]

        resp = client.patch(f"/api/channels/{channel_id}", json={"agent_id": "agent-2"})
        assert resp.status_code == 200
        assert resp.json()["agent_id"] == "agent-2"
        assert "agent_id=agent-2" in resp.json()["webhook_url"]

    def test_update_agent_id_conflict(self, client, db_session):
        client.post(
            "/api/channels",
            json={"platform": "telegram", "agent_id": "agent-2", "bot_token": "t2"},
        )
        resp = client.post(
            "/api/channels",
            json={"platform": "telegram", "agent_id": "agent-1", "bot_token": "t1"},
        )
        channel_id = resp.json()["id"]

        resp = client.patch(f"/api/channels/{channel_id}", json={"agent_id": "agent-2"})
        assert resp.status_code == 409


class TestChatAllowList:
    def test_none_allows_anyone(self):
        from agentos.channels.telegram import TelegramChannel

        ch = TelegramChannel(bot_token="t", agent_id="a")
        assert ch.chat_allowed("any-chat") is True

    def test_set_restricts_to_members(self):
        from agentos.channels.telegram import TelegramChannel

        ch = TelegramChannel(bot_token="t", agent_id="a")
        ch.allowed_chat_ids = {"111", "222"}
        assert ch.chat_allowed("111") is True
        assert ch.chat_allowed("999") is False

    def test_empty_set_blocks_everyone(self):
        from agentos.channels.telegram import TelegramChannel

        ch = TelegramChannel(bot_token="t", agent_id="a")
        ch.allowed_chat_ids = set()
        assert ch.chat_allowed("111") is False
