"""W4 Slack Socket Mode protocol, access and delivery regression coverage."""

import asyncio
import json
from collections import deque

import pytest

from agentos.channels import admission
from agentos.channels import slack as slack_module
from agentos.channels.slack import (
    SlackAPIError,
    SlackChannel,
    _SocketReconnect,
)


class FakeWebSocket:
    def __init__(self, frames=()):
        self.frames = deque(json.dumps(frame) for frame in frames)
        self.sent = []
        self.closed = False
        self.close_code = None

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


def _callback(event, *, team_id="T123", is_ext_shared=False):
    """The Events API payload inside a Socket Mode envelope."""
    payload = {
        "type": "event_callback",
        "team_id": team_id,
        "event": event,
    }
    if is_ext_shared:
        payload["is_ext_shared_channel"] = True
    return payload


def _event_payload(event, *, team_id="T123"):
    return {
        "type": "events_api",
        "envelope_id": "env-1",
        "payload": _callback(event, team_id=team_id),
    }


def _mention(**overrides):
    event = {
        "type": "app_mention",
        "channel": "C123",
        "channel_type": "channel",
        "user": "U999",
        "text": "<@UBOT> hello slack",
        "ts": "1700000000.000100",
    }
    event.update(overrides)
    return event


def _channel_message(**overrides):
    event = {
        "type": "message",
        "channel": "C123",
        "channel_type": "channel",
        "user": "U999",
        "text": "thread follow-up",
        "ts": "1700000000.000200",
        "thread_ts": "1700000000.000100",
    }
    event.update(overrides)
    return event


def _dm_message(**overrides):
    event = {
        "type": "message",
        "channel": "D123",
        "channel_type": "im",
        "user": "U999",
        "text": "hi in dm",
        "ts": "1700000000.000300",
    }
    event.update(overrides)
    return event


def _channel(**kwargs):
    ch = SlackChannel(bot_token="xoxb-token", agent_id="agent-1", **kwargs)
    ch.channel_config_id = "cfg-slack"
    ch.app_token = "xapp-token"
    ch.lifecycle_identity = {"id": "UBOT", "bot_id": "B1", "team_id": "T123"}
    return ch


# --- Event normalization ---


@pytest.mark.asyncio
async def test_app_mention_normalizes_thread_scoped_conversation():
    ch = _channel()

    inbound = await ch.receive(_callback(_mention()))

    assert inbound is not None
    assert inbound.channel == "slack"
    assert inbound.external_user_id == "C123"
    assert inbound.actor_id == "U999"
    assert inbound.event_id == "C123:1700000000.000100"
    assert inbound.text == "hello slack"
    assert inbound.conversation_key == "slack:cfg-slack:T123:C123:1700000000.000100"
    assert inbound.reply_address == {
        "chat_id": "C123",
        "thread_id": "1700000000.000100",
        "reply_to_message_id": "1700000000.000100",
    }
    assert ("C123", "1700000000.000100") in ch._admitted_threads


@pytest.mark.asyncio
async def test_mention_inside_existing_thread_uses_thread_ts():
    ch = _channel()

    inbound = await ch.receive(
        _callback(_mention(ts="1700000000.000900", thread_ts="1700000000.000100"))
    )

    assert inbound is not None
    assert inbound.conversation_key == "slack:cfg-slack:T123:C123:1700000000.000100"
    assert inbound.reply_address["thread_id"] == "1700000000.000100"
    assert ("C123", "1700000000.000100") in ch._admitted_threads


@pytest.mark.asyncio
async def test_thread_reply_only_admitted_inside_admitted_thread():
    ch = _channel()

    dropped = await ch.receive(_callback(_channel_message()))
    assert dropped is None

    await ch.receive(_callback(_mention()))
    admitted = await ch.receive(_callback(_channel_message()))

    assert admitted is not None
    assert admitted.conversation_key == "slack:cfg-slack:T123:C123:1700000000.000100"
    assert admitted.reply_address["thread_id"] == "1700000000.000100"
    assert admitted.reply_address["reply_to_message_id"] == "1700000000.000200"


@pytest.mark.asyncio
async def test_unrelated_channel_messages_are_dropped():
    ch = _channel()

    assert await ch.receive(_callback(_channel_message(thread_ts=None))) is None
    assert await ch.receive(_callback(_channel_message(channel="C999", thread_ts="t"))) is None


@pytest.mark.asyncio
async def test_dm_messages_are_channel_scoped_with_thread_routing():
    ch = _channel()

    inbound = await ch.receive(_callback(_dm_message()))

    assert inbound is not None
    assert inbound.conversation_key == "slack:cfg-slack:T123:D123"
    assert inbound.reply_address == {
        "chat_id": "D123",
        "reply_to_message_id": "1700000000.000300",
    }

    threaded = await ch.receive(
        _callback(_dm_message(ts="1700000000.000400", thread_ts="1700000000.000300"))
    )
    assert threaded is not None
    assert threaded.conversation_key == "slack:cfg-slack:T123:D123"
    assert threaded.reply_address["thread_id"] == "1700000000.000300"


@pytest.mark.asyncio
async def test_dm_mention_stays_channel_scoped_but_replies_in_thread():
    ch = _channel()

    inbound = await ch.receive(
        _callback(_mention(channel="D123", channel_type="im", text="<@UBOT|caber> hi"))
    )

    assert inbound is not None
    assert inbound.conversation_key == "slack:cfg-slack:T123:D123"
    assert inbound.reply_address["thread_id"] == "1700000000.000100"
    assert inbound.text == "hi"


@pytest.mark.asyncio
async def test_bot_group_dm_and_system_events_are_dropped():
    ch = _channel()

    assert await ch.receive(_callback(_mention(bot_id="B2"))) is None
    assert await ch.receive(_callback(_mention(user="UBOT"))) is None
    assert await ch.receive(_callback(_mention(subtype="bot_message"))) is None
    assert await ch.receive(_callback(_mention(subtype="message_changed"))) is None
    assert await ch.receive(_callback(_mention(channel_type="mpim"))) is None
    assert await ch.receive(_callback({"type": "reaction_added"})) is None
    assert await ch.receive({"type": "events_api", "payload": {"type": "event_callback"}}) is None


@pytest.mark.asyncio
async def test_foreign_workspace_events_are_dropped():
    ch = _channel()

    inbound = await ch.receive(_callback(_mention(), team_id="T999"))

    assert inbound is None
    assert ch._admitted_threads == {}


@pytest.mark.asyncio
async def test_channel_message_subtypes_file_share_and_thread_broadcast():
    ch = _channel()
    await ch.receive(_callback(_mention()))

    file_share = await ch.receive(
        _callback(_channel_message(subtype="file_share", ts="1700000000.000500"))
    )
    assert file_share is not None

    broadcast = await ch.receive(
        _callback(_channel_message(subtype="thread_broadcast", ts="1700000000.000600"))
    )
    assert broadcast is not None


# --- Envelope processing and ACK ---


@pytest.mark.asyncio
async def test_events_api_envelope_admits_then_acks(monkeypatch):
    ch = _channel()
    ch._socket_ws = FakeWebSocket()
    admitted = []

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    await ch._process_envelope(_event_payload(_mention()))

    assert len(admitted) == 1
    call = admitted[0]
    assert call["platform"] == "slack"
    assert call["channel_config_id"] == "cfg-slack"
    assert call["conversation_key"] == "slack:cfg-slack:T123:C123:1700000000.000100"
    assert call["dedup_key"] == "slack:cfg-slack:C123:1700000000.000100"
    assert ch._socket_ws.sent == [{"envelope_id": "env-1"}]


@pytest.mark.asyncio
async def test_ignored_and_unsupported_envelopes_are_acked_without_work(monkeypatch):
    ch = _channel()
    ch._socket_ws = FakeWebSocket()
    admitted = []

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    await ch._process_envelope(_event_payload(_channel_message()))
    await ch._process_envelope({"type": "interactive", "envelope_id": "env-2"})
    await ch._process_envelope({"type": "slash_commands", "envelope_id": "env-3"})
    await ch._process_envelope({"envelope_id": "env-4"})

    assert admitted == []
    assert ch._socket_ws.sent == [
        {"envelope_id": "env-1"},
        {"envelope_id": "env-2"},
        {"envelope_id": "env-3"},
        {"envelope_id": "env-4"},
    ]


@pytest.mark.asyncio
async def test_processing_failure_leaves_envelope_unacked(monkeypatch):
    ch = _channel()
    ch._socket_ws = FakeWebSocket()

    async def failing_admit(**kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(admission, "admit_and_drain", failing_admit)

    await ch._process_envelope(_event_payload(_mention()))

    assert ch._socket_ws.sent == []


@pytest.mark.asyncio
async def test_disallowed_chat_is_acked_but_never_admitted(monkeypatch):
    ch = _channel()
    ch.allowed_chat_ids = {"C-other"}
    ch._socket_ws = FakeWebSocket()
    admitted = []

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    await ch._process_envelope(_event_payload(_mention()))

    assert admitted == []
    assert ch._socket_ws.sent == [{"envelope_id": "env-1"}]


# --- Socket lifecycle ---


@pytest.mark.asyncio
async def test_start_socket_requires_app_token():
    ch = SlackChannel(bot_token="xoxb-token", agent_id="agent-1")

    with pytest.raises(RuntimeError, match="app-level token"):
        await ch.start_socket()


@pytest.mark.asyncio
async def test_socket_connect_waits_for_hello_then_ready(monkeypatch):
    ch = _channel()
    ws = FakeWebSocket([{"type": "hello", "num_connections": 1}])
    urls = []

    async def fake_open(method, body=None, *, use_app_token=False, form=False):
        assert method == "apps.connections.open"
        assert use_app_token is True
        return {"url": "wss://wss-primary.slack.com/link?t=abc"}

    def fake_connect(url, **kwargs):
        urls.append(url)
        return ws

    monkeypatch.setattr(ch, "_call_api", fake_open)
    monkeypatch.setattr(slack_module, "websocket_connect", fake_connect)

    task = asyncio.create_task(ch._socket_connect_once())
    for _ in range(100):
        if ch.lifecycle_state == "ready":
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert urls == ["wss://wss-primary.slack.com/link?t=abc"]
    assert ch.lifecycle_state == "ready"


@pytest.mark.asyncio
async def test_socket_disconnect_requests_reconnect(monkeypatch):
    ch = _channel()
    ws = FakeWebSocket(
        [
            {"type": "hello", "num_connections": 1},
            {"type": "disconnect", "reason": "link_disabled"},
        ]
    )

    async def fake_open(method, body=None, *, use_app_token=False, form=False):
        return {"url": "wss://wss-primary.slack.com/link?t=abc"}

    monkeypatch.setattr(ch, "_call_api", fake_open)
    monkeypatch.setattr(slack_module, "websocket_connect", lambda *a, **kw: ws)

    with pytest.raises(_SocketReconnect, match="link_disabled"):
        await ch._socket_connect_once()


@pytest.mark.asyncio
async def test_socket_rejects_non_hello_first_frame(monkeypatch):
    ch = _channel()
    ws = FakeWebSocket([{"type": "events_api", "envelope_id": "env-x"}])

    async def fake_open(method, body=None, *, use_app_token=False, form=False):
        return {"url": "wss://wss-primary.slack.com/link?t=abc"}

    monkeypatch.setattr(ch, "_call_api", fake_open)
    monkeypatch.setattr(slack_module, "websocket_connect", lambda *a, **kw: ws)

    with pytest.raises(RuntimeError, match="did not send hello"):
        await ch._socket_connect_once()


@pytest.mark.asyncio
async def test_fatal_apps_connections_open_error_fails_lifecycle(monkeypatch):
    ch = _channel()

    async def fake_connect_once():
        raise SlackAPIError("apps.connections.open", "invalid_auth", status=200)

    exc = SlackAPIError("apps.connections.open", "invalid_auth", status=200)
    exc.slack_error = "invalid_auth"

    async def raising():
        raise exc

    monkeypatch.setattr(ch, "_socket_connect_once", raising)
    await ch._socket_loop()

    assert ch.lifecycle_state == "error"
    assert "invalid_auth" in (ch.lifecycle_error or "")


@pytest.mark.asyncio
async def test_transient_socket_error_reconnects_with_backoff(monkeypatch):
    ch = _channel()
    attempts = []

    async def fake_connect_once():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("socket dropped")
        ch._socket_stop_requested = True
        return None

    monkeypatch.setattr(ch, "_socket_connect_once", fake_connect_once)
    real_sleep = asyncio.sleep

    async def fast_sleep(*_a, **_kw):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    await ch._socket_loop()

    assert len(attempts) == 2
    assert ch.lifecycle_state == "reconnecting"


# --- Delivery ---


@pytest.mark.asyncio
async def test_deliver_posts_threaded_chat_post_message(monkeypatch):
    from agentos.channels.base import OutboundMessage

    ch = _channel()
    calls = []

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        calls.append((method, body))
        return {"ok": True, "ts": "1700000001.000001", "channel": "C123"}

    monkeypatch.setattr(ch, "_call_api", fake_api)

    result = await ch.deliver(
        OutboundMessage(
            session_id="s1",
            text="hello **back**",
            chat_id="C123",
            reply_address={"chat_id": "C123", "thread_id": "1700000000.000100"},
        )
    )

    assert result["success"] is True
    assert result["message_id"] == "1700000001.000001"
    method, body = calls[0]
    assert method == "chat.postMessage"
    assert body["channel"] == "C123"
    assert body["thread_ts"] == "1700000000.000100"
    assert body["text"] == "hello *back*"


@pytest.mark.asyncio
async def test_deliver_without_thread_posts_to_channel_root(monkeypatch):
    from agentos.channels.base import OutboundMessage

    ch = _channel()
    calls = []

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        calls.append((method, body))
        return {"ok": True, "ts": "1700000001.000002"}

    monkeypatch.setattr(ch, "_call_api", fake_api)

    await ch.deliver(OutboundMessage(session_id="s1", text="hi", chat_id="D123"))

    assert calls[0][1]["channel"] == "D123"
    assert "thread_ts" not in calls[0][1]


@pytest.mark.asyncio
async def test_deliver_api_rejection_marks_part_failed(monkeypatch):
    from agentos.channels.base import OutboundMessage

    ch = _channel()

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        raise SlackAPIError("chat.postMessage", "channel_not_found", status=200)

    monkeypatch.setattr(ch, "_call_api", fake_api)

    result = await ch.deliver(OutboundMessage(session_id="s1", text="hi", chat_id="C1"))

    assert result["success"] is False
    assert result["parts"][0]["status"] == "failed"
    assert result.get("uncertain") is not True


@pytest.mark.asyncio
async def test_file_delivery_uses_external_upload_flow(monkeypatch):
    from agentos.channels.base import OutboundFile, OutboundMessage

    ch = _channel()
    calls = []
    uploads = []

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        calls.append((method, body, form))
        if method == "files.getUploadURLExternal":
            return {
                "ok": True,
                "upload_url": "https://files.slack.com/upload/v1/abc",
                "file_id": "F123",
            }
        if method == "files.completeUploadExternal":
            return {"ok": True, "files": [{"id": "F123"}]}
        return {"ok": True, "ts": "1700000001.000003"}

    async def fake_upload(url, data, mime):
        uploads.append((url, data, mime))

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr(ch, "_upload_file_bytes", fake_upload)

    result = await ch.deliver(
        OutboundMessage(
            session_id="s1",
            text="",
            chat_id="C123",
            reply_address={"chat_id": "C123", "thread_id": "1700000000.000100"},
            files=[
                OutboundFile(
                    id="of-1",
                    filename="report.pdf",
                    mime_type="application/pdf",
                    data=b"%PDF-fake",
                    caption="here you go",
                )
            ],
        )
    )

    assert result["success"] is True
    methods = [m for m, _, _ in calls]
    assert methods == [
        "files.getUploadURLExternal",
        "files.completeUploadExternal",
    ]
    # Slack's files.* external-upload methods reject JSON bodies.
    assert all(form for _, _, form in calls)
    complete = calls[1][1]
    assert complete["channel_id"] == "C123"
    assert complete["thread_ts"] == "1700000000.000100"
    assert complete["files"] == [{"id": "F123", "title": "report.pdf"}]
    assert complete["initial_comment"] == "here you go"
    assert uploads == [("https://files.slack.com/upload/v1/abc", b"%PDF-fake", "application/pdf")]
    file_part = result["parts"][0]
    assert file_part["status"] == "sent"
    assert file_part["slack_file_id"] == "F123"


@pytest.mark.asyncio
async def test_file_delivery_never_uses_retired_files_upload(monkeypatch):
    from agentos.channels.base import OutboundFile, OutboundMessage

    ch = _channel()
    methods = []

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        methods.append(method)
        if method == "files.getUploadURLExternal":
            return {"upload_url": "https://files.slack.com/u", "file_id": "F1"}
        return {"ok": True}

    async def fake_upload(url, data, mime):
        return None

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr(ch, "_upload_file_bytes", fake_upload)

    await ch.deliver(
        OutboundMessage(
            session_id="s1",
            text="",
            chat_id="C1",
            files=[OutboundFile(id="f", filename="a.txt", mime_type="text/plain", data=b"x")],
        )
    )

    assert "files.upload" not in methods


@pytest.mark.asyncio
async def test_complete_upload_transport_error_is_uncertain(monkeypatch):
    from agentos.channels.base import OutboundFile, OutboundMessage

    ch = _channel()

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        if method == "files.getUploadURLExternal":
            return {"upload_url": "https://files.slack.com/u", "file_id": "F9"}
        raise RuntimeError("connection reset")

    async def fake_upload(url, data, mime):
        return None

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr(ch, "_upload_file_bytes", fake_upload)

    result = await ch.deliver(
        OutboundMessage(
            session_id="s1",
            text="",
            chat_id="C1",
            files=[OutboundFile(id="f", filename="a.txt", mime_type="text/plain", data=b"x")],
        )
    )

    part = result["parts"][0]
    assert part["status"] == "uncertain"
    assert part["uncertain"] is True
    assert part["slack_file_id"] == "F9"


# --- Formatting ---


def test_format_text_converts_markdown_to_mrkdwn():
    ch = _channel()

    out = ch.format_text("## Title\n**bold** and [link](https://example.com) & <tag>")

    assert "*Title*" in out
    assert "*bold*" in out
    assert "<https://example.com|link>" in out
    assert "&amp;" in out
    assert "&lt;tag&gt;" in out
    assert "**" not in out


# --- Inbound files ---


@pytest.mark.asyncio
async def test_hosted_files_stage_as_remote_attachments():
    ch = _channel()
    event = _mention(
        text="",
        files=[
            {
                "id": "F1",
                "name": "photo.png",
                "mimetype": "image/png",
                "size": 1234,
                "mode": "hosted",
                "url_private": "https://files.slack.com/files-pri/T1-F1/photo.png",
            }
        ],
    )

    inbound = await ch.receive(_callback(event))

    assert inbound is not None
    assert inbound.attachments is not None
    att = inbound.attachments[0]
    assert att.type == "image"
    assert att.filename == "photo.png"
    assert att.remote["url"].startswith("https://files.slack.com/")
    assert att.data == ""


@pytest.mark.asyncio
async def test_non_hosted_files_are_skipped_with_notice():
    ch = _channel()
    event = _mention(
        files=[
            {
                "id": "F2",
                "name": "external.pdf",
                "mode": "external",
                "url_private": "https://files.slack.com/x",
            }
        ],
    )

    inbound = await ch.receive(_callback(event))

    assert inbound is not None
    assert not inbound.attachments
    assert "external.pdf" in (inbound.notice or "")


@pytest.mark.asyncio
async def test_materialize_rejects_foreign_download_host():
    ch = _channel()
    inbound = await ch.receive(
        _callback(
            _mention(
                files=[
                    {
                        "id": "F3",
                        "name": "evil.png",
                        "mimetype": "image/png",
                        "size": 10,
                        "mode": "hosted",
                        "url_private": "https://evil.example.com/steal",
                    }
                ]
            )
        )
    )
    assert inbound is not None

    await ch.materialize_attachments(inbound)

    assert not inbound.attachments
    assert "not on an allowed host" in (inbound.notice or "")


@pytest.mark.asyncio
async def test_materialize_downloads_with_bearer_auth(monkeypatch):
    ch = _channel()
    inbound = await ch.receive(
        _callback(
            _mention(
                files=[
                    {
                        "id": "F4",
                        "name": "doc.txt",
                        "mimetype": "text/plain",
                        "size": 5,
                        "mode": "hosted",
                        "url_private": "https://files.slack.com/files-pri/T1-F4/doc.txt",
                    }
                ]
            )
        )
    )
    assert inbound is not None

    seen = {}

    class FakeStream:
        status_code = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self, _n):
            yield b"hello"

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None):
            seen["headers"] = headers
            seen["url"] = url
            return FakeStream()

    monkeypatch.setattr(slack_module.httpx, "AsyncClient", FakeClient)

    await ch.materialize_attachments(inbound)

    assert seen["headers"]["Authorization"] == "Bearer xoxb-token"
    att = inbound.attachments[0]
    assert att.remote is None
    assert att.data


@pytest.mark.asyncio
async def test_materialize_refuses_foreign_redirect(monkeypatch):
    ch = _channel()
    inbound = await ch.receive(
        _callback(
            _mention(
                files=[
                    {
                        "id": "F5",
                        "name": "doc.txt",
                        "mimetype": "text/plain",
                        "size": 5,
                        "mode": "hosted",
                        "url_private": "https://files.slack.com/files-pri/T1-F5/doc.txt",
                    }
                ]
            )
        )
    )
    assert inbound is not None

    class FakeStream:
        status_code = 302
        headers = {"location": "https://evil.example.com/collect"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self, _n):
            yield b""
            raise AssertionError("must not read body")

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None):
            return FakeStream()

    monkeypatch.setattr(slack_module.httpx, "AsyncClient", FakeClient)

    await ch.materialize_attachments(inbound)

    assert not inbound.attachments
    assert "redirected off Slack" in (inbound.notice or "")


# --- API helper ---


@pytest.mark.asyncio
async def test_call_api_raises_on_ok_false(monkeypatch):
    ch = _channel()

    class FakeResp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"ok": False, "error": "channel_not_found"}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            return FakeResp()

    monkeypatch.setattr(slack_module.httpx, "AsyncClient", FakeClient)

    with pytest.raises(SlackAPIError, match="channel_not_found") as err:
        await ch._call_api("chat.postMessage", {"channel": "C1", "text": "x"})
    assert err.value.definitive_rejection is True


@pytest.mark.asyncio
async def test_call_api_form_mode_sends_urlencoded_body(monkeypatch):
    """files.* methods require form encoding; complex values are JSON strings."""
    import json as _json

    ch = _channel()
    seen = {}

    class FakeResp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"ok": True, "upload_url": "https://files.slack.com/u", "file_id": "F1"}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, data=None, headers=None):
            seen["json"] = json
            seen["data"] = data
            return FakeResp()

    monkeypatch.setattr(slack_module.httpx, "AsyncClient", FakeClient)

    await ch._call_api(
        "files.getUploadURLExternal",
        {"filename": "a.txt", "length": 3, "files": [{"id": "F1"}]},
        form=True,
    )

    assert seen["json"] is None
    assert seen["data"]["filename"] == "a.txt"
    assert seen["data"]["length"] == "3"
    assert _json.loads(seen["data"]["files"]) == [{"id": "F1"}]


# --- Slack Connect exclusion ---


@pytest.mark.asyncio
async def test_slack_connect_events_are_dropped_before_admission():
    ch = _channel()
    await ch.receive(_callback(_mention()))

    # The shared-channel flag lives on the event_callback wrapper.
    shared_mention = await ch.receive(
        _callback(_mention(ts="1700000000.000700"), is_ext_shared=True)
    )
    assert shared_mention is None

    foreign_mention = await ch.receive(
        _callback(_mention(ts="1700000000.000800", user_team="T999"))
    )
    assert foreign_mention is None

    # Shared/foreign traffic stays out even inside an admitted thread.
    assert (
        await ch.receive(_callback(_channel_message(ts="1700000000.000900"), is_ext_shared=True))
        is None
    )
    assert (
        await ch.receive(_callback(_channel_message(ts="1700000000.000901", user_team="T999")))
        is None
    )

    # An event-level flag is still honored as a backstop.
    assert (
        await ch.receive(_callback(_mention(ts="1700000000.000950", is_ext_shared_channel=True)))
        is None
    )

    # A same-workspace user_team does not trip the guard.
    internal = await ch.receive(
        _callback(_channel_message(ts="1700000000.000902", user_team="T123"))
    )
    assert internal is not None


@pytest.mark.asyncio
async def test_shared_channel_envelope_is_acked_without_admission(monkeypatch):
    ch = _channel()
    ch._socket_ws = FakeWebSocket()
    admitted = []

    async def fake_admit_and_drain(**kwargs):
        admitted.append(kwargs)

    monkeypatch.setattr(admission, "admit_and_drain", fake_admit_and_drain)

    envelope = _event_payload(_mention())
    envelope["payload"]["is_ext_shared_channel"] = True
    await ch._process_envelope(envelope)

    assert admitted == []
    assert ch._socket_ws.sent == [{"envelope_id": "env-1"}]
    assert ch._admitted_threads == {}


# --- Durable thread recovery ---


@pytest.mark.asyncio
async def test_admitted_threads_recover_from_durable_admissions(db):
    from agentos.models.channel_admission import ChannelAdmission

    def row(key: str, dedup: str, config: str = "cfg-slack") -> ChannelAdmission:
        return ChannelAdmission(
            platform="slack",
            channel_config_id=config,
            agent_id="agent-1",
            conversation_key=key,
            dedup_key=dedup,
            payload_json="{}",
        )

    db.add(row("slack:cfg-slack:T123:C123:1700000000.000100", "d1"))
    db.add(row("slack:cfg-slack:T123:D123", "d2"))  # DM-scoped: no thread segment
    db.add(row("slack:cfg-other:T123:C999:1700000000.000777", "d3", config="cfg-other"))
    await db.commit()

    fresh = _channel()  # a reloaded adapter starts with an empty cache
    await fresh._recover_admitted_threads()

    assert ("C123", "1700000000.000100") in fresh._admitted_threads
    assert ("C999", "1700000000.000777") not in fresh._admitted_threads
    assert all(chat != "D123" for chat, _ in fresh._admitted_threads)

    reply = await fresh.receive(_callback(_channel_message()))
    assert reply is not None
    assert reply.conversation_key == "slack:cfg-slack:T123:C123:1700000000.000100"


@pytest.mark.asyncio
async def test_start_socket_recovers_threads_before_connecting(monkeypatch):
    ch = _channel()
    calls = []

    async def fake_recover():
        calls.append("recover")

    async def fake_loop():
        ch._mark_socket_start_outcome()
        await asyncio.Event().wait()

    monkeypatch.setattr(ch, "_recover_admitted_threads", fake_recover)
    monkeypatch.setattr(ch, "_socket_loop", fake_loop)

    await ch.start_socket()
    assert calls == ["recover"]
    await ch.stop_socket()


@pytest.mark.asyncio
async def test_thread_reply_consults_durable_provenance_on_cache_miss(db):
    """A cache miss must not drop a reply whose thread has durable admissions."""
    from agentos.models.channel_admission import ChannelAdmission

    db.add(
        ChannelAdmission(
            platform="slack",
            channel_config_id="cfg-slack",
            agent_id="agent-1",
            conversation_key="slack:cfg-slack:T123:C123:1700000000.000100",
            dedup_key="d-provenance",
            payload_json="{}",
        )
    )
    await db.commit()

    ch = _channel()  # empty cache — post-eviction or pre-recovery miss
    reply = await ch.receive(_callback(_channel_message()))

    assert reply is not None
    assert reply.conversation_key == "slack:cfg-slack:T123:C123:1700000000.000100"
    assert ("C123", "1700000000.000100") in ch._admitted_threads


@pytest.mark.asyncio
async def test_thread_reply_without_provenance_is_dropped_and_negative_cached(db):
    ch = _channel()

    assert await ch.receive(_callback(_channel_message())) is None
    assert await ch.receive(_callback(_channel_message(ts="1700000000.000201"))) is None

    assert ("C123", "1700000000.000100") in ch._unadmitted_threads
    assert ch._admitted_threads == {}


@pytest.mark.asyncio
async def test_evicted_thread_recovers_via_durable_provenance(db):
    """The reviewer's scenario: >1,024 threads push an active one out of the
    bounded cache — its next reply must still reach durable provenance."""
    from agentos.models.channel_admission import ChannelAdmission

    db.add(
        ChannelAdmission(
            platform="slack",
            channel_config_id="cfg-slack",
            agent_id="agent-1",
            conversation_key="slack:cfg-slack:T123:C123:1700000000.000100",
            dedup_key="d-evicted",
            payload_json="{}",
        )
    )
    await db.commit()

    ch = _channel()
    ch._remember_thread("C123", "1700000000.000100")
    for i in range(slack_module.SLACK_ADMITTED_THREADS_MAX + 1):
        ch._remember_thread("C999", f"1700001000.{i:06d}")
    assert ("C123", "1700000000.000100") not in ch._admitted_threads

    reply = await ch.receive(_callback(_channel_message()))

    assert reply is not None
    assert ("C123", "1700000000.000100") in ch._admitted_threads


@pytest.mark.asyncio
async def test_thread_lookup_failure_leaves_envelope_unacked(monkeypatch):
    """A transient provenance-lookup error must propagate so the envelope is
    retried by Slack — never ACKed as intentionally ignored."""
    import agentos.db as db_module

    ch = _channel()
    ch._socket_ws = FakeWebSocket()

    def broken_factory():
        raise RuntimeError("db down")

    monkeypatch.setattr(db_module, "async_session_factory", broken_factory)

    await ch._process_envelope(_event_payload(_channel_message()))

    assert ch._socket_ws.sent == []


# --- Ambiguous API outcomes ---


def _stub_slack_response(monkeypatch, ch, *, status, json_body=None, bad_json=False):
    class FakeResp:
        status_code = status
        headers = {}
        text = ""

        def json(self):
            if bad_json:
                raise ValueError("not json")
            return json_body

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, data=None, headers=None):
            return FakeResp()

    monkeypatch.setattr(slack_module.httpx, "AsyncClient", FakeClient)


@pytest.mark.asyncio
async def test_call_api_internal_error_is_ambiguous(monkeypatch):
    ch = _channel()
    _stub_slack_response(
        monkeypatch, ch, status=200, json_body={"ok": False, "error": "internal_error"}
    )

    with pytest.raises(SlackAPIError) as err:
        await ch._call_api("chat.postMessage", {"channel": "C1", "text": "x"})
    assert err.value.definitive_rejection is False
    assert err.value.slack_error == "internal_error"


@pytest.mark.asyncio
async def test_call_api_http_500_is_ambiguous(monkeypatch):
    ch = _channel()
    _stub_slack_response(
        monkeypatch, ch, status=500, json_body={"ok": False, "error": "internal_error"}
    )

    with pytest.raises(SlackAPIError) as err:
        await ch._call_api("chat.postMessage", {"channel": "C1", "text": "x"})
    assert err.value.definitive_rejection is False


@pytest.mark.asyncio
async def test_call_api_malformed_200_is_ambiguous(monkeypatch):
    ch = _channel()
    _stub_slack_response(monkeypatch, ch, status=200, bad_json=True)

    with pytest.raises(SlackAPIError) as err:
        await ch._call_api("chat.postMessage", {"channel": "C1", "text": "x"})
    assert err.value.definitive_rejection is False
    assert err.value.slack_error == "invalid_response"


@pytest.mark.asyncio
async def test_deliver_internal_error_marks_part_uncertain(monkeypatch):
    from agentos.channels.base import OutboundMessage

    ch = _channel()

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        raise SlackAPIError("chat.postMessage", "internal_error", status=200, definitive=False)

    monkeypatch.setattr(ch, "_call_api", fake_api)

    result = await ch.deliver(OutboundMessage(session_id="s1", text="hi", chat_id="C1"))

    assert result["success"] is False
    assert result["parts"][0]["status"] == "uncertain"
    assert result["uncertain"] is True


# --- File caption escaping ---


@pytest.mark.asyncio
async def test_file_caption_escapes_slack_control_syntax(monkeypatch):
    from agentos.channels.base import OutboundFile, OutboundMessage

    ch = _channel()
    completes = []

    async def fake_api(method, body=None, *, use_app_token=False, form=False):
        if method == "files.getUploadURLExternal":
            return {"upload_url": "https://files.slack.com/u", "file_id": "F7"}
        if method == "files.completeUploadExternal":
            completes.append(body)
            return {"ok": True}
        return {"ok": True, "ts": "1700000001.000009"}

    async def fake_upload(url, data, mime):
        return None

    monkeypatch.setattr(ch, "_call_api", fake_api)
    monkeypatch.setattr(ch, "_upload_file_bytes", fake_upload)

    await ch.deliver(
        OutboundMessage(
            session_id="s1",
            text="",
            chat_id="C1",
            files=[
                OutboundFile(
                    id="f",
                    filename="a.txt",
                    mime_type="text/plain",
                    data=b"x",
                    caption="ping <!channel> and <@U123> **now**",
                )
            ],
        )
    )

    assert completes[0]["initial_comment"] == "ping &lt;!channel&gt; and &lt;@U123&gt; *now*"
