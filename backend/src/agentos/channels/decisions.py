"""Channel decision replies (v0.2.8).

Two-way text channels can resolve pending approvals and elicitations with
deterministic commands, before any model dispatch:

    approve <ref>
    reject <ref>
    answer <ref> <text>

``<ref>`` is the short prefix shown in the decision prompt (first 8 chars of
the request id). Authority follows the channel's inbound access policy: a
chat that may message the agent may also decide — an open channel trusts
anyone who finds the bot, a restricted channel limits decisions to the
allow-list. Resolution reuses the same pending-only lifecycle transitions
and waiter registries as the dashboard API, so first-valid-response wins
across surfaces and duplicates report the recorded outcome.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..redaction import exception_text

log = logging.getLogger(__name__)


def _exception_trace_for_channel(channel: Any, exc: BaseException) -> str:
    redacter = getattr(channel, "_redact_exception_trace", None)
    if redacter is not None:
        return redacter(exc)
    return exception_text(exc, include_traceback=True)


_COMMAND_RE = re.compile(r"^(approve|reject|answer)\s+([0-9a-fA-F-]{4,64})\b(.*)$", re.DOTALL)
# Self-discovery: "chatid" / "/chatid" / "myid" → reply with this chat's ID.
# Lets anyone learn the ID to paste into allow-lists / delivery destinations
# without reading platform docs. Runs before the allow-list check — it only
# echoes the sender's own ID, so it reveals nothing.
_ID_COMMAND_RE = re.compile(r"^/?(chatid|myid)\s*$", re.IGNORECASE)


def _allow_list(extra_config: str | None) -> tuple[bool, set[str] | None]:
    try:
        extra = json.loads(extra_config or "{}")
    except (TypeError, ValueError):
        return False, None
    allowed = extra.get("allowed_chat_ids")
    if allowed is None:
        return True, None
    if not isinstance(allowed, list):
        return False, None
    return True, {str(c) for c in allowed}


def chat_may_decide(extra_config: str | None, chat_id: str) -> bool:
    """Decision authority = the channel's inbound access policy.

    ``allowed_chat_ids`` absent/null means the channel is open — anyone who
    can message the bot can also decide. A list (even empty) restricts both
    messaging and decisions to those chats.
    """
    valid, allowed = _allow_list(extra_config)
    if not valid:
        return False
    return allowed is None or chat_id in allowed


def schedule_chat_may_deliver(platform: str, extra_config: str | None, chat_id: str) -> bool:
    valid, allowed = _allow_list(extra_config)
    if not valid:
        return False
    if platform == "slack":
        return allowed is not None and chat_id in allowed
    return allowed is None or chat_id in allowed


def _parse_reply_address(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _thread_id(reply_address: Any) -> str:
    return str(_parse_reply_address(reply_address).get("thread_id") or "")


def _decision_scope_matches(
    *,
    run: Any,
    session: Any,
    platform: str,
    chat_id: str,
    conversation_key: str | None,
    reply_address: dict[str, Any] | None,
) -> bool:
    """True when a decision command belongs to the run's conversation.

    Older direct service callers may omit scope entirely; production adapters
    pass D03 metadata, and then missing run provenance falls back only to the
    legacy same-platform/same-chat route. Thread metadata is exact whenever
    either side carries it — a root message cannot resolve a thread prompt.
    """
    if conversation_key is None and reply_address is None:
        return True
    if run is None:
        return False

    if conversation_key:
        if run.conversation_key:
            if str(run.conversation_key) != str(conversation_key):
                return False
        elif (
            session is None
            or session.channel != platform
            or str(session.external_user_id or "") != str(chat_id)
            or (session.conversation_key and str(session.conversation_key) != str(conversation_key))
        ):
            return False
    elif run.conversation_key:
        return False
    elif (
        session is None
        or session.channel != platform
        or str(session.external_user_id or "") != str(chat_id)
    ):
        return False

    incoming_thread = _thread_id(reply_address)
    run_reply = _parse_reply_address(getattr(run, "reply_address", None))
    run_thread = str(run_reply.get("thread_id") or "")
    if not run_reply:
        run_thread = _thread_id(getattr(session, "reply_address", None))
    if incoming_thread or run_thread:
        return incoming_thread == run_thread
    return True


async def _rows_in_decision_scope(
    db: AsyncSession,
    rows: list[Any],
    *,
    platform: str,
    chat_id: str,
    conversation_key: str | None,
    reply_address: dict[str, Any] | None,
) -> list[Any]:
    if conversation_key is None and reply_address is None:
        return rows
    from ..models.run import Run
    from ..models.session import Session

    scoped = []
    for row in rows:
        run = await db.get(Run, row.run_id)
        session = await db.get(Session, run.session_id) if run is not None else None
        if _decision_scope_matches(
            run=run,
            session=session,
            platform=platform,
            chat_id=chat_id,
            conversation_key=conversation_key,
            reply_address=reply_address,
        ):
            scoped.append(row)
    return scoped


def decision_ref(request_id: str) -> str:
    return request_id[:8]


def _deadline_suffix(deadline_at) -> str:
    if deadline_at is None:
        return ""
    try:
        if deadline_at.tzinfo is None:
            deadline_at = deadline_at.replace(tzinfo=UTC)
        delta = deadline_at - datetime.now(UTC)
        minutes = int(delta.total_seconds() // 60)
        if minutes <= 0:
            return " Expired."
        if minutes < 60:
            return f" Expires in {minutes} min."
        return f" Expires in {minutes // 60}h {minutes % 60}m."
    except Exception:
        return ""


def _args_preview(approval: Any) -> str:
    """Human-readable, bounded args summary for channel prompts.

    Renders ``key: value`` pairs from the redacted projection instead of a
    raw JSON dump; unnamed positional values in lists are skipped.
    """
    try:
        from ..redaction import project_args

        projected = project_args(approval.capability_name, json.loads(approval.args or "{}"))
    except Exception:
        return ""
    parts: list[str] = []

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 3:
            return
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)
                else:
                    parts.append(f"{key}: {value}")
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    walk(item, depth + 1)

    walk(projected)
    return "; ".join(parts)[:300]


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


async def _decision_authority(
    *, platform: str, agent_id: str, channel_config_id: str | None = None
) -> tuple[str, frozenset[str] | None, Any] | None:
    """Fresh config + registry snapshot for a channel decision.

    The config read uses its own session so a recheck after an awaited
    platform lookup observes the latest committed operator state instead of a
    transaction snapshot held by the resolution session.
    """
    from ..db import async_session_factory
    from ..models.channel_config import ChannelConfig
    from .registry import get_channel

    async with async_session_factory() as db:
        if channel_config_id:
            cfg = await db.scalar(
                select(ChannelConfig).where(ChannelConfig.id == channel_config_id)
            )
            if cfg is not None and (cfg.platform != platform or cfg.agent_id != agent_id):
                cfg = None
        else:
            cfg = await _load_channel_config(db, platform, agent_id)
        if cfg is None or not cfg.enabled:
            return None
        valid, allowed = _allow_list(cfg.extra_config)
        if not valid:
            return None
        config_id = cfg.id

    channel = get_channel(platform, agent_id)
    if channel is None or getattr(channel, "channel_config_id", None) != config_id:
        return None
    return config_id, frozenset(allowed) if allowed is not None else None, channel


def _same_decision_authority(
    before: tuple[str, frozenset[str] | None, Any] | None,
    after: tuple[str, frozenset[str] | None, Any] | None,
) -> bool:
    return (
        before is not None
        and after is not None
        and before[0] == after[0]
        and before[1] == after[1]
        and before[2] is after[2]
    )


async def try_channel_decision(
    *,
    platform: str,
    agent_id: str,
    chat_id: str,
    text: str,
    conversation_key: str | None = None,
    reply_address: dict[str, Any] | None = None,
    actor_id: str | None = None,
    channel_config_id: str | None = None,
) -> str | None:
    """Handle a channel message as a decision command.

    Returns the reply text when the message matched the command grammar
    (resolved, rejected, or a usage error), or None when it is ordinary
    conversation and should continue to the agent.
    """
    match = _COMMAND_RE.match(text.strip())
    if match is None:
        return None

    verb, ref, rest = match.group(1).lower(), match.group(2), match.group(3).strip()
    authority = await _decision_authority(
        platform=platform, agent_id=agent_id, channel_config_id=channel_config_id
    )
    if authority is None:
        return "This chat cannot send decisions on this channel."
    _config_id, allowed, channel = authority

    if allowed is not None and chat_id not in allowed:
        verifier = getattr(channel, "chat_allowed_verified", None)
        if verifier is None or not await verifier(chat_id, allowed):
            return "This chat cannot send decisions on this channel."

    # Thread verification is awaited platform I/O. Re-read config + registry
    # before resolving so a disable/remove during that lookup cannot authorize
    # a stale decision.
    latest = await _decision_authority(
        platform=platform, agent_id=agent_id, channel_config_id=channel_config_id
    )
    if not _same_decision_authority(authority, latest):
        return "This chat cannot send decisions on this channel."

    if verb == "answer" and not rest:
        return "Usage: answer <ref> <your answer>"
    if verb in ("approve", "reject") and rest:
        return f"Usage: {verb} <ref>"

    from ..db import async_session_factory

    actor_subject = str(actor_id or chat_id)
    actor = f"{platform}:{actor_subject}"[:36]
    async with async_session_factory() as db:
        if verb in ("approve", "reject"):
            return await _resolve_approval(
                db,
                agent_id,
                ref,
                verb,
                actor,
                platform=platform,
                chat_id=chat_id,
                conversation_key=conversation_key,
                reply_address=reply_address,
            )
        return await _resolve_elicitation(
            db,
            agent_id,
            ref,
            rest,
            actor,
            platform=platform,
            chat_id=chat_id,
            conversation_key=conversation_key,
            reply_address=reply_address,
        )


async def _deliver_reply(*, platform: str, agent_id: str, inbound: Any, text: str) -> None:
    channel = None
    try:
        from .base import OutboundMessage
        from .registry import get_channel

        channel = get_channel(platform, agent_id)
        expected_config_id = getattr(inbound, "channel_config_id", None)
        if channel is not None and (
            not expected_config_id
            or getattr(channel, "channel_config_id", None) == expected_config_id
        ):
            await channel.deliver(
                OutboundMessage(
                    session_id=inbound.session_id or "",
                    text=text,
                    chat_id=inbound.external_user_id,
                    reply_to_message_id=inbound.message_id,
                    reply_address=getattr(inbound, "reply_address", None),
                )
            )
    except Exception as exc:
        log.debug(
            "Channel decision reply delivery failed\n%s",
            _exception_trace_for_channel(channel, exc),
        )


async def maybe_reply_chat_id(*, platform: str, agent_id: str, inbound: Any) -> bool:
    """Reply with the sender's own chat ID — runs BEFORE the allow-list check.

    Reveals nothing the sender didn't already transmit, so it is safe for
    unlisted chats: it lets a new chat discover the ID to paste into channel
    settings without an operator temporarily opening the channel.
    """
    if not _ID_COMMAND_RE.match((inbound.text or "").strip()):
        return False
    await _deliver_reply(
        platform=platform,
        agent_id=agent_id,
        inbound=inbound,
        text=f"Your chat ID on {platform}: {inbound.external_user_id}",
    )
    return True


async def maybe_handle_decision(*, platform: str, agent_id: str, inbound: Any) -> bool:
    """Intercept a channel message as a decision command.

    Returns True when the message was consumed — either resolved or answered
    with a usage/authorization reply delivered back to the chat. Returns
    False for ordinary conversation, which continues to the agent.
    """
    text = (inbound.text or "").strip()
    if _ID_COMMAND_RE.match(text):
        reply = f"Your chat ID on {platform}: {inbound.external_user_id}"
    else:
        reply = await try_channel_decision(
            platform=platform,
            agent_id=agent_id,
            chat_id=inbound.external_user_id,
            text=text,
            conversation_key=getattr(inbound, "conversation_key", None),
            reply_address=getattr(inbound, "reply_address", None),
            actor_id=getattr(inbound, "actor_id", None),
            channel_config_id=getattr(inbound, "channel_config_id", None),
        )
    if reply is None:
        return False
    await _deliver_reply(platform=platform, agent_id=agent_id, inbound=inbound, text=reply)
    return True


async def _resolve_approval(
    db: AsyncSession,
    agent_id: str,
    ref: str,
    verb: str,
    actor: str,
    *,
    platform: str,
    chat_id: str,
    conversation_key: str | None,
    reply_address: dict[str, Any] | None,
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
    rows = await _rows_in_decision_scope(
        db,
        list(rows),
        platform=platform,
        chat_id=chat_id,
        conversation_key=conversation_key,
        reply_address=reply_address,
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
    db: AsyncSession,
    agent_id: str,
    ref: str,
    answer: str,
    actor: str,
    *,
    platform: str,
    chat_id: str,
    conversation_key: str | None,
    reply_address: dict[str, Any] | None,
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
    rows = await _rows_in_decision_scope(
        db,
        list(rows),
        platform=platform,
        chat_id=chat_id,
        conversation_key=conversation_key,
        reply_address=reply_address,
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
    channel = None
    try:
        from ..channels.base import OutboundMessage
        from ..db import async_session_factory
        from ..models.run import Run
        from ..models.session import Session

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
            authority_kwargs = {
                "platform": session.channel,
                "agent_id": session.agent_id,
                "channel_config_id": (
                    getattr(run, "channel_config_id", None)
                    or getattr(session, "channel_config_id", None)
                ),
            }
            authority = await _decision_authority(**authority_kwargs)
            if authority is None:
                return
            _config_id, allowed, channel = authority
            chat_id = session.external_user_id
            if allowed is not None and chat_id not in allowed:
                verifier = getattr(channel, "chat_allowed_verified", None)
                if verifier is None or not await verifier(chat_id, allowed):
                    return

            if kind == "approval":
                from ..models.approval import ApprovalRequest

                approval = await db.get(ApprovalRequest, request_id)
                if approval is None or approval.status != "pending":
                    return
                text = format_approval_prompt(approval, _args_preview(approval))
            else:
                from ..models.elicitation import ElicitationRequest

                elicitation = await db.get(ElicitationRequest, request_id)
                if elicitation is None or elicitation.status != "pending":
                    return
                text = format_elicitation_prompt(elicitation)

            def parse_reply_address(raw: str | None) -> dict | None:
                if not raw:
                    return None
                try:
                    parsed = json.loads(raw)
                except (TypeError, ValueError):
                    return None
                return parsed if isinstance(parsed, dict) else None

            # The run's own inbound address wins: session provenance is the
            # latest canonical fallback, but a prompt belongs to the message
            # that created this run.
            reply_address = parse_reply_address(run.reply_address) or parse_reply_address(
                session.reply_address
            )
            latest = await _decision_authority(**authority_kwargs)
            if not _same_decision_authority(authority, latest):
                return
            channel = latest[2]
            await channel.deliver(
                OutboundMessage(
                    session_id=session.id,
                    text=text,
                    chat_id=str((reply_address or {}).get("chat_id") or session.external_user_id),
                    reply_address=reply_address,
                )
            )
    except Exception as exc:
        log.debug(
            "Channel decision notify failed for %s %s\n%s",
            kind,
            request_id,
            _exception_trace_for_channel(channel, exc),
        )
