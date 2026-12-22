"""Pipeline — D19's 13-step execution orchestrator.

This is the heart of the system. Both channels (plan 08) and the heartbeat
scheduler (plan 12) call pipeline.handle_inbound() to trigger a run.
The pipeline is channel-agnostic.
"""

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_service import get_active_config
from .capabilities.builtin import register_builtin_capabilities
from .event_persistence import RunEventPersister
from .harness.guardrails import apply_input_guardrails
from .harness.loop import Harness, RunResult
from .models.contact import Contact
from .models.run import Message, Run
from .models.session import Session
from .sandbox.workspace import WorkspaceAmbiguousError, WorkspaceManager
from .skills.resolution import resolve_effective_skills, skill_pins
from .syscall.lock import session_locks
from .syscall.mediator import SyscallHandler

logger = logging.getLogger(__name__)


async def _title_completion(adapter, agent_config, prompt, *, run_id=None, session_id=None):
    """One provider request for title generation — ledgered as a
    kind='title' system call; errors recorded then re-raised so the
    caller's cheap-fallback behavior is unchanged."""
    import time as _time

    from .services.model_ledger import record_system_call

    model_str = None
    try:
        provider_row = await adapter._load_provider(agent_config.model.provider_id)
        model_str, _ = adapter._route_model(provider_row, agent_config.model.name)
    except Exception:
        pass
    started = _time.perf_counter()
    try:
        from .services.context_capture import capture_scope

        with capture_scope(
            purpose="title",
            agent_id=agent_config.id,
            run_id=run_id,
            session_id=session_id,
        ):
            response = await adapter.complete(
                agent_model=agent_config.model,
                messages=[{"role": "user", "content": prompt}],
                tools=None,
            )
        await record_system_call(
            kind="title",
            provider_id=agent_config.model.provider_id,
            model_name=agent_config.model.name,
            model_str=model_str,
            agent_id=agent_config.id,
            run_id=run_id,
            session_id=session_id,
            response=response,
            latency_ms=int((_time.perf_counter() - started) * 1000),
            detail={"operation": "session_title"},
        )
        return response
    except BaseException as exc:
        await record_system_call(
            kind="title",
            provider_id=agent_config.model.provider_id,
            model_name=agent_config.model.name,
            model_str=model_str,
            agent_id=agent_config.id,
            run_id=run_id,
            session_id=session_id,
            error=exc,
            latency_ms=int((_time.perf_counter() - started) * 1000),
            detail={"operation": "session_title"},
        )
        raise


async def _generate_session_title(
    db: AsyncSession,
    agent_config: Any,
    user_message: str,
    assistant_response: str,
    *,
    run_id: str | None = None,
    session_id: str | None = None,
) -> str | None:
    """Generate a short title for the session using the LLM.

    Returns a 3-5 word title, or None if generation fails.
    Uses the same model/provider as the agent, with a cheap 1-turn call.
    """
    try:
        from .providers import ProviderRegistry

        adapter = await ProviderRegistry(db).for_model(agent_config.model.provider_id)
        prompt = (
            f"Summarize this conversation in 3-5 words. "
            f"Output ONLY the title, no quotes, no punctuation at the end.\n\n"
            f"User: {user_message[:200]}\n"
            f"Assistant: {assistant_response[:200]}"
        )
        response = await _title_completion(
            adapter, agent_config, prompt, run_id=run_id, session_id=session_id
        )
        title = response.content.strip().strip('"').strip("'")[:60]
        return title if title else None
    except Exception:
        return None


async def _generate_session_title_from_history(
    db: AsyncSession,
    agent_config: Any,
    messages: list,
    *,
    run_id: str | None = None,
    session_id: str | None = None,
) -> str | None:
    """Generate a short title from the full conversation history.

    Uses up to the last 6 user+assistant messages for context.
    Returns a 3-5 word title, or None if generation fails.
    """
    try:
        from .providers import ProviderRegistry

        # Extract the LATEST user/assistant messages (up to 6) — the title
        # should reflect what the conversation ended up being about, not
        # how it opened. `messages` arrives oldest-first; walk it backwards
        # then re-reverse so the prompt still reads chronologically.
        convo = []
        for msg in reversed(messages):
            if msg.role in ("user", "assistant") and msg.content:
                convo.append(f"{msg.role.capitalize()}: {msg.content[:150]}")
            if len(convo) >= 6:
                break
        convo.reverse()

        if not convo:
            return None

        adapter = await ProviderRegistry(db).for_model(agent_config.model.provider_id)
        prompt = (
            "Summarize this conversation in 3-5 words. "
            "Output ONLY the title, no quotes, no punctuation at the end.\n\n" + "\n".join(convo)
        )
        response = await _title_completion(
            adapter, agent_config, prompt, run_id=run_id, session_id=session_id
        )
        title = response.content.strip().strip('"').strip("'")[:60]
        return title if title else None
    except Exception:
        return None


def _maybe_schedule_session_title(
    session: Session, run: Run, agent_config: Any, result: RunResult
) -> None:
    """Generate an LLM session title once, 3 minutes after the session
    started — avoids locking in a title from a "nothing" first message.
    ``title_generated`` gates it to a single attempt-set per session.
    Runs in the background so ``message_complete`` isn't blocked."""
    if not (
        result.final_answer and session.title and not session.title_generated and not run.is_test
    ):
        return
    started = session.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    if (datetime.now(UTC) - started).total_seconds() < 180:
        return

    import asyncio as _asyncio

    from .db import async_session_factory, retry_locked_transaction

    # Snapshot the PKs now — the session/run ORM objects are expired by the
    # commit that follows, and attribute access inside the task would need
    # a lazy refresh.
    title_session_id = session.id
    title_run_id = run.id

    async def _bg_title() -> None:
        try:
            # Phase 1: read messages (short transaction)
            async with async_session_factory() as bg_db:
                stmt = (
                    select(Message)
                    .join(Run, Message.run_id == Run.id)
                    .where(Run.session_id == title_session_id)
                    .order_by(Message.created_at.desc())
                    .limit(20)
                )
                rows = (await bg_db.execute(stmt)).scalars().all()
                all_msgs = list(reversed(rows))
            # Session is closed here — no transaction held during LLM call

            # Phase 2: LLM call with a fresh short-lived session
            # (LiteLLMAdapter needs db to load the provider, but we commit
            # immediately so no write lock is held)
            async with async_session_factory() as bg_db:
                llm_title = await _generate_session_title_from_history(
                    bg_db,
                    agent_config,
                    all_msgs,
                    run_id=title_run_id,
                    session_id=title_session_id,
                )
                # Deliberately NOT lock-retried: this transaction window
                # contains the title LLM call — a retry would re-issue it.
                await bg_db.commit()

            if llm_title:
                # Phase 3: write title + the once-only flag together (short
                # transaction) — a failed generation leaves the flag unset
                # so a later run may retry.
                from sqlalchemy import update as sa_update

                from .models.session import Session as SessionModel

                async with async_session_factory() as bg_db:

                    async def _write_title() -> None:
                        await bg_db.execute(
                            sa_update(SessionModel)
                            .where(SessionModel.id == title_session_id)
                            .values(title=llm_title, title_generated=True)
                        )
                        await bg_db.commit()

                    await retry_locked_transaction(_write_title, bg_db, "session title write")
        except Exception:
            logger.debug("Background title generation failed", exc_info=True)

    _asyncio.create_task(_bg_title())


async def _mark_run_failed(run_id: str) -> None:
    """Mark a run failed through a fresh session.

    The pipeline's session may be unusable after a mid-flush error, and the
    run object may be expired — a fresh session keeps the failure mark
    durable (otherwise the run stays 'pending'/'running' forever). Retries
    under lock contention so a busy SQLite during a storm can't orphan the
    run either (B31).
    """
    from sqlalchemy import update as _sa_update

    from .db import persist_fresh_session

    async def _write(db: AsyncSession) -> None:
        await db.execute(
            _sa_update(Run)
            .where(Run.id == run_id)
            .values(
                status="failed",
                error="The agent run failed due to an internal error.",
                completed_at=datetime.now(UTC),
            )
        )

    await persist_fresh_session(_write, f"mark_failed:{run_id}")
    from .memory.episodic import poke_session_sweeper

    poke_session_sweeper()


@dataclass
class Attachment:
    """An attachment supplied with an inbound user message.

    ``data`` is transport input only: base64 for uploaded files/images, a URL
    for URL attachments, and text for text files. The pipeline stores uploaded
    content in the workspace and exposes a run-scoped attachment manifest to
    the agent. Attachment bytes and fetched webpage contents are never added
    to the initial model context automatically.
    """

    type: str  # "image", "url", "image_url", or "file"
    mime_type: str  # e.g. "image/png", "text/plain", "application/pdf"
    data: str  # transport data; not persisted or sent to the model directly
    filename: str = ""  # original filename (for display + audit)
    base64_encoded: bool = False
    room_file_id: str | None = None
    # Platform download reference (v0.2.8/W6) — set by channel adapters that
    # defer byte download until after the inbound access check. The owning
    # channel resolves it via materialize_attachments(); pipelines never
    # interpret it.
    remote: dict[str, Any] | None = None


def _dedupe_attachment_target(workspace_path: str, filename: str, index: int) -> str:
    """First free workspace-relative path under attachments/ — the original
    filename, with Finder-style " (n)" suffixes on collision. The storer
    writes sequentially, so the disk check also dedupes same-name files
    within one message."""
    base = Path(filename).name or f"attachment_{index}"
    stem, suffix = Path(base).stem, Path(base).suffix
    workspace = Path(workspace_path)
    n = 0
    while True:
        name = base if n == 0 else f"{stem} ({n}){suffix}"
        rel = f"attachments/{name}"
        if not (workspace / rel).exists():
            return rel
        n += 1


async def _prepare_attachment_context(
    attachments: list[Attachment], workspace_path: str
) -> list[dict[str, Any]]:
    """Store uploaded attachments and return safe run-scoped tool records."""
    import asyncio
    import base64

    records: list[dict[str, Any]] = []

    for index, attachment in enumerate(attachments, start=1):
        attachment_id = f"attachment_{index}"
        record: dict[str, Any] = {
            "id": attachment_id,
            "type": attachment.type,
            "mime_type": attachment.mime_type,
            "filename": attachment.filename or attachment_id,
        }

        if attachment.type in ("url", "image_url"):
            record["url"] = attachment.data
            records.append(record)
            continue

        if (
            not attachment.base64_encoded
            and attachment.type == "file"
            and (
                attachment.mime_type.startswith("text/")
                or attachment.mime_type == "application/json"
            )
        ):
            raw = attachment.data.encode("utf-8")
        else:
            try:
                raw = base64.b64decode(attachment.data, validate=True)
            except (ValueError, TypeError):
                record["error"] = "Attachment data was not valid base64"
                records.append(record)
                continue

        def _save(path: Path, content: bytes) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        try:
            if attachment.room_file_id:
                from .room_files import stage

                relative = await asyncio.to_thread(
                    stage, workspace_path, attachment.room_file_id, attachment.filename, raw
                )
                file_path = Path(workspace_path) / relative
                record["room_file_id"] = attachment.room_file_id
                record["sha256"] = hashlib.sha256(raw).hexdigest()
            else:
                file_path = Path(workspace_path) / _dedupe_attachment_target(
                    workspace_path, attachment.filename or "", index
                )
                await asyncio.to_thread(_save, file_path, raw)
        except OSError as exc:
            if attachment.room_file_id:
                raise ValueError("Shared file could not be staged safely") from exc
            record["error"] = f"Could not save attachment: {exc}"
        else:
            record["path"] = str(file_path.relative_to(Path(workspace_path)))
            record["filename"] = file_path.name
            record["size"] = len(raw)
        records.append(record)

    return records


@dataclass
class InboundMessage:
    """Normalized inbound message (produced by channels, consumed by pipeline)."""

    channel: str  # "dashboard_chat", "heartbeat", ...
    bot_id: str  # agent_id
    external_user_id: str
    text: str
    message_id: str  # dedup key
    is_test: bool = False
    model_override: dict[str, str] | None = None  # {provider_id, name} or None
    session_id: str | None = None  # explicit session to use, else auto-resume
    new_session: bool = False  # if true, force create a new session (ignore auto-resume)
    attachments: list[Attachment] = None  # user attachments stored for tool-mediated access
    skill: str | None = None  # slash command: /skillname → auto-load this skill into context
    # W8: {schedule_id, revision_id, occurrence_id, auto_approve, max_cost}
    schedule_context: dict | None = None
    # Channel-level reply that skips the agent run entirely (v0.2.8/W6) —
    # e.g. "this platform can't receive photos yet". Channels deliver it
    # themselves after the access check; the pipeline never sees it.
    notice: str | None = None
    # v0.2.10/D03 normalized channel provenance. These are additive and do
    # not replace the legacy external_user_id route keys used by Telegram/Zalo.
    channel_config_id: str | None = None
    actor_id: str | None = None
    conversation_key: str | None = None
    event_id: str | None = None
    # Bounded adapter-owned JSON: {chat_id, thread_id?, reply_to_message_id?,
    # ...platform routing fields}. Never credentials or media bytes.
    reply_address: dict[str, Any] | None = None


# Ensure capabilities are registered
_capabilities_registered = False


def _ensure_capabilities() -> None:
    global _capabilities_registered
    if not _capabilities_registered:
        register_builtin_capabilities()
        _capabilities_registered = True


class Pipeline:
    """The 13-step execution pipeline (D19)."""

    def __init__(self, db: AsyncSession, harness: Harness) -> None:
        self.db = db
        self.harness = harness
        _ensure_capabilities()

    async def handle_inbound(
        self,
        message: InboundMessage,
        trigger: str = "user_message",
        is_test: bool = False,
        event_emitter: Any = None,
    ) -> Run:
        """Execute D19's 13-step pipeline for an inbound message."""

        # Step 2: Deduplicate
        existing = await self.db.execute(select(Run).where(Run.message_id == message.message_id))
        if existing.scalar_one_or_none() is not None:
            # Already seen — acknowledge and drop
            return existing.scalar_one()  # type: ignore

        # Step 4+5: Resolve Contact and Session. The upserts commit as one
        # lock-retried transaction before idle-session closing — its
        # summary/learning LLM calls take seconds, and a flush left open
        # across them holds the SQLite write lock for that whole duration
        # (B31). A SQLITE_BUSY retry re-runs the whole resolve so
        # rollback-discarded writes are re-applied.
        from .db import retry_locked_transaction

        is_channel = message.channel not in ("dashboard_chat", "heartbeat", "schedule")

        async def _resolve_and_commit() -> tuple[Contact, Session]:
            contact = await self._resolve_contact(message)
            session = await self._resolve_session(
                contact.id,
                message.bot_id,
                message.session_id,
                message.new_session,
                channel=message.channel if is_channel else None,
                external_user_id=message.external_user_id if is_channel else None,
                channel_config_id=message.channel_config_id,
                conversation_key=message.conversation_key,
                reply_address=message.reply_address,
            )
            await self.db.commit()
            return contact, session

        contact, session = await retry_locked_transaction(
            _resolve_and_commit, self.db, "resolve contact/session"
        )

        # Session create/resume just moved a deadline — wake the idle
        # scheduler so it recomputes instead of sleeping to the old one.
        from .memory.episodic import poke_session_sweeper

        poke_session_sweeper()

        # Lazy session close: only for dashboard sessions (channel sessions are
        # persistent — they stay open so the conversation continues across
        # messages even after long idle periods). Discovery is awaited inline
        # (cheap SELECTs); each close runs as a background task so the run
        # never waits on other sessions' maintenance.
        if not is_channel:
            await self._close_idle_sessions(
                message.bot_id, contact.id, exclude_session_id=session.id
            )

        # Resolve the session's workspace BEFORE the Run row exists. A run
        # is provenance only once it has actually run somewhere — resolving
        # first keeps the pending row out of its own evidence check, and
        # admission failures can't leave NULL-root rows that would read as
        # unknown historical runs on the next attempt.
        #
        # The whole resolve→persist→commit span runs inside
        # retry_locked_transaction: a competing writer can hold the SQLite
        # write lock past busy_timeout, and this section is idempotent —
        # rollback drops the uncommitted run/message and the retry re-reads
        # and rewrites them. Event emission stays OUTSIDE so a retried
        # attempt can't phantom-emit a rolled-back run id.
        # (retry_locked_transaction already imported above.)

        # Plain ids survive rollback() — it expires every ORM attribute, and
        # expired access in async context raises MissingGreenlet.
        session_id = session.id
        contact_id = contact.id

        async def _persist_admission():
            agent_config = await get_active_config(self.db, message.bot_id)
            # Identity-map refresh: heals the outer `session` reference too.
            sess = await self.db.get(Session, session_id, populate_existing=True)
            wm = WorkspaceManager()
            try:
                workspace_path = await wm.resolve_session_root(
                    self.db,
                    sess,
                    message.bot_id,
                    agent_config.workspace if agent_config else None,
                )
            except WorkspaceAmbiguousError as e:
                run = Run(
                    id=str(uuid.uuid4()),
                    session_id=session_id,
                    contact_id=contact_id,
                    agent_id=message.bot_id,
                    status="failed",
                    trigger=trigger,
                    message_id=message.message_id,
                    is_test=is_test or message.is_test,
                    error=str(e),
                    channel_config_id=message.channel_config_id,
                    actor_id=message.actor_id,
                    event_id=message.event_id,
                    conversation_key=message.conversation_key,
                    reply_address=(
                        json.dumps(message.reply_address) if message.reply_address else None
                    ),
                )
                self.db.add(run)
                await self.db.commit()
                return run, agent_config, None, None, None, None
            if not sess.workspace_path:
                sess.workspace_path = str(workspace_path)

            # Step 3: Persist and acknowledge — create Run row with valid FKs
            run = Run(
                id=str(uuid.uuid4()),
                session_id=session_id,
                contact_id=contact_id,
                agent_id=message.bot_id,
                status="pending",
                trigger=trigger,
                message_id=message.message_id,
                is_test=is_test or message.is_test,
                channel_config_id=message.channel_config_id,
                actor_id=message.actor_id,
                event_id=message.event_id,
                conversation_key=message.conversation_key,
                reply_address=(
                    json.dumps(message.reply_address) if message.reply_address else None
                ),
            )
            self.db.add(run)
            await self.db.flush()

            # Apply input guardrails — redact secrets, detect prompt injection (D2)
            input_guardrail = apply_input_guardrails(message.text)
            guardrailed_text = input_guardrail.content  # DB + frontend + model

            # Store the user message (with secrets redacted, if any).
            # Attachment metadata is populated after uploads are stored —
            # the storer resolves the real workspace paths (deduped), and
            # persisting guesses would point preview chips at the wrong
            # file on collisions.
            user_msg = Message(
                id=str(uuid.uuid4()),
                run_id=run.id,
                role="user",
                content=guardrailed_text,
                seq=0,
                attachments=None,
            )
            self.db.add(user_msg)
            await self.db.flush()

            # Index in messages FTS5 (episodic — exact recall via search_history)
            from .memory.episodic import index_message

            await index_message(
                self.db, user_msg.id, run.id, session_id, message.bot_id, guardrailed_text
            )

            # Set a temporary title from the first user message if untitled.
            # This gets replaced with an LLM-generated title 3 minutes after
            # the session starts (see title check below).
            if not sess.title:
                sess.title = guardrailed_text[:60].strip() or "New conversation"
                await self.db.flush()

            # Commit the initial writes (run, user message, session title)
            # so the SQLite write lock is released before the long-running
            # harness loop starts. Without this, the write lock is held for
            # the entire run duration, blocking all other DB operations.
            await self.db.commit()
            return (
                run,
                agent_config,
                workspace_path,
                user_msg,
                guardrailed_text,
                input_guardrail.warnings,
            )

        (
            run,
            agent_config,
            workspace_path,
            user_msg,
            guardrailed_text,
            guardrail_warnings,
        ) = await retry_locked_transaction(_persist_admission, self.db, "handle_inbound admit")
        wm = WorkspaceManager()

        # Emit run_started once the run row is durable — emitting inside the
        # retried unit could phantom-emit a rolled-back run id. Admission
        # still emits it for the workspace-ambiguous failure: start_run()'s
        # startup contract resolves on it; the failed row carries the
        # workspace-mapping error to the timeline.
        if event_emitter:
            result_emit = event_emitter(
                "run_started",
                {"run_id": run.id, "session_id": session.id, "agent_id": message.bot_id},
            )
            if hasattr(result_emit, "__await__"):
                await result_emit
        if user_msg is None:
            return run

        # Emit input guardrail warnings (if any) so the operator sees them live
        if guardrail_warnings and event_emitter:
            result_emit = event_emitter(
                "guardrail_warning",
                {"warnings": guardrail_warnings, "direction": "input"},
            )
            if hasattr(result_emit, "__await__"):
                await result_emit

        # Step 6: Serialize — acquire per-Session lock
        # Different sessions for the same agent run concurrently.
        # Same session serializes (don't interleave turns in one conversation).
        lock = session_locks.get_lock(session.id)
        async with lock:
            try:
                # Step 7: Assemble context — agent config was already
                # loaded at admission for workspace resolution.
                if agent_config is None:
                    raise ValueError(f"Agent {message.bot_id} not found or has no active config")

                # Apply model override if provided (user can switch models per-message)
                if message.model_override:
                    from .config_schema import ModelConfig as MC

                    agent_config = agent_config.model_copy(deep=True)
                    agent_config.model = MC(
                        provider_id=message.model_override["provider_id"],
                        name=message.model_override["name"],
                        max_tokens=agent_config.model.max_tokens,
                        thinking_enabled=message.model_override.get("thinking_enabled"),
                        thinking_effort=message.model_override.get("thinking_effort"),
                    )

                # Guard: refuse to run if no model is configured (and not a test run).
                # This happens when a provider is deleted out from under an agent.
                if not message.is_test and not agent_config.model.is_configured:
                    raise ValueError(
                        "No model configured for this agent. "
                        "Add a provider in Settings → Providers, then assign a model."
                    )

                # Each pre-loop write span is its own lock-retried
                # transaction — a SQLITE_BUSY rollback expires ORM state, so
                # every op re-fetches rows before re-applying its writes.
                async def _start_run() -> None:
                    r = await self.db.get(Run, run.id, populate_existing=True)
                    if r is not None:
                        r.status = "running"
                        r.started_at = datetime.now(UTC)
                    await self.db.commit()

                await retry_locked_transaction(_start_run, self.db, "run start mark")

                # Resolve the effective skill set once — the manifest pins
                # and the prompt menu must describe the same set (W6).
                from .manifest import capture_execution_manifest

                async def _prepare_run() -> list:
                    skills: list = []
                    try:
                        skills = await resolve_effective_skills(self.db, message.bot_id)
                    except Exception:
                        logger.exception("Skill resolution failed for run %s", run.id)
                        await self.db.rollback()
                    try:
                        await capture_execution_manifest(
                            self.db,
                            run_id=run.id,
                            agent_id=message.bot_id,
                            agent_config=agent_config,
                            skill_revision_ids=skill_pins(skills),
                            schedule_revision_id=(message.schedule_context or {}).get(
                                "revision_id"
                            ),
                            plan_revision_id=(message.schedule_context or {}).get(
                                "plan_revision_id"
                            ),
                        )
                    except Exception:
                        logger.exception("Execution manifest capture failed for run %s", run.id)
                        await self.db.rollback()
                    # Heal ORM rows a rollback may have expired — the core pin
                    # and the harness read them after this commit.
                    await self.db.get(Run, run.id, populate_existing=True)
                    await self.db.get(Session, session_id, populate_existing=True)
                    await self.db.commit()
                    return skills

                resolved_skills = await retry_locked_transaction(
                    _prepare_run, self.db, "run manifest"
                )

                # Refresh once at admission; this immutable snapshot is reused
                # throughout the run, even if learning/operator edits publish.
                from .memory.core import CoreConflict, load_or_pin_core

                try:

                    async def _pin_core():
                        sess = await self.db.get(Session, session_id, populate_existing=True)
                        snap = await load_or_pin_core(self.db, agent_config, sess, refresh=True)
                        await self.db.commit()
                        return snap

                    core_snapshot = await retry_locked_transaction(
                        _pin_core, self.db, "pin run core"
                    )
                except CoreConflict as exc:
                    exc_text = str(exc)

                    async def _fail_run() -> None:
                        r = await self.db.get(Run, run.id, populate_existing=True)
                        if r is not None:
                            r.status = "failed"
                            r.error = exc_text
                        await self.db.commit()

                    await retry_locked_transaction(_fail_run, self.db, "run core conflict")
                    return run

                # Notebook and configured identity have independent provenance.
                try:
                    from .models.execution_manifest import ExecutionManifest as _EM

                    _mf = await self.db.scalar(select(_EM).where(_EM.run_id == run.id))
                    if _mf is not None:
                        _mf.core_revision_id = core_snapshot.revision_id if core_snapshot else None
                        _mf.core_identity_source_version_id = _mf.agent_version_id
                        await self.db.flush()
                except Exception:
                    logger.debug("manifest core pin update skipped", exc_info=True)

                # Full uncovered conversation for this session — ordered
                # parent-level records minus covered/thinking/sub-agent rows
                # and the current run (whose user message is appended by the
                # harness with its stored id). No LIMIT cut.
                from .harness.conversation import Conversation

                conversation = await Conversation.load(self.db, session, exclude_run_id=run.id)

                # Workspace root was resolved and the session pinned at
                # admission, before the Run row existed.
                if wm.is_managed_root(message.bot_id, workspace_path):
                    wm.create_workspace(message.bot_id)
                elif not workspace_path.is_dir():
                    # External roots are attach-only — a missing directory
                    # fails the run honestly instead of being recreated.
                    ws_error = (
                        f"Workspace directory is unavailable: {workspace_path}. "
                        "Re-select an existing folder in agent settings."
                    )

                    async def _fail_workspace() -> None:
                        r = await self.db.get(Run, run.id, populate_existing=True)
                        if r is not None:
                            r.status = "failed"
                            r.error = ws_error
                        # Re-apply the manifest core pin — a lock rollback
                        # discards the flush staged above.
                        try:
                            from .models.execution_manifest import (
                                ExecutionManifest as _EM,
                            )

                            mf = await self.db.scalar(select(_EM).where(_EM.run_id == run.id))
                            if mf is not None:
                                mf.core_revision_id = (
                                    core_snapshot.revision_id if core_snapshot else None
                                )
                                mf.core_identity_source_version_id = mf.agent_version_id
                        except Exception:
                            logger.debug("manifest core pin update skipped", exc_info=True)
                        await self.db.commit()

                    await retry_locked_transaction(_fail_workspace, self.db, "workspace fail mark")
                    return run
                if not agent_config.workspace:
                    agent_config.workspace = str(wm.get_workspace_path(message.bot_id))
                run.workspace_path = str(workspace_path)

                # Store uploads in the workspace. Only metadata and relative
                # paths are passed to the model; tools read content on demand.
                attachment_context = await _prepare_attachment_context(
                    message.attachments or [], str(workspace_path)
                )

                # Persist attachment metadata with the resolved workspace
                # paths so preview chips resolve the stored file.
                attachments_payload = None
                if attachment_context:
                    import json as _json

                    attachments_payload = _json.dumps(
                        [
                            {
                                k: r[k]
                                for k in (
                                    "id",
                                    "type",
                                    "mime_type",
                                    "filename",
                                    "url",
                                    "path",
                                    "size",
                                    "room_file_id",
                                    "sha256",
                                )
                                if k in r
                            }
                            for r in attachment_context
                        ]
                    )
                    user_msg.attachments = attachments_payload
                    await self.db.flush()

                # Events and tool writes share the run's AsyncSession — one
                # lock serializes both so parallel tool calls can't commit
                # concurrently.
                persister = RunEventPersister(
                    db=self.db,
                    run=run,
                    event_emitter=event_emitter,
                    agent_id=message.bot_id,
                    session_id=session.id,
                )

                # Set up syscall handler — shares the persister's db_lock so
                # event writes and tool writes serialize on one AsyncSession.
                syscall_handler = SyscallHandler(
                    db=self.db,
                    workspace_path=str(workspace_path),
                    sandbox_mode=agent_config.sandbox_mode,
                    db_lock=persister.db_lock,
                )

                # Scripted test runs are headless — the mediator auto-resolves
                # approval prompts and elicitations instead of parking forever.
                syscall_handler._is_test_run = run.is_test

                # W8: schedule context — pre-approved capability scope (inside
                # the agent ceiling) and an optional per-run cost limit.
                _sched_ctx = message.schedule_context or {}
                syscall_handler._schedule_context = _sched_ctx or None
                if _sched_ctx:
                    syscall_handler._schedule_auto_approve = set(
                        _sched_ctx.get("auto_approve") or []
                    )
                    if _sched_ctx.get("max_cost") is not None:
                        agent_config.limits.max_cost_per_run = float(_sched_ctx["max_cost"])

                # Commit all pre-loop writes (run status, manifest, workspace,
                # attachments) so the SQLite write lock is released before the
                # first model call — holding it across the model call starves
                # every other writer when runs overlap (B31). The op re-fetches
                # and re-applies every staged write so a lock retry stays
                # idempotent.
                async def _pre_dispatch() -> None:
                    r = await self.db.get(Run, run.id, populate_existing=True)
                    if r is not None:
                        r.workspace_path = str(workspace_path)
                    if attachments_payload is not None:
                        u = await self.db.get(Message, user_msg.id, populate_existing=True)
                        if u is not None:
                            u.attachments = attachments_payload
                    try:
                        from .models.execution_manifest import (
                            ExecutionManifest as _EM,
                        )

                        mf = await self.db.scalar(select(_EM).where(_EM.run_id == run.id))
                        if mf is not None:
                            mf.core_revision_id = (
                                core_snapshot.revision_id if core_snapshot else None
                            )
                            mf.core_identity_source_version_id = mf.agent_version_id
                    except Exception:
                        logger.debug("manifest core pin update skipped", exc_info=True)
                    # Heal ORM rows the harness reads after this commit.
                    await self.db.get(Session, session_id, populate_existing=True)
                    await self.db.get(Run, run.id, populate_existing=True)
                    await self.db.commit()

                await retry_locked_transaction(_pre_dispatch, self.db, "pre-dispatch writes")

                # Steps 8-11: Run the harness (with guardrailed user message + attachments)
                try:
                    result: RunResult = await self.harness.run(
                        agent_config=agent_config,
                        session=session,
                        message=guardrailed_text,
                        syscall_handler=syscall_handler,
                        run_id=run.id,
                        conversation=conversation,
                        current_message_id=user_msg.id,
                        core_snapshot=core_snapshot,
                        trigger=trigger,
                        event_emitter=persister.emit,
                        attachments=attachment_context,
                        skill=message.skill,
                        resolved_skills=resolved_skills,
                    )
                except (asyncio.CancelledError, Exception):
                    await persister.flush_partial()
                    raise
                if result.status != "completed":
                    await persister.flush_partial()

                # Step 13: Record — persist the outcome and close the Run
                await self._record_result(run, session, agent_config, result, persister)

            except Exception:
                # Pipeline exception — mark run as failed (see
                # _mark_run_failed for why this goes through a fresh session).
                logger.exception("Pipeline run failed")
                rid = run.id
                await self.db.rollback()
                await _mark_run_failed(rid)
                raise

        return run

    async def _record_result(
        self,
        run: Run,
        session: Session,
        agent_config: Any,
        result: RunResult,
        persister: RunEventPersister,
    ) -> None:
        """Step 13: persist the assistant reply, close the Run, schedule
        the deferred session title, and commit."""
        from .db import retry_locked_transaction
        from .models.source import RunSource
        from .models.web_source import WebSource

        # Runs that end without a final answer (e.g. an expired HITL
        # decision) persist no synthesized row — any streamed partial
        # content is preserved via flush_partial instead. flush_partial
        # commits on its own, so it runs before the retried op below.
        if not result.final_answer:
            await persister.flush_partial()

        # Close the Run. W5.9 — cost comes from the call ledger (the single
        # spend authority: reasoning + image/media + sub-agent + compaction),
        # not the harness-local counter which only saw reasoning responses.
        # Runs with no ledger rows at all (pre-ledger or ledger-less tests)
        # keep the recorded total as fallback.
        try:
            from .db import async_session_factory
            from .services import run_budget

            async with async_session_factory() as budget_db:
                spend = await run_budget.settled_run_spend(budget_db, run.id)
            if spend.calls:
                run_cost = spend.known
                unpriced_calls = spend.unpriced_calls
            else:
                run_cost = result.total_cost
                unpriced_calls = result.budget_unpriced_calls
        except Exception:
            run_cost = result.total_cost
            unpriced_calls = result.budget_unpriced_calls

        # Context and capability metadata for the run trace. An unpriced
        # billable call means the cost ceiling was not fully enforceable —
        # disclose the count alongside the token breakdown (W5.11).
        breakdown = dict(result.context_breakdown)
        if unpriced_calls:
            breakdown["budget_unpriced_calls"] = unpriced_calls
        breakdown_json = json.dumps(breakdown)
        caps_json = json.dumps(result.loaded_capabilities)

        # Snapshot scalars/PKs before the op — a SQLITE_BUSY rollback expires
        # ORM state, so every write is re-fetched and re-applied inside.
        run_id = run.id
        sess_id = session.id
        agent_id = agent_config.id

        async def _record() -> None:
            r = await self.db.get(Run, run_id, populate_existing=True)
            s = await self.db.get(Session, sess_id, populate_existing=True)

            # Store the assistant's response inside the op —
            # final_message consumes the buffered partial, so a lock retry
            # must be able to re-create the row.
            msg = None
            if result.final_answer:
                msg = persister.final_message(result.final_answer)
                self.db.add(msg)
                await self.db.flush()

            source_rows = (
                (await self.db.execute(select(RunSource).where(RunSource.run_id == run_id)))
                .scalars()
                .all()
            )
            for source in source_rows:
                source.message_id = msg.id if msg else None
            web_source_rows = (
                (await self.db.execute(select(WebSource).where(WebSource.run_id == run_id)))
                .scalars()
                .all()
            )
            for source in web_source_rows:
                source.message_id = msg.id if msg else None

            # Index in messages FTS5 (episodic — exact recall via
            # search_history)
            if msg is not None:
                from .memory.episodic import index_message

                await index_message(
                    self.db,
                    msg.id,
                    run_id,
                    sess_id,
                    agent_id,
                    result.final_answer,
                )

            if r is not None:
                r.status = result.status
                r.tokens_in = result.tokens_in
                r.tokens_out = result.tokens_out
                r.cost = run_cost
                completed_at = datetime.now(UTC)
                r.completed_at = completed_at
                # populate_existing reloads started_at from SQLite as a
                # naive datetime — normalize before subtracting.
                started_at = r.started_at
                if started_at is not None and started_at.tzinfo is None:
                    started_at = started_at.replace(tzinfo=UTC)
                r.latency_ms = (
                    int((completed_at - started_at).total_seconds() * 1000) if started_at else 0
                )
                if result.error:
                    r.error = result.error
                r.context_tokens = result.context_tokens
                r.max_context_tokens = result.max_context_tokens
                r.compacted = result.compacted
                r.context_breakdown = breakdown_json
                r.loaded_capabilities = caps_json

            # Update session activity
            if s is not None:
                s.last_activity_at = datetime.now(UTC)

            await self.db.commit()

        await retry_locked_transaction(_record, self.db, "record run result")

        _maybe_schedule_session_title(session, run, agent_config, result)
        # Run went terminal + last_activity moved — wake the idle
        # scheduler (deadline refresh + skipped-reflection retry).
        from .memory.episodic import poke_session_sweeper

        poke_session_sweeper()

    async def _resolve_contact(self, message: InboundMessage) -> Contact:
        """Step 4: Look up or create a Contact by (channel, bot_id, external_user_id)."""
        result = await self.db.execute(
            select(Contact).where(
                Contact.channel == message.channel,
                Contact.bot_id == message.bot_id,
                Contact.external_user_id == message.external_user_id,
            )
        )
        contact = result.scalar_one_or_none()
        if contact is None:
            contact = Contact(
                id=str(uuid.uuid4()),
                channel=message.channel,
                bot_id=message.bot_id,
                external_user_id=message.external_user_id,
                display_name=message.external_user_id,
            )
            self.db.add(contact)
            await self.db.flush()
        return contact

    async def _resolve_session(
        self,
        contact_id: str,
        agent_id: str,
        explicit_session_id: str | None = None,
        new_session: bool = False,
        channel: str | None = None,
        external_user_id: str | None = None,
        channel_config_id: str | None = None,
        conversation_key: str | None = None,
        reply_address: dict[str, Any] | None = None,
    ) -> Session:
        """Step 5: Resume the live session or open one.

        If explicit_session_id is provided, use that session (must belong to
        this contact+agent). If new_session is True, skip auto-resume and create
        a fresh session. Otherwise, resume the most recent active session or
        create a new one.

        For external channels (channel is not None): always reuse the session
        for that channel+external_user_id, regardless of idle timeout. This
        keeps channel conversations persistent — one session per chat.
        """
        if explicit_session_id:
            result = await self.db.execute(
                select(Session).where(
                    Session.id == explicit_session_id,
                    Session.contact_id == contact_id,
                    Session.agent_id == agent_id,
                )
            )
            session = result.scalar_one_or_none()
            if session is not None:
                # Explicit resume — a closed session is reopened, same as a
                # channel resume: the operator chose to continue it.
                if session.closed:
                    session.closed = False
                    session.status = "active"
                    # A resume is activity — without the bump the stale
                    # timestamp reads as past-due and the sweeper could
                    # close the session before its new run registers.
                    session.last_activity_at = datetime.now(UTC)
                    await self.db.flush()
                return session
            # Fall through to auto-resume if session not found

        # For external channels: find the session for this conversation.
        # New rows can match the normalized D03 conversation key. Legacy
        # Telegram/Zalo rows predate it, so those platforms retain the
        # channel+chat fallback byte-for-byte; thread-bearing conversations
        # never use that fallback because it would merge distinct threads.
        legacy_channel_route = channel in {"telegram", "zalo_bot", "zalo_oa", "discord"}
        keyed_channel_route = bool(channel and external_user_id and conversation_key)
        if channel and external_user_id:
            reply_json = json.dumps(reply_address) if reply_address else None

            def reuse(session: Session) -> Session:
                if session.status != "active":
                    session.status = "active"
                    session.closed = False
                session.last_activity_at = datetime.now(UTC)
                if channel_config_id and not session.channel_config_id:
                    session.channel_config_id = channel_config_id
                if conversation_key and not session.conversation_key:
                    session.conversation_key = conversation_key
                if reply_json:
                    session.reply_address = reply_json
                return session

            if conversation_key:
                result = await self.db.execute(
                    select(Session).where(
                        Session.agent_id == agent_id,
                        Session.channel == channel,
                        Session.conversation_key == conversation_key,
                    )
                )
                session = result.scalars().first()
                if session is not None:
                    reuse(session)
                    await self.db.flush()
                    return session

            legacy_route = legacy_channel_route or not (reply_address or {}).get("thread_id")
            if legacy_route:
                result = await self.db.execute(
                    select(Session)
                    .where(
                        Session.agent_id == agent_id,
                        Session.channel == channel,
                        Session.external_user_id == external_user_id,
                    )
                    .order_by(Session.last_activity_at.desc())
                )
                session = result.scalars().first()
                if session is not None:
                    reuse(session)
                    await self.db.flush()
                    return session

        # Skip auto-resume if requested — and never use the contact-wide
        # fallback for a keyed non-legacy channel conversation: on a
        # thread-native platform that would merge distinct threads before
        # their first keyed session exists.
        if not new_session and not (keyed_channel_route and not legacy_channel_route):
            result = await self.db.execute(
                select(Session)
                .where(
                    Session.contact_id == contact_id,
                    Session.agent_id == agent_id,
                    Session.status == "active",
                )
                .order_by(Session.last_activity_at.desc())
            )
            session = result.scalars().first()
            if session is not None:
                return session

        # Pin the workspace at creation — a later change to the agent's
        # default must never re-anchor this session's files.
        from .agent_service import get_active_config

        cfg = await get_active_config(self.db, agent_id)
        session = Session(
            id=str(uuid.uuid4()),
            contact_id=contact_id,
            agent_id=agent_id,
            status="active",
            channel=channel,
            external_user_id=external_user_id,
            channel_config_id=channel_config_id,
            conversation_key=conversation_key,
            reply_address=json.dumps(reply_address) if reply_address else None,
            workspace_path=str(
                WorkspaceManager().resolve_agent_root(agent_id, cfg.workspace if cfg else "")
            ),
        )
        self.db.add(session)
        await self.db.flush()
        return session

    async def _close_idle_sessions(
        self, agent_id: str, contact_id: str, exclude_session_id: str | None = None
    ) -> None:
        """Lazy trigger (Trigger 1): close idle sessions for this agent+contact.

        Called at run start. Discovery is awaited inline; each candidate
        close runs as its own background task so the incoming run never
        waits on other sessions' summary, learning, or reflection work.
        """
        from .agent_service import get_active_config
        from .db import async_session_factory
        from .memory.episodic import find_idle_sessions, spawn_close_task

        try:
            # Snapshot tuples only — close attempts run on their OWN DB
            # sessions so a failing close never touches self.db and never
            # starves the rest of the idle list.
            async with async_session_factory() as discovery:
                probe_config = await get_active_config(discovery, agent_id)
                timeout = (
                    probe_config.limits.session_idle_timeout_min if probe_config is not None else 30
                )
                idle = [
                    (s.id, s.agent_id, s.contact_id)
                    for s in await find_idle_sessions(discovery, idle_minutes=timeout)
                ]
            for sid, aid, cid in idle:
                if aid != agent_id or cid != contact_id:
                    continue
                if exclude_session_id and sid == exclude_session_id:
                    continue
                spawn_close_task(self._close_one_idle(sid, aid, cid))
        except Exception:
            # Non-critical — never block the run on lazy learning.
            pass

    async def _close_one_idle(self, sid: str, aid: str, cid: str) -> None:
        """Close one idle session on its own DB session."""
        from .agent_service import get_active_config
        from .db import async_session_factory
        from .memory.episodic import (
            close_retry_blocked,
            close_session,
            session_idle_age_minutes,
        )
        from .models.session import Session

        try:
            async with async_session_factory() as owned:
                sess = await owned.get(Session, sid)
                # Persisted backoff/exhaustion — run-start closes share the
                # sweeper's schedule and cannot bypass it (W5.6).
                if sess is None or close_retry_blocked(sess):
                    return
                agent_config = await get_active_config(owned, aid)
                if agent_config is None:
                    return
                if session_idle_age_minutes(sess) < agent_config.limits.session_idle_timeout_min:
                    return
                await close_session(owned, agent_config, sess, cid)
        except Exception as exc:
            logger.warning("Idle session close failed for %s: %s", sid, type(exc).__name__)
