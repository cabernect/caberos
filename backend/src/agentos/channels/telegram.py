"""Telegram channel implementation (Ticket 08c, media in v0.2.8/W6).

Uses the Telegram Bot API for both receiving and delivering replies.
No SDK dependency — just plain HTTP calls via httpx.

Two modes:
  - **polling** (default): Bot calls getUpdates in a long-polling loop.
    Works from localhost — no public URL needed.
  - **webhook**: Telegram pushes updates to a public HTTPS URL.
    Lower latency, but requires ngrok/cloudflare tunnel or a public server.

Media (W6): photos and documents are accepted inbound — receive() stages a
deferred ``Attachment.remote`` reference (no bytes cross the access check),
and materialize_attachments() downloads bounded bytes only after the chat
allow-list passes. Unsupported media (video, voice, stickers, ...) produces
a visible notice reply instead of silence. Outbound, selected files go out
via sendPhoto/sendDocument with per-part delivery receipts.

Setup:
  1. Create a bot via @BotFather → get bot_token
  2. Add channel config in CaberOS (platform=telegram, bot_token, agent_id)
  3a. Polling mode: just enable the channel — CaberOS polls automatically
  3b. Webhook mode: set webhook via @BotFather → /setwebhook
      with url=https://your-domain/api/channels/telegram/webhook?agent_id={agent_id}
"""

import asyncio
import base64
import logging
from typing import Any

import httpx

from ..pipeline import Attachment, InboundMessage
from ..ssl_utils import SSL_CERT_PATH
from .base import Channel, OutboundFile, OutboundMessage, OutputConstraints
from .media import (
    CAPTION_MAX_CHARS,
    PHOTO_SEND_MAX_BYTES,
    MediaError,
    download_bounded,
    max_bytes_for,
    sanitize_filename,
)
from .registry import register_channel_class

log = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_FILE_BASE = "https://api.telegram.org/file/bot{token}/{path}"
POLL_TIMEOUT = 30  # long-poll timeout in seconds (Telegram max is 50)

# Message kinds this adapter turns into attachments. Everything else media
# gets a visible notice — never silent drops.
_SUPPORTED_MEDIA = {"photo", "document"}
_UNSUPPORTED_NOTICE = (
    "I can only handle text, photos and documents here — "
    "this kind of message isn't supported on Telegram yet."
)


def _largest_photo(msg: dict[str, Any]) -> dict[str, Any] | None:
    sizes = msg.get("photo") or []
    if not sizes:
        return None
    return max(sizes, key=lambda s: (s.get("width", 0), s.get("file_size") or 0))


class TelegramChannel(Channel):
    """Telegram Bot API channel — polling or webhook inbound, HTTP POST outbound."""

    platform = "telegram"
    constraints = OutputConstraints(
        max_length=4096,
        supported_formatting=["markdown"],
        supports_typing_indicator=True,
    )
    supports_inbound_media = True
    supports_outbound_files = True

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        self._poll_task: asyncio.Task | None = None
        self._last_update_id: int = 0

    async def handshake(self) -> dict[str, Any]:
        resp = await self._call_api("getMe")
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("description") or "Telegram handshake failed"))
        result = resp.get("result") or {}
        return {"id": str(result.get("id", "")), "username": result.get("username")}

    async def receive(self, raw_payload: dict[str, Any]) -> InboundMessage | None:
        """Parse a Telegram update into an InboundMessage.

        Text messages pass through unchanged. Photos/documents stage a
        deferred ``Attachment.remote`` — bytes download only after the chat
        allow-list passes (materialize_attachments). Unsupported media kinds
        return an InboundMessage carrying only ``notice`` so the channel can
        reply visibly. Returns None for payloads with no message at all.
        """
        msg = raw_payload.get("message") or raw_payload.get("channel_post")
        if not msg:
            return None

        chat = msg.get("chat", {})
        chat_id = str(chat.get("id", ""))
        message_id = str(msg.get("message_id", ""))
        caption = (msg.get("caption") or "").strip()
        metadata = self._inbound_metadata(
            chat_id=chat_id,
            actor_id=str((msg.get("from") or {}).get("id") or "") or None,
            event_id=str(raw_payload.get("update_id") or message_id),
            thread_id=str(msg.get("message_thread_id") or "") or None,
            reply_to_message_id=message_id,
        )

        text = msg.get("text")
        if text is not None:
            if not text.strip():
                return None
            return InboundMessage(
                channel=self.platform,
                bot_id=self.agent_id,
                external_user_id=chat_id,
                text=text,
                message_id=message_id,
                session_id=None,
                new_session=False,
                **metadata,
            )

        # --- Media messages ---
        kind = next((k for k in _SUPPORTED_MEDIA if k in msg), None)
        if kind is None:
            has_media = any(
                k in msg
                for k in (
                    "photo",
                    "document",
                    "video",
                    "voice",
                    "audio",
                    "sticker",
                    "animation",
                    "video_note",
                    "location",
                    "contact",
                )
            )
            if not has_media:
                return None  # service messages, edits, etc. — ignore
            return InboundMessage(
                channel=self.platform,
                bot_id=self.agent_id,
                external_user_id=chat_id,
                text="",
                message_id=message_id,
                session_id=None,
                new_session=False,
                notice=_UNSUPPORTED_NOTICE,
                **metadata,
            )

        attachment = self._stage_media(msg, kind, caption)
        return InboundMessage(
            channel=self.platform,
            bot_id=self.agent_id,
            external_user_id=chat_id,
            # Caption doubles as the prompt; a bare attachment still needs
            # some text for the run to have a user turn.
            text=caption or "[sent an attachment]",
            message_id=message_id,
            session_id=None,
            new_session=False,
            attachments=[attachment],
            **metadata,
        )

    def _stage_media(self, msg: dict[str, Any], kind: str, caption: str) -> Attachment:
        """Build the deferred attachment record — metadata only, no bytes."""
        if kind == "photo":
            size = _largest_photo(msg) or {}
            file_unique = str(size.get("file_unique_id") or msg.get("message_id") or "photo")
            declared = int(size.get("file_size") or 0)
            return Attachment(
                type="image",
                mime_type="image/jpeg",
                data="",
                filename=f"photo_{file_unique}.jpg",
                remote={
                    "file_id": size.get("file_id"),
                    "declared_size": declared,
                    "caption": caption[:CAPTION_MAX_CHARS],
                },
            )
        doc = msg.get("document") or {}
        file_unique = str(doc.get("file_unique_id") or msg.get("message_id") or "file")
        filename = sanitize_filename(doc.get("file_name"), fallback=f"file_{file_unique}")
        mime_type = str(doc.get("mime_type") or "application/octet-stream")
        return Attachment(
            type="file",
            mime_type=mime_type,
            data="",
            filename=filename,
            remote={
                "file_id": doc.get("file_id"),
                "declared_size": int(doc.get("file_size") or 0),
                "caption": caption[:CAPTION_MAX_CHARS],
            },
        )

    async def materialize_attachments(self, inbound: InboundMessage) -> None:
        """Download staged media bytes after the access check passed.

        Each remote ref resolves via getFile → bounded HTTPS download. Size
        ceilings are enforced on declared size before any bytes move and on
        actual bytes during the read. Failures drop the attachment and leave
        a visible note in ``inbound.notice`` — the run still proceeds for
        whatever did materialize (or with text only).
        """
        if not inbound.attachments:
            return
        kept: list[Attachment] = []
        failures: list[str] = []
        for att in inbound.attachments:
            remote = att.remote
            if not remote:
                kept.append(att)
                continue
            try:
                await self._download_into(att, remote)
                kept.append(att)
            except MediaError as exc:
                failures.append(f"{att.filename}: {exc}")
            except Exception as exc:
                log.error(
                    "Telegram: media download failed for %s — %s",
                    att.filename,
                    self._redact_exception(exc),
                )
                failures.append(f"{att.filename}: download failed")
        inbound.attachments = kept
        if failures:
            note = "Some attachments couldn't be downloaded — " + "; ".join(failures)
            inbound.notice = f"{inbound.notice}\n{note}" if inbound.notice else note

    async def _download_into(self, att: Attachment, remote: dict[str, Any]) -> None:
        file_id = remote.get("file_id")
        if not file_id:
            raise MediaError("missing file reference")
        declared = int(remote.get("declared_size") or 0)
        limit = max_bytes_for(att.mime_type)
        if declared and declared > limit:
            kind = "image" if att.mime_type.startswith("image/") else "file"
            raise MediaError(f"{kind} exceeds the {limit // (1024 * 1024)} MiB channel limit")

        resp = await self._call_api("getFile", {"file_id": file_id})
        if not resp.get("ok"):
            raise MediaError("Telegram couldn't resolve the file")
        file_path = (resp.get("result") or {}).get("file_path")
        if not file_path or ".." in file_path or file_path.startswith("/"):
            raise MediaError("Telegram returned an unsafe file path")

        url = TELEGRAM_FILE_BASE.format(token=self.bot_token, path=file_path)
        data = await download_bounded(url, limit, ("api.telegram.org",))
        att.data = base64.b64encode(data).decode("ascii")
        att.base64_encoded = True
        att.remote = None

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Send text chunks then each selected file via the Bot API.

        Returns a receipt with ``parts`` — one entry per text/file part —
        so partial delivery (some files sent, some failed) is recorded
        honestly per file id.
        """
        parts: list[dict[str, Any]] = []
        formatted = self.format_text(outbound.text)
        chunks = self.split_message(formatted) if formatted.strip() else []

        last_message_id = None
        reply_to = outbound.reply_to_message_id
        thread_id = (outbound.reply_address or {}).get("thread_id")
        thread_kw = {"message_thread_id": thread_id} if thread_id else {}
        for chunk in chunks:
            try:
                resp = await self._call_api(
                    "sendMessage",
                    {
                        "chat_id": outbound.chat_id,
                        "text": chunk,
                        "parse_mode": "Markdown",
                        "reply_to_message_id": reply_to,
                        **thread_kw,
                    },
                )
                if not resp.get("ok"):
                    # Markdown parse failed — retry as plain text
                    resp = await self._call_api(
                        "sendMessage",
                        {
                            "chat_id": outbound.chat_id,
                            "text": chunk,
                            "reply_to_message_id": reply_to,
                            **thread_kw,
                        },
                    )
                if resp.get("ok"):
                    last_message_id = resp.get("result", {}).get("message_id")
                    parts.append({"kind": "text", "status": "sent", "message_id": last_message_id})
                else:
                    parts.append(
                        {
                            "kind": "text",
                            "status": "failed",
                            "error": self._redact_text(resp.get("description") or "send rejected")[
                                :300
                            ],
                        }
                    )
                    return {
                        "success": False,
                        "error": self._redact_text(resp.get("description") or "send rejected"),
                        "message_id": last_message_id,
                        "parts": parts,
                    }
            except Exception as e:
                log.error("Telegram deliver failed: %s", self._redact_exception(e))
                parts.append({"kind": "text", "status": "uncertain", "error": type(e).__name__})
                return {
                    "success": False,
                    "error": self._redact_exception(e),
                    "message_id": last_message_id,
                    "parts": parts,
                    "uncertain": True,
                }
            reply_to = None  # only the first part threads the reply

        for f in outbound.files:
            parts.append(await self._deliver_file(outbound.chat_id, f, thread_id=thread_id))

        ok = all(p.get("status") == "sent" for p in parts) if parts else True
        return {
            "success": ok,
            "error": None if ok else "one or more delivery parts failed",
            "message_id": last_message_id,
            "parts": parts,
        }

    async def _deliver_file(
        self, chat_id: str, f: OutboundFile, *, thread_id: str | None = None
    ) -> dict[str, Any]:
        """Send one file — sendPhoto for small images, sendDocument otherwise."""
        is_photo = f.mime_type.startswith("image/") and len(f.data) <= PHOTO_SEND_MAX_BYTES
        method = "sendPhoto" if is_photo else "sendDocument"
        field = "photo" if is_photo else "document"
        caption = (f.caption or "")[:CAPTION_MAX_CHARS] or None
        filename = sanitize_filename(f.filename, fallback="file")
        try:
            resp = await self._call_api_multipart(
                method,
                {
                    "chat_id": chat_id,
                    **({"caption": caption} if caption else {}),
                    **({"message_thread_id": thread_id} if thread_id else {}),
                },
                field,
                filename,
                f.mime_type,
                f.data,
            )
        except Exception as e:
            log.error("Telegram file send failed (%s): %s", filename, self._redact_exception(e))
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "uncertain",
                "error": type(e).__name__,
            }
        if resp.get("ok"):
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "sent",
                "message_id": (resp.get("result") or {}).get("message_id"),
            }
        return {
            "kind": "file",
            "file_id": f.id,
            "filename": filename,
            "status": "failed",
            "error": self._redact_text(resp.get("description") or "send rejected")[:300],
        }

    async def send_typing(self, chat_id: str) -> None:
        """Send 'typing...' chat action to Telegram."""
        try:
            await self._call_api(
                "sendChatAction",
                {
                    "chat_id": chat_id,
                    "action": "typing",
                },
            )
        except Exception:
            pass

    async def _call_api(self, method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a Telegram Bot API method."""
        url = TELEGRAM_API_BASE.format(token=self.bot_token, method=method)
        async with httpx.AsyncClient(timeout=60, verify=SSL_CERT_PATH) as client:
            if body:
                resp = await client.post(url, json=body)
            else:
                resp = await client.get(url)
            return resp.json()

    async def _call_api_multipart(
        self,
        method: str,
        fields: dict[str, Any],
        file_field: str,
        filename: str,
        mime_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        """Call a Bot API method with one binary upload (multipart/form-data)."""
        url = TELEGRAM_API_BASE.format(token=self.bot_token, method=method)
        form = {k: str(v) for k, v in fields.items() if v is not None}
        async with httpx.AsyncClient(timeout=120, verify=SSL_CERT_PATH) as client:
            resp = await client.post(
                url,
                data=form,
                files={file_field: (filename, data, mime_type)},
            )
            return resp.json()

    # --- Polling mode ---

    async def start_polling(self) -> None:
        """Start the long-polling loop as a background task."""
        if self._poll_task and not self._poll_task.done():
            return  # Already polling

        # Delete any existing webhook (polling and webhook are mutually exclusive in Telegram)
        try:
            await self._call_api("deleteWebhook", {})
            log.info("Telegram: deleted existing webhook (switching to polling mode)")
        except Exception:
            pass

        self._poll_task = asyncio.create_task(self._poll_loop())
        log.info("Telegram: polling started for agent %s", self.agent_id)

    async def stop_polling(self) -> None:
        """Stop the polling loop."""
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self._poll_task = None
        log.info("Telegram: polling stopped for agent %s", self.agent_id)

    async def _poll_loop(self) -> None:
        """Long-polling loop: call getUpdates repeatedly, process each update."""
        log.info("Telegram poll loop started for agent %s", self.agent_id)
        while True:
            try:
                resp = await self._call_api(
                    "getUpdates",
                    {
                        "offset": self._last_update_id + 1,
                        "timeout": POLL_TIMEOUT,
                        "allowed_updates": ["message", "channel_post"],
                    },
                )

                if not resp.get("ok"):
                    self._set_lifecycle("reconnecting", resp.get("description") or "poll failed")
                    log.error(
                        "Telegram getUpdates failed: %s",
                        self._redact_text(resp.get("description") or ""),
                    )
                    await asyncio.sleep(5)  # Back off on error
                    continue

                if self.lifecycle_state == "reconnecting":
                    self._set_lifecycle("ready")
                updates = resp.get("result", [])
                for update in updates:
                    update_id = update.get("update_id", 0)
                    if update_id > self._last_update_id:
                        self._last_update_id = update_id

                    # Process the update (fire-and-forget — don't block the poll loop)
                    asyncio.create_task(self._process_update(update))

            except asyncio.CancelledError:
                log.info("Telegram poll loop cancelled for agent %s", self.agent_id)
                raise
            except Exception as e:
                self._set_lifecycle("reconnecting", e)
                log.error("Telegram poll loop error: %s", self._redact_exception(e))
                await asyncio.sleep(5)  # Back off on unexpected error

    async def _process_update(self, update: dict[str, Any]) -> None:
        """Process a single Telegram update: parse → gate → run → deliver."""
        try:
            inbound = await self.receive(update)
            if inbound is None:
                return

            # Media-only notices (unsupported kinds) reply after the access
            # check below — never to chats outside the allow-list.
            has_media = bool(inbound.attachments)

            # "chatid" self-discovery replies even to unlisted chats — it only
            # echoes the sender's own ID (v0.2.8). Media messages never trigger
            # it: a caption is content, not a command.
            from .decisions import maybe_reply_chat_id

            if not has_media and await maybe_reply_chat_id(
                platform="telegram", agent_id=self.agent_id, inbound=inbound
            ):
                return

            if not self.chat_allowed(inbound.external_user_id):
                log.info(
                    "Telegram: dropping message from %s — not in allowed chat IDs",
                    inbound.external_user_id,
                )
                return

            # Decision commands never fire on media — a caption can't authorize.
            if not has_media and inbound.notice is None:
                from .decisions import maybe_handle_decision

                if await maybe_handle_decision(
                    platform="telegram", agent_id=self.agent_id, inbound=inbound
                ):
                    return

            # Channel-level notices (unsupported media) get a visible reply
            # without an agent run.
            if inbound.notice and not inbound.attachments and not inbound.text.strip():
                await self.deliver(
                    OutboundMessage(
                        session_id="",
                        text=inbound.notice,
                        chat_id=inbound.external_user_id,
                    )
                )
                return

            # Durable admission (v0.2.10 W2/D05): commit before heavy work,
            # drain FIFO per conversation. Media download, the run and reply
            # delivery all happen inside the lane — this task returns fast,
            # so nothing here dies untracked with a restart.
            from .admission import AdmissionOverload, admit_and_drain, serialize_inbound_payload

            chat_id = inbound.external_user_id
            conversation_key = (
                inbound.conversation_key
                or f"telegram:{self.channel_config_id or self.agent_id}:{chat_id}"
            )
            dedup_key = (
                f"telegram:{self.channel_config_id or self.agent_id}:{update.get('update_id', '')}"
            )
            try:
                await admit_and_drain(
                    platform="telegram",
                    channel_config_id=self.channel_config_id,
                    agent_id=self.agent_id,
                    conversation_key=conversation_key,
                    actor_id=inbound.actor_id
                    or str(
                        (
                            (update.get("message") or update.get("channel_post") or {}).get("from")
                            or {}
                        ).get("id", "")
                    ),
                    event_id=inbound.event_id or str(update.get("update_id", "")),
                    dedup_key=dedup_key,
                    payload=serialize_inbound_payload(inbound, self._secret_values()),
                )
            except AdmissionOverload as exc:
                log.error("Telegram: admission refused — %s", self._redact_exception(exc))
                await self.deliver(
                    OutboundMessage(
                        session_id="",
                        text="I'm overloaded right now — please try again in a little while.",
                        chat_id=chat_id,
                    )
                )

        except Exception as exc:
            log.error("Telegram: failed to process update\n%s", self._redact_exception_trace(exc))

    def format_text(self, text: str) -> str:
        """Pass through markdown — Telegram supports it natively."""
        return text


# Auto-register on import
register_channel_class("telegram", TelegramChannel)
