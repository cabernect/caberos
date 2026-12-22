"""MCP OAuth flow — integrates with the MCP SDK's OAuthClientProvider.

For remote MCP servers (HTTP transport) that require OAuth, this module:
  1. Provides a TokenStorage backed by our encrypted credential store
  2. Manages the OAuth redirect/callback flow via a pending-state registry
  3. Creates OAuthClientProvider instances for use with streamablehttp_client

The flow:
  - User clicks "Connect with OAuth" in the dashboard
  - Backend calls start_oauth_flow(server) which creates an OAuthClientProvider
    and triggers the OAuth flow. The redirect_handler captures the authorize URL.
  - The authorize URL is returned to the frontend, which opens it in a new tab.
  - The MCP provider redirects back to our callback URL.
  - The callback_handler in the OAuthClientProvider receives the code+state,
    exchanges it for a token, and stores it via TokenStorage.
  - The server is now connected with the OAuth token.

For stdio servers that need OAuth (e.g. Google Drive, Gmail), the OAuth token
is obtained via a separate flow and stored as an env_template credential.
"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import quote

from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.exceptions import OAuthFlowError
from mcp.client.auth.utils import (
    credentials_match_issuer,
    issuers_match,
    validate_metadata_issuer,
)

from ..db import async_session_factory, retry_locked_transaction
from ..models.mcp import McpServer
from . import credentials as mcp_creds
from .client import _ensure_user_agent
from .transport import PolicyTransport

log = logging.getLogger("agentos.mcp.oauth")

TOKEN_REFRESH_SKEW_SECONDS = 5 * 60


def should_refresh_access_token(
    expires_at: float | None,
    now: float,
    skew: int = TOKEN_REFRESH_SKEW_SECONDS,
) -> bool:
    return expires_at is not None and expires_at - now <= skew


# --- Pending OAuth flows ---
# Maps server_id → OAuthFlowState (in-memory, not persisted)
_pending_flows: dict[str, OAuthFlowState] = {}


class OAuthFlowState:
    """Tracks an in-progress OAuth flow for a server."""

    def __init__(self, server_id: str) -> None:
        self.server_id = server_id
        self.authorize_url: str | None = None
        self.expected_state: str | None = None  # set when authorize URL is captured
        self.callback_future: asyncio.Future[tuple[str, str | None]] = asyncio.Future()
        self.error: str | None = None
        self.completed: bool = False
        self.ready: bool = False

    def set_authorize_url(self, url: str) -> None:
        self.authorize_url = url
        # Extract state from the authorize URL query params
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        if "state" in params:
            self.expected_state = params["state"][0]

    def resolve_callback(self, code: str, state: str | None = None) -> None:
        """Resolve the callback — called when the OAuth redirect comes back."""
        if not self.callback_future.done():
            self.callback_future.set_result((code, state))
        self.completed = True

    def reject(self, error: str) -> None:
        """Reject the flow — called on error."""
        self.error = error
        if not self.callback_future.done():
            self.callback_future.set_exception(RuntimeError(error))


# --- TokenStorage implementation ---


class EncryptedTokenStorage:
    """TokenStorage protocol implementation backed by encrypted credentials.

    Stores OAuth tokens and client info in the mcp_server_credentials table
    using Fernet encryption. Both are persisted so that token refresh works
    across app restarts — without persisted client_info, the MCP SDK's
    can_refresh_token() returns False and falls back to full re-authorization.
    """

    def __init__(self, server_id: str) -> None:
        self.server_id = server_id

    async def get_tokens(self):
        """Retrieve stored OAuth tokens.

        If expires_at is stored, computes remaining expires_in so the SDK can
        correctly determine token validity after app restart.
        """
        import time

        from mcp.shared.auth import OAuthToken

        async with async_session_factory() as db:
            creds = await mcp_creds.list_credentials(db, self.server_id)
            for cred in creds:
                if cred.credential_type == "oauth_token":
                    value = mcp_creds.decrypt_credential(cred)
                    if isinstance(value, dict):
                        # Compute remaining lifetime from stored expires_at
                        expires_at = value.get("expires_at")
                        stored_expires_in = value.get("expires_in")
                        if expires_at is not None:
                            remaining = int(expires_at - time.time())
                            expires_in = remaining if remaining > 0 else 0
                        else:
                            expires_in = stored_expires_in
                        return OAuthToken(
                            access_token=value.get("access_token", ""),
                            token_type=value.get("token_type", "Bearer"),
                            expires_in=expires_in,
                            scope=value.get("scope"),
                            refresh_token=value.get("refresh_token"),
                        )
        return None

    async def set_tokens(self, tokens) -> None:
        """Store OAuth tokens (replaces any existing oauth_token credential).

        Also stores expires_at (absolute Unix timestamp) so that token_expiry_time
        can be restored across app restarts. Without this, the MCP SDK thinks the
        token is still valid (token_expiry_time=None → is_token_valid()=True),
        sends an expired access token, gets 401, and falls back to full
        re-authorization instead of using the refresh token.
        """
        import time

        expires_in = tokens.expires_in
        expires_at = (time.time() + int(expires_in)) if expires_in is not None else None
        token_dict = {
            "access_token": tokens.access_token,
            "token_type": tokens.token_type or "Bearer",
            "expires_in": tokens.expires_in,
            "expires_at": expires_at,
            "scope": tokens.scope,
            "refresh_token": tokens.refresh_token,
        }
        async with async_session_factory() as db:

            async def _op() -> None:
                # Re-list inside the retried op — a lock rollback expires
                # ORM state, and the delete+store must re-derive from fresh
                # rows on every attempt.
                creds = await mcp_creds.list_credentials(db, self.server_id)
                for cred in creds:
                    if cred.credential_type == "oauth_token":
                        await mcp_creds.delete_credential(db, cred.id)
                # Store the new token
                await mcp_creds.store_credential(
                    db, self.server_id, "oauth_token", token_dict, label="OAuth token"
                )
                await db.commit()

            await retry_locked_transaction(_op, db, "store oauth token")

    async def get_client_info(self):
        """Retrieve stored OAuth client info (for token refresh across restarts)."""
        from mcp.shared.auth import OAuthClientInformationFull

        async with async_session_factory() as db:
            creds = await mcp_creds.list_credentials(db, self.server_id)
            for cred in creds:
                if cred.credential_type == "oauth_client_info":
                    value = mcp_creds.decrypt_credential(cred)
                    if isinstance(value, dict):
                        try:
                            return OAuthClientInformationFull.model_validate(value)
                        except Exception:
                            log.warning(
                                "Failed to parse stored OAuth client info for %s", self.server_id
                            )
                            return None
        return None

    async def set_client_info(self, client_info) -> None:
        """Store OAuth client info so refresh works after app restart."""
        if client_info is None:
            return
        try:
            info_dict = client_info.model_dump(mode="json", exclude_none=True)
        except Exception:
            log.warning("Failed to serialize OAuth client info for %s", self.server_id)
            return
        async with async_session_factory() as db:

            async def _op() -> None:
                creds = await mcp_creds.list_credentials(db, self.server_id)
                for cred in creds:
                    if cred.credential_type == "oauth_client_info":
                        await mcp_creds.delete_credential(db, cred.id)
                await mcp_creds.store_credential(
                    db, self.server_id, "oauth_client_info", info_dict, label="OAuth client info"
                )
                await db.commit()

            await retry_locked_transaction(_op, db, "store oauth client info")

    async def get_oauth_metadata(self):
        """Retrieve stored OAuth authorization-server metadata."""
        from mcp.shared.auth import OAuthMetadata

        async with async_session_factory() as db:
            creds = await mcp_creds.list_credentials(db, self.server_id)
            for cred in creds:
                if cred.credential_type == "oauth_metadata":
                    value = mcp_creds.decrypt_credential(cred)
                    if isinstance(value, dict):
                        try:
                            return OAuthMetadata.model_validate(value)
                        except Exception:
                            log.warning(
                                "Failed to parse stored OAuth metadata for %s", self.server_id
                            )
                            return None
        return None

    async def set_oauth_metadata(self, metadata) -> None:
        """Store OAuth authorization-server metadata for token refresh."""
        if metadata is None:
            return
        try:
            metadata_dict = metadata.model_dump(mode="json", exclude_none=True)
        except Exception:
            log.warning("Failed to serialize OAuth metadata for %s", self.server_id)
            return
        async with async_session_factory() as db:

            async def _op() -> None:
                creds = await mcp_creds.list_credentials(db, self.server_id)
                for cred in creds:
                    if cred.credential_type == "oauth_metadata":
                        await mcp_creds.delete_credential(db, cred.id)
                await mcp_creds.store_credential(
                    db, self.server_id, "oauth_metadata", metadata_dict, label="OAuth metadata"
                )
                await db.commit()

            await retry_locked_transaction(_op, db, "store oauth metadata")

    async def get_protected_resource_metadata(self):
        """Retrieve stored OAuth protected-resource metadata."""
        from mcp.shared.auth import ProtectedResourceMetadata

        async with async_session_factory() as db:
            creds = await mcp_creds.list_credentials(db, self.server_id)
            for cred in creds:
                if cred.credential_type == "protected_resource_metadata":
                    value = mcp_creds.decrypt_credential(cred)
                    if isinstance(value, dict):
                        try:
                            return ProtectedResourceMetadata.model_validate(value)
                        except Exception:
                            log.warning(
                                "Failed to parse stored protected resource metadata for %s",
                                self.server_id,
                            )
                            return None
        return None

    async def set_protected_resource_metadata(self, metadata) -> None:
        """Store OAuth protected-resource metadata for token refresh."""
        if metadata is None:
            return
        try:
            metadata_dict = metadata.model_dump(mode="json", exclude_none=True)
        except Exception:
            log.warning("Failed to serialize protected resource metadata for %s", self.server_id)
            return
        async with async_session_factory() as db:

            async def _op() -> None:
                creds = await mcp_creds.list_credentials(db, self.server_id)
                for cred in creds:
                    if cred.credential_type == "protected_resource_metadata":
                        await mcp_creds.delete_credential(db, cred.id)
                await mcp_creds.store_credential(
                    db,
                    self.server_id,
                    "protected_resource_metadata",
                    metadata_dict,
                    label="Protected resource metadata",
                )
                await db.commit()

            await retry_locked_transaction(_op, db, "store protected resource metadata")


class CaberOSOAuthProvider(OAuthClientProvider):
    async def _initialize(self) -> None:
        await super()._initialize()
        # The parent marks initialization complete before our cached metadata
        # is loaded. A validation failure must not let the next call skip it.
        self._initialized = False
        self._prepare_refresh_window()
        # Reload persisted OAuth metadata so token refresh can use the correct
        # token endpoint on reconnect, even when the authorization server is on
        # a different origin than the protected MCP resource.
        if self.context.oauth_metadata is None and hasattr(
            self.context.storage, "get_oauth_metadata"
        ):
            self.context.oauth_metadata = await self.context.storage.get_oauth_metadata()
        if self.context.protected_resource_metadata is None and hasattr(
            self.context.storage, "get_protected_resource_metadata"
        ):
            self.context.protected_resource_metadata = (
                await self.context.storage.get_protected_resource_metadata()
            )
        try:
            if self.context.protected_resource_metadata is not None:
                prm = self.context.protected_resource_metadata
                if not prm.resource:
                    raise OAuthFlowError("Stored OAuth resource binding is missing.")
                await self._validate_resource_match(prm)
                self.context.auth_server_url = self._select_authorization_server(
                    [str(url) for url in prm.authorization_servers]
                )
            expected = self._expected_issuer()
            if self.context.oauth_metadata is not None:
                if self.context.auth_server_url is None and issuers_match(
                    str(self.context.oauth_metadata.issuer), expected
                ):
                    expected = str(self.context.oauth_metadata.issuer)
                validate_metadata_issuer(self.context.oauth_metadata, expected)
            if self.context.client_info is not None and not credentials_match_issuer(
                self.context.client_info, expected, self.context.client_metadata_url
            ):
                raise OAuthFlowError("Stored OAuth client does not match the issuer.")
        except (OAuthFlowError, IndexError):
            self.context.clear_tokens()
            self.context.oauth_metadata = None
            self.context.protected_resource_metadata = None
            self.context.auth_server_url = None
            raise OAuthFlowError(
                "Stored OAuth metadata failed binding validation; reconnect required."
            ) from None
        self._initialized = True

    def _prepare_refresh_window(self) -> None:
        if self.context.current_tokens and self.context.current_tokens.expires_in is not None:
            self.context.update_token_expiry(self.context.current_tokens)
            import time

            if should_refresh_access_token(self.context.token_expiry_time, time.time()):
                # Force a refresh by making the token look expired. Use a
                # non-zero timestamp in the past — `OAuthContext.is_token_valid()`
                # treats a 0/falsy token_expiry_time as "no expiry" and would
                # otherwise consider the token still valid, skipping refresh.
                self.context.token_expiry_time = time.time() - 1

    async def async_auth_flow(self, request):
        async with self.context.lock:
            if not self._initialized:
                await self._initialize()
            self._prepare_refresh_window()

        parent_flow = super().async_auth_flow(request)
        try:
            next_request = await parent_flow.__anext__()
            while True:
                response = yield next_request
                try:
                    next_request = await parent_flow.asend(response)
                except StopAsyncIteration:
                    return
        finally:
            await parent_flow.aclose()


# --- OAuth flow management ---


def get_pending_flow(server_id: str) -> OAuthFlowState | None:
    """Get the pending OAuth flow for a server, if any."""
    return _pending_flows.get(server_id)


def cancel_flow(server_id: str) -> None:
    """Cancel a pending OAuth flow."""
    flow = _pending_flows.pop(server_id, None)
    if flow and not flow.callback_future.done():
        flow.reject("Flow cancelled")


async def start_oauth_flow(server: McpServer) -> str:
    """Start an OAuth flow for an MCP server.

    Creates an OAuthClientProvider and drives the OAuth flow by making
    an initial request to the server. The server returns 401, which
    triggers the OAuth metadata discovery → client registration →
    authorize URL flow.

    Returns the authorize URL for the user to visit.
    """
    if not server.url:
        raise ValueError("OAuth flow requires a server URL (HTTP transport)")

    # Cancel any existing flow for this server
    cancel_flow(server.id)

    flow = OAuthFlowState(server.id)
    _pending_flows[server.id] = flow

    # Build the OAuth client metadata
    from mcp.shared.auth import OAuthClientMetadata

    redirect_uri = _get_redirect_uri()
    client_metadata = OAuthClientMetadata(
        redirect_uris=[redirect_uri],
        token_endpoint_auth_method="none",  # PKCE flow (public client)
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        client_name="CaberOS",
        scope=_get_scope(server),
    )

    storage = EncryptedTokenStorage(server.id)

    async def redirect_handler(url: str):
        """Called by the OAuth provider with the authorize URL."""
        log.info("OAuth authorization URL received for server %s", server.id)
        flow.set_authorize_url(url)

    async def callback_handler():
        """Called by the OAuth provider to wait for the callback.

        Times out after 5 minutes so the flow doesn't hang forever if the
        user closes the OAuth tab without completing it.
        Returns an AuthorizationCodeResult (mcp v2 API).
        """
        from mcp.shared.auth import AuthorizationCodeResult

        log.info("OAuth callback_handler waiting for redirect...")
        try:
            code, state = await asyncio.wait_for(flow.callback_future, timeout=300.0)
            return AuthorizationCodeResult(code=code, state=state)
        except TimeoutError:
            flow.reject("OAuth timed out — user did not complete authorization in 5 minutes")
            raise TimeoutError("OAuth authorization timed out (5 minutes)") from None

    auth = CaberOSOAuthProvider(
        server_url=server.url,
        client_metadata=client_metadata,
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )

    # Drive the OAuth flow in the background by making a request to the
    # actual server URL. The 401 response triggers the full OAuth flow.
    log.info("Starting OAuth flow for server %s", server.id)
    asyncio.create_task(_run_oauth_flow(server.id, server.url, auth, flow))

    # Wait for the authorize URL to be available (up to 30 seconds)
    # The OAuth metadata discovery + client registration can take a few seconds
    for _ in range(300):
        if flow.authorize_url:
            log.info("OAuth authorize URL ready for server %s", server.id)
            return flow.authorize_url
        if flow.error:
            raise RuntimeError(flow.error)
        await asyncio.sleep(0.1)

    # If we get here, the flow didn't produce an authorize URL in time
    cancel_flow(server.id)
    raise RuntimeError(
        "OAuth flow timed out — the server may not support MCP OAuth. "
        "Check that the server URL is correct and the server supports "
        "OAuth 2.1 with PKCE (RFC 8252)."
    )


async def _connect_after_oauth(server_id: str) -> None:
    from sqlalchemy import select

    from . import registry as mcp_registry

    async with async_session_factory() as db:
        server = await db.scalar(select(McpServer).where(McpServer.id == server_id))
    if server is None:
        raise ConnectionError("MCP server was removed during OAuth authorization")

    connected = await mcp_registry.connect_server(server)
    if not connected:
        error = mcp_registry.get_connect_error(server_id)
        raise ConnectionError(error or "MCP server connection failed after OAuth authorization")


async def _persist_oauth_metadata(auth) -> None:
    """Persist discovered OAuth metadata so reconnects can refresh tokens."""
    if auth.context.protected_resource_metadata is not None and hasattr(
        auth.context.storage, "set_protected_resource_metadata"
    ):
        try:
            await auth.context.storage.set_protected_resource_metadata(
                auth.context.protected_resource_metadata
            )
        except Exception:
            log.debug("Failed to persist protected resource metadata", exc_info=True)
    if auth.context.oauth_metadata is not None and hasattr(
        auth.context.storage, "set_oauth_metadata"
    ):
        try:
            await auth.context.storage.set_oauth_metadata(auth.context.oauth_metadata)
        except Exception:
            log.debug("Failed to persist OAuth metadata", exc_info=True)


async def _run_oauth_flow(server_id: str, server_url: str, auth, flow: OAuthFlowState) -> None:
    """Run the OAuth flow in the background.

    Makes an initial request to the server URL using httpx with the
    OAuthClientProvider as the auth. The 401 response triggers the
    full OAuth flow:
    1. Discover OAuth metadata (protected resource + authorization server)
    2. Register client (dynamic client registration)
    3. redirect_handler called with authorize URL
    4. callback_handler waits for the OAuth redirect
    5. Code exchanged for token
    6. Token stored via EncryptedTokenStorage
    7. Original request retried with token
    """
    import httpx2

    try:
        log.info("OAuth flow: making initial request for server %s", server_id)
        # No keep-alive: some servers (e.g. mcp.tradingview.com) reply 401
        # with Connection: keep-alive yet immediately close the socket; a
        # pooled client then writes the metadata GET onto the dead connection
        # and dies with RemoteProtocolError.
        async with httpx2.AsyncClient(
            auth=auth,
            timeout=30.0,
            limits=httpx2.Limits(max_keepalive_connections=0),
            event_hooks={"request": [_ensure_user_agent]},
            transport=PolicyTransport(server_url),
            trust_env=False,
            follow_redirects=False,
        ) as client:
            # Make a request to the actual server URL to trigger the 401.
            # The Accept header is required: MCP servers answer 406 (not the
            # 401 Bearer challenge) without it, which never starts the flow.
            resp = None
            try:
                resp = await client.post(
                    server_url,
                    json={
                        "jsonrpc": "2.0",
                        "method": "initialize",
                        "id": 1,
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "caberos", "version": "0.2.0"},
                        },
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    },
                )
                log.info("OAuth flow: initial request returned status %s", resp.status_code)
            except httpx2.HTTPStatusError as e:
                log.info("OAuth flow: HTTPStatusError (expected): %s", e)
            except Exception as e:
                log.info("OAuth flow failed: %s: %s", type(e).__name__, e)
                flow.reject(str(e))
                return

        if not flow.completed:
            # The request finished without the provider driving authorization —
            # no Bearer challenge seen, or the server isn't OAuth-protected.
            # Connecting now would just re-fail; report the real answer instead.
            status = resp.status_code if resp is not None else "unknown"
            flow.reject(
                f"OAuth flow did not start — the server answered HTTP {status} "
                "without an OAuth challenge. Check the URL and that the server "
                "supports MCP OAuth."
            )
            return

        await _persist_oauth_metadata(auth)
        await _connect_after_oauth(server_id)
        flow.ready = True
        log.info("OAuth flow completed and MCP server connected for %s", server_id)

    except Exception as e:
        log.exception("OAuth flow failed for server %s", server_id)
        flow.reject(str(e))
    finally:
        await _persist_oauth_metadata(auth)
        # Clean up the pending flow after a short delay (gives the frontend
        # a chance to poll and see the error status before we remove it)
        await asyncio.sleep(10.0)
        _pending_flows.pop(server_id, None)


def _frontend_base() -> str:
    """Get the frontend base URL for redirects after OAuth callback.

    Returns empty string — we serve a simple HTML page from the callback
    endpoint for all clients (web and desktop). The dashboard polls for
    OAuth status and updates automatically.
    """
    return ""


def handle_oauth_callback(code: str, state: str | None = None, error: str | None = None) -> str:
    """Handle the OAuth callback redirect.

    Called when the OAuth provider redirects back to our callback URL.
    Resolves the pending flow's callback_future.

    Returns an absolute URL to redirect the browser to (the frontend MCPs page).
    The OAuth callback hits the backend (:8081), but the user needs to land on
    the frontend (:5173) to see the dashboard.
    """
    base = _frontend_base()
    if error:
        # Find the pending flow and reject it
        for server_id, flow in list(_pending_flows.items()):
            flow.reject(error)
        return f"{base}/mcps?oauth_error={quote(error, safe='')}"

    # Find the pending flow — we don't know which server this is for from the
    # callback alone, so we resolve the first pending flow.
    # In practice, there should only be one pending flow at a time.
    # Validate the state parameter if the flow has one (CSRF protection).

    for server_id, flow in list(_pending_flows.items()):
        if not flow.completed:
            if flow.expected_state and state != flow.expected_state:
                flow.reject("OAuth state mismatch — possible CSRF attack")
                return f"{base}/mcps?oauth_error=state_mismatch"
            flow.resolve_callback(code, state)
            return f"{base}/mcps?oauth_connected={server_id}"

    # No pending flow found
    return f"{base}/mcps?oauth_error=no_pending_flow"


def _get_redirect_uri() -> str:
    """Get the OAuth callback URL (on the backend)."""
    from ..config import settings

    port = getattr(settings, "control_plane_port", 8081)
    # OAuth providers typically can't reach 127.0.0.1 during local dev,
    # so use localhost which is universally recognized
    return f"http://localhost:{port}/api/mcp/oauth/callback"


def _get_scope(server: McpServer) -> str:
    """Get the OAuth scope for a server."""
    if server.oauth_config:
        config = json.loads(server.oauth_config)
        return config.get("scope", "")
    return ""


def has_oauth_token(server_id: str) -> bool:
    """Check if a server has a stored OAuth token (without decrypting)."""
    flow = _pending_flows.get(server_id)
    if flow and flow.completed:
        return True
    # Check DB — but this is sync, so we return True optimistically
    # The actual check happens in connect_server
    return False
