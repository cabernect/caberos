"""Run and Message models."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin


class Run(Base, IdMixin):
    __tablename__ = "runs"

    session_id: Mapped[str] = mapped_column(String(36), ForeignKey("sessions.id"), nullable=False)
    contact_id: Mapped[str] = mapped_column(String(36), ForeignKey("contacts.id"), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), ForeignKey("agents.id"), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )  # pending, running, awaiting_approval, completed, failed, stopped, interrupted
    trigger: Mapped[str] = mapped_column(
        String(20), default="user_message"
    )  # user_message, heartbeat
    message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)  # dedup key
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_context_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    compacted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    context_breakdown: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    loaded_capabilities: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    # Execution provenance — the workspace root this run actually used
    # (copied from the session pin at start). NULL on legacy rows.
    workspace_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # v0.2.10 D03 inbound channel provenance. NULL for dashboard/legacy rows.
    channel_config_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actor_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    conversation_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reply_address: Mapped[str | None] = mapped_column(Text, nullable=True)  # bounded JSON


class Message(Base, IdMixin):
    __tablename__ = "messages"

    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("runs.id"), nullable=False)
    role: Mapped[str] = mapped_column(
        String(20), nullable=False
    )  # user, assistant, system, tool, heartbeat, thinking, tool_call
    content: Mapped[str] = mapped_column(Text, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # JSON array of attachment metadata (type, mime_type, filename, URL when applicable).
    # Does NOT store base64 data — uploaded bytes live in the workspace and are read
    # through existing tools when the agent requests them.
    attachments: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Sub-agent messages: tagged with subagent_id so the frontend can nest them
    # under the parent's run_subagent tool call. Null for parent-level messages.
    subagent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
