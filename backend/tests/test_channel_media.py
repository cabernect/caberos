"""v0.2.8/W6 — channel images & files.

Covers the shared media contract: deferred Telegram inbound downloads after
the access check, visible notices for unsupported media, opt-in
``channel_send_file`` selection with snapshot bytes + durable rows, per-part
delivery receipts, and ``result_destination.file_policy`` gating for
scheduled delivery.
"""

import base64
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from agentos import channel_outbound as outbound_svc
from agentos import scheduler as svc
from agentos.capabilities.builtin import register_builtin_capabilities
from agentos.capabilities.catalog import (
    CHANNEL_FILE_CAPABILITY_NAMES,
    is_capability_granted,
)
from agentos.capabilities.registry import registry
from agentos.capabilities.tools import channel as channel_tools
from agentos.channels.base import OutboundFile, OutboundMessage
from agentos.channels.media import (
    MAX_FILE_BYTES,
    MAX_IMAGE_BYTES,
    MediaError,
    max_bytes_for,
    sanitize_filename,
    validate_media_sizes,
)
from agentos.channels.registry import _active_channels
from agentos.channels.telegram import TelegramChannel
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.models.agent import Agent
from agentos.models.channel_config import ChannelConfig
from agentos.models.channel_outbound import ChannelOutboundFile
from agentos.models.contact import Contact
from agentos.models.run import Message, Run
from agentos.models.schedule import Schedule, ScheduleOccurrence
from agentos.models.session import Session

AGENT_ID = "media-agent"
CHAT = "chat-1"


@pytest.fixture(autouse=True)
def _setup_caps():
    registry._caps.clear()
    register_builtin_capabilities()
    yield
    registry._caps.clear()


@pytest.fixture
def outbound_root(tmp_path, monkeypatch):
    root = tmp_path / "channel-outbound"
    monkeypatch.setattr(outbound_svc, "storage_root", lambda: root)
    return root


def _agent_config(caps=None):
    kwargs = {
        "id": AGENT_ID,
        "name": "Media Agent",
        "model": ModelConfig(provider_id="p1", name="m1"),
    }
    if caps is not None:
        kwargs["capabilities"] = [CapabilityGrant(name=c) for c in caps]
    return AgentConfig(**kwargs)


@pytest_asyncio.fixture
async def env(db, outbound_root):
    """Agent + channel session + restricted Telegram channel config."""
    db.add(Agent(id=AGENT_ID, name="Media Agent", enabled=True))
    db.add(
        ChannelConfig(
            id="chan-1",
            platform="telegram",
            agent_id=AGENT_ID,
            encrypted_bot_token="x",
            enabled=True,
            extra_config=json.dumps({"allowed_chat_ids": [CHAT]}),
        )
    )
    db.add(Contact(id="c1", channel="telegram", bot_id=AGENT_ID, external_user_id=CHAT))
    db.add(
        Session(
            id="s1",
            agent_id=AGENT_ID,
            contact_id="c1",
            channel="telegram",
            external_user_id=CHAT,
        )
    )
    db.add(
        Run(
            id="r1",
            session_id="s1",
            contact_id="c1",
            agent_id=AGENT_ID,
            status="running",
            trigger="user_message",
        )
    )
    await db.commit()

    ch = TelegramChannel(bot_token="tok", agent_id=AGENT_ID)
    _active_channels[("telegram", AGENT_ID)] = ch
    yield ch
    _active_channels.pop(("telegram", AGENT_ID), None)


def _kwargs(db, config, workspace, **extra):
    return {
        "db": db,
        "agent_id": AGENT_ID,
        "agent_config": config,
        "run_id": "r1",
        "session_id": "s1",
        "session_channel": "telegram",
        "trigger": "user_message",
        "sandbox_mode": "strict",
        **extra,
    }


# --- media helpers -------------------------------------------------------------


def test_max_bytes_for():
    assert max_bytes_for("image/png") == MAX_IMAGE_BYTES
    assert max_bytes_for("application/pdf") == MAX_FILE_BYTES


def test_validate_media_sizes_count():
    with pytest.raises(MediaError, match="at most"):
        validate_media_sizes([("text/plain", 1)] * 9)


def test_validate_media_sizes_per_file_and_total():
    with pytest.raises(MediaError, match="limited"):
        validate_media_sizes([("image/png", MAX_IMAGE_BYTES + 1)])
    with pytest.raises(MediaError, match="per-message"):
        validate_media_sizes([("application/octet-stream", MAX_FILE_BYTES)] * 3)


def test_sanitize_filename():
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("my file (1).pdf") == "my file (1).pdf"
    assert sanitize_filename("bad<>:name.txt") == "bad___name.txt"
    assert sanitize_filename("") == "file"
    assert sanitize_filename(None) == "file"
    assert "/" not in sanitize_filename("a/b/c.png")


# --- Telegram inbound ----------------------------------------------------------


def _photo_update(caption="look at this", file_size=1234):
    return {
        "message": {
            "message_id": 7,
            "chat": {"id": 555},
            "from": {"id": 1},
            "caption": caption,
            "photo": [
                {"file_id": "small", "file_unique_id": "u1", "width": 90, "file_size": 100},
                {
                    "file_id": "large",
                    "file_unique_id": "u2",
                    "width": 1280,
                    "file_size": file_size,
                },
            ],
        }
    }


@pytest.mark.asyncio
async def test_receive_photo_stages_remote_attachment():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(_photo_update())
    assert inbound is not None
    assert inbound.text == "look at this"
    assert len(inbound.attachments) == 1
    att = inbound.attachments[0]
    assert att.type == "image"
    assert att.mime_type == "image/jpeg"
    assert att.remote["file_id"] == "large"  # largest size picked
    assert att.data == ""  # no bytes before the access check


@pytest.mark.asyncio
async def test_receive_document_with_caption():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    payload = {
        "message": {
            "message_id": 9,
            "chat": {"id": 555},
            "caption": "summarize",
            "document": {
                "file_id": "doc1",
                "file_unique_id": "du1",
                "file_name": "report final.pdf",
                "mime_type": "application/pdf",
                "file_size": 5000,
            },
        }
    }
    inbound = await ch.receive(payload)
    att = inbound.attachments[0]
    assert att.type == "file"
    assert att.mime_type == "application/pdf"
    assert att.filename == "report final.pdf"
    assert att.remote["file_id"] == "doc1"


@pytest.mark.asyncio
async def test_receive_photo_without_caption_needs_prompt_text():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(_photo_update(caption=""))
    assert inbound.text == "[sent an attachment]"


@pytest.mark.asyncio
async def test_receive_video_produces_notice_not_silence():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(
        {
            "message": {
                "message_id": 11,
                "chat": {"id": 555},
                "video": {"file_id": "v1"},
            }
        }
    )
    assert inbound is not None
    assert inbound.notice
    assert not inbound.attachments


@pytest.mark.asyncio
async def test_materialize_downloads_bounded_bytes(monkeypatch):
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(_photo_update())
    payload_bytes = b"\xff\xd8\xfffake-jpeg-bytes"

    async def fake_call(method, body=None):
        assert method == "getFile"
        return {"ok": True, "result": {"file_path": "photos/file_1.jpg"}}

    ch._call_api = AsyncMock(side_effect=fake_call)
    download = AsyncMock(return_value=payload_bytes)
    monkeypatch.setattr("agentos.channels.telegram.download_bounded", download)

    await ch.materialize_attachments(inbound)
    att = inbound.attachments[0]
    assert att.remote is None
    assert base64.b64decode(att.data) == payload_bytes
    assert att.base64_encoded is True
    download.assert_awaited_once()
    url = download.await_args.args[0]
    assert url.startswith("https://api.telegram.org/file/bot")


@pytest.mark.asyncio
async def test_materialize_oversize_rejected_before_download(monkeypatch):
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(_photo_update(file_size=MAX_IMAGE_BYTES + 1))
    ch._call_api = AsyncMock()
    monkeypatch.setattr("agentos.channels.telegram.download_bounded", AsyncMock())

    await ch.materialize_attachments(inbound)
    assert inbound.attachments == []
    assert "channel limit" in inbound.notice
    ch._call_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_materialize_failure_leaves_visible_notice():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(_photo_update())
    ch._call_api = AsyncMock(return_value={"ok": False})

    await ch.materialize_attachments(inbound)
    assert inbound.attachments == []
    assert "couldn't be downloaded" in inbound.notice


@pytest.mark.asyncio
async def test_materialize_rejects_unsafe_file_path(monkeypatch):
    ch = TelegramChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(_photo_update())
    ch._call_api = AsyncMock(return_value={"ok": True, "result": {"file_path": "../secrets/token"}})
    download = AsyncMock()
    monkeypatch.setattr("agentos.channels.telegram.download_bounded", download)

    await ch.materialize_attachments(inbound)
    assert inbound.attachments == []
    download.assert_not_awaited()


# --- Telegram outbound ---------------------------------------------------------


def _outbound(files=None, text="done"):
    return OutboundMessage(
        session_id="s1",
        text=text,
        chat_id=CHAT,
        files=files or [],
    )


@pytest.mark.asyncio
async def test_deliver_small_image_uses_sendphoto():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    calls = []

    async def fake_api(method, body=None):
        calls.append(("api", method))
        return {"ok": True, "result": {"message_id": 1}}

    async def fake_multipart(method, fields, field, filename, mime, data):
        calls.append(("upload", method, field, filename, mime, data))
        return {"ok": True, "result": {"message_id": 2}}

    ch._call_api = AsyncMock(side_effect=fake_api)
    ch._call_api_multipart = AsyncMock(side_effect=fake_multipart)

    result = await ch.deliver(
        _outbound(files=[OutboundFile("f1", "pic.png", "image/png", b"\x89PNG", "a pic")])
    )
    assert result["success"] is True
    methods = [c[1] for c in calls if c[0] == "upload"]
    assert methods == ["sendPhoto"]
    file_part = next(p for p in result["parts"] if p["kind"] == "file")
    assert file_part["status"] == "sent"
    assert file_part["file_id"] == "f1"
    assert file_part["message_id"] == 2


@pytest.mark.asyncio
async def test_deliver_large_image_and_document_use_senddocument():
    ch = TelegramChannel(bot_token="t", agent_id="a")
    methods = []

    async def fake_api(method, body=None):
        return {"ok": True, "result": {"message_id": 1}}

    async def fake_multipart(method, fields, field, filename, mime, data):
        methods.append(method)
        return {"ok": True, "result": {"message_id": 3}}

    ch._call_api = AsyncMock(side_effect=fake_api)
    ch._call_api_multipart = AsyncMock(side_effect=fake_multipart)

    big = b"x" * (10 * 1024 * 1024 + 1)  # over the sendPhoto ceiling
    await ch.deliver(
        _outbound(
            files=[
                OutboundFile("f1", "big.png", "image/png", big),
                OutboundFile("f2", "data.csv", "text/csv", b"a,b\n1,2"),
            ]
        )
    )
    assert methods == ["sendDocument", "sendDocument"]


@pytest.mark.asyncio
async def test_deliver_file_failure_is_per_part_not_silent():
    ch = TelegramChannel(bot_token="t", agent_id="a")

    async def fake_api(method, body=None):
        return {"ok": True, "result": {"message_id": 1}}

    async def fake_multipart(method, fields, field, filename, mime, data):
        return {"ok": False, "description": "file too big"}

    ch._call_api = AsyncMock(side_effect=fake_api)
    ch._call_api_multipart = AsyncMock(side_effect=fake_multipart)

    result = await ch.deliver(
        _outbound(files=[OutboundFile("f1", "a.pdf", "application/pdf", b"x")])
    )
    assert result["success"] is False
    part = next(p for p in result["parts"] if p["kind"] == "file")
    assert part["status"] == "failed"
    assert part["error"] == "file too big"


@pytest.mark.asyncio
async def test_deliver_file_transport_error_is_uncertain():
    ch = TelegramChannel(bot_token="t", agent_id="a")

    async def fake_api(method, body=None):
        return {"ok": True, "result": {"message_id": 1}}

    async def fake_multipart(method, fields, field, filename, mime, data):
        raise ConnectionError("socket reset")

    ch._call_api = AsyncMock(side_effect=fake_api)
    ch._call_api_multipart = AsyncMock(side_effect=fake_multipart)

    result = await ch.deliver(
        _outbound(files=[OutboundFile("f1", "a.pdf", "application/pdf", b"x")])
    )
    part = next(p for p in result["parts"] if p["kind"] == "file")
    assert part["status"] == "uncertain"


# --- opt-in grant ---------------------------------------------------------------


def test_channel_send_file_is_opt_in_only():
    assert "channel_send_file" in CHANNEL_FILE_CAPABILITY_NAMES
    # capabilities=None (legacy all-tools) must NOT include it.
    assert is_capability_granted(_agent_config(caps=None), "channel_send_file") is False
    # Explicit grant does.
    assert (
        is_capability_granted(_agent_config(caps=["channel_send_file"]), "channel_send_file")
        is True
    )


@pytest.mark.asyncio
async def test_telegram_delivery_carries_thread_reply_address():
    channel = TelegramChannel(bot_token="tok", agent_id=AGENT_ID)
    calls = []

    async def fake_call(method, payload=None):
        calls.append((method, payload or {}))
        return {"ok": True, "result": {"message_id": 88}}

    channel._call_api = fake_call
    result = await channel.deliver(
        OutboundMessage(
            session_id="s1",
            text="hello",
            chat_id=CHAT,
            reply_to_message_id="m-1",
            reply_address={"chat_id": CHAT, "thread_id": "topic-7"},
        )
    )

    assert result["success"] is True
    assert calls[0][1]["message_thread_id"] == "topic-7"
    assert calls[0][1]["reply_to_message_id"] == "m-1"


# --- channel_send_file tool -----------------------------------------------------


@pytest.mark.asyncio
async def test_send_file_happy_path_snapshots_bytes(db, env, tmp_path, outbound_root):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.txt").write_bytes(b"quarterly numbers")
    config = _agent_config(caps=["channel_send_file"])

    session = await db.get(Session, "s1")
    session.reply_address = json.dumps(
        {"chat_id": CHAT, "thread_id": "topic-7", "reply_to_message_id": "m-9"}
    )
    await db.commit()
    result = await channel_tools.channel_send_file(
        {"path": "report.txt", "caption": "Q3"},
        str(ws),
        **_kwargs(db, config, ws),
    )
    assert result["ok"] is True
    row = await db.get(ChannelOutboundFile, result["file_id"])
    assert row is not None
    assert row.channel == "telegram"
    assert row.chat_id == CHAT
    assert row.run_id == "r1"
    assert row.session_id == "s1"
    assert row.filename == "report.txt"
    assert row.status == "pending"
    assert json.loads(row.reply_address) == {
        "chat_id": CHAT,
        "thread_id": "topic-7",
        "reply_to_message_id": "m-9",
    }
    # Snapshot bytes are pinned on disk and hash-verified.
    snap = outbound_root / row.id
    assert snap.read_bytes() == b"quarterly numbers"
    assert row.sha256


@pytest.mark.asyncio
async def test_send_file_row_prefers_the_runs_own_reply_address(db, env, tmp_path, outbound_root):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.txt").write_bytes(b"numbers")
    session = await db.get(Session, "s1")
    session.reply_address = json.dumps({"chat_id": CHAT, "thread_id": "newer-topic"})
    run = await db.get(Run, "r1")
    run.reply_address = json.dumps({"chat_id": CHAT, "thread_id": "owning-topic"})
    await db.commit()

    result = await channel_tools.channel_send_file(
        {"path": "report.txt"},
        str(ws),
        **_kwargs(db, _agent_config(caps=["channel_send_file"]), ws),
    )
    assert result["ok"] is True
    row = await db.get(ChannelOutboundFile, result["file_id"])
    assert json.loads(row.reply_address)["thread_id"] == "owning-topic"


@pytest.mark.asyncio
async def test_selected_file_delivery_uses_the_run_reply_address(db, env, tmp_path, outbound_root):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.txt").write_bytes(b"quarterly numbers")
    session = await db.get(Session, "s1")
    session.reply_address = json.dumps({"chat_id": CHAT, "thread_id": "topic-7"})
    db.add(
        Message(
            id="m-assistant-d03",
            run_id="r1",
            role="assistant",
            content="Here is the report",
            seq=1,
        )
    )
    await db.commit()
    config = _agent_config(caps=["channel_send_file"])
    selected = await channel_tools.channel_send_file(
        {"path": "report.txt"}, str(ws), **_kwargs(db, config, ws)
    )
    assert selected["ok"] is True

    class CaptureChannel:
        bot_token = "tok"

        def __init__(self):
            self.outbound = None

        async def deliver(self, outbound):
            self.outbound = outbound
            return {
                "success": True,
                "parts": [
                    {"kind": "text", "status": "sent"},
                    *[{"kind": "file", "file_id": f.id, "status": "sent"} for f in outbound.files],
                ],
            }

    capture = CaptureChannel()
    reply_address = {"chat_id": CHAT, "thread_id": "topic-7", "reply_to_message_id": "m-9"}
    result = await outbound_svc.deliver_run_reply(
        capture,
        run_id="r1",
        session_id="s1",
        chat_id=CHAT,
        reply_to_message_id="m-9",
        reply_address=reply_address,
    )

    assert result["success"] is True
    assert capture.outbound.reply_address == reply_address
    assert len(capture.outbound.files) == 1
    row = await db.get(ChannelOutboundFile, selected["file_id"])
    assert row.status == "sent"
    assert json.loads(row.reply_address)["thread_id"] == "topic-7"


@pytest.mark.asyncio
async def test_send_file_rejects_disallowed_chat(db, env, tmp_path, outbound_root):
    # Session chat not in the channel allow-list.
    db.add(Contact(id="c2", channel="telegram", bot_id=AGENT_ID, external_user_id="bad"))
    db.add(
        Session(
            id="s2",
            agent_id=AGENT_ID,
            contact_id="c2",
            channel="telegram",
            external_user_id="bad",
        )
    )
    await db.commit()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("x")
    config = _agent_config(caps=["channel_send_file"])

    result = await channel_tools.channel_send_file(
        {"path": "a.txt"},
        str(ws),
        **_kwargs(db, config, ws, session_id="s2"),
    )
    assert result["ok"] is False
    assert "allowed" in result["error"]


@pytest.mark.asyncio
async def test_send_file_rejects_dashboard_session(db, env, tmp_path, outbound_root):
    db.add(Contact(id="c3", channel="dashboard_chat", bot_id=AGENT_ID, external_user_id="u"))
    db.add(Session(id="s3", agent_id=AGENT_ID, contact_id="c3", channel=None))
    await db.commit()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("x")
    config = _agent_config(caps=["channel_send_file"])

    result = await channel_tools.channel_send_file(
        {"path": "a.txt"},
        str(ws),
        **_kwargs(db, config, ws, session_id="s3", session_channel=None),
    )
    assert result["ok"] is False
    assert "channel" in result["error"]


@pytest.mark.asyncio
async def test_send_file_rejects_path_escape(db, env, tmp_path, outbound_root):
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "secret.txt").write_text("nope")
    config = _agent_config(caps=["channel_send_file"])

    result = await channel_tools.channel_send_file(
        {"path": "../secret.txt"},
        str(ws),
        **_kwargs(db, config, ws),
    )
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_send_file_rejects_oversize(db, env, tmp_path, outbound_root, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.bin").write_bytes(b"x" * 100)
    # Shrink the ceiling so a tiny file trips the limit — no 20 MiB write.
    # The tool resolves max_bytes_for lazily from channels.media at call time.
    monkeypatch.setattr("agentos.channels.media.max_bytes_for", lambda mime: 4)
    config = _agent_config(caps=["channel_send_file"])

    result = await channel_tools.channel_send_file(
        {"path": "big.bin"},
        str(ws),
        **_kwargs(db, config, ws),
    )
    assert result["ok"] is False
    assert "limit" in result["error"]


# --- schedule file_policy --------------------------------------------------------


async def _seed_schedule(db, *, file_policy=None, platform="telegram", reply_address=None):
    sched = Schedule(agent_id=AGENT_ID, name="s", enabled=True)
    db.add(sched)
    await db.flush()
    dest = {"channel_config_id": "chan-1", "chat_id": CHAT}
    if reply_address:
        dest["reply_address"] = reply_address
    if file_policy:
        dest["file_policy"] = file_policy
    cfg = svc.build_revision_config(
        trigger={"kind": "interval", "every_seconds": 3600},
        task_prompt="report",
        result_destination=dest,
    )
    rev = await svc.write_revision(db, sched, cfg)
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
    return sched, rev, occ


@pytest.mark.asyncio
async def test_validate_file_policy_values(db, env):
    assert (
        await svc.validate_result_destination(
            db,
            AGENT_ID,
            {"channel_config_id": "chan-1", "chat_id": CHAT, "file_policy": "bogus"},
        )
        is not None
    )
    # Telegram supports outbound files — 'selected' validates.
    assert (
        await svc.validate_result_destination(
            db,
            AGENT_ID,
            {"channel_config_id": "chan-1", "chat_id": CHAT, "file_policy": "selected"},
        )
        is None
    )


@pytest.mark.asyncio
async def test_validate_file_policy_rejected_on_text_only_channel(db):
    # All built-in adapters support outbound files now — register a stub
    # text-only platform to keep covering the guard for future/custom
    # adapters without file delivery.
    from agentos.channels.base import Channel, OutboundMessage
    from agentos.channels.registry import register_channel_class

    class _TextOnlyChannel(Channel):
        platform = "test_textonly"

        async def receive(self, raw_payload):
            return None

        async def deliver(self, outbound: OutboundMessage):
            return {"success": True, "error": None}

    register_channel_class("test_textonly", _TextOnlyChannel)

    db.add(Agent(id="d-agent", name="D", enabled=True))
    db.add(
        ChannelConfig(
            id="chan-d",
            platform="test_textonly",
            agent_id="d-agent",
            encrypted_bot_token="x",
            enabled=True,
            extra_config=None,
        )
    )
    await db.commit()
    err = await svc.validate_result_destination(
        db,
        "d-agent",
        {"channel_config_id": "chan-d", "chat_id": "c", "file_policy": "selected"},
    )
    assert "file delivery" in err


@pytest.mark.asyncio
async def test_send_file_in_schedule_requires_file_policy(db, env, tmp_path, outbound_root):
    # Schedule revision WITHOUT file_policy → tool refuses.
    sched = Schedule(agent_id=AGENT_ID, name="s", enabled=True)
    db.add(sched)
    await db.flush()
    cfg = svc.build_revision_config(
        trigger={"kind": "interval", "every_seconds": 3600},
        task_prompt="report",
        result_destination={"channel_config_id": "chan-1", "chat_id": CHAT},
    )
    rev = await svc.write_revision(db, sched, cfg)
    occ = ScheduleOccurrence(
        id="occ-nofile",
        schedule_id=sched.id,
        revision_id=rev.id,
        run_id="r1",
        scheduled_for=datetime.now(UTC),
        status="running",
    )
    db.add(occ)
    await db.commit()

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("data")
    config = _agent_config(caps=["channel_send_file"])

    result = await channel_tools.channel_send_file(
        {"path": "a.txt"},
        str(ws),
        **_kwargs(
            db,
            config,
            ws,
            session_id=None,
            session_channel=None,
            schedule_context={"occurrence_id": "occ-nofile"},
        ),
    )
    assert result["ok"] is False
    assert "file_policy" in result["error"]


@pytest.mark.asyncio
async def test_send_file_in_schedule_with_file_policy(db, env, tmp_path, outbound_root):
    await _seed_schedule(db, file_policy="selected")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "brief.pdf").write_bytes(b"%PDF-1.4 fake")
    config = _agent_config(caps=["channel_send_file"])

    result = await channel_tools.channel_send_file(
        {"path": "brief.pdf"},
        str(ws),
        **_kwargs(
            db,
            config,
            ws,
            session_id=None,
            session_channel=None,
            schedule_context={"occurrence_id": "occ-1"},
        ),
    )
    assert result["ok"] is True
    row = await db.get(ChannelOutboundFile, result["file_id"])
    assert row.schedule_occurrence_id == "occ-1"
    assert row.channel == "telegram"
    assert row.chat_id == CHAT


@pytest.mark.asyncio
async def test_send_file_in_schedule_carries_explicit_thread_reply_address(
    db, env, tmp_path, outbound_root
):
    await _seed_schedule(
        db,
        file_policy="selected",
        reply_address={"chat_id": CHAT, "thread_id": "topic-scheduled"},
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "brief.pdf").write_bytes(b"%PDF-1.4 fake")
    result = await channel_tools.channel_send_file(
        {"path": "brief.pdf"},
        str(ws),
        **_kwargs(
            db,
            _agent_config(caps=["channel_send_file"]),
            ws,
            session_id=None,
            session_channel=None,
            schedule_context={"occurrence_id": "occ-1"},
        ),
    )
    assert result["ok"] is True
    row = await db.get(ChannelOutboundFile, result["file_id"])
    assert json.loads(row.reply_address) == {"chat_id": CHAT, "thread_id": "topic-scheduled"}


@pytest.mark.asyncio
async def test_deliver_result_sends_selected_files(db, env, tmp_path, outbound_root):
    await _seed_schedule(db, file_policy="selected")
    db.add(Message(run_id="r1", role="assistant", content="report ready", seq=1))
    # Queue a snapshot bound to the occurrence.
    row = await outbound_svc.register_snapshot(
        db,
        data=b"file-bytes",
        agent_id=AGENT_ID,
        run_id="r1",
        session_id="",
        channel="telegram",
        chat_id=CHAT,
        channel_config_id="chan-1",
        schedule_occurrence_id="occ-1",
        source_path="brief.pdf",
        filename="brief.pdf",
        mime_type="application/pdf",
        caption=None,
    )
    await db.commit()

    # Fake channel that supports files and records what it got.
    class _FileChannel(TelegramChannel):
        supports_outbound_files = True

        def __init__(self):
            super().__init__("tok", AGENT_ID)
            self.outbound = []

        async def deliver(self, outbound):
            self.outbound.append(outbound)
            return {
                "success": True,
                "error": None,
                "parts": [
                    {"kind": "text", "status": "sent", "message_id": 1},
                    {
                        "kind": "file",
                        "file_id": outbound.files[0].id,
                        "filename": "brief.pdf",
                        "status": "sent",
                        "message_id": 2,
                    },
                ],
            }

    fake = _FileChannel()
    _active_channels[("telegram", AGENT_ID)] = fake
    try:
        await svc._deliver_result("occ-1")
    finally:
        _active_channels[("telegram", AGENT_ID)] = TelegramChannel("tok", AGENT_ID)

    occ = await db.get(ScheduleOccurrence, "occ-1")
    assert occ.delivery_status == "sent"
    assert occ.delivery_receipt is not None
    receipt = json.loads(occ.delivery_receipt)
    assert any(p["kind"] == "file" and p["status"] == "sent" for p in receipt["parts"])
    assert len(fake.outbound) == 1
    assert fake.outbound[0].files[0].data == b"file-bytes"
    await db.refresh(row)
    assert row.status == "sent"


@pytest.mark.asyncio
async def test_deliver_result_without_file_policy_ignores_files(db, env, tmp_path, outbound_root):
    # Rows bound to an occurrence whose revision lacks file_policy are never
    # delivered — the pinned revision is the authority, not row existence.
    sched = Schedule(agent_id=AGENT_ID, name="s2", enabled=True)
    db.add(sched)
    await db.flush()
    cfg = svc.build_revision_config(
        trigger={"kind": "interval", "every_seconds": 3600},
        task_prompt="report",
        result_destination={"channel_config_id": "chan-1", "chat_id": CHAT},
    )
    rev = await svc.write_revision(db, sched, cfg)
    occ = ScheduleOccurrence(
        id="occ-2",
        schedule_id=sched.id,
        revision_id=rev.id,
        run_id="r1",
        scheduled_for=datetime.now(UTC),
        status="completed",
    )
    db.add(occ)
    db.add(Message(run_id="r1", role="assistant", content="report", seq=1))
    await outbound_svc.register_snapshot(
        db,
        data=b"should-not-send",
        agent_id=AGENT_ID,
        run_id="r1",
        session_id="",
        channel="telegram",
        chat_id=CHAT,
        channel_config_id="chan-1",
        schedule_occurrence_id="occ-2",
        source_path="x.bin",
        filename="x.bin",
        mime_type="application/octet-stream",
        caption=None,
    )
    await db.commit()

    delivered = []

    class _Spy(TelegramChannel):
        async def deliver(self, outbound):
            delivered.append(outbound)
            return {"success": True, "error": None}

    _active_channels[("telegram", AGENT_ID)] = _Spy("tok", AGENT_ID)
    try:
        await svc._deliver_result("occ-2")
    finally:
        _active_channels[("telegram", AGENT_ID)] = TelegramChannel("tok", AGENT_ID)

    assert len(delivered) == 1
    assert delivered[0].files == []
    await db.refresh(occ)
    assert occ.delivery_status == "sent"


@pytest.mark.asyncio
async def test_deliver_result_missing_snapshot_fails_occurrence(db, env, tmp_path, outbound_root):
    """A selected file whose snapshot bytes are gone must fail the
    occurrence — a successful text send is not a 'sent' delivery."""
    await _seed_schedule(db, file_policy="selected")
    db.add(Message(run_id="r1", role="assistant", content="report ready", seq=1))
    row = await outbound_svc.register_snapshot(
        db,
        data=b"file-bytes",
        agent_id=AGENT_ID,
        run_id="r1",
        session_id="",
        channel="telegram",
        chat_id=CHAT,
        channel_config_id="chan-1",
        schedule_occurrence_id="occ-1",
        source_path="brief.pdf",
        filename="brief.pdf",
        mime_type="application/pdf",
        caption=None,
    )
    await db.commit()
    (outbound_root / row.id).unlink()  # snapshot bytes unavailable

    delivered = []

    class _Spy(TelegramChannel):
        supports_outbound_files = True

        async def deliver(self, outbound):
            delivered.append(outbound)
            return {
                "success": True,
                "error": None,
                "parts": [{"kind": "text", "status": "sent", "message_id": 1}],
            }

    _active_channels[("telegram", AGENT_ID)] = _Spy("tok", AGENT_ID)
    try:
        await svc._deliver_result("occ-1")
    finally:
        _active_channels[("telegram", AGENT_ID)] = TelegramChannel("tok", AGENT_ID)

    occ = await db.get(ScheduleOccurrence, "occ-1")
    assert occ.delivery_status == "failed"
    assert "file" in (occ.delivery_error or "")
    assert len(delivered) == 1
    assert delivered[0].files == []
    await db.refresh(row)
    assert row.status == "failed"


# --- Discord media -------------------------------------------------------------


def _discord_message(text="", attachments=None):
    return {
        "type": 0,
        "t": "MESSAGE_CREATE",
        "d": {
            "id": "900",
            "channel_id": "chan-9",
            "content": text,
            "author": {"id": "u1", "bot": False},
            "attachments": attachments or [],
        },
    }


@pytest.mark.asyncio
async def test_discord_receive_stages_attachments():
    from agentos.channels.discord import DiscordChannel

    ch = DiscordChannel(bot_token="Bot tok", agent_id="a")
    inbound = await ch.receive(
        _discord_message(
            attachments=[
                {
                    "url": "https://cdn.discordapp.com/attachments/1/2/file.pdf",
                    "filename": "file.pdf",
                    "content_type": "application/pdf",
                    "size": 100,
                }
            ]
        )
    )
    assert inbound is not None
    assert inbound.text == "[sent an attachment]"
    att = inbound.attachments[0]
    assert att.remote["url"] == "https://cdn.discordapp.com/attachments/1/2/file.pdf"
    assert att.mime_type == "application/pdf"


@pytest.mark.asyncio
async def test_discord_receive_ignores_bot_and_empty():
    from agentos.channels.discord import DiscordChannel

    ch = DiscordChannel(bot_token="t", agent_id="a")
    assert await ch.receive(_discord_message()) is None
    bot_msg = _discord_message(text="hi")
    bot_msg["d"]["author"]["bot"] = True
    assert await ch.receive(bot_msg) is None


@pytest.mark.asyncio
async def test_discord_materialize_downloads_and_rejects_bad_host(monkeypatch):
    from agentos.channels.discord import DiscordChannel

    ch = DiscordChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(
        _discord_message(
            attachments=[
                {
                    "url": "https://cdn.discordapp.com/a/f.png",
                    "filename": "f.png",
                    "content_type": "image/png",
                    "size": 10,
                }
            ]
        )
    )
    download = AsyncMock(return_value=b"\x89PNGdata")
    monkeypatch.setattr("agentos.channels.discord.download_bounded", download)
    await ch.materialize_attachments(inbound)
    assert base64.b64decode(inbound.attachments[0].data) == b"\x89PNGdata"
    download.assert_awaited_once()

    # Off-allowlist host never reaches the downloader — restore the real
    # bounded downloader, which rejects the URL before any HTTP call.
    from agentos.channels import media as media_mod

    monkeypatch.setattr("agentos.channels.discord.download_bounded", media_mod.download_bounded)
    inbound2 = await ch.receive(
        _discord_message(
            attachments=[
                {
                    "url": "https://evil.example.com/x.png",
                    "filename": "x.png",
                    "content_type": "image/png",
                    "size": 10,
                }
            ]
        )
    )
    await ch.materialize_attachments(inbound2)
    assert inbound2.attachments == []
    assert "allowed host" in inbound2.notice


@pytest.mark.asyncio
async def test_discord_deliver_files_multipart_per_part():
    from agentos.channels.discord import DiscordChannel

    ch = DiscordChannel(bot_token="Bot t", agent_id="a")
    calls = []

    async def fake_api(path, body=None):
        calls.append(("json", path))
        return {"id": "m1"}

    async def fake_multipart(path, payload, field, filename, mime, data):
        calls.append(("file", path, filename, mime))
        return {"id": "m2"}

    ch._call_api = AsyncMock(side_effect=fake_api)
    ch._call_api_multipart = AsyncMock(side_effect=fake_multipart)

    result = await ch.deliver(
        _outbound(
            files=[
                OutboundFile("f1", "pic.png", "image/png", b"\x89PNG"),
                OutboundFile("f2", "r.pdf", "application/pdf", b"%PDF"),
            ]
        )
    )
    assert result["success"] is True
    file_calls = [c for c in calls if c[0] == "file"]
    assert [c[2] for c in file_calls] == ["pic.png", "r.pdf"]
    parts = [p for p in result["parts"] if p["kind"] == "file"]
    assert all(p["status"] == "sent" for p in parts)


@pytest.mark.asyncio
async def test_discord_deliver_file_oversize_fails_visibly():
    from agentos.channels.discord import DISCORD_FILE_MAX_BYTES, DiscordChannel

    ch = DiscordChannel(bot_token="t", agent_id="a")
    ch._call_api = AsyncMock(return_value={"id": "m1"})
    ch._call_api_multipart = AsyncMock()
    big = b"x" * (DISCORD_FILE_MAX_BYTES + 1)
    result = await ch.deliver(
        _outbound(files=[OutboundFile("f1", "huge.bin", "application/octet-stream", big)])
    )
    part = next(p for p in result["parts"] if p["kind"] == "file")
    assert part["status"] == "failed"
    assert "25 MiB" in part["error"]
    ch._call_api_multipart.assert_not_awaited()


# --- Zalo Bot media ------------------------------------------------------------


def _zalo_bot_event(event, message):
    return {"event_name": event, "message": message}


def _zalo_msg(**kw):
    base = {
        "message_id": "m1",
        "chat": {"id": "zchat", "chat_type": "PRIVATE"},
        "from": {"id": "u1", "is_bot": False},
    }
    base.update(kw)
    return base


@pytest.mark.asyncio
async def test_zalo_bot_receive_image_and_file_stage_remote():
    from agentos.channels.zalo_bot import ZaloBotChannel

    ch = ZaloBotChannel(bot_token="t", agent_id="a")
    img = await ch.receive(
        _zalo_bot_event(
            "message.image.received",
            _zalo_msg(photo_url="https://zps.zalo.me/p/1.jpg", caption="xem nay"),
        )
    )
    assert img.attachments[0].remote["url"].endswith("1.jpg")
    assert img.text == "xem nay"

    doc = await ch.receive(
        _zalo_bot_event(
            "message.file.received",
            _zalo_msg(
                file_url="https://zps.zalo.me/f/2.pdf",
                file_name="bao-cao.pdf",
                file_size=2048,
            ),
        )
    )
    att = doc.attachments[0]
    assert att.filename == "bao-cao.pdf"
    assert att.remote["declared_size"] == 2048


@pytest.mark.asyncio
async def test_zalo_bot_unsupported_media_notice_and_link_as_text():
    from agentos.channels.zalo_bot import ZaloBotChannel

    ch = ZaloBotChannel(bot_token="t", agent_id="a")
    sticker = await ch.receive(_zalo_bot_event("message.sticker.received", _zalo_msg()))
    assert sticker.notice and not sticker.attachments

    link = await ch.receive(
        _zalo_bot_event(
            "message.link.received",
            _zalo_msg(caption="", link_url="https://example.com"),
        )
    )
    assert link.text == "https://example.com"
    assert link.notice is None


@pytest.mark.asyncio
async def test_zalo_bot_materialize_rejects_oversize_and_bad_host(monkeypatch):
    from agentos.channels.zalo_bot import ZaloBotChannel

    ch = ZaloBotChannel(bot_token="t", agent_id="a")
    inbound = await ch.receive(
        _zalo_bot_event(
            "message.file.received",
            _zalo_msg(
                file_url="https://zps.zalo.me/f/big.bin",
                file_name="big.bin",
                file_size=MAX_FILE_BYTES + 1,
            ),
        )
    )
    download = AsyncMock()
    monkeypatch.setattr("agentos.channels.zalo_bot.download_bounded", download)
    await ch.materialize_attachments(inbound)
    assert inbound.attachments == []
    assert "MiB" in inbound.notice
    download.assert_not_awaited()

    # Off-allowlist host is rejected before any HTTP call.
    from agentos.channels import media as media_mod

    monkeypatch.setattr("agentos.channels.zalo_bot.download_bounded", media_mod.download_bounded)
    inbound2 = await ch.receive(
        _zalo_bot_event(
            "message.image.received",
            _zalo_msg(photo_url="https://evil.example.com/x.jpg"),
        )
    )
    await ch.materialize_attachments(inbound2)
    assert inbound2.attachments == []
    assert "allowed host" in inbound2.notice


@pytest.mark.asyncio
async def test_zalo_bot_deliver_photo_and_file():
    from agentos.channels.zalo_bot import ZaloBotChannel

    ch = ZaloBotChannel(bot_token="t", agent_id="a")
    methods = []

    async def fake_api(method, body=None):
        return {"ok": True, "result": {"message_id": "mm"}}

    async def fake_multipart(method, fields, field, filename, mime, data):
        methods.append((method, field, filename))
        return {"ok": True, "result": {"message_id": "mm2"}}

    ch._call_api = AsyncMock(side_effect=fake_api)
    ch._call_api_multipart = AsyncMock(side_effect=fake_multipart)

    result = await ch.deliver(
        _outbound(
            files=[
                OutboundFile("f1", "pic.jpg", "image/jpeg", b"\xff\xd8jpg"),
                OutboundFile("f2", "doc.zip", "application/zip", b"PK"),
            ]
        )
    )
    assert result["success"] is True
    assert methods == [("sendPhoto", "photo", "pic.jpg"), ("sendFile", "file", "doc.zip")]


# --- Zalo OA media -------------------------------------------------------------


def _zalo_oa_event(event, message=None, sender_id="u-oa"):
    return {
        "event_name": event,
        "sender": {"id": sender_id},
        "message": message or {"msg_id": "om1"},
    }


@pytest.mark.asyncio
async def test_zalo_oa_receive_image_and_file_stage_remote():
    from agentos.channels.zalo_oa import ZaloOAChannel

    ch = ZaloOAChannel(bot_token="tok", agent_id="a")
    img = await ch.receive(
        _zalo_oa_event(
            "user_send_image",
            {
                "msg_id": "om1",
                "attachments": [
                    {"type": "image", "payload": {"url": "https://f6.photo.talk.zdn.vn/a.jpg"}}
                ],
            },
        )
    )
    assert img.attachments[0].type == "image"

    doc = await ch.receive(
        _zalo_oa_event(
            "user_send_file",
            {
                "msg_id": "om2",
                "attachments": [
                    {
                        "type": "file",
                        "payload": {
                            "url": "https://f7.zdn.vn/f.pdf",
                            "name": "hop-dong.pdf",
                            "size": 5000,
                            "checksum": "abc123",
                        },
                    }
                ],
            },
        )
    )
    att = doc.attachments[0]
    assert att.filename == "hop-dong.pdf"
    assert att.remote["checksum_md5"] == "abc123"


@pytest.mark.asyncio
async def test_zalo_oa_unsupported_event_notice():
    from agentos.channels.zalo_oa import ZaloOAChannel

    ch = ZaloOAChannel(bot_token="tok", agent_id="a")
    vid = await ch.receive(_zalo_oa_event("user_send_video"))
    assert vid.notice and not vid.attachments
    # Non-message events still ignored.
    assert await ch.receive(_zalo_oa_event("follow")) is None


@pytest.mark.asyncio
async def test_zalo_oa_materialize_verifies_checksum(monkeypatch):
    import hashlib as hl

    from agentos.channels.zalo_oa import ZaloOAChannel

    ch = ZaloOAChannel(bot_token="tok", agent_id="a")
    payload = _zalo_oa_event(
        "user_send_file",
        {
            "msg_id": "om3",
            "attachments": [
                {
                    "type": "file",
                    "payload": {
                        "url": "https://f7.zdn.vn/f.pdf",
                        "name": "f.pdf",
                        "size": 4,
                        "checksum": hl.md5(b"data").hexdigest(),
                    },
                }
            ],
        },
    )
    inbound = await ch.receive(payload)
    monkeypatch.setattr(
        "agentos.channels.zalo_oa.download_bounded", AsyncMock(return_value=b"data")
    )
    await ch.materialize_attachments(inbound)
    assert len(inbound.attachments) == 1
    assert inbound.attachments[0].remote is None

    # Corrupt bytes → checksum mismatch → visible failure, no attachment.
    inbound2 = await ch.receive(payload)
    monkeypatch.setattr(
        "agentos.channels.zalo_oa.download_bounded", AsyncMock(return_value=b"XXXX")
    )
    await ch.materialize_attachments(inbound2)
    assert inbound2.attachments == []
    assert "checksum" in inbound2.notice


@pytest.mark.asyncio
async def test_zalo_oa_deliver_file_upload_then_send(monkeypatch):
    from agentos.channels.zalo_oa import ZaloOAChannel

    ch = ZaloOAChannel(bot_token="tok", agent_id="a")
    calls = []

    async def fake_upload(kind, filename, mime, data):
        calls.append(("upload", kind, filename))
        return "tok123"

    async def fake_call(message_type, body):
        calls.append(("send", message_type, body["message"].get("attachment", {}).get("type")))
        return {"error": 0, "data": {"message_id": "mid"}}

    monkeypatch.setattr(ch, "_upload", fake_upload)
    ch._call_api = AsyncMock(side_effect=fake_call)

    result = await ch.deliver(
        _outbound(files=[OutboundFile("f1", "bao-cao.pdf", "application/pdf", b"%PDF")])
    )
    assert result["success"] is True
    assert ("upload", "file", "bao-cao.pdf") in calls
    part = next(p for p in result["parts"] if p["kind"] == "file")
    assert part["status"] == "sent"


@pytest.mark.asyncio
async def test_zalo_oa_deliver_rejects_unsupported_format_and_size():
    from agentos.channels.zalo_oa import OA_FILE_MAX_BYTES, ZaloOAChannel

    ch = ZaloOAChannel(bot_token="tok", agent_id="a")
    ch._call_api = AsyncMock(return_value={"error": 0, "data": {}})
    ch._upload = AsyncMock()

    result = await ch.deliver(_outbound(files=[OutboundFile("f1", "movie.mp4", "video/mp4", b"x")]))
    part = next(p for p in result["parts"] if p["kind"] == "file")
    assert part["status"] == "failed"
    assert "PDF/DOC/DOCX/CSV" in part["error"]

    result2 = await ch.deliver(
        _outbound(
            files=[OutboundFile("f2", "big.pdf", "application/pdf", b"x" * (OA_FILE_MAX_BYTES + 1))]
        )
    )
    part2 = next(p for p in result2["parts"] if p["kind"] == "file")
    assert part2["status"] == "failed"
    assert "5 MB" in part2["error"]
    ch._upload.assert_not_awaited()
