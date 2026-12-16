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

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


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
        self.agent_id = agent_id
        self.webhook_secret = webhook_secret
        # ChannelConfig row id — connection identity for admission dedup and
        # lifecycle. Set by the registry at instantiation.
        self.channel_config_id: str | None = None
        # Inbound allow-list: None = anyone may message the agent; a set
        # (possibly empty) = only these chat IDs reach the pipeline. Populated
        # by the registry from ChannelConfig.extra_config["allowed_chat_ids"].
        self.allowed_chat_ids: set[str] | None = None

    def chat_allowed(self, chat_id: str) -> bool:
        """True when this chat may reach the agent under the allow-list."""
        return self.allowed_chat_ids is None or chat_id in self.allowed_chat_ids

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
