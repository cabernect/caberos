"""External channel API routes (Ticket 08c).

POST   /api/channels/{platform}/webhook   — webhook receiver (platform → CaberOS)
GET    /api/channels                      — list configured channels
POST   /api/channels                      — add a channel config
DELETE /api/channels/{id}                 — remove a channel config
POST   /api/channels/{id}/test            — send a test message
"""

import asyncio
import hmac
import json
import logging
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..channels import get_channel, reload_channel, remove_channel
from ..channels.base import OutboundMessage
from ..channels.modes import default_mode, supported_modes, valid_mode
from ..db import get_db, retry_locked_transaction
from ..models.channel_config import ChannelConfig
from ..redaction import (
    SECRET_KEY_RE,
    bound_payload,
    redact_json_with_secrets,
    redact_secrets,
    redact_with_secrets,
)
from ..secret_store import decrypt, encrypt

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/channels", tags=["channels"])


# --- Models ---


class ChannelCreate(BaseModel):
    platform: str  # "telegram", "discord", "zalo", ...
    agent_id: str
    bot_token: SecretStr  # plaintext in transit only — encrypted before storage
    app_token: SecretStr | None = None  # Slack app-level token (socket mode)
    webhook_secret: SecretStr | None = None
    enabled: bool = True
    mode: str | None = None  # platform-specific default when omitted
    extra_config: dict[str, Any] | None = None
    approval_policy: str = "deny"  # auto_approve, operator, deny
    # Inbound allow-list: null = anyone may message the agent; a list
    # (even empty) = only these chat IDs reach the pipeline. New Discord/Slack
    # configs must send the field explicitly; other platforms preserve omitted
    # as open. The same policy also gates decision replies.
    allowed_chat_ids: list[str] | None = None


class ChannelUpdate(BaseModel):
    """Partial update — all fields optional. bot_token=None means keep existing."""

    bot_token: SecretStr | None = None  # non-empty value replaces; absent/blank keeps
    app_token: SecretStr | None = None
    remove_bot_token: bool = False
    remove_app_token: bool = False
    webhook_secret: SecretStr | None = None
    remove_webhook_secret: bool = False
    enabled: bool | None = None
    mode: str | None = None
    approval_policy: str | None = None
    agent_id: str | None = None  # move the channel to a different agent
    # Use model_fields_set to distinguish "absent" (keep) from explicit null
    # (remove the allow-list — anyone may message).
    allowed_chat_ids: list[str] | None = None


class ChannelOut(BaseModel):
    id: str
    platform: str
    agent_id: str
    enabled: bool
    mode: str
    has_webhook_secret: bool
    webhook_url: str
    has_token: bool
    has_app_token: bool = False
    supported_modes: list[str] = []
    extra_config: dict[str, Any] | None = None
    approval_policy: str = "deny"
    allowed_chat_ids: list[str] | None = None
    # W6 audited media support for this platform's adapter — the UI uses
    # these to offer file delivery only where it can actually work.
    supports_inbound_media: bool = False
    supports_outbound_files: bool = False
    # D06 redacted lifecycle projection; never includes credentials.
    lifecycle: dict[str, Any] | None = None


class ChannelChatOut(BaseModel):
    chat_id: str
    allowed: bool  # passes the channel's inbound allow-list policy
    last_active: datetime | None = None
    reply_address: dict[str, str] | None = None


class ChannelTest(BaseModel):
    chat_id: str  # where to send the test message


def _secret_text(value: SecretStr | None) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def _validate_mode(platform: str, mode: str) -> None:
    if not valid_mode(platform, mode):
        allowed = ", ".join(supported_modes(platform))
        raise HTTPException(
            422,
            f"Unsupported {platform} mode; expected one of: {allowed}",
        )


def _contains_secret_key(value: Any, secrets=()) -> bool:
    if isinstance(value, dict):
        return any(
            SECRET_KEY_RE.search(str(key)) is not None
            or redact_with_secrets(str(key), secrets) != str(key)
            or _contains_secret_key(item, secrets)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_secret_key(item, secrets) for item in value)
    return isinstance(value, str) and (
        bool(redact_secrets(value)[1]) or redact_with_secrets(value, secrets) != value
    )


def _validate_extra_config(extra: dict[str, Any], secrets=()) -> None:
    if _contains_secret_key(extra, secrets):
        raise HTTPException(
            422,
            "Secrets are not allowed in extra_config; use the dedicated token/secret fields",
        )


# --- Routes ---


@router.get("")
async def list_channels(
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> list[ChannelOut]:
    """List all configured channels."""
    result = await db.execute(select(ChannelConfig).order_by(ChannelConfig.platform))
    configs = result.scalars().all()
    return [_config_to_out(c) for c in configs]


@router.get("/stream")
async def channel_lifecycle_stream(_op=Depends(require_operator)) -> StreamingResponse:
    """SSE fan-out of channel lifecycle transitions.

    Transient UI state only — nothing persisted; a missed frame is safe
    because GET /api/channels remains the authoritative projection.
    """
    from .. import channel_activity

    queue = channel_activity.subscribe()

    async def gen():
        try:
            yield f"data: {json.dumps({'type': 'hello'})}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=25.0)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(payload)}\n\n"
        finally:
            channel_activity.unsubscribe(queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("")
async def create_channel(
    req: ChannelCreate,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> ChannelOut:
    """Add a new channel configuration."""
    # Check for duplicate
    existing = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.platform == req.platform,
            ChannelConfig.agent_id == req.agent_id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, f"Channel {req.platform} already configured for this agent")

    mode = req.mode or default_mode(req.platform)
    _validate_mode(req.platform, mode)
    bot_token = _secret_text(req.bot_token)
    app_token = _secret_text(req.app_token)
    if not bot_token:
        raise HTTPException(422, "Bot token is required")
    if req.platform == "slack" and mode == "socket" and req.enabled and not app_token:
        raise HTTPException(422, "Slack socket mode requires an app-level token")
    if req.platform in {"discord", "slack"} and "allowed_chat_ids" not in req.model_fields_set:
        raise HTTPException(
            422,
            f"New {req.platform} channels require an explicit access selection: "
            "pass allowed_chat_ids as null for open access or a list for an allow-list",
        )

    extra = dict(req.extra_config or {})
    _validate_extra_config(extra, (bot_token, app_token, _secret_text(req.webhook_secret)))
    if req.allowed_chat_ids is not None:
        extra["allowed_chat_ids"] = [str(c) for c in req.allowed_chat_ids]

    config = ChannelConfig(
        id=str(uuid.uuid4()),
        platform=req.platform,
        agent_id=req.agent_id,
        encrypted_bot_token=encrypt(bot_token),
        encrypted_app_token=encrypt(app_token) if app_token else None,
        webhook_secret=_secret_text(req.webhook_secret),
        enabled=req.enabled,
        mode=mode,
        extra_config=json.dumps(extra) if extra else None,
        approval_policy=req.approval_policy,
    )

    async def _create() -> None:
        # Re-add inside the op — a lock rollback expunges the pending row;
        # the client-side uuid keeps the id stable across attempts.
        db.add(config)
        await db.commit()

    await retry_locked_transaction(_create, db, "create channel")
    await db.refresh(config)

    # Reload the channel in the registry
    await reload_channel(config)

    return _config_to_out(config)


@router.patch("/{config_id}")
async def update_channel(
    config_id: str,
    req: ChannelUpdate,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> ChannelOut:
    """Update a channel configuration. Only provided fields are changed."""
    result = await db.execute(select(ChannelConfig).where(ChannelConfig.id == config_id))
    config = result.scalar_one_or_none()
    if config is None:
        raise HTTPException(404, "Channel not found")

    old_agent_id = config.agent_id

    bot_token = _secret_text(req.bot_token)
    app_token = _secret_text(req.app_token)
    webhook_secret = _secret_text(req.webhook_secret)
    if req.remove_bot_token and bot_token:
        raise HTTPException(422, "Replace or remove the bot token, not both")
    if req.remove_app_token and app_token:
        raise HTTPException(422, "Replace or remove the app token, not both")
    if req.remove_webhook_secret and webhook_secret:
        raise HTTPException(422, "Replace or remove the webhook secret, not both")

    async def _apply() -> None:
        # Re-fetch inside the retry — a lock rollback expires ORM state and
        # discards every mutation below, so the whole span re-applies.
        cfg = await db.get(ChannelConfig, config_id, populate_existing=True)
        if cfg is None:
            raise HTTPException(404, "Channel not found")

        if req.remove_bot_token:
            cfg.encrypted_bot_token = ""
        elif bot_token:
            cfg.encrypted_bot_token = encrypt(bot_token)
        if req.remove_app_token:
            cfg.encrypted_app_token = None
        elif app_token:
            cfg.encrypted_app_token = encrypt(app_token)
        if req.remove_webhook_secret:
            cfg.webhook_secret = ""
        elif webhook_secret:
            cfg.webhook_secret = webhook_secret
        if req.enabled is not None:
            cfg.enabled = req.enabled
        if req.mode is not None:
            _validate_mode(cfg.platform, req.mode)
            cfg.mode = req.mode
        if (
            cfg.platform == "slack"
            and cfg.mode == "socket"
            and cfg.enabled
            and not cfg.encrypted_app_token
        ):
            raise HTTPException(422, "Slack socket mode requires an app-level token")
        if req.approval_policy is not None:
            cfg.approval_policy = req.approval_policy
        if req.agent_id is not None and req.agent_id != cfg.agent_id:
            # The registry keys channels by (platform, agent_id) — a duplicate
            # row would shadow the existing channel for the target agent.
            existing = await db.execute(
                select(ChannelConfig).where(
                    ChannelConfig.platform == cfg.platform,
                    ChannelConfig.agent_id == req.agent_id,
                )
            )
            if existing.scalar_one_or_none() is not None:
                raise HTTPException(
                    409, f"Channel {cfg.platform} already configured for that agent"
                )
            cfg.agent_id = req.agent_id
        if "allowed_chat_ids" in req.model_fields_set:
            extra = json.loads(cfg.extra_config) if cfg.extra_config else {}
            if req.allowed_chat_ids is None:
                extra.pop("allowed_chat_ids", None)
            else:
                extra["allowed_chat_ids"] = [str(c) for c in req.allowed_chat_ids]
            cfg.extra_config = json.dumps(extra) if extra else None

        await db.commit()

    await retry_locked_transaction(_apply, db, "update channel")
    await db.refresh(config)

    # Reload the channel in the registry. If the agent moved, the old
    # (platform, old_agent) key must be torn down separately — reload only
    # pops the current key.
    if req.agent_id is not None and req.agent_id != old_agent_id:
        await remove_channel(config.platform, old_agent_id)
    await reload_channel(config)

    return _config_to_out(config)


@router.delete("/{config_id}")
async def delete_channel(
    config_id: str,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> dict[str, str]:
    """Remove a channel configuration."""
    result = await db.execute(select(ChannelConfig).where(ChannelConfig.id == config_id))
    config = result.scalar_one_or_none()
    if config is None:
        raise HTTPException(404, "Channel not found")

    platform = config.platform
    agent_id = config.agent_id

    async def _delete() -> None:
        # Re-fetch inside the retry — a lock rollback expires ORM state.
        row = await db.get(ChannelConfig, config_id, populate_existing=True)
        if row is not None:
            await db.delete(row)
        await db.commit()

    await retry_locked_transaction(_delete, db, "delete channel")

    # Remove from active registry
    await remove_channel(platform, agent_id)

    return {"status": "deleted"}


@router.get("/{config_id}/chats")
async def list_channel_chats(
    config_id: str,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> dict[str, list[ChannelChatOut]]:
    """Recent native chat/thread destinations for pickers.

    ``chat_id`` remains the platform-native chat/channel ID. Thread or reply
    routing is exposed separately in ``reply_address`` so clients never need
    to parse composite conversation keys.
    """
    from ..models.run import Run
    from ..models.session import Session

    result = await db.execute(select(ChannelConfig).where(ChannelConfig.id == config_id))
    config = result.scalar_one_or_none()
    if config is None:
        raise HTTPException(404, "Channel not found")

    extra = json.loads(config.extra_config) if config.extra_config else {}
    allowed_ids = extra.get("allowed_chat_ids")
    allowed_set = set(allowed_ids) if isinstance(allowed_ids, list) else None

    def activity_key(value: datetime | None) -> float:
        return value.timestamp() if isinstance(value, datetime) else 0.0

    def picker_reply_address(chat_id: str, raw: str | None) -> dict[str, str] | None:
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        reply = {}
        for key in ("thread_id", "reply_to_message_id"):
            value = parsed.get(key)
            if value not in (None, ""):
                reply[key] = str(value)[:255]
        if not reply:
            return None
        reply["chat_id"] = chat_id
        return reply

    candidates: dict[tuple[str, str], dict[str, Any]] = {}

    def add_candidate(chat_id: str | None, raw_reply: str | None, active: datetime | None) -> None:
        if chat_id in (None, ""):
            return
        native_chat_id = str(chat_id)
        reply_address = picker_reply_address(native_chat_id, raw_reply)
        key = (native_chat_id, str((reply_address or {}).get("thread_id") or ""))
        current = candidates.get(key)
        if current is None or activity_key(active) >= activity_key(current["last_active"]):
            candidates[key] = {
                "chat_id": native_chat_id,
                "reply_address": reply_address,
                "last_active": active,
            }

    session_rows = (
        await db.execute(
            select(Session.external_user_id, Session.reply_address, Session.last_activity_at)
            .where(
                Session.agent_id == config.agent_id,
                Session.channel == config.platform,
                Session.external_user_id.is_not(None),
            )
            .order_by(Session.last_activity_at.desc())
            .limit(100)
        )
    ).all()
    for row in session_rows:
        add_candidate(row.external_user_id, row.reply_address, row.last_activity_at)

    run_rows = (
        await db.execute(
            select(Session.external_user_id, Run.reply_address, Run.started_at)
            .select_from(Run)
            .join(Session, Run.session_id == Session.id)
            .where(
                Session.agent_id == config.agent_id,
                Session.channel == config.platform,
                Session.external_user_id.is_not(None),
                Run.reply_address.is_not(None),
            )
            .order_by(Run.started_at.desc())
            .limit(100)
        )
    ).all()
    for row in run_rows:
        add_candidate(row.external_user_id, row.reply_address, row.started_at)

    for cid in allowed_set or ():
        add_candidate(str(cid), None, None)

    ordered = sorted(
        candidates.values(),
        key=lambda item: activity_key(item["last_active"]),
        reverse=True,
    )[:20]
    chats = [
        ChannelChatOut(
            chat_id=item["chat_id"],
            allowed=allowed_set is None or item["chat_id"] in allowed_set,
            last_active=item["last_active"],
            reply_address=item["reply_address"],
        )
        for item in ordered
    ]
    return {"chats": chats}


@router.post("/{config_id}/test")
async def test_channel(
    config_id: str,
    req: ChannelTest,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> dict[str, Any]:
    """Send a test message to verify the channel connection."""
    result = await db.execute(select(ChannelConfig).where(ChannelConfig.id == config_id))
    config = result.scalar_one_or_none()
    if config is None:
        raise HTTPException(404, "Channel not found")

    channel = get_channel(config.platform, config.agent_id)
    if channel is None:
        raise HTTPException(400, "Channel not active — check if enabled")

    outbound = OutboundMessage(
        session_id="test",
        text="✅ CaberOS channel test — connection working!",
        chat_id=req.chat_id,
    )
    try:
        return await channel.deliver(outbound)
    except Exception as exc:
        redacter = getattr(channel, "_redact_exception", None)
        return {
            "success": False,
            "error": redacter(exc) if redacter else redact_secrets(str(exc))[0],
            "uncertain": True,
        }


@router.post("/{platform}/webhook")
async def webhook_receiver(
    platform: str,
    request: Request,
    agent_id: str = Query(..., description="Agent ID to route the message to"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Receive a webhook from an external platform.

    This endpoint is public (no auth) — platforms can't authenticate.
    Security: if the channel has a webhook_secret configured, the request
    must authenticate with the platform signature where supported or the
    configured secret (via header/query param). Unauthenticated requests are
    rejected with 401.
    """
    # Get the channel config to check webhook secret
    result = await db.execute(
        select(ChannelConfig).where(
            ChannelConfig.platform == platform,
            ChannelConfig.agent_id == agent_id,
        )
    )
    config = result.scalar_one_or_none()

    if config is None:
        raise HTTPException(404, f"No {platform} channel for agent {agent_id}")
    if platform in ("discord", "slack"):
        raise HTTPException(
            410,
            f"{platform} webhook ingress is unsupported; use the configured "
            "streaming mode (Gateway/Socket) for messages",
        )

    # Read the exact bytes before authentication: Zalo OA's signature covers
    # the unchanged JSON body, so parsing/re-serializing it would verify the
    # wrong data.
    body = await request.body()

    # Verify webhook authentication if configured. Telegram/Zalo Bot use the
    # configured static secret header/query. Zalo OA additionally accepts its
    # platform X-ZEvent-Signature; the static path remains for documented
    # reverse-proxy/manual webhook setups.
    if config.webhook_secret:
        provided = (
            request.headers.get("X-Webhook-Secret")
            or request.headers.get("X-Bot-Api-Secret-Token")
            or request.query_params.get("webhook_secret")
        )
        verified = bool(provided) and hmac.compare_digest(provided, config.webhook_secret)
        if not verified and platform == "zalo_oa":
            from ..channels.zalo_oa import verify_zalo_oa_signature

            verified = verify_zalo_oa_signature(
                body,
                config.webhook_secret,
                request.headers.get("X-ZEvent-Signature") or "",
            )
        if not verified:
            raise HTTPException(401, "Invalid or missing webhook secret")

    # Get the channel instance
    channel = get_channel(platform, agent_id)
    if channel is None:
        if config.enabled:
            raise HTTPException(503, f"{platform} channel is configured but not running yet")
        raise HTTPException(404, f"No active {platform} channel for agent {agent_id}")
    if not channel.lifecycle_status()["ready"]:
        raise HTTPException(503, "Channel identity is not verified yet")

    # Parse the webhook payload
    try:
        raw_payload = json.loads(body)
    except Exception:
        raise HTTPException(400, "Invalid JSON payload")

    # Parse into InboundMessage
    inbound = await channel.receive(raw_payload)
    if inbound is None:
        return {"status": "ignored", "reason": "non-text message or unsupported payload"}

    has_media = bool(inbound.attachments)

    # "chatid" self-discovery replies even to unlisted chats — it only echoes
    # the sender's own ID (v0.2.8). Media messages never trigger it.
    from ..channels.decisions import maybe_handle_decision, maybe_reply_chat_id

    if not has_media and await maybe_reply_chat_id(
        platform=platform, agent_id=agent_id, inbound=inbound
    ):
        return {"status": "chat_id"}

    if not await channel.chat_allowed_verified(inbound.external_user_id, channel.allowed_chat_ids):
        return {"status": "ignored", "reason": "chat not in allow list"}

    # Decision commands never fire on media — a caption can't authorize.
    if not has_media and inbound.notice is None:
        if await maybe_handle_decision(platform=platform, agent_id=agent_id, inbound=inbound):
            return {"status": "decision"}

    # Channel-level notices (unsupported media) reply without an agent run.
    if inbound.notice and not inbound.attachments and not inbound.text.strip():
        await channel.deliver(
            OutboundMessage(
                session_id="",
                text=inbound.notice,
                chat_id=inbound.external_user_id,
            )
        )
        return {"status": "notice"}

    # Durable admission (v0.2.10 W2/D05): commit BEFORE the webhook ACK so a
    # retry after a crash dedups instead of re-running, and the FIFO lane
    # owns media download, the run and reply delivery.
    from ..channels.admission import (
        AdmissionOverload,
        admit_and_drain,
        serialize_inbound_payload,
    )

    chat_id = inbound.external_user_id
    connection = channel.channel_config_id or config.id
    event_identity = str(
        raw_payload.get("update_id") or raw_payload.get("event_id") or inbound.message_id
    )
    # Adapters own D03 canonicalization. The legacy-shaped fallback exists
    # only for test/custom adapters that have not populated the fields yet.
    conversation_key = inbound.conversation_key or f"{platform}:{connection}:{chat_id}"
    actor_id = inbound.actor_id or str(
        (
            (raw_payload.get("message") or raw_payload.get("channel_post") or {}).get("from") or {}
        ).get("id", "")
    )
    event_identity = inbound.event_id or event_identity
    dedup_key = f"{platform}:{connection}:{event_identity}"
    try:
        await admit_and_drain(
            platform=platform,
            channel_config_id=config.id,
            agent_id=agent_id,
            conversation_key=conversation_key,
            actor_id=actor_id,
            event_id=event_identity,
            dedup_key=dedup_key,
            payload=serialize_inbound_payload(inbound, channel._secret_values()),
        )
    except AdmissionOverload as exc:
        log.error("webhook admission refused — %s", exc)
        raise HTTPException(503, "overloaded — retry later") from exc

    return {"status": "accepted"}


def _config_to_out(config: ChannelConfig) -> ChannelOut:
    """Convert a ChannelConfig to a ChannelOut response."""
    from ..channels.registry import _channel_classes

    raw_extra = json.loads(config.extra_config) if config.extra_config else None
    extra = None
    if isinstance(raw_extra, dict):
        # ChannelConfig.extra_config is generic JSON, so the read boundary gets
        # the same fail-closed secret scrub as observability payloads. Existing
        # rows with legacy secret-looking keys are redacted rather than echoed.
        secrets = [config.webhook_secret]
        for encrypted in (config.encrypted_bot_token, config.encrypted_app_token):
            if encrypted:
                try:
                    secrets.append(decrypt(encrypted))
                except Exception:
                    pass
        scrubbed = redact_json_with_secrets(raw_extra, secrets)
        extra, _, _ = bound_payload(scrubbed, budget=4000)
    cls = _channel_classes.get(config.platform)
    # Build the webhook URL
    webhook_url = f"/api/channels/{config.platform}/webhook?agent_id={config.agent_id}"
    channel = get_channel(config.platform, config.agent_id)
    if config.enabled and not config.encrypted_bot_token:
        lifecycle = {
            "state": "error",
            "ready": False,
            "error": "bot token missing",
            "transition_at": None,
            "last_ready_at": None,
            "identity": {},
        }
    elif channel is not None and config.enabled:
        lifecycle = channel.lifecycle_status()
    elif config.enabled:
        # Enabled configuration without an owner is not merely disabled —
        # instantiation/startup failed before the instance could carry state.
        lifecycle = {
            "state": "error",
            "ready": False,
            "error": "channel is enabled but not running",
            "transition_at": None,
            "last_ready_at": None,
            "identity": {},
        }
    else:
        lifecycle = {
            "state": "disabled",
            "ready": False,
            "error": None,
            "transition_at": None,
            "last_ready_at": None,
            "identity": {},
        }
    return ChannelOut(
        id=config.id,
        platform=config.platform,
        agent_id=config.agent_id,
        enabled=config.enabled,
        mode=config.mode,
        has_webhook_secret=bool(config.webhook_secret),
        webhook_url=webhook_url,
        has_token=bool(config.encrypted_bot_token),
        has_app_token=bool(config.encrypted_app_token),
        supported_modes=list(supported_modes(config.platform)),
        extra_config=extra,
        approval_policy=config.approval_policy or "deny",
        allowed_chat_ids=extra.get("allowed_chat_ids") if extra else None,
        supports_inbound_media=bool(getattr(cls, "supports_inbound_media", False)),
        supports_outbound_files=bool(getattr(cls, "supports_outbound_files", False)),
        lifecycle=lifecycle,
    )
