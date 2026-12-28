"""Run manager — first-class run lifecycle, decoupled from HTTP connections.

A run is created via POST /message, executes independently, and can be:
  - Streamed via GET /runs/{id}/events (reconnectable SSE)
  - Polled via GET /runs/{id} (works even when detached)
  - Stopped via POST /runs/{id}/stop
  - Resumed via POST /api/approvals/{id}/approve (HITL)

The run executes in a managed asyncio.Task tracked by run_id. Events are
buffered per-run so reconnects don't lose data. When the run finishes,
the RunContext stays registered for late reconnects and status polling.

This is the transport-agnostic core: CLI, scheduler, and connectors
can call run_agent() directly without this module. The run manager is
only needed for the HTTP/SSE transport (reconnectable streams).
"""

import asyncio
from dataclasses import dataclass, field

from .db import async_session_factory, retry_locked_transaction
from .notifications import call_brief, create_notification, one_line
from .pipeline import Attachment
from .runner import run_agent


async def _notify_run_event(
    *,
    notification_type: str,
    severity: str,
    title: str,
    message: str,
    run_id: str,
    agent_id: str,
    session_id: str,
    excerpt_reply: bool = False,
) -> None:
    action_path = f"/agents/{agent_id}/chat?session={session_id}"
    try:
        async with async_session_factory() as db:

            async def _notify() -> None:
                nonlocal message
                if excerpt_reply:
                    # run_completed carries the tail of the assistant reply so
                    # the ping itself tells the operator what came back.
                    from sqlalchemy import select

                    from .models.run import Message

                    last = await db.scalar(
                        select(Message.content)
                        .where(Message.run_id == run_id, Message.role == "assistant")
                        .order_by(Message.seq.desc())
                        .limit(1)
                    )
                    if last:
                        from .notifications import one_line

                        message = one_line(last)
                await create_notification(
                    db,
                    notification_type=notification_type,
                    severity=severity,
                    title=title,
                    message=message,
                    action_path=action_path,
                    entity_id=run_id,
                    entity_type="run",
                    agent_id=agent_id,
                )
                await db.commit()

            await retry_locked_transaction(_notify, db, "run event notification")
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Failed to persist run notification")


async def _update_run_status(run_id: str, status: str, error: str | None = None) -> None:
    """Persist a run status change to the DB."""
    from sqlalchemy import update

    from .models.run import Run

    try:
        async with async_session_factory() as db:

            async def _update() -> None:
                values: dict = {"status": status}
                if error:
                    values["error"] = error
                if status in ("completed", "failed", "stopped", "interrupted"):
                    from datetime import UTC, datetime

                    values["completed_at"] = datetime.now(UTC)
                await db.execute(update(Run).where(Run.id == run_id).values(**values))
                await db.commit()

            await retry_locked_transaction(_update, db, "persist run status")
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Failed to persist run status %s", status)


@dataclass
class RunContext:
    """Per-run context: the executing task + event buffer for reconnectable SSE.

    Events are stored as (seq, event_type, payload) tuples. The seq number
    lets reconnecting clients resume from where they left off.
    """

    run_id: str
    session_id: str
    agent_id: str
    task: asyncio.Task
    status: str = "running"  # running, awaiting_approval, completed, failed, stopped
    events: list[tuple[int, str, dict]] = field(default_factory=list)
    _seq: int = 0
    _waiters: list[asyncio.Future] = field(default_factory=list)

    def append_event(self, event_type: str, payload: dict) -> int:
        """Buffer an event and notify any SSE readers waiting for new events."""
        self._seq += 1
        seq = self._seq
        self.events.append((seq, event_type, payload))
        # Wake up any SSE readers waiting for the next event
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(seq)
        self._waiters.clear()
        return seq

    async def wait_for_event(self, after_seq: int, timeout: float = 1.0) -> int | None:
        """Wait for an event with seq > after_seq. Returns the new seq, or None on timeout."""
        # Check if there's already a newer event buffered
        for seq, _, _ in reversed(self.events):
            if seq > after_seq:
                return seq
        # No newer event — wait for one to arrive
        future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._waiters.append(future)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            if not future.done():
                self._waiters.remove(future)
            return None


# Process-global registry of active runs
_active_runs: dict[str, RunContext] = {}

# Events that arrived before their RunContext registered — an instantly
# refused or failed run can reach message_complete while start_run() is
# still suspended on the startup future. Replayed at registration so the
# terminal event, status, and notification aren't dropped.
_pending_events: dict[str, list[tuple[str, dict]]] = {}


def get_run(run_id: str) -> RunContext | None:
    """Get an active run context by run_id."""
    return _active_runs.get(run_id)


def list_active_runs() -> list[RunContext]:
    """List all active runs."""
    return list(_active_runs.values())


async def start_run(
    agent_id: str,
    text: str,
    user_id: str,
    *,
    is_test: bool = False,
    model_override: dict[str, str] | None = None,
    session_id: str | None = None,
    new_session: bool = False,
    attachments: list[Attachment] | None = None,
    skill: str | None = None,
    trigger: str = "user_message",
    channel: str = "dashboard_chat",
    external_user_id: str | None = None,
    provenance: dict | None = None,
) -> dict[str, str]:
    """Start a run in a managed task. Returns {run_id, session_id}.

    The run executes independently of this call. Events are buffered in the
    RunContext and can be read via GET /runs/{id}/events.
    """
    # The run_id is captured from the run_started event (fires early in the pipeline)
    run_id_future: asyncio.Future[str] = asyncio.get_event_loop().create_future()
    session_id_future: asyncio.Future[str] = asyncio.get_event_loop().create_future()

    def _deliver(rid: str, event_type: str, payload: dict) -> None:
        ctx = _active_runs[rid]
        if event_type == "tool_call" and payload.get("run_status") in (
            "running",
            "awaiting_approval",
        ):
            ctx.status = payload["run_status"]
        if event_type == "tool_call" and payload.get("status") == "pending_approval":
            ctx.status = payload.get("run_status", "awaiting_approval")
            asyncio.create_task(
                _notify_run_event(
                    notification_type="approval_required",
                    severity="warning",
                    title="Approval required",
                    message=f"Waiting to run {call_brief(payload)}.",
                    run_id=rid,
                    agent_id=ctx.agent_id,
                    session_id=ctx.session_id,
                )
            )
        elif event_type == "message_complete":
            status = payload.get("status", "completed")
            ctx.status = status
            asyncio.create_task(_update_run_status(rid, status))
            # W7/D10: every terminal run outcome releases desktop ownership
            # and invalidates element references — run-bound, never reused.
            try:
                from .desktop.registry import desktop_registry

                asyncio.create_task(desktop_registry.release_for_run(rid))
            except Exception:
                pass
            if status == "failed":
                asyncio.create_task(
                    _notify_run_event(
                        notification_type="run_failed",
                        severity="error",
                        title="Run failed",
                        message=one_line(payload.get("error") or "An agent run failed.", 240),
                        run_id=rid,
                        agent_id=ctx.agent_id,
                        session_id=ctx.session_id,
                    )
                )
            elif status == "completed":
                asyncio.create_task(
                    _notify_run_event(
                        notification_type="run_completed",
                        severity="info",
                        title="Run completed",
                        message="A background run finished successfully.",
                        run_id=rid,
                        agent_id=ctx.agent_id,
                        session_id=ctx.session_id,
                        excerpt_reply=True,
                    )
                )
                from .room_files import auto_share_run_outputs

                asyncio.create_task(auto_share_run_outputs(rid))
        ctx.append_event(event_type, payload)

    async def event_callback(event_type: str, payload: dict) -> None:
        # Capture run_id and session_id from run_started (fires before other events)
        if event_type == "run_started":
            rid = payload.get("run_id", "")
            sid = payload.get("session_id", "")
            if rid and not run_id_future.done():
                run_id_future.set_result(rid)
            if sid and not session_id_future.done():
                session_id_future.set_result(sid)
        # Deliver events into the RunContext once registered; before that
        # hold them — an instantly refused/failed run reaches its terminal
        # event while start_run() is still suspended on the startup future.
        rid = payload.get("run_id") or (run_id_future.result() if run_id_future.done() else None)
        if rid:
            if rid in _active_runs:
                _deliver(rid, event_type, payload)
            elif event_type != "run_started" and len(_pending_events) < 1024:
                _pending_events.setdefault(rid, []).append((event_type, payload))

    async def _execute() -> None:
        """The run executor — runs in a managed task."""
        try:
            await run_agent(
                agent_id=agent_id,
                text=text,
                user_id=user_id,
                is_test=is_test,
                model_override=model_override,
                session_id=session_id,
                new_session=new_session,
                attachments=attachments,
                event_callback=event_callback,
                skill=skill,
                trigger=trigger,
                channel=channel,
                external_user_id=external_user_id,
                provenance=provenance,
            )
        except asyncio.CancelledError:
            rid = run_id_future.result() if run_id_future.done() else None
            if rid:
                # Conversation browsers survive Stop for follow-up messages;
                # sessionless browsers and background terminals are cleaned.
                try:
                    from .terminal.registry import terminal_registry

                    await terminal_registry.close_for_run(rid)
                except Exception:
                    pass
                try:
                    from .browser.registry import browser_registry

                    await browser_registry.close_for_run(rid)
                except Exception:
                    pass
                try:
                    from .desktop.registry import desktop_registry

                    await desktop_registry.release_for_run(rid)
                except Exception:
                    pass
            if rid and rid in _active_runs:
                ctx = _active_runs[rid]
                ctx.status = "stopped"
                ctx.append_event(
                    "message_complete",
                    {
                        "run_id": rid,
                        "status": "stopped",
                        "error": "Run was stopped by user",
                    },
                )
            raise
        except Exception as e:
            import traceback

            traceback.print_exc()
            rid = run_id_future.result() if run_id_future.done() else None
            if rid and rid in _active_runs:
                ctx = _active_runs[rid]
                ctx.status = "failed"
                ctx.append_event(
                    "message_complete",
                    {
                        "run_id": rid,
                        "status": "failed",
                        "error": str(e),
                    },
                )
            if not run_id_future.done():
                run_id_future.set_exception(e)

    task = asyncio.create_task(_execute())

    # Wait for the run_id (run_started fires early, before any LLM calls)
    try:
        run_id = await asyncio.wait_for(run_id_future, timeout=30.0)
    except TimeoutError:
        task.cancel()
        raise RuntimeError("Run failed to start — no run_started event received")
    except Exception:
        task.cancel()
        raise

    try:
        session_id = await asyncio.wait_for(session_id_future, timeout=1.0)
    except TimeoutError:
        session_id = ""

    # Register the RunContext
    ctx = RunContext(
        run_id=run_id,
        session_id=session_id,
        agent_id=agent_id,
        task=task,
    )
    _active_runs[run_id] = ctx

    # Replay events that fired before registration (a run refused or
    # failed at admission reaches message_complete first).
    for et, pl in _pending_events.pop(run_id, []):
        _deliver(run_id, et, pl)

    # Auto-cleanup when the task finishes — keep context for 60s for late
    # reconnects and status polling, then remove from memory.
    def _on_done(t: asyncio.Task) -> None:
        if run_id in _active_runs:
            ctx = _active_runs[run_id]
            if ctx.status == "running":
                ctx.status = "completed"

            # Schedule cleanup after 60s (events are in the DB, context is just a cache)
            async def _delayed_cleanup() -> None:
                await asyncio.sleep(60)
                _active_runs.pop(run_id, None)

            asyncio.create_task(_delayed_cleanup())

    task.add_done_callback(_on_done)

    return {"run_id": run_id, "session_id": session_id}


async def stop_run(run_id: str) -> bool:
    """Stop a running run. Returns True if the run was stopped."""
    ctx = _active_runs.get(run_id)
    if ctx is None or ctx.task.done():
        return False
    ctx.task.cancel()
    try:
        await ctx.task
    except asyncio.CancelledError:
        pass
    ctx.status = "stopped"
    await _update_run_status(run_id, "stopped")
    return True


async def get_run_status(run_id: str) -> dict | None:
    """Get the status of a run. Works even when detached from SSE.

    Falls back to the DB for runs that have finished and been cleaned up
    from memory, so status polling works after the 60s buffer window.
    """
    ctx = _active_runs.get(run_id)
    if ctx is not None:
        return {
            "run_id": ctx.run_id,
            "session_id": ctx.session_id,
            "agent_id": ctx.agent_id,
            "status": ctx.status,
            "event_count": len(ctx.events),
        }

    # Fall back to DB lookup for runs that have finished and been cleaned up
    from sqlalchemy import select

    from .db import async_session_factory
    from .models.run import Run

    async with async_session_factory() as db:
        result = await db.execute(select(Run).where(Run.id == run_id))
        run = result.scalar_one_or_none()
        if run is None:
            return None
        return {
            "run_id": run.id,
            "session_id": run.session_id,
            "agent_id": run.agent_id,
            "status": run.status,
            "event_count": 0,  # Events are in the DB, not in memory
        }
