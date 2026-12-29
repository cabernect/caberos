"""MCP API routes — manage MCP servers, tools, credentials, and bindings.

Endpoints:
  GET    /api/mcp/servers              — list all MCP servers
  POST   /api/mcp/servers              — add an MCP server config
  DELETE /api/mcp/servers/{id}         — remove an MCP server (disconnects, unregisters)
  GET    /api/mcp/servers/{id}/tools   — list tools exposed by this server
  GET    /api/mcp/servers/{id}/agents  — which agents use this server (blast radius)
  POST   /api/mcp/servers/{id}/connect — manually connect/reconnect to the server
  POST   /api/mcp/servers/{id}/credentials — store a credential for the server
  GET    /api/mcp/servers/{id}/credentials — list credentials (without values)
  POST   /api/mcp/bindings             — bind a Contact to an MCP server
  GET    /api/mcp/bindings             — list bindings
  DELETE /api/mcp/bindings/{id}        — unbind
  GET    /api/mcp/catalog              — list catalog entries (browse marketplace)
  GET    /api/mcp/catalog/categories   — list categories with counts
  POST   /api/mcp/catalog/install      — install a server from the catalog by name
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..capabilities.registry import registry as cap_registry
from ..config import settings
from ..db import get_db, retry_locked_transaction
from ..mcp import binding as mcp_binding
from ..mcp import catalog as mcp_catalog
from ..mcp import credentials as mcp_creds
from ..mcp import registry as mcp_registry
from ..models.contact import Contact
from ..models.mcp import ContactMcpBinding, McpServer, McpTool
from ..models.operator import Operator

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


# --- Request models ---


_AUTH_KINDS = ("none", "api_key", "oauth")

# Header/env names that carry secrets. A literal value in one of these is a
# pasted credential, not static config.
_SECRET_FIELD_RE = re.compile(
    r"api[-_.]?key|token|secret|password|authorization|credential", re.IGNORECASE
)
# Values that are obviously placeholders rather than real secrets.
_PLACEHOLDER_VALUE_RE = re.compile(
    r"^(your[-_ .:]|replace[-_ .:]|enter[-_ .:]|insert[-_ .:]|paste[-_ .:]"
    r"|<.*>$|\$\{.*\}$|xxx+$|changeme|placeholder|todo\b)",
    re.IGNORECASE,
)


def _extract_literal_credentials(
    values: dict[str, str] | None,
) -> tuple[dict[str, str] | None, str | None]:
    """Template secret-bearing fields; return any literal credential found.

    Standard MCP configs put raw keys in headers/env ("x-api-key": "abc").
    CaberOS never stores credentials in plaintext config — literal values in
    secret-named fields move to encrypted credential storage and the field
    becomes a {{credential_value}} template. Placeholder text ("YOUR_API_KEY")
    templates without storing anything, so the server still offers key entry.
    Multiple distinct literals share the single credential slot (first wins).
    """
    if not values:
        return values, None
    out: dict[str, str] = {}
    credential: str | None = None
    for field, value in values.items():
        if "{{credential" in value or not _SECRET_FIELD_RE.search(field):
            out[field] = value
            continue
        out[field] = "{{credential_value}}"
        literal = value.strip()
        if literal and credential is None and not _PLACEHOLDER_VALUE_RE.search(literal):
            credential = literal
    return out, credential


def _default_oauth_config() -> dict[str, str]:
    return {
        "scope": "",
        "redirect_uri": f"http://localhost:{settings.control_plane_port}/api/mcp/oauth/callback",
    }


class CreateServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    transport: str = "stdio"  # "stdio" or "http"
    command: str | None = None
    args: list[str] | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    # Standard MCP configs use "env"; CaberOS accepts either spelling.
    env_template: dict[str, str] | None = Field(
        default=None, validation_alias=AliasChoices("env_template", "env")
    )
    tool_filter: list[str] | None = None
    enabled: bool = True
    # Declared auth intent for pasted/standard configs. "oauth" marks the
    # server OAuth-capable immediately (no failed-connect probe needed);
    # "api_key"/"none" are informational — credential templates drive those.
    auth: str | None = None


class StoreCredentialRequest(BaseModel):
    credential_type: str  # "api_key", "bearer", "oauth_token"
    value: dict[str, Any] | str
    label: str | None = None


class CreateBindingRequest(BaseModel):
    contact_id: str
    mcp_server_id: str
    credential_id: str


class InstallFromCatalogRequest(BaseModel):
    name: str  # catalog entry name
    enabled: bool = True
    api_key: SecretStr | None = None


# --- Server CRUD ---


@router.get("/servers")
async def list_servers(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List all configured MCP servers with connection status and tool count."""
    result = await db.execute(select(McpServer).order_by(McpServer.name))
    servers = result.scalars().all()

    out = []
    for s in servers:
        tools = await mcp_registry.get_server_tools(db, s.id)
        env_template = json.loads(s.env_template) if s.env_template else None
        headers_template = (
            json.loads(s.headers)
            if s.headers
            else mcp_catalog.api_key_headers(s.name, s.transport, s.url)
        )
        oauth_config = json.loads(s.oauth_config) if s.oauth_config else None
        creds = await mcp_creds.list_credentials(db, s.id)
        # Determine auth type for the frontend
        if oauth_config:
            auth_type = "oauth"
        elif any(
            "{{credential_value}}" in value or "{{credential." in value
            for value in [*(env_template or {}).values(), *headers_template.values()]
        ):
            auth_type = "api_key"
        else:
            auth_type = "none"
        out.append(
            {
                "id": s.id,
                "name": s.name,
                "transport": s.transport,
                "command": s.command,
                "args": json.loads(s.args) if s.args else None,
                "url": s.url,
                "enabled": s.enabled,
                "connected": mcp_registry.is_server_connected(s.id),
                "connect_error": mcp_registry.get_connect_error(s.id),
                "tool_count": len(tools),
                "tool_filter": json.loads(s.tool_filter) if s.tool_filter else None,
                "require_approval": s.require_approval,
                "env_template": env_template,
                "headers_template": headers_template or None,
                "oauth_config": oauth_config,
                "auth_type": auth_type,
                "has_credentials": len(creds) > 0,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
        )
    return out


@router.post("/servers")
async def create_server(
    req: CreateServerRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Add a new MCP server config and attempt to connect."""
    if req.transport == "stdio" and not req.command:
        raise HTTPException(status_code=400, detail="stdio transport requires a command")
    if req.transport == "http" and not req.url:
        raise HTTPException(status_code=400, detail="http transport requires a url")
    if req.auth is not None and req.auth not in _AUTH_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"auth must be one of: {', '.join(_AUTH_KINDS)}",
        )
    oauth_config_json = None
    if req.auth == "oauth":
        if req.transport != "http" or not req.url:
            raise HTTPException(
                status_code=422,
                detail="auth='oauth' requires an http transport with a url",
            )
        oauth_config_json = json.dumps(_default_oauth_config())

    # Move literal secrets in secret-named header/env fields to encrypted
    # credential storage — plaintext keys must never sit in the config columns.
    env_template, env_cred = _extract_literal_credentials(req.env_template)
    headers, header_cred = _extract_literal_credentials(req.headers)
    pasted_credential = env_cred or header_cred

    async def _create() -> McpServer:
        # Re-stage inside the retry — a lock rollback discards pending rows.
        created = McpServer(
            name=req.name,
            transport=req.transport,
            command=req.command,
            args=json.dumps(req.args) if req.args else None,
            url=req.url,
            headers=json.dumps(headers) if headers else None,
            env_template=json.dumps(env_template) if env_template else None,
            tool_filter=json.dumps(req.tool_filter) if req.tool_filter is not None else None,
            oauth_config=oauth_config_json,
            enabled=req.enabled,
        )
        db.add(created)
        await db.flush()
        if pasted_credential is not None:
            await mcp_creds.store_credential(db, created.id, "api_key", pasted_credential)
        await db.commit()
        return created

    server = await retry_locked_transaction(_create, db, "create mcp server")
    await db.refresh(server)

    # Attempt to connect immediately
    if req.enabled:
        await mcp_registry.connect_server(server)

    return {
        "id": server.id,
        "name": server.name,
        "transport": server.transport,
        "connected": mcp_registry.is_server_connected(server.id),
    }


@router.delete("/servers/{server_id}")
async def delete_server(
    server_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Remove an MCP server — disconnects, unregisters tools, deletes credentials."""
    result = await db.execute(select(McpServer).where(McpServer.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found")

    # Disconnect and unregister tools
    await mcp_registry.disconnect_server(server_id)

    async def _delete() -> None:
        # Re-fetch + re-run the deletes inside the retry — a lock rollback
        # expires ORM state and discards the staged deletes.
        row = await db.get(McpServer, server_id, populate_existing=True)
        await db.execute(
            delete(ContactMcpBinding).where(ContactMcpBinding.mcp_server_id == server_id)
        )
        await db.execute(delete(McpTool).where(McpTool.mcp_server_id == server_id))
        await mcp_creds.delete_server_credentials(db, server_id)
        if row is not None:
            await db.delete(row)
        await db.commit()

    await retry_locked_transaction(_delete, db, "delete mcp server")

    return {"id": server_id, "deleted": True}


class UpdateServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    require_approval: bool | None = None
    enabled: bool | None = None
    tool_filter: list[str] | None = None
    # "oauth" declares OAuth capability; "none"/"api_key" clear it.
    auth: str | None = None
    # Endpoint moves (e.g. Exa /mcp → /mcp?login for OAuth) are valid edits.
    url: str | None = None
    # stdio arguments — the migration scrub nulls them (opaque args can
    # carry credentials), so this is the re-entry path. [] clears.
    args: list[str] | None = None


@router.patch("/servers/{server_id}")
async def update_server(
    server_id: str,
    req: UpdateServerRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Update an MCP server config (require_approval, enabled)."""
    result = await db.execute(select(McpServer).where(McpServer.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found")

    async def _update() -> tuple[McpServer, bool]:
        # Re-fetch inside the retry — a lock rollback expires ORM state and
        # discards the mutations, so fetch + check + write all re-apply.
        row = await db.get(McpServer, server_id, populate_existing=True)
        if row is None:
            raise HTTPException(status_code=404, detail="MCP server not found")

        reconnect_needed = False

        if req.require_approval is not None:
            # Registration-time default only — stamped onto tools discovered at
            # (re)connect in registry.py. Per-tool overrides live on McpTool and
            # are changed via PATCH /servers/{id}/tools/{tool_id}; flipping this
            # must not rewrite existing rows.
            row.require_approval = req.require_approval

        if req.enabled is not None and req.enabled != row.enabled:
            row.enabled = req.enabled
            reconnect_needed = True

        if req.auth is not None:
            if req.auth not in _AUTH_KINDS:
                raise HTTPException(
                    status_code=422,
                    detail=f"auth must be one of: {', '.join(_AUTH_KINDS)}",
                )
            if req.auth == "oauth":
                if row.transport != "http" or not row.url:
                    raise HTTPException(
                        status_code=422,
                        detail="auth='oauth' requires an http transport with a url",
                    )
                if not row.oauth_config:
                    row.oauth_config = json.dumps(_default_oauth_config())
                    reconnect_needed = row.enabled
            elif row.oauth_config:
                row.oauth_config = None
                reconnect_needed = row.enabled

        if req.url is not None:
            new_url = req.url.strip()
            if row.transport != "http":
                raise HTTPException(status_code=422, detail="url only applies to http transport")
            if not new_url:
                raise HTTPException(status_code=422, detail="url must be non-empty")
            if new_url != row.url:
                row.url = new_url
                reconnect_needed = row.enabled

        if req.args is not None:
            if row.transport != "stdio":
                raise HTTPException(status_code=422, detail="args only apply to stdio transport")
            new_args = json.dumps(req.args) if req.args else None
            if new_args != row.args:
                row.args = new_args
                reconnect_needed = row.enabled

        # tool_filter uses model_fields_set to distinguish three states:
        # omitted = no change, explicit null = clear filter (all tools on),
        # list = allowlist ([] disables every tool while staying connected).
        if "tool_filter" in req.model_fields_set:
            row.tool_filter = json.dumps(req.tool_filter) if req.tool_filter is not None else None

        await db.commit()
        return row, reconnect_needed

    server, reconnect_needed = await retry_locked_transaction(_update, db, "update mcp server")

    # Reconnect/disconnect if enabled state changed
    if reconnect_needed:
        if req.enabled:
            await mcp_registry.connect_server(server)
        else:
            await mcp_registry.disconnect_server(server_id)

    return {
        "id": server.id,
        "require_approval": server.require_approval,
        "enabled": server.enabled,
        "tool_filter": json.loads(server.tool_filter) if server.tool_filter is not None else None,
        "connected": mcp_registry.is_server_connected(server.id),
    }


class UpdateToolRequest(BaseModel):
    require_approval: bool


@router.patch("/servers/{server_id}/tools/{tool_id}")
async def update_server_tool(
    server_id: str,
    tool_id: str,
    req: UpdateToolRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Set per-tool approval — the granularity the MCP page's
    Allow/Ask/Block picker writes. `tool_filter` still decides whether the
    tool is exposed at all; this flag decides whether it asks first."""
    tool = await db.scalar(
        select(McpTool).where(McpTool.id == tool_id, McpTool.mcp_server_id == server_id)
    )
    if tool is None:
        raise HTTPException(status_code=404, detail="tool not found")

    async def _update() -> dict:
        # Re-fetch inside the retry — a lock rollback expires ORM state.
        row = await db.scalar(
            select(McpTool).where(McpTool.id == tool_id, McpTool.mcp_server_id == server_id)
        )
        if row is None:
            raise HTTPException(status_code=404, detail="tool not found")
        row.require_approval = req.require_approval
        cap = cap_registry._caps.get(row.capability_name)
        if cap:
            cap.require_approval = req.require_approval
        await db.commit()
        return {
            "id": row.id,
            "capability_name": row.capability_name,
            "require_approval": row.require_approval,
        }

    return await retry_locked_transaction(_update, db, "update mcp tool")


@router.get("/servers/{server_id}/tools")
async def list_server_tools(
    server_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List tools exposed by an MCP server."""
    tools = await mcp_registry.get_server_tools(db, server_id)
    return [
        {
            "id": t.id,
            "tool_name": t.tool_name,
            "capability_name": t.capability_name,
            "description": t.description,
            "parameters_schema": json.loads(t.parameters_schema),
            "egress": t.egress,
            "require_approval": t.require_approval,
            "subject_scoped": t.subject_scoped,
        }
        for t in tools
    ]


@router.get("/servers/{server_id}/agents")
async def server_blast_radius(
    server_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Which agents use this MCP server (blast radius, story 17)."""
    return await mcp_registry.get_server_blast_radius(db, server_id)


@router.post("/servers/{server_id}/connect")
async def connect_server(
    server_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Manually connect (or reconnect) to an MCP server."""
    result = await db.execute(select(McpServer).where(McpServer.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found")

    # Disconnect first if already connected
    if mcp_registry.is_server_connected(server_id):
        await mcp_registry.disconnect_server(server_id)

    success = await mcp_registry.connect_server(server)
    return {"id": server_id, "connected": success}


# --- Credentials ---


@router.post("/servers/{server_id}/credentials")
async def store_server_credential(
    server_id: str,
    req: StoreCredentialRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Store an encrypted credential for an MCP server.

    If reconnect=true (default), attempts to reconnect the server after
    storing the credential. Returns the connection status.
    """
    result = await db.execute(select(McpServer).where(McpServer.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found")

    async def _store() -> tuple[Any, bool]:
        # Re-fetch + re-apply inside the retry — a lock rollback expires ORM
        # state and discards the header fix and credential row.
        row = await db.get(McpServer, server_id, populate_existing=True)
        if row is None:
            raise HTTPException(status_code=404, detail="MCP server not found")
        if req.credential_type == "api_key" and not row.headers:
            headers = mcp_catalog.api_key_headers(row.name, row.transport, row.url)
            if headers:
                row.headers = json.dumps(headers)
        cred = await mcp_creds.store_credential(
            db, server_id, req.credential_type, req.value, req.label
        )
        await db.commit()
        return cred, row.enabled

    cred, server_enabled = await retry_locked_transaction(_store, db, "store mcp credential")

    # Attempt reconnect with the new credential
    connected = False
    if server_enabled:
        # Disconnect first if currently connected (to restart with new cred)
        if mcp_registry.is_server_connected(server_id):
            await mcp_registry.disconnect_server(server_id)
        await mcp_registry.connect_server(server)
        connected = mcp_registry.is_server_connected(server_id)

    return {
        "id": cred.id,
        "credential_type": cred.credential_type,
        "label": cred.label,
        "connected": connected,
    }


@router.get("/servers/{server_id}/credentials")
async def list_server_credentials(
    server_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List credentials for a server (without the encrypted values)."""
    creds = await mcp_creds.list_credentials(db, server_id)
    return [
        {
            "id": c.id,
            "credential_type": c.credential_type,
            "label": c.label,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in creds
    ]


@router.delete("/servers/{server_id}/credentials/{credential_id}")
async def delete_server_credential(
    server_id: str,
    credential_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a credential from an MCP server."""

    async def _delete() -> bool:
        # delete_credential re-runs its lookup + delete inside the op.
        deleted = await mcp_creds.delete_credential(db, credential_id)
        await db.commit()
        return deleted

    deleted = await retry_locked_transaction(_delete, db, "delete mcp credential")
    if not deleted:
        raise HTTPException(status_code=404, detail="Credential not found")
    return {"deleted": True}


# --- OAuth ---


@router.post("/servers/{server_id}/oauth/start")
async def start_oauth(
    server_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Start an OAuth flow for an MCP server.

    Returns the authorize URL that the user should visit in their browser.
    """
    from ..mcp.oauth import start_oauth_flow

    result = await db.execute(select(McpServer).where(McpServer.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found")

    try:
        authorize_url = await start_oauth_flow(server)
        return {"authorize_url": authorize_url}
    except Exception as e:
        # Surface the underlying reason — the dashboard shows detail verbatim
        # and "Unable to start OAuth flow" alone forces a trip to the logs.
        raise HTTPException(status_code=400, detail=f"Unable to start OAuth flow: {e}") from e


@router.get("/oauth/callback")
async def oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Handle the OAuth callback redirect.

    This endpoint is called by the OAuth provider after the user authorizes.
    It resolves the pending OAuth flow and returns a simple HTML page telling
    the user they can close this tab. The dashboard polls for OAuth status
    and updates automatically — no redirect needed.
    """
    from fastapi.responses import HTMLResponse

    from ..mcp.oauth import handle_oauth_callback

    result_path = handle_oauth_callback(code=code or "", state=state, error=error)
    is_error = "oauth_error=" in result_path
    content = (
        """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>CaberOS OAuth</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; background: #fafaf9; color: #1c1c1c; }
  .card { text-align: center; padding: 2rem; }
  h1 { font-size: 1.25rem; margin-bottom: 0.5rem; }
  p { color: #666; font-size: 0.9rem; }
</style></head>
<body><div class="card"><h1>Authorization failed. Close this tab and try again.</h1><p>You can close this tab.</p></div></body></html>"""
        if is_error
        else """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>CaberOS OAuth</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; background: #fafaf9; color: #1c1c1c; }
  .card { text-align: center; padding: 2rem; }
  h1 { font-size: 1.25rem; margin-bottom: 0.5rem; }
  p { color: #666; font-size: 0.9rem; }
</style></head>
<body><div class="card"><h1>Authorization complete! You can close this tab and return to CaberOS.</h1><p>You can close this tab.</p></div></body></html>"""
    )
    return HTMLResponse(content=content, status_code=200)


@router.get("/servers/{server_id}/oauth/status")
async def oauth_status(
    server_id: str,
    operator: Operator = Depends(require_operator),
) -> dict:
    """Check the status of an OAuth flow for a server."""
    from ..mcp.oauth import get_pending_flow

    flow = get_pending_flow(server_id)
    if flow is None:
        return {"status": "none"}
    if flow.error:
        return {"status": "error", "error": flow.error}
    if flow.ready:
        return {"status": "completed"}
    if flow.completed:
        return {"status": "connecting"}
    return {"status": "pending", "authorize_url": flow.authorize_url}


# --- Bindings ---


@router.get("/bindings")
async def list_bindings(
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
    server_id: str | None = None,
) -> list[dict]:
    """List Contact → MCP server bindings."""
    bindings = await mcp_binding.list_bindings(db, server_id)
    # Enrich with contact and server names
    out = []
    for b in bindings:
        contact_result = await db.execute(select(Contact).where(Contact.id == b["contact_id"]))
        contact = contact_result.scalar_one_or_none()
        server_result = await db.execute(
            select(McpServer).where(McpServer.id == b["mcp_server_id"])
        )
        server = server_result.scalar_one_or_none()
        out.append(
            {
                **b,
                "contact_name": contact.name if contact else "unknown",
                "server_name": server.name if server else "unknown",
            }
        )
    return out


@router.post("/bindings")
async def create_binding(
    req: CreateBindingRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Bind a Contact to an MCP server with a specific credential."""
    # Verify the contact exists
    contact_result = await db.execute(select(Contact).where(Contact.id == req.contact_id))
    if contact_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Contact not found")

    # Verify the server exists
    server_result = await db.execute(select(McpServer).where(McpServer.id == req.mcp_server_id))
    if server_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="MCP server not found")

    # Verify the credential exists
    cred = await mcp_creds.get_credential(db, req.credential_id)
    if cred is None:
        raise HTTPException(status_code=404, detail="Credential not found")

    async def _create() -> Any:
        # create_binding re-runs its insert inside the op — a lock rollback
        # discards the pending binding row.
        binding = await mcp_binding.create_binding(
            db, req.contact_id, req.mcp_server_id, req.credential_id
        )
        await db.commit()
        return binding

    binding = await retry_locked_transaction(_create, db, "create mcp binding")
    return {
        "id": binding.id,
        "contact_id": binding.contact_id,
        "mcp_server_id": binding.mcp_server_id,
        "credential_id": binding.credential_id,
    }


@router.delete("/bindings/{binding_id}")
async def delete_binding(
    binding_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Unbind a Contact from an MCP server."""

    async def _delete() -> bool:
        deleted = await mcp_binding.delete_binding(db, binding_id)
        await db.commit()
        return deleted

    deleted = await retry_locked_transaction(_delete, db, "delete mcp binding")
    if not deleted:
        raise HTTPException(status_code=404, detail="Binding not found")
    return {"id": binding_id, "deleted": True}


# --- Catalog (marketplace) ---


@router.get("/catalog")
async def list_catalog(
    operator: Operator = Depends(require_operator),
    category: str | None = None,
    q: str | None = None,
) -> list[dict]:
    """Browse the MCP server catalog (static curated list)."""
    return mcp_catalog.list_catalog_entries(category=category, query=q)


@router.get("/catalog/categories")
async def list_catalog_categories(
    operator: Operator = Depends(require_operator),
) -> list[dict]:
    """List catalog categories with server counts."""
    return mcp_catalog.list_categories()


@router.post("/catalog/install")
async def install_from_catalog(
    req: InstallFromCatalogRequest,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Install a server from the catalog by name (one-click install)."""
    entry = mcp_catalog.get_catalog_entry(req.name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Catalog entry '{req.name}' not found")
    if entry.get("installable", True) is False:
        raise HTTPException(
            status_code=400,
            detail=f"{req.name} requires external setup before it can be added to CaberOS",
        )
    api_key = req.api_key.get_secret_value().strip() if req.api_key is not None else None
    if api_key is not None:
        if not api_key or "\n" in api_key or "\r" in api_key:
            raise HTTPException(status_code=422, detail="Enter a non-empty, single-line API key.")
        key_templates = {
            **(entry.get("env_template") or {}),
            **(entry.get("headers") or {}),
        }
        if not any("{{credential" in v for v in key_templates.values()):
            raise HTTPException(
                status_code=422, detail="This catalog server does not accept an API key."
            )

    # Check if a server with this name already exists
    result = await db.execute(select(McpServer).where(McpServer.name == req.name))
    if result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail=f"Server '{req.name}' is already configured")

    # Create the server config from the catalog entry
    args_json = json.dumps(entry.get("args")) if entry.get("args") else None
    env_json = json.dumps(entry.get("env_template")) if entry.get("env_template") else None

    # Build oauth_config for OAuth servers
    oauth_config_json = None
    if entry.get("auth_type") == "oauth":
        oauth_config_json = json.dumps(
            {
                "scope": entry.get("oauth_scope", ""),
                "redirect_uri": f"http://localhost:{settings.control_plane_port}/api/mcp/oauth/callback",
            }
        )

    async def _create() -> McpServer:
        # Re-stage inside the retry — a lock rollback discards pending rows.
        created = McpServer(
            name=entry["name"],
            transport=entry["transport"],
            command=entry.get("command"),
            args=args_json,
            url=entry.get("url"),
            headers=json.dumps(entry["headers"]) if entry.get("headers") else None,
            env_template=env_json,
            oauth_config=oauth_config_json,
            enabled=req.enabled,
        )
        db.add(created)
        await db.flush()
        if api_key is not None:
            await mcp_creds.store_credential(db, created.id, "api_key", api_key)
        await db.commit()
        return created

    server = await retry_locked_transaction(_create, db, "install catalog mcp server")
    await db.refresh(server)

    # Attempt to connect (will fail gracefully if credentials are needed but not set)
    connect_msg = None
    if req.enabled:
        if api_key is not None:
            await mcp_registry.connect_server(server)
            connect_msg = (
                "Connected successfully."
                if mcp_registry.is_server_connected(server.id)
                else "Server added but connection failed — check the API key."
            )
        elif entry.get("auth_type") == "api_key":
            connect_msg = "Server added. Configure API key to connect."
        elif entry.get("auth_type") == "oauth":
            key_templates = {
                **(entry.get("env_template") or {}),
                **(entry.get("headers") or {}),
            }
            if any("{{credential" in v for v in key_templates.values()):
                connect_msg = "Server added. Connect with OAuth or add an API key."
            else:
                connect_msg = "Server added. Click 'Connect OAuth' to authorize."
        else:
            await mcp_registry.connect_server(server)
            if mcp_registry.is_server_connected(server.id):
                connect_msg = "Connected successfully."
            else:
                connect_msg = "Server added but connection failed."

    return {
        "id": server.id,
        "name": server.name,
        "connected": mcp_registry.is_server_connected(server.id),
        "auth_type": entry.get("auth_type"),
        "message": connect_msg,
    }
