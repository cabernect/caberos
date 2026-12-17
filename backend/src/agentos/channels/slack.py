"""Slack channel foundation.

W2 owns credential storage, identity verification and mode vocabulary. The
Socket Mode listener and normal message delivery are W4; until then this
adapter deliberately accepts no events and reports an honest lifecycle error
after verifying the bot/workspace identity.
"""

from typing import Any

import httpx

from ..ssl_utils import SSL_CERT_PATH
from .base import Channel, OutboundMessage, OutputConstraints
from .registry import register_channel_class

SLACK_API_BASE = "https://slack.com/api"


class SlackChannel(Channel):
    platform = "slack"
    constraints = OutputConstraints(max_length=4000, supported_formatting=["markdown"])

    async def _call_api(self, method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=30, verify=SSL_CERT_PATH) as client:
            resp = await client.post(
                f"{SLACK_API_BASE}/{method}",
                headers={"Authorization": f"Bearer {self.bot_token}"},
                json=body or {},
            )
            return resp.json()

    async def handshake(self) -> dict[str, Any]:
        body = await self._call_api("auth.test")
        if not body.get("ok"):
            raise RuntimeError(str(body.get("error") or "Slack auth.test failed"))
        return {
            "id": str(body.get("user_id") or body.get("bot_id") or ""),
            "username": body.get("user"),
            "team_id": str(body.get("team_id") or ""),
            "team": body.get("team"),
            "bot_id": str(body.get("bot_id") or ""),
        }

    def listener_owner_key(self) -> str:
        identity = self.lifecycle_identity
        team = str(identity.get("team_id") or "")
        bot = str(identity.get("bot_id") or identity.get("id") or "")
        return f"{team}:{bot}" if team and bot else ""

    async def receive(self, raw_payload: dict[str, Any]) -> None:
        return None

    async def deliver(self, outbound: OutboundMessage) -> dict[str, Any]:
        return {"success": False, "error": "Slack delivery is not implemented yet"}


register_channel_class("slack", SlackChannel)
