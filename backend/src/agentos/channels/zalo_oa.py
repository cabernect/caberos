"""Zalo Official Account (OA) channel implementation (Ticket 08c).

Uses the Zalo OA OpenAPI v3.0 for delivering replies and receiving webhooks.

Zalo OA is the business/enterprise messaging platform on Zalo. It requires:
  - An OA (Official Account) registered at https://oa.zalo.me
  - An App with app_id + secret_key (OAuth login to get access_token)
  - The access_token is used as the bot_token in ChannelConfig

Two message types for replies:
  - "cs" (customer service): reply within 7 days of user interaction
  - "transaction": transactional messages (template-based)
  - "promotion": promotional messages (template-based)

We use "cs" for conversational replies (agent responses).

Webhook events from Zalo OA:
  - user_send_text: user sent a text message
  - follow: user followed the OA
  - unfollow: user unfollowed
  - user_send_image, user_send_file, etc.

Webhook payload format (Zalo OA):
  {
    "event_name": "user_send_text",
    "message": {
      "text": "hello",
      "msg_id": "abc123",
      "sender": {
        "id": "user_zalo_id",
        "display_name": "Nguyen Van A"
      }
    }
  }

API reference: https://oa.zalo.me/home/documents

Setup:
  1. Register OA at https://oa.zalo.me
  2. Create an App, get app_id + secret_key
  3. OAuth login to get access_token (store as bot_token in ChannelConfig)
  4. Configure webhook URL in OA settings:
     url=https://your-domain/api/channels/zalo_oa/webhook?agent_id={agent_id}
  5. Note: Zalo OA requires HTTPS and ideally a Vietnam IP for full user info
"""

import base64
import hashlib
import hmac
import json
import logging
from typing import Any

import httpx

from ..pipeline import Attachment, InboundMessage
from ..ssl_utils import SSL_CERT_PATH
from .base import Channel, OutboundFile, OutboundMessage, OutputConstraints
from .media import (
    MediaError,
    download_bounded,
    max_bytes_for,
    sanitize_filename,
    validate_media_sizes,
)
from .registry import register_channel_class

log = logging.getLogger(__name__)

ZALO_OA_API_BASE = "https://openapi.zalo.me/v3.0/oa/message"
ZALO_OA_UPLOAD_BASE = "https://openapi.zalo.me/v2.0/oa/upload"

# Zalo CDN hosts allowed for inbound attachment downloads (W6).
ZALO_MEDIA_HOSTS = ("zdn.vn", "zalo.me", "zaloplatforms.com", "zaloapp.com")

# Zalo OA upload limits (v2.0 upload API): images jpg/png ≤ 1 MB, files
# PDF/DOC/DOCX/CSV ≤ 5 MB. These are platform ceilings — tighten, never loosen.
OA_IMAGE_MAX_BYTES = 1 * 1024 * 1024
OA_FILE_MAX_BYTES = 5 * 1024 * 1024
OA_IMAGE_MIME_TYPES = {"image/jpeg", "image/png"}
OA_FILE_EXTENSIONS = {".pdf", ".doc", ".docx", ".csv"}

_SUPPORTED_MEDIA_EVENTS = {"user_send_image", "user_send_file"}
_UNSUPPORTED_NOTICE = (
    "I can only handle text, photos and files here — "
    "this kind of message isn't supported on Zalo OA yet."
)


def verify_zalo_oa_signature(body: bytes, secret: str, signature: str) -> bool:
    """Verify Zalo OA's documented raw-body webhook signature.

    The documented construction is ``sha256(appId + data + timestamp +
    OAsecretKey)`` where ``data`` is the exact JSON request body. It is not
    HMAC. The caller decides whether unsigned webhooks are allowed; with an
    empty secret or missing signed fields this returns False.
    """
    if not secret or not signature:
        return False
    try:
        raw_text = body.decode("utf-8")
        payload = json.loads(raw_text)
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    app_id = str(payload.get("app_id") or "")
    timestamp = str(payload.get("timestamp") or "")
    if not app_id or not timestamp:
        return False
    digest = hashlib.sha256((app_id + raw_text + timestamp + secret).encode()).hexdigest()
    received = signature.strip()
    if received.lower().startswith("mac="):
        received = received[4:].strip()
    return hmac.compare_digest(digest, received)


class ZaloOAChannel(Channel):
    """Zalo Official Account channel — webhook inbound, HTTP POST outbound."""

    platform = "zalo_oa"
    constraints = OutputConstraints(
        max_length=None,  # Zalo OA doesn't have a strict char limit for cs messages
        supported_formatting=["plain"],  # Zalo OA text messages are plain text
        supports_typing_indicator=False,  # Zalo OA has no typing indicator API
    )
    supports_inbound_media = True
    supports_outbound_files = True

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        # bot_token = access_token from Zalo OA OAuth
        self._access_token = bot_token

    async def handshake(self) -> dict[str, Any]:
        headers = {"access_token": self._access_token}
        async with httpx.AsyncClient(timeout=30, verify=SSL_CERT_PATH) as client:
            resp = await client.get("https://openapi.zalo.me/v2.0/oa/getoa", headers=headers)
            body = resp.json()
        if body.get("error") not in (0, None):
            raise RuntimeError(str(body.get("message") or "Zalo OA handshake failed"))
        data = body.get("data") or {}
        return {
            "id": str(data.get("oaid") or data.get("oa_id") or ""),
            "username": data.get("name"),
        }

    async def receive(self, raw_payload: dict[str, Any]) -> InboundMessage | None:
        """Parse a Zalo OA webhook payload into InboundMessage.

        Text passes through; user_send_image/user_send_file stage deferred
        attachments from ``message.attachments`` (bytes download only after
        the allow-list check); other user_send_* media events return a
        notice-only InboundMessage. Non-message events (follow, etc.)
        return None.
        """
        event_name = raw_payload.get("event_name", "")
        message = raw_payload.get("message", {})
        sender = raw_payload.get("sender", message.get("sender", {}))
        user_id = sender.get("id", "")
        msg_id = message.get("msg_id", "")

        def _inbound(
            text: str = "",
            attachments: list[Attachment] | None = None,
            notice: str | None = None,
        ) -> InboundMessage | None:
            if not user_id:
                return None
            return InboundMessage(
                channel=self.platform,
                bot_id=self.agent_id,
                external_user_id=user_id,
                text=text,
                message_id=str(msg_id),
                session_id=None,
                new_session=False,
                attachments=attachments,
                notice=notice,
                **self._inbound_metadata(
                    chat_id=str(user_id),
                    actor_id=str(user_id),
                    event_id=str(msg_id),
                    reply_to_message_id=str(msg_id),
                ),
            )

        if event_name == "user_send_text":
            text = message.get("text", "")
            if not text:
                return None
            return _inbound(text=text)

        if event_name in _SUPPORTED_MEDIA_EVENTS:
            return self._inbound_media(message, event_name, _inbound)

        if event_name.startswith("user_send_"):
            # audio/video/sticker/gif/location/business_card — visible notice.
            return _inbound(notice=_UNSUPPORTED_NOTICE)

        return None

    def _inbound_media(self, message, event_name, make_inbound):
        """Stage the first supported attachment from message.attachments."""
        wanted = "image" if event_name == "user_send_image" else "file"
        for item in message.get("attachments") or []:
            if item.get("type") != wanted:
                continue
            payload = item.get("payload") or {}
            url = str(payload.get("url") or "")
            if not url:
                continue
            if wanted == "image":
                att = Attachment(
                    type="image",
                    mime_type="image/jpeg",
                    data="",
                    filename=f"photo_{message.get('msg_id', 'image')}.jpg",
                    remote={"url": url, "declared_size": 0},
                )
            else:
                att = Attachment(
                    type="file",
                    mime_type="application/octet-stream",
                    data="",
                    filename=sanitize_filename(payload.get("name"), fallback="file"),
                    remote={
                        "url": url,
                        "declared_size": int(payload.get("size") or 0),
                        "checksum_md5": payload.get("checksum"),
                    },
                )
            return make_inbound(text="[sent an attachment]", attachments=[att])
        return make_inbound(notice=_UNSUPPORTED_NOTICE)

    async def materialize_attachments(self, inbound: InboundMessage) -> None:
        """Download staged OA attachments after the access check passed."""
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
                checksum = remote.get("checksum_md5")
                if checksum and hashlib.md5(data).hexdigest() != str(checksum).lower():
                    raise MediaError("file checksum mismatch")
                att.data = base64.b64encode(data).decode("ascii")
                att.base64_encoded = True
                att.remote = None
                kept.append(att)
            except MediaError as exc:
                failures.append(f"{att.filename}: {exc}")
            except Exception as exc:
                log.error(
                    "Zalo OA: attachment download failed for %s — %s",
                    att.filename,
                    self._redact_exception(exc),
                )
                failures.append(f"{att.filename}: download failed")
        inbound.attachments = kept
        if failures:
            note = "Some attachments couldn't be downloaded — " + "; ".join(failures)
            inbound.notice = f"{inbound.notice}\n{note}" if inbound.notice else note

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Send a reply via Zalo OA API: POST /v3.0/oa/message/cs

        Uses "cs" (customer service) message type for conversational replies.
        """
        formatted = self.format_text(outbound.text)
        chunks = self.split_message(formatted) if formatted.strip() else []

        parts: list[dict[str, Any]] = []
        last_msg_id = None
        for chunk in chunks:
            try:
                resp = await self._call_api(
                    "cs",
                    {
                        "recipient": {"user_id": outbound.chat_id},
                        "message": {"text": chunk},
                    },
                )
                # Zalo OA returns {"data": {"message_id": "..."}, "error": 0, "message": "Success"}
                if resp.get("error") == 0 or resp.get("error") is None:
                    last_msg_id = resp.get("data", {}).get("message_id")
                    parts.append({"kind": "text", "status": "sent", "message_id": last_msg_id})
                else:
                    error_msg = self._redact_text(resp.get("message") or "Unknown Zalo OA error")
                    log.error("Zalo OA deliver failed: %s (error=%s)", error_msg, resp.get("error"))
                    parts.append({"kind": "text", "status": "failed", "error": error_msg[:300]})
                    return {
                        "success": False,
                        "error": f"Zalo OA: {error_msg}",
                        "message_id": last_msg_id,
                        "parts": parts,
                    }
            except Exception as e:
                log.error("Zalo OA deliver failed: %s", self._redact_exception(e))
                parts.append({"kind": "text", "status": "uncertain", "error": type(e).__name__})
                return {
                    "success": False,
                    "error": self._redact_exception(e),
                    "message_id": last_msg_id,
                    "parts": parts,
                    "uncertain": True,
                }

        for f in outbound.files:
            parts.append(await self._deliver_file(outbound.chat_id, f))

        ok = all(p.get("status") == "sent" for p in parts) if parts else True
        return {
            "success": ok,
            "error": None if ok else "one or more delivery parts failed",
            "message_id": last_msg_id,
            "parts": parts,
        }

    async def _deliver_file(self, chat_id: str, f: OutboundFile) -> dict[str, Any]:
        """Upload then send one file through the Zalo OA cs API.

        Platform ceilings: images jpg/png ≤ 1 MB via upload/image, files
        PDF/DOC/DOCX/CSV ≤ 5 MB via upload/file. Anything else fails visibly.
        """
        filename = sanitize_filename(f.filename, fallback="file")
        mime = (f.mime_type or "").lower()
        is_image = mime in OA_IMAGE_MIME_TYPES or filename.lower().endswith(
            (".jpg", ".jpeg", ".png")
        )

        if is_image:
            if len(f.data) > OA_IMAGE_MAX_BYTES:
                return self._file_part(f, filename, "failed", "image exceeds Zalo OA's 1 MB limit")
            kind = "image"
        else:
            ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            if ext not in OA_FILE_EXTENSIONS:
                return self._file_part(
                    f,
                    filename,
                    "failed",
                    "Zalo OA only delivers PDF/DOC/DOCX/CSV files",
                )
            if len(f.data) > OA_FILE_MAX_BYTES:
                return self._file_part(f, filename, "failed", "file exceeds Zalo OA's 5 MB limit")
            kind = "file"

        try:
            token = await self._upload(kind, filename, mime, f.data)
            resp = await self._call_api(
                "cs",
                {
                    "recipient": {"user_id": chat_id},
                    "message": {
                        "attachment": {
                            "type": "file" if kind == "file" else "template",
                            "payload": (
                                {"token": token}
                                if kind == "file"
                                else {
                                    "template_type": "media",
                                    "elements": [{"media_type": "image", "attachment_id": token}],
                                }
                            ),
                        }
                    },
                },
            )
        except Exception as e:
            log.error("Zalo OA file send failed (%s): %s", filename, self._redact_exception(e))
            return self._file_part(f, filename, "uncertain", type(e).__name__)

        if resp.get("error") == 0 or resp.get("error") is None:
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "sent",
                "message_id": resp.get("data", {}).get("message_id"),
            }
        err = str(resp.get("message") or "send rejected")[:300]
        return self._file_part(f, filename, "failed", err)

    @staticmethod
    def _file_part(f: OutboundFile, filename: str, status: str, error: str) -> dict[str, Any]:
        return {
            "kind": "file",
            "file_id": f.id,
            "filename": filename,
            "status": status,
            "error": error,
        }

    async def _upload(self, kind: str, filename: str, mime: str, data: bytes) -> str:
        """Upload bytes via v2.0/oa/upload/{image,file} → token/attachment_id."""
        url = f"{ZALO_OA_UPLOAD_BASE}/{'image' if kind == 'image' else 'file'}"
        headers = {"access_token": self._access_token}
        async with httpx.AsyncClient(timeout=120, verify=SSL_CERT_PATH) as client:
            resp = await client.post(
                url,
                headers=headers,
                files={"file": (filename, data, mime or "application/octet-stream")},
            )
            body = resp.json()
        if body.get("error") not in (0, None):
            raise MediaError(str(body.get("message") or "upload rejected"))
        data_out = body.get("data") or {}
        token = data_out.get("token") or data_out.get("attachment_id")
        if not token:
            raise MediaError("upload returned no token")
        return str(token)

    async def _call_api(self, message_type: str, body: dict[str, Any]) -> dict[str, Any]:
        """Call the Zalo OA message API."""
        url = f"{ZALO_OA_API_BASE}/{message_type}"
        headers = {
            "access_token": self._access_token,
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30, verify=SSL_CERT_PATH) as client:
            resp = await client.post(url, json=body, headers=headers)
            return resp.json()

    def verify_webhook_signature(self, body: bytes, signature: str) -> bool:
        """Verify Zalo OA's X-ZEvent-Signature against the exact raw body.

        Zalo documents ``mac=sha256(appId + data + timestamp + OAsecretKey)``,
        where ``data`` is the unchanged JSON request body. This is a plain
        SHA-256 concatenation, not HMAC; re-serializing the payload can change
        whitespace/order and invalidate a legitimate signature.
        """
        if not self.webhook_secret:
            return True  # No secret configured — skip verification
        return verify_zalo_oa_signature(body, self.webhook_secret, signature)


# Auto-register on import
register_channel_class("zalo_oa", ZaloOAChannel)
