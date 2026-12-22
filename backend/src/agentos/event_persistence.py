"""Run event persistence — turns harness/pipeline events into Message rows.

The pipeline wraps its SSE emitter with :class:`RunEventPersister` so that
thinking chunks, intermediate narration, and tool-call outcomes survive
``message_complete`` reloads as conversation history. Seq numbers are
monotonic per run (user message is seq=0, so this starts at 1) and
sub-agent events get separate buffers persisted with ``subagent_id`` set.

All database access goes through ``db_lock`` — the same lock the run's
``SyscallHandler`` uses for tool writes — because parallel tool calls can
emit events concurrently and SQLAlchemy sessions are not safe for
concurrent commits.
"""

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .db import retry_locked_transaction
from .models.run import Message, Run

logger = logging.getLogger(__name__)

_TERMINAL_TOOL_STATUSES = ("complete", "denied", "failed", "timeout", "interrupted", "expired")


class RunEventPersister:
    """Persist run events as Messages; forward them to the SSE emitter.

    ``emit(event_type, payload)`` returns a receipt
    ``{assistant_message_id, tool_message_id}`` when a tool outcome was
    persisted, else ``None``. Receipts are cached per call id — duplicate
    terminal emissions return the same ids.
    """

    def __init__(
        self,
        db: AsyncSession,
        run: Run,
        *,
        event_emitter: Any = None,
        agent_id: str,
        session_id: str,
        db_lock: asyncio.Lock | None = None,
    ) -> None:
        self._db = db
        self._run = run
        # Plain PK survives rollback() — it expires every ORM attribute,
        # and expired access in async context raises MissingGreenlet.
        self._run_id = run.id
        self._forward = event_emitter
        self._agent_id = agent_id
        self._session_id = session_id
        self.db_lock = db_lock if db_lock is not None else asyncio.Lock()
        self._msg_seq = 1  # user message is seq=0
        self._thinking_buffers: dict[str | None, list[str]] = {None: []}
        self._token_buffers: dict[str | None, list[str]] = {None: []}
        self._tool_calls_seen: set[tuple[str | None, str]] = set()
        self._tool_call_receipts: dict[tuple[str | None, str], dict] = {}
        self._pending_approvals: set[tuple[str | None, str]] = set()
        self._partial_message: Message | None = None
        self._checkpoint_at = 0.0
        # Narration row id for the current tool batch, per scope — flushed
        # at the first tool_call event, read when each call's terminal
        # receipt is built.
        self._narration_ids: dict[str | None, str] = {}

    @property
    def next_seq(self) -> int:
        """Next unused seq — the final assistant message takes this slot."""
        return self._msg_seq

    def final_message(self, content: str) -> Message:
        """Finish the current checkpoint, or allocate one final assistant row."""
        message = self._partial_message
        if message is None:
            message = Message(
                id=str(uuid.uuid4()),
                run_id=self._run.id,
                role="assistant",
                content=content,
                seq=self._msg_seq,
            )
            self._msg_seq += 1
        else:
            message.content = content
            self._partial_message = None
        self._token_buffers[None] = []
        return message

    async def flush_partial(self) -> None:
        """Preserve unfinished parent output when execution stops or fails."""
        async with self.db_lock:
            new_rows: list[tuple[str, str, int]] = []
            partial_id: str | None = None
            partial_content: str | None = None
            for role, buffers in (
                ("thinking", self._thinking_buffers),
                ("assistant", self._token_buffers),
            ):
                content = "".join(buffers.get(None, []))
                if content:
                    if role == "assistant" and self._partial_message is not None:
                        partial_id = self._partial_message.id
                        partial_content = content
                        self._partial_message = None
                        continue
                    new_rows.append((role, content, self._msg_seq))
                    self._msg_seq += 1

            async def _flush() -> None:
                # Re-fetch so a lock rollback can't strand expired ORM
                # state; re-apply every staged write inside the retry.
                await self._db.get(Run, self._run_id, populate_existing=True)
                for role, content, seq in new_rows:
                    self._db.add(
                        Message(
                            run_id=self._run_id,
                            role=role,
                            content=content,
                            seq=seq,
                        )
                    )
                if partial_id is not None:
                    pm = await self._db.get(Message, partial_id, populate_existing=True)
                    if pm is not None:
                        pm.content = partial_content
                await self._db.commit()

            await retry_locked_transaction(_flush, self._db, "flush partial messages")
            self._thinking_buffers[None] = []
            self._token_buffers[None] = []

    async def emit(self, event_type: str, payload: dict) -> dict | None:
        async with self.db_lock:
            return await self._emit(event_type, payload)

    async def _emit(self, event_type: str, payload: dict) -> dict | None:
        if event_type == "tool_call":
            call = (payload.get("subagent_id"), payload.get("id", ""))
            status = payload.get("status")
            if status == "pending_approval" and call not in self._tool_calls_seen:
                self._pending_approvals.add(call)
            elif status in (*_TERMINAL_TOOL_STATUSES, "running", "pending_input"):
                self._pending_approvals.discard(call)
            if self._run.status in ("pending", "running", "awaiting_approval"):
                run_status = "awaiting_approval" if self._pending_approvals else "running"
                if self._run.status != run_status:

                    async def _set_run_status() -> None:
                        # Re-fetch by PK — a lock rollback expires ORM state.
                        r = await self._db.get(Run, self._run_id, populate_existing=True)
                        if r is not None:
                            r.status = run_status
                        await self._db.commit()

                    await retry_locked_transaction(_set_run_status, self._db, "run status event")
                payload = {**payload, "run_status": run_status}
        # Forward to the real emitter (SSE broadcast)
        if self._forward:
            result_emit = self._forward(event_type, payload)
            if hasattr(result_emit, "__await__"):
                await result_emit

        # Determine which buffer set to use (parent vs sub-agent)
        sub_id = payload.get("subagent_id")
        if sub_id not in self._thinking_buffers:
            self._thinking_buffers[sub_id] = []
        if sub_id not in self._token_buffers:
            self._token_buffers[sub_id] = []
        tb = self._thinking_buffers[sub_id]
        tkb = self._token_buffers[sub_id]

        receipt = None
        tool_message_id: str | None = None

        # Persist thinking as a single Message when it's done
        # (we buffer chunks and flush on first token/tool_call)
        if event_type == "thinking":
            tb.append(payload.get("content", ""))

        # Buffer text tokens — these are intermediate narration that
        # the model produces before tool calls. We flush them as an
        # assistant message when a tool_call arrives.
        if event_type == "token":
            tkb.append(payload.get("content", ""))

        # Flush thinking buffer on first token/tool_call
        if event_type in ("token", "tool_call") and tb:
            # Flush buffered thinking into one Message row
            thinking_text = "".join(tb)
            tb.clear()
            if thinking_text:
                thinking_msg = Message(
                    id=str(uuid.uuid4()),
                    run_id=self._run_id,
                    role="thinking",
                    content=thinking_text,
                    seq=self._msg_seq,
                    subagent_id=sub_id,
                )
                self._msg_seq += 1

                async def _flush_thinking() -> None:
                    # Heal ORM state a lock rollback may have expired.
                    await self._db.get(Run, self._run_id, populate_existing=True)
                    self._db.add(thinking_msg)
                    await self._db.commit()

                await retry_locked_transaction(_flush_thinking, self._db, "persist thinking")

        if event_type == "token" and sub_id is None and payload.get("content"):
            # Reuse ordinary Message rows. Checkpoint at most once per second
            # after the first chunk; never write a second streaming event ledger.
            now = time.monotonic()
            if self._partial_message is None:
                partial = Message(
                    id=str(uuid.uuid4()),
                    run_id=self._run_id,
                    role="assistant",
                    content="".join(tkb),
                    seq=self._msg_seq,
                )
                self._msg_seq += 1

                async def _add_partial() -> None:
                    await self._db.get(Run, self._run_id, populate_existing=True)
                    self._db.add(partial)
                    await self._db.commit()

                await retry_locked_transaction(_add_partial, self._db, "partial message")
                self._partial_message = partial
                self._checkpoint_at = now
            elif now - self._checkpoint_at >= 1:
                partial_id = self._partial_message.id
                partial_content = "".join(tkb)

                async def _update_partial() -> None:
                    await self._db.get(Run, self._run_id, populate_existing=True)
                    pm = await self._db.get(Message, partial_id, populate_existing=True)
                    if pm is not None:
                        pm.content = partial_content
                    await self._db.commit()

                await retry_locked_transaction(
                    _update_partial, self._db, "partial message checkpoint"
                )
                self._checkpoint_at = now

        # Flush token buffer when a tool_call arrives — the model
        # produced narration text before the tool call, save it
        # as an assistant message so it survives message_complete reload.
        if event_type == "tool_call" and tkb:
            text_content = "".join(tkb)
            tkb.clear()
            if text_content.strip():
                reuse_partial = sub_id is None and self._partial_message is not None
                if reuse_partial:
                    narration_id = self._partial_message.id
                    narration_msg = self._partial_message
                else:
                    narration_msg = Message(
                        id=str(uuid.uuid4()),
                        run_id=self._run_id,
                        role="assistant",
                        content=text_content,
                        seq=self._msg_seq,
                        subagent_id=sub_id,
                    )
                    self._msg_seq += 1
                    narration_id = narration_msg.id

                async def _persist_narration() -> None:
                    await self._db.get(Run, self._run_id, populate_existing=True)
                    if reuse_partial:
                        # Re-apply the content overwrite inside the retry —
                        # a rollback reverts dirty attributes to DB state.
                        pm = await self._db.get(Message, narration_id, populate_existing=True)
                        if pm is not None:
                            pm.content = text_content
                    else:
                        self._db.add(narration_msg)
                    await self._db.commit()

                await retry_locked_transaction(_persist_narration, self._db, "persist narration")
                if reuse_partial:
                    self._partial_message = None
                self._narration_ids[sub_id] = narration_id

        # Persist tool_call events (only on final status to avoid duplicates)
        if event_type == "tool_call":
            tc_id = payload.get("id", "")
            call_key = (sub_id, tc_id)
            status = payload.get("status", "")
            # Store the final state as a Message — every terminal
            # outcome, not just complete/denied.
            if call_key in self._tool_call_receipts:
                return self._tool_call_receipts[call_key]
            if status in _TERMINAL_TOOL_STATUSES and call_key not in self._tool_calls_seen:
                self._tool_calls_seen.add(call_key)
                tool_content = json.dumps(
                    {
                        "id": tc_id,
                        "capability": payload.get("capability", ""),
                        "args": payload.get("args", {}),
                        "status": status,
                        "result": payload.get("result"),
                        "denied_reason": payload.get("reason"),
                        "approval_id": payload.get("approval_id"),
                        "approval_batch_id": payload.get("approval_batch_id"),
                        "approval_batch_size": payload.get("approval_batch_size"),
                    }
                )
                tool_msg = Message(
                    id=str(uuid.uuid4()),
                    run_id=self._run_id,
                    role="tool_call",
                    content=tool_content,
                    seq=self._msg_seq,
                    subagent_id=sub_id,
                )
                self._msg_seq += 1

                async def _persist_tool_call() -> None:
                    await self._db.get(Run, self._run_id, populate_existing=True)
                    self._db.add(tool_msg)
                    await self._db.commit()

                await retry_locked_transaction(_persist_tool_call, self._db, "persist tool call")
                tool_message_id = tool_msg.id
                receipt = {
                    "assistant_message_id": self._narration_ids.get(sub_id),
                    "tool_message_id": tool_message_id,
                }
                self._tool_call_receipts[call_key] = receipt

        # Clear token buffer on guardrail correction — the corrected
        # content will be saved as the final assistant message.
        if event_type == "turn_complete":
            # Batch narration id is per-turn — a later tool batch
            # must not claim this turn's narration row.
            self._narration_ids.pop(sub_id, None)

        if event_type == "guardrail_correction":
            tkb.clear()
            if sub_id is None and self._partial_message is not None:
                correction_content = payload.get("content", "")
                partial_id = self._partial_message.id

                async def _correct_partial() -> None:
                    await self._db.get(Run, self._run_id, populate_existing=True)
                    pm = await self._db.get(Message, partial_id, populate_existing=True)
                    if pm is not None:
                        pm.content = correction_content
                    await self._db.commit()

                await retry_locked_transaction(_correct_partial, self._db, "guardrail correction")
                tkb.append(correction_content)

        # A parked approval flips the run to awaiting_approval so the
        # operator can discover it — persist it here (not in the
        # transport layer) so scheduled/channel runs behave the same.
        if event_type == "tool_call" and payload.get("status") == "pending_approval":
            asyncio.create_task(self._notify_approval_required(payload))

        return receipt

    async def _notify_approval_required(self, payload: dict) -> None:
        try:
            from .db import async_session_factory

            async with async_session_factory() as ndb:

                async def _notify() -> None:
                    from .notifications import call_brief, create_notification

                    await create_notification(
                        ndb,
                        notification_type="approval_required",
                        severity="warning",
                        title="Approval required",
                        message=(f"Waiting to run {call_brief(payload)}."),
                        action_path=(f"/agents/{self._agent_id}/chat?session={self._session_id}"),
                        entity_id=self._run_id,
                        entity_type="run",
                        agent_id=self._agent_id,
                    )
                    await ndb.commit()

                await retry_locked_transaction(_notify, ndb, "approval notification")
        except Exception:
            logger.debug("approval_required notification failed", exc_info=True)
