"""Channel registry — process-global registry of active channel instances.

On startup, all enabled ChannelConfig rows are loaded and instantiated.
The registry is keyed by (platform, agent_id) for delivery lookups.
"""

import asyncio
import json
import logging
from typing import Any

from sqlalchemy import select

from ..db import async_session_factory
from ..models.channel_config import ChannelConfig
from ..redaction import exception_text
from ..secret_store import decrypt
from .base import Channel

log = logging.getLogger(__name__)

# Platform → Channel class registry (for instantiation)
_channel_classes: dict[str, type[Channel]] = {}

# Active channel instances: (platform, agent_id) → Channel
_active_channels: dict[tuple[str, str], Channel] = {}

# Verified listener ownership: (platform, public identity key) → registry key.
# The claim happens after handshake but before a polling/gateway/socket
# listener starts, so two agents cannot compete for the same bot's events.
_listener_owners: dict[tuple[str, str], tuple[str, str]] = {}
_listener_owner_lock = asyncio.Lock()
_LISTENER_MODES = {"polling", "gateway", "socket"}


def register_channel_class(platform: str, cls: type[Channel]) -> None:
    """Register a Channel subclass for a platform name."""
    _channel_classes[platform] = cls


def get_channel(platform: str, agent_id: str) -> Channel | None:
    """Look up an active channel instance for delivery."""
    return _active_channels.get((platform, agent_id))


def list_active_channels() -> list[dict[str, Any]]:
    """List instantiated channels with their real lifecycle projection."""
    rows: list[dict[str, Any]] = []
    for (platform, agent_id), channel in _active_channels.items():
        status = channel.lifecycle_status()
        rows.append(
            {
                "platform": platform,
                "agent_id": agent_id,
                "connected": bool(status["ready"]),
                "lifecycle": status,
            }
        )
    return rows


async def load_all_channels() -> None:
    """Load all enabled channel configs from DB and instantiate them.

    Called on startup (after init_db).
    """
    async with async_session_factory() as db:
        result = await db.execute(select(ChannelConfig).where(ChannelConfig.enabled))
        configs = result.scalars().all()

    for config in configs:
        await _instantiate_channel(config)


async def _instantiate_channel(config: ChannelConfig) -> Channel | None:
    """Create and register a Channel instance from a ChannelConfig row."""
    cls = _channel_classes.get(config.platform)
    if cls is None:
        log.warning("No channel class registered for platform: %s", config.platform)
        return None

    try:
        if not config.encrypted_bot_token:
            log.warning(
                "Channel %s for agent %s has no bot token",
                config.platform,
                config.agent_id,
            )
            return None
        bot_token = decrypt(config.encrypted_bot_token)
        channel = cls(
            bot_token=bot_token,
            agent_id=config.agent_id,
            webhook_secret=config.webhook_secret,
        )
        channel.channel_config_id = config.id
        if config.encrypted_app_token:
            channel.app_token = decrypt(config.encrypted_app_token)
        if config.extra_config:
            try:
                extra = json.loads(config.extra_config)
                if isinstance(extra.get("allowed_chat_ids"), list):
                    channel.allowed_chat_ids = {str(cid) for cid in extra["allowed_chat_ids"]}
            except (TypeError, ValueError):
                pass
        _active_channels[(config.platform, config.agent_id)] = channel
        log.info(
            "Loaded channel: %s → agent %s (mode=%s)", config.platform, config.agent_id, config.mode
        )

        # Lifecycle ownership starts asynchronously: readiness requires the
        # platform handshake, and a slow token check must not block the API.
        # Reload/shutdown cancels and awaits this task before replacement.
        channel._lifecycle_task = asyncio.create_task(_start_owned_channel(channel, config))

        return channel
    except Exception as exc:
        log.error(
            "Failed to load channel %s for agent %s\n%s",
            config.platform,
            config.agent_id,
            exception_text(exc, include_traceback=True),
        )
        return None


async def _claim_listener_owner(channel: Channel, registry_key: tuple[str, str], mode: str) -> None:
    if mode not in _LISTENER_MODES:
        return
    owner_key = channel.listener_owner_key()
    if not owner_key:
        raise RuntimeError("verified platform identity has no listener ownership id")
    lookup = (channel.platform, owner_key)
    async with _listener_owner_lock:
        existing = _listener_owners.get(lookup)
        if existing is not None and existing != registry_key:
            raise RuntimeError(
                f"duplicate listener identity — already connected for agent {existing[1]}"
            )
        _listener_owners[lookup] = registry_key
        channel._listener_owner_key = owner_key


async def _unclaim_listener_owner(channel: Channel, registry_key: tuple[str, str]) -> None:
    owner_key = getattr(channel, "_listener_owner_key", None)
    if not owner_key:
        return
    lookup = (channel.platform, owner_key)
    async with _listener_owner_lock:
        if _listener_owners.get(lookup) == registry_key:
            _listener_owners.pop(lookup, None)
    channel._listener_owner_key = None


async def _start_owned_channel(channel: Channel, config: ChannelConfig) -> None:
    registry_key = (config.platform, config.agent_id)

    async def claim(owner: Channel) -> None:
        await _claim_listener_owner(owner, registry_key, config.mode)

    try:
        await channel.start(config.mode, ownership_claim=claim)
    finally:
        # A fatal/cancelled startup must not keep a stale ownership claim that
        # blocks a later token rotation or reload. Ready/reconnecting streaming
        # listeners are still live owners and keep their claims.
        if channel.lifecycle_state not in ("ready", "reconnecting"):
            await _unclaim_listener_owner(channel, registry_key)


async def _release_channel(channel: Channel | None) -> None:
    """Cancel startup and await listener ownership release."""
    if channel is None:
        return
    registry_key = (channel.platform, channel.agent_id)
    stop = getattr(channel, "stop", None)
    if stop is not None:
        await stop()
    elif hasattr(channel, "stop_polling"):
        await channel.stop_polling()
    await _unclaim_listener_owner(channel, registry_key)


async def reload_channel(config: ChannelConfig) -> Channel | None:
    """Reload a single channel after awaiting the old owner's release."""
    old = _active_channels.pop((config.platform, config.agent_id), None)
    await _release_channel(old)

    if config.enabled:
        return await _instantiate_channel(config)
    return None


async def remove_channel(platform: str, agent_id: str) -> None:
    """Remove a channel from the active registry (after deletion)."""
    old = _active_channels.pop((platform, agent_id), None)
    await _release_channel(old)


async def stop_all_channels() -> None:
    """Stop all active channels on shutdown, awaiting listener release."""
    for key, channel in list(_active_channels.items()):
        await _release_channel(channel)
        _active_channels.pop(key, None)
