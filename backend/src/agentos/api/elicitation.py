"""Elicitation API — list pending elicitation requests, respond to them.

When the agent calls `agent.ask_user(question)`, the mediator creates an
ElicitationRequest and pauses the run. The user responds via this API,
which sets the asyncio.Event in the elicitation registry, unblocking the run.

v0.2.7 lifecycle rules (syscall/decision_lifecycle.py):
- The DB row is the authority — resolution is a pending-only conditional
  update, so timeout/stop/restart and operator answers can never both win.
- A committed pending row always has a live in-process waiter; responding
  to one without a waiter is a 409 conflict, never a persisted "answer".
- Repeating the identical response returns the stored resolution; a
  different response on a terminal row is an explicit conflict.
"""

import json
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..db import get_db, retry_locked_transaction
from ..models.elicitation import ElicitationRequest
from ..models.operator import Operator
from ..syscall.decision_lifecycle import resolve_elicitation
from ..syscall.elicitation_registry import elicitation_registry

router = APIRouter(prefix="/api/elicitation", tags=["elicitation"])


class ElicitationOption(BaseModel):
    """Structured elicitation option.

    `agent_ask_user` accepts plain strings or {label, description} objects;
    the mediator normalizes every option to this shape before persisting.
    Plain strings may still appear in rows written outside the mediator.
    """

    label: str
    description: str = ""


class ElicitationOut(BaseModel):
    id: str
    run_id: str
    question: str
    options: list[ElicitationOption | str] | None = None
    status: str
    deadline_at: str | None = None
    wait_policy: dict | None = None


class ElicitationResponse(BaseModel):
    response: str


def _out(r: ElicitationRequest) -> ElicitationOut:
    return ElicitationOut(
        id=r.id,
        run_id=r.run_id,
        question=r.question,
        options=json.loads(r.options) if r.options else None,
        status=r.status,
        deadline_at=r.deadline_at.isoformat() if r.deadline_at else None,
        wait_policy=json.loads(r.wait_policy) if r.wait_policy else None,
    )


@router.get("", response_model=list[ElicitationOut])
async def list_pending_elicitation(
    db: AsyncSession = Depends(get_db),
    operator: Operator = Depends(require_operator),
) -> list[ElicitationOut]:
    """List all pending elicitation requests."""
    result = await db.execute(
        select(ElicitationRequest).where(ElicitationRequest.status == "pending")
    )
    rows = result.scalars().all()
    return [_out(r) for r in rows]


@router.post("/{elicitation_id}/respond")
async def respond_to_elicitation(
    elicitation_id: str,
    body: ElicitationResponse,
    db: AsyncSession = Depends(get_db),
    operator: Operator = Depends(require_operator),
) -> dict:
    """Respond to a pending elicitation request. Unblocks the paused run."""
    result = await db.execute(
        select(ElicitationRequest).where(ElicitationRequest.id == elicitation_id)
    )
    elicitation = result.scalar_one_or_none()
    if elicitation is None:
        raise HTTPException(status_code=404, detail="Elicitation request not found")

    if elicitation.status != "pending":
        # Idempotent repeat vs explicit conflict: the same answer returns
        # the stored resolution; anything else names the terminal state.
        if elicitation.status == "answered" and elicitation.response == body.response:
            return {
                "status": "answered",
                "elicitation_id": elicitation_id,
                "already_answered": True,
            }
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Elicitation already {elicitation.status}",
                "status": elicitation.status,
            },
        )

    # A pending row must have a live waiter — the mediator registers before
    # committing, so a missing/unresolved entry means the run is gone and
    # persisting "answered" would lie about delivery.
    pending = elicitation_registry.get(elicitation_id)
    if pending is None or pending.event.is_set():
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Elicitation has no live waiter — the run is no longer waiting",
                "status": "pending",
            },
        )

    async def _persist_response() -> ElicitationRequest | None:
        row = await resolve_elicitation(
            db,
            elicitation_id,
            status="answered",
            response=body.response,
            responded_by=operator.id,
            responded_at=datetime.now(UTC),
        )
        await db.commit()
        return row

    await retry_locked_transaction(
        _persist_response,
        db,
        f"respond_elicitation:{elicitation_id}",
    )

    # The pending-only update may have lost to a timeout/stop that committed
    # first — re-read and report the authoritative state.
    await db.refresh(elicitation)
    if elicitation.status != "answered":
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Elicitation already {elicitation.status}",
                "status": elicitation.status,
            },
        )

    resolved = elicitation_registry.resolve(elicitation_id, body.response, operator.id)

    return {
        "status": "answered",
        "elicitation_id": elicitation_id,
        "waiter": "delivered" if resolved else "missing",
    }
