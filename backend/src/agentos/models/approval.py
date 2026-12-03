"""Approval request model."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin


class ApprovalRequest(Base, IdMixin):
    __tablename__ = "approval_requests"
    __table_args__ = (Index("ix_approval_run_call_sub", "run_id", "call_id", "sub_agent_id"),)

    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("runs.id"), nullable=False)
    # Correlation (W10): tool call that raised the approval + sub-agent scope.
    call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sub_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    capability_name: Mapped[str] = mapped_column(String(255), nullable=False)
    args: Mapped[str] = mapped_column(Text, default="{}")  # JSON
    status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )  # pending, approved, rejected, expired, cancelled, interrupted
    decided_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Wait-policy snapshot taken when the request was created (v0.2.7):
    # {"action": "expire"|"keep_waiting", "timeout_seconds": int|null,
    #  "source": str}. NULL on legacy rows — never backfilled.
    wait_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Which policy path demanded this decision (v0.2.7/W3.7):
    # operator_review, agent_review, delegated_mandatory, channel policy.
    # NULL on legacy rows.
    gate_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
