"""Discord channel implementation (Ticket 08c).

Uses the Discord Bot API for receiving messages (via webhook or gateway) and
delivering replies. No SDK dependency — just plain HTTP calls via httpx.

Two modes:
  - **webhook** (default): Discord pushes interactions/messages to a public HTTPS URL.
    Requires a public URL (ngrok/cloudflare tunnel or VPS).
  - **polling**: Bot polls Discord gateway via WebSocket (not implemented yet —
    Discord's gateway is WebSocket-based, not HTTP long-polling like Telegram).

Setup:
  1. Create a bot at https://discord.com/developers/applications
  2. Enable "Message Content Intent" in Bot settings
  3. Add bot to your server with scopes=bot, permissions=Send Messages
  4. Add channel config in CaberOS (platform=discord, bot_token, agent_id)
  5. Webhook mode: set webhook URL in Discord Developer Portal → Webhooks
     url=https://your-domain/api/channels/discord/webhook?agent_id={agent_id}

Discord API reference: https://discord.com/developers/docs/intro
"""

import base64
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

DISCORD_API_BASE = "https://discord.com/api/v10"

# Discord CDN hosts allowed for inbound attachment downloads (W6). Bots can
# upload up to 25 MiB per file on unboosted servers — tighten, never loosen.
DISCORD_MEDIA_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
DISCORD_FILE_MAX_BYTES = 25 * 1024 * 1024


class DiscordChannel(Channel):
    """Discord Bot API channel — webhook inbound, HTTP POST outbound."""

    platform = "discord"
    constraints = OutputConstraints(
        max_length=2000,
        supported_formatting=["markdown"],
        supports_typing_indicator=False,  # Discord typing requires gateway (WebSocket)
    )
    supports_inbound_media = True
    supports_outbound_files = True

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        # Discord bot tokens need the "Bot " prefix for API calls
        self._auth_header = (
            self.bot_token if self.bot_token.startswith("Bot ") else f"Bot {self.bot_token}"
        )

    async def handshake(self) -> dict[str, Any]:
        result = await self._call_api("/users/@me")
        return {"id": str(result.get("id", "")), "username": result.get("username")}

    async def receive(self, raw_payload: dict[str, Any]) -> InboundMessage | None:
        """Parse a Discord webhook payload into InboundMessage.

        Discord sends different payload types:
        - Interaction (slash command): type=2 (APPLICATION_COMMAND)
        - Message create: via gateway event (not webhook — but we support it if forwarded)
        """
        # Discord interaction (slash command or message component)
        if raw_payload.get("type") == 1:
            # PING — Discord verification, not a message
            return None

        # Slash command interaction (type=2, data.name = command name)
        if raw_payload.get("type") == 2:
            data = raw_payload.get("data", {})
            channel_id = raw_payload.get("channel_id", "")
            # Build text from options first, then fall back to value, then command name
            options = data.get("options", [])
            if options:
                text = " ".join(str(opt.get("value", "")) for opt in options if opt.get("value"))
            else:
                text = data.get("value") or data.get("name", "")
            if not text or not channel_id:
                return None
            event_id = str(raw_payload.get("id", ""))
            user = (raw_payload.get("member") or {}).get("user") or raw_payload.get("user") or {}
            return InboundMessage(
                channel=self.platform,
                bot_id=self.agent_id,
                external_user_id=channel_id,
                text=text,
                message_id=event_id,
                session_id=None,
                new_session=False,
                **self._inbound_metadata(
                    chat_id=str(channel_id),
                    actor_id=str(user.get("id") or "") or None,
                    event_id=event_id,
                    reply_to_message_id=event_id,
                    conversation_scope=str(raw_payload.get("guild_id") or "dm"),
                ),
            )

        # Gateway-style message create event (if forwarded by a gateway adapter)
        if raw_payload.get("type") == 0 and raw_payload.get("t") == "MESSAGE_CREATE":
            data = raw_payload.get("d", {})
            # Ignore bot messages (including our own)
            author = data.get("author", {})
            if author.get("bot"):
                return None
            channel_id = data.get("channel_id", "")
            text = data.get("content", "")
            attachments = self._stage_attachments(data.get("attachments") or [])
            if (not text and not attachments) or not channel_id:
                return None
            event_id = str(data.get("id", ""))
            return InboundMessage(
                channel=self.platform,
                bot_id=self.agent_id,
                external_user_id=channel_id,
                text=text or "[sent an attachment]",
                message_id=event_id,
                session_id=None,
                new_session=False,
                attachments=attachments or None,
                **self._inbound_metadata(
                    chat_id=str(channel_id),
                    actor_id=str(author.get("id") or "") or None,
                    event_id=event_id,
                    reply_to_message_id=event_id,
                    conversation_scope=str(data.get("guild_id") or "dm"),
                ),
            )

        # Direct message payload (from webhook forwarding)
        content = raw_payload.get("content", "")
        channel_id = raw_payload.get("channel_id", "")
        author = raw_payload.get("author", {})
        attachments = self._stage_attachments(raw_payload.get("attachments") or [])
        if (content or attachments) and channel_id and not author.get("bot"):
            event_id = str(raw_payload.get("id", ""))
            return InboundMessage(
                channel=self.platform,
                bot_id=self.agent_id,
                external_user_id=channel_id,
                text=content or "[sent an attachment]",
                message_id=event_id,
                session_id=None,
                new_session=False,
                attachments=attachments or None,
                **self._inbound_metadata(
                    chat_id=str(channel_id),
                    actor_id=str(author.get("id") or "") or None,
                    event_id=event_id,
                    reply_to_message_id=event_id,
                    conversation_scope=str(raw_payload.get("guild_id") or "dm"),
                ),
            )

        return None

    def _stage_attachments(self, raw: list[dict[str, Any]]) -> list[Attachment]:
        """Stage Discord attachments as deferred remote refs — metadata only.

        Bytes download in materialize_attachments() after the allow-list
        check; the CDN URL is validated against Discord hosts there.
        """
        staged: list[Attachment] = []
        for item in raw[:8]:
            url = item.get("url") or ""
            if not url:
                continue
            mime = str(item.get("content_type") or "application/octet-stream")
            filename = sanitize_filename(item.get("filename"), fallback="attachment")
            staged.append(
                Attachment(
                    type="image" if mime.startswith("image/") else "file",
                    mime_type=mime,
                    data="",
                    filename=filename,
                    remote={
                        "url": url,
                        "declared_size": int(item.get("size") or 0),
                    },
                )
            )
        return staged

    async def materialize_attachments(self, inbound: InboundMessage) -> None:
        """Download staged Discord CDN attachments after access is confirmed."""
        if not inbound.attachments:
            return
        staged = [a for a in inbound.attachments if a.remote]
        try:
            validate_media_sizes(
                [(a.mime_type, int(a.remote.get("declared_size") or 0)) for a in staged]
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
                limit = max_bytes_for(att.mime_type)
                data = await download_bounded(
                    str(remote.get("url") or ""), limit, DISCORD_MEDIA_HOSTS
                )
                att.data = base64.b64encode(data).decode("ascii")
                att.base64_encoded = True
                att.remote = None
                kept.append(att)
            except MediaError as exc:
                failures.append(f"{att.filename}: {exc}")
            except Exception as exc:
                log.error(
                    "Discord: attachment download failed for %s — %s",
                    att.filename,
                    self._redact_exception(exc),
                )
                failures.append(f"{att.filename}: download failed")
        inbound.attachments = kept
        if failures:
            note = "Some attachments couldn't be downloaded — " + "; ".join(failures)
            inbound.notice = f"{inbound.notice}\n{note}" if inbound.notice else note

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Send a reply via Discord Bot API: POST /channels/{channel_id}/messages.

        Splits long messages into multiple sends (2000 char limit).
        """
        formatted = self.format_text(outbound.text)
        chunks = self.split_message(formatted) if formatted.strip() else []

        parts: list[dict[str, Any]] = []
        last_message_id = None
        for chunk in chunks:
            try:
                resp = await self._call_api(
                    f"/channels/{outbound.chat_id}/messages",
                    {"content": chunk},
                )
                last_message_id = resp.get("id")
                parts.append({"kind": "text", "status": "sent", "message_id": last_message_id})
            except Exception as e:
                log.error("Discord deliver failed: %s", self._redact_exception(e))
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

    async def _deliver_file(self, channel_id: str, f: OutboundFile) -> dict[str, Any]:
        """Send one file as its own message — Discord renders image/* inline."""
        filename = sanitize_filename(f.filename, fallback="file")
        if len(f.data) > DISCORD_FILE_MAX_BYTES:
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "failed",
                "error": "file exceeds Discord's 25 MiB upload limit",
            }
        try:
            resp = await self._call_api_multipart(
                f"/channels/{channel_id}/messages",
                {"attachments": [{"id": 0, "filename": filename}]},
                "files[0]",
                filename,
                f.mime_type or "application/octet-stream",
                f.data,
            )
        except Exception as e:
            log.error("Discord file send failed (%s): %s", filename, self._redact_exception(e))
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": "uncertain",
                "error": type(e).__name__,
            }
        return {
            "kind": "file",
            "file_id": f.id,
            "filename": filename,
            "status": "sent",
            "message_id": resp.get("id"),
        }

    async def _call_api_multipart(
        self,
        path: str,
        payload: dict[str, Any],
        file_field: str,
        filename: str,
        mime_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        """POST multipart/form-data — payload_json plus one file part."""
        import json as _json

        url = f"{DISCORD_API_BASE}{path}"
        headers = {"Authorization": self._auth_header}
        async with httpx.AsyncClient(timeout=120, verify=SSL_CERT_PATH) as client:
            resp = await client.post(
                url,
                data={"payload_json": _json.dumps(payload)},
                files={file_field: (filename, data, mime_type)},
                headers=headers,
            )
            resp.raise_for_status()
            return resp.json() if resp.status_code != 204 else {}

    async def _call_api(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a Discord API endpoint."""
        url = f"{DISCORD_API_BASE}{path}"
        headers = {"Authorization": self._auth_header}
        async with httpx.AsyncClient(timeout=30, verify=SSL_CERT_PATH) as client:
            if body:
                resp = await client.post(url, json=body, headers=headers)
            else:
                resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            if resp.status_code == 204:
                return {}
            return resp.json()

    def format_text(self, text: str) -> str:
        """Discord supports standard markdown — pass through."""
        return text


# Auto-register on import
register_channel_class("discord", DiscordChannel)
