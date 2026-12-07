"""Elicitation request model — when the agent needs user input to continue."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin


class ElicitationRequest(Base, IdMixin):
    """A pending clarifying question from the agent to the user.

    Created when the agent calls `agent.ask_user(question)`.
    The run pauses until the user responds via the API.
    """

    __tablename__ = "elicitation_requests"
    __table_args__ = (Index("ix_elicitation_run_call_sub", "run_id", "call_id", "sub_agent_id"),)

    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("runs.id"), nullable=False)
    # Correlation (W10): the agent_ask_user tool call + sub-agent scope.
    call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sub_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # JSON array of options, or None for free-text
    status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )  # pending, answered, expired, cancelled, interrupted
    response: Mapped[str | None] = mapped_column(Text, nullable=True)  # user's answer
    responded_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Wait-policy snapshot taken when the request was created (v0.2.7):
    # {"action": "expire"|"keep_waiting", "timeout_seconds": int|null,
    #  "source": str}. NULL on legacy rows — never backfilled.
    wait_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
