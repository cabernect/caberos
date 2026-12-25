"""Conversational schedule capabilities (v0.2.7 W5).

Opt-in only: agents with ``capabilities=None`` never receive these —
each requires an explicit CapabilityGrant (see catalog._OPT_IN_CAPABILITY_NAMES).

Reads (list/get/propose) are effect=read. Mutations that delegate
future autonomous action declare ``authority_grant`` and are
approval-gated. Proposal and scope validation still apply regardless
of approval mode. Pause and resume are ``schedule_update`` with
``enabled`` false/true — both gated, and a resume proposal discloses
the missed-work window before approval.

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
            name="schedule_propose",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "Normalize and validate a schedule change into a canonical "
                "proposal — exact trigger/timezone, task, policies, "
                "auto_approve scope, limits, next-occurrence preview and an "
                "honest readiness note. Persists NOTHING and activates "
                "NOTHING. For update pass schedule_id and, when known, "
                "expected_revision (the revision_number from schedule_get); "
                "re-enabling a paused schedule (enabled=true) also reports "
                "the missed-work window the missed policy would "
                "materialize. Show the proposal to the user, "
                "then call the matching mutation tool with it."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": ["create", "update"],
                        "description": (
                            "Which mutation this proposal is for — update "
                            "also covers pause (enabled=false) and resume "
                            "(enabled=true on a paused schedule)"
                        ),
                    },
                    "schedule_id": {
                        "type": "string",
                        "description": "Required for op=update",
                    },
                    "expected_revision": {
                        "type": "integer",
                        "description": (
                            "op=update: the revision_number from schedule_get. "
                            "Optional — when omitted the proposal pins the "
                            "current revision and is marked revision_unverified"
                        ),
                    },
                    "name": {"type": "string"},
                    "enabled": {
                        "type": "boolean",
                        "description": (
                            "Update only: false pauses (freezes fires), "
                            "true on a paused schedule resumes and "
                            "discloses the missed-work window"
                        ),
                    },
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
                    "result_destination": {
                        "type": "object",
                        "description": (
                            "Optional channel delivery for each completed "
                            "occurrence's final answer: "
                            "{channel_config_id, chat_id, reply_address?, file_policy?}. "
                            "chat_id is the platform-native chat/channel ID "
                            "and must be in that channel's allowed_chat_ids; "
                            "never encode a composite conversation key in it. "
                            "Use reply_address.thread_id only for an explicit "
                            "thread the operator confirmed. Slack destinations "
                            "always require an explicitly allowed target. Omit "
                            "for dashboard-only results. file_policy='selected' additionally "
                            "delivers files the run queued via "
                            "channel_send_file — requires a channel with "
                            "outbound file support; absent means text-only."
                        ),
                    },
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
                "Apply a schedule change from an approved "
                "schedule_propose(update) proposal — config edits, pause "
                "(enabled=false) and resume (enabled=true) alike. Writes a "
                "new immutable revision when config changes — in-flight "
                "occurrences keep theirs. Stale expected_revision is "
                "rejected, never silently applied."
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
