"""Agent room persistence for CaberOS v0.2.6 W1.

A room is an operator-facing shared timeline. Members are existing agents;
each addressed assignment gets a durable ``RoomInvocation`` linked to the
normal ``Run`` produced by the existing pipeline.
"""

from sqlalchemy import JSON, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, TimestampMixin


class Room(Base, IdMixin, TimestampMixin):
    __tablename__ = "rooms"

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
    archived_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    avatar_path: Mapped[str | None] = mapped_column(String(512), nullable=True)


class RoomMember(Base, IdMixin):
    __tablename__ = "room_members"
    __table_args__ = (UniqueConstraint("room_id", "agent_id", name="uq_room_member"),)

    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    added_at: Mapped[str] = mapped_column(String(40), nullable=False)


class RoomMessage(Base, IdMixin):
    """Operator note or addressed assignment in a room timeline."""

    __tablename__ = "room_messages"
    __table_args__ = (
        UniqueConstraint("room_id", "client_message_id", name="uq_room_message_client"),
    )

    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), default="user", nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    reply_to_message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("room_messages.id", ondelete="SET NULL"), nullable=True
    )
    retry_of_message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("room_messages.id", ondelete="SET NULL"), nullable=True
    )
    # Structured mention payload: [{"agent_id": "...", "agent_name": "..."}]
    recipients: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    client_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class RoomInvocation(Base, IdMixin):
    """One addressed agent assignment for a room message."""

    __tablename__ = "room_invocations"
    __table_args__ = (UniqueConstraint("room_message_id", "agent_id", name="uq_room_invocation"),)

    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False
    )
    room_message_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("room_messages.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    session_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Operator who addressed this assignment — provenance for auto-shared outputs.
    operator_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    completed_at: Mapped[str | None] = mapped_column(String(40), nullable=True)


class RoomFile(Base, IdMixin):
    """Immutable operator-published bytes; source identifiers survive deletion."""

    __tablename__ = "room_files"

    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_agent_id: Mapped[str | None] = mapped_column(String(36))
    source_agent_name: Mapped[str | None] = mapped_column(String(255))
    source_run_id: Mapped[str | None] = mapped_column(String(36))
    source_path: Mapped[str | None] = mapped_column(String(1024))
    artifact_id: Mapped[str | None] = mapped_column(String(36))
    revision_id: Mapped[str | None] = mapped_column(String(36))
    published_by: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class RoomMessageFile(Base):
    __tablename__ = "room_message_files"

    message_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("room_messages.id", ondelete="CASCADE"), primary_key=True
    )
    file_id: Mapped[str] = mapped_column(String(36), ForeignKey("room_files.id"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
