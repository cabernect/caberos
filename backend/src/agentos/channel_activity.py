"""Channel-lifecycle fan-out — transient connection-state signals.

Mirrors ``session_activity``: payloads are UI state only — nothing is
persisted and a full subscriber queue silently drops the frame. The
authoritative projection remains ``GET /api/channels`` lifecycle_status().
"""

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .channels.base import Channel

_subscribers: set[asyncio.Queue] = set()


def subscribe() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    _subscribers.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _subscribers.discard(q)


def broadcast(payload: dict) -> None:
    for q in list(_subscribers):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            pass


def broadcast_lifecycle(channel: "Channel") -> None:
    """Emit the current lifecycle projection for one channel instance."""
    broadcast(
        {
            "type": "channel_lifecycle",
            "id": channel.channel_config_id,
            "platform": channel.platform,
            "agent_id": channel.agent_id,
            "lifecycle": {
                "state": channel.lifecycle_state,
                "ready": channel.lifecycle_state == "ready",
                "error": channel.lifecycle_error,
                "transition_at": channel.lifecycle_transition_at.isoformat()
                if channel.lifecycle_transition_at
                else None,
                "last_ready_at": channel.lifecycle_last_ready_at.isoformat()
                if channel.lifecycle_last_ready_at
                else None,
                "identity": dict(channel.lifecycle_identity),
            },
        }
    )
