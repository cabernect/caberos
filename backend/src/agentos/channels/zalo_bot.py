"""Zalo Bot Platform channel implementation (Ticket 08c).

Uses the Zalo Bot Platform API for delivering replies and receiving webhooks.

Zalo Bot Platform is the newer bot API (similar to Telegram Bot API) that allows
creating bots on Zalo. It's separate from Zalo OA (Official Account).

Key differences from Zalo OA:
  - Simpler auth: just a bot token (format: {bot_id}:{secret_key})
  - Telegram-like API: sendMessage, sendPhoto, sendChatAction, getUpdates
  - Webhook secret via X-Bot-Api-Secret-Token header
  - 2000 char message limit
  - Supports typing indicator

API base: https://bot-api.zaloplatforms.com/bot{TOKEN}/{method}

Webhook payload format (Zalo Bot Platform):
  {
    "event_name": "message.text.received",
    "message": {
      "date": 1775362520302,
      "chat": {"chat_type": "PRIVATE", "id": "chat_id_abc"},
      "message_id": "msg_id_abc",
      "from": {"id": "user_id", "is_bot": false, "display_name": "Nguyen Van A"},
      "text": "Xin chao"
    }
  }

Setup:
  1. Open Zalo on your phone
  2. Search for OA "Zalo Bot Manager"
  3. Tap "Create Bot" — enter a bot name (must start with "Bot")
  4. Zalo sends the Bot Token via message: {bot_id}:{secret_key}
  5. Add channel config in CaberOS (platform=zalo_bot, bot_token, agent_id)
  6. Webhook mode: set webhook via API or let CaberOS set it on startup
     url=https://your-domain/api/channels/zalo_bot/webhook?agent_id={agent_id}

API reference: https://bot.zaloplatforms.com/docs
"""

import asyncio
import base64
import hashlib
import hmac
import logging
from typing import Any

import httpx

from ..pipeline import Attachment, InboundMessage
from ..ssl_utils import SSL_CERT_PATH
from .base import Channel, OutboundFile, OutboundMessage, OutputConstraints
from .media import (
    CAPTION_MAX_CHARS,
    MediaError,
    download_bounded,
    max_bytes_for,
    sanitize_filename,
    validate_media_sizes,
)
from .registry import register_channel_class

log = logging.getLogger(__name__)

ZALO_BOT_API_BASE = "https://bot-api.zaloplatforms.com/bot{token}/{method}"
POLL_TIMEOUT = 30  # long-poll timeout in seconds

# Zalo CDN hosts allowed for inbound media downloads (W6) — photo_url and
# file_url are platform-supplied links, treated as untrusted.
ZALO_MEDIA_HOSTS = ("zdn.vn", "zalo.me", "zaloplatforms.com", "zaloapp.com")

# sendPhoto accepts JPEG/PNG/WebP up to 10 MB via multipart; anything else
# (or larger) goes through sendFile, which accepts a broader format set.
PHOTO_SEND_MAX_BYTES = 10 * 1024 * 1024
PHOTO_MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}

_SUPPORTED_MEDIA_EVENTS = {"message.image.received", "message.file.received"}
_UNSUPPORTED_NOTICE = (
    "I can only handle text, photos and files here — "
    "this kind of message isn't supported on Zalo yet."
)


class ZaloBotChannel(Channel):
    """Zalo Bot Platform channel — polling or webhook inbound, HTTP POST outbound."""

    platform = "zalo_bot"
    constraints = OutputConstraints(
        max_length=2000,
        supported_formatting=["markdown"],  # Zalo Bot supports markdown
        supports_typing_indicator=True,
    )
    supports_inbound_media = True
    supports_outbound_files = True

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        self._poll_task: asyncio.Task | None = None
        self._last_update_id: int = 0
        # Derive webhook secret from bot token if not explicitly set
        # (Zalo Bot Platform convention: SHA256(botToken).hex()[:32])
        if not self.webhook_secret:
            self.webhook_secret = hashlib.sha256(bot_token.encode()).hexdigest()[:32]

    async def handshake(self) -> dict[str, Any]:
        resp = await self._call_api("getMe", {})
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("description") or "Zalo Bot handshake failed"))
        result = resp.get("result") or {}
        return {"id": str(result.get("id", "")), "username": result.get("account_name")}

    async def receive(self, raw_payload: dict[str, Any]) -> InboundMessage | None:
        """Parse a Zalo Bot webhook payload into InboundMessage.

        Text passes through; image/file events stage deferred remote
        attachments (bytes download only after the allow-list check);
        other media events return a notice-only InboundMessage so the user
        gets a visible reply instead of silence. Non-message events
        (follow, etc.) return None.
        """
        event_name = raw_payload.get("event_name", "")
        message = raw_payload.get("message", {})
        event_id = str(raw_payload.get("update_id") or "") or None

        if event_name == "message.text.received":
            text = message.get("text", "")
            if not text:
                return None
            return self._inbound(message, text=text, event_id=event_id)

        if event_name in _SUPPORTED_MEDIA_EVENTS:
            return self._inbound_media(message, event_name, event_id=event_id)

        if event_name == "message.link.received":
            # Links arrive as their own event — treat as text so the agent
            # sees the URL the user shared.
            text = str(message.get("caption") or message.get("link_url") or "").strip()
            if text:
                return self._inbound(message, text=text, event_id=event_id)
            return None

        if event_name.startswith("message.") and event_name.endswith(".received"):
            # sticker/voice/unsupported — visible notice, no run.
            return self._inbound(message, notice=_UNSUPPORTED_NOTICE, event_id=event_id)

        return None

    def _inbound(
        self,
        message: dict[str, Any],
        text: str = "",
        attachments: list[Attachment] | None = None,
        notice: str | None = None,
        event_id: str | None = None,
    ) -> InboundMessage | None:
        chat = message.get("chat", {})
        chat_id = chat.get("id", "")
        from_user = message.get("from", {})
        if from_user.get("is_bot") or not chat_id:
            return None
        message_id = str(message.get("message_id", ""))
        return InboundMessage(
            channel=self.platform,
            bot_id=self.agent_id,
            external_user_id=chat_id,
            text=text,
            message_id=message_id,
            session_id=None,
            new_session=False,
            attachments=attachments,
            notice=notice,
            **self._inbound_metadata(
                chat_id=str(chat_id),
                actor_id=str(from_user.get("id") or "") or None,
                event_id=event_id or message_id,
                reply_to_message_id=message_id,
            ),
        )

    def _inbound_media(
        self, message: dict[str, Any], event_name: str, event_id: str | None = None
    ) -> InboundMessage | None:
        """Stage an image/file event as a deferred attachment."""
        caption = str(message.get("caption") or "").strip()[:CAPTION_MAX_CHARS]
        if event_name == "message.image.received":
            url = str(message.get("photo_url") or "")
            if not url:
                return self._inbound(message, notice=_UNSUPPORTED_NOTICE, event_id=event_id)
            att = Attachment(
                type="image",
                mime_type="image/jpeg",
                data="",
                filename=f"photo_{message.get('message_id', 'image')}.jpg",
                remote={"url": url, "declared_size": 0},
            )
        else:
            url = str(message.get("file_url") or "")
            if not url:
                return self._inbound(message, notice=_UNSUPPORTED_NOTICE, event_id=event_id)
            filename = sanitize_filename(message.get("file_name"), fallback="file")
            att = Attachment(
                type="file",
                mime_type="application/octet-stream",
                data="",
                filename=filename,
                remote={
                    "url": url,
                    "declared_size": int(message.get("file_size") or 0),
                },
            )
        return self._inbound(
            message,
            text=caption or "[sent an attachment]",
            attachments=[att],
            event_id=event_id,
        )

    async def materialize_attachments(self, inbound: InboundMessage) -> None:
        """Download staged Zalo media after the access check passed.

        photo_url/file_url are CDN links that may expire — download promptly.
        Failures leave a visible notice; the run proceeds with whatever
        materialized.
        """
        if not inbound.attachments:
            return
        try:
            validate_media_sizes(
                [
                    (a.mime_type, int(a.remote.get("declared_size") or 0))
                    for a in inbound.attachments
                    if a.remote
                ]
            )
        except MediaError as exc:
            inbound.notice = f"{inbound.notice}\n{exc}" if inbound.notice else str(exc)
            inbound.attachments = []
            return
        kept: list[Attachment] = []
        failures: list[str] = []
        for att in inbound.attachments:
            remote = att.remote
            if not remote:
                kept.append(att)
                continue
            try:
                declared = int(remote.get("declared_size") or 0)
                limit = max_bytes_for(att.mime_type)
                if declared and declared > limit:
                    raise MediaError(f"file exceeds the {limit // (1024 * 1024)} MiB channel limit")
                data = await download_bounded(str(remote.get("url") or ""), limit, ZALO_MEDIA_HOSTS)
                att.data = base64.b64encode(data).decode("ascii")
                att.base64_encoded = True
                att.remote = None
                kept.append(att)
            except MediaError as exc:
                failures.append(f"{att.filename}: {exc}")
            except Exception as exc:
                log.error(
                    "Zalo Bot: media download failed for %s — %s",
                    att.filename,
                    self._redact_exception(exc),
                )
                failures.append(f"{att.filename}: download failed")
        inbound.attachments = kept
        if failures:
            note = "Some attachments couldn't be downloaded — " + "; ".join(failures)
            inbound.notice = f"{inbound.notice}\n{note}" if inbound.notice else note

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Send a reply via Zalo Bot API: POST /sendMessage.

        Splits long messages into multiple sends (2000 char limit).
        """
        formatted = self.format_text(outbound.text)
        chunks = self.split_message(formatted) if formatted.strip() else []

        parts: list[dict[str, Any]] = []
        last_message_id = None
        for chunk in chunks:
            try:
                resp = await self._call_api(
                    "sendMessage",
                    {
                        "chat_id": outbound.chat_id,
                        "text": chunk,
                        "parse_mode": "markdown",
                    },
                )
                if isinstance(resp, dict):
                    if not resp.get("ok", True):
                        err = self._redact_text(resp.get("description") or "unknown error")
                        log.error("Zalo Bot sendMessage failed: %s", err)
                        parts.append({"kind": "text", "status": "failed", "error": err[:300]})
                        return {
                            "success": False,
                            "error": err,
                            "message_id": last_message_id,
                            "parts": parts,
                        }
                    last_message_id = resp.get("result", {}).get("message_id") or resp.get(
                        "message_id"
                    )
                parts.append({"kind": "text", "status": "sent", "message_id": last_message_id})
            except Exception as e:
                log.error("Zalo Bot deliver failed: %s", self._redact_exception(e))
                parts.append({"kind": "text", "status": "uncertain", "error": type(e).__name__})
                return {
                    "success": False,
                    "error": self._redact_exception(e),
                    "message_id": last_message_id,
                    "parts": parts,
                    "uncertain": True,
                }

        for f in outbound.files:
            parts.append(await self._deliver_file(outbound.chat_id, f))

        ok = all(p.get("status") == "sent" for p in parts) if parts else True
        return {
            "success": ok,
            "error": None if ok else "one or more delivery parts failed",
            "message_id": last_message_id,
            "parts": parts,
        }

    async def _deliver_file(self, chat_id: str, f: OutboundFile) -> dict[str, Any]:
        """Send one file — sendPhoto for small JPEG/PNG/WebP, else sendFile."""
        filename = sanitize_filename(f.filename, fallback="file")
        mime = (f.mime_type or "").lower()
        is_photo = mime in PHOTO_MIME_TYPES and len(f.data) <= PHOTO_SEND_MAX_BYTES
        method = "sendPhoto" if is_photo else "sendFile"
        file_field = "photo" if is_photo else "file"
        fields: dict[str, Any] = {"chat_id": chat_id}
        if f.caption:
            fields["caption"] = f.caption[:CAPTION_MAX_CHARS]
        if not is_photo:
            fields["file_name"] = filename
        try:
            resp = await self._call_api_multipart(
                method, fields, file_field, filename, mime or None, f.data
            )
        except Exception as e:
            log.error("Zalo Bot file send failed (%s): %s", filename, self._redact_exception(e))
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "uncertain",
                "error": type(e).__name__,
            }
        if isinstance(resp, dict) and resp.get("ok") is False:
            err = self._redact_text(resp.get("description") or "send rejected")[:300]
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "failed",
                "error": err,
            }
        message_id = None
        if isinstance(resp, dict):
            message_id = (resp.get("result") or {}).get("message_id") or resp.get("message_id")
        return {
            "kind": "file",
            "file_id": f.id,
            "filename": filename,
            "status": "sent",
            "message_id": message_id,
        }

    async def _call_api_multipart(
        self,
        method: str,
        fields: dict[str, Any],
        file_field: str,
        filename: str,
        mime_type: str | None,
        data: bytes,
    ) -> dict[str, Any]:
        """Call a Zalo Bot method with one binary upload (multipart/form-data)."""
        url = ZALO_BOT_API_BASE.format(token=self.bot_token, method=method)
        form = {k: str(v) for k, v in fields.items() if v is not None}
        file_tuple: tuple[str, bytes] | tuple[str, bytes, str]
        file_tuple = (filename, data, mime_type) if mime_type else (filename, data)
        async with httpx.AsyncClient(timeout=120, verify=SSL_CERT_PATH) as client:
            resp = await client.post(url, data=form, files={file_field: file_tuple})
            resp.raise_for_status()
            return resp.json()

    async def send_typing(self, chat_id: str) -> None:
        """Send typing indicator via Zalo Bot API: POST /sendChatAction."""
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
        """Call a Zalo Bot API method."""
        url = ZALO_BOT_API_BASE.format(token=self.bot_token, method=method)
        # Use a long timeout for getUpdates (long-poll), shorter for other methods
        timeout = 90 if method == "getUpdates" else 60
        async with httpx.AsyncClient(timeout=timeout, verify=SSL_CERT_PATH) as client:
            if body:
                resp = await client.post(url, json=body)
            else:
                resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()

    # --- Polling mode ---

    async def start_polling(self) -> None:
        """Start the long-polling loop as a background task."""
        if self._poll_task and not self._poll_task.done():
            return  # Already polling

        # Delete any existing webhook (polling and webhook are mutually exclusive)
        try:
            await self._call_api("deleteWebhook", {})
            log.info("Zalo Bot: deleted existing webhook (switching to polling mode)")
        except Exception:
            pass

        self._poll_task = asyncio.create_task(self._poll_loop())
        log.info("Zalo Bot: polling started for agent %s", self.agent_id)

    async def stop_polling(self) -> None:
        """Stop the polling loop."""
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self._poll_task = None
        log.info("Zalo Bot: polling stopped for agent %s", self.agent_id)

    async def _poll_loop(self) -> None:
        """Long-polling loop: call getUpdates repeatedly, process each update.

        Zalo Bot getUpdates returns a single event object (not a list like Telegram):
          {"ok": true, "result": {"event_name": "...", "message": {...}}}
        When no update arrives during the long-poll window, it returns:
          {"ok": false, "error_code": 408, "description": "Request timeout"}
        """
        log.info("Zalo Bot poll loop started for agent %s", self.agent_id)
        error_backoff = 5  # seconds, grows on repeated errors
        while True:
            try:
                resp = await self._call_api(
                    "getUpdates",
                    {"timeout": str(POLL_TIMEOUT)},
                )

                if isinstance(resp, dict):
                    if not resp.get("ok", False):
                        if resp.get("error_code") == 408:
                            error_backoff = 5  # reset on success-ish
                            if self.lifecycle_state == "reconnecting":
                                self._set_lifecycle("ready")
                            continue  # No updates during long-poll — normal, poll again
                        desc = self._redact_text(resp.get("description") or "unknown error")
                        self._set_lifecycle("reconnecting", desc)
                        log.error("Zalo Bot getUpdates failed: %s", desc)
                        await asyncio.sleep(error_backoff)
                        error_backoff = min(error_backoff * 2, 300)  # cap at 5 min
                        continue
                    if self.lifecycle_state == "reconnecting":
                        self._set_lifecycle("ready")
                    result = resp.get("result")
                    error_backoff = 5  # reset on success
                    # Real API: result is a single event object
                    # Legacy/test compat: result may be a list of updates
                    if isinstance(result, list):
                        for update in result:
                            asyncio.create_task(self._process_update(update))
                    elif isinstance(result, dict):
                        asyncio.create_task(self._process_update(result))
                elif isinstance(resp, list):
                    # Legacy/test compat: raw list of updates
                    error_backoff = 5
                    for update in resp:
                        asyncio.create_task(self._process_update(update))

            except asyncio.CancelledError:
                log.info("Zalo Bot poll loop cancelled for agent %s", self.agent_id)
                raise
            except Exception as e:
                self._set_lifecycle("reconnecting", e)
                log.error("Zalo Bot poll loop error: %s", self._redact_exception(e))
                await asyncio.sleep(error_backoff)
                error_backoff = min(error_backoff * 2, 300)  # cap at 5 min

    async def _process_update(self, update: dict[str, Any]) -> None:
        """Process a single Zalo Bot update: parse → gate → run → deliver."""
        try:
            inbound = await self.receive(update)
            if inbound is None:
                return

            has_media = bool(inbound.attachments)

            # "chatid" self-discovery replies even to unlisted chats — it only
            # echoes the sender's own ID (v0.2.8). Media messages never trigger
            # it: a caption is content, not a command.
            from .decisions import maybe_reply_chat_id

            if not has_media and await maybe_reply_chat_id(
                platform="zalo_bot", agent_id=self.agent_id, inbound=inbound
            ):
                return

            if not self.chat_allowed(inbound.external_user_id):
                log.info(
                    "Zalo Bot: dropping message from %s — not in allowed chat IDs",
                    inbound.external_user_id,
                )
                return

            # Decision commands never fire on media — a caption can't authorize.
            if not has_media and inbound.notice is None:
                from .decisions import maybe_handle_decision

                if await maybe_handle_decision(
                    platform="zalo_bot", agent_id=self.agent_id, inbound=inbound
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

            # Durable admission (v0.2.10 W2/D05) — same seam as Telegram:
            # commit before heavy work, FIFO lane owns media/run/delivery.
            from .admission import AdmissionOverload, admit_and_drain, serialize_inbound_payload

            chat_id = inbound.external_user_id
            connection = self.channel_config_id or self.agent_id
            event_identity = str(update.get("update_id") or inbound.message_id)
            try:
                await admit_and_drain(
                    platform="zalo_bot",
                    channel_config_id=self.channel_config_id,
                    agent_id=self.agent_id,
                    conversation_key=inbound.conversation_key or f"zalo_bot:{connection}:{chat_id}",
                    actor_id=inbound.actor_id
                    or str(((update.get("message") or {}).get("from") or {}).get("id", "")),
                    event_id=inbound.event_id or event_identity,
                    dedup_key=f"zalo_bot:{connection}:{event_identity}",
                    payload=serialize_inbound_payload(inbound, self._secret_values()),
                )
            except AdmissionOverload as exc:
                log.error("Zalo Bot: admission refused — %s", self._redact_exception(exc))
                await self.deliver(
                    OutboundMessage(
                        session_id="",
                        text="I'm overloaded right now — please try again in a little while.",
                        chat_id=chat_id,
                    )
                )

        except Exception as exc:
            log.error("Zalo Bot: failed to process update\n%s", self._redact_exception_trace(exc))

    def format_text(self, text: str) -> str:
        """Zalo Bot supports markdown — pass through."""
        return text

    def verify_webhook_secret(self, secret_token: str | None) -> bool:
        """Verify the X-Bot-Api-Secret-Token header.

        The secret is derived as SHA256(botToken).hex()[:32] by convention.
        """
        if not secret_token:
            return False
        return hmac.compare_digest(secret_token, self.webhook_secret)


# Auto-register on import
register_channel_class("zalo_bot", ZaloBotChannel)
