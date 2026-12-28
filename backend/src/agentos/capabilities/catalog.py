"""Run-scoped capability discovery and schema loading."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from ..config_schema import AgentConfig
from ..models.mcp import McpServer, McpTool
from .bindings import (
    BINDING_SPECS,
    binding_key_for_capability,
    resolve_binding,
    spec_for,
)
from .effects import DEFAULT_MUTATING
from .registry import CapabilityDef, registry

DISCOVERY_CAPABILITY_NAMES = ("capabilities_search", "capabilities_load")
MCP_SERVER_GRANT_PREFIX = "mcp_server:"

# W5: schedule management is opt-in only. Agents with ``capabilities=None``
# (the legacy all-tools grant) must NOT silently receive these — each one
# requires an explicit CapabilityGrant in the agent config.
SCHEDULE_CAPABILITY_NAMES = (
    "schedule_list",
    "schedule_get",
    "schedule_propose",
    "schedule_create",
    "schedule_update",
)
# W6: external file delivery is opt-in only — the legacy all-tools grant
# must never silently gain the ability to push workspace files to a chat.
CHANNEL_FILE_CAPABILITY_NAMES = ("channel_send_file",)
# v0.2.10 W1: agent creation is opt-in only. No agent gains the ability to
# provision other agents — or even discover/propose for them — merely by
# having the legacy omitted-as-all grant.
AGENT_BUILDER_CAPABILITY_NAMES = ("agent_discover", "agent_propose", "agent_create")
# v0.2.10 W7/D10: desktop control is opt-in only — the legacy all-tools
# grant, a skill assignment or an upgrade must never silently enable it.
COMPUTER_CAPABILITY_NAMES = (
    "computer_apps",
    "computer_observe",
    "computer_act",
    "computer_release",
)
_OPT_IN_CAPABILITY_NAMES = frozenset(
    SCHEDULE_CAPABILITY_NAMES
    + CHANNEL_FILE_CAPABILITY_NAMES
    + AGENT_BUILDER_CAPABILITY_NAMES
    + COMPUTER_CAPABILITY_NAMES
)


def mcp_server_grant_name(server_id: str) -> str:
    """Return the stable agent-config grant name for an MCP server."""
    return f"{MCP_SERVER_GRANT_PREFIX}{server_id}"


def _server_id_for_capability(name: str) -> str | None:
    if not name.startswith("mcp."):
        return None
    from ..mcp import registry as mcp_registry

    mapping = mcp_registry._tool_map.get(name)
    return mapping[0] if mapping else None


def has_discovery_access(config: AgentConfig) -> bool:
    """Return whether an agent has any enabled authority to discover tools."""
    if config.capabilities is None:
        return True
    return any(grant.enabled for grant in config.capabilities)


def _grant_for(config: AgentConfig, name: str, server_id: str | None = None) -> Any:
    capability = registry.get(name)
    if capability is None:
        return None

    if name in DISCOVERY_CAPABILITY_NAMES:
        return capability if has_discovery_access(config) else None

    if name in _OPT_IN_CAPABILITY_NAMES and config.capabilities is None:
        # Opt-in capabilities are never granted by the legacy all-tools
        # default — an explicit grant is required.
        return None

    if config.capabilities is None:
        return capability if capability.kind != "mcp_tool" else None

    for grant in config.capabilities:
        if grant.name == name:
            return grant if grant.enabled else None
    for grant in config.capabilities:
        if grant.enabled and server_id and grant.name == mcp_server_grant_name(server_id):
            return grant
    return None


def is_capability_granted(
    config: AgentConfig,
    name: str,
    *,
    server_id: str | None = None,
) -> bool:
    """Check the configured authority ceiling for one registered capability."""
    return _grant_for(config, name, server_id) is not None


@dataclass
class CapabilityRunCatalog:
    """Permission-filtered capability metadata and run-scoped loaded schemas."""

    agent_config: AgentConfig
    db: Any = None
    run_id: str | None = None
    parent_config: AgentConfig | None = None
    max_results: int = 50
    max_load_per_call: int = 10
    max_loaded: int = 50
    loaded: set[str] = field(default_factory=set)
    _metadata_cache: list[dict[str, Any]] | None = field(default=None, init=False, repr=False)
    # capability name → ready, for binding-gated tools (W5). Empty until
    # _metadata() resolves; unknown defaults to engine-ready/model-hidden.
    _binding_ready: dict[str, bool] = field(default_factory=dict, init=False, repr=False)

    async def _resolve_binding_gates(self) -> dict[str, bool]:
        """Which binding-gated capabilities are loadable right now.
        Engine tools stay usable unconfigured (invalid stored options hide
        them); model-backed tools require a ready binding. No db → model
        gates fail closed, engine gates stay open (defaults work)."""
        ready: dict[str, bool] = {}
        for spec in BINDING_SPECS:
            for name in spec.capability_names:
                if not spec.implemented:
                    ready[name] = False
                elif self.db is None:
                    ready[name] = spec.kind == "engine"
                else:
                    resolution = await resolve_binding(self.db, spec.key)
                    if spec.kind == "engine":
                        ready[name] = resolution.state != "invalid"
                    else:
                        ready[name] = resolution.ready
        return ready

    def _is_permitted(self, name: str, server_id: str | None = None) -> bool:
        if not is_capability_granted(self.agent_config, name, server_id=server_id):
            return False
        if self.parent_config is not None and not is_capability_granted(
            self.parent_config, name, server_id=server_id
        ):
            return False
        return True

    async def _metadata(self) -> list[dict[str, Any]]:
        if self._metadata_cache is not None:
            return self._metadata_cache

        self._binding_ready = await self._resolve_binding_gates()

        metadata_by_name: dict[str, dict[str, Any]] = {}
        for capability in registry.list_all():
            if capability.name in DISCOVERY_CAPABILITY_NAMES or capability.kind == "mcp_tool":
                continue
            if not self._is_permitted(capability.name):
                continue
            # Binding gate (W5): an unconfigured model-backed tool is absent
            # from the catalog entirely — the agent can't load its schema.
            if self._binding_ready.get(capability.name) is False:
                continue
            grant = _grant_for(self.agent_config, capability.name)
            metadata_by_name[capability.name] = {
                "name": capability.name,
                "kind": capability.kind,
                "description": capability.description,
                "server_id": None,
                "server_name": None,
                "egress": capability.egress,
                "require_approval": (
                    grant.require_approval
                    if grant is not None and hasattr(grant, "require_approval")
                    else capability.require_approval
                ),
                "always_loaded": self._always_loaded(capability.name),
            }

        if self.db is not None:
            result = await self.db.execute(
                select(McpTool, McpServer)
                .join(McpServer, McpServer.id == McpTool.mcp_server_id)
                .where(McpServer.enabled.is_(True))
            )
            for tool, server in result.all():
                tool_filter = json.loads(server.tool_filter) if server.tool_filter else None
                if tool_filter and tool.tool_name not in tool_filter:
                    continue
                capability = registry.get(tool.capability_name)
                if capability is None:
                    capability = CapabilityDef(
                        name=tool.capability_name,
                        kind="mcp_tool",
                        description=tool.description,
                        parameters_schema=json.loads(tool.parameters_schema),
                        egress=tool.egress,
                        require_approval=tool.require_approval,
                        subject_scoped=tool.subject_scoped,
                        effects=(
                            frozenset(json.loads(tool.effects))
                            if tool.effects
                            else DEFAULT_MUTATING
                        ),
                    )
                    registry.register(capability)
                from ..mcp import registry as mcp_registry

                mcp_registry._tool_map[tool.capability_name] = (server.id, tool.tool_name)
                if not self._is_permitted(tool.capability_name, server.id):
                    continue
                grant = _grant_for(self.agent_config, tool.capability_name, server.id)
                metadata_by_name[tool.capability_name] = {
                    "name": tool.capability_name,
                    "kind": "mcp_tool",
                    "description": tool.description,
                    "server_id": server.id,
                    "server_name": server.name,
                    "egress": tool.egress,
                    "require_approval": (
                        grant.require_approval if grant is not None else tool.require_approval
                    ),
                    "always_loaded": self._always_loaded(tool.capability_name, server.id),
                }
        else:
            for capability in registry.list_by_kind("mcp_tool"):
                server_id = _server_id_for_capability(capability.name)
                if not self._is_permitted(capability.name, server_id):
                    continue
                grant = _grant_for(self.agent_config, capability.name, server_id)
                metadata_by_name[capability.name] = {
                    "name": capability.name,
                    "kind": capability.kind,
                    "description": capability.description,
                    "server_id": server_id,
                    "server_name": None,
                    "egress": capability.egress,
                    "require_approval": grant.require_approval
                    if grant is not None
                    else capability.require_approval,
                    "always_loaded": self._always_loaded(capability.name, server_id),
                }

        self._metadata_cache = list(metadata_by_name.values())
        return self._metadata_cache

    async def prepare(self, *, refresh: bool = False) -> None:
        """Load the permission-filtered catalog before a model turn."""
        if refresh:
            self._metadata_cache = None
        metadata = await self._metadata()
        self.loaded.intersection_update(item["name"] for item in metadata)

    async def _is_mcp_available(self, item: dict[str, Any]) -> bool:
        if self.db is None or item["kind"] != "mcp_tool":
            return True
        result = await self.db.execute(
            select(McpTool.tool_name, McpServer.enabled, McpServer.tool_filter)
            .join(McpServer, McpServer.id == McpTool.mcp_server_id)
            .where(
                McpTool.capability_name == item["name"],
                McpTool.mcp_server_id == item["server_id"],
            )
        )
        row = result.one_or_none()
        if row is None or not row[1]:
            return False
        tool_filter = json.loads(row[2]) if row[2] is not None else None
        return tool_filter is None or row[0] in tool_filter

    async def search(
        self,
        query: str = "",
        *,
        server: str | None = None,
        kind: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return bounded metadata for capabilities inside the run's ceiling."""
        query_text = query.strip().lower()
        tokens = query_text.split()
        server_text = server.strip().lower() if server else None
        kind_text = kind.strip().lower() if kind else None
        limit = max(1, min(limit, self.max_results))

        scored: list[tuple[int, dict[str, Any]]] = []
        for item in await self._metadata():
            if kind_text and item["kind"].lower() != kind_text:
                continue
            if server_text and server_text not in (
                f"{item['server_id'] or ''} {item['server_name'] or ''}".lower()
            ):
                continue
            score = 0
            if tokens:
                searchable = (
                    f"{item['name']} {item['server_name'] or ''} {item['description']}"
                ).lower()
                name_text = item["name"].lower()
                matched = sum(1 for token in tokens if token in searchable)
                if matched == 0:
                    continue
                score = matched + sum(1 for token in tokens if token in name_text)
            scored.append((score, item))

        scored.sort(key=lambda entry: entry[0], reverse=True)
        return [item for _, item in scored[:limit]]

    def can_discover(self) -> bool:
        """Return whether this agent has a non-empty capability ceiling."""
        if self.agent_config.capabilities is None:
            return True
        if not self.agent_config.capabilities:
            return False
        if self.parent_config is not None:
            if self.parent_config.capabilities is not None and not any(
                grant.enabled for grant in self.parent_config.capabilities
            ):
                return False
        return any(grant.enabled for grant in self.agent_config.capabilities)

    def _always_loaded(self, name: str, server_id: str | None = None) -> bool:
        capability = registry.get(name)
        if capability is None:
            return False
        grant = _grant_for(self.agent_config, name, server_id)
        if grant is None:
            return False
        if not hasattr(grant, "always_loaded"):
            return capability.kind != "mcp_tool"
        configured = getattr(grant, "always_loaded")
        if configured is None:
            return capability.kind != "mcp_tool"
        return bool(configured)

    def model_capability_names(self) -> list[str]:
        """Return capability names whose schemas are visible on the next turn."""
        if not self.can_discover():
            return []

        names: list[str] = []
        available_names = (
            {item["name"] for item in self._metadata_cache}
            if self._metadata_cache is not None
            else None
        )
        for capability in registry.list_all():
            server_id = _server_id_for_capability(capability.name)
            if capability.name in DISCOVERY_CAPABILITY_NAMES:
                names.append(capability.name)
            elif capability.name in self.loaded or self._always_loaded(capability.name, server_id):
                # Unknown gate state fails closed for model-backed specs;
                # engine tools default to usable (built-in fallback).
                key = binding_key_for_capability(capability.name)
                spec = spec_for(key) if key else None
                default = not (spec and spec.kind == "model")
                if self._binding_ready.get(capability.name, default) is False:
                    continue
                if self._is_permitted(capability.name, server_id) and (
                    capability.kind != "mcp_tool"
                    or available_names is None
                    or capability.name in available_names
                ):
                    names.append(capability.name)
        return names

    async def load(self, names: list[str]) -> dict[str, Any]:
        """Load permitted capability schemas for the next model turn."""
        metadata = {item["name"]: item for item in await self._metadata()}
        accepted: list[str] = []
        rejected: list[dict[str, str]] = []
        seen: set[str] = set()

        for name in names:
            if name in seen:
                continue
            seen.add(name)
            item = metadata.get(name)
            if item is None:
                if self._binding_ready.get(name) is False:
                    rejected.append(
                        {"name": name, "reason": "Tool is not configured (Settings → Tools)"}
                    )
                else:
                    rejected.append({"name": name, "reason": "Capability is not permitted"})
                continue
            if not await self._is_mcp_available(item):
                rejected.append({"name": name, "reason": "Capability is unavailable"})
                continue
            if name in self.loaded:
                accepted.append(name)
                continue
            if len(self.loaded) >= self.max_loaded:
                rejected.append({"name": name, "reason": "Run capability limit reached"})
                continue
            if len(accepted) >= self.max_load_per_call:
                rejected.append({"name": name, "reason": "Load request limit reached"})
                continue
            self.loaded.add(name)
            accepted.append(name)

        return {
            "accepted": accepted,
            "rejected": rejected,
            "loaded": sorted(self.loaded),
        }
