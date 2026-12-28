"""Observability API routes (Ticket 09).

GET  /api/runs           — paginated, filterable run list
GET  /api/runs/{run_id}  — run detail (messages + audit records)
GET  /api/audit          — paginated syscall/audit log
GET  /api/spend          — spend summary (today + breakdowns)
GET  /api/health         — system health (DB, providers)
GET  /api/operator-audit — operator action audit trail
GET  /api/stats          — dashboard stats (KPIs + time-series + per-agent)
"""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..config import env_pinned, persist_settings, settings
from ..db import get_db
from ..models.agent import Agent
from ..models.audit import AuditRecord
from ..models.execution_manifest import ExecutionManifest
from ..models.model_call import ModelCall
from ..models.operator import OperatorAuditLog
from ..models.provider import Provider
from ..models.room import RoomInvocation
from ..models.run import Message, Run
from ..redaction import (
    project_args,
    project_result,
    redact_secrets,
    redact_text,
)
from ..sandbox import probe as sandbox_probe
from ..services.accounting_projection import project_call_detail
from ..services.observability_filters import filter_runs
from ..services.observability_spend import (
    SESSION_LIFECYCLE_OPS,
    lifecycle_spend,
    platform_spend,
    runs_ledger_cost,
)
from ..services.observability_timeline import build_run_timeline
from ._time import as_utc, local_date, operator_tz

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["observability"])


def _decode_json(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


# --- Response models ---


class RunSummary(BaseModel):
    id: str
    agent_id: str
    agent_name: str | None = None
    session_id: str
    room_id: str | None = None
    room_message_id: str | None = None
    status: str
    trigger: str
    tokens_in: int
    tokens_out: int
    cost: float
    latency_ms: int
    is_test: bool
    started_at: datetime
    completed_at: datetime | None = None
    error: str | None = None


class MessageOut(BaseModel):
    id: str
    run_id: str
    role: str
    content: str
    seq: int
    created_at: datetime
    subagent_id: str | None = None


class AuditOut(BaseModel):
    id: str
    run_id: str
    agent_id: str
    sub_agent_id: str | None = None
    call_id: str | None = None
    capability_name: str
    allowed: bool
    outcome: str = "ok"
    denied_reason: str | None = None
    cost: float
    latency_ms: int
    args: str
    result: str | None = None
    effects: list[str] | None = None
    created_at: datetime | None = None


class TimelineEvent(BaseModel):
    id: str
    type: str
    at: datetime | None = None
    call_id: str | None = None
    sub_agent_id: str | None = None
    parent_id: str | None = None
    status: str | None = None
    data: dict = {}
    redacted: bool = False
    truncated: bool = False
    estimated_time: bool = False


class ModelCallOut(BaseModel):
    id: str
    run_id: str | None = None
    session_id: str | None = None
    agent_id: str | None = None
    sub_agent_id: str | None = None
    turn: int
    kind: str = "chat"
    purpose: str = "reasoning"
    provider_id: str | None = None
    model_name: str | None = None
    model_str: str | None = None
    streamed: bool = False
    tokens_in: int
    tokens_out: int
    cached_tokens: int | None = None
    thinking_tokens: int | None = None
    detail: dict | None = None
    cost: float
    latency_ms: int
    status: str
    error: str | None = None
    created_at: datetime | None = None


class ManifestOut(BaseModel):
    agent_version_id: str | None = None
    agent_version_number: int | None = None
    model_provider_id: str | None = None
    model_name: str | None = None
    plan_revision_id: str | None = None
    schedule_revision_id: str | None = None
    skill_revision_ids: dict[str, str] | list[str] = []
    retrieval_profile_revision_id: str | None = None
    knowledge_snapshot_ids: list[str] = []
    browser_profile_id: str | None = None
    artifact_base_revision_ids: list[str] = []
    core_revision_id: str | None = None
    core_identity_source_version_id: str | None = None


class RunDetail(BaseModel):
    id: str
    agent_id: str
    agent_name: str | None = None
    session_id: str
    room_id: str | None = None
    room_message_id: str | None = None
    status: str
    trigger: str
    tokens_in: int
    tokens_out: int
    cost: float
    latency_ms: int
    is_test: bool
    started_at: datetime
    completed_at: datetime | None = None
    error: str | None = None
    context_tokens: int = 0
    max_context_tokens: int = 0
    compacted: bool = False
    context_breakdown: dict[str, int] = {}
    loaded_capabilities: list[str] = []
    manifest: ManifestOut | None = None
    messages: list[MessageOut]
    audit_records: list[AuditOut]
    model_calls: list[ModelCallOut] = []
    timeline: list[TimelineEvent] = []


class SpendBreakdown(BaseModel):
    agent_id: str
    agent_name: str | None = None
    total_cost: float
    run_count: int
    tokens_in: int
    tokens_out: int


class SpendSummary(BaseModel):
    total_cost: float
    total_runs: int
    total_tokens_in: int
    total_tokens_out: int
    by_agent: list[SpendBreakdown]
    by_trigger: dict[str, float]
    # Ledger spend that can't be attributed to a run trigger: session-close
    # learning calls anchor to a session's latest run, and runless calls
    # (probes, embeddings) have no run at all. Surfaced so by_trigger +
    # these buckets reconcile to total_cost instead of silently under-summing.
    lifecycle_cost: float = 0.0
    unattributed_cost: float = 0.0


class OperatorAuditOut(BaseModel):
    id: str
    operator_id: str
    action: str
    target: str
    created_at: datetime


class SandboxStatus(BaseModel):
    kind: str
    state: str
    reason: str | None = None
    setup_required: bool = False


class HealthStatus(BaseModel):
    status: str
    database: str
    providers: int
    agents: int
    active_runs: int
    sandbox: SandboxStatus
    # The desktop shell compares this against its own version. An installer that
    # replaces the shell but leaves the bundled gateway stale would otherwise
    # run a new frontend against an old backend — silently, and across schema
    # patches applied by init_db() at startup.
    version: str | None = None
    timestamp: datetime


def _dump_payload(value) -> str | None:
    """Projected payloads serialize as JSON text (matching the column's
    existing string shape); strings pass through already-bounded."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str)
    return str(value)


def _redact_str(value: str | None) -> str | None:
    if value is None:
        return None
    return redact_secrets(value)[0]


def _safe_manifest_map(raw) -> dict | list:
    """skill_revision_ids is a name→revision pin map — keep the mapping;
    malformed content collapses to {}."""
    parsed = _decode_json(raw, {})
    if not isinstance(parsed, dict):
        return {}
    return {str(k)[:255]: str(v)[:255] for k, v in list(parsed.items())[:50] if isinstance(v, str)}


def _safe_manifest_list(raw) -> list:
    parsed = _decode_json(raw, [])
    if not isinstance(parsed, list):
        return []
    return [
        redact_secrets(str(v))[0][:255] for v in parsed[:50] if isinstance(v, (str, int, float))
    ]


_CALL_DETAIL_KEYS = (
    "resource_id",
    "generation_id",
    "operation",
    "chunk_count",
    "cost_source",
)


def _safe_call_detail(detail) -> dict | None:
    if not isinstance(detail, dict):
        return None
    projected = project_call_detail(detail)
    if projected is None:
        return None
    # Older API shape: the five legacy keys stay stringified; the new
    # structured receipt fields pass through as objects.
    legacy = {
        k: redact_secrets(str(projected[k]))[0][:255] for k in _CALL_DETAIL_KEYS if k in projected
    }
    for key in ("cost_assessment", "rate_authority"):
        if key in projected:
            legacy[key] = projected[key]
    return legacy or None


def _audit_out(a: AuditRecord) -> AuditOut:
    """Flat-list audit rows get the same projection as timeline events —
    the legacy fields can't be a redaction bypass."""
    args, _red, _trunc = project_args(a.capability_name, a.args)
    result, _red, _trunc = project_result(a.capability_name, a.result)
    denied_reason, _, _ = redact_text(a.denied_reason, 500)
    return AuditOut(
        id=a.id,
        run_id=a.run_id,
        agent_id=a.agent_id,
        sub_agent_id=a.sub_agent_id,
        call_id=a.call_id,
        capability_name=a.capability_name,
        allowed=a.allowed,
        outcome=a.outcome,
        denied_reason=denied_reason,
        cost=a.cost,
        latency_ms=a.latency_ms,
        args=_dump_payload(args) or "{}",
        result=_dump_payload(result),
        effects=a.effects,
        created_at=a.created_at,
    )


# tool_call message payloads keep only these fields, ever.
_TOOL_CALL_KEYS = {
    "id",
    "capability",
    "args",
    "status",
    "result",
    "reason",
    "approval_id",
    "approval_batch_id",
    "approval_batch_size",
    "subagent_id",
}
_TOOL_CALL_SCALAR = {
    "id",
    "capability",
    "status",
    "reason",
    "subagent_id",
    "approval_id",
    "approval_batch_id",
}
_TOOL_CALL_INT = {"approval_batch_size"}


def _message_content(m: Message) -> str:
    """Read-boundary sanitization for legacy message rows.

    tool_call messages carry JSON payloads → strict allowlist projection
    (a stray field can't bypass the capability projectors). Ordinary text
    (user/assistant/thinking) gets secret regex redaction only — content
    is never wholesale-dropped. ``tool`` role bodies are raw tool output
    with no capability linkage, so they fail closed to a placeholder.
    Stored rows are never mutated.
    """
    if m.role == "tool_call":
        try:
            payload = json.loads(m.content)
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            return json.dumps({"status": "unavailable"})
        capability = payload.get("capability", "")
        if not isinstance(capability, str):
            capability = ""
        args, _r, _t = project_args(capability, payload.get("args"))
        result, _r, _t = project_result(capability, payload.get("result"))
        projected: dict = {"args": args, "result": result}
        for key in _TOOL_CALL_SCALAR:
            value = payload.get(key)
            if isinstance(value, str):
                projected[key] = redact_secrets(value)[0]
        for key in _TOOL_CALL_INT:
            value = payload.get(key)
            if isinstance(value, int):
                projected[key] = value
        return json.dumps(projected, default=str)
    if m.role == "tool":
        return "Tool result omitted from trace; inspect its linked syscall summary."
    return redact_secrets(m.content)[0]


# --- Routes ---


def _utc(value: datetime | None) -> datetime | None:
    """Naive time params are interpreted as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def _room_run_links(db: AsyncSession, run_ids: list[str]) -> dict[str, dict[str, str]]:
    if not run_ids:
        return {}
    rows = await db.execute(
        select(RoomInvocation.run_id, RoomInvocation.room_id, RoomInvocation.room_message_id).where(
            RoomInvocation.run_id.in_(run_ids)
        )
    )
    return {
        run_id: {"room_id": room_id, "room_message_id": message_id}
        for run_id, room_id, message_id in rows
    }


@router.get("/runs")
async def list_runs(
    agent_id: str | None = Query(None),
    session_id: str | None = Query(None),
    status: str | None = Query(None),
    trigger: str | None = Query(None),
    is_test: bool | None = Query(None),
    provider_id: str | None = Query(None),
    model: str | None = Query(None),
    purpose: str | None = Query(None),
    kind: str | None = Query(None),
    schedule_id: str | None = Query(None),
    channel: str | None = Query(None),
    capability: str | None = Query(None),
    tool_status: str | None = Query(None),
    browser_profile: str | None = Query(None),
    artifact_format: str | None = Query(None),
    retrieval_mode: str | None = Query(None),
    retrieval_degraded: bool | None = Query(None),
    effect: str | None = Query(None),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> list[RunSummary]:
    """List runs with optional filters."""
    since = _utc(since)
    until = _utc(until)
    if since is not None and until is not None and since >= until:
        raise HTTPException(422, "since must be earlier than until")

    stmt = select(Run).order_by(Run.started_at.desc()).limit(limit).offset(offset)
    if agent_id:
        stmt = stmt.where(Run.agent_id == agent_id)
    if session_id:
        stmt = stmt.where(Run.session_id == session_id)
    if status is not None:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        if not statuses:
            raise HTTPException(422, "status must name at least one value")
        stmt = stmt.where(
            Run.status.in_(statuses) if len(statuses) > 1 else Run.status == statuses[0]
        )
    if trigger:
        stmt = stmt.where(Run.trigger == trigger)
    if is_test is not None:
        stmt = stmt.where(Run.is_test == is_test)

    stmt = filter_runs(
        stmt,
        db,
        provider_id=provider_id,
        model=model,
        purpose=purpose,
        kind=kind,
        schedule_id=schedule_id,
        channel=channel,
        capability=capability,
        tool_status=tool_status,
        browser_profile=browser_profile,
        artifact_format=artifact_format,
        retrieval_mode=retrieval_mode,
        retrieval_degraded=retrieval_degraded,
        effect=effect,
        since=since,
        until=until,
    )

    result = await db.execute(stmt)
    runs = result.scalars().all()
    room_links = await _room_run_links(db, [run.id for run in runs])
    ledger_costs = await runs_ledger_cost(db, [r.id for r in runs])

    # Batch-fetch agent names
    agent_ids = {r.agent_id for r in runs}
    agent_names: dict[str, str] = {}
    if agent_ids:
        ag_result = await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
        agent_names = {aid: name for aid, name in ag_result.all()}

    def _run_cost(r: Run) -> float:
        entry = ledger_costs.get(r.id)
        return entry[0] if entry is not None else (r.cost or 0.0)

    return [
        RunSummary(
            id=r.id,
            agent_id=r.agent_id,
            agent_name=agent_names.get(r.agent_id),
            session_id=r.session_id,
            **room_links.get(r.id, {}),
            status=r.status,
            trigger=r.trigger,
            tokens_in=r.tokens_in,
            tokens_out=r.tokens_out,
            cost=_run_cost(r),
            latency_ms=r.latency_ms,
            is_test=r.is_test,
            started_at=r.started_at,
            completed_at=r.completed_at,
            error=r.error,
        )
        for r in runs
    ]


def _truthy(v: str | None) -> bool | None:
    if v is None:
        return None
    return v.strip().lower() in ("1", "true", "yes")


def _xlsx_response(filename: str, sheets: list[tuple[str, list[list[Any]]]]) -> StreamingResponse:
    from io import BytesIO

    from openpyxl import Workbook

    wb = Workbook()
    for i, (name, rows) in enumerate(sheets):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = name
        for row in rows:
            ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/runs/export.xlsx")
async def export_runs_xlsx(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> StreamingResponse:
    """Export runs as .xlsx — same filters as GET /api/runs, capped at 2000 rows."""
    qp = request.query_params
    runs = await list_runs(
        agent_id=qp.get("agent_id"),
        session_id=qp.get("session_id"),
        status=qp.get("status"),
        trigger=qp.get("trigger"),
        is_test=_truthy(qp.get("is_test")),
        provider_id=qp.get("provider_id"),
        model=qp.get("model"),
        purpose=qp.get("purpose"),
        kind=qp.get("kind"),
        schedule_id=qp.get("schedule_id"),
        channel=qp.get("channel"),
        capability=qp.get("capability"),
        tool_status=qp.get("tool_status"),
        browser_profile=qp.get("browser_profile"),
        artifact_format=qp.get("artifact_format"),
        retrieval_mode=qp.get("retrieval_mode"),
        retrieval_degraded=_truthy(qp.get("retrieval_degraded")),
        effect=qp.get("effect"),
        since=datetime.fromisoformat(qp["since"]) if qp.get("since") else None,
        until=datetime.fromisoformat(qp["until"]) if qp.get("until") else None,
        limit=2000,
        offset=int(qp.get("offset") or 0),
        db=db,
        _op=_op,
    )
    rows: list[list[Any]] = [
        [
            "Run ID",
            "Agent",
            "Status",
            "Trigger",
            "Tokens in",
            "Tokens out",
            "Cost (USD)",
            "Latency (ms)",
            "Started",
            "Error",
        ]
    ]
    for r in runs:
        rows.append(
            [
                r.id,
                r.agent_name or r.agent_id,
                r.status,
                r.trigger,
                r.tokens_in,
                r.tokens_out,
                r.cost,
                r.latency_ms,
                r.started_at.isoformat() if r.started_at else None,
                r.error,
            ]
        )
    return _xlsx_response("caberos-traces.xlsx", [("Runs", rows)])


@router.get("/runs/lifecycle-spend")
async def get_lifecycle_spend(
    agent_id: str | None = Query(None),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
):
    """Session-lifecycle spend (close summary, memory extraction, titles)
    in a window — the ledger cost that per-run totals deliberately exclude
    because it anchors to a session's latest run, not the work that caused it.
    """
    since = _utc(since) or datetime(1970, 1, 1, tzinfo=UTC)
    until = _utc(until)
    if until is not None and until <= since:
        raise HTTPException(422, "until must be later than since")
    return await lifecycle_spend(db, since=since, until=until, agent_id=agent_id)


@router.get("/runs/{run_id}")
async def get_run_detail(
    run_id: str,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> RunDetail:
    """Get full run detail: messages + audit records."""
    result = await db.execute(select(Run).where(Run.id == run_id))
    run = result.scalar_one_or_none()
    if run is None:
        raise HTTPException(404, "Run not found")

    # Agent name
    ag_result = await db.execute(select(Agent.name).where(Agent.id == run.agent_id))
    agent_name = ag_result.scalar_one_or_none()

    # Messages
    msg_result = await db.execute(
        select(Message).where(Message.run_id == run_id).order_by(Message.seq)
    )
    messages = [
        MessageOut(
            id=m.id,
            run_id=m.run_id,
            role=m.role,
            content=_message_content(m),
            seq=m.seq,
            created_at=m.created_at,
            subagent_id=m.subagent_id,
        )
        for m in msg_result.scalars().all()
    ]

    # Audit records
    audit_result = await db.execute(
        select(AuditRecord)
        .where(AuditRecord.run_id == run_id)
        # Wall-clock order — ids are random uuids, so ordering by them
        # shuffled the syscall tab. Rows without a timestamp (legacy)
        # sort last: they cannot be honestly positioned.
        .order_by(AuditRecord.created_at.is_(None), AuditRecord.created_at, AuditRecord.id)
    )
    audit_records = [_audit_out(a) for a in audit_result.scalars().all()]

    # Execution manifest (immutable provenance captured at run start)
    manifest_result = await db.execute(
        select(ExecutionManifest).where(ExecutionManifest.run_id == run_id)
    )
    manifest_row = manifest_result.scalar_one_or_none()
    manifest = (
        ManifestOut(
            agent_version_id=manifest_row.agent_version_id,
            agent_version_number=manifest_row.agent_version_number,
            model_provider_id=manifest_row.model_provider_id,
            model_name=_redact_str(manifest_row.model_name),
            plan_revision_id=manifest_row.plan_revision_id,
            schedule_revision_id=manifest_row.schedule_revision_id,
            skill_revision_ids=_safe_manifest_map(manifest_row.skill_revision_ids),
            retrieval_profile_revision_id=manifest_row.retrieval_profile_revision_id,
            knowledge_snapshot_ids=_safe_manifest_list(manifest_row.knowledge_snapshot_ids),
            browser_profile_id=manifest_row.browser_profile_id,
            artifact_base_revision_ids=_safe_manifest_list(manifest_row.artifact_base_revision_ids),
            core_revision_id=manifest_row.core_revision_id,
            core_identity_source_version_id=manifest_row.core_identity_source_version_id,
        )
        if manifest_row is not None
        else None
    )

    # Per-model-call accounting (v0.2)
    model_call_result = await db.execute(
        select(ModelCall).where(ModelCall.run_id == run_id).order_by(ModelCall.created_at)
    )
    call_rows = model_call_result.scalars().all()
    model_calls = [
        ModelCallOut(
            id=m.id,
            run_id=m.run_id,
            session_id=m.session_id,
            agent_id=m.agent_id,
            sub_agent_id=m.sub_agent_id,
            turn=m.turn,
            kind=m.kind,
            purpose=m.purpose,
            provider_id=m.provider_id,
            model_name=_redact_str(m.model_name),
            model_str=_redact_str(m.model_str),
            streamed=m.streamed,
            tokens_in=m.tokens_in,
            tokens_out=m.tokens_out,
            cached_tokens=m.cached_tokens,
            thinking_tokens=m.thinking_tokens,
            detail=_safe_call_detail(m.detail),
            cost=m.cost,
            latency_ms=m.latency_ms,
            status=m.status,
            error=_redact_str(m.error),
            created_at=m.created_at,
        )
        for m in call_rows
    ]
    # Trace-only views of the existing receipts, never conversation Messages
    # or new agent input. Older receipts honestly report missing output.
    for call in call_rows:
        detail = call.detail if isinstance(call.detail, dict) else {}
        operation = detail.get("operation")
        if operation not in ("session_close_summary", "memory_extract", "compaction_summary"):
            continue
        label = {
            "session_close_summary": "Session summary",
            "memory_extract": "Memory extraction",
            "compaction_summary": "Compaction summary",
        }[operation]
        output = detail.get("post_run_output")
        if call.status != "ok":
            body = f"Model call failed: {_redact_str(call.error) or call.status}."
        elif not isinstance(output, str):
            body = "Output was not recorded for this older model call."
        elif operation == "memory_extract":
            body = (
                "Model proposal, not confirmation that every item was saved.\n\n"
                f"```json\n{redact_text(output, 12000)[0]}\n```"
            )
        else:
            body = redact_text(output, 12000)[0]
        messages.append(
            MessageOut(
                id=f"post-run:{call.id}",
                run_id=run.id,
                role="post_run",
                content=f"### {label}\n\n{body}",
                seq=max((message.seq for message in messages), default=-1) + 1,
                created_at=call.created_at,
            )
        )

    timeline = await build_run_timeline(db, run)

    raw_breakdown = _decode_json(run.context_breakdown, {})
    context_breakdown = (
        {str(k): v for k, v in raw_breakdown.items() if isinstance(v, (int, float))}
        if isinstance(raw_breakdown, dict)
        else {}
    )
    raw_caps = _decode_json(run.loaded_capabilities, [])
    loaded_capabilities = (
        [str(c)[:255] for c in raw_caps if isinstance(c, str)] if isinstance(raw_caps, list) else []
    )

    room_links = await _room_run_links(db, [run.id])
    ledger_costs = await runs_ledger_cost(db, [run.id])
    ledger_entry = ledger_costs.get(run.id)
    run_cost = ledger_entry[0] if ledger_entry is not None else (run.cost or 0.0)
    return RunDetail(
        id=run.id,
        agent_id=run.agent_id,
        agent_name=agent_name,
        session_id=run.session_id,
        **room_links.get(run.id, {}),
        status=run.status,
        trigger=run.trigger,
        tokens_in=run.tokens_in,
        tokens_out=run.tokens_out,
        cost=run_cost,
        latency_ms=run.latency_ms,
        is_test=run.is_test,
        started_at=run.started_at,
        completed_at=run.completed_at,
        error=_redact_str(run.error),
        context_tokens=run.context_tokens,
        max_context_tokens=run.max_context_tokens,
        compacted=run.compacted,
        context_breakdown=context_breakdown,
        loaded_capabilities=loaded_capabilities,
        manifest=manifest,
        messages=messages,
        audit_records=audit_records,
        model_calls=model_calls,
        timeline=[TimelineEvent(**e) for e in timeline],
    )


@router.get("/audit")
async def list_audit(
    agent_id: str | None = Query(None),
    capability_name: str | None = Query(None),
    allowed: bool | None = Query(None),
    run_id: str | None = Query(None),
    outcome: str | None = Query(None),
    call_id: str | None = Query(None),
    sub_agent_id: str | None = Query(None),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> list[AuditOut]:
    """List audit/syscall records with filters.

    since/until match on the W10 `created_at` column — legacy rows carry
    NULL and therefore fall outside any time range."""
    since = _utc(since)
    until = _utc(until)
    if since is not None and until is not None and since >= until:
        raise HTTPException(422, "since must be earlier than until")
    stmt = (
        select(AuditRecord)
        .order_by(AuditRecord.created_at.is_(None), AuditRecord.created_at.desc(), AuditRecord.id)
        .limit(limit)
        .offset(offset)
    )
    if agent_id:
        stmt = stmt.where(AuditRecord.agent_id == agent_id)
    if capability_name:
        stmt = stmt.where(AuditRecord.capability_name == capability_name)
    if allowed is not None:
        stmt = stmt.where(AuditRecord.allowed == allowed)
    if run_id:
        stmt = stmt.where(AuditRecord.run_id == run_id)
    if outcome:
        stmt = stmt.where(AuditRecord.outcome == outcome)
    if call_id:
        stmt = stmt.where(AuditRecord.call_id == call_id)
    if sub_agent_id:
        stmt = stmt.where(AuditRecord.sub_agent_id == sub_agent_id)
    if since is not None:
        stmt = stmt.where(AuditRecord.created_at >= since)
    if until is not None:
        stmt = stmt.where(AuditRecord.created_at < until)

    result = await db.execute(stmt)
    return [_audit_out(a) for a in result.scalars().all()]


@router.get("/spend")
async def get_spend(
    agent_id: str | None = Query(None),
    days: int = Query(1, ge=1, le=365),
    scope: Literal["agent", "platform"] = Query("agent"),
    provider_id: str | None = Query(None),
    model: str | None = Query(None),
    purpose: str | None = Query(None),
    kind: str | None = Query(None),
    until: datetime | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
):
    """Spend summary — both scopes read the model_calls ledger so totals
    always agree; `scope=agent` groups per agent, `scope=platform` adds
    provider/model/purpose/kind breakdowns."""
    from datetime import timedelta

    if scope == "agent" and any(v is not None for v in (provider_id, model, purpose, kind, until)):
        raise HTTPException(422, "provider/model/purpose/kind/until filters require scope=platform")

    since = datetime.now(UTC) - timedelta(days=days)

    if until is not None and _utc(until) <= since:
        raise HTTPException(422, "until must be later than the since window start")

    if scope == "platform":
        return await platform_spend(
            db,
            since=since,
            until=_utc(until),
            agent_id=agent_id,
            provider_id=provider_id,
            model=model,
            purpose=purpose,
            kind=kind,
        )

    # scope=agent reads the same model_calls ledger as scope=platform so the
    # two tabs always agree; only the grouping differs (per-agent vs full
    # breakdowns). Run-cost totals are no longer served — they silently drop
    # media, session-close and extraction spend.
    platform = await platform_spend(db, since=since, agent_id=agent_id)

    agent_rows = platform["by_agent"]
    agent_ids = {row["agent_id"] for row in agent_rows if row["agent_id"] is not None}
    agent_names: dict[str, str] = {}
    if agent_ids:
        ag_result = await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
        agent_names = {aid: name for aid, name in ag_result.all()}

    by_agent = [
        SpendBreakdown(
            agent_id=row["agent_id"],
            agent_name=agent_names.get(row["agent_id"]),
            total_cost=row["total_cost"],
            run_count=row["run_count"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
        )
        for row in agent_rows
        if row["agent_id"] is not None
    ]
    by_agent.sort(key=lambda r: r.total_cost, reverse=True)

    # Trigger attribution groups every run-scoped ledger call (reasoning,
    # media, reflection, compaction — all purposes) by the owning run's
    # trigger, excluding session-lifecycle operations whose run_id is only
    # a session anchor. Remainder spend is reported separately below.
    operation = ModelCall.detail["operation"].as_string()
    trigger_stmt = (
        select(Run.trigger, func.coalesce(func.sum(ModelCall.cost), 0.0))
        .join(ModelCall, ModelCall.run_id == Run.id)
        .where(
            ModelCall.created_at >= since,
            Run.is_test.is_(False),
            or_(operation.is_(None), operation.not_in(SESSION_LIFECYCLE_OPS)),
        )
        .group_by(Run.trigger)
    )
    if agent_id:
        trigger_stmt = trigger_stmt.where(ModelCall.agent_id == agent_id)
    trigger_result = await db.execute(trigger_stmt)
    by_trigger = {trigger: cost for trigger, cost in trigger_result.all()}

    lifecycle = await lifecycle_spend(db, since=since, agent_id=agent_id)
    unattributed = platform["total_cost"] - sum(by_trigger.values()) - lifecycle["cost"]
    unattributed = round(unattributed, 6)
    if abs(unattributed) < 1e-9:
        unattributed = 0.0

    return SpendSummary(
        total_cost=platform["total_cost"],
        total_runs=platform["total_runs"],
        total_tokens_in=platform["total_tokens_in"],
        total_tokens_out=platform["total_tokens_out"],
        by_agent=by_agent,
        by_trigger=by_trigger,
        lifecycle_cost=lifecycle["cost"],
        unattributed_cost=max(unattributed, 0.0),
    )


@router.get("/operator-audit")
async def list_operator_audit(
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> list[OperatorAuditOut]:
    """List operator audit log entries."""
    result = await db.execute(
        select(OperatorAuditLog)
        .order_by(OperatorAuditLog.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return [
        OperatorAuditOut(
            id=oal.id,
            operator_id=oal.operator_id,
            action=oal.action,
            target=oal.target,
            created_at=oal.created_at,
        )
        for oal in result.scalars().all()
    ]


@router.get("/health")
async def system_health(
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> HealthStatus:
    """System health check — DB, provider count, agent count, active runs, sandbox."""
    from .. import __version__
    from ..run_manager import list_active_runs

    provider_count = (await db.execute(select(func.count(Provider.id)))).scalar() or 0
    agent_count = (await db.execute(select(func.count(Agent.id)))).scalar() or 0
    active_runs = len(list_active_runs())
    # Probing spawns subprocesses while no backend is usable; keep that off the loop.
    sandbox = await asyncio.to_thread(sandbox_probe)

    return HealthStatus(
        status="ok",
        database="connected",
        providers=provider_count,
        agents=agent_count,
        active_runs=active_runs,
        sandbox=SandboxStatus(
            kind=sandbox.kind,
            state=sandbox.state,
            reason=sandbox.reason,
            setup_required=sandbox.setup_required,
        ),
        version=__version__,
        timestamp=datetime.now(UTC),
    )


# --- Dashboard stats (Langfuse-style overview) ---


class TimeSeriesPoint(BaseModel):
    date: str  # YYYY-MM-DD
    runs: int
    cost: float
    tokens: int
    errors: int


class AgentStat(BaseModel):
    agent_id: str
    agent_name: str | None = None
    run_count: int
    total_cost: float
    total_tokens: int
    error_count: int
    last_active: datetime | None = None


class DashboardStats(BaseModel):
    total_runs: int
    total_cost: float
    total_tokens: int
    error_count: int
    error_rate: float
    avg_latency_ms: float
    time_series: list[TimeSeriesPoint]
    by_agent: list[AgentStat]
    recent_runs: list[RunSummary]


@router.get("/stats")
async def get_dashboard_stats(
    days: int = Query(7, ge=1, le=90),
    tz: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> DashboardStats:
    """Dashboard overview stats — KPIs, time-series, per-agent, recent runs."""
    from datetime import timedelta

    zone = operator_tz(tz)
    now = datetime.now(UTC)
    # "Last N days" = N operator-local calendar days — the window starts at
    # local midnight, and the series buckets on local dates so UTC boundaries
    # can't split one local day across two chart cells.
    now_local = now.astimezone(zone)
    since = (
        (now_local - timedelta(days=days - 1))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )

    # --- KPIs ---
    # Run counts/errors/latency come from the runs table; cost and tokens
    # come from the model_calls ledger — Run.cost only covers a run's own
    # reasoning loop and silently drops media, session-close and extraction
    # spend, so ledger totals are the only honest "total".
    kpi_result = await db.execute(
        select(
            func.count(Run.id),
            func.count(Run.id).filter(Run.status == "failed"),
            func.coalesce(func.avg(Run.latency_ms), 0.0),
        ).where(Run.is_test == False, Run.started_at >= since)  # noqa: E712
    )
    total_runs, error_count, avg_latency = kpi_result.one()
    error_rate = (error_count / total_runs * 100) if total_runs > 0 else 0.0

    ledger_base = (
        select(
            func.coalesce(func.sum(ModelCall.cost), 0.0),
            func.coalesce(func.sum(ModelCall.tokens_in + ModelCall.tokens_out), 0),
        )
        .outerjoin(Run, ModelCall.run_id == Run.id)
        .where(
            ModelCall.created_at >= since,
            or_(Run.id.is_(None), Run.is_test.is_(False)),
        )
    )
    total_cost, total_tokens = (await db.execute(ledger_base)).one()

    # --- Time series (daily aggregation) ---
    # func.date would bucket on the stored UTC day — bucket in Python with the
    # operator zone instead (IANA zones handle DST; a fixed offset would not).
    ts_rows = await db.execute(
        select(Run.started_at, Run.status).where(
            Run.is_test.is_(False),
            Run.started_at >= since,
        )
    )
    ts_map: dict[str, TimeSeriesPoint] = {}
    for started_at, status in ts_rows.all():
        d = local_date(started_at, zone).isoformat()
        p = ts_map.get(d)
        if p is None:
            p = ts_map[d] = TimeSeriesPoint(date=d, runs=0, cost=0.0, tokens=0, errors=0)
        p.runs += 1
        if status == "failed":
            p.errors += 1

    # Cost/tokens bucket on the call's own day — a run started before
    # midnight can legitimately spend after it.
    ledger_ts = await db.execute(
        select(
            ModelCall.created_at,
            ModelCall.cost,
            ModelCall.tokens_in,
            ModelCall.tokens_out,
        )
        .outerjoin(Run, ModelCall.run_id == Run.id)
        .where(
            ModelCall.created_at >= since,
            or_(Run.id.is_(None), Run.is_test.is_(False)),
        )
    )
    for created_at, cost, tokens_in, tokens_out in ledger_ts.all():
        d = local_date(created_at, zone).isoformat()
        p = ts_map.get(d)
        if p is None:
            p = ts_map[d] = TimeSeriesPoint(date=d, runs=0, cost=0.0, tokens=0, errors=0)
        p.cost += cost or 0.0
        p.tokens += (tokens_in or 0) + (tokens_out or 0)

    # Fill missing days with zeros
    time_series: list[TimeSeriesPoint] = []
    for i in range(days):
        day = (now_local - timedelta(days=days - 1 - i)).date().isoformat()
        if day in ts_map:
            time_series.append(ts_map[day])
        else:
            time_series.append(TimeSeriesPoint(date=day, runs=0, cost=0.0, tokens=0, errors=0))

    # --- Per-agent stats ---
    # Run counts/errors stay run-based; cost/tokens come from the ledger so
    # per-agent spend reconciles with the KPI card and platform totals.
    agent_result = await db.execute(
        select(
            Run.agent_id,
            func.count(Run.id),
            func.count(Run.id).filter(Run.status == "failed"),
            func.max(Run.started_at),
        )
        .where(Run.is_test == False, Run.started_at >= since)  # noqa: E712
        .group_by(Run.agent_id)
    )
    agent_rows = agent_result.all()

    ledger_agent = await db.execute(
        select(
            ModelCall.agent_id,
            func.coalesce(func.sum(ModelCall.cost), 0.0),
            func.coalesce(func.sum(ModelCall.tokens_in + ModelCall.tokens_out), 0),
        )
        .outerjoin(Run, ModelCall.run_id == Run.id)
        .where(
            ModelCall.created_at >= since,
            or_(Run.id.is_(None), Run.is_test.is_(False)),
        )
        .group_by(ModelCall.agent_id)
    )
    ledger_by_agent = {
        aid: (cost or 0.0, tokens or 0)
        for aid, cost, tokens in ledger_agent.all()
        if aid is not None
    }

    agent_ids = {row[0] for row in agent_rows if row[0] is not None} | set(ledger_by_agent)
    agent_names: dict[str, str] = {}
    if agent_ids:
        ag_result = await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
        agent_names = {aid: name for aid, name in ag_result.all()}

    run_by_agent = {row[0]: row for row in agent_rows}
    by_agent_list = []
    for aid in agent_ids:
        count, errors, last_active = (0, 0, None)
        row = run_by_agent.get(aid)
        if row is not None:
            _, count, errors, last_active = row
        cost, tokens = ledger_by_agent.get(aid, (0.0, 0))
        by_agent_list.append(
            AgentStat(
                agent_id=aid,
                agent_name=agent_names.get(aid),
                run_count=count,
                total_cost=cost,
                total_tokens=tokens,
                error_count=errors,
                last_active=as_utc(last_active) if last_active else None,
            )
        )
    by_agent_list.sort(key=lambda a: a.total_cost, reverse=True)
    by_agent = by_agent_list

    # --- Recent runs (last 10) ---
    recent_result = await db.execute(
        select(Run)
        .where(Run.is_test == False)  # noqa: E712
        .order_by(Run.started_at.desc())
        .limit(10)
    )
    recent_rows = recent_result.scalars().all()
    recent_ledger = await runs_ledger_cost(db, [r.id for r in recent_rows])
    recent_runs = [
        RunSummary(
            id=r.id,
            agent_id=r.agent_id,
            agent_name=agent_names.get(r.agent_id),
            session_id=r.session_id,
            status=r.status,
            trigger=r.trigger,
            tokens_in=r.tokens_in,
            tokens_out=r.tokens_out,
            cost=(recent_ledger[r.id][0] if r.id in recent_ledger else (r.cost or 0.0)),
            latency_ms=r.latency_ms,
            is_test=r.is_test,
            started_at=r.started_at,
            completed_at=r.completed_at,
            error=r.error,
        )
        for r in recent_rows
    ]

    return DashboardStats(
        total_runs=total_runs or 0,
        total_cost=total_cost or 0.0,
        total_tokens=total_tokens or 0,
        error_count=error_count or 0,
        error_rate=round(error_rate, 1),
        avg_latency_ms=round(float(avg_latency or 0), 0),
        time_series=time_series,
        by_agent=by_agent,
        recent_runs=recent_runs,
    )


@router.get("/stats/export.xlsx")
async def export_stats_xlsx(
    days: int = Query(7, ge=1, le=90),
    tz: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> StreamingResponse:
    """Export dashboard stats as .xlsx — KPI, daily series, and per-agent sheets."""
    stats = await get_dashboard_stats(days=days, tz=tz, db=db, _op=_op)
    overview: list[list[Any]] = [
        ["Metric", "Value"],
        ["Days", days],
        ["Total runs", stats.total_runs],
        ["Total cost (USD)", stats.total_cost],
        ["Total tokens", stats.total_tokens],
        ["Error count", stats.error_count],
        ["Error rate (%)", round(stats.error_rate, 2)],
        ["Avg latency (ms)", round(stats.avg_latency_ms, 1)],
    ]
    daily: list[list[Any]] = [["Date", "Runs", "Errors", "Tokens", "Cost (USD)"]]
    for p in stats.time_series:
        daily.append([p.date, p.runs, p.errors, p.tokens, p.cost])
    by_agent: list[list[Any]] = [["Agent", "Runs", "Errors", "Tokens", "Cost (USD)", "Last active"]]
    for a in stats.by_agent:
        by_agent.append(
            [
                a.agent_name or a.agent_id,
                a.run_count,
                a.error_count,
                a.total_tokens,
                a.total_cost,
                a.last_active.isoformat() if a.last_active else None,
            ]
        )
    return _xlsx_response(
        "caberos-observability.xlsx",
        [("Overview", overview), ("Daily", daily), ("By agent", by_agent)],
    )


# ---------------------------------------------------------------------------
# Model request capture — operator inspection + retention policy
# ---------------------------------------------------------------------------


class ContextCapturePolicyOut(BaseModel):
    retention_days: int
    max_bytes: int
    max_payload_bytes: int
    pinned: dict[str, bool]


class ContextCapturePolicyIn(BaseModel):
    model_config = ConfigDict(strict=True)

    retention_days: int = Field(gt=0)
    max_bytes: int = Field(gt=0)
    max_payload_bytes: int = Field(gt=0)


@router.get("/context-capture-policy")
async def get_context_capture_policy(
    _op: Any = Depends(require_operator),
) -> ContextCapturePolicyOut:
    """Installation-wide capture retention — applies to ALL agents."""
    return ContextCapturePolicyOut(
        retention_days=settings.context_capture_retention_days,
        max_bytes=settings.context_capture_max_bytes,
        max_payload_bytes=settings.context_capture_max_payload_bytes,
        pinned={
            "retention_days": env_pinned("context_capture_retention_days"),
            "max_bytes": env_pinned("context_capture_max_bytes"),
            "max_payload_bytes": env_pinned("context_capture_max_payload_bytes"),
        },
    )


@router.put("/context-capture-policy")
async def put_context_capture_policy(
    req: ContextCapturePolicyIn,
    _op: Any = Depends(require_operator),
) -> ContextCapturePolicyOut:
    """Persist the policy through the app-settings overlay — atomic write,
    then singleton mutation only after the durable save."""
    from pydantic import ValidationError

    values = {
        "context_capture_retention_days": req.retention_days,
        "context_capture_max_bytes": req.max_bytes,
        "context_capture_max_payload_bytes": req.max_payload_bytes,
    }
    # Reject only CHANGED pinned fields — an unchanged pinned value sent
    # back by the UI is not an attempted override and is simply not
    # persisted.
    current = {
        "context_capture_retention_days": settings.context_capture_retention_days,
        "context_capture_max_bytes": settings.context_capture_max_bytes,
        "context_capture_max_payload_bytes": settings.context_capture_max_payload_bytes,
    }
    pinned_changed = [k for k, v in values.items() if env_pinned(k) and v != current[k]]
    if pinned_changed:
        raise HTTPException(
            status_code=409,
            detail={
                "pinned": pinned_changed,
                "conflict": "environment-pinned settings",
            },
        )
    values = {k: v for k, v in values.items() if not env_pinned(k)}
    try:
        persist_settings(values)
    except (ValidationError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return await get_context_capture_policy(_op)


@router.get("/model-calls/{call_id}/context")
async def get_model_call_context(
    call_id: str,
    _op: Any = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Operator inspection of one captured request body — the capture row's
    current state is authoritative (expiry is re-evaluated on read, not a
    stale available-at-write flag)."""
    call = await db.get(ModelCall, call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="Model call not found")

    from ..models.request_capture import ModelRequestCapture
    from ..services.context_capture import (
        BOUNDARY_LABEL,
        allowed_reason,
        allowed_surface,
        enforce_retention,
        project_capture_metadata,
        project_capture_payload,
    )

    # Retention is enforced on inspection too — an aged body must not survive
    # merely because no new model calls have run.
    await enforce_retention()

    # Read the LATEST row state from a fresh owned session — never a cached
    # snapshot from the caller's open session.
    from ..db import async_session_factory

    async with async_session_factory() as read_db:
        capture = await read_db.get(ModelRequestCapture, call_id)
    if capture is None:
        # No capture row — never present reconstructed input as captured.
        detail = call.detail or {}
        if detail.get("capture_state") == "failed":
            state = "failed"
            reason = "save_failed"
        elif getattr(call, "kind", "") == "embedding":
            state = "not_applicable"
            reason = None
        else:
            state = "not_recorded"
            reason = None
        return {
            "call_id": call_id,
            "state": state,
            "surface": None,
            "redacted": False,
            "truncated": False,
            "reason": reason,
            "metadata": {},
            "payload": None,
        }

    meta: dict | None = {}
    try:
        meta = json.loads(capture.capture_meta or "{}")
        if not isinstance(meta, dict):
            meta = None
    except Exception:
        meta = None
    malformed_meta = meta is None
    if malformed_meta:
        meta = {}
    scope_raw = meta.get("scope")
    if scope_raw is not None and not isinstance(scope_raw, dict):
        malformed_meta = True
    state = capture.state
    reason = allowed_reason(capture.expiry_reason) or allowed_reason(meta.get("reason"))
    payload = None
    if state not in ("expired",):
        payload_text = capture.payload
        if payload_text:
            try:
                decoded = json.loads(payload_text)
                if not isinstance(decoded, dict):
                    state = "failed"
                    reason = "malformed_body"
                else:
                    # Read-side projection: the same structured scrubbers as
                    # write time — capability policies apply again.
                    payload, read_flags = project_capture_payload(decoded)
                    if payload is None:
                        state = "failed"
                        reason = "malformed_body"
                    elif state == "available" and read_flags.get("truncated"):
                        state = "partial"
            except Exception:
                state = "failed"
                reason = "malformed_body"
        else:
            # An available/partial row with no body is not available.
            state = "failed"
            reason = "no_body"
    if malformed_meta:
        # Never present a captured body under corrupt/foreign metadata.
        state = "failed"
        reason = "malformed_metadata"
        payload = None
    return {
        "call_id": call_id,
        "state": state,
        "surface": allowed_surface(meta.get("surface")),
        "redacted": True,
        "truncated": state == "partial",
        "reason": reason,
        "metadata": project_capture_metadata(meta.get("scope")),
        "payload": payload,
        "label": BOUNDARY_LABEL,
    }
