"""Default-builder template drift detection and upgrade (v0.2.10 W1.7).

Seeds only apply to fresh installs — an existing agent-builder keeps whatever
config it had. This module is the operator-visible upgrade path: detect what
the shipped template would add, never touch customized identity/provider/
grants unless the operator explicitly asks, and apply as a new AgentVersion
so history is preserved.
"""

import copy
from pathlib import Path
from typing import Any

import yaml

from .capabilities.catalog import is_capability_granted
from .config_schema import AgentConfig, CapabilityGrant

TEMPLATE_REVISION = "v0.2.10"

_DEFAULTS_DIR = Path(__file__).parent / "defaults"


def load_builder_template() -> AgentConfig:
    data: dict[str, Any] = yaml.safe_load(
        (_DEFAULTS_DIR / "agent-builder.yaml").read_text(encoding="utf-8")
    )
    return AgentConfig.from_dict(data)


def template_update_status(config: AgentConfig) -> dict[str, Any]:
    """What the shipped template would change for this builder config."""
    template = load_builder_template()
    template_grants = {g.name: g for g in template.capabilities or []}
    missing = [name for name in template_grants if not is_capability_granted(config, name)]
    instructions_stale = (
        config.soul != template.soul
        or config.persona != template.persona
        or config.task != template.task
    )
    legacy_all_tools = config.capabilities is None
    return {
        "available": bool(missing or instructions_stale),
        "missing_capabilities": missing,
        "instructions_stale": instructions_stale,
        "template_revision": TEMPLATE_REVISION,
        # A legacy omitted-as-all builder cannot keep that shape AND gain the
        # opt-in creation tools — applying converts it to the explicit grant
        # list. The operator must see this before consenting.
        "legacy_all_tools": legacy_all_tools,
    }


def apply_template_update(
    config: AgentConfig, *, refresh_instructions: bool = False
) -> AgentConfig:
    """Return a copy of config with the template's missing capability grants
    added. Existing grants, identity, model, workspace and limits are
    preserved exactly; only refresh_instructions replaces soul/persona/task
    with the shipped text."""
    template = load_builder_template()
    updated = copy.deepcopy(config)
    existing = {g.name for g in updated.capabilities or [] if g.enabled}
    additions = [
        CapabilityGrant(**g.model_dump())
        for g in template.capabilities or []
        if g.name not in existing
    ]
    if additions:
        # Replace same-name grants in place — permission resolution stops at
        # the first match, so appending an enabled twin behind a disabled
        # grant would report success while creation stays unavailable.
        addition_by_name = {g.name: g for g in additions}
        grants = [
            addition_by_name.pop(g.name, g) if g.name in addition_by_name else g
            for g in (updated.capabilities or [])
        ]
        grants.extend(addition_by_name.values())
        updated.capabilities = grants
    if refresh_instructions:
        updated.soul = template.soul
        updated.persona = template.persona
        updated.task = template.task
    return updated
