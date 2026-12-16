"""Reviewed agent-creation capabilities (v0.2.10 W1).

Opt-in only: agents with ``capabilities=None`` never receive these — each
requires an explicit CapabilityGrant (see catalog._OPT_IN_CAPABILITY_NAMES).
``agent_create`` additionally forces operator review in the mediator: yolo,
channel auto-approve and session allowlists never substitute for the
exact-proposal confirmation, and channel/scheduled/delegated runs are
denied outright.
"""

from ..registry import CapabilityDef, registry
from ..tools import agent_builder as builder_tools


def _proposal_schema() -> dict:
    return {
        "type": "object",
        "description": (
            "The exact proposal object returned by agent_propose, passed back "
            "unchanged. The payload hash is verified; an altered or expired "
            "proposal is rejected."
        ),
    }


def register() -> None:
    registry.register(
        CapabilityDef(
            name="agent_discover",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "Inventory what a new agent may reference: configured providers "
                "and their model offerings, grantable capabilities with "
                "approval/egress effects, and assignable published skills. "
                "Metadata only — no credentials. Call this before proposing "
                "an agent so every reference is real."
            ),
            parameters_schema={"type": "object", "properties": {}},
            execute=builder_tools.agent_discover,
        )
    )
    registry.register(
        CapabilityDef(
            name="agent_propose",
            kind="tool",
            effects=frozenset({"read"}),
            description=(
                "Normalize and validate a new agent's configuration into a "
                "canonical proposal — identity, model reference, explicit "
                "capability grants, limits, skills and workspace. Persists "
                "NOTHING and creates NOTHING. The proposal expires after 30 "
                "minutes; show it to the user, then call agent_create with it "
                "verbatim. Children always run Standard mode, strict sandbox "
                "and explicit grants; creation/control-plane tools cannot be "
                "granted to a child."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Optional slug (lowercase letters/digits/dashes); derived from name when omitted",
                    },
                    "name": {"type": "string", "description": "Display name"},
                    "soul": {"type": "string", "description": "Identity, values, principles"},
                    "persona": {"type": "string", "description": "Tone and communication style"},
                    "task": {"type": "string", "description": "Mission and operating instructions"},
                    "model": {
                        "type": "object",
                        "description": "{provider_id, name} from agent_discover — both required",
                    },
                    "capabilities": {
                        "type": "array",
                        "description": (
                            "Explicit grants: capability names or {name, require_approval} "
                            "objects. An empty list means the child has NO tools."
                        ),
                    },
                    "limits": {
                        "type": "object",
                        "description": "Optional partial limits — max_turns_per_run, max_cost_per_run, etc.; defaults apply to omitted fields",
                    },
                    "skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Published skill names the child should use",
                    },
                    "workspace": {
                        "type": "string",
                        "description": "Optional existing directory; omit for a managed workspace",
                    },
                },
                "required": ["name", "model"],
            },
            execute=builder_tools.agent_propose,
        )
    )
    registry.register(
        CapabilityDef(
            name="agent_create",
            kind="tool",
            effects=frozenset({"authority_grant"}),
            require_approval=True,
            description=(
                "Create the agent from an approved agent_propose proposal. "
                "Always requires explicit operator approval of the exact "
                "normalized config — yolo mode, channel policies and session "
                "allowlists do not apply, and only an operator dashboard "
                "conversation may create agents. idempotency_key deduplicates "
                "retries: reuse the same key only for the same proposal."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "proposal": _proposal_schema(),
                    "idempotency_key": {"type": "string"},
                },
                "required": ["proposal", "idempotency_key"],
            },
            execute=builder_tools.agent_create,
        )
    )
