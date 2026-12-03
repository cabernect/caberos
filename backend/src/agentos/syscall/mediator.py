"""Syscall mediator — the real implementation of the mediation pipeline (D10, D11).

For each tool call, in order:
1. Resolve capability from the registry
2. Check grant (agent config capabilities)
3. Resolve subject (if subject-scoped — from session Contact, never model-supplied)
4. Narrow scope (sub-agent intersection — stubbed for now, no sub-agents yet)
5. Check approval — if require_approval on the grant or capability def,
   create an ApprovalRequest, emit a pending_approval event, and block
   on an asyncio.Event until the operator decides (Ticket 04).
5b. Handle elicitation — if the capability is agent.ask_user, create an
   ElicitationRequest, emit a clarifying_question event, and block until
   the user responds. The response becomes the tool call result.
6. Inject credentials (stubbed — no connectors yet)
7. Execute under timeout
8. Write audit record
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..capabilities.bindings import binding_key_for_capability, resolve_binding
from ..capabilities.catalog import _grant_for, is_capability_granted
from ..capabilities.registry import registry
from ..config import settings
from ..config_schema import AgentConfig
from ..models.approval import ApprovalRequest
from ..models.audit import AuditRecord
from ..models.contact import Contact
from ..models.elicitation import ElicitationRequest
from ..models.mcp import McpServer
from ..notifications import create_notification
from .approval_registry import approval_registry
from .decision_lifecycle import (
    SYSTEM_STOP,
    SYSTEM_TIMEOUT,
    reminder_offsets,
    resolve_approval,
    snapshot_wait_policy,
)
from .elicitation_registry import elicitation_registry
from .protocol import ExecutionRestrictions, SyscallResult, ToolCall

# W3/D04: under delegated autonomy these effect classes always require an
# explicit operator decision. Egress is itself the risk for read-only
# calls, so any egress capability gates too — local_execute alone
# (e.g. close_terminal) and workspace writes stay routine. authority_grant
# (W5 schedules) delegates future unattended action, so it can never be
# skipped by delegated discretion either.
_DELEGATED_MANDATORY_EFFECTS = frozenset({"external_write", "destructive", "authority_grant"})

# W5: schedule mutations are operator-initiated conversation only — a
# scheduled, heartbeat, reflection or sub-agent run can inspect schedules
# but can never create, edit, pause or resume them (no recursive
# authority, no impersonated confirmation).
_SCHEDULE_MUTATION_CAPS = frozenset(
    {"schedule_create", "schedule_update", "schedule_pause", "schedule_resume"}
)
_SCHEDULE_DENIED_TRIGGERS = frozenset({"schedule", "heartbeat", "reflection"})


def _requires_mandatory_review(cap: Any) -> bool:
    """Whether a capability needs an explicit operator decision under
    delegated autonomy — trusted server-side classification, never
    model- or instruction-controlled."""
    return bool(cap.effects & _DELEGATED_MANDATORY_EFFECTS) or bool(cap.egress)


class _SessionWriteLock:
    """asyncio.Lock wrapper that also bounds the session's write transaction.

    Tool implementations write through the run's shared session inside
    ``async with db_lock``. A bare ``flush()`` leaves the write txn — and
    SQLite's single-writer lock — open until the next unrelated commit,
    which under ``asyncio.gather`` can span a sibling's entire execution
    (B31). Committing on clean exit bounds the write lock to the section
    itself; rolling back on error keeps the shared session usable instead
    of leaving it in a failed transaction (PendingRollbackError cascades).
    """

    def __init__(self, session: AsyncSession, lock: asyncio.Lock | None = None) -> None:
        self._lock = lock if lock is not None else asyncio.Lock()
        self._session = session

    async def __aenter__(self) -> "_SessionWriteLock":
        await self._lock.acquire()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        from ..db import retry_locked_transaction

        try:
            if exc_type is None:
                try:
                    await retry_locked_transaction(
                        self._session.commit, self._session, "tool_write"
                    )
                except Exception:
                    await self._session.rollback()
                    raise
            else:
                await self._session.rollback()
        finally:
            self._lock.release()


class SyscallHandler:
    """Real syscall handler — mediates every capability call (I2, I3, I4).

    Replaces StubSyscallHandler from ticket 01. Adds:
    - Subject resolution from session Contact (D10)
    - Running state emission via event_emitter
    """

    def __init__(
        self,
        db: AsyncSession,
        workspace_path: str,
        sandbox_mode: str = "strict",
        restrictions: ExecutionRestrictions | None = None,
        db_lock: asyncio.Lock | None = None,
    ) -> None:
        self.db = db
        self.workspace_path = workspace_path
        self.sandbox_mode = sandbox_mode
        self.restrictions = restrictions
        self._event_emitter: Any = None
        self._spawn_context: dict[str, Any] = {}
        self.supports_vision = False
        # Serialize DB operations — asyncio.gather may run multiple tool
        # calls concurrently, but SQLAlchemy async sessions are not safe
        # for concurrent flush/commit. The lock also closes the write txn
        # on section exit so no transaction spans a slow sibling tool call.
        self._db_lock = _SessionWriteLock(db, lock=db_lock)

    async def _write_audit(self, audit: AuditRecord) -> None:
        """Persist an audit row on its own session with lock-retry.

        Audit writes run inside an asyncio.gather of concurrent tool calls —
        a bare flush on the shared run session would hold the SQLite write
        txn (and its lock) open until the slowest sibling finishes, starving
        every other run (B31). A fresh session keeps the write short, and a
        failure here can't poison the run's session.
        """
        from ..db import async_session_factory, retry_locked_transaction

        # Snapshot the capability's declared effects at execution time —
        # historical rows are never re-labelled from the registry.
        if audit.effects is None:
            cap = registry.get(audit.capability_name)
            if cap is not None and cap.effects:
                audit.effects = sorted(cap.effects)

        async with async_session_factory() as session:

            async def _persist() -> None:
                session.add(audit)
                await session.commit()

            await retry_locked_transaction(_persist, session, f"audit:{audit.id}")

    async def mediate(
        self,
        call: ToolCall,
        session: Any,
        agent_config: AgentConfig,
        run_id: str,
        is_sub_agent: bool = False,
        sub_agent_id: str | None = None,
        event_emitter: Any = None,
        parent_config: AgentConfig | None = None,
        capability_catalog: Any = None,
        approval_batch: Any = None,
        trigger: str = "user_message",
    ) -> SyscallResult:
        start = time.monotonic()
        self._event_emitter = event_emitter

        async def _arrive(approved: bool) -> None:
            if approval_batch is not None:
                await approval_batch.arrive(call.id, approved)

        # 1. Resolve capability
        cap = registry.get(call.name)
        if cap is None:
            await _arrive(False)
            return await self._deny(
                run_id, call, agent_config, "capability not found", start, sub_agent_id
            )
        if self.restrictions is not None and call.name not in self.restrictions.capability_names:
            await _arrive(False)
            return await self._deny(
                run_id, call, agent_config, "not permitted in this execution", start, sub_agent_id
            )

        # 2. Check grant
        server_id = None
        if cap.kind == "mcp_tool":
            from ..mcp import registry as mcp_registry

            mapping = mcp_registry._tool_map.get(call.name)
            server_id = mapping[0] if mapping else None

        if (
            is_sub_agent
            and parent_config is not None
            and not is_capability_granted(parent_config, call.name, server_id=server_id)
        ):
            await _arrive(False)
            return await self._deny(
                run_id,
                call,
                agent_config,
                "not granted by parent agent",
                start,
                sub_agent_id,
            )
        if not is_capability_granted(agent_config, call.name, server_id=server_id):
            await _arrive(False)
            return await self._deny(run_id, call, agent_config, "not granted", start, sub_agent_id)

        # W5: schedule mutations require an operator-initiated conversation.
        # Scheduled/heartbeat/reflection runs and sub-agents may inspect
        # schedules but can never mutate them — no recursive authority and
        # no impersonated human confirmation. Pause is denied too: a
        # recurring run silently disarming future work is still a mutation
        # the operator did not ask for in this conversation.
        if call.name in _SCHEDULE_MUTATION_CAPS and (
            is_sub_agent or trigger in _SCHEDULE_DENIED_TRIGGERS
        ):
            await _arrive(False)
            return await self._deny(
                run_id,
                call,
                agent_config,
                "schedule changes require an operator conversation, "
                "not a scheduled or delegated run",
                start,
                sub_agent_id,
                gate_reason="schedule_scope_guard",
            )

        # 2b. Tool binding (W5) — resolved once at admission, before any
        # approval wait, so the approved destination is the one executed.
        # An unconfigured model-backed tool fails here rather than
        # silently falling back; engine tools fail only on invalid
        # stored options (unconfigured means "use defaults").
        admitted_binding = None
        binding_key = binding_key_for_capability(call.name)
        if binding_key is not None:
            async with self._db_lock:
                admitted_binding = await resolve_binding(self.db, binding_key)
            spec = admitted_binding.spec
            unready = (
                not spec.implemented
                or (spec.kind == "model" and not admitted_binding.ready)
                or (spec.kind == "engine" and admitted_binding.state == "invalid")
            )
            if unready:
                await _arrive(False)
                return await self._deny(
                    run_id,
                    call,
                    agent_config,
                    f"{spec.title} is not ready: {admitted_binding.reason or 'not configured'}",
                    start,
                    sub_agent_id,
                )

        # 3. Resolve subject (D10 — for subject-scoped capabilities)
        subject_contact_id: str | None = None
        if cap.subject_scoped:
            # Resolve the Contact from the session
            async with self._db_lock:
                result = await self.db.execute(
                    select(Contact).where(Contact.id == session.contact_id)
                )
            contact = result.scalar_one_or_none()
            if contact is None:
                await _arrive(False)
                return await self._deny(
                    run_id, call, agent_config, "no subject binding", start, sub_agent_id
                )
            subject_contact_id = contact.id
            # The subject is the contact's binding, not anything the model passed.
            # For v0.1, the binding is the contact itself (no external record binding yet).

        # 4. Narrow scope (D11) — sub-agent intersection
        # TODO: when sub-agents are implemented, intersect capabilities here.
        # For now, the grant check above is sufficient.

        # 5. Check approval (Ticket 04)
        # Resolve the grant the same way the permission check does —
        # per-tool grant first, then the mcp_server wildcard — so a flag on
        # the server grant actually governs wildcard-covered calls.
        # _grant_for also returns the capability def when capabilities is
        # None (all tools), which carries require_approval itself.
        grant = _grant_for(agent_config, call.name, server_id)
        needs_approval = grant.require_approval if grant else cap.require_approval
        # W3.8: policy provenance recorded on the audit row — which gate
        # path authorized or denied this call. None = no gate applied.
        gate_reason: str | None = None
        if needs_approval and self.restrictions is not None:
            await _arrive(False)
            return await self._deny(
                run_id,
                call,
                agent_config,
                "restricted execution cannot approve actions",
                start,
                sub_agent_id,
            )
        # Approval bypass — global flag (env/persisted) OR this agent's own
        # yolo_mode. agent_config is always the parent AgentConfig, so the
        # flag also covers the agent's sub-agent calls.
        delegated = getattr(agent_config, "autonomy_mode", "standard") == "delegated"
        mandatory_gate = delegated and _requires_mandatory_review(cap)
        # W3.5: an agent-requested review adds a gate for covered calls —
        # it can never remove one, and the review tool itself is exempt.
        agent_review = call.name != "agent_request_review" and (
            approval_registry.review_requested(run_id, call.name)
        )
        if mandatory_gate:
            # Delegated mandatory review — fires for every mandatory-effects
            # or egress call even when the grant did not set
            # require_approval (e.g. run_subagent). Only an explicit
            # operator decision releases it: session allowlist, schedule
            # auto-approve, test auto-resolve, yolo and channel
            # auto_approve are all skipped; a channel "deny" policy still
            # denies because it is an operator prohibition, not a prompt
            # shortcut.
            if getattr(session, "channel", None):
                policy = getattr(self, "_channel_approval_policy", None)
                if policy is None:
                    policy = await self._resolve_channel_policy(session, agent_config)
                if policy == "deny":
                    await _arrive(False)
                    return await self._deny(
                        run_id,
                        call,
                        agent_config,
                        "denied by channel approval policy (deny)",
                        start,
                        sub_agent_id,
                        gate_reason="channel_deny",
                    )
            gate_reason = "delegated_mandatory"
            if getattr(self, "_is_test_run", False):
                # Headless test run — nobody can answer. Record an honest
                # test-attributed approval as evidence instead of parking
                # the run forever; it never counts as a human decision.
                await self._record_test_approval(call, run_id, sub_agent_id)
            else:
                approval_result = await self._await_approval(
                    call=call,
                    run_id=run_id,
                    agent_config=agent_config,
                    session_id=session.id,
                    event_emitter=event_emitter,
                    approval_batch=approval_batch,
                    sub_agent_id=sub_agent_id,
                    allow_session_grant=False,
                    gate_reason="delegated_mandatory",
                )
                if approval_result != "approved":
                    await _arrive(False)
                    return await self._deny_decision(
                        run_id,
                        call,
                        agent_config,
                        approval_result,
                        start,
                        sub_agent_id,
                        gate_reason="delegated_mandatory",
                    )
        elif needs_approval and delegated and not agent_review:
            # Delegated routine call — proceeds without a prompt inside the
            # delegated scope. A channel "deny" policy is still a hard
            # prohibition and denies here too.
            if getattr(session, "channel", None):
                policy = getattr(self, "_channel_approval_policy", None)
                if policy is None:
                    policy = await self._resolve_channel_policy(session, agent_config)
                if policy == "deny":
                    await _arrive(False)
                    return await self._deny(
                        run_id,
                        call,
                        agent_config,
                        "denied by channel approval policy (deny)",
                        start,
                        sub_agent_id,
                        gate_reason="channel_deny",
                    )
            gate_reason = "delegated_routine"
        elif (needs_approval or agent_review) and not (
            settings.yolo_mode or getattr(agent_config, "yolo_mode", False)
        ):
            # External channel sessions use a configurable approval policy
            # (v0.1.3: replaces the hardcoded channel bypass).
            if getattr(session, "channel", None):
                policy = getattr(self, "_channel_approval_policy", None)
                if policy is None:
                    # Look up the policy from the channel config in the DB
                    policy = await self._resolve_channel_policy(session, agent_config)

                if policy == "auto_approve" or (
                    policy == "operator"
                    and approval_registry.is_session_approved(session.id, call.name, call.args)
                ):
                    # auto_approve policy, or the operator's session
                    # allowlist covers this call — skip the prompt.
                    gate_reason = (
                        "channel_auto_approve" if policy == "auto_approve" else "session_allowlist"
                    )
                elif policy == "deny":
                    await _arrive(False)
                    return await self._deny(
                        run_id,
                        call,
                        agent_config,
                        "denied by channel approval policy (deny)",
                        start,
                        sub_agent_id,
                        gate_reason="channel_deny",
                    )
                elif policy == "operator":
                    # Create a pending approval for the dashboard operator
                    gate_reason = (
                        "agent_review" if agent_review and not needs_approval else "operator_review"
                    )
                    approval_result = await self._await_approval(
                        call=call,
                        run_id=run_id,
                        agent_config=agent_config,
                        session_id=session.id,
                        event_emitter=event_emitter,
                        approval_batch=approval_batch,
                        sub_agent_id=sub_agent_id,
                        gate_reason=gate_reason,
                    )
                    if approval_result != "approved":
                        await _arrive(False)
                        return await self._deny_decision(
                            run_id,
                            call,
                            agent_config,
                            approval_result,
                            start,
                            sub_agent_id,
                            gate_reason=gate_reason,
                        )
                else:
                    # Unknown or missing policy — default to deny for safety
                    await _arrive(False)
                    return await self._deny(
                        run_id,
                        call,
                        agent_config,
                        "denied by channel approval policy (default: deny)",
                        start,
                        sub_agent_id,
                        gate_reason="channel_deny",
                    )
            # Check session-scoped allowlist first — if the operator previously
            # approved this exact capability+args with "remember for this session",
            # skip the approval gate.
            elif approval_registry.is_session_approved(session.id, call.name, call.args):
                gate_reason = "session_allowlist"
            elif call.name in getattr(self, "_schedule_auto_approve", ()):
                # W8: a schedule may pre-approve capabilities inside the agent
                # ceiling — the permission check above already ran; only the
                # operator prompt is skipped.
                gate_reason = "schedule_auto_approve"
            elif getattr(self, "_is_test_run", False):
                # Scripted test runs are headless — an approval prompt would
                # park the run forever. Auto-approve (the ceiling check above
                # still applies) and keep going.
                gate_reason = "test_run"
            else:
                gate_reason = (
                    "agent_review" if agent_review and not needs_approval else "operator_review"
                )
                approval_result = await self._await_approval(
                    call=call,
                    run_id=run_id,
                    agent_config=agent_config,
                    session_id=session.id,
                    event_emitter=event_emitter,
                    approval_batch=approval_batch,
                    sub_agent_id=sub_agent_id,
                    gate_reason=gate_reason,
                )
                if approval_result != "approved":
                    # Not approved — rejected, expired, cancelled or the run
                    # died while the decision was pending.
                    await _arrive(False)
                    return await self._deny_decision(
                        run_id,
                        call,
                        agent_config,
                        approval_result,
                        start,
                        sub_agent_id,
                        gate_reason=gate_reason,
                    )
                # Approved — continue to execution
        elif needs_approval or agent_review:
            # yolo_mode (global or per-agent) skipped every prompt above.
            gate_reason = "yolo_bypass"

        await _arrive(True)

        # 5b. Handle elicitation — agent.ask_user is intercepted here.
        # It has no execute function; the mediator pauses the run and waits
        # for the user to respond via the elicitation API.
        if call.name == "agent_ask_user":
            return await self._handle_elicitation(
                run_id, call, agent_config, session, start, sub_agent_id
            )

        # 5c. Agent-requested review — records a run-scoped gate for covered
        # capabilities. It has no execute function; it only ever ADDS a
        # prompt, never removes one.
        if call.name == "agent_request_review":
            return await self._handle_review_request(
                run_id, call, agent_config, start, sub_agent_id
            )

        # 6. Handle MCP tool calls — resolve binding, inject credentials, forward
        if cap.kind == "mcp_tool":
            return await self._execute_mcp_tool(
                call=call,
                cap=cap,
                agent_config=agent_config,
                session=session,
                run_id=run_id,
                subject_contact_id=subject_contact_id,
                start=start,
                sub_agent_id=sub_agent_id,
                gate_reason=gate_reason,
            )

        # 7. Execute under timeout
        # (The harness emits the 'running' state before calling mediate)

        # For run_subagent, inject the parent context so the sub-agent can
        # run through the same harness with the parent's model, workspace, etc.
        # call_id/sub_agent_id correlation is available to every tool;
        # capabilities that record provenance (artifacts, terminal, sources)
        # read it from kwargs.
        extra_kwargs: dict[str, Any] = {
            "call_id": call.id,
            "sub_agent_id": sub_agent_id,
        }
        if self.restrictions is not None:
            if call.name in (
                "read_file",
                "write_file",
                "edit_file",
                "skills_load",
                "skills_read_resource",
            ):
                extra_kwargs["skill_edits"] = self.restrictions.skill_edits
            if call.name == "search_history":
                extra_kwargs["history_scope"] = self.restrictions.history_scope
        if call.name == "run_subagent":
            extra_kwargs["parent_config"] = agent_config
            extra_kwargs["_spawn_context"] = getattr(self, "_spawn_context", {})

        # For memory capabilities, inject db + agent_id + contact_id + run_id
        # (subject-scoped caps get contact_id from the session — D10)
        # Also inject the db_lock so memory tools serialize their flushes
        # with the mediator's audit record writes (prevents "Session is
        # already flushing" when asyncio.gather runs tools concurrently).
        if cap.kind == "memory" or call.name in (
            "doc_list",
            "doc_search",
            "doc_inspect",
            "doc_query_rows",
            "web_search",
            "web_fetch",
        ):
            extra_kwargs["db"] = self.db
            extra_kwargs["agent_id"] = agent_config.id
            extra_kwargs["run_id"] = run_id
            extra_kwargs["session_id"] = getattr(session, "id", None)
            extra_kwargs["agent_config"] = agent_config
            extra_kwargs["db_lock"] = getattr(self, "_db_lock", None)
            extra_kwargs["session_channel"] = getattr(session, "channel", None)
            if cap.subject_scoped:
                extra_kwargs["contact_id"] = subject_contact_id

        # For skill capabilities, inject agent_id + db + run_id — resolution
        # is DB-backed and governed scopes load via the run's pinned revs.
        # skills_usage additionally gets the subject scope (its evidence is
        # the caller's own conversation) and the write lock skills_load
        # takes when persisting an activation.
        if call.name in ("skills_list", "skills_load", "skills_read_resource", "skills_usage"):
            extra_kwargs["agent_id"] = agent_config.id
            extra_kwargs["db"] = self.db
            extra_kwargs["run_id"] = getattr(self, "_parent_run_id", None) or run_id
            extra_kwargs["db_lock"] = getattr(self, "_db_lock", None)
            extra_kwargs["session_id"] = getattr(session, "id", None)
            extra_kwargs["contact_id"] = subject_contact_id

        # Browser tools: ownership scope (agent/session/run) so a browser
        # session can only be driven by the run that opened it; db is
        # injected for named-profile lookup on browser_open.
        if call.name.startswith("browser_"):
            extra_kwargs["agent_id"] = agent_config.id
            extra_kwargs["run_id"] = run_id
            extra_kwargs["session_id"] = getattr(session, "id", None)
            extra_kwargs["db"] = self.db
            extra_kwargs["trigger"] = trigger

        # Terminal tools: registry + ownership scope (agent/session/run) so a
        # terminal can only be read or closed by the run that started it.
        if call.name in ("terminal", "read_terminal", "close_terminal"):
            from ..terminal.registry import terminal_registry

            extra_kwargs["terminal_registry"] = terminal_registry
            extra_kwargs["db"] = self.db
            extra_kwargs["db_lock"] = getattr(self, "_db_lock", None)
            extra_kwargs["agent_id"] = agent_config.id
            extra_kwargs["run_id"] = run_id
            extra_kwargs["session_id"] = getattr(session, "id", None)

        # Schedule tools (W5): DB + agent scope + run provenance. Mutations
        # additionally carry the trigger so scheduled/delegated contexts are
        # already denied upstream; the tool re-verifies agent ownership.
        if call.name.startswith("schedule_"):
            extra_kwargs["db"] = self.db
            extra_kwargs["agent_id"] = agent_config.id
            extra_kwargs["agent_config"] = agent_config
            extra_kwargs["run_id"] = run_id
            extra_kwargs["session_id"] = getattr(session, "id", None)
            extra_kwargs["db_lock"] = getattr(self, "_db_lock", None)
            extra_kwargs["session_channel"] = getattr(session, "channel", None)
            extra_kwargs["trigger"] = trigger

        # Artifact tools: DB + provenance (run/message linkage on revisions).
        if call.name.startswith(("artifact_", "media_", "image_")):
            extra_kwargs["db"] = self.db
            extra_kwargs["agent_id"] = agent_config.id
            extra_kwargs["run_id"] = run_id
            extra_kwargs["call_id"] = call.id
            if call.name.startswith(("media_", "image_")):
                extra_kwargs["session_id"] = getattr(session, "id", None)
                extra_kwargs["sub_agent_id"] = sub_agent_id

        if call.name in ("capabilities_search", "capabilities_load"):
            extra_kwargs["capability_catalog"] = capability_catalog

        if call.name in ("read_file", "doc_search", "doc_inspect", "browser_observe"):
            extra_kwargs["supports_vision"] = self.supports_vision

        # Bound tools: the operator-approved destination is the admission-time
        # resolution. A mid-approval rebind of a model tool is an incompatible
        # change — fail honestly instead of executing against a provider the
        # operator never approved. Frozen options ride into the tool.
        if admitted_binding is not None:
            async with self._db_lock:
                current = await resolve_binding(self.db, binding_key)
            if not current.ready or current.identity != admitted_binding.identity:
                await _arrive(False)
                return await self._deny(
                    run_id,
                    call,
                    agent_config,
                    f"{admitted_binding.spec.title} binding changed "
                    "while the call was pending — retry",
                    start,
                    sub_agent_id,
                )
            extra_kwargs["tool_options"] = admitted_binding.options
            extra_kwargs["tool_binding"] = admitted_binding

        try:
            result = await cap.execute(
                args=call.args,
                workspace_path=self.workspace_path,
                sandbox_mode=self.sandbox_mode,
                **extra_kwargs,
            )
            elapsed = int((time.monotonic() - start) * 1000)

            # Some existing tools can request provider-native content (for
            # example, an image returned by read_file). Keep that payload out
            # of the UI and audit record; it is only for the next model call.
            model_content = None
            if isinstance(result, dict):
                model_content = result.pop("_model_content", None)

            # 8. Write audit record
            audit = AuditRecord(
                id=str(uuid.uuid4()),
                run_id=run_id,
                agent_id=agent_config.id,
                sub_agent_id=sub_agent_id,
                call_id=call.id,
                capability_name=call.name,
                subject_contact_id=subject_contact_id,
                allowed=True,
                outcome="ok",
                denied_reason=None,
                gate_reason=gate_reason,
                cost=0.0,
                latency_ms=elapsed,
                args=json.dumps(call.args),
                result=json.dumps(result) if result else None,
            )
            await self._write_audit(audit)

            return SyscallResult(
                output=result,
                allowed=True,
                cost=0.0,
                latency_ms=elapsed,
                audit_id=audit.id,
                model_content=model_content,
            )
        except asyncio.CancelledError:
            # The run was stopped mid-call — audit the interruption, then let
            # the cancellation propagate so the task actually stops.
            await self._record_outcome(
                run_id,
                call,
                agent_config,
                subject_contact_id,
                outcome="interrupted",
                start=start,
                sub_agent_id=sub_agent_id,
                gate_reason=gate_reason,
            )
            raise
        except Exception as e:
            elapsed = int((time.monotonic() - start) * 1000)
            status = "timeout" if isinstance(e, (TimeoutError, asyncio.TimeoutError)) else "error"
            audit = AuditRecord(
                id=str(uuid.uuid4()),
                run_id=run_id,
                agent_id=agent_config.id,
                sub_agent_id=sub_agent_id,
                call_id=call.id,
                capability_name=call.name,
                subject_contact_id=subject_contact_id,
                allowed=False,
                outcome=status,
                denied_reason=f"execution error: {e}",
                gate_reason=gate_reason,
                cost=0.0,
                latency_ms=elapsed,
                args=json.dumps(call.args),
            )
            await self._write_audit(audit)
            return SyscallResult(
                output=None,
                allowed=False,
                denied_reason=f"execution error: {e}",
                cost=0.0,
                latency_ms=elapsed,
                status=status,
            )

    async def _execute_mcp_tool(
        self,
        call: ToolCall,
        cap: Any,
        agent_config: AgentConfig,
        session: Any,
        run_id: str,
        subject_contact_id: str | None,
        start: float,
        sub_agent_id: str | None,
        gate_reason: str | None = None,
    ) -> SyscallResult:
        """Execute an MCP tool call — resolve binding, inject creds, forward."""
        import json as _json

        from ..mcp import binding as mcp_binding
        from ..mcp import credentials as mcp_creds
        from ..mcp import registry as mcp_registry

        # Resolve the capability name → (server_id, tool_name)
        mapping = mcp_registry._tool_map.get(call.name)
        if mapping is None:
            return await self._deny(
                run_id, call, agent_config, "MCP tool not registered", start, sub_agent_id
            )
        server_id, tool_name = mapping

        # Look up the server config to check if it needs credentials
        server_result = await self.db.execute(select(McpServer).where(McpServer.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            return await self._deny(
                run_id, call, agent_config, "MCP server config not found", start, sub_agent_id
            )
        if not server.enabled:
            return await self._deny(
                run_id, call, agent_config, "MCP server is disabled", start, sub_agent_id
            )
        tool_filter = _json.loads(server.tool_filter) if server.tool_filter is not None else None
        if tool_filter is not None and tool_name not in tool_filter:
            return await self._deny(
                run_id, call, agent_config, "MCP tool is filtered", start, sub_agent_id
            )

        # For servers that need credentials (env_template or headers), resolve
        # the subject binding to get the decrypted credential.
        # For no-auth servers (no env_template, no headers), skip the binding.
        needs_creds = bool(server.env_template) or bool(server.headers)

        if needs_creds:
            if subject_contact_id is None:
                return await self._deny(
                    run_id,
                    call,
                    agent_config,
                    "no subject binding (MCP tools require a Contact)",
                    start,
                    sub_agent_id,
                )

            resolved = await mcp_binding.resolve_binding(self.db, subject_contact_id, server_id)
            if resolved is None:
                return await self._deny(
                    run_id,
                    call,
                    agent_config,
                    "no MCP server binding for this Contact",
                    start,
                    sub_agent_id,
                )
            _binding, _server, cred = resolved

            # Decrypt the credential
            cred_value = mcp_creds.decrypt_credential(cred)

            # Render env/headers templates with the credential
            env_template = _json.loads(server.env_template) if server.env_template else {}
            headers_template = _json.loads(server.headers) if server.headers else {}
            env, headers = mcp_creds.inject_credential(env_template, headers_template, cred_value)
        else:
            env = {}
            headers = {}

        # Forward the call through the MCP client
        try:
            result = await mcp_registry.execute_mcp_tool(
                call.name, call.args, env=env, headers=headers
            )
            elapsed = int((time.monotonic() - start) * 1000)

            # Write audit record
            audit = AuditRecord(
                id=str(uuid.uuid4()),
                run_id=run_id,
                agent_id=agent_config.id,
                sub_agent_id=sub_agent_id,
                call_id=call.id,
                capability_name=call.name,
                subject_contact_id=subject_contact_id,
                allowed=True,
                outcome="ok",
                denied_reason=None,
                gate_reason=gate_reason,
                cost=0.0,
                latency_ms=elapsed,
                args=json.dumps(call.args),
                result=json.dumps(result) if result else None,
            )
            await self._write_audit(audit)

            return SyscallResult(
                output=result,
                allowed=True,
                cost=0.0,
                latency_ms=elapsed,
                audit_id=audit.id,
            )
        except asyncio.CancelledError:
            await self._record_outcome(
                run_id,
                call,
                agent_config,
                subject_contact_id,
                outcome="interrupted",
                start=start,
                sub_agent_id=sub_agent_id,
                gate_reason=gate_reason,
            )
            raise
        except Exception as e:
            elapsed = int((time.monotonic() - start) * 1000)
            # An MCP failure is not a denial — record it as error/timeout.
            status = "timeout" if isinstance(e, (TimeoutError, asyncio.TimeoutError)) else "error"
            audit = AuditRecord(
                id=str(uuid.uuid4()),
                run_id=run_id,
                agent_id=agent_config.id,
                sub_agent_id=sub_agent_id,
                call_id=call.id,
                capability_name=call.name,
                subject_contact_id=subject_contact_id,
                allowed=False,
                outcome=status,
                denied_reason=f"MCP tool error: {e}",
                gate_reason=gate_reason,
                cost=0.0,
                latency_ms=elapsed,
                args=json.dumps(call.args),
                result=json.dumps({"error": str(e)}),
            )
            await self._write_audit(audit)
            return SyscallResult(
                output={"error": f"MCP tool error: {e}"},
                allowed=False,
                denied_reason=f"MCP tool error: {e}",
                cost=0.0,
                latency_ms=elapsed,
                status=status,
            )

    def _schedule_decision_reminders(
        self,
        pending_event: asyncio.Event,
        offsets: list[float],
        *,
        notification_type: str,
        title: str,
        message: str,
        action_path: str,
        entity_id: str,
        agent_id: str,
    ) -> asyncio.Task | None:
        """Bounded re-notifications while a decision waits (W1.6).

        At most ``len(offsets)`` reminders, each on its own session; the
        caller cancels the task the moment the decision resolves, so a
        resolved wait never emits a stale reminder.
        """
        if not offsets:
            return None

        async def _loop() -> None:
            from ..db import async_session_factory

            elapsed = 0.0
            for offset in offsets:
                await asyncio.sleep(offset - elapsed)
                elapsed = offset
                if pending_event.is_set():
                    return
                try:
                    async with async_session_factory() as remind_session:
                        await create_notification(
                            remind_session,
                            notification_type=notification_type,
                            severity="warning",
                            title=title,
                            message=message,
                            action_path=action_path,
                            entity_id=entity_id,
                            entity_type="run",
                            agent_id=agent_id,
                        )
                        await remind_session.commit()
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to persist %s notification", notification_type
                    )

        return asyncio.create_task(_loop())

    async def _persist_decision(
        self,
        approval_id: str,
        *,
        status: str,
        decided_by: str,
    ) -> None:
        """Write a non-operator approval decision on its own session.

        Pending-only conditional update — an operator decision that landed
        first always wins; this can never overwrite it.
        """
        from ..db import async_session_factory, retry_locked_transaction

        async with async_session_factory() as session:

            async def _write() -> None:
                await resolve_approval(
                    session,
                    approval_id,
                    status=status,
                    decided_by=decided_by,
                )
                await session.commit()

            await retry_locked_transaction(
                _write, session, f"persist_approval_decision:{approval_id}"
            )

    async def _record_test_approval(
        self,
        call: ToolCall,
        run_id: str,
        sub_agent_id: str | None,
    ) -> None:
        """Persist an approved/test ApprovalRequest for a mandatory-gate
        call in a headless test run.

        The delegated mandatory gate still fires — this records the
        decision honestly (decided_by="test") as audit evidence instead of
        parking on a prompt nobody can answer. It never counts as a human
        approval.
        """
        from ..db import async_session_factory, retry_locked_transaction

        approval_id = str(uuid.uuid4())
        wait_policy, deadline_iso = snapshot_wait_policy(settings.hitl_timeout)
        approval = ApprovalRequest(
            id=approval_id,
            run_id=run_id,
            call_id=call.id,
            sub_agent_id=sub_agent_id,
            capability_name=call.name,
            args=json.dumps(call.args),
            status="approved",
            decided_by="test",
            decided_at=datetime.now(UTC),
            wait_policy=wait_policy,
            deadline_at=datetime.fromisoformat(deadline_iso) if deadline_iso else None,
            gate_reason="delegated_mandatory",
        )
        async with async_session_factory() as session:

            async def _write() -> None:
                session.add(approval)
                await session.commit()

            await retry_locked_transaction(_write, session, f"create_approval:{approval_id}")

    async def _persist_elicitation_decision(
        self,
        elicitation_id: str,
        *,
        status: str,
        responded_by: str,
        response: str | None = None,
    ) -> None:
        """Write an elicitation terminal state on its own session.

        Pending-only conditional update — an operator answer committed first
        always wins; this can never overwrite it.
        """
        from ..db import async_session_factory, retry_locked_transaction
        from .decision_lifecycle import resolve_elicitation

        async with async_session_factory() as session:

            async def _write() -> None:
                await resolve_elicitation(
                    session,
                    elicitation_id,
                    status=status,
                    response=response,
                    responded_by=responded_by,
                )
                await session.commit()

            await retry_locked_transaction(
                _write, session, f"persist_elicitation_decision:{elicitation_id}"
            )

    async def _deny_decision(
        self,
        run_id: str,
        call: ToolCall,
        agent_config: AgentConfig,
        decision: str,
        start: float,
        sub_agent_id: str | None = None,
        gate_reason: str | None = None,
    ) -> SyscallResult:
        """Deny a gated call with an audit outcome matching the decision.

        rejected → denied, expired → expired, cancelled/interrupted →
        interrupted. The reason names the actual terminal state so the
        audit trail never claims an operator rejected what they never saw.
        """
        reason = {
            "rejected": "approval denied by operator",
            "expired": "approval expired — no decision before the deadline",
            "cancelled": "run stopped while awaiting approval",
            "interrupted": "run ended before the approved action executed",
        }.get(decision, f"approval {decision}")
        outcome = {
            "rejected": "denied",
            "expired": "expired",
        }.get(decision, "interrupted")
        elapsed = int((time.monotonic() - start) * 1000)
        audit = AuditRecord(
            id=str(uuid.uuid4()),
            run_id=run_id,
            agent_id=agent_config.id,
            sub_agent_id=sub_agent_id,
            call_id=call.id,
            capability_name=call.name,
            allowed=False,
            outcome=outcome,
            denied_reason=reason,
            gate_reason=gate_reason,
            cost=0.0,
            latency_ms=elapsed,
            args=json.dumps(call.args),
        )
        await self._write_audit(audit)
        return SyscallResult(
            output=None,
            allowed=False,
            denied_reason=reason,
            cost=0.0,
            latency_ms=elapsed,
            status=outcome,
        )

    async def _deny(
        self,
        run_id: str,
        call: ToolCall,
        agent_config: AgentConfig,
        reason: str,
        start: float,
        sub_agent_id: str | None = None,
        gate_reason: str | None = None,
    ) -> SyscallResult:
        elapsed = int((time.monotonic() - start) * 1000)
        audit = AuditRecord(
            id=str(uuid.uuid4()),
            run_id=run_id,
            agent_id=agent_config.id,
            sub_agent_id=sub_agent_id,
            call_id=call.id,
            capability_name=call.name,
            allowed=False,
            outcome="denied",
            denied_reason=reason,
            gate_reason=gate_reason,
            cost=0.0,
            latency_ms=elapsed,
            args=json.dumps(call.args),
        )
        await self._write_audit(audit)
        return SyscallResult(
            output=None,
            allowed=False,
            denied_reason=reason,
            cost=0.0,
            latency_ms=elapsed,
            status="denied",
        )

    async def _record_outcome(
        self,
        run_id: str,
        call: ToolCall,
        agent_config: AgentConfig,
        subject_contact_id: str | None,
        *,
        outcome: str,
        start: float,
        sub_agent_id: str | None = None,
        gate_reason: str | None = None,
    ) -> None:
        """Write an audit row for a call that ended without a result.

        Used for interruptions (run cancelled mid-call). Best-effort — a
        failing audit write must never swallow the cancellation.
        """
        elapsed = int((time.monotonic() - start) * 1000)
        try:
            audit = AuditRecord(
                id=str(uuid.uuid4()),
                run_id=run_id,
                agent_id=agent_config.id,
                sub_agent_id=sub_agent_id,
                call_id=call.id,
                capability_name=call.name,
                subject_contact_id=subject_contact_id,
                allowed=False,
                outcome=outcome,
                denied_reason=None,
                gate_reason=gate_reason,
                cost=0.0,
                latency_ms=elapsed,
                args=json.dumps(call.args),
            )
            await self._write_audit(audit)
        except Exception:
            logging.getLogger(__name__).debug(
                "Could not record %s outcome for %s", outcome, call.name
            )

    async def _resolve_channel_policy(self, session: Any, agent_config: AgentConfig) -> str:
        """Look up the approval policy for the session's channel.

        Returns one of: auto_approve, operator, deny.
        Defaults to deny if no channel config is found.
        """
        channel = getattr(session, "channel", None)
        if not channel:
            return "operator"  # Dashboard sessions use normal approval
        if channel == "room":
            # Rooms are operator-facing surfaces — approval-required tools
            # wait for the same dashboard operator, never auto-approve or
            # silently deny like an unconfigured external channel.
            return "operator"

        from ..models.channel_config import ChannelConfig

        try:
            async with self._db_lock:
                result = await self.db.execute(
                    select(ChannelConfig).where(
                        ChannelConfig.platform == channel,
                        ChannelConfig.agent_id == agent_config.id,
                    )
                )
                config = result.scalar_one_or_none()
                if config and config.approval_policy:
                    return config.approval_policy
        except Exception:
            pass

        # Default to deny for safety if no config is found
        return "deny"

    async def _await_approval(
        self,
        call: ToolCall,
        run_id: str,
        agent_config: AgentConfig,
        session_id: str,
        event_emitter: Any = None,
        approval_batch: Any = None,
        sub_agent_id: str | None = None,
        allow_session_grant: bool = True,
        gate_reason: str | None = None,
    ) -> str:
        """Create an ApprovalRequest, emit pending_approval, and block until decided.

        Returns the terminal decision: "approved", "rejected", "expired",
        "cancelled" or "interrupted" (approved but the run died first).
        If the operator chose "remember for this session," the
        capability+args is added to the session allowlist so subsequent
        identical calls skip the gate. ``allow_session_grant=False``
        (delegated mandatory review) disables that self-resolve — only an
        explicit operator decision on this exact request releases it.
        """
        approval_id = str(uuid.uuid4())
        wait_policy, deadline_iso = snapshot_wait_policy(settings.hitl_timeout)
        deadline_at = datetime.fromisoformat(deadline_iso) if deadline_iso else None
        approval = ApprovalRequest(
            id=approval_id,
            run_id=run_id,
            call_id=call.id,
            sub_agent_id=sub_agent_id,
            capability_name=call.name,
            args=json.dumps(call.args),
            status="pending",
            wait_policy=wait_policy,
            deadline_at=deadline_at,
            gate_reason=gate_reason,
        )
        # Register the waiter BEFORE persisting the row — a committed pending
        # row must always have a live waiter, or the respond endpoint would
        # accept an answer nothing can receive. Cleaned up if persist fails.
        pending = approval_registry.register(
            approval_id,
            session_id=session_id,
            capability=call.name,
            args=call.args,
        )
        # Use a separate session to avoid "Session is already flushing" errors
        # when the event emitter's persistence layer triggers a flush concurrently.
        # Also commit the main session to release any pending write lock
        # so the separate session can write the approval request.
        from ..db import async_session_factory, retry_locked_transaction

        async with self._db_lock:
            await self.db.commit()

        try:
            async with async_session_factory() as session:

                async def _persist_approval() -> None:
                    session.add(approval)
                    await session.commit()

                await retry_locked_transaction(
                    _persist_approval,
                    session,
                    f"create_approval:{approval_id}",
                )
        except Exception:
            approval_registry.cleanup(approval_id)
            raise
        # A "remember" grant may have landed while this approval row was
        # being persisted — the sibling sweep already ran, so re-check the
        # allowlist and self-resolve instead of parking on a stale prompt.
        # Mandatory review disables this: session grants never release it.
        if allow_session_grant and approval_registry.is_session_approved(
            session_id, call.name, call.args
        ):
            approval_registry.resolve(approval_id, "approved", "session_allowlist")

        # Emit pending_approval event so the frontend shows approve/deny buttons
        if event_emitter:
            result_emit = event_emitter(
                "tool_call",
                {
                    "id": call.id,
                    "capability": call.name,
                    "args": call.args,
                    "status": "pending_approval",
                    "approval_id": approval_id,
                    "approval_batch_id": approval_batch.id if approval_batch else None,
                    "approval_batch_size": approval_batch.size if approval_batch else 1,
                    "deadline_at": deadline_iso,
                    "gate_reason": gate_reason,
                },
            )
            if hasattr(result_emit, "__await__"):
                await result_emit

        # Block until the operator decides. Timeout expires the wait — it is
        # never a rejection and never becomes consent. Stop cancels it.
        # Long waits get bounded re-notifications so an absent operator is
        # surfaced again before the deadline, never silently timed out.
        timeout = settings.hitl_timeout
        timed_out = False
        reminder_task = self._schedule_decision_reminders(
            pending.event,
            reminder_offsets(timeout) if timeout > 0 else [],
            notification_type="approval_reminder",
            title="Approval still waiting",
            message=(f"Approval for `{call.name}` is still waiting for your decision."),
            action_path=f"/agents/{agent_config.id}/chat?session={session_id}",
            entity_id=run_id,
            agent_id=agent_config.id,
        )
        try:
            if timeout > 0:
                await asyncio.wait_for(pending.event.wait(), timeout=timeout)
            else:
                await pending.event.wait()
        except TimeoutError:
            timed_out = True
            # Expire, don't reject — the operator never answered.
            approval_registry.resolve(approval_id, "expired", SYSTEM_TIMEOUT)
            if event_emitter:
                result_emit = event_emitter(
                    "tool_call",
                    {
                        "id": call.id,
                        "capability": call.name,
                        "args": call.args,
                        "status": "timeout",
                        "result": {"error": "Approval expired — no decision before the deadline"},
                    },
                )
                if hasattr(result_emit, "__await__"):
                    await result_emit

            # Notify the operator that the approval expired
            try:
                async with async_session_factory() as notify_session:

                    async def _persist_timeout_notification() -> None:
                        await create_notification(
                            notify_session,
                            notification_type="approval_timeout",
                            severity="warning",
                            title="Approval expired",
                            message=(
                                f"Approval for `{call.name}` expired unanswered — "
                                "the run continued without it."
                            ),
                            action_path=f"/agents/{agent_config.id}/chat?session={session_id}",
                            entity_id=run_id,
                            entity_type="run",
                        )
                        await notify_session.commit()

                    await retry_locked_transaction(
                        _persist_timeout_notification,
                        notify_session,
                        f"approval_timeout:{approval_id}",
                    )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to persist approval-timeout notification"
                )
        except asyncio.CancelledError:
            # Run stopped while parked — cancel the decision honestly, then
            # let the cancellation propagate.
            approval_registry.resolve(approval_id, "cancelled", SYSTEM_STOP)
            await self._persist_decision(approval_id, status="cancelled", decided_by=SYSTEM_STOP)
            approval_registry.cleanup(approval_id)
            raise
        finally:
            if reminder_task is not None:
                reminder_task.cancel()

        # Read the decision
        decision = pending.decision or ("expired" if timed_out else "rejected")
        approval_registry.cleanup(approval_id)

        # If approved with "remember for this session", add to session allowlist
        if decision == "approved" and pending.remember:
            approval_registry.remember_approval(
                session_id,
                call.name,
                call.args,
                scope=pending.remember_scope,
                pattern=pending.remember_pattern,
            )
            # Sibling prompts already parked in this session (e.g. parallel
            # web_fetch calls) now match the allowlist — approve them too.
            approval_registry.auto_approve_matching(session_id, pending.decided_by or "system")

        # Update the ApprovalRequest row in a separate session
        # (the approval was created in a separate session above, so we
        # can't update it via self.db which may be mid-flush).
        # The API persists operator decisions before waking this task; this
        # pending-only conditional write covers every other resolver
        # (timeout, stop, session allowlist, test/operator registry calls)
        # and is a no-op when the API already committed — it can never
        # overwrite an operator's decision.
        await self._persist_decision(
            approval_id,
            status=decision,
            decided_by=pending.decided_by
            or (SYSTEM_TIMEOUT if decision == "expired" else "system"),
        )

        # An approved decision never authorizes replay on a dead run — if the
        # run reached a terminal state while the operator was deciding, the
        # approval stays as evidence but the gated call must not execute.
        if decision == "approved":
            from ..models.run import Run

            async with self._db_lock:
                run_row = await self.db.get(Run, run_id)
            if run_row is not None and run_row.status in (
                "completed",
                "failed",
                "stopped",
                "interrupted",
            ):
                return "interrupted"
            if event_emitter:
                result_emit = event_emitter(
                    "tool_call",
                    {
                        "id": call.id,
                        "capability": call.name,
                        "args": call.args,
                        "status": "running",
                        "approval_id": approval_id,
                    },
                )
                if hasattr(result_emit, "__await__"):
                    await result_emit

        return decision

    async def _handle_review_request(
        self,
        run_id: str,
        call: ToolCall,
        agent_config: AgentConfig,
        start: float,
        sub_agent_id: str | None,
    ) -> SyscallResult:
        """Record an agent-requested review gate for this run (W3.5).

        The request only ever ADDS prompts for covered capabilities — it
        cannot remove a gate. Scoped to the run; cleared when the run
        finishes.
        """
        reason = str(call.args.get("reason") or "").strip()
        raw_cap = call.args.get("capability")
        capability = (str(raw_cap).strip() or None) if raw_cap else None
        if not reason:
            return SyscallResult(
                allowed=False,
                status="error",
                denied_reason="agent_request_review requires a non-empty reason",
                latency_ms=int((time.monotonic() - start) * 1000),
            )

        entry = approval_registry.request_review(run_id, reason, capability)
        elapsed = int((time.monotonic() - start) * 1000)
        output = {
            "review_requested": True,
            "reason": reason,
            "scope": "all" if entry["capabilities"] is None else sorted(entry["capabilities"]),
        }
        audit = AuditRecord(
            id=str(uuid.uuid4()),
            run_id=run_id,
            agent_id=agent_config.id,
            sub_agent_id=sub_agent_id,
            call_id=call.id,
            capability_name=call.name,
            allowed=True,
            outcome="ok",
            denied_reason=None,
            cost=0.0,
            latency_ms=elapsed,
            args=json.dumps(call.args),
            result=json.dumps(output),
        )
        await self._write_audit(audit)
        return SyscallResult(output=output, latency_ms=elapsed, audit_id=audit.id)

    async def _handle_elicitation(
        self,
        run_id: str,
        call: ToolCall,
        agent_config: AgentConfig,
        session: Any,
        start: float,
        sub_agent_id: str | None = None,
    ) -> SyscallResult:
        """Handle agent.ask_user — pause the run and wait for user input.

        Creates an ElicitationRequest, emits a clarifying_question event,
        and blocks on an asyncio.Event until the user responds via the API.
        The user's response becomes the tool call result.
        """
        question = call.args.get("question", "")
        raw_options = call.args.get("options")  # list[str] | list[{label, description}]
        multi_select = call.args.get("multi_select", False)

        # Normalize options to [{label, description}] format
        options = None
        if raw_options:
            options = []
            for opt in raw_options:
                if isinstance(opt, str):
                    options.append({"label": opt, "description": ""})
                elif isinstance(opt, dict):
                    options.append(
                        {
                            "label": opt.get("label", ""),
                            "description": opt.get("description", ""),
                        }
                    )

        elicitation_id = str(uuid.uuid4())
        wait_policy, deadline_iso = snapshot_wait_policy(settings.hitl_timeout)
        deadline_at = datetime.fromisoformat(deadline_iso) if deadline_iso else None
        elicitation = ElicitationRequest(
            id=elicitation_id,
            run_id=run_id,
            call_id=call.id,
            sub_agent_id=sub_agent_id,
            question=question,
            options=json.dumps(options) if options else None,
            status="pending",
            wait_policy=wait_policy,
            deadline_at=deadline_at,
        )
        # Register the waiter BEFORE persisting — a committed pending row
        # must always have a live waiter (same rule as approvals).
        from ..db import async_session_factory, retry_locked_transaction

        pending = elicitation_registry.register(elicitation_id)
        try:
            # Use a separate session to avoid "database is locked" errors.
            # Commit the main session first to release any pending write lock.
            async with self._db_lock:
                await self.db.commit()

            async with async_session_factory() as el_session:

                async def _persist_elicitation() -> None:
                    el_session.add(elicitation)
                    await create_notification(
                        el_session,
                        notification_type="elicitation_required",
                        severity="warning",
                        title="Agent needs your input",
                        message=question,
                        action_path=f"/agents/{agent_config.id}/chat?session={session.id}",
                        entity_id=run_id,
                        entity_type="run",
                        agent_id=agent_config.id,
                    )
                    await el_session.commit()

                await retry_locked_transaction(
                    _persist_elicitation,
                    el_session,
                    f"create_elicitation:{elicitation_id}",
                )
        except Exception:
            elicitation_registry.cleanup(elicitation_id)
            raise

        if getattr(self, "_is_test_run", False):
            # Headless test run — nobody can answer. Resolve immediately with
            # the first option (or empty) so the scripted pipeline finishes;
            # the ElicitationRequest row records responded_by="test".
            answer = options[0]["label"] if options else ""
            elicitation_registry.resolve(elicitation_id, answer, "test")

        # Emit clarifying_question event so the frontend shows the question + input
        if self._event_emitter:
            result_emit = self._event_emitter(
                "clarifying_question",
                {
                    "id": elicitation_id,
                    "tool_call_id": call.id,
                    "question": question,
                    "options": options,
                    "multi_select": multi_select,
                    "deadline_at": deadline_iso,
                },
            )
            if hasattr(result_emit, "__await__"):
                await result_emit

        # Also emit a tool_call event so the tool call block shows the question
        if self._event_emitter:
            result_emit = self._event_emitter(
                "tool_call",
                {
                    "id": call.id,
                    "capability": call.name,
                    "args": call.args,
                    "status": "pending_input",
                    "elicitation_id": elicitation_id,
                },
            )
            if hasattr(result_emit, "__await__"):
                await result_emit

        # Block until the user responds. Timeout expires the question
        # unanswered — it must never be persisted as an empty "answer".
        timeout = settings.hitl_timeout
        expired = False
        reminder_task = self._schedule_decision_reminders(
            pending.event,
            reminder_offsets(timeout) if timeout > 0 else [],
            notification_type="elicitation_reminder",
            title="Agent still waiting for input",
            message=question,
            action_path=f"/agents/{agent_config.id}/chat?session={session.id}",
            entity_id=run_id,
            agent_id=agent_config.id,
        )
        try:
            if timeout > 0:
                await asyncio.wait_for(pending.event.wait(), timeout=timeout)
            else:
                await pending.event.wait()
        except TimeoutError:
            expired = True
            elicitation_registry.resolve(elicitation_id, "", SYSTEM_TIMEOUT, resolution="expired")
            if self._event_emitter:
                result_emit = self._event_emitter(
                    "tool_call",
                    {
                        "id": call.id,
                        "capability": call.name,
                        "args": call.args,
                        "status": "expired",
                        "result": {
                            "response": None,
                            "expired": True,
                            "expired_reason": "timeout",
                        },
                    },
                )
                if hasattr(result_emit, "__await__"):
                    await result_emit
        except asyncio.CancelledError:
            # Run stopped while parked — cancel the question honestly.
            elicitation_registry.resolve(elicitation_id, "", SYSTEM_STOP, resolution="cancelled")
            await self._persist_elicitation_decision(
                elicitation_id, status="cancelled", responded_by=SYSTEM_STOP
            )
            elicitation_registry.cleanup(elicitation_id)
            raise
        finally:
            if reminder_task is not None:
                reminder_task.cancel()

        resolution = pending.resolution or "answered"
        response = pending.response or ""
        responded_by = pending.responded_by
        elicitation_registry.cleanup(elicitation_id)

        # Persist the terminal state — pending-only, so an operator answer
        # that already committed always wins over this write. For "answered"
        # the API already persisted; this covers the is_test path and any
        # resolution that bypassed the endpoint.
        if resolution == "answered":
            await self._persist_elicitation_decision(
                elicitation_id,
                status="answered",
                response=response,
                responded_by=responded_by or "unknown",
            )
        elif resolution == "expired":
            await self._persist_elicitation_decision(
                elicitation_id,
                status="expired",
                responded_by=SYSTEM_TIMEOUT,
            )
        elif resolution == "cancelled":
            await self._persist_elicitation_decision(
                elicitation_id,
                status="cancelled",
                responded_by=pending.responded_by or SYSTEM_STOP,
            )

        # Emit tool_call terminal event
        if self._event_emitter and not expired:
            result_emit = self._event_emitter(
                "tool_call",
                {
                    "id": call.id,
                    "capability": call.name,
                    "args": call.args,
                    "status": "complete",
                    "result": {"response": response},
                },
            )
            if hasattr(result_emit, "__await__"):
                await result_emit

        elapsed = int((time.monotonic() - start) * 1000)

        # Write audit record — an expired question is not a successful answer.
        audit = AuditRecord(
            id=str(uuid.uuid4()),
            run_id=run_id,
            agent_id=agent_config.id,
            sub_agent_id=sub_agent_id,
            call_id=call.id,
            capability_name=call.name,
            allowed=True,
            outcome="expired" if expired else "ok",
            denied_reason=None,
            cost=0.0,
            latency_ms=elapsed,
            args=json.dumps(call.args),
            result=json.dumps(
                {"response": response, "expired": True} if expired else {"response": response}
            ),
        )
        await self._write_audit(audit)

        return SyscallResult(
            output=(
                {"response": None, "expired": True, "expired_reason": "timeout"}
                if expired
                else {"response": response}
            ),
            allowed=True,
            denied_reason=None,
            cost=0.0,
            latency_ms=elapsed,
        )


# Keep the old name for backward compatibility with existing code
StubSyscallHandler = SyscallHandler
