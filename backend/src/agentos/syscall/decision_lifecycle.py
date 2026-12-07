"""Shared decision-lifecycle rules for approvals and elicitations (v0.2.7 W1).

One place owns the terminal-transition vocabulary and the atomic
pending-only writes so the API endpoints, mediator timeout/Stop paths and
startup reconciliation can never disagree about who won a decision.

DB state is the authority: every transition is a conditional
``UPDATE ... WHERE status = 'pending'`` — the first committed write wins and
later writers see the stored terminal state instead of overwriting it.
Process-local registry events only deliver an accepted result to the waiter;
they never grant authority by themselves.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.approval import ApprovalRequest
from ..models.elicitation import ElicitationRequest

# Terminal vocabularies — additive over the legacy sets. "expired" means the
# wait policy elapsed without an operator answer; it is never a rejection
# and never carries response content.
APPROVAL_TERMINAL = frozenset({"approved", "rejected", "expired", "cancelled", "interrupted"})
ELICITATION_TERMINAL = frozenset({"answered", "expired", "cancelled", "interrupted"})

# decided_by / responded_by attribution for non-operator resolutions.
SYSTEM_TIMEOUT = "system_timeout"
SYSTEM_RESTART = "system_restart"
SYSTEM_STOP = "system_stop"
SYSTEM_TEST = "test"

# Bounded reminders before a decision expires: at most two re-notifications,
# only for waits long enough that a reminder is meaningful. Short timeouts
# (and tests) get none — the initial notification is the only one.
REMINDER_FRACTIONS = (0.5, 0.8)
MIN_REMINDER_TIMEOUT_SECONDS = 120.0


def reminder_offsets(timeout_seconds: float) -> list[float]:
    """Seconds-from-now at which to re-notify, bounded and deterministic."""
    if timeout_seconds < MIN_REMINDER_TIMEOUT_SECONDS:
        return []
    return [timeout_seconds * f for f in REMINDER_FRACTIONS]


def snapshot_wait_policy(timeout_seconds: float | int | None) -> tuple[str, str | None, Any]:
    """Resolve the wait policy for a new decision request.

    Returns ``(wait_policy_json, deadline_iso_or_None)``. ``timeout_seconds``
    is the effective global ``hitl_timeout``: a positive value expires the
    wait, zero/negative is the explicit legacy "wait forever" mapping —
    never silently reinterpreted as a finite default. Long waits carry a
    bounded reminder schedule so an absent operator is re-surfaced, never
    silently timed out.
    """
    timeout = float(timeout_seconds or 0)
    if timeout > 0:
        deadline = datetime.now(UTC) + timedelta(seconds=timeout)
        policy = {
            "action": "expire",
            "timeout_seconds": int(timeout),
            "source": "global",
            "reminder_offsets_seconds": [int(t) for t in reminder_offsets(timeout)],
        }
        return json.dumps(policy), deadline.isoformat()
    policy = {"action": "keep_waiting", "timeout_seconds": None, "source": "global"}
    return json.dumps(policy), None


async def resolve_approval(
    db: AsyncSession,
    approval_id: str,
    *,
    status: str,
    decided_by: str,
    decided_at: datetime | None = None,
) -> ApprovalRequest | None:
    """Atomically transition a pending approval. Returns the updated row.

    ``None`` means the row was missing or already terminal — the caller must
    read the stored state and report it instead of retrying the write.
    """
    if status not in APPROVAL_TERMINAL:
        raise ValueError(f"invalid approval terminal status: {status}")
    stmt = (
        update(ApprovalRequest)
        .where(ApprovalRequest.id == approval_id, ApprovalRequest.status == "pending")
        .values(
            status=status,
            decided_by=decided_by,
            decided_at=decided_at or datetime.now(UTC),
        )
    )
    result = await db.execute(stmt)
    await db.flush()
    if result.rowcount == 0:
        return None
    return await db.get(ApprovalRequest, approval_id)


async def resolve_elicitation(
    db: AsyncSession,
    elicitation_id: str,
    *,
    status: str,
    response: str | None,
    responded_by: str,
    responded_at: datetime | None = None,
) -> ElicitationRequest | None:
    """Atomically transition a pending elicitation. Returns the updated row.

    ``answered`` requires response content semantics owned by the caller
    (an explicit empty answer is still an answer); ``expired``/``cancelled``/
    ``interrupted`` must pass ``response=None``.
    """
    if status not in ELICITATION_TERMINAL:
        raise ValueError(f"invalid elicitation terminal status: {status}")
    if status != "answered" and response is not None:
        raise ValueError(f"elicitation {status} cannot carry a response")
    stmt = (
        update(ElicitationRequest)
        .where(ElicitationRequest.id == elicitation_id, ElicitationRequest.status == "pending")
        .values(
            status=status,
            response=response,
            responded_by=responded_by,
            responded_at=responded_at or datetime.now(UTC),
        )
    )
    result = await db.execute(stmt)
    await db.flush()
    if result.rowcount == 0:
        return None
    return await db.get(ElicitationRequest, elicitation_id)
