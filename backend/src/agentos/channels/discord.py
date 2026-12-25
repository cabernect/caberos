"""Discord Gateway channel.

Normal messages arrive through Discord's Gateway WebSocket; replies and files
use the Discord Bot HTTP API. Legacy webhook/interactions rows are explicit
unsupported configuration states, not normal-message ingress.

Setup:
  1. Create a bot at https://discord.com/developers/applications
  2. Enable "Message Content Intent" in Bot settings for guild text
  3. Add the bot with the bot scope and Send Messages permission
  4. Add the channel in CaberOS with mode=gateway

Discord API reference: https://discord.com/developers/docs/intro
"""

import asyncio
import base64
import contextlib
import json
import logging
import random
import ssl
import sys
import time
from typing import Any

import httpx
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosed

from .. import __version__ as _AGENTOS_VERSION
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
DISCORD_USER_AGENT = f"DiscordBot (https://github.com/cabernect/caberos, {_AGENTOS_VERSION})"

# Discord CDN hosts allowed for inbound attachment downloads (W6). Bots can
# upload up to 25 MiB per file on unboosted servers — tighten, never loosen.
DISCORD_MEDIA_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
DISCORD_FILE_MAX_BYTES = 25 * 1024 * 1024

# Normal guild text, DM text and message content. CaberOS does not request
# presence/member-list privileges for the first Gateway slice.
DISCORD_GATEWAY_INTENTS = (1 << 9) | (1 << 12) | (1 << 15)
DISCORD_THREAD_TYPES = {10, 11, 12}  # announcement/public/private thread
DISCORD_INGRESS_QUEUE_MAX = 1000
DISCORD_GATEWAY_RECONNECT_CLOSE_CODE = 4000
DISCORD_FATAL_CLOSE_CODES = {
    4004: "Discord rejected the bot token; replace the token",
    4010: "Discord rejected the gateway shard configuration",
    4011: "Discord requires sharding for this bot; CaberOS v0.2.10 supports one process",
    4012: "Discord rejected the gateway API version",
    4013: "Discord rejected the requested gateway intents",
    4014: "Discord disallowed the requested intents; enable Message Content Intent for the bot",
}


class DiscordAPIError(RuntimeError):
    """HTTP response received from Discord; 4xx means the request was rejected."""

    def __init__(self, status: int, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.definitive_rejection = 400 <= status < 500


class DiscordGatewayFatal(RuntimeError):
    pass


class _GatewayReconnect(RuntimeError):
    pass


class _GatewayInvalidSession(RuntimeError):
    def __init__(self, *, resumable: bool):
        super().__init__("invalid gateway session")
        self.resumable = resumable


class _GatewaySessionStartLimited(RuntimeError):
    def __init__(self, retry_after: float):
        super().__init__(
            f"Discord session-start limit exhausted; retry after about {max(1, int(retry_after))}s"
        )
        self.retry_after = retry_after


class DiscordChannel(Channel):
    """Discord Bot API channel — Gateway inbound, HTTP POST outbound."""

    platform = "discord"
    constraints = OutputConstraints(
        max_length=2000,
        supported_formatting=["markdown"],
        supports_typing_indicator=False,
    )
    supports_inbound_media = True
    supports_outbound_files = True

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        # Discord bot tokens need the "Bot " prefix for API calls
        self._auth_header = (
            self.bot_token if self.bot_token.startswith("Bot ") else f"Bot {self.bot_token}"
        )
        self._gateway_task: asyncio.Task | None = None
        self._gateway_ws: Any | None = None
        self._gateway_started_event: asyncio.Event | None = None
        self._gateway_stop_requested = False
        self._gateway_session_id = ""
        self._gateway_resume_url = ""
        self._gateway_sequence: int | None = None
        self._gateway_heartbeat_ack = True
        self._gateway_connection_had_ready = False
        self._gateway_send_lock = asyncio.Lock()
        self._gateway_ingress_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._gateway_ingress_task: asyncio.Task | None = None
        self._thread_parent_cache: dict[str, str] = {}

    async def handshake(self) -> dict[str, Any]:
        try:
            result = await self._call_api("/users/@me")
        except DiscordAPIError as exc:
            if exc.status == 401:
                raise RuntimeError("Discord rejected the bot token; replace the token") from exc
            raise
        return {"id": str(result.get("id", "")), "username": result.get("username")}

    async def start(self, mode: str, ownership_claim=None) -> None:
        """Discord normal-message ingress is Gateway-only.

        Legacy webhook/interactions rows are shown as operator-actionable
        errors instead of appearing connected while normal messages cannot
        arrive. They can be migrated by switching the same config to gateway.
        """
        if mode != "gateway":
            async with self._lifecycle_lock:
                self._set_lifecycle(
                    "error",
                    "legacy Discord webhook/polling mode cannot receive normal messages; "
                    "switch this channel to Gateway mode",
                )
            return
        await super().start(mode, ownership_claim=ownership_claim)

    # --- Gateway mode ---

    def _mark_gateway_start_outcome(self) -> None:
        event = self._gateway_started_event
        if event is not None and not event.is_set():
            event.set()

    async def start_gateway(self) -> None:
        """Start the Discord Gateway client and wait for its first outcome."""
        if self._gateway_task and not self._gateway_task.done():
            return
        self._gateway_stop_requested = False
        self._gateway_started_event = asyncio.Event()
        self._gateway_ingress_queue = asyncio.Queue(maxsize=DISCORD_INGRESS_QUEUE_MAX)
        self._gateway_ingress_task = asyncio.create_task(self._gateway_ingress_loop())
        self._gateway_task = asyncio.create_task(self._gateway_loop())
        try:
            await asyncio.wait_for(self._gateway_started_event.wait(), timeout=20)
        except Exception:
            self._gateway_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._gateway_task
            raise

    async def stop_gateway(self) -> None:
        """Stop the socket, heartbeat and reconnect loop."""
        self._gateway_stop_requested = True
        ws = self._gateway_ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        task = self._gateway_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._gateway_task = None
        self._gateway_ws = None
        queue = self._gateway_ingress_queue
        ingress = self._gateway_ingress_task
        if queue is not None and ingress is not None and not ingress.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(queue.join(), timeout=2)
            ingress.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ingress
        self._gateway_ingress_task = None
        self._gateway_ingress_queue = None

    async def _gateway_loop(self) -> None:
        """Reconnecting protocol loop owned by the channel lifecycle task."""
        backoff = 1.0
        try:
            while not self._gateway_stop_requested:
                self._gateway_connection_had_ready = False
                connection_started_at = time.monotonic()
                retry_after = None
                try:
                    await self._gateway_connect_once()
                    raise RuntimeError("Discord gateway connection ended")
                except asyncio.CancelledError:
                    raise
                except DiscordGatewayFatal as exc:
                    self._set_lifecycle("error", exc)
                    self._mark_gateway_start_outcome()
                    return
                except Exception as exc:
                    retry_after = getattr(exc, "retry_after", None)
                    if isinstance(exc, _GatewayInvalidSession) and not exc.resumable:
                        self._gateway_session_id = ""
                        self._gateway_resume_url = ""
                        self._gateway_sequence = None
                    if self._gateway_stop_requested:
                        break
                    if (
                        isinstance(exc, DiscordAPIError)
                        and exc.definitive_rejection
                        and exc.status != 429
                    ):
                        self._set_lifecycle("error", exc)
                        self._mark_gateway_start_outcome()
                        return
                    self._set_lifecycle("reconnecting", exc)
                    self._mark_gateway_start_outcome()
                    log.warning(
                        "Discord gateway reconnecting for agent %s: %s",
                        self.agent_id,
                        self.lifecycle_error,
                    )

                had_ready = self._gateway_connection_had_ready
                stable_ready = had_ready and time.monotonic() - connection_started_at >= 60
                if stable_ready:
                    backoff = 1.0
                delay = min(backoff + random.uniform(0, 0.5), 60.0)
                if retry_after is not None:
                    delay = max(delay, float(retry_after))
                await asyncio.sleep(delay)
                if not stable_ready:
                    backoff = min(backoff * 2, 60.0)
        finally:
            ws = self._gateway_ws
            self._gateway_ws = None
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()

    async def _gateway_connect_once(self) -> None:
        """Run one discovery → hello → identify/resume → dispatch connection."""
        info = await self._call_api("/gateway/bot")
        can_resume = bool(self._gateway_session_id and self._gateway_resume_url)
        if not can_resume:
            limit = info.get("session_start_limit") or {}
            try:
                remaining = int(limit.get("remaining", 1))
            except (TypeError, ValueError):
                remaining = 1
            if remaining <= 0:
                reset_after = float(limit.get("reset_after") or 0) / 1000
                raise _GatewaySessionStartLimited(reset_after)

        base_url = self._gateway_resume_url if can_resume else str(info.get("url") or "")
        if not base_url:
            raise RuntimeError("Discord gateway discovery returned no websocket URL")
        url = f"{base_url.rstrip('/')}/?v=10&encoding=json"

        tls = ssl.create_default_context(cafile=SSL_CERT_PATH)
        async with websocket_connect(
            url,
            ssl=tls,
            max_size=8 * 1024 * 1024,
            open_timeout=10,
            user_agent_header=DISCORD_USER_AGENT,
        ) as ws:
            self._gateway_ws = ws
            try:
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if hello.get("op") != 10:
                    raise RuntimeError("Discord gateway did not send HELLO")
                interval = float((hello.get("d") or {}).get("heartbeat_interval") or 41250) / 1000
                if interval <= 0:
                    raise RuntimeError("Discord gateway sent an invalid heartbeat interval")

                if can_resume:
                    await self._send_gateway_json(
                        ws,
                        {
                            "op": 6,
                            "d": {
                                "token": self._gateway_token(),
                                "session_id": self._gateway_session_id,
                                "seq": self._gateway_sequence,
                            },
                        },
                    )
                else:
                    await self._send_gateway_json(
                        ws,
                        {
                            "op": 2,
                            "d": {
                                "token": self._gateway_token(),
                                "properties": {
                                    "os": sys.platform,
                                    "browser": "caberos",
                                    "device": "caberos",
                                },
                                "intents": DISCORD_GATEWAY_INTENTS,
                            },
                        },
                    )

                self._gateway_heartbeat_ack = True
                heartbeat = asyncio.create_task(self._gateway_heartbeat_loop(ws, interval))
                try:
                    while not self._gateway_stop_requested:
                        raw = await ws.recv()
                        await self._handle_gateway_frame(json.loads(raw), ws)
                finally:
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
            except ConnectionClosed as exc:
                raise self._gateway_close_error(exc) from exc
            except _GatewayReconnect as exc:
                await self._close_gateway_for_reconnect(ws, exc, resumable=True)
                raise
            except _GatewayInvalidSession as exc:
                await self._close_gateway_for_reconnect(ws, exc, resumable=exc.resumable)
                raise
            except Exception:
                if self._gateway_connection_had_ready and not self._gateway_stop_requested:
                    await self._close_gateway_for_reconnect(
                        ws, RuntimeError("Discord gateway connection failed"), resumable=True
                    )
                raise
            finally:
                if self._gateway_ws is ws:
                    self._gateway_ws = None

    async def _close_gateway_for_reconnect(
        self, ws: Any, reason: BaseException, *, resumable: bool
    ) -> None:
        code = (
            1000
            if self._gateway_stop_requested or not resumable
            else DISCORD_GATEWAY_RECONNECT_CLOSE_CODE
        )
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=str(reason)[:120])

    def _gateway_token(self) -> str:
        return self.bot_token.removeprefix("Bot ")

    async def _send_gateway_json(self, ws: Any, payload: dict[str, Any]) -> None:
        async with self._gateway_send_lock:
            await ws.send(json.dumps(payload))

    async def _send_gateway_heartbeat(self, ws: Any) -> None:
        self._gateway_heartbeat_ack = False
        await self._send_gateway_json(ws, {"op": 1, "d": self._gateway_sequence})

    async def _gateway_heartbeat_loop(self, ws: Any, interval: float) -> None:
        """Send Discord heartbeats and close zombie connections without ACKs."""
        await asyncio.sleep(interval * random.random())
        while not self._gateway_stop_requested:
            if not self._gateway_heartbeat_ack:
                await ws.close(code=1008, reason="heartbeat acknowledgement timeout")
                return
            await self._send_gateway_heartbeat(ws)
            await asyncio.sleep(interval)

    async def _gateway_ingress_loop(self) -> None:
        """Serialize Gateway event admission in socket order."""
        queue = self._gateway_ingress_queue
        if queue is None:
            return
        while True:
            data = await queue.get()
            try:
                await self._process_gateway_message(data)
            finally:
                queue.task_done()

    def _queue_gateway_message(self, data: dict[str, Any]) -> None:
        queue = self._gateway_ingress_queue
        task = self._gateway_ingress_task
        if queue is None or task is None or task.done():
            raise _GatewayReconnect("Discord gateway ingress is not running")
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull as exc:
            raise _GatewayReconnect("Discord gateway ingress backlog is full") from exc

    async def _handle_gateway_frame(self, payload: dict[str, Any], ws: Any) -> None:
        sequence = payload.get("s")
        op = payload.get("op")

        if op == 0:
            event = payload.get("t")
            data = payload.get("d") or {}
            if event == "MESSAGE_CREATE":
                # Keep the pre-admission sequence behind this envelope: if the
                # bounded ingress queue cannot accept it, resume replays it.
                self._queue_gateway_message(data)
                if sequence is not None:
                    self._gateway_sequence = int(sequence)
                return
            if sequence is not None:
                self._gateway_sequence = int(sequence)
            if event == "READY":
                self._gateway_session_id = str(data.get("session_id") or "")
                self._gateway_resume_url = str(data.get("resume_gateway_url") or "")
                user = data.get("user") or {}
                if user.get("id"):
                    self.lifecycle_identity.setdefault("id", str(user.get("id")))
                if user.get("username"):
                    self.lifecycle_identity.setdefault("username", str(user.get("username")))
                self._gateway_connection_had_ready = True
                self._set_lifecycle("ready")
                self._mark_gateway_start_outcome()
            elif event == "RESUMED":
                self._gateway_connection_had_ready = True
                self._set_lifecycle("ready")
                self._mark_gateway_start_outcome()
            return

        if sequence is not None:
            self._gateway_sequence = int(sequence)
        if op == 1:  # server-requested heartbeat
            await self._send_gateway_heartbeat(ws)
        elif op == 7:  # server-requested reconnect; session remains resumable
            raise _GatewayReconnect("Discord requested gateway reconnect")
        elif op == 9:
            raise _GatewayInvalidSession(resumable=bool(payload.get("d")))
        elif op == 11:
            self._gateway_heartbeat_ack = True

    def _gateway_close_error(self, exc: ConnectionClosed) -> RuntimeError:
        received = getattr(exc, "rcvd", None)
        code = getattr(received, "code", None)
        reason = getattr(received, "reason", "") or type(exc).__name__
        if code in DISCORD_FATAL_CLOSE_CODES:
            return DiscordGatewayFatal(DISCORD_FATAL_CLOSE_CODES[code])
        if code in {4001, 4002, 4003, 4005, 4006, 4007, 4009}:
            return _GatewayInvalidSession(resumable=False)
        return RuntimeError(f"Discord gateway closed ({code or 'no close code'}): {reason}")

    async def _process_gateway_message(self, data: dict[str, Any]) -> None:
        """Normalize, authorize and durably admit one real Gateway message."""
        try:
            inbound = await self.receive({"op": 0, "t": "MESSAGE_CREATE", "d": data})
            if inbound is None:
                return

            has_media = bool(inbound.attachments)
            from .decisions import maybe_reply_chat_id

            if not has_media and await maybe_reply_chat_id(
                platform="discord", agent_id=self.agent_id, inbound=inbound
            ):
                return

            allowed = await self.chat_allowed_verified(
                inbound.external_user_id, self.allowed_chat_ids
            )
            if not allowed:
                log.info(
                    "Discord: dropping message from %s — not in allowed chat IDs",
                    inbound.external_user_id,
                )
                return

            if not has_media and inbound.notice is None:
                from .decisions import maybe_handle_decision

                if await maybe_handle_decision(
                    platform="discord", agent_id=self.agent_id, inbound=inbound
                ):
                    return

            if inbound.notice and not inbound.attachments and not inbound.text.strip():
                from .base import OutboundMessage

                await self.deliver(
                    OutboundMessage(
                        session_id="",
                        text=inbound.notice,
                        chat_id=inbound.external_user_id,
                        reply_to_message_id=inbound.message_id,
                        reply_address=inbound.reply_address,
                    )
                )
                return

            from .admission import AdmissionOverload, admit_and_drain, serialize_inbound_payload

            chat_id = inbound.external_user_id
            connection = self.channel_config_id or self.agent_id
            event_identity = inbound.event_id or inbound.message_id
            try:
                await admit_and_drain(
                    platform="discord",
                    channel_config_id=self.channel_config_id,
                    agent_id=self.agent_id,
                    conversation_key=inbound.conversation_key or f"discord:{connection}:{chat_id}",
                    actor_id=inbound.actor_id or "",
                    event_id=event_identity,
                    dedup_key=f"discord:{connection}:{event_identity}",
                    payload=serialize_inbound_payload(inbound, self._secret_values()),
                )
            except AdmissionOverload as exc:
                log.error("Discord: admission refused — %s", self._redact_exception(exc))
                from .base import OutboundMessage

                await self.deliver(
                    OutboundMessage(
                        session_id="",
                        text="I'm overloaded right now — please try again in a little while.",
                        chat_id=chat_id,
                        reply_to_message_id=inbound.message_id,
                        reply_address=inbound.reply_address,
                    )
                )
        except Exception as exc:
            log.error(
                "Discord: failed to process gateway message\n%s",
                self._redact_exception_trace(exc),
            )

    async def chat_allowed_verified(self, chat_id: str, allowed_chat_ids: set[str] | None) -> bool:
        """Exact chat/thread allowance, or verified parent-channel allowance."""
        if allowed_chat_ids is None or chat_id in allowed_chat_ids:
            return True
        if not allowed_chat_ids:
            return False
        try:
            parent_id = await self._verified_thread_parent_id(chat_id)
        except Exception as exc:
            log.warning(
                "Discord: thread access verification failed for %s: %s",
                chat_id,
                self._redact_exception(exc),
            )
            return False
        return bool(parent_id and parent_id in allowed_chat_ids)

    async def _verified_thread_parent_id(self, channel_id: str) -> str:
        """Return the API-verified parent for a thread, never claimed event data."""
        if channel_id in self._thread_parent_cache:
            return self._thread_parent_cache[channel_id]
        data = await self._call_api(f"/channels/{channel_id}")
        try:
            channel_type = int(data.get("type") or 0)
        except (TypeError, ValueError):
            channel_type = 0
        parent_id = str(data.get("parent_id") or "")
        if channel_type not in DISCORD_THREAD_TYPES:
            parent_id = ""
        if len(self._thread_parent_cache) >= 1024:
            self._thread_parent_cache.pop(next(iter(self._thread_parent_cache)))
        self._thread_parent_cache[channel_id] = parent_id
        return parent_id

    def _receive_message_create(self, data: dict[str, Any]) -> InboundMessage | None:
        """Normalize a Discord MESSAGE_CREATE message object.

        Only top-level human messages and user replies are ordinary input.
        Bot/webhook-authored messages, system events and unsupported message
        types are dropped before access checks, downloads or admission.
        """
        if not isinstance(data, dict):
            return None
        author = data.get("author")
        if not isinstance(author, dict):
            return None
        author_id = str(author.get("id") or "")
        if not author_id:
            return None
        own_id = str(self.lifecycle_identity.get("id") or "")
        if author.get("bot") or data.get("webhook_id") or (own_id and author_id == own_id):
            return None
        try:
            message_type = int(data.get("type") or 0)
        except (TypeError, ValueError):
            return None
        if message_type not in (0, 19):  # default or user reply
            return None

        channel_id = str(data.get("channel_id") or "")
        text = str(data.get("content") or "")
        raw_attachments = data.get("attachments") or []
        if not isinstance(raw_attachments, list):
            return None
        attachments = self._stage_attachments(raw_attachments)
        if (not text and not attachments) or not channel_id:
            return None
        event_id = str(data.get("id") or "")
        if not event_id:
            return None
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
                chat_id=channel_id,
                actor_id=author_id or None,
                event_id=event_id,
                reply_to_message_id=event_id,
                conversation_scope=str(data.get("guild_id") or "dm"),
            ),
        )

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

        # Real Gateway dispatches use op/t/d; early fixtures used type/t/d.
        if (raw_payload.get("op") == 0 or raw_payload.get("type") == 0) and raw_payload.get(
            "t"
        ) == "MESSAGE_CREATE":
            return self._receive_message_create(raw_payload.get("d") or {})

        # Direct message payload (from webhook forwarding)
        if raw_payload.get("channel_id") and (
            raw_payload.get("content") or raw_payload.get("attachments")
        ):
            return self._receive_message_create(raw_payload)

        return None

    def _stage_attachments(self, raw: list[dict[str, Any]]) -> list[Attachment]:
        """Stage Discord attachments as deferred remote refs — metadata only.

        Bytes download in materialize_attachments() after the allow-list
        check; the CDN URL is validated against Discord hosts there.
        """
        staged: list[Attachment] = []
        if not isinstance(raw, list):
            return staged
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = item.get("url") or ""
            if not isinstance(url, str) or not url:
                continue
            try:
                declared_size = max(0, int(item.get("size") or 0))
            except (TypeError, ValueError):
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
                        "declared_size": declared_size,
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

    def _reply_reference_id(self, outbound: OutboundMessage) -> str:
        address = outbound.reply_address or {}
        return str(outbound.reply_to_message_id or address.get("reply_to_message_id") or "")

    def _message_payload(
        self,
        *,
        outbound: OutboundMessage,
        content: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        include_reference: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            # Generated output must not accidentally ping @everyone/@here,
            # roles or users. Explicit reply metadata still threads the message.
            "allowed_mentions": {"parse": [], "replied_user": False}
        }
        if content is not None:
            payload["content"] = content
        if attachments is not None:
            payload["attachments"] = attachments
        reference = self._reply_reference_id(outbound)
        if include_reference and reference:
            payload["message_reference"] = {
                "message_id": reference,
                "fail_if_not_exists": False,
            }
        return payload

    @staticmethod
    def _error_part_status(error: Exception) -> tuple[str, bool]:
        definitive = isinstance(error, DiscordAPIError) and error.definitive_rejection
        return ("failed", False) if definitive else ("uncertain", True)

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Send a reply via Discord Bot API: POST /channels/{channel_id}/messages.

        Splits long messages into multiple sends (2000 char limit), preserves
        the source message reference on the first part and suppresses mention
        parsing so generated text cannot mass-ping a guild.
        """
        formatted = self.format_text(outbound.text)
        chunks = self.split_message(formatted) if formatted.strip() else []

        parts: list[dict[str, Any]] = []
        last_message_id = None
        for index, chunk in enumerate(chunks):
            try:
                resp = await self._call_api(
                    f"/channels/{outbound.chat_id}/messages",
                    self._message_payload(
                        outbound=outbound,
                        content=chunk,
                        include_reference=index == 0,
                    ),
                )
                last_message_id = resp.get("id")
                parts.append({"kind": "text", "status": "sent", "message_id": last_message_id})
            except Exception as e:
                status, uncertain = self._error_part_status(e)
                log.error("Discord deliver failed: %s", self._redact_exception(e))
                parts.append({"kind": "text", "status": status, "error": type(e).__name__})
                return {
                    "success": False,
                    "error": self._redact_exception(e),
                    "message_id": last_message_id,
                    "parts": parts,
                    "uncertain": uncertain,
                }

        for index, f in enumerate(outbound.files):
            parts.append(
                await self._deliver_file(
                    outbound.chat_id,
                    f,
                    outbound=outbound,
                    include_reference=not chunks and index == 0,
                )
            )

        ok = all(p.get("status") == "sent" for p in parts) if parts else True
        return {
            "success": ok,
            "error": None if ok else "one or more delivery parts failed",
            "message_id": last_message_id,
            "parts": parts,
        }

    async def _deliver_file(
        self,
        channel_id: str,
        f: OutboundFile,
        *,
        outbound: OutboundMessage,
        include_reference: bool = False,
    ) -> dict[str, Any]:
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
        payload = self._message_payload(
            outbound=outbound,
            attachments=[{"id": 0, "filename": filename}],
            include_reference=include_reference,
        )
        if f.caption:
            payload["content"] = f.caption[:2000]
        try:
            resp = await self._call_api_multipart(
                f"/channels/{channel_id}/messages",
                payload,
                "files[0]",
                filename,
                f.mime_type or "application/octet-stream",
                f.data,
            )
        except Exception as e:
            status, _uncertain = self._error_part_status(e)
            log.error("Discord file send failed (%s): %s", filename, self._redact_exception(e))
            return {
                "kind": "file",
                "file_id": f.id,
                "filename": filename,
                "status": status,
                "error": type(e).__name__,
            }
        return {
            "kind": "file",
            "file_id": f.id,
            "filename": filename,
            "status": "sent",
            "message_id": resp.get("id"),
        }

    @staticmethod
    def _discord_response_error(resp: httpx.Response) -> DiscordAPIError:
        retry_after: float | None = None
        message = resp.text[:240]
        try:
            data = resp.json()
            if isinstance(data, dict):
                message = str(data.get("message") or message)[:240]
                raw_retry = data.get("retry_after")
                if raw_retry is not None:
                    retry_after = float(raw_retry)
        except Exception:
            pass
        if retry_after is None:
            try:
                retry_after = float(resp.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                retry_after = None
        return DiscordAPIError(
            resp.status_code,
            f"Discord API {resp.status_code}: {message}",
            retry_after=retry_after,
        )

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
        url = f"{DISCORD_API_BASE}{path}"
        headers = {"Authorization": self._auth_header, "User-Agent": DISCORD_USER_AGENT}
        async with httpx.AsyncClient(timeout=120, verify=SSL_CERT_PATH) as client:
            for attempt in range(2):
                resp = await client.post(
                    url,
                    data={"payload_json": json.dumps(payload)},
                    files={file_field: (filename, data, mime_type)},
                    headers=headers,
                )
                error = self._discord_response_error(resp) if resp.status_code >= 400 else None
                if (
                    error is not None
                    and resp.status_code == 429
                    and attempt == 0
                    and (error.retry_after or 1) <= 30
                ):
                    await asyncio.sleep(error.retry_after or 1)
                    continue
                if error is not None:
                    raise error
                return resp.json() if resp.status_code != 204 else {}
        raise RuntimeError("Discord multipart request did not produce a response")

    async def _call_api(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a Discord API endpoint, with one explicit 429 retry at most."""
        url = f"{DISCORD_API_BASE}{path}"
        headers = {"Authorization": self._auth_header, "User-Agent": DISCORD_USER_AGENT}
        async with httpx.AsyncClient(timeout=30, verify=SSL_CERT_PATH) as client:
            for attempt in range(2):
                if body is not None:
                    resp = await client.post(url, json=body, headers=headers)
                else:
                    resp = await client.get(url, headers=headers)
                error = self._discord_response_error(resp) if resp.status_code >= 400 else None
                if (
                    error is not None
                    and resp.status_code == 429
                    and attempt == 0
                    and (error.retry_after or 1) <= 30
                ):
                    await asyncio.sleep(error.retry_after or 1)
                    continue
                if error is not None:
                    raise error
                if resp.status_code == 204:
                    return {}
                return resp.json()
        raise RuntimeError("Discord API request did not produce a response")

    def format_text(self, text: str) -> str:
        """Discord supports standard markdown — pass through."""
        return text


# Auto-register on import
register_channel_class("discord", DiscordChannel)
