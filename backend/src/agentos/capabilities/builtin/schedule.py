"""Conversational schedule capabilities (v0.2.7 W5).

Opt-in only: agents with ``capabilities=None`` never receive these —
each requires an explicit CapabilityGrant (see catalog._OPT_IN_CAPABILITY_NAMES).

Reads (list/get/preview/propose) are effect=read. Mutations that delegate
future autonomous action declare ``authority_grant`` — a mandatory-review
effect under delegated autonomy, so exact operator confirmation can never
be skipped by yolo, allowlists, schedule auto-approve or test runs.
Pause declares workspace_write and needs no approval (it only reduces
future work); resume re-arms missed work, so it is gated like create.

Tools reuse ``agentos.scheduler`` directly — the same service the
operator API calls. No HTTP hop, no duplicated scheduling logic.
Mutations are proposal-bound: ``schedule_propose`` normalizes + validates
and returns a canonical proposal with a payload hash; mutation tools
accept only that exact proposal, re-verify the hash, re-check revision
freshness at execute time, and record a durable ``ScheduleMutation``
receipt in the same transaction so retries deduplicate honestly.
"""

from ..registry import CapabilityDef, registry
from ..tools import schedule as schedule_tools


def _proposal_schema() -> dict:
    return {
        "type": "object",
        "description": (
            "The exact proposal object returned by schedule_propose, "
            "passed back unchanged. The payload hash is verified; an "
            "altered proposal is rejected."
        ),
    }


def register() -> None:
    registry.register(
        CapabilityDef(
            name="schedule_list",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "List this agent's schedules — user-created recurring work "
                "only (managed heartbeat projections are excluded). Returns "
                "id, name, enabled, trigger, next_fire_at, last status and "
                "revision number for each."
            ),
            parameters_schema={"type": "object", "properties": {}},
            execute=schedule_tools.schedule_list,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_get",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "Inspect one of this agent's schedules: full config, next "
                "occurrence preview, policies/limits and recent occurrence "
                "statuses (completed/failed/skipped/retried)."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "schedule_id": {"type": "string", "description": "Schedule id"},
                },
                "required": ["schedule_id"],
            },
            execute=schedule_tools.schedule_get,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_preview",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "Preview the next fire instants (UTC) for a trigger spec — "
                "once {at}, interval {every_seconds >= 60}, or cron "
                "{cron, timezone IANA}. Read-only: persists nothing and "
                "grants nothing. Use before proposing so the user sees "
                "exactly when work will run."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "trigger": {
                        "type": "object",
                        "description": (
                            "{kind: once|interval|cron, at?: ISO datetime, "
                            "every_seconds?: seconds, cron?: expression, "
                            "timezone?: IANA name}"
                        ),
                    },
                    "count": {"type": "integer", "description": "Instants to show (max 50)"},
                },
                "required": ["trigger"],
            },
            execute=schedule_tools.schedule_preview,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_propose",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "Normalize and validate a schedule change into a canonical "
                "proposal — exact trigger/timezone, task, policies, "
                "auto_approve scope, limits, next-occurrence preview and an "
                "honest readiness note. Persists NOTHING and activates "
                "NOTHING. For update/resume pass schedule_id and "
                "expected_revision (the revision_number from schedule_get); "
                "resume also reports the missed-work window the resume "
                "policy would materialize. Show the proposal to the user, "
                "then call the matching mutation tool with it."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": ["create", "update", "resume"],
                        "description": "Which mutation this proposal is for",
                    },
                    "schedule_id": {"type": "string"},
                    "expected_revision": {
                        "type": "integer",
                        "description": "Current revision_number — required for update/resume",
                    },
                    "name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                    "trigger": {"type": "object"},
                    "task_prompt": {
                        "type": "string",
                        "description": "What each occurrence should do",
                    },
                    "policies": {
                        "type": "object",
                        "description": (
                            "{missed: skip|run_once|catch_up, overlap: "
                            "skip|queue|cancel_previous|allow_parallel, "
                            "failure: {mode, max_attempts, backoff_seconds}}"
                        ),
                    },
                    "auto_approve": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Capability names future occurrences may run "
                            "without prompting — must be inside this "
                            "agent's own grants. The operator sees this "
                            "list in the approval."
                        ),
                    },
                    "max_cost": {"type": "number"},
                },
                "required": ["op"],
            },
            execute=schedule_tools.schedule_propose,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_create",
            kind="tool",
            effects=frozenset({"authority_grant"}),
            require_approval=True,
            description=(
                "Create a schedule from an approved schedule_propose "
                "proposal. Requires operator approval showing the exact "
                "normalized config — agent, task, timing/timezone, "
                "auto_approve scope, limits and missed/overlap/retry "
                "policy. idempotency_key deduplicates retries: reuse the "
                "same key only for the same proposal."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "proposal": _proposal_schema(),
                    "idempotency_key": {"type": "string"},
                },
                "required": ["proposal", "idempotency_key"],
            },
            execute=schedule_tools.schedule_create,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_update",
            kind="tool",
            effects=frozenset({"authority_grant"}),
            require_approval=True,
            description=(
                "Replace a schedule's config from an approved "
                "schedule_propose(update) proposal. Writes a new immutable "
                "revision — in-flight occurrences keep theirs. Stale "
                "expected_revision is rejected, never silently applied."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "proposal": _proposal_schema(),
                    "idempotency_key": {"type": "string"},
                },
                "required": ["proposal", "idempotency_key"],
            },
            execute=schedule_tools.schedule_update,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_pause",
            kind="tool",
            effects=frozenset({"workspace_write"}),
            description=(
                "Pause a schedule — freezes future fires, keeps the "
                "persisted fire time so resume can apply the missed-run "
                "policy to the gap. Distinct from stopping a run: nothing "
                "is cancelled, history is kept. No approval needed; "
                "idempotency_key deduplicates retries."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "schedule_id": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
                "required": ["schedule_id", "idempotency_key"],
            },
            execute=schedule_tools.schedule_pause,
        )
    )
    registry.register(
        CapabilityDef(
            name="schedule_resume",
            kind="tool",
            effects=frozenset({"authority_grant"}),
            require_approval=True,
            description=(
                "Resume a paused schedule from an approved "
                "schedule_propose(resume) proposal. The approval shows the "
                "missed-work window: how many occurrences were skipped and "
                "what the missed policy will materialize. Requires "
                "operator approval — resuming can launch real work."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "proposal": _proposal_schema(),
                    "idempotency_key": {"type": "string"},
                },
                "required": ["proposal", "idempotency_key"],
            },
            execute=schedule_tools.schedule_resume,
        )
    )
