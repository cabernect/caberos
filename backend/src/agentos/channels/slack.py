"""Slack Socket Mode channel.

Normal messages arrive through Slack's Socket Mode WebSocket (no public
callback URL); replies, typing-free delivery and files use the Slack Web
API. One manually configured workspace per connection; ``(platform,
agent)`` uniqueness is unchanged.

Setup:
  1. Create a Slack app at https://api.slack.com/apps and enable Socket
     Mode (app-level token ``xapp-…`` with ``connections:write``)
  2. Install the app to one workspace; copy the bot token ``xoxb-…``
  3. Bot scopes: ``app_mentions:read``, ``chat:write``, ``im:history``,
     ``channels:history``, ``groups:history``, ``files:read``,
     ``files:write``; event subscriptions: ``app_mention``,
     ``message.channels``, ``message.groups``, ``message.im``
  4. Reinstall the app after any scope/event change
  5. Add the channel in CaberOS with mode=socket and both tokens

Slack API reference: https://docs.slack.dev/apis/
"""

import asyncio
import base64
import contextlib
import json
import logging
import mimetypes
import random
import re
import ssl
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosed

from ..pipeline import Attachment, InboundMessage
from ..ssl_utils import SSL_CERT_PATH
from .base import Channel, OutboundFile, OutboundMessage, OutputConstraints
from .media import (
    MediaError,
    allowed_media_url,
    max_bytes_for,
    sanitize_filename,
    validate_media_sizes,
)
from .registry import register_channel_class

log = logging.getLogger(__name__)

SLACK_API_BASE = "https://slack.com/api"
# Slack serves private files from *.slack.com hosts and may redirect between
# them. Anything outside this suffix is refused before any byte moves — the
# bot token is never forwarded to a foreign host.
SLACK_FILE_HOSTS = ("slack.com",)
SLACK_INGRESS_QUEUE_MAX = 1000
SLACK_ADMITTED_THREADS_MAX = 1024
SLACK_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
SLACK_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
SLACK_HEADER_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)

# Envelope/event types this slice consumes. Everything else is ACKed and
# ignored — unsupported surfaces (group DMs, Slack Connect, slash commands,
# interactive payloads) must not retry-storm the socket.
_SLACK_MESSAGE_SUBTYPES = {None, "file_share", "thread_broadcast"}
_SLACK_CHANNEL_TYPES = {"channel", "group", "im"}

# apps.connections.open / auth-class failures an operator must fix; anything
# else is treated as transient and retried with backoff.
_SLACK_FATAL_API_ERRORS = {
    "invalid_auth",
    "token_revoked",
    "account_inactive",
    "not_allowed_token_type",
    "missing_scope",
}

# Slack can apply a request partially before failing — these outcomes are
# ambiguous (the work may have landed), never safe to mark definitively
# refused. Known ok:false refusals, 4xx and auth errors stay definitive.
_SLACK_AMBIGUOUS_ERRORS = {
    "internal_error",
    "fatal_error",
    "request_timeout",
    "service_unavailable",
    "invalid_response",
    "unknown_error",
}


class SlackAPIError(RuntimeError):
    """Slack Web API failure. ``definitive`` means Slack processed and
    rejected the request (ok:false or 4xx) — safe to mark a part failed
    rather than uncertain."""

    def __init__(
        self,
        method: str,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        definitive: bool = True,
    ):
        super().__init__(f"Slack {method}: {message}")
        self.method = method
        self.status = status
        self.retry_after = retry_after
        self.definitive_rejection = definitive
        self.slack_error = ""


class SlackSocketFatal(RuntimeError):
    pass


class _SocketReconnect(RuntimeError):
    pass


class SlackChannel(Channel):
    """Slack Socket Mode adapter — WebSocket inbound, Web API outbound."""

    platform = "slack"
    constraints = OutputConstraints(
        max_length=4000,
        supported_formatting=["mrkdwn"],
        supports_typing_indicator=False,
    )
    supports_inbound_media = True
    supports_outbound_files = True

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        super().__init__(bot_token, agent_id, webhook_secret)
        self._socket_task: asyncio.Task | None = None
        self._socket_ws: Any | None = None
        self._socket_started_event: asyncio.Event | None = None
        self._socket_stop_requested = False
        self._socket_connection_had_ready = False
        self._socket_send_lock = asyncio.Lock()
        self._socket_ingress_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._socket_ingress_task: asyncio.Task | None = None
        # Threads that already produced an admitted mention/reply. Channel
        # thread continuations are accepted only inside this set so unrelated
        # channel traffic never reaches the agent. Bounded FIFO — a warm
        # cache only; durable admission provenance is the authority on
        # misses, so eviction degrades to a DB lookup, never a drop.
        self._admitted_threads: OrderedDict[tuple[str, str], None] = OrderedDict()
        # Threads proven NOT admitted — bounds repeat DB lookups for busy
        # channels whose threads never mentioned the bot.
        self._unadmitted_threads: OrderedDict[tuple[str, str], None] = OrderedDict()

    async def handshake(self) -> dict[str, Any]:
        body = await self._call_api("auth.test")
        if not body.get("ok"):
            raise RuntimeError(str(body.get("error") or "Slack auth.test failed"))
        return {
            "id": str(body.get("user_id") or body.get("bot_id") or ""),
            "username": body.get("user"),
            "team_id": str(body.get("team_id") or ""),
            "team": body.get("team"),
            "bot_id": str(body.get("bot_id") or ""),
        }

    def listener_owner_key(self) -> str:
        """Workspace+app identity — two configs on the same install collide."""
        identity = self.lifecycle_identity or {}
        team = str(identity.get("team_id") or "")
        bot = str(identity.get("bot_id") or identity.get("id") or "")
        if team and bot:
            return f"{team}:{bot}"
        return str(identity.get("id") or "")

    # --- Socket Mode lifecycle ---

    def _mark_socket_start_outcome(self) -> None:
        event = self._socket_started_event
        if event is not None and not event.is_set():
            event.set()

    async def start_socket(self) -> None:
        """Open the Slack Socket Mode connection and wait for first outcome."""
        if self._socket_task and not self._socket_task.done():
            return
        if not self.app_token:
            raise RuntimeError(
                "Slack socket mode requires the app-level token (xapp-…) with connections:write"
            )
        self._socket_stop_requested = False
        self._socket_started_event = asyncio.Event()
        # Rehydrate thread eligibility before the socket accepts envelopes —
        # a config reload builds a fresh adapter and must not orphan live
        # threads or strand pending decision replies.
        await self._recover_admitted_threads()
        self._socket_ingress_queue = asyncio.Queue(maxsize=SLACK_INGRESS_QUEUE_MAX)
        self._socket_ingress_task = asyncio.create_task(self._socket_ingress_loop())
        self._socket_task = asyncio.create_task(self._socket_loop())
        try:
            await asyncio.wait_for(self._socket_started_event.wait(), timeout=20)
        except Exception:
            self._socket_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._socket_task
            raise

    async def stop_socket(self) -> None:
        """Close the socket and cancel reconnect/ingress ownership."""
        self._socket_stop_requested = True
        ws = self._socket_ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        task = self._socket_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._socket_task = None
        self._socket_ws = None
        queue = self._socket_ingress_queue
        ingress = self._socket_ingress_task
        if queue is not None and ingress is not None and not ingress.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(queue.join(), timeout=2)
            ingress.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ingress
        self._socket_ingress_task = None
        self._socket_ingress_queue = None

    async def _socket_loop(self) -> None:
        """Reconnecting socket loop owned by the channel lifecycle task."""
        backoff = 1.0
        try:
            while not self._socket_stop_requested:
                self._socket_connection_had_ready = False
                connection_started_at = time.monotonic()
                retry_after = None
                try:
                    await self._socket_connect_once()
                    raise RuntimeError("Slack socket connection ended")
                except asyncio.CancelledError:
                    raise
                except SlackSocketFatal as exc:
                    self._set_lifecycle("error", exc)
                    self._mark_socket_start_outcome()
                    return
                except Exception as exc:
                    retry_after = getattr(exc, "retry_after", None)
                    if self._socket_stop_requested:
                        break
                    fatal = isinstance(exc, SlackAPIError) and exc.definitive_rejection
                    if fatal and exc.method == "apps.connections.open":
                        code = exc.slack_error or ""
                        if code in _SLACK_FATAL_API_ERRORS or exc.status in (401, 403):
                            self._set_lifecycle("error", exc)
                            self._mark_socket_start_outcome()
                            return
                    self._set_lifecycle("reconnecting", exc)
                    self._mark_socket_start_outcome()
                    log.warning(
                        "Slack socket reconnecting for agent %s: %s",
                        self.agent_id,
                        self.lifecycle_error,
                    )

                had_ready = self._socket_connection_had_ready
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
            ws = self._socket_ws
            self._socket_ws = None
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()

    async def _socket_connect_once(self) -> None:
        """One apps.connections.open → websocket → envelope session."""
        url = await self._open_socket_url()
        tls = ssl.create_default_context(cafile=SSL_CERT_PATH)
        async with websocket_connect(
            url,
            ssl=tls,
            max_size=8 * 1024 * 1024,
            open_timeout=10,
        ) as ws:
            self._socket_ws = ws
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=10)
                hello = json.loads(raw)
                if hello.get("type") != "hello":
                    raise RuntimeError("Slack socket did not send hello")
                self._socket_connection_had_ready = True
                self._set_lifecycle("ready")
                self._mark_socket_start_outcome()
                while not self._socket_stop_requested:
                    raw = await ws.recv()
                    message = json.loads(raw)
                    mtype = message.get("type")
                    if mtype == "disconnect":
                        raise _SocketReconnect(
                            f"Slack requested disconnect: {message.get('reason') or 'unknown'}"
                        )
                    if mtype in ("hello", "pong"):
                        continue
                    self._queue_socket_envelope(message)
            except ConnectionClosed as exc:
                received = getattr(exc, "rcvd", None)
                code = getattr(received, "code", None) or "no code"
                raise RuntimeError(f"Slack socket closed ({code})") from exc
            except _SocketReconnect:
                raise
            except Exception:
                if self._socket_connection_had_ready and not self._socket_stop_requested:
                    raise _SocketReconnect("Slack socket connection failed")
                raise
            finally:
                if self._socket_ws is ws:
                    self._socket_ws = None

    async def _open_socket_url(self) -> str:
        """Fetch a fresh Socket Mode URL via apps.connections.open.

        The returned URL embeds a single-use ticket — it is never logged and
        is discarded with the connection.
        """
        body = await self._call_api("apps.connections.open", {}, use_app_token=True)
        url = str(body.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme != "wss" or not parsed.hostname or not parsed.query:
            raise RuntimeError("Slack returned an invalid socket URL")
        return url

    def _queue_socket_envelope(self, message: dict[str, Any]) -> None:
        queue = self._socket_ingress_queue
        task = self._socket_ingress_task
        if queue is None or task is None or task.done():
            raise _SocketReconnect("Slack socket ingress is not running")
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            # Unacked envelopes are retried by Slack with backoff — dropping
            # here is the bounded-backpressure answer, never a silent loss.
            log.warning("Slack socket ingress backlog is full — envelope left unacked")

    async def _socket_ingress_loop(self) -> None:
        """Serialize envelope processing in socket order; ACK after admit."""
        queue = self._socket_ingress_queue
        if queue is None:
            return
        while True:
            envelope = await queue.get()
            try:
                await self._process_envelope(envelope)
            finally:
                queue.task_done()

    async def _send_socket_ack(self, envelope_id: str) -> None:
        ws = self._socket_ws
        if not ws or not envelope_id:
            return
        try:
            async with self._socket_send_lock:
                await ws.send(json.dumps({"envelope_id": envelope_id}))
        except Exception as exc:
            log.debug("Slack socket ACK failed: %s", self._redact_exception(exc))

    async def _process_envelope(self, envelope: dict[str, Any]) -> None:
        """Process one Socket Mode envelope, then ACK it.

        Unsupported envelope types are ACKed without work. Supported events
        are normalized, authorized and durably admitted before the ACK —
        Slack retries unacked envelopes, so ACK timing is the durability
        signal, never a delivery claim.
        """
        envelope_id = str(envelope.get("envelope_id") or "")
        try:
            etype = envelope.get("type")
            if etype == "events_api":
                payload = envelope.get("payload") or {}
                event = payload.get("event")
                # is_ext_shared_channel rides on the event_callback wrapper,
                # not inside event — Slack Connect traffic ACKs and drops.
                if (
                    payload.get("type") != "event_callback"
                    or not isinstance(event, dict)
                    or payload.get("is_ext_shared_channel")
                ):
                    await self._send_socket_ack(envelope_id)
                    return
                inbound = await self._receive_event(event, str(payload.get("team_id") or ""))
                if inbound is None:
                    await self._send_socket_ack(envelope_id)
                    return
                await self._handle_inbound(inbound)
            # interactive / slash_commands / unknown types: ACK-only.
            await self._send_socket_ack(envelope_id)
        except Exception as exc:
            # No ACK — Slack retries the envelope; admission dedup makes a
            # redelivery safe while a silent drop would lose the message.
            log.error(
                "Slack: failed to process socket envelope\n%s",
                self._redact_exception_trace(exc),
            )

    async def _handle_inbound(self, inbound: InboundMessage) -> None:
        """Decision interception, access check and durable admission."""
        has_media = bool(inbound.attachments)
        from .decisions import maybe_reply_chat_id

        if not has_media and await maybe_reply_chat_id(
            platform="slack", agent_id=self.agent_id, inbound=inbound
        ):
            return

        allowed = await self.chat_allowed_verified(inbound.external_user_id, self.allowed_chat_ids)
        if not allowed:
            log.info(
                "Slack: dropping message from %s — not in allowed chat IDs",
                inbound.external_user_id,
            )
            return

        if not has_media and inbound.notice is None:
            from .decisions import maybe_handle_decision

            if await maybe_handle_decision(
                platform="slack", agent_id=self.agent_id, inbound=inbound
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
                platform="slack",
                channel_config_id=self.channel_config_id,
                agent_id=self.agent_id,
                conversation_key=inbound.conversation_key or f"slack:{connection}:{chat_id}",
                actor_id=inbound.actor_id or "",
                event_id=event_identity,
                dedup_key=f"slack:{connection}:{event_identity}",
                payload=serialize_inbound_payload(inbound, self._secret_values()),
            )
        except AdmissionOverload as exc:
            log.error("Slack: admission refused — %s", self._redact_exception(exc))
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

    # --- Event normalization ---

    def _own_user_ids(self) -> set[str]:
        identity = self.lifecycle_identity or {}
        return {
            str(identity.get("id") or ""),
            str(identity.get("bot_id") or ""),
        } - {""}

    def _strip_own_mentions(self, text: str) -> str:
        for uid in self._own_user_ids():
            text = re.sub(rf"<@{re.escape(uid)}(?:\|[^>]*)?>\s*", "", text)
        return text.strip()

    def _remember_thread(self, channel_id: str, thread_id: str) -> None:
        key = (channel_id, thread_id)
        self._admitted_threads[key] = None
        self._admitted_threads.move_to_end(key)
        self._unadmitted_threads.pop(key, None)
        while len(self._admitted_threads) > SLACK_ADMITTED_THREADS_MAX:
            self._admitted_threads.popitem(last=False)

    def _mark_thread_unadmitted(self, channel_id: str, thread_id: str) -> None:
        key = (channel_id, thread_id)
        self._unadmitted_threads[key] = None
        self._unadmitted_threads.move_to_end(key)
        while len(self._unadmitted_threads) > SLACK_ADMITTED_THREADS_MAX:
            self._unadmitted_threads.popitem(last=False)

    async def _thread_is_admitted(self, *, channel_id: str, thread_id: str, team_id: str) -> bool:
        """Thread eligibility: warm cache first, durable provenance on miss.

        The bounded cache is a hint, never authoritative — a thread evicted
        by the 1,024 cap or unknown after a reload is re-verified against
        ``channel_admissions`` before its reply is dropped. Negative results
        are cached too so busy channels don't hit the DB per message.
        """
        key = (channel_id, thread_id)
        if key in self._admitted_threads:
            return True
        if key in self._unadmitted_threads:
            return False
        connection = self.channel_config_id or self.agent_id
        conversation_key = ":".join(
            [self.platform, connection, str(team_id or "workspace"), channel_id, thread_id]
        )
        try:
            from sqlalchemy import select

            from ..db import async_session_factory
            from ..models.channel_admission import ChannelAdmission

            async with async_session_factory() as db:
                found = await db.scalar(
                    select(ChannelAdmission.id)
                    .where(
                        ChannelAdmission.platform == self.platform,
                        ChannelAdmission.agent_id == self.agent_id,
                        ChannelAdmission.conversation_key == conversation_key,
                    )
                    .limit(1)
                )
        except Exception:
            log.exception("Slack: durable thread lookup failed for %s/%s", channel_id, thread_id)
            return False
        if found is None:
            self._mark_thread_unadmitted(channel_id, thread_id)
            return False
        self._remember_thread(channel_id, thread_id)
        return True

    async def _recover_admitted_threads(self) -> None:
        """Rehydrate thread eligibility from durable admission provenance.

        ``_admitted_threads`` is only a warm cache — the durable record is
        the ``channel_admissions`` conversation key, whose thread-scoped
        form ends ``…:{chat_id}:{thread_ts}``. DM-scoped keys carry no
        thread segment and are skipped; keys belonging to other connections
        are filtered by prefix. Failures leave the cache empty rather than
        blocking the socket — the cost is dropped thread replies, never
        admitted foreign traffic.
        """
        connection = self.channel_config_id or self.agent_id
        prefix = f"{self.platform}:{connection}:"
        try:
            from sqlalchemy import func, select

            from ..db import async_session_factory
            from ..models.channel_admission import ChannelAdmission

            async with async_session_factory() as db:
                # Oldest activity first: _remember_thread evicts from the
                # front, so the most recently active threads are inserted
                # last and survive the 1,024 cap.
                rows = (
                    await db.execute(
                        select(
                            ChannelAdmission.conversation_key,
                            func.max(ChannelAdmission.created_at),
                        )
                        .where(
                            ChannelAdmission.platform == self.platform,
                            ChannelAdmission.agent_id == self.agent_id,
                            ChannelAdmission.conversation_key.like(f"{prefix}%"),
                        )
                        .group_by(ChannelAdmission.conversation_key)
                        .order_by(func.max(ChannelAdmission.created_at))
                    )
                ).all()
        except Exception:
            log.exception("Slack: admitted-thread recovery failed; starting with an empty cache")
            return
        for key, _last_activity in rows:
            key = str(key)
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix) :].split(":")
            if len(rest) != 3:
                continue
            _team, chat_id, thread_id = rest
            if chat_id and thread_id:
                self._remember_thread(chat_id, thread_id)

    def _channel_type(self, event: dict[str, Any]) -> str:
        declared = str(event.get("channel_type") or "")
        if declared:
            return declared
        channel = str(event.get("channel") or "")
        if channel.startswith("D"):
            return "im"
        if channel.startswith("G"):
            return "group"
        if channel.startswith("C"):
            return "channel"
        return ""

    def _slack_metadata(
        self,
        *,
        chat_id: str,
        actor_id: str | None,
        event_id: str | None,
        team_id: str,
        thread_id: str | None,
        reply_to_message_id: str | None,
        thread_scoped: bool,
    ) -> dict[str, Any]:
        """D03 provenance with Slack thread identity inside the key.

        Channel threads are conversation scopes — a root mention and its
        replies share one session while another root stays isolated. DMs
        stay channel-scoped; ``thread_id`` still routes replies into the
        right DM thread.
        """
        connection = self.channel_config_id or self.agent_id
        parts = [self.platform, connection, str(team_id or "workspace"), str(chat_id)]
        if thread_scoped and thread_id:
            parts.append(str(thread_id))
        reply_address: dict[str, Any] = {"chat_id": str(chat_id)}
        if thread_id:
            reply_address["thread_id"] = str(thread_id)
        if reply_to_message_id:
            reply_address["reply_to_message_id"] = str(reply_to_message_id)
        return {
            "channel_config_id": self.channel_config_id,
            "actor_id": str(actor_id) if actor_id else None,
            "conversation_key": ":".join(parts),
            "event_id": str(event_id) if event_id else None,
            "reply_address": reply_address,
        }

    def _stage_files(self, raw_files: Any) -> tuple[list[Attachment], list[str]]:
        """Stage hosted Slack files as deferred refs; skip the rest visibly."""
        staged: list[Attachment] = []
        skipped: list[str] = []
        if not isinstance(raw_files, list):
            return staged, skipped
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            name = sanitize_filename(item.get("name") or item.get("title"), fallback="file")
            mode = str(item.get("mode") or "hosted")
            url = str(item.get("url_private") or "")
            if mode != "hosted" or not url:
                skipped.append(name)
                continue
            try:
                declared_size = max(0, int(item.get("size") or 0))
            except (TypeError, ValueError):
                declared_size = 0
            mime = str(item.get("mimetype") or "") or mimetypes.guess_type(name)[0] or ""
            mime = mime or "application/octet-stream"
            staged.append(
                Attachment(
                    type="image" if mime.startswith("image/") else "file",
                    mime_type=mime,
                    data="",
                    filename=name,
                    remote={
                        "file_id": str(item.get("id") or ""),
                        "url": url,
                        "declared_size": declared_size,
                    },
                )
            )
        return staged, skipped

    def _inbound_from_event(
        self,
        *,
        event: dict[str, Any],
        text: str,
        channel_id: str,
        thread_id: str | None,
        thread_scoped: bool,
        team_id: str,
        ts: str,
        actor_id: str | None,
        attachments: list[Attachment] | None,
        notice: str | None,
    ) -> InboundMessage:
        return InboundMessage(
            channel=self.platform,
            bot_id=self.agent_id,
            external_user_id=channel_id,
            text=text or "[sent an attachment]",
            message_id=ts,
            session_id=None,
            new_session=False,
            attachments=attachments or None,
            notice=notice,
            **self._slack_metadata(
                chat_id=channel_id,
                actor_id=actor_id,
                event_id=f"{channel_id}:{ts}",
                team_id=team_id,
                thread_id=thread_id,
                reply_to_message_id=ts,
                thread_scoped=thread_scoped,
            ),
        )

    async def _receive_event(self, event: dict[str, Any], team_id: str) -> InboundMessage | None:
        """Normalize one Slack Events API payload into InboundMessage.

        ``app_mention`` admits a channel thread (or DM); ``message`` admits
        only DM traffic and replies inside already-admitted threads. Bot,
        edit/delete/system, group-DM, Slack Connect and unrelated channel
        traffic drop before access checks, downloads or admission.
        """
        if not isinstance(event, dict):
            return None
        # One workspace per connection: Socket Mode delivers events for every
        # workspace where the app is installed, but this adapter's bot token
        # only speaks for the handshake-verified team. Foreign-team events
        # are dropped before any access check or admission.
        expected_team = str((self.lifecycle_identity or {}).get("team_id") or "")
        if expected_team and team_id and team_id != expected_team:
            return None
        # Slack Connect / externally shared traffic is out of scope: shared
        # channels flag the event itself, and an external sender's user_team
        # differs from the delivering team even when the flag is absent.
        # Drop before thread registration, access checks, decisions or
        # admission — channel_type alone cannot identify shared channels.
        if event.get("is_ext_shared_channel"):
            return None
        user_team = str(event.get("user_team") or "")
        home_team = team_id or expected_team
        if user_team and home_team and user_team != home_team:
            return None
        etype = event.get("type")
        channel_id = str(event.get("channel") or "")
        ts = str(event.get("ts") or "")
        if not channel_id or not ts:
            return None
        actor_id = str(event.get("user") or "") or None
        if actor_id and actor_id in self._own_user_ids():
            return None
        if event.get("bot_id") or event.get("subtype") == "bot_message":
            return None

        channel_type = self._channel_type(event)
        if channel_type not in _SLACK_CHANNEL_TYPES:
            return None  # mpim / Slack Connect / unknown — unsupported

        raw_files = event.get("files")
        attachments, skipped = self._stage_files(raw_files)
        notice = None
        if skipped:
            note = "Some Slack files can't be downloaded on this channel — " + ", ".join(
                skipped[:5]
            )
            notice = note

        if etype == "app_mention":
            if event.get("subtype") is not None:
                return None  # edited/bot/system mention variants — not new asks
            text = self._strip_own_mentions(str(event.get("text") or ""))
            is_dm = channel_type == "im"
            thread_id = str(event.get("thread_ts") or ts)
            if not is_dm:
                self._remember_thread(channel_id, thread_id)
            return self._inbound_from_event(
                event=event,
                text=text,
                channel_id=channel_id,
                thread_id=thread_id,
                thread_scoped=not is_dm,
                team_id=team_id,
                ts=ts,
                actor_id=actor_id,
                attachments=attachments,
                notice=notice,
            )

        if etype == "message":
            if event.get("subtype") not in _SLACK_MESSAGE_SUBTYPES:
                return None
            if channel_type == "im":
                thread_id = str(event.get("thread_ts") or "") or None
                return self._inbound_from_event(
                    event=event,
                    text=str(event.get("text") or ""),
                    channel_id=channel_id,
                    thread_id=thread_id,
                    thread_scoped=False,
                    team_id=team_id,
                    ts=ts,
                    actor_id=actor_id,
                    attachments=attachments,
                    notice=notice,
                )
            # Channel traffic: only replies inside an admitted thread. The
            # bounded cache is a hint — misses re-verify durable admission
            # provenance before the reply is ignored.
            thread_id = str(event.get("thread_ts") or "")
            if not thread_id or not await self._thread_is_admitted(
                channel_id=channel_id, thread_id=thread_id, team_id=team_id
            ):
                return None
            return self._inbound_from_event(
                event=event,
                text=str(event.get("text") or ""),
                channel_id=channel_id,
                thread_id=thread_id,
                thread_scoped=True,
                team_id=team_id,
                ts=ts,
                actor_id=actor_id,
                attachments=attachments,
                notice=notice,
            )

        return None

    async def receive(self, raw_payload: dict[str, Any]) -> InboundMessage | None:
        """Parse a Slack event_callback (or bare event) into InboundMessage."""
        if not isinstance(raw_payload, dict):
            return None
        # The shared-channel flag lives on the event_callback wrapper.
        if raw_payload.get("is_ext_shared_channel"):
            return None
        event = raw_payload.get("event")
        if isinstance(event, dict):
            return await self._receive_event(event, str(raw_payload.get("team_id") or ""))
        return await self._receive_event(raw_payload, "")

    async def materialize_attachments(self, inbound: InboundMessage) -> None:
        """Download staged Slack files after access is confirmed."""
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
                data = await self._download_file_bytes(str(remote.get("url") or ""), limit)
                att.data = base64.b64encode(data).decode("ascii")
                att.base64_encoded = True
                att.remote = None
                kept.append(att)
            except MediaError as exc:
                failures.append(f"{att.filename}: {exc}")
            except Exception as exc:
                log.error(
                    "Slack: attachment download failed for %s — %s",
                    att.filename,
                    self._redact_exception(exc),
                )
                failures.append(f"{att.filename}: download failed")
        inbound.attachments = kept
        if failures:
            note = "Some attachments couldn't be downloaded — " + "; ".join(failures)
            inbound.notice = f"{inbound.notice}\n{note}" if inbound.notice else note

    async def _download_file_bytes(self, url: str, limit: int) -> bytes:
        """Bounded Slack file download with per-hop host verification.

        ``url_private`` redirects between Slack hosts; the bot token is sent
        only to allow-listed ``*.slack.com`` hops — a foreign redirect is
        refused before the Authorization header can leak.
        """
        if not allowed_media_url(url, SLACK_FILE_HOSTS):
            raise MediaError("attachment URL is not on an allowed host")
        current = url
        headers = {"Authorization": f"Bearer {self.bot_token}"}
        async with httpx.AsyncClient(timeout=60, verify=SSL_CERT_PATH) as client:
            for _ in range(4):
                async with client.stream("GET", current, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location") or ""
                        target = urljoin(current, location)
                        if not location or not allowed_media_url(target, SLACK_FILE_HOSTS):
                            raise MediaError("file download redirected off Slack")
                        current = target
                        continue
                    if resp.status_code != 200:
                        raise MediaError("file download failed")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes(1024 * 256):
                        total += len(chunk)
                        if total > limit:
                            raise MediaError(
                                f"file exceeds the {limit // (1024 * 1024)} MiB channel limit"
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)
        raise MediaError("file download failed")

    # --- Outbound delivery ---

    def _thread_ts(self, outbound: OutboundMessage) -> str:
        address = outbound.reply_address or {}
        return str(address.get("thread_id") or "")

    def _message_payload(
        self, outbound: OutboundMessage, text: str, *, include_thread: bool = True
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"channel": outbound.chat_id, "text": text}
        thread_ts = self._thread_ts(outbound)
        if include_thread and thread_ts:
            payload["thread_ts"] = thread_ts
        return payload

    @staticmethod
    def _error_part_status(error: Exception) -> tuple[str, bool]:
        definitive = isinstance(error, SlackAPIError) and error.definitive_rejection
        return ("failed", False) if definitive else ("uncertain", True)

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Send a reply via chat.postMessage, threaded when addressed.

        Long text splits at the platform ceiling; every part keeps the
        thread_ts so chunks stay inside the admitted conversation.
        """
        formatted = self.format_text(outbound.text)
        chunks = self.split_message(formatted) if formatted.strip() else []

        parts: list[dict[str, Any]] = []
        last_message_id = None
        for chunk in chunks:
            try:
                resp = await self._call_api(
                    "chat.postMessage", self._message_payload(outbound, chunk)
                )
                last_message_id = resp.get("ts")
                parts.append({"kind": "text", "status": "sent", "message_id": last_message_id})
            except Exception as e:
                status, uncertain = self._error_part_status(e)
                log.error("Slack deliver failed: %s", self._redact_exception(e))
                parts.append({"kind": "text", "status": status, "error": type(e).__name__})
                return {
                    "success": False,
                    "error": self._redact_exception(e),
                    "message_id": last_message_id,
                    "parts": parts,
                    "uncertain": uncertain,
                }

        for f in outbound.files:
            parts.append(await self._deliver_file(outbound, f))

        ok = all(p.get("status") == "sent" for p in parts) if parts else True
        return {
            "success": ok,
            "error": None if ok else "one or more delivery parts failed",
            "message_id": last_message_id,
            "parts": parts,
        }

    async def _deliver_file(self, outbound: OutboundMessage, f: OutboundFile) -> dict[str, Any]:
        """Share one file via the external-upload flow (never files.upload).

        Stages: getUploadURLExternal → byte upload → completeUploadExternal.
        Receipts keep the Slack file id; a completion-stage transport
        ambiguity is uncertain, never silently retried.
        """
        filename = sanitize_filename(f.filename, fallback="file")
        base = {"kind": "file", "file_id": f.id, "filename": filename}
        try:
            stage1 = await self._call_api(
                "files.getUploadURLExternal",
                {"filename": filename, "length": len(f.data)},
                form=True,
            )
        except Exception as e:
            status, _ = self._error_part_status(e)
            log.error("Slack file stage-1 failed (%s): %s", filename, self._redact_exception(e))
            return {**base, "status": status, "error": type(e).__name__}
        upload_url = str(stage1.get("upload_url") or "")
        slack_file_id = str(stage1.get("file_id") or "")
        if not upload_url or not slack_file_id:
            return {**base, "status": "failed", "error": "missing upload URL"}
        try:
            await self._upload_file_bytes(upload_url, f.data, f.mime_type)
        except Exception as e:
            status, _ = self._error_part_status(e)
            log.error("Slack file byte upload failed (%s): %s", filename, self._redact_exception(e))
            return {
                **base,
                "status": status,
                "slack_file_id": slack_file_id,
                "error": type(e).__name__,
            }
        complete: dict[str, Any] = {
            "files": [{"id": slack_file_id, "title": filename}],
            "channel_id": outbound.chat_id,
        }
        thread_ts = self._thread_ts(outbound)
        if thread_ts:
            complete["thread_ts"] = thread_ts
        if f.caption:
            # Same mrkdwn escaping as message text — a raw caption could
            # smuggle <!channel> / <@U…> control syntax into the share.
            complete["initial_comment"] = self.format_text(f.caption)[:4000]
        try:
            resp = await self._call_api("files.completeUploadExternal", complete, form=True)
        except Exception as e:
            log.error("Slack file complete failed (%s): %s", filename, self._redact_exception(e))
            if isinstance(e, SlackAPIError) and e.definitive_rejection:
                # Slack explicitly refused the share — nothing was posted.
                return {
                    **base,
                    "status": "failed",
                    "slack_file_id": slack_file_id,
                    "error": type(e).__name__,
                }
            # Transport ambiguity after upload: the share may have landed.
            return {
                **base,
                "status": "uncertain",
                "slack_file_id": slack_file_id,
                "uncertain": True,
                "error": type(e).__name__,
            }
        return {
            **base,
            "status": "sent",
            "slack_file_id": slack_file_id,
            "message_id": resp.get("ts"),
        }

    async def _upload_file_bytes(self, upload_url: str, data: bytes, mime_type: str) -> None:
        """POST raw bytes to Slack's presigned upload URL.

        The URL comes from ``files.getUploadURLExternal`` and must stay on a
        Slack host — it is a credential-bearing single-use endpoint, never
        forwarded anywhere else and never logged.
        """
        parsed = urlparse(upload_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (host == "slack.com" or host.endswith(".slack.com")):
            raise MediaError("upload URL is not on an allowed host")
        async with httpx.AsyncClient(timeout=120, verify=SSL_CERT_PATH) as client:
            resp = await client.post(
                upload_url,
                content=data,
                headers={"Content-Type": mime_type or "application/octet-stream"},
            )
        if resp.status_code >= 400:
            raise SlackAPIError(
                "files.upload",
                f"byte upload failed: HTTP {resp.status_code}",
                status=resp.status_code,
            )

    async def _call_api(
        self,
        method: str,
        body: dict[str, Any] | None = None,
        *,
        use_app_token: bool = False,
        form: bool = False,
    ) -> dict[str, Any]:
        """Call a Slack Web API method; one explicit 429 retry at most.

        ``form=True`` sends ``application/x-www-form-urlencoded`` — required
        by the ``files.*`` external-upload methods, which reject JSON bodies
        with ``invalid_arguments``. Complex values are JSON-stringified per
        Slack's form-encoding convention.
        """
        token = self.app_token if use_app_token else self.bot_token
        url = f"{SLACK_API_BASE}/{method}"
        headers = {"Authorization": f"Bearer {token}"}
        payload: dict[str, Any] | None = None
        if form:
            payload = {
                key: json.dumps(value) if isinstance(value, (dict, list)) else str(value)
                for key, value in (body or {}).items()
            }
        async with httpx.AsyncClient(timeout=30, verify=SSL_CERT_PATH) as client:
            for attempt in range(2):
                if form:
                    resp = await client.post(url, data=payload, headers=headers)
                else:
                    resp = await client.post(url, json=body or {}, headers=headers)
                retry_after = self._retry_after(resp)
                if resp.status_code == 429 and attempt == 0 and (retry_after or 1) <= 30:
                    await asyncio.sleep(retry_after or 1)
                    continue
                data = self._parse_response(method, resp)
                if resp.status_code >= 500:
                    # 5xx can follow partial application — ambiguous, not refused.
                    raise SlackAPIError(
                        method,
                        f"HTTP {resp.status_code}: {str(data.get('error') or resp.text[:200])}",
                        status=resp.status_code,
                        retry_after=retry_after,
                        definitive=False,
                    )
                if resp.status_code >= 400:
                    raise SlackAPIError(
                        method,
                        f"HTTP {resp.status_code}: {str(data.get('error') or resp.text[:200])}",
                        status=resp.status_code,
                        retry_after=retry_after,
                    )
                if not data.get("ok"):
                    error = str(data.get("error") or "unknown_error")
                    exc = SlackAPIError(
                        method,
                        error,
                        status=resp.status_code,
                        definitive=error not in _SLACK_AMBIGUOUS_ERRORS,
                    )
                    exc.slack_error = error
                    raise exc
                return data
        raise RuntimeError(f"Slack {method} request did not produce a response")

    @staticmethod
    def _retry_after(resp: httpx.Response) -> float | None:
        try:
            return float(resp.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_response(method: str, resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except Exception:
            return {"ok": False, "error": "invalid_response"}
        return data if isinstance(data, dict) else {"ok": False, "error": "invalid_response"}

    def format_text(self, text: str) -> str:
        """Markdown → Slack mrkdwn: escape markup chars, then **bold** → *bold*,
        [text](url) → <url|text>, ATX headers → *bold*."""
        out = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        out = SLACK_HEADER_RE.sub(lambda m: f"*{m.group(1)}*", out)
        out = SLACK_BOLD_RE.sub(r"*\1*", out)
        out = SLACK_LINK_RE.sub(r"<\2|\1>", out)
        return out


# Auto-register on import
register_channel_class("slack", SlackChannel)
