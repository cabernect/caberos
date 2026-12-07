"""Channel decision replies (v0.2.8).

Two-way text channels can resolve pending approvals and elicitations with
deterministic commands, before any model dispatch:

    approve <ref>
    reject <ref>
    answer <ref> <text>

``<ref>`` is the short prefix shown in the decision prompt (first 8 chars of
the request id). Authority comes from the channel config's
``extra_config["decision_chat_ids"]`` — a chat must be explicitly linked by
the operator; inbound allow-listing or a bot token alone grants nothing.
Resolution reuses the same pending-only lifecycle transitions and waiter
registries as the dashboard API, so first-valid-response wins across
surfaces and duplicates report the recorded outcome.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)

_COMMAND_RE = re.compile(r"^(approve|reject|answer)\s+([0-9a-fA-F-]{4,64})\b(.*)$", re.DOTALL)

# Chat IDs explicitly linked for decision replies, per channel config.
DECISION_CHATS_KEY = "decision_chat_ids"


def decision_chat_ids(extra_config: str | None) -> set[str]:
    try:
        extra = json.loads(extra_config or "{}")
    except (TypeError, ValueError):
        return set()
    ids = extra.get(DECISION_CHATS_KEY)
    if not isinstance(ids, list):
        return set()
    return {str(c) for c in ids}


def decision_ref(request_id: str) -> str:
    return request_id[:8]


def _deadline_suffix(deadline_at) -> str:
    if deadline_at is None:
        return ""
    try:
        return f" Expires {deadline_at.isoformat()}."
    except Exception:
        return ""


def format_approval_prompt(approval: Any, args_preview: str = "") -> str:
    ref = decision_ref(approval.id)
    lines = [
        f"Approval {ref}: {approval.capability_name} needs your decision.",
    ]
    if args_preview:
        lines.append(f"Args: {args_preview}")
    lines.append(f'Reply "approve {ref}" or "reject {ref}".')
    lines.append(_deadline_suffix(getattr(approval, "deadline_at", None)).strip())
    return "\n".join(line for line in lines if line)


def format_elicitation_prompt(elicitation: Any) -> str:
    ref = decision_ref(elicitation.id)
    lines = [f"Question {ref}: {elicitation.question}"]
    try:
        options = json.loads(elicitation.options or "[]")
    except (TypeError, ValueError):
        options = []
    if options:
        labels = [
            str(o.get("label") or o.get("description") or "") if isinstance(o, dict) else str(o)
            for o in options
        ]
        labels = [label for label in labels if label]
        if labels:
            lines.append("Options: " + " / ".join(labels))
    lines.append(f'Reply "answer {ref} <your answer>".')
    lines.append(_deadline_suffix(getattr(elicitation, "deadline_at", None)).strip())
    return "\n".join(line for line in lines if line)


async def _load_channel_config(db: AsyncSession, platform: str, agent_id: str) -> Any:
    from ..models.channel_config import ChannelConfig

    return await db.scalar(
        select(ChannelConfig).where(
            ChannelConfig.platform == platform,
            ChannelConfig.agent_id == agent_id,
        )
    )


async def try_channel_decision(
    *, platform: str, agent_id: str, chat_id: str, text: str
) -> str | None:
    """Handle a channel message as a decision command.

    Returns the reply text when the message matched the command grammar
    (resolved, rejected, or a usage error), or None when it is ordinary
    conversation and should continue to the agent.
    """
    match = _COMMAND_RE.match(text.strip())
    if match is None:
        return None

    from ..db import async_session_factory

    verb, ref, rest = match.group(1).lower(), match.group(2), match.group(3).strip()
    async with async_session_factory() as db:
        cfg = await _load_channel_config(db, platform, agent_id)
        if cfg is None or not cfg.enabled or chat_id not in decision_chat_ids(cfg.extra_config):
            return "This chat is not linked for decisions — link it in channel settings first."
        if verb == "answer" and not rest:
            return "Usage: answer <ref> <your answer>"
        if verb in ("approve", "reject") and rest:
            return f"Usage: {verb} <ref>"

        actor = f"{platform}:{chat_id}"[:36]
        if verb in ("approve", "reject"):
            return await _resolve_approval(db, agent_id, ref, verb, actor)
        return await _resolve_elicitation(db, agent_id, ref, rest, actor)


async def maybe_handle_decision(*, platform: str, agent_id: str, inbound: Any) -> bool:
    """Intercept a channel message as a decision command.

    Returns True when the message was consumed — either resolved or answered
    with a usage/authorization reply delivered back to the chat. Returns
    False for ordinary conversation, which continues to the agent.
    """
    reply = await try_channel_decision(
        platform=platform,
        agent_id=agent_id,
        chat_id=inbound.external_user_id,
        text=inbound.text or "",
    )
    if reply is None:
        return False
    try:
        from .base import OutboundMessage
        from .registry import get_channel

        channel = get_channel(platform, agent_id)
        if channel is not None:
            await channel.deliver(
                OutboundMessage(
                    session_id=inbound.session_id or "",
                    text=reply,
                    chat_id=inbound.external_user_id,
                    reply_to_message_id=inbound.message_id,
                )
            )
    except Exception:
        log.debug("Channel decision reply delivery failed", exc_info=True)
    return True


async def _resolve_approval(
    db: AsyncSession, agent_id: str, ref: str, verb: str, actor: str
) -> str:
    from ..models.approval import ApprovalRequest
    from ..models.run import Run
    from ..syscall.approval_registry import approval_registry
    from ..syscall.decision_lifecycle import resolve_approval

    rows = (
        (
            await db.execute(
                select(ApprovalRequest)
                .join(Run, ApprovalRequest.run_id == Run.id)
                .where(Run.agent_id == agent_id, ApprovalRequest.id.like(f"{ref}%"))
                .order_by(ApprovalRequest.created_at.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return f"No approval matching '{ref}'."
    pending_rows = [r for r in rows if r.status == "pending"]
    if len({r.id for r in pending_rows}) > 1:
        return f"'{ref}' matches multiple pending approvals — reply with more characters."
    approval = pending_rows[0] if pending_rows else rows[0]
    if approval.status != "pending":
        return f"Approval {decision_ref(approval.id)} is already {approval.status}."
    pending = approval_registry.get(approval.id)
    if pending is None or pending.decision is not None:
        return f"Approval {decision_ref(approval.id)} has no live waiter — the run is gone."

    wanted = "approved" if verb == "approve" else "rejected"
    from ..db import retry_locked_transaction

    async def _persist() -> None:
        await resolve_approval(
            db, approval.id, status=wanted, decided_by=actor, decided_at=datetime.now(UTC)
        )
        await db.commit()

    await retry_locked_transaction(_persist, db, f"channel_{verb}:{approval.id}")
    await db.refresh(approval)
    if approval.status != wanted:
        return f"Approval {decision_ref(approval.id)} is already {approval.status}."

    approval_registry.resolve(approval.id, wanted, actor)
    return f"Approval {decision_ref(approval.id)} {wanted}."


async def _resolve_elicitation(
    db: AsyncSession, agent_id: str, ref: str, answer: str, actor: str
) -> str:
    from ..models.elicitation import ElicitationRequest
    from ..models.run import Run
    from ..syscall.decision_lifecycle import resolve_elicitation
    from ..syscall.elicitation_registry import elicitation_registry

    rows = (
        (
            await db.execute(
                select(ElicitationRequest)
                .join(Run, ElicitationRequest.run_id == Run.id)
                .where(Run.agent_id == agent_id, ElicitationRequest.id.like(f"{ref}%"))
                .order_by(ElicitationRequest.created_at.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return f"No question matching '{ref}'."
    pending_rows = [r for r in rows if r.status == "pending"]
    if len({r.id for r in pending_rows}) > 1:
        return f"'{ref}' matches multiple pending questions — reply with more characters."
    elicitation = pending_rows[0] if pending_rows else rows[0]
    if elicitation.status != "pending":
        return f"Question {decision_ref(elicitation.id)} is already {elicitation.status}."
    pending = elicitation_registry.get(elicitation.id)
    if pending is None or pending.event.is_set():
        return f"Question {decision_ref(elicitation.id)} has no live waiter — the run is gone."

    from ..db import retry_locked_transaction

    async def _persist() -> None:
        await resolve_elicitation(
            db,
            elicitation.id,
            status="answered",
            response=answer,
            responded_by=actor,
            responded_at=datetime.now(UTC),
        )
        await db.commit()

    await retry_locked_transaction(_persist, db, f"channel_answer:{elicitation.id}")
    await db.refresh(elicitation)
    if elicitation.status != "answered":
        return f"Question {decision_ref(elicitation.id)} is already {elicitation.status}."

    elicitation_registry.resolve(elicitation.id, answer, actor)
    return f"Answer for {decision_ref(elicitation.id)} accepted."


async def notify_pending_decision(*, run_id: str, request_id: str, kind: str) -> None:
    """Best-effort: post a pending approval/question to the session's channel
    chat when that chat is linked for decisions. Never raises."""
    try:
        from ..channels.base import OutboundMessage
        from ..channels.registry import get_channel
        from ..db import async_session_factory
        from ..models.run import Run
        from ..models.session import Session
        from ..redaction import project_args

        async with async_session_factory() as db:
            run = await db.get(Run, run_id)
            if run is None:
                return
            session = await db.get(Session, run.session_id)
            if (
                session is None
                or not session.channel
                or session.channel in ("dashboard_chat", "heartbeat", "schedule")
                or not session.external_user_id
            ):
                return
            cfg = await _load_channel_config(db, session.channel, session.agent_id)
            if cfg is None or not cfg.enabled:
                return
            if session.external_user_id not in decision_chat_ids(cfg.extra_config):
                return

            if kind == "approval":
                from ..models.approval import ApprovalRequest

                approval = await db.get(ApprovalRequest, request_id)
                if approval is None or approval.status != "pending":
                    return
                try:
                    preview = json.dumps(
                        project_args(
                            approval.capability_name,
                            json.loads(approval.args or "{}"),
                        )
                    )[:400]
                except Exception:
                    preview = ""
                text = format_approval_prompt(approval, preview)
            else:
                from ..models.elicitation import ElicitationRequest

                elicitation = await db.get(ElicitationRequest, request_id)
                if elicitation is None or elicitation.status != "pending":
                    return
                text = format_elicitation_prompt(elicitation)

            channel = get_channel(session.channel, session.agent_id)
            if channel is None:
                return
            await channel.deliver(
                OutboundMessage(
                    session_id=session.id,
                    text=text,
                    chat_id=session.external_user_id,
                )
            )
    except Exception:
        log.debug("Channel decision notify failed for %s %s", kind, request_id, exc_info=True)
