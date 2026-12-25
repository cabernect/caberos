"""ChannelOutboundFile — durable record of an agent-selected file send (v0.2.8/W6).

Created by the mediated ``channel_send_file`` capability after the source
path, destination and run/session binding are validated. The snapshot bytes
live under ``data/channel-outbound/`` next to the DB — immutable, hash-pinned,
and the only bytes a (re)delivery may ever send. ``status`` tracks the last
per-file delivery outcome: pending | sent | failed | uncertain.
"""

from datetime import UTC, datetime

from sqlalchemy import ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin
from .schedule import UTCDateTime


class ChannelOutboundFile(Base, IdMixin):
    __tablename__ = "channel_outbound_files"
    __table_args__ = (
        Index("ix_channel_outbound_run", "run_id"),
        Index("ix_channel_outbound_occurrence", "schedule_occurrence_id"),
    )

    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), ForeignKey("agents.id"), nullable=False)
    # Destination snapshot at selection time — delivery re-validates it.
    channel: Mapped[str] = mapped_column(String(50), nullable=False)  # platform
    chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    channel_config_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # v0.2.10 D03 bounded reply-address JSON (chat/thread/reference). NULL
    # on legacy or channel-level schedule rows.
    reply_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Set for schedule-occurrence deliveries; NULL for interactive replies.
    schedule_occurrence_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Provenance — the workspace-relative source path the agent selected.
    source_path: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # Snapshot bytes filename under the outbound storage root (= row id).
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), nullable=False
    )
