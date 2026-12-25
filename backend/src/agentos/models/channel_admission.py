"""Channel admission model (v0.2.10 W2/D05).

One durable row per accepted channel event — the record that makes ACKs,
crash recovery, dedup and per-conversation ordering honest. Written BEFORE
a platform acknowledgement wherever the platform retries unsupported input;
the dedup key makes every retried duplicate a no-op.

State machine:
  accepted -> processing -> run_linked -> delivering -> completed | failed | uncertain
  accepted -> processing -> consumed_decision   (deterministic commands)
  accepted -> failed                            (rejection after commit)

``delivering`` is entered immediately before reply dispatch. ``uncertain``
means dispatch may have started but the outcome is unknown — never blindly
auto-resent, operator-visible instead.
"""

from sqlalchemy import Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, TimestampMixin
from .schedule import UTCDateTime


class ChannelAdmission(Base, IdMixin, TimestampMixin):
    __tablename__ = "channel_admissions"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uq_channel_admission_dedup"),
        Index("ix_channel_admission_conversation", "conversation_key", "state"),
        Index("ix_channel_admission_lease", "lease_expires_at"),
        Index("ix_channel_admission_run", "run_id"),
    )

    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    channel_config_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # D03 conversation identity: platform scope + channel/chat + optional
    # thread, canonicalized per adapter. One FIFO lane per key.
    conversation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    event_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # platform:channel_config_id:event_identity — stable across retries and
    # overlapping subscriptions once the adapter canonicalizes it.
    dedup_key: Mapped[str] = mapped_column(String(512), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="accepted")
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_expires_at: Mapped[str | None] = mapped_column(UTCDateTime(), nullable=True)
    # Bounded text + attachment metadata — never media bytes.
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
