"""Agent creation receipt model (v0.2.10 W1).

One row per executed ``agent_create`` — the durable proof that a reviewed
proposal became an agent, and the dedup key that makes retries safe.
Mirrors the ScheduleMutation pattern: unique (creator, idempotency_key),
payload hash pinned, result snapshot queryable after the fact.
"""

from sqlalchemy import Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, TimestampMixin


class AgentCreation(Base, IdMixin, TimestampMixin):
    __tablename__ = "agent_creations"
    __table_args__ = (
        UniqueConstraint("creator_agent_id", "idempotency_key", name="uq_agent_creation_key"),
        Index("ix_agent_creations_created", "created_agent_id"),
    )

    # The builder agent whose run executed the creation.
    creator_agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # JSON result snapshot — links, version, warnings. The receipt proves
    # creation, never successful model execution.
    result: Mapped[str] = mapped_column(Text, nullable=False)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
