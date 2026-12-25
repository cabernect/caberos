"""Channel base abstraction (Ticket 08c).

A Channel is a bidirectional adapter between CaberOS and an external messaging
platform (Telegram, Discord, Zalo, ...). It:

  1. Parses inbound webhooks into InboundMessage (already defined in pipeline.py)
  2. Delivers OutboundMessage replies via the platform's API
  3. Optionally sends typing indicators while the agent is running

The dashboard chat is implementation #1 (built directly in chat.py, not via
this ABC — it uses SSE streaming instead of HTTP delivery). Each external
platform is implementation #2, #3, etc.
"""

import asyncio
import contextlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .. import channel_activity
from ..redaction import exception_text, redact_json_with_secrets, redact_with_secrets


@dataclass
class OutputConstraints:
    """Platform-specific output limits."""

    max_length: int | None = None  # None = no hard limit
    supported_formatting: list[str] = field(default_factory=lambda: ["plain"])
    supports_typing_indicator: bool = False


@dataclass
class OutboundFile:
    """One selected file queued for channel delivery (v0.2.8/W6).

    ``data`` is the immutable snapshot captured at selection time — never a
    live workspace path, so a retry cannot silently send changed bytes.
    """

    id: str  # ChannelOutboundFile row id — correlates delivery receipts
    filename: str
    mime_type: str
    data: bytes
    caption: str | None = None


@dataclass
class OutboundMessage:
    """Normalized outbound reply (produced by pipeline, consumed by channels)."""

    session_id: str
    text: str
    chat_id: str  # platform-specific chat/channel ID to deliver to
    reply_to_message_id: str | None = None  # original message ID (for reply threading)
    # v0.2.10/D03 normalized routing metadata. Legacy chat_id/reply_to remain
    # projected from it for current adapters; thread-capable adapters consume
    # the full dict. Never carries credentials.
    reply_address: dict[str, Any] | None = None
    files: list[OutboundFile] = field(default_factory=list)


class Channel(ABC):
    """Base class for external messaging channels.

    Subclasses implement:
      - receive(): parse raw webhook payload → InboundMessage
      - deliver(): send OutboundMessage via platform API
      - send_typing(): (optional) send typing indicator
    """

    platform: str = ""  # "telegram", "discord", "zalo", ...
    constraints: OutputConstraints = OutputConstraints()
    # Verified per-direction media support (v0.2.8/W6). Adapters declare what
    # they actually implement — the support matrix in the W6 spec is the
    # audit record; these flags gate selection and delivery, never assume
    # parity across platforms.
    supports_inbound_media: bool = False
    supports_outbound_files: bool = False

    def __init__(self, bot_token: str, agent_id: str, webhook_secret: str = ""):
        self.bot_token = bot_token
        # Optional secondary credential (Slack app-level token). Assigned by
        # the registry after construction so older adapter constructors stay
        # unchanged; used only for redaction until W4 opens Socket Mode.
        self.app_token = ""
        self.agent_id = agent_id
        self.webhook_secret = webhook_secret
        # ChannelConfig row id — connection identity for admission dedup and
        # lifecycle. Set by the registry at instantiation.
        self.channel_config_id: str | None = None
        # Inbound allow-list: None = anyone may message the agent; a set
        # (possibly empty) = only these chat IDs reach the pipeline. Populated
        # by the registry from ChannelConfig.extra_config["allowed_chat_ids"].
        self.allowed_chat_ids: set[str] | None = None
        # D06 lifecycle. The registry owns the start task; the adapter owns
        # the platform handshake/listener hooks. Identity is public bot or
        # workspace metadata only — never credentials.
        self.lifecycle_state = "disabled"  # disabled | connecting | ready | reconnecting | error
        self.lifecycle_error: str | None = None
        self.lifecycle_transition_at: datetime | None = None
        self.lifecycle_last_ready_at: datetime | None = None
        self.lifecycle_identity: dict[str, Any] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_task: asyncio.Task | None = None

    def _redact_lifecycle_error(self, error: object) -> str:
        # httpx transport failures often wrap useful OS errors in empty
        # exception strings (ReadError/BrokenResourceError). Walk a small
        # cause chain so the operator never sees a blank lifecycle error.
        text = str(error)
        cause = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
        for _ in range(4):
            if text or cause is None:
                break
            text = str(cause)
            cause = getattr(cause, "__cause__", None) or getattr(cause, "__context__", None)
        if not text:
            text = type(error).__name__
        return self._redact_text(text)[:300]

    def _secret_values(self) -> tuple[str, ...]:
        return (self.bot_token, self.app_token, self.webhook_secret)

    def _redact_text(self, text: object) -> str:
        return redact_with_secrets(text, self._secret_values())

    def _redact_exception(self, error: BaseException) -> str:
        return exception_text(error, self._secret_values())

    def _redact_exception_trace(self, error: BaseException) -> str:
        return exception_text(error, self._secret_values(), include_traceback=True)

    def _set_lifecycle(self, state: str, error: object | None = None) -> None:
        now = datetime.now(UTC)
        self.lifecycle_state = state
        self.lifecycle_error = self._redact_lifecycle_error(error) if error else None
        self.lifecycle_transition_at = now
        if state == "ready":
            self.lifecycle_last_ready_at = now
        channel_activity.broadcast_lifecycle(self)

    async def handshake(self) -> dict[str, Any]:
        """Verify the platform identity for this connection.

        Adapters override with the cheapest authenticated identity endpoint
        (getMe, /users/@me, ...). The base implementation is for tests and
        passive adapters that explicitly accept no verification.
        """
        return {}

    async def _stop_listener(self) -> None:
        for name in ("stop_polling", "stop_gateway", "stop_socket"):
            stopper = getattr(self, name, None)
            if stopper is not None:
                await stopper()

    async def start(self, mode: str, ownership_claim=None) -> None:
        """Connect this channel's ingress lifecycle.

        Ready is never object construction: the platform handshake must succeed
        first, then the legacy polling transport is bridged in without rewriting
        it. Webhook mode has no adapter-owned listener task after the handshake.
        Failures are recorded on the instance instead of making registry presence
        mean readiness.
        """
        async with self._lifecycle_lock:
            if self.lifecycle_state in ("connecting", "ready"):
                return
            self._set_lifecycle("connecting")
            try:
                from .modes import valid_mode

                if not valid_mode(self.platform, mode):
                    raise RuntimeError(
                        f"{mode} mode is not supported for {self.platform}; "
                        "edit the connection and choose a supported mode"
                    )
                identity = await asyncio.wait_for(self.handshake(), timeout=10)
                self.lifecycle_identity = redact_json_with_secrets(
                    dict(identity or {}), self._secret_values()
                )
                if ownership_claim is not None:
                    await ownership_claim(self)
                if mode == "polling":
                    starter = getattr(self, "start_polling", None)
                    if starter is None:
                        raise RuntimeError("polling mode is not supported by this channel")
                    await starter()
                elif mode in ("gateway", "socket"):
                    starter = getattr(self, f"start_{mode}", None)
                    if starter is None:
                        raise RuntimeError(f"{mode} mode is not implemented for this channel")
                    await starter()
                elif mode != "webhook":
                    raise RuntimeError(f"unsupported channel mode: {mode}")
                # Streaming listeners may already have reported ready,
                # reconnecting or a fatal error while start was awaited.
                # Legacy webhook/polling startup still gets its ready edge here.
                if self.lifecycle_state == "connecting":
                    self._set_lifecycle("ready")
            except Exception as exc:
                with contextlib.suppress(Exception):
                    await self._stop_listener()
                self._set_lifecycle("error", exc)
                log = logging.getLogger(__name__)
                log.warning(
                    "%s channel for agent %s failed to connect: %s",
                    self.platform,
                    self.agent_id,
                    self.lifecycle_error,
                )

    async def stop(self) -> None:
        """Cancel startup/listener ownership and await its release."""
        task = self._lifecycle_task
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        async with self._lifecycle_lock:
            with contextlib.suppress(Exception):
                await self._stop_listener()
            self._set_lifecycle("disabled")

    def lifecycle_status(self) -> dict[str, Any]:
        """Redacted operator-facing lifecycle projection."""
        task = (
            getattr(self, "_poll_task", None)
            or getattr(self, "_gateway_task", None)
            or getattr(self, "_socket_task", None)
        )
        if self.lifecycle_state == "ready" and task is not None and task.done():
            error: object = "listener stopped unexpectedly"
            if not task.cancelled():
                with contextlib.suppress(Exception):
                    error = task.exception() or error
            self._set_lifecycle("error", error)
        return {
            "state": self.lifecycle_state,
            "ready": self.lifecycle_state == "ready",
            "error": self.lifecycle_error,
            "transition_at": self.lifecycle_transition_at.isoformat()
            if self.lifecycle_transition_at
            else None,
            "last_ready_at": self.lifecycle_last_ready_at.isoformat()
            if self.lifecycle_last_ready_at
            else None,
            "identity": dict(self.lifecycle_identity),
        }

    def listener_owner_key(self) -> str:
        """Stable public identity used to detect duplicate listener owners.

        This is a platform account/workspace id, never a token or secret.
        Empty means the adapter did not expose enough verified identity for
        ownership detection.
        """
        return str(self.lifecycle_identity.get("id") or "")

    def chat_allowed(self, chat_id: str) -> bool:
        """True when this chat may reach the agent under the allow-list."""
        return self.allowed_chat_ids is None or chat_id in self.allowed_chat_ids

    async def chat_allowed_verified(self, chat_id: str, allowed_chat_ids: set[str] | None) -> bool:
        """Access check after platform-specific verification.

        Most platforms only support exact chat IDs. Thread-capable adapters may
        verify immutable parent metadata before treating a thread as covered by
        its parent's allowance.
        """
        return allowed_chat_ids is None or chat_id in allowed_chat_ids

    def _inbound_metadata(
        self,
        *,
        chat_id: str,
        actor_id: str | None = None,
        event_id: str | None = None,
        thread_id: str | None = None,
        reply_to_message_id: str | None = None,
        conversation_scope: str | None = None,
    ) -> dict[str, Any]:
        """Build D03 normalized provenance for one inbound platform event.

        The default conversation key intentionally remains the legacy
        ``platform:connection:chat`` shape — Telegram/Zalo keys must not move
        under existing rows. Adapters for scoped platforms pass
        ``conversation_scope`` (for Discord: guild id or ``dm``); native
        thread ids join only the reply address here. Thread-native platforms
        canonicalize them in their own override when they land (W3/W4).
        """
        connection = self.channel_config_id or self.agent_id
        parts = [self.platform, connection]
        if conversation_scope:
            parts.append(str(conversation_scope))
        parts.append(str(chat_id))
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

    @abstractmethod
    async def receive(self, raw_payload: dict[str, Any]) -> Any:
        """Parse a raw webhook payload into an InboundMessage.

        Returns InboundMessage (from pipeline.py) with channel=self.platform,
        bot_id=self.agent_id, and platform-specific fields mapped.
        """
        ...

    @abstractmethod
    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        """Deliver an OutboundMessage to the platform.

        Returns a dict with at least {"success": bool, "error": str | None}.
        May split long messages into multiple API calls per output_constraints.
        When ``outbound.files`` is non-empty, implementations that support
        file delivery SHOULD also return a ``parts`` list with one entry per
        text/file part: {"kind": "text"|"file", "file_id"?, "filename"?,
        "status": "sent"|"failed"|"uncertain", "message_id"?, "error"?}.
        Implementations without file support must reject non-empty files
        visibly instead of silently dropping them.
        """
        ...

    async def materialize_attachments(self, inbound: Any) -> None:
        """Resolve deferred media downloads after the access check (W6).

        Called by ingress paths once ``chat_allowed`` has passed and before
        the agent run. Adapters that stage ``Attachment.remote`` references
        download bounded bytes into ``Attachment.data`` here; the default is
        a no-op for text-only channels.
        """
        return None

    async def send_typing(self, chat_id: str) -> None:
        """Send a typing indicator to the platform (if supported)."""
        if not self.constraints.supports_typing_indicator:
            return
        # Override in subclass

    def format_text(self, text: str) -> str:
        """Format text for the platform's supported formatting.

        Default: strip markdown to plain text. Subclasses can override
        to convert to platform-specific formats (e.g. Telegram MarkdownV2).
        """
        if "markdown" in self.constraints.supported_formatting:
            return text
        # Strip basic markdown to plain text
        import re

        plain = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        plain = re.sub(r"`(.+?)`", r"\1", plain)
        plain = re.sub(r"\[(.+?)\]\(.+?\)", r"\1", plain)
        return plain

    def split_message(self, text: str) -> list[str]:
        """Split text into chunks that fit the platform's max_length."""
        if self.constraints.max_length is None:
            return [text]
        max_len = self.constraints.max_length
        if len(text) <= max_len:
            return [text]
        chunks: list[str] = []
        remaining = text
        while remaining:
            if len(remaining) <= max_len:
                chunks.append(remaining)
                break
            # Try to split at a newline near the limit
            split_at = remaining.rfind("\n", 0, max_len)
            if split_at < max_len // 2:
                split_at = remaining.rfind(" ", 0, max_len)
            if split_at < 0:
                split_at = max_len
            chunks.append(remaining[:split_at].rstrip())
            remaining = remaining[split_at:].lstrip()
        return chunks
