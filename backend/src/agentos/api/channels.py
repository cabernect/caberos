"""External channel API routes (Ticket 08c).

POST   /api/channels/{platform}/webhook   — webhook receiver (platform → CaberOS)
GET    /api/channels                      — list configured channels
POST   /api/channels                      — add a channel config
DELETE /api/channels/{id}                 — remove a channel config
POST   /api/channels/{id}/test            — send a test message
"""

import hmac
import json
import logging
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import require_operator
from ..channels import get_channel, reload_channel, remove_channel
from ..channels.base import OutboundMessage
from ..db import get_db
from ..models.channel_config import ChannelConfig
from ..secret_store import encrypt

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/channels", tags=["channels"])


# --- Models ---


class ChannelCreate(BaseModel):
    platform: str  # "telegram", "discord", "zalo", ...
    agent_id: str
    bot_token: str  # plaintext — encrypted before storage
    webhook_secret: str = ""
    enabled: bool = True
    mode: str = "polling"  # "polling" or "webhook"
    extra_config: dict[str, Any] | None = None
    approval_policy: str = "deny"  # auto_approve, operator, deny
    # Inbound allow-list: null/omitted = anyone may message the agent; a list
    # (even empty) = only these chat IDs reach the pipeline. The same policy
    # also gates decision replies (approve/reject/answer <ref>) — whoever may
    # chat may decide (v0.2.8).
    allowed_chat_ids: list[str] | None = None


class ChannelUpdate(BaseModel):
    """Partial update — all fields optional. bot_token=None means keep existing."""

    bot_token: str | None = None  # if provided, re-encrypt and update
    webhook_secret: str | None = None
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


class ChannelTest(BaseModel):
    chat_id: str  # where to send the test message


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

    extra = dict(req.extra_config or {})
    if req.allowed_chat_ids is not None:
        extra["allowed_chat_ids"] = [str(c) for c in req.allowed_chat_ids]

    config = ChannelConfig(
        id=str(uuid.uuid4()),
        platform=req.platform,
        agent_id=req.agent_id,
        encrypted_bot_token=encrypt(req.bot_token),
        webhook_secret=req.webhook_secret,
        enabled=req.enabled,
        mode=req.mode,
        extra_config=json.dumps(extra) if extra else None,
        approval_policy=req.approval_policy,
    )
    db.add(config)
    await db.commit()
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

    if req.bot_token is not None:
        config.encrypted_bot_token = encrypt(req.bot_token)
    if req.webhook_secret is not None:
        config.webhook_secret = req.webhook_secret
    if req.enabled is not None:
        config.enabled = req.enabled
    if req.mode is not None:
        config.mode = req.mode
    if req.approval_policy is not None:
        config.approval_policy = req.approval_policy
    if req.agent_id is not None and req.agent_id != config.agent_id:
        # The registry keys channels by (platform, agent_id) — a duplicate
        # row would shadow the existing channel for the target agent.
        existing = await db.execute(
            select(ChannelConfig).where(
                ChannelConfig.platform == config.platform,
                ChannelConfig.agent_id == req.agent_id,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(409, f"Channel {config.platform} already configured for that agent")
        config.agent_id = req.agent_id
    if "allowed_chat_ids" in req.model_fields_set:
        extra = json.loads(config.extra_config) if config.extra_config else {}
        if req.allowed_chat_ids is None:
            extra.pop("allowed_chat_ids", None)
        else:
            extra["allowed_chat_ids"] = [str(c) for c in req.allowed_chat_ids]
        config.extra_config = json.dumps(extra) if extra else None

    await db.commit()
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
    await db.delete(config)
    await db.commit()

    # Remove from active registry
    await remove_channel(platform, agent_id)

    return {"status": "deleted"}


@router.get("/{config_id}/chats")
async def list_channel_chats(
    config_id: str,
    db: AsyncSession = Depends(get_db),
    _op=Depends(require_operator),
) -> dict[str, list[ChannelChatOut]]:
    """Chat IDs this channel has actually seen, for pickers (v0.2.8).

    Union of the configured allow-list and recent session external_user_ids.
    ``allowed`` reports whether the ID passes the inbound allow-list policy —
    a seen-but-disallowed chat can still be delivered to (delivery never
    widens the allow-list), but the flag keeps the UI honest.
    """
    from sqlalchemy import func

    from ..models.session import Session

    result = await db.execute(select(ChannelConfig).where(ChannelConfig.id == config_id))
    config = result.scalar_one_or_none()
    if config is None:
        raise HTTPException(404, "Channel not found")

    extra = json.loads(config.extra_config) if config.extra_config else {}
    allowed_ids = extra.get("allowed_chat_ids")
    allowed_set = set(allowed_ids) if isinstance(allowed_ids, list) else None

    rows = (
        await db.execute(
            select(
                Session.external_user_id,
                func.max(Session.last_activity_at).label("last_active"),
            )
            .where(
                Session.agent_id == config.agent_id,
                Session.channel == config.platform,
                Session.external_user_id.is_not(None),
            )
            .group_by(Session.external_user_id)
            .order_by(func.max(Session.last_activity_at).desc())
            .limit(20)
        )
    ).all()

    seen = {r.external_user_id: r.last_active for r in rows}
    for cid in allowed_set or ():
        seen.setdefault(str(cid), None)

    chats = [
        ChannelChatOut(
            chat_id=cid,
            allowed=allowed_set is None or cid in allowed_set,
            last_active=last_active,
        )
        for cid, last_active in seen.items()
    ]
    chats.sort(key=lambda c: (c.last_active is None, c.last_active or ""), reverse=True)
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
    result = await channel.deliver(outbound)
    return result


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
    must include it (via header or query param, depending on platform).
    Requests without a valid secret are rejected with 401.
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

    # Verify webhook secret if configured
    if config.webhook_secret:
        provided = (
            request.headers.get("X-Webhook-Secret")
            or request.headers.get("X-Bot-Api-Secret-Token")
            or request.query_params.get("webhook_secret")
        )
        if not provided or not hmac.compare_digest(provided, config.webhook_secret):
            raise HTTPException(401, "Invalid or missing webhook secret")

    # Get the channel instance
    channel = get_channel(platform, agent_id)
    if channel is None:
        raise HTTPException(404, f"No active {platform} channel for agent {agent_id}")

    # Parse the webhook payload
    try:
        raw_payload = await request.json()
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

    if not channel.chat_allowed(inbound.external_user_id):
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
            payload=serialize_inbound_payload(inbound),
        )
    except AdmissionOverload as exc:
        log.error("webhook admission refused — %s", exc)
        raise HTTPException(503, "overloaded — retry later") from exc

    return {"status": "accepted"}


def _config_to_out(config: ChannelConfig) -> ChannelOut:
    """Convert a ChannelConfig to a ChannelOut response."""
    from ..channels.registry import _channel_classes

    extra = json.loads(config.extra_config) if config.extra_config else None
    cls = _channel_classes.get(config.platform)
    # Build the webhook URL
    webhook_url = f"/api/channels/{config.platform}/webhook?agent_id={config.agent_id}"
    channel = get_channel(config.platform, config.agent_id)
    if channel is not None and config.enabled:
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
        extra_config=extra,
        approval_policy=config.approval_policy or "deny",
        allowed_chat_ids=extra.get("allowed_chat_ids") if extra else None,
        supports_inbound_media=bool(getattr(cls, "supports_inbound_media", False)),
        supports_outbound_files=bool(getattr(cls, "supports_outbound_files", False)),
        lifecycle=lifecycle,
    )
