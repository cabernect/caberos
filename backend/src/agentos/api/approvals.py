"""Approval API — list pending approvals, approve or reject them (Ticket 04).

The operator views pending approvals (inline in the conversation or via a
queue page) and decides. Deciding sets the asyncio.Event in the approval
registry, unblocking the paused run.

v0.2.7 lifecycle rules (syscall/decision_lifecycle.py):
- The DB row is the authority — resolution is a pending-only conditional
  update, so timeout/stop/restart and operator decisions can never both win.
- A committed pending row always has a live in-process waiter; deciding one
  without a waiter is a 409 conflict, never a persisted decision on a dead run.
- Repeating the identical decision returns the stored resolution; a
  different decision on a terminal row is an explicit conflict.
"""

import json
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..db import get_db, retry_locked_transaction
from ..models.approval import ApprovalRequest
from ..models.operator import Operator
from ..models.run import Run
from ..syscall.approval_registry import approval_registry
from ..syscall.decision_lifecycle import resolve_approval

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


class ApprovalOut(BaseModel):
    id: str
    run_id: str
    agent_id: str
    capability_name: str
    args: dict
    status: str
    created_at: str
    decided_by: str | None = None
    decided_at: str | None = None
    deadline_at: str | None = None
    wait_policy: dict | None = None
    gate_reason: str | None = None

    @classmethod
    def from_model(cls, a: ApprovalRequest, agent_id: str) -> "ApprovalOut":
        return cls(
            id=a.id,
            run_id=a.run_id,
            agent_id=agent_id,
            capability_name=a.capability_name,
            args=json.loads(a.args) if a.args else {},
            status=a.status,
            created_at=a.created_at.isoformat() if a.created_at else "",
            decided_by=a.decided_by,
            decided_at=a.decided_at.isoformat() if a.decided_at else None,
            deadline_at=a.deadline_at.isoformat() if a.deadline_at else None,
            wait_policy=json.loads(a.wait_policy) if a.wait_policy else None,
            gate_reason=a.gate_reason,
        )


@router.get("")
async def list_approvals(
    status: str = "pending",
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[ApprovalOut]:
    """List approvals, filtered by status (default: pending)."""
    result = await db.execute(
        select(ApprovalRequest, Run)
        .join(Run, ApprovalRequest.run_id == Run.id)
        .where(ApprovalRequest.status == status)
        .order_by(ApprovalRequest.created_at.desc())
    )
    return [ApprovalOut.from_model(a, run.agent_id) for a, run in result.all()]


@router.get("/{approval_id}")
async def get_approval(
    approval_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> ApprovalOut:
    """Fetch one approval — lets clients reconcile after transport errors
    or decisions made in another tab without guessing the terminal state."""
    result = await db.execute(
        select(ApprovalRequest, Run)
        .join(Run, ApprovalRequest.run_id == Run.id)
        .where(ApprovalRequest.id == approval_id)
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    approval, run = row
    return ApprovalOut.from_model(approval, run.agent_id)


class ApproveRequest(BaseModel):
    remember: bool = False  # if True, auto-approve for this session
    remember_scope: str = "exact"  # "exact", "same_verb", "pattern", or "capability"
    remember_pattern: str | None = None  # wildcard pattern for "pattern" scope (e.g. "cd *")


async def _load_pending(db: AsyncSession, approval_id: str) -> ApprovalRequest:
    result = await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == approval_id))
    approval = result.scalar_one_or_none()
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    return approval


def _conflict_or_idempotent(approval: ApprovalRequest, wanted: str) -> dict | None:
    """Terminal-row semantics: same decision returns stored state, else 409."""
    if approval.status == wanted:
        return {"status": approval.status, "approval_id": approval.id, "already_decided": True}
    raise HTTPException(
        status_code=409,
        detail={
            "message": f"Approval already {approval.status}",
            "status": approval.status,
        },
    )


@router.post("/{approval_id}/approve")
async def approve(
    approval_id: str,
    body: ApproveRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Approve a pending approval. Unblocks the paused run.

    If `remember` is True, subsequent calls in the same session will be
    auto-approved based on `remember_scope`:
      - "exact":      same capability + same args (e.g. `cd abc` only)
      - "same_verb":  same capability + same command verb (e.g. all `cd *`)
      - "pattern":    wildcard pattern match (e.g. `git push *`, `npm test *`)
      - "capability": same capability, any args (e.g. all terminal calls)
    """
    from ..syscall.approval_registry import RememberScope

    try:
        scope = RememberScope(body.remember_scope)
    except ValueError:
        scope = RememberScope.EXACT

    approval = await _load_pending(db, approval_id)
    if approval.status != "pending":
        return _conflict_or_idempotent(approval, "approved")

    # A pending row must have a live waiter — the mediator registers before
    # committing, so a missing/already-resolved entry means the run is gone
    # and persisting "approved" would lie about delivery.
    pending = approval_registry.get(approval_id)
    if pending is None or pending.decision is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Approval has no live waiter — the run is no longer waiting",
                "status": "pending",
            },
        )

    async def _persist() -> ApprovalRequest | None:
        row = await resolve_approval(
            db,
            approval_id,
            status="approved",
            decided_by=operator.id,
            decided_at=datetime.now(UTC),
        )
        await db.commit()
        return row

    await retry_locked_transaction(_persist, db, f"approve:{approval_id}")

    # The pending-only update may have lost to a timeout/stop that committed
    # first — report the authoritative state.
    await db.refresh(approval)
    if approval.status != "approved":
        return _conflict_or_idempotent(approval, "approved")

    # Resolve the asyncio.Event — unblocks the mediator.
    approval_registry.resolve(
        approval_id,
        "approved",
        operator.id,
        remember=body.remember,
        remember_scope=scope,
        remember_pattern=body.remember_pattern,
    )

    return {"status": "approved"}


@router.post("/{approval_id}/reject")
async def reject(
    approval_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Reject a pending approval. The run continues with a denied result."""
    approval = await _load_pending(db, approval_id)
    if approval.status != "pending":
        return _conflict_or_idempotent(approval, "rejected")

    pending = approval_registry.get(approval_id)
    if pending is None or pending.decision is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Approval has no live waiter — the run is no longer waiting",
                "status": "pending",
            },
        )

    async def _persist() -> ApprovalRequest | None:
        row = await resolve_approval(
            db,
            approval_id,
            status="rejected",
            decided_by=operator.id,
            decided_at=datetime.now(UTC),
        )
        await db.commit()
        return row

    await retry_locked_transaction(_persist, db, f"reject:{approval_id}")

    await db.refresh(approval)
    if approval.status != "rejected":
        return _conflict_or_idempotent(approval, "rejected")

    approval_registry.resolve(approval_id, "rejected", operator.id)

    return {"status": "rejected"}
