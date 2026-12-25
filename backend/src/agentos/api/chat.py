"""Dashboard chat channel API routes (D20, D33).

POST   /api/chat/{agent_id}/message              — send a message (starts a run)
GET    /api/chat/{agent_id}/runs/{run_id}/events  — SSE stream of run events (reconnectable)
GET    /api/chat/{agent_id}/runs/{run_id}         — poll run status
POST   /api/chat/{agent_id}/runs/{run_id}/stop    — stop a run
GET    /api/chat/{agent_id}/sessions             — list sessions
POST   /api/chat/{agent_id}/sessions             — create new session
GET    /api/chat/{agent_id}/sessions/{sid}/messages  — session messages
DELETE /api/chat/{agent_id}/sessions/{sid}       — delete session
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import String, and_, case, cast, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..db import get_db, retry_locked_transaction
from ..models.agent import Agent
from ..models.contact import Contact
from ..models.operator import Operator
from ..models.run import Message, Run
from ..models.session import Session
from ..models.source import RunSource
from ..models.web_source import WebSource
from ..pipeline import Attachment
from ..run_manager import get_run, get_run_status, start_run, stop_run
from ..services.data_lifecycle import delete_runs

router = APIRouter(prefix="/api/chat", tags=["chat"])


def _iso_utc(dt: datetime | None) -> str:
    """Serialize a datetime to ISO 8601 with UTC marker.
    Handles naive datetimes (assumed UTC from SQLite) and aware datetimes.
    """
    if dt is None:
        return ""
    if dt.tzinfo is None:
        # Naive datetime — SQLite stores UTC, so append Z
        return dt.isoformat() + "Z"
    return dt.isoformat()


def _json_object(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


class ModelOverride(BaseModel):
    """Optional model override — user can switch models per-message."""

    provider_id: str
    name: str
    supports_vision: bool | None = None
    thinking_enabled: bool | None = None
    thinking_effort: str | None = None  # "low", "medium", "high", "max", etc.


class AttachmentIn(BaseModel):
    """An attachment sent from the frontend for tool-mediated access."""

    type: str  # "image", "url", "file"
    mime_type: str = ""
    data: str  # base64 for uploads, URL for urls, text content for text files
    filename: str = ""


class SendMessageRequest(BaseModel):
    text: str
    is_test: bool = False
    model_override: ModelOverride | None = None
    session_id: str | None = None  # if provided, use this session; else auto-resume
    new_session: bool = False  # if true, force create a new session (ignore auto-resume)
    attachments: list[AttachmentIn] = []  # attachments exposed through existing tools
    skill: str | None = None  # slash command: /skillname → auto-load skill into context


class MessageOut(BaseModel):
    id: str
    role: str
    content: str
    created_at: str


@router.post("/{agent_id}/message")
async def send_message(
    agent_id: str,
    body: SendMessageRequest,
    operator: Operator = Depends(require_operator),
) -> dict:
    """Send a message to an agent. Starts a run and returns {run_id, session_id}.

    The run executes independently. Connect to GET /runs/{run_id}/events
    to stream the events. The run survives disconnects — reconnect anytime.
    """
    # Quick agent existence + model check (short-lived session)
    from ..agent_service import get_active_config
    from ..db import async_session_factory

    async with async_session_factory() as check_db:
        result = await check_db.execute(select(Agent).where(Agent.id == agent_id))
        agent = result.scalar_one_or_none()
        if agent is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        if not agent.enabled:
            raise HTTPException(status_code=400, detail="Agent is disabled")

        # Pre-check: refuse to start if no model is configured (and not a test run).
        # Skip this check if the user provided a model_override — they're
        # explicitly choosing a model for this message.
        if not body.is_test and not body.model_override:
            config = await get_active_config(check_db, agent_id)
            if config and not config.model.is_configured:
                raise HTTPException(
                    status_code=400,
                    detail="No model configured for this agent. "
                    "Add a provider in Settings → Providers, then assign a model.",
                )

    result = await start_run(
        agent_id=agent_id,
        text=body.text,
        user_id=operator.id,
        is_test=body.is_test,
        model_override=(
            {
                "provider_id": body.model_override.provider_id,
                "name": body.model_override.name,
                "thinking_enabled": body.model_override.thinking_enabled,
                "thinking_effort": body.model_override.thinking_effort,
            }
            if body.model_override
            else None
        ),
        session_id=body.session_id,
        new_session=body.new_session,
        attachments=[
            Attachment(
                type=a.type,
                mime_type=a.mime_type,
                data=a.data,
                filename=a.filename,
            )
            for a in body.attachments
        ],
        skill=body.skill,
    )

    return {"run_id": result["run_id"], "session_id": result["session_id"], "status": "started"}


class CompactRequest(BaseModel):
    session_id: str


@router.post("/{agent_id}/compact")
async def compact_session(
    agent_id: str,
    body: CompactRequest,
    operator: Operator = Depends(require_operator),
) -> dict:
    """Manually trigger context compaction on a session.

    Forces compaction regardless of the token threshold. Useful when the user
    wants to proactively compress context before a long task, or when
    auto-compaction is off.
    """
    from ..agent_service import get_active_config
    from ..db import async_session_factory
    from ..harness.compaction import (
        compact_context,
        count_text_tokens,
        count_tool_tokens,
    )
    from ..harness.context import assemble_system_prompt, assemble_tool_schemas
    from ..models.session import Session
    from ..providers import ProviderRegistry
    from ..services.run_budget import compaction_run_rollup

    async with async_session_factory() as db:
        # Load agent config
        config = await get_active_config(db, agent_id)
        if not config:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Load session
        result = await db.execute(
            select(Session).where(Session.id == body.session_id, Session.agent_id == agent_id)
        )
        session = result.scalar_one_or_none()
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")

        # Load the session's uncovered conversation — deterministic order,
        # coverage-aware, no LIMIT cut, no dummy user message.
        from ..harness.conversation import Conversation

        conversation = await Conversation.load(db, session)

        # Get model info — resolved metadata + frozen rate snapshot ride
        # the same capture as execution calls.
        model_str = "gpt-4o"
        api_key = None
        base_url = None
        extra_params: dict = {}
        resolved_model: dict = {}
        accounting = None
        use_responses = False
        if config.model.is_configured:
            try:
                adapter = await ProviderRegistry(db).for_model(config.model.provider_id)
                info = await adapter.get_model_info(config.model)
                model_str = info["model_str"]
                api_key = info["api_key"]
                base_url = info["base_url"]
                extra_params = info.get("extra_params") or {}
                resolved_model = info.get("resolved_model") or {}
                accounting = info.get("accounting")
                use_responses = bool(info.get("use_responses"))
            except Exception:
                pass

        from ..providers.catalog_policy import resolve_input_budget

        try:
            input_budget = resolve_input_budget(
                resolved_model,
                model_override=config.model.max_context_tokens,
                run_override=config.limits.max_context_tokens,
                output_tokens=config.model.max_tokens,
            )["tokens"]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        # Reserved = fixed system prompt + initially permitted schemas +
        # resolved assigned skill menu — the same fixed budget the live
        # path counts on its first dispatch.
        from ..capabilities.catalog import CapabilityRunCatalog
        from ..skills.resolution import resolve_effective_skills

        resolved_skills = await resolve_effective_skills(db, agent_id)
        capability_catalog = CapabilityRunCatalog(agent_config=config, db=db)
        tool_schemas = assemble_tool_schemas(
            config, capability_names=capability_catalog.model_capability_names()
        )
        # Maintenance accounting uses the last admitted run's notebook,
        # rendered separately from configured identity, without refreshing
        # a snapshot that may still belong to an active run.
        from ..memory.core import CoreConflict, load_or_pin_core

        try:

            async def _pin_core() -> Any:
                # Re-read inside the retried op: a lock rollback expires ORM
                # state, and load_or_pin_core reads session/config attributes.
                await db.refresh(session)
                c = await get_active_config(db, agent_id)
                snapshot = await load_or_pin_core(db, c, session)
                await db.commit()
                return snapshot

            pinned_core = await retry_locked_transaction(_pin_core, db, "pin core")
        except CoreConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        system_prompt = assemble_system_prompt(
            config, "", resolved_skills=resolved_skills, core_snapshot=pinned_core
        )
        reserved_tokens = count_text_tokens(system_prompt, model_str) + count_tool_tokens(
            tool_schemas, model_str
        )

        # Manual /compact is real work with real tokens — record an honest
        # Run row so the summary call shows up in traces instead of
        # floating run-less in the ledger.
        async def _open_compact_run() -> str:
            await db.refresh(session)
            run = Run(
                session_id=session.id,
                agent_id=agent_id,
                contact_id=session.contact_id,
                status="running",
                trigger="compaction",
            )
            db.add(run)
            await db.flush()
            # Commit BEFORE the summary call — an uncommitted flush holds
            # SQLite's single-writer lock across the whole LLM request and
            # starves the capture/ledger writers (separate sessions), silently
            # dropping the compaction's observability rows.
            await db.commit()
            return run.id

        compact_run_id = await retry_locked_transaction(_open_compact_run, db, "compact run row")

        # Run compaction (force=True) against uncovered originals; the
        # summary already renders inside the result exactly once.
        try:
            compaction_result = await compact_context(
                messages=list(conversation.messages),
                source_ids=list(conversation.source_ids),
                agent_config=config,
                model_str=model_str,
                previous_summary=session.conversation_summary,
                api_key=api_key,
                base_url=base_url,
                extra_params=extra_params,
                force=True,
                use_responses=use_responses,
                input_budget=input_budget,
                resolved_model=resolved_model,
                accounting=accounting,
                reserved_tokens=reserved_tokens,
                session_id=body.session_id,
                run_id=compact_run_id,
            )
        except Exception:

            async def _fail_compact_run() -> None:
                run = await db.get(Run, compact_run_id, populate_existing=True)
                if run is not None:
                    run.status = "failed"
                    run.completed_at = datetime.now(UTC)
                    # Even a failed compaction burned real tokens (e.g. a
                    # reasoning model exhausting its budget on thinking) —
                    # the trace must show them, not zeros.
                    ti, to, cost = await compaction_run_rollup(db, compact_run_id)
                    run.tokens_in, run.tokens_out, run.cost = ti, to, cost
                    await db.commit()

            await retry_locked_transaction(_fail_compact_run, db, "compact run fail")
            raise

        async def _complete_compact_run() -> None:
            run = await db.get(Run, compact_run_id, populate_existing=True)
            if run is not None:
                run.status = "completed"
                run.completed_at = datetime.now(UTC)
                ti, to, cost = await compaction_run_rollup(db, compact_run_id)
                run.tokens_in, run.tokens_out, run.cost = ti, to, cost
                await db.commit()

        await retry_locked_transaction(_complete_compact_run, db, "compact run complete")

        # Persist summary + coverage + version in one conditional write —
        # only after a valid compaction, even when the text is unchanged
        # (newly covered IDs still need storing). A CAS loss is a conflict.
        if compaction_result.compacted:
            _head_ids = {
                sid
                for group in conversation.source_ids[: compaction_result.head_count]
                for sid in (group or set())
            }
            _tail_ids = {
                sid
                for group in conversation.source_ids[
                    len(conversation.source_ids) - compaction_result.tail_count :
                ]
                for sid in (group or set())
            }
            stored = await conversation.store_summary(
                db,
                compaction_result.summary,
                conversation.covered_ids | compaction_result.covered_ids,
                retained_head_ids=_head_ids,
                retained_tail_ids=_tail_ids,
            )
            if not stored:
                raise HTTPException(
                    status_code=409,
                    detail="Conversation was compacted concurrently; retry",
                )

        # Post-compact breakdown so the UI meter doesn't keep showing the
        # pre-compact split — compacted_tokens already includes reserved.
        system_tokens = count_text_tokens(system_prompt, model_str)
        tool_tokens = count_tool_tokens(tool_schemas, model_str)
        return {
            "compacted": compaction_result.compacted,
            "original_tokens": compaction_result.original_tokens,
            "compacted_tokens": compaction_result.compacted_tokens,
            "max_context_tokens": input_budget,
            "head_count": compaction_result.head_count,
            "middle_count": compaction_result.middle_count,
            "tail_count": compaction_result.tail_count,
            "summary": compaction_result.summary,
            "error": compaction_result.error,
            "context_breakdown": {
                "system_prompt": system_tokens,
                "conversation": max(
                    0, compaction_result.compacted_tokens - system_tokens - tool_tokens
                ),
                "tools": tool_tokens,
            },
        }


@router.get("/{agent_id}/runs/{run_id}/events")
async def stream_run_events(
    agent_id: str,
    run_id: str,
    request: Request,
    operator: Operator = Depends(require_operator),
) -> StreamingResponse:
    """SSE stream of run events. Reconnectable — uses Last-Event-ID to resume.

    The run executes independently of this connection. If the client disconnects,
    the run keeps going. Reconnect with Last-Event-ID header to get missed events.
    """
    ctx = get_run(run_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="Run not found or already completed")

    # Parse Last-Event-ID header for reconnect (client sends the last seq they received)
    last_event_id = request.headers.get("Last-Event-ID", "0")
    try:
        after_seq = int(last_event_id)
    except ValueError:
        after_seq = 0

    async def event_stream() -> Any:
        seq = after_seq
        # First, replay any buffered events the client missed
        for ev_seq, event_type, payload in ctx.events:
            if ev_seq > seq:
                data = json.dumps(payload)
                yield f"id: {ev_seq}\nevent: {event_type}\ndata: {data}\n\n"
                seq = ev_seq

        # If the run is already done, we're done too
        if ctx.task.done() or ctx.status in ("completed", "failed", "stopped"):
            return

        # Stream live events
        while True:
            if await request.is_disconnected():
                break
            if ctx.task.done() and seq >= ctx._seq:
                break

            new_seq = await ctx.wait_for_event(seq, timeout=1.0)
            if new_seq is not None:
                # Yield all events up to new_seq
                for ev_seq, event_type, payload in ctx.events:
                    if ev_seq > seq and ev_seq <= new_seq:
                        data = json.dumps(payload)
                        yield f"id: {ev_seq}\nevent: {event_type}\ndata: {data}\n\n"
                seq = new_seq
            else:
                # No new event — send a keepalive comment so the proxy/browser
                # doesn't close the connection due to inactivity
                yield ": keepalive\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{agent_id}/runs/{run_id}")
async def get_run_status_endpoint(
    agent_id: str,
    run_id: str,
    operator: Operator = Depends(require_operator),
) -> dict:
    """Poll the status of a run. Works even when detached from SSE."""
    status = await get_run_status(run_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return status


@router.post("/{agent_id}/runs/{run_id}/stop")
async def stop_run_endpoint(
    agent_id: str,
    run_id: str,
    operator: Operator = Depends(require_operator),
) -> dict:
    """Stop a running run."""
    stopped = await stop_run(run_id)
    if not stopped:
        raise HTTPException(status_code=400, detail="Run not running or already finished")
    return {"status": "stopped"}


@router.get("/{agent_id}/history")
async def get_history(
    agent_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
    limit: int = 50,
) -> list[dict]:
    """Get conversation history for an agent (messages from all runs)."""
    result = await db.execute(
        select(Message, Run)
        .join(Run, Message.run_id == Run.id)
        .where(Run.trigger != "reflection")
        .where(Run.agent_id == agent_id)
        .order_by(Message.created_at.desc())
        .limit(limit)
    )
    rows = result.all()
    rows.reverse()  # chronological order
    return [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "created_at": _iso_utc(msg.created_at),
            "run_id": msg.run_id,
            "trigger": run.trigger,
        }
        for msg, run in rows
    ]


# --- Session CRUD ---


class CreateSessionRequest(BaseModel):
    title: str | None = None


@router.get("/{agent_id}/sessions")
async def list_sessions(
    agent_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List all sessions for an agent, most recent first."""
    # Get session info + message count
    result = await db.execute(
        select(
            Session,
            func.count(Message.id).label("msg_count"),
        )
        .outerjoin(Run, and_(Run.session_id == Session.id, Run.trigger != "reflection"))
        .outerjoin(Message, Message.run_id == Run.id)
        .where(Session.agent_id == agent_id)
        .group_by(Session.id)
        .order_by(Session.last_activity_at.desc())
    )
    rows = result.all()
    from ..memory.episodic import closing_session_ids

    closing = closing_session_ids()
    # Sessions are contact-scoped: schedule/heartbeat/system contacts can't
    # be continued from the dashboard — expose that so the UI can render
    # them read-only instead of silently rerouting the send.
    contact_ids = {sess.contact_id for sess, _ in rows}
    contact_channels = (
        dict(
            (
                await db.execute(
                    select(Contact.id, Contact.channel).where(Contact.id.in_(contact_ids))
                )
            ).all()
        )
        if contact_ids
        else {}
    )
    sessions = []
    for sess, msg_count in rows:
        active_result = await db.execute(
            select(Run)
            .where(
                Run.session_id == sess.id,
                Run.trigger != "reflection",
                Run.status.in_(("pending", "running", "awaiting_approval")),
            )
            # A queued pending row must not hide the run currently executing
            # (or waiting on a decision). FIFO lanes also make the oldest
            # active row the live one when legacy rows overlap.
            .order_by(
                case((Run.status == "pending", 1), else_=0),
                Run.started_at.asc(),
            )
            .limit(1)
        )
        active_run = active_result.scalar_one_or_none()
        sessions.append(
            {
                "id": sess.id,
                "title": sess.title or "New conversation",
                "status": sess.status,
                "started_at": _iso_utc(sess.started_at),
                "last_activity_at": _iso_utc(sess.last_activity_at),
                "message_count": msg_count,
                "channel": sess.channel,
                "external_user_id": sess.external_user_id,
                "read_only": contact_channels.get(sess.contact_id) != "dashboard_chat",
                "active_run_id": active_run.id if active_run else None,
                "active_run_status": active_run.status if active_run else None,
                "workspace_path": sess.workspace_path,
                "learning": sess.id in closing,
                # Close-time learning receipt — what the session summary
                # recorded. NULL on open/legacy sessions (v0.2.8).
                "summary": sess.summary,
            }
        )
    return sessions


@router.get("/{agent_id}/sessions/{session_id}/learning")
async def get_session_learning(
    agent_id: str,
    session_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Session-learning projection (v0.2.8/W3, contract D05).

    What THIS session's close recorded — summary, persisted outcome receipt,
    and the durable entries its user messages are cited by — never "all
    memory the agent currently sees". Attribution uses explicit
    source-message evidence; an entry cited by several sessions appears in
    each of their projections with its full ``cited_session_ids``.

    ``learning_state`` vocabulary: ``pending_close`` (open — learning runs at
    close), ``still_learning`` (close in flight), ``completed``,
    ``no_changes`` (learning ran, persisted nothing), ``failed`` (last close
    attempt errored — session stays open for retry), ``not_recorded``
    (closed before receipts existed).
    """
    import json as _j

    from ..memory.episodic import TERMINAL_RUN_STATUSES, closing_session_ids
    from ..models.memory import MemoryEntry
    from ..models.model_call import ModelCall

    session = await db.scalar(
        select(Session).where(Session.id == session_id, Session.agent_id == agent_id)
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    receipt = None
    if session.learning_receipt:
        try:
            receipt = _j.loads(session.learning_receipt)
        except (TypeError, ValueError):
            receipt = None

    # A failed close leaves the session open for retry — the failed receipt
    # is the honest signal and must win over the generic "pending close".
    if receipt and receipt.get("status") == "failed":
        state = "failed"
    elif not session.closed:
        state = "still_learning" if session_id in closing_session_ids() else "pending_close"
    elif session.summary is None:
        state = "not_recorded"
    elif (
        receipt
        and receipt.get("status") == "completed"
        and not receipt.get("saved")
        and not receipt.get("core_updated")
    ):
        state = "no_changes"
    else:
        state = "completed"

    # Contributed entries: durable entries whose source_refs cite this
    # session's user messages. Cites only ever reference user messages
    # (enforced at extraction), so the citation set is user-role messages on
    # terminal non-test non-reflection runs — the same evidence the learner
    # saw.
    user_msg_ids = set(
        await db.scalars(
            select(Message.id)
            .join(Run, Message.run_id == Run.id)
            .where(
                Run.session_id == session.id,
                Run.agent_id == agent_id,
                Run.contact_id == session.contact_id,
                Run.is_test.is_(False),
                Run.trigger != "reflection",
                Run.status.in_(TERMINAL_RUN_STATUSES),
                Message.subagent_id.is_(None),
                Message.role == "user",
            )
        )
    )
    contributions: list[dict] = []
    if user_msg_ids:
        entries = list(
            (
                await db.execute(
                    select(MemoryEntry)
                    .where(
                        MemoryEntry.agent_id == agent_id,
                        MemoryEntry.contact_id == session.contact_id,
                    )
                    .order_by(MemoryEntry.created_at.desc(), MemoryEntry.id)
                    .limit(500)
                )
            )
            .scalars()
            .all()
        )
        contributing = []
        for e in entries:
            refs = [r for r in _j.loads(e.source_refs or "[]") if isinstance(r, str)]
            if user_msg_ids.intersection(refs):
                contributing.append((e, refs))
            if len(contributing) >= 100:
                break
        # Resolve every cited message → session in one query so each
        # contribution shows ALL sessions it belongs to, not just this one.
        all_cited: set[str] = set()
        for _, refs in contributing:
            all_cited.update(refs)
        msg_to_session: dict[str, str] = {}
        if all_cited:
            msg_to_session = {
                mid: sid
                for mid, sid in (
                    await db.execute(
                        select(Message.id, Run.session_id)
                        .join(Run, Message.run_id == Run.id)
                        .where(Message.id.in_(all_cited))
                    )
                ).all()
            }
        for e, refs in contributing:
            contributions.append(
                {
                    "id": e.id,
                    "key": e.key,
                    "value": e.value[:500],
                    "value_truncated": len(e.value) > 500,
                    "tags": _j.loads(e.tags or "[]"),
                    "revoked_at": str(e.revoked_at) if e.revoked_at else None,
                    "revision": e.revision,
                    "corrected_at": str(e.corrected_at) if e.corrected_at else None,
                    "cited_session_ids": sorted(
                        {msg_to_session[r] for r in refs if r in msg_to_session}
                    )[:20],
                }
            )

    # Bounded close-retry policy (W5.8): attempts, next eligible retry,
    # exhaustion, and the redacted last failure — surfaced so the operator
    # can see WHY a failed close isn't retrying yet.
    close_retry = None
    if session.close_retry_state:
        try:
            retry_parsed = _j.loads(session.close_retry_state)
        except (TypeError, ValueError):
            retry_parsed = None
        if isinstance(retry_parsed, dict):
            close_retry = {
                "attempts": retry_parsed.get("attempts"),
                "next_retry_at": retry_parsed.get("next_retry_at"),
                "exhausted": bool(retry_parsed.get("exhausted")),
                "last_error": retry_parsed.get("last_error"),
            }

    # Learning receipts — the model calls the close itself made, for
    # trace drill-down (never reconstructed from timestamps).
    receipt_rows = list(
        (
            await db.execute(
                select(ModelCall)
                .where(
                    ModelCall.session_id == session.id,
                    ModelCall.agent_id == agent_id,
                )
                .order_by(ModelCall.created_at.desc(), ModelCall.id)
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    receipts = [
        {
            "id": c.id,
            "run_id": c.run_id,
            "purpose": c.purpose,
            "operation": (c.detail or {}).get("operation"),
            "status": c.status,
            "error": c.error,
            "latency_ms": c.latency_ms,
            "created_at": _iso_utc(c.created_at),
        }
        for c in receipt_rows
        if c.purpose == "session_summary" or (c.detail or {}).get("operation") == "memory_extract"
    ][:10]

    return {
        "session_id": session.id,
        "agent_id": agent_id,
        "closed": session.closed,
        "learning_state": state,
        "summary": session.summary,
        "receipt": receipt,
        "close_retry": close_retry,
        "contributions": contributions,
        "contributions_truncated": len(contributions) >= 100,
        "receipts": receipts,
    }


@router.post("/{agent_id}/sessions/{session_id}/retry-close")
async def retry_session_close(
    agent_id: str,
    session_id: str,
    operator: Operator = Depends(require_operator),
) -> dict:
    """Operator retry for a failed or exhausted session close (W5.8).

    Re-arms the persisted backoff policy (``force``) and runs one close
    attempt on its own DB session — the active-run and CAS guards inside
    ``close_session`` still apply, so this can never close under live work.
    """
    from ..agent_service import get_active_config
    from ..db import async_session_factory
    from ..memory.episodic import close_session, spawn_close_task

    async with async_session_factory() as db:
        session = await db.get(Session, session_id)
        if session is None or session.agent_id != agent_id:
            raise HTTPException(status_code=404, detail="Session not found")
        if session.closed:
            raise HTTPException(status_code=409, detail="Session already closed")

        # Only retry closes that were actually warranted: a persisted
        # failed/exhausted attempt, or a session already past the agent's
        # idle timeout (the sweeper would close it anyway). An active
        # conversation is never close-eligible through this endpoint.
        agent_config = await get_active_config(db, agent_id)
        idle_min = (
            agent_config.limits.session_idle_timeout_min if agent_config is not None else None
        )
        idle_eligible = False
        last_activity = session.last_activity_at
        if last_activity is not None and idle_min is not None:
            if last_activity.tzinfo is None:
                last_activity = last_activity.replace(tzinfo=UTC)
            idle_eligible = (datetime.now(UTC) - last_activity).total_seconds() >= idle_min * 60
        if not session.close_retry_state and not idle_eligible:
            raise HTTPException(
                status_code=409,
                detail="Session is not close-eligible",
            )

        async def _attempt() -> None:
            async with async_session_factory() as owned:
                sess = await owned.get(Session, session_id)
                agent_config = await get_active_config(owned, agent_id)
                if sess is None or sess.closed or agent_config is None:
                    return
                await close_session(owned, agent_config, sess, sess.contact_id, force=True)

        spawn_close_task(_attempt())
    return {"status": "retry_scheduled"}


@router.get("/{agent_id}/session-activity/stream")
async def session_activity_stream(
    agent_id: str,
    operator: Operator = Depends(require_operator),
) -> StreamingResponse:
    """Transient session-activity frames for this agent (close-time learning).

    UI state only — nothing persisted, dropped frames are safe because the
    sessions list carries an authoritative `learning` flag on next fetch.
    """
    from .. import session_activity

    queue = session_activity.subscribe()

    async def gen():
        try:
            yield f"data: {json.dumps({'type': 'hello'})}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=25.0)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if payload.get("agent_id") != agent_id:
                    continue
                yield f"data: {json.dumps(payload)}\n\n"
        finally:
            session_activity.unsubscribe(queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{agent_id}/sessions")
async def create_session(
    agent_id: str,
    body: CreateSessionRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a new session for an agent."""
    # Verify agent exists
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Resolve or create the operator's contact, then the session — one
    # lock-retried transaction so a SQLITE_BUSY can't strand a contact
    # without its session (or vice versa).
    async def _create() -> dict:
        result = await db.execute(
            select(Contact).where(
                Contact.channel == "dashboard_chat",
                Contact.bot_id == agent_id,
                Contact.external_user_id == operator.id,
            )
        )
        contact = result.scalar_one_or_none()
        if contact is None:
            contact = Contact(
                id=str(uuid.uuid4()),
                channel="dashboard_chat",
                bot_id=agent_id,
                external_user_id=operator.id,
                display_name=operator.id,
            )
            db.add(contact)
            await db.flush()

        # Pin the agent's current default workspace — a later default change
        # must not re-anchor conversations that started elsewhere.
        from ..agent_service import get_active_config
        from ..sandbox.workspace import WorkspaceManager

        cfg = await get_active_config(db, agent_id)
        session = Session(
            id=str(uuid.uuid4()),
            contact_id=contact.id,
            agent_id=agent_id,
            status="active",
            title=body.title,
            workspace_path=str(
                WorkspaceManager().resolve_agent_root(agent_id, cfg.workspace if cfg else "")
            ),
        )
        db.add(session)
        await db.commit()
        return {
            "id": session.id,
            "title": session.title or "New conversation",
            "status": session.status,
            "workspace_path": session.workspace_path,
        }

    return await retry_locked_transaction(_create, db, "create session")


def _source_response(source: RunSource) -> dict:
    return {
        "id": source.id,
        "source_type": "knowledge",
        "chunk_id": source.chunk_id,
        "document_id": source.document_id,
        "source_path": source.source_path,
        "storage_path": source.storage_path,
        "heading_path": json.loads(source.heading_path) if source.heading_path else [],
        "page_number": source.page_number,
        "sheet_name": source.sheet_name,
        "source_location": source.source_location,
        "excerpt": source.excerpt,
        "rank": source.rank,
    }


def _web_source_response(source: WebSource) -> dict:
    return {
        "id": source.id,
        "source_type": "web",
        "chunk_id": None,
        "document_id": None,
        "source_path": source.url,
        "storage_path": source.url,
        "title": source.title,
        "heading_path": [],
        "page_number": None,
        "sheet_name": None,
        "source_location": None,
        "excerpt": source.excerpt,
        "rank": source.rank,
    }


@router.get("/{agent_id}/sessions/{session_id}/messages")
async def get_session_messages(
    agent_id: str,
    session_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
    limit: int = 100,
    before_id: str | None = None,
) -> dict:
    """Get the latest ``limit`` messages for a session, chronologically.

    Pass ``before_id`` — the oldest loaded message id — to page upward through
    history; ``has_more`` reports whether older rows remain.
    """
    # DESC + LIMIT grabs the newest window; ASC + LIMIT would pin the list to
    # the session's first `limit` rows — anything past that (i.e. every new
    # reply once the window fills) silently vanished from the chatview.
    # Message.id is the final tiebreaker: seq resets per run and started_at can
    # tie, so without it the ordering has gaps the cursor can't partition.
    # All timestamp comparisons go through CAST-to-text: server_default rows
    # store second precision while ORM-bound datetimes rebind microseconds —
    # comparing typed values lets a cursor row compare less than itself and
    # leak into the next page.
    started_txt = cast(Run.started_at, String)
    created_txt = cast(Message.created_at, String)
    filters = [Run.session_id == session_id, Run.agent_id == agent_id, Run.trigger != "reflection"]
    if before_id is not None:
        cursor = (
            await db.execute(
                select(started_txt, Message.seq, created_txt, Message.id)
                .join(Run, Message.run_id == Run.id)
                .where(Message.id == before_id, *filters)
            )
        ).one_or_none()
        if cursor is None:
            raise HTTPException(404, "cursor message not found")
        filters.append(tuple_(started_txt, Message.seq, created_txt, Message.id) < tuple_(*cursor))
    result = await db.execute(
        select(Message, Run)
        .join(Run, Message.run_id == Run.id)
        .where(*filters)
        .order_by(
            started_txt.desc(),
            Message.seq.desc(),
            created_txt.desc(),
            Message.id.desc(),
        )
        .limit(limit + 1)
    )
    fetched = result.all()
    has_more = len(fetched) > limit
    rows = list(reversed(fetched[:limit]))
    run_ids = {run.id for _, run in rows}
    source_rows = (
        await db.execute(select(RunSource).where(RunSource.run_id.in_(run_ids)))
        if run_ids
        else None
    )
    sources_by_run: dict[str, list[dict]] = {}
    if source_rows is not None:
        for source in source_rows.scalars().all():
            sources_by_run.setdefault(source.run_id, []).append(_source_response(source))
    if run_ids:
        web_source_rows = await db.execute(select(WebSource).where(WebSource.run_id.in_(run_ids)))
        for source in web_source_rows.scalars().all():
            sources_by_run.setdefault(source.run_id, []).append(_web_source_response(source))
    return {
        "messages": [
            {
                "id": msg.id,
                "role": msg.role,
                "content": msg.content,
                "created_at": _iso_utc(msg.created_at),
                "run_id": msg.run_id,
                "run_status": run.status,
                "trigger": run.trigger,
                "is_test": run.is_test,
                "channel_config_id": run.channel_config_id,
                "actor_id": run.actor_id,
                "event_id": run.event_id,
                "conversation_key": run.conversation_key,
                "reply_address": _json_object(run.reply_address),
                "tokens_in": run.tokens_in,
                "tokens_out": run.tokens_out,
                "cost": run.cost,
                "subagent_id": msg.subagent_id,
                "attachments": msg.attachments,
                "citations": sources_by_run.get(msg.run_id, [])
                if msg.role in ("assistant", "heartbeat")
                else [],
            }
            for msg, run in rows
        ],
        "has_more": has_more,
    }


@router.get("/{agent_id}/sessions/{session_id}/context")
async def get_session_context(
    agent_id: str,
    session_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Current context usage for a session — summary + uncovered messages
    + reserved sections, counted with the same estimator runs report.

    Computed live rather than replayed from the last run row: /compact
    writes a summary without creating a run, so a run snapshot would go
    stale the moment compaction lands.
    """
    from ..agent_service import get_active_config
    from ..capabilities.catalog import CapabilityRunCatalog
    from ..harness.compaction import count_text_tokens, count_tokens, count_tool_tokens
    from ..harness.context import assemble_system_prompt, assemble_tool_schemas
    from ..harness.conversation import Conversation
    from ..memory.core import CoreConflict, load_or_pin_core
    from ..providers import ProviderRegistry
    from ..providers.catalog_policy import resolve_input_budget
    from ..skills.resolution import resolve_effective_skills

    result = await db.execute(
        select(Session).where(Session.id == session_id, Session.agent_id == agent_id)
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    config = await get_active_config(db, agent_id)
    if not config:
        raise HTTPException(status_code=404, detail="Agent not found")

    conversation = await Conversation.load(db, session)
    if not conversation.messages and not conversation.summary:
        return {"context": None}

    model_str = "gpt-4o"
    resolved_model: dict = {}
    if config.model.is_configured:
        try:
            adapter = await ProviderRegistry(db).for_model(config.model.provider_id)
            info = await adapter.get_model_info(config.model)
            model_str = info["model_str"]
            resolved_model = info.get("resolved_model") or {}
        except Exception:
            pass

    try:
        input_budget = resolve_input_budget(
            resolved_model,
            model_override=config.model.max_context_tokens,
            run_override=config.limits.max_context_tokens,
            output_tokens=config.model.max_tokens,
        )["tokens"]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    resolved_skills = await resolve_effective_skills(db, agent_id)
    capability_catalog = CapabilityRunCatalog(agent_config=config, db=db)
    # prepare() loads the permission-filtered metadata cache — without it
    # model_capability_names() returns [] and tools count as zero.
    await capability_catalog.prepare()
    tool_schemas = assemble_tool_schemas(
        config, capability_names=capability_catalog.model_capability_names()
    )
    try:
        pinned_core = await load_or_pin_core(db, config, session)
    except CoreConflict:
        pinned_core = None
    system_prompt = assemble_system_prompt(
        config, "", resolved_skills=resolved_skills, core_snapshot=pinned_core
    )

    # Same rendered shape the run dispatches: stored summary once, then
    # uncovered originals.
    from ..harness.compaction import _summary_message

    rendered = (
        [_summary_message(conversation.summary, [], conversation.messages), *conversation.messages]
        if conversation.summary
        else list(conversation.messages)
    )
    breakdown = {
        "system_prompt": count_text_tokens(system_prompt, model_str),
        "conversation": count_tokens(rendered, model_str),
        "tools": count_tool_tokens(tool_schemas, model_str),
    }
    return {
        "context": {
            "context_tokens": sum(breakdown.values()),
            "max_context_tokens": input_budget,
            "compacted": bool(conversation.summary),
            "breakdown": breakdown,
            "as_of": _iso_utc(datetime.now(UTC)),
        }
    }


@router.delete("/{agent_id}/sessions/{session_id}")
async def delete_session(
    agent_id: str,
    session_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a session and all its messages."""

    async def _delete() -> None:
        result = await db.execute(
            select(Session).where(Session.id == session_id, Session.agent_id == agent_id)
        )
        session = result.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")

        run_ids_result = await db.execute(select(Run.id).where(Run.session_id == session_id))
        run_ids = [r[0] for r in run_ids_result.all()]
        await delete_runs(db, run_ids)

        await db.delete(session)
        await db.commit()

    await retry_locked_transaction(_delete, db, "delete session")
    return {"deleted": True}
