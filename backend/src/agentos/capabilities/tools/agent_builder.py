"""Reviewed agent-creation tools (v0.2.10 W1).

Same proposal discipline as the schedule tools: ``agent_discover`` reads
real selectable resources (never secrets), ``agent_propose`` normalizes +
validates into a canonical expiring proposal with a payload hash and
persists nothing, and ``agent_create`` accepts only that exact proposal,
re-validates availability at execute time and commits agent + first
version + skill assignments + receipt in one transaction so retries and
concurrent calls deduplicate honestly.

Children always get explicit capability grants, Standard mode and a strict
sandbox (D02) — the first slice never inherits the builder's authority or
the legacy omitted-as-all default. Creation/control-plane capabilities are
excluded from child proposals (no recursive provisioning); MCP server
grants are out of this slice entirely.
"""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ...agent_service import add_new_agent_rows
from ...config_schema import AgentConfig, CapabilityGrant, Limits
from ...db import retry_locked_transaction
from ...models.agent import Agent
from ...models.agent_creation import AgentCreation
from ...models.provider import Provider
from ...models.skill import Skill
from ...scheduler import canonical_config
from ..registry import registry

CONTROL_PLANE_CAPS = frozenset({"agent_discover", "agent_propose", "agent_create"})
PROPOSAL_TTL_SECONDS = 1800
AGENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")

AGENTS_URL = "/agents"


def _err(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


def _proposal_hash(proposal: dict[str, Any]) -> str:
    # Everything the operator reviews is pinned — config, skills, warnings,
    # expiry — not just the config. payload_hash itself is excluded.
    payload = {k: v for k, v in proposal.items() if k != "payload_hash"}
    return hashlib.sha256(canonical_config(payload).encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


# -- discovery ------------------------------------------------------------


async def agent_discover(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Metadata-only inventory of what a child agent may reference.

    Providers and their catalog offerings, grantable built-in capabilities
    (control-plane and MCP tools excluded) and assignable published skills.
    Credentials never appear here — only ids, names and capability flags.
    """
    db = kwargs["db"]

    providers = []
    rows = (await db.execute(select(Provider).order_by(Provider.name))).scalars().all()
    from ...providers.model_catalog import list_offerings

    for provider in rows:
        offerings = await list_offerings(db, provider.id)
        models = []
        for offering in offerings:
            resolved = json.loads(offering.resolved_json or "{}")
            models.append(
                {
                    "id": offering.model_id,
                    "availability": offering.discovery_state,
                    "supports_vision": resolved.get("supports_vision", False),
                    "supports_thinking": resolved.get("supports_thinking", False),
                    "max_context_tokens": resolved.get("max_context_tokens"),
                }
            )
        custom = json.loads(provider.custom_models or "[]")
        for name in custom:
            if not any(m["id"] == name for m in models):
                models.append({"id": name, "availability": "unknown"})
        providers.append(
            {"id": provider.id, "name": provider.name, "type": provider.type, "models": models}
        )

    capabilities = []
    for cap in registry.list_all():
        if cap.kind == "mcp_tool" or cap.name in CONTROL_PLANE_CAPS:
            continue
        capabilities.append(
            {
                "name": cap.name,
                "kind": cap.kind,
                "description": cap.description,
                "require_approval": cap.require_approval,
                "egress": cap.egress,
                "effects": sorted(cap.effects),
            }
        )

    skills = []
    skill_rows = (
        (
            await db.execute(
                select(Skill)
                .where(
                    Skill.status == "published",
                    # Agent-local skills are private to their owner — offering
                    # them here would propose assignments that can never work.
                    Skill.scope.in_(["built-in", "global"]),
                )
                .order_by(Skill.name)
            )
        )
        .scalars()
        .all()
    )
    for skill in skill_rows:
        skills.append(
            {
                "name": skill.name,
                "scope": skill.scope,
                "availability": skill.availability,
                # Built-ins and availability=all globals reach every agent
                # without an assignment row; only global/selected needs one.
                "needs_assignment": skill.scope == "global" and skill.availability == "selected",
            }
        )

    return {
        "ok": True,
        "providers": providers,
        "capabilities": capabilities,
        "skills": skills,
        "notes": [
            "Children always run in Standard mode with a strict sandbox and explicit "
            "capability grants — yolo_mode and open sandboxes are not available "
            "through reviewed creation.",
            "Creation/control-plane tools (agent_discover/propose/create) and MCP "
            "server grants cannot be proposed for a child in this release.",
            "Built-in skills and global skills with availability=all are visible to "
            "every agent without assignment.",
        ],
    }


# -- proposal -------------------------------------------------------------


def _normalize_capabilities(raw: Any) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """Input entries are names or {name, require_approval}. Approval-required
    capabilities cannot be weakened; extra approval is allowed."""
    errors: list[str] = []
    if raw is None:
        return [], errors
    if not isinstance(raw, list):
        return None, ["capabilities must be a list of names or {name, require_approval} objects"]
    grants: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw:
        if isinstance(entry, str):
            name, approval = entry, None
        elif isinstance(entry, dict):
            name, approval = entry.get("name"), entry.get("require_approval")
        else:
            errors.append(f"invalid capability entry {entry!r}")
            continue
        if not isinstance(name, str) or not name:
            errors.append(f"invalid capability name {name!r}")
            continue
        if name in seen:
            errors.append(f"duplicate capability {name!r}")
            continue
        seen.add(name)
        cap = registry.get(name)
        if cap is None or cap.kind == "mcp_tool":
            errors.append(f"unknown capability {name!r} — call agent_discover for the valid list")
            continue
        if name in CONTROL_PLANE_CAPS:
            errors.append(f"{name!r} is control-plane and cannot be granted to a child agent")
            continue
        require_approval = cap.require_approval
        if approval is not None:
            if approval is False and cap.require_approval:
                errors.append(f"{name!r} requires approval — a child grant cannot weaken that")
                continue
            require_approval = bool(approval)
        grants.append({"name": name, "enabled": True, "require_approval": require_approval})
    return grants, errors


async def _validate_model(db: Any, provider_id: str, model_name: str) -> str | None:
    provider = await db.get(Provider, provider_id)
    if provider is None:
        return f"provider {provider_id!r} not found — call agent_discover for configured providers"
    from ...providers.model_catalog import list_offerings

    offerings = await list_offerings(db, provider_id)
    custom = json.loads(provider.custom_models or "[]")
    known = {o.model_id for o in offerings} | set(custom)
    if model_name not in known:
        return (
            f"model {model_name!r} is not a known offering of provider {provider.name!r} — "
            "pick one from agent_discover or add it in provider settings first"
        )
    return None


async def _validate_skills(db: Any, names: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Each skill must be published and assignable. Returns the rows needing
    an assignment (global/selected) plus errors."""
    errors: list[str] = []
    assignments: list[dict[str, Any]] = []
    for name in names:
        rows = (
            (await db.execute(select(Skill).where(Skill.name == name, Skill.status == "published")))
            .scalars()
            .all()
        )
        if not rows:
            errors.append(f"skill {name!r} is not a published skill — call agent_discover")
            continue
        assignable = [row for row in rows if row.scope in ("built-in", "global")]
        if not assignable:
            errors.append(
                f"skill {name!r} is agent-local to another agent and cannot be "
                "assigned to a child — only built-in and global skills are assignable"
            )
            continue
        for row in assignable:
            if row.scope == "global" and row.availability == "selected":
                assignments.append({"skill_id": row.id, "name": name})
    return assignments, errors


async def agent_propose(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Normalize + validate a child-agent configuration into a canonical
    proposal. Persists NOTHING; the proposal expires and must be passed
    verbatim to agent_create."""
    db = kwargs["db"]
    errors: list[str] = []
    warnings: list[str] = []

    name = str(args.get("name") or "").strip()
    if not name:
        errors.append("name is required")

    agent_id = str(args.get("id") or "").strip()
    if not agent_id and name:
        agent_id = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", name.lower())).strip("-")
    if not agent_id or not AGENT_ID_RE.fullmatch(agent_id):
        errors.append(
            "id must be 2-63 lowercase alphanumeric characters or dashes, "
            "starting with a letter or digit"
        )
    elif await db.get(Agent, agent_id) is not None:
        errors.append(f"an agent with id {agent_id!r} already exists — choose another id")

    model = args.get("model") or {}
    provider_id = str(model.get("provider_id") or "")
    model_name = str(model.get("name") or "")
    if not provider_id or not model_name:
        errors.append("model.provider_id and model.name are required — pick from agent_discover")
    elif err := await _validate_model(db, provider_id, model_name):
        errors.append(err)

    grants, cap_errors = _normalize_capabilities(args.get("capabilities"))
    errors += cap_errors

    skill_names = args.get("skills") or []
    if not isinstance(skill_names, list) or not all(isinstance(s, str) for s in skill_names):
        errors.append("skills must be a list of skill names")
        skill_names = []
    assignments, skill_errors = await _validate_skills(db, skill_names)
    errors += skill_errors

    limits_raw = args.get("limits") or {}
    if not isinstance(limits_raw, dict):
        errors.append("limits must be an object")
        limits_raw = {}
    # Builder-flow defaults for children: the operator reviewing the card sees
    # these exact numbers, so omit-means-default beats the builder improvising.
    limits_raw.setdefault("max_turns_per_run", 200)
    limits_raw.setdefault("max_cost_per_run", 10.0)
    try:
        limits = Limits(**limits_raw)
    except Exception as exc:
        errors.append(f"invalid limits: {exc}")
        limits = Limits()

    workspace = str(args.get("workspace") or "").strip()
    if workspace:
        from ...sandbox.workspace import WorkspaceManager

        try:
            workspace = WorkspaceManager().validate_external_root(workspace)
        except ValueError as exc:
            errors.append(f"invalid workspace: {exc}")
            workspace = ""

    if errors:
        return _err("invalid agent proposal", errors=errors)

    if not grants:
        warnings.append(
            "capabilities is empty — the child starts with NO tools. "
            "Grant at least the capabilities its task needs."
        )

    config = AgentConfig(
        id=agent_id,
        name=name,
        model={"provider_id": provider_id, "name": model_name},  # type: ignore[arg-type]
        soul=str(args.get("soul") or ""),
        persona=str(args.get("persona") or ""),
        task=str(args.get("task") or ""),
        workspace=workspace,
        capabilities=[CapabilityGrant(**g) for g in (grants or [])],
        limits=limits,
        sandbox_mode="strict",
        yolo_mode=False,
    )

    expires = _now() + timedelta(seconds=PROPOSAL_TTL_SECONDS)
    proposal: dict[str, Any] = {
        "config": config.to_dict(),
        "skills": sorted(skill_names),
        "skill_assignments": assignments,
        "expires_at": expires.isoformat(),
        "warnings": warnings
        + [
            "Standard mode, strict sandbox and explicit grants are fixed for reviewed creation.",
            "The child is created enabled, but creation starts no run, schedule or channel.",
        ],
        "readiness": {
            "workspace": "managed" if not workspace else "external",
        },
    }
    proposal["payload_hash"] = _proposal_hash(proposal)
    return {"ok": True, "proposal": proposal}


# -- creation -------------------------------------------------------------


def _validate_child_invariants(config: AgentConfig) -> list[str]:
    """Re-enforce the child safety rules at execution, independent of what the
    proposal claims. The payload hash proves the proposal wasn't altered in
    transit — it does NOT prove the reviewed invariants hold, because a caller
    can hash any self-consistent config. Policy lives here, not in the hash."""
    errors: list[str] = []
    if not config.id or not AGENT_ID_RE.fullmatch(config.id):
        errors.append("child id violates the lowercase alphanumeric/dash shape")
    if config.sandbox_mode != "strict":
        errors.append(
            f"sandbox_mode must be strict for reviewed creation, got {config.sandbox_mode!r}"
        )
    if config.yolo_mode:
        errors.append("yolo_mode is never allowed for a reviewed child agent")
    if config.heartbeat is not None and config.heartbeat.enabled:
        # D02: creation starts no schedule or automatic task. agent_propose
        # never exposes heartbeat and the approval card cannot display what
        # it doesn't know — so an enabled one is by definition unreviewed.
        errors.append(
            "heartbeat must be disabled — reviewed creation starts no schedule "
            "or automatic task; enable it later from the agent's settings"
        )
    if config.capabilities is None:
        errors.append(
            "capabilities must be an explicit list — omitted-as-all is never allowed for a child"
        )
    else:
        seen: set[str] = set()
        for grant in config.capabilities:
            if grant.name in seen:
                errors.append(f"duplicate capability grant {grant.name!r}")
                continue
            seen.add(grant.name)
            cap = registry.get(grant.name)
            if cap is None or cap.kind == "mcp_tool":
                errors.append(f"unknown capability grant {grant.name!r}")
                continue
            if grant.name in CONTROL_PLANE_CAPS:
                errors.append(f"{grant.name!r} is control-plane and cannot be granted to a child")
                continue
            if cap.require_approval and not grant.require_approval:
                errors.append(
                    f"{grant.name!r} requires approval — a child grant cannot weaken that"
                )
    return errors


async def _dedup_lookup(
    db: Any, creator_agent_id: str, key: str, payload_hash: str
) -> dict[str, Any] | None:
    existing = await db.scalar(
        select(AgentCreation).where(
            AgentCreation.creator_agent_id == creator_agent_id,
            AgentCreation.idempotency_key == key,
        )
    )
    if existing is None:
        return None
    if existing.payload_hash != payload_hash:
        return _err(
            "idempotency_key was already used with a different proposal — "
            "use a new key for a new agent"
        )
    stored = json.loads(existing.result)
    stored["deduplicated"] = True
    return stored


async def agent_create(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Create the exact approved proposal. Re-verifies the hash, expiry and
    current availability, then commits everything in one transaction."""
    db = kwargs["db"]
    creator_agent_id = kwargs["agent_id"]
    key = str(args.get("idempotency_key") or "").strip()
    if not key:
        return _err("idempotency_key is required")

    proposal = args.get("proposal")
    if not isinstance(proposal, dict):
        return _err("proposal is required — call agent_propose first")
    if proposal.get("payload_hash") != _proposal_hash(proposal):
        return _err("proposal was altered after review — call agent_propose again")
    expires_raw = proposal.get("expires_at") or ""
    try:
        expires = datetime.fromisoformat(expires_raw)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
    except ValueError:
        return _err("proposal has no valid expiry — call agent_propose again")
    config_raw = proposal.get("config")
    if not isinstance(config_raw, dict):
        return _err("proposal has no config — call agent_propose again")
    try:
        config = AgentConfig.from_dict(config_raw)
    except Exception as exc:
        return _err(f"proposal config is invalid: {exc}")

    async with kwargs.get("db_lock") or _null_lock():
        # Dedup first — before expiry: D02 keeps a completed receipt
        # retrievable after the proposal deadline; only unexecuted expired
        # proposals reject. A replay also short-circuits the exists-check
        # below, which would otherwise read the child it created as a conflict.
        prior = await _dedup_lookup(db, creator_agent_id, key, proposal["payload_hash"])
        if prior is not None:
            return prior

        if expires <= _now():
            return _err("proposal expired — call agent_propose again for a fresh review")

        # The hash proves integrity, not policy: re-enforce the child safety
        # rules against the actual config before anything is created.
        invariant_errors = _validate_child_invariants(config)
        if invariant_errors:
            return _err(
                "proposal violates child safety rules — call agent_propose again",
                errors=invariant_errors,
            )

        # Execute-time revalidation — provider, model, skills and the id
        # itself may have changed between review and now.
        errors: list[str] = []
        if err := await _validate_model(db, config.model.provider_id, config.model.name):
            errors.append(err)
        assignments, skill_errors = await _validate_skills(db, list(proposal.get("skills") or []))
        errors += skill_errors
        if await db.get(Agent, config.id) is not None:
            errors.append(f"an agent with id {config.id!r} already exists")
        if errors:
            return _err(
                "the world changed since this proposal was approved — call agent_propose again",
                errors=errors,
            )

        result = {
            "ok": True,
            "agent_id": config.id,
            "name": config.name,
            "version": 1,
            "agents_url": AGENTS_URL,
            "note": (
                "The agent now exists with its first version. This receipt proves creation, "
                "not that the agent runs correctly — test it from its chat before relying on it."
            ),
        }
        try:
            # The whole write sequence lives inside race recovery: the agent
            # insert flushes in add_new_agent_rows, so a concurrent same-key
            # execution can surface IntegrityError long before commit().
            # add_new_agent_rows stages fresh objects per call, so re-running
            # the op after a lock rollback re-stages everything cleanly.
            async def _create() -> None:
                await add_new_agent_rows(db, config)

                from ...models.skill import SkillAssignment

                for row in assignments:
                    db.add(SkillAssignment(skill_id=row["skill_id"], agent_id=config.id))

                db.add(
                    AgentCreation(
                        creator_agent_id=creator_agent_id,
                        idempotency_key=key,
                        payload_hash=proposal["payload_hash"],
                        created_agent_id=config.id,
                        result=json.dumps(result),
                        run_id=kwargs.get("run_id"),
                    )
                )
                await db.commit()

            await retry_locked_transaction(_create, db, "agent_create")
        except IntegrityError:
            # A concurrent same-key execution won the race — the unique
            # constraint did its job, at flush or commit. The loser must not
            # fail: roll back and return the winner's committed receipt.
            await db.rollback()
            prior = await _dedup_lookup(db, creator_agent_id, key, proposal["payload_hash"])
            if prior is not None:
                return prior
            return _err(
                "creation conflicted with concurrent state and no receipt is available — "
                "check whether the agent exists before retrying"
            )
    return result


class _null_lock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
