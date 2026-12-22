"""FastAPI app entry point (D3, D4 — control plane on 127.0.0.1:8081)."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

# Fix SSL certificate verification for LiteLLM's remote model catalog fetch
# and httpx requests. On macOS behind a corporate firewall/proxy, the system
# cert store (/etc/ssl/cert.pem) includes the proxy's CA, but Python's
# certifi bundle does not. Use the system cert store when available.
if "SSL_CERT_FILE" not in os.environ:
    if os.path.exists("/etc/ssl/cert.pem"):
        os.environ["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"
    else:
        import certifi

        os.environ["SSL_CERT_FILE"] = certifi.where()

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402

from .api import (  # noqa: E402
    agent_files,
    agents,
    approvals,
    browser,
    channels,
    chat,
    data,
    deck_exports,
    dependencies,
    desktop,
    elicitation,
    fs,
    home,
    knowledge,
    mcp,
    notifications,
    observability,
    providers,
    rooms,
    scheduler,
    schedules,
    settings,
    skills,
    speech,
)
from .auth import router as auth_router  # noqa: E402
from .capabilities.builtin import register_builtin_capabilities  # noqa: E402
from .db import init_db, is_database_locked  # noqa: E402
from .logging_config import configure_logging  # noqa: E402
from .speech.service import SpeechError  # noqa: E402

configure_logging()

# Background sweeper task handle
_sweeper_task: asyncio.Task | None = None

# The sweeper sleeps until the next idle deadline instead of polling on a
# fixed tick. These bounds apply when no deadline is nearer: a floor so a
# wake can't spin, and a cap so a missed poke self-heals within 5 minutes.
_SWEEP_MIN_SLEEP_SECONDS = 5.0
_SWEEP_FALLBACK_SECONDS = 300.0
# Retry scan for reflections skipped because the agent was busy at close:
# bounded to recently-closed dashboard sessions so the pass stays cheap.
_REFLECTION_RETRY_LOOKBACK_DAYS = 7
_REFLECTION_RETRY_LIMIT = 50


async def _session_sweeper() -> None:
    """Deadline-driven sweeper (Trigger 2): wake when a session's idle
    deadline arrives, close what's due, retry skipped reflections, repeat.

    Deadlines derive from persisted ``last_activity_at`` + the agent's live
    ``limits.session_idle_timeout_min``, so a restart loses nothing —
    overdue sessions are simply due on the first pass. Producers poke the
    wake event when deadline-relevant state changes (session created or
    resumed, run finished, agent config saved).
    """
    from .memory import episodic

    wake = asyncio.Event()
    episodic.register_session_wake(wake)
    try:
        while True:
            wake.clear()
            try:
                wait_seconds = await _sweep_once()
            except Exception as e:
                print(f"[sweeper] Error: {e}")
                wait_seconds = _SWEEP_FALLBACK_SECONDS
            try:
                await asyncio.wait_for(wake.wait(), timeout=wait_seconds)
            except TimeoutError:
                pass
    finally:
        episodic.register_session_wake(None)


async def _sweep_once() -> float:
    """One sweep pass: close due sessions, retry pending reflections, and
    return seconds until the next idle deadline."""
    from .agent_service import get_active_config
    from .db import async_session_factory
    from .memory.episodic import (
        close_retry_blocked,
        close_session,
        find_idle_sessions,
        scheduled_close_retry_at,
        session_idle_age_minutes,
    )
    from .models.session import Session

    now = datetime.now(UTC)

    # Snapshot tuples only — close attempts run on their OWN DB sessions so
    # a failing close never starves the rest of the pass.
    async with async_session_factory() as db:
        open_sessions = [
            (s.id, s.agent_id, s.contact_id, s.last_activity_at, s.close_retry_state)
            for s in await find_idle_sessions(db)
        ]
        configs: dict[str, object] = {}
        for _, aid, _, _, _ in open_sessions:
            if aid not in configs:
                configs[aid] = await get_active_config(db, aid)

    due: list[tuple[str, str, str]] = []
    next_deadline = _SWEEP_FALLBACK_SECONDS
    for sid, aid, cid, last_activity, retry_state in open_sessions:
        cfg = configs.get(aid)
        timeout_min = cfg.limits.session_idle_timeout_min if cfg is not None else 30
        last = last_activity
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        # A persisted close-retry deadline can fall due before the next
        # idle deadline — wake for it so backoff is honored, not rounded
        # up to the fallback sleep.
        retry_at = scheduled_close_retry_at(last, retry_state, now=now)
        if retry_at is not None:
            next_deadline = min(next_deadline, max(0.0, (retry_at - now).total_seconds()))
        remaining = timeout_min * 60 - (now - last).total_seconds()
        if remaining <= 0:
            due.append((sid, aid, cid))
        else:
            next_deadline = min(next_deadline, remaining)

    for sid, aid, cid in due:
        try:
            async with async_session_factory() as owned:
                sess = await owned.get(Session, sid)
                # Backoff/exhaustion gate — cheap skip; close_session
                # enforces the same policy for every entry point.
                if sess is None or close_retry_blocked(sess):
                    continue
                agent_config = await get_active_config(owned, aid)
                if agent_config is None:
                    continue
                # Re-check under a fresh read — activity may have landed
                # between the scan and this close attempt.
                if session_idle_age_minutes(sess) < agent_config.limits.session_idle_timeout_min:
                    continue
                await close_session(owned, agent_config, sess, cid)
        except Exception as exc:
            # Generic type only — provider bodies may carry private
            # content; the pass continues with the next candidate.
            print(f"[sweeper] Idle close failed for session {sid}: {type(exc).__name__}")
    if due:
        print("[sweeper] Idle session pass finished")

    await _retry_pending_reflections()
    return max(_SWEEP_MIN_SLEEP_SECONDS, next_deadline)


async def _retry_pending_reflections() -> None:
    """Retry closed sessions whose reflection was skipped while the agent
    was busy — an unclaimed evidence fingerprint is the pending marker, and
    reflect_session self-gates on claimed evidence, busy agents, and
    sessions with nothing to reflect on."""
    from sqlalchemy import select

    from .agent_service import get_active_config
    from .db import async_session_factory
    from .memory.episodic import TERMINAL_RUN_STATUSES, terminal_run_ids
    from .models.run import Run
    from .models.session import Session
    from .reflection import reflect_session

    cutoff = datetime.now(UTC) - timedelta(days=_REFLECTION_RETRY_LOOKBACK_DAYS)
    async with async_session_factory() as db:
        meta = [
            (s.id, s.agent_id, s.contact_id)
            for s in await db.scalars(
                select(Session)
                .where(
                    Session.closed.is_(True),
                    Session.last_activity_at >= cutoff,
                )
                .order_by(Session.last_activity_at.desc())
                .limit(_REFLECTION_RETRY_LIMIT)
            )
        ]

    busy_agents: set[str] = set()
    checked_agents: set[str] = set()
    for sid, aid, cid in meta:
        try:
            if aid in busy_agents:
                continue
            if aid not in checked_agents:
                async with async_session_factory() as db:
                    active = await db.scalar(
                        select(Run.id)
                        .where(
                            Run.agent_id == aid,
                            Run.trigger != "reflection",
                            Run.is_test.is_(False),
                            Run.status.not_in(TERMINAL_RUN_STATUSES),
                        )
                        .limit(1)
                    )
                checked_agents.add(aid)
                if active is not None:
                    busy_agents.add(aid)
                    continue
            async with async_session_factory() as owned:
                sess = await owned.get(Session, sid)
                agent_config = await get_active_config(owned, aid)
                if sess is None or agent_config is None:
                    continue
                await reflect_session(
                    owned, agent_config, sess, cid, await terminal_run_ids(owned, sess, cid)
                )
        except Exception as exc:
            print(f"[sweeper] Reflection retry failed for session {sid}: {type(exc).__name__}")


async def reconcile_pending_approvals(db) -> int:
    """Mark every still-pending ApprovalRequest interrupted at startup.

    The wait lives in an in-memory asyncio.Event (B42) — a restart orphans
    the row even when its Run row already carries a terminal status. Left
    pending, a stale card still renders approve/deny and the click writes
    a successful decision on a dead run.

    Also writes a ``tool_call`` row per stale approval so the run's timeline
    shows the parked call as interrupted instead of vanishing silently —
    tool_call messages persist only on terminal status, and a killed
    pending call never gets one. Returns the count marked.
    """
    import json
    import uuid

    from sqlalchemy import func, select, update

    from .models.approval import ApprovalRequest
    from .models.run import Message

    stale = (
        (await db.execute(select(ApprovalRequest).where(ApprovalRequest.status == "pending")))
        .scalars()
        .all()
    )
    if not stale:
        return 0

    next_seq: dict[str, int] = {}
    for approval in stale:
        if approval.run_id not in next_seq:
            next_seq[approval.run_id] = (
                await db.scalar(
                    select(func.coalesce(func.max(Message.seq), -1)).where(
                        Message.run_id == approval.run_id
                    )
                )
                or -1
            ) + 1
        db.add(
            Message(
                id=str(uuid.uuid4()),
                run_id=approval.run_id,
                role="tool_call",
                content=json.dumps(
                    {
                        "id": f"interrupted-{approval.id}",
                        "capability": approval.capability_name,
                        "args": json.loads(approval.args or "{}"),
                        "status": "interrupted",
                        "result": "Gateway restarted while awaiting approval",
                        "approval_id": approval.id,
                    }
                ),
                seq=next_seq[approval.run_id],
            )
        )
        next_seq[approval.run_id] += 1

    await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id.in_([a.id for a in stale]))
        .values(status="interrupted", decided_by="system_restart")
    )
    return len(stale)


async def reconcile_pending_elicitations(db) -> int:
    """Cancel questions whose process-local input waits were lost on restart."""
    import json

    from sqlalchemy import func, select

    from .models.elicitation import ElicitationRequest
    from .models.run import Message

    stale = (
        (await db.execute(select(ElicitationRequest).where(ElicitationRequest.status == "pending")))
        .scalars()
        .all()
    )
    for question in stale:
        last_seq = await db.scalar(
            select(func.max(Message.seq)).where(Message.run_id == question.run_id)
        )
        db.add(
            Message(
                run_id=question.run_id,
                role="tool_call",
                subagent_id=question.sub_agent_id,
                seq=(last_seq if last_seq is not None else -1) + 1,
                content=json.dumps(
                    {
                        "id": question.call_id or f"interrupted-{question.id}",
                        "capability": "agent_ask_user",
                        "args": {"question": question.question},
                        "status": "interrupted",
                        "result": "Gateway restarted while awaiting input",
                        "elicitation_id": question.id,
                    }
                ),
            )
        )
        question.status = "cancelled"
        question.responded_by = "system_restart"
        question.responded_at = datetime.now(UTC)
        await db.flush()
    return len(stale)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown."""
    global _sweeper_task

    # Set a global exception handler so unhandled exceptions in background
    # tasks (e.g. MCP client internals) don't crash the process
    loop = asyncio.get_event_loop()
    loop.set_exception_handler(
        lambda _loop, ctx: logging.getLogger("agentos.main").exception(
            f"Unhandled async exception: {ctx.get('exception', ctx.get('message', 'unknown'))}"
        )
    )

    register_builtin_capabilities()
    await init_db()
    # Seed default operator if none exists
    from .seed import (
        notify_builder_template_update,
        seed_default_agents,
        seed_operator_if_needed,
    )

    await seed_operator_if_needed()
    await seed_default_agents()
    await notify_builder_template_update()

    # Clean up runs stuck in "running" from a previous server crash.
    # Without this, the contact lock would block future runs for that contact.
    # Mark them as "interrupted" (not "failed") so the operator can see the
    # difference between a run that crashed and one that was killed by restart.
    from sqlalchemy import select, update

    from .db import async_session_factory, engine, retry_locked_transaction
    from .models.run import Run

    async with async_session_factory() as db:

        async def _reconcile_runs() -> None:
            # Find orphaned runs — pending/awaiting_approval rows are just as
            # dead as running ones: their in-memory execution context is gone,
            # so they would sit as zombie "running" rows forever.
            orphaned = await db.execute(
                select(Run.id, Run.agent_id, Run.session_id).where(
                    Run.status.in_(["pending", "running", "awaiting_approval"])
                )
            )
            # Pending approvals die with the process — their wait lives in an
            # in-memory asyncio.Event (B42), so every pending row is stale at
            # boot even if its run row already carries a terminal status.
            marked = await reconcile_pending_approvals(db)
            cancelled = await reconcile_pending_elicitations(db)
            if marked or cancelled:
                # Commit here — the run-reconcile below early-returns without
                # committing when no orphaned runs exist.
                await db.commit()
                logging.getLogger("agentos.main").info(
                    "[startup] Interrupted %d approval(s) and cancelled %d question(s)",
                    marked,
                    cancelled,
                )

            orphaned_rows = orphaned.all()
            if orphaned_rows:
                orphaned_ids = [row.id for row in orphaned_rows]

                # Mark them as interrupted
                await db.execute(
                    update(Run)
                    .where(Run.id.in_(orphaned_ids))
                    .values(
                        status="interrupted",
                        error="Gateway restarted — run was interrupted",
                    )
                )
                logging.getLogger("agentos.main").info(
                    "[startup] Marked %d interrupted run(s) from previous crash",
                    len(orphaned_ids),
                )

                # Notify the operator about interrupted runs
                from .notifications import create_notification

                for row in orphaned_rows:
                    await create_notification(
                        db,
                        notification_type="run_interrupted",
                        severity="warning",
                        title="Run interrupted",
                        message="A background run was interrupted by a gateway restart.",
                        action_path=f"/agents/{row.agent_id}/chat?session={row.session_id}",
                        entity_id=row.id,
                        entity_type="run",
                        agent_id=row.agent_id,
                    )
                await db.commit()

            # Room invocations admitted but never dispatched (or whose runs
            # died with the process) must not stay busy forever. Sync from the
            # authoritative Run row first so a completed room run is not
            # mislabeled interrupted just because the invocation row was never
            # updated after dispatch.
            from .rooms import reconcile_invocations

            reconciled = await reconcile_invocations(db)
            if reconciled:
                logging.getLogger("agentos.main").info(
                    "[startup] Reconciled %d room invocation(s)", reconciled
                )

            # Result deliveries claimed ("sending") but never settled died
            # with the process — the provider may or may not have accepted
            # the message, so they reconcile to "uncertain", never resent.
            from .models.schedule import ScheduleOccurrence

            stale = await db.execute(
                update(ScheduleOccurrence)
                .where(ScheduleOccurrence.delivery_status == "sending")
                .values(
                    delivery_status="uncertain",
                    delivery_error="delivery interrupted by gateway restart — outcome unknown",
                )
            )
            if stale.rowcount:
                logging.getLogger("agentos.main").info(
                    "[startup] Reconciled %d interrupted result deliver(ies)",
                    stale.rowcount,
                )
            await db.commit()

        await retry_locked_transaction(_reconcile_runs, db, "startup_reconcile_runs")

        from .models.skill_reflection import SkillReflection

        async def _reconcile_reflections() -> None:
            await db.execute(
                update(SkillReflection)
                .where(
                    SkillReflection.outcome == "running",
                    SkillReflection.run_id.in_(
                        select(Run.id).where(Run.status.in_(("interrupted", "failed", "stopped")))
                    ),
                )
                .values(outcome="failed", error="interrupted", completed_at=datetime.now(UTC))
            )
            await db.commit()

        await retry_locked_transaction(_reconcile_reflections, db, "startup_reconcile_reflections")

        # Retention — the inbox is append-only otherwise (B47).
        from .notifications import prune_notifications

        async def _prune_notifications() -> None:
            deleted = await prune_notifications(db)
            await db.commit()
            if deleted:
                logging.getLogger("agentos.main").info(
                    "[startup] Pruned %d notification(s) older than 30d", deleted
                )

        try:
            await retry_locked_transaction(_prune_notifications, db, "startup_prune_notifications")
        except Exception:
            logging.getLogger("agentos.main").debug(
                "[startup] notification prune failed", exc_info=True
            )

        # Index generations: a gateway kill mid-build leaves a committed
        # 'building' row that would 409 every future rebuild — reconcile to
        # 'failed' (same dead-context argument as interrupted runs).
        from .knowledge.indexing import reconcile_stale_builds

        stale = await reconcile_stale_builds(db)
        if stale:
            logging.getLogger("agentos.main").info(
                "[startup] Marked %d stale index generation(s) failed",
                stale,
            )

        # Terminal processes never survive a gateway restart — reconcile
        # persisted `running` rows to `interrupted`.
        from .terminal.registry import terminal_registry

        interrupted = await terminal_registry.reconcile_startup(db)
        if interrupted:
            logging.getLogger("agentos.main").info(
                "[startup] Marked %d terminal(s) interrupted from previous run",
                interrupted,
            )
        await db.commit()

    # Sync skills on disk into Skill/SkillRevision rows (W6): seeds built-ins,
    # migrates legacy imports out of skills/, indexes agent-local workspace dirs.
    from .skills.reconcile import reconcile_skills

    async with async_session_factory() as db:

        async def _reconcile_skills() -> None:
            await reconcile_skills(db)
            await db.commit()

        await retry_locked_transaction(_reconcile_skills, db, "startup_reconcile_skills")

    # Clean up expired auth sessions from previous runs
    from .auth import cleanup_expired_sessions

    deleted = await cleanup_expired_sessions(engine)
    if deleted > 0:
        print(f"[startup] Cleaned up {deleted} expired session(s)")

    # Start the periodic session sweeper (Trigger 2 — backstop for abandoned sessions)
    _sweeper_task = asyncio.create_task(_session_sweeper())

    # Start the heartbeat scheduler
    from . import scheduler as scheduler_service

    await scheduler_service.start_scheduler()

    # Connect to all enabled MCP servers.
    # Run in a background task so slow MCP connections (e.g. npx downloading
    # packages) don't block the API from starting. Each connection is fully
    # isolated — failures are logged and skipped, and the client runs each
    # connection in its own asyncio task so anyio cancel scope errors can
    # never crash the process.
    from .mcp import registry as mcp_registry

    # Load tool definitions from DB first (so tools are available even
    # if a server fails to connect), then auto-connect all enabled servers
    # in the background.
    try:
        await mcp_registry.load_tools_from_db()
    except Exception:
        logging.getLogger("agentos.main").exception("MCP load_tools_from_db failed")

    async def _connect_mcp():
        try:
            await mcp_registry.connect_all()
        except Exception:
            logging.getLogger("agentos.main").exception(
                "MCP connect_all failed — some servers may be unavailable"
            )

    mcp_task = asyncio.create_task(_connect_mcp())
    mcp_task.add_done_callback(
        lambda t: t.exception() if not t.cancelled() and t.exception() else None
    )

    # Load all enabled external channels (Telegram, Discord, etc.) in the
    # background — channel startup involves network calls (webhook deletion,
    # API polls) that should not block the API from becoming available.
    from .channels import load_all_channels
    from .channels.admission import (
        LEASE_SWEEP_SECONDS,
        adopt_orphaned_links,
        prune_tombstones,
        recover_interrupted,
        resume_accepted_lanes,
        resume_expired_lease_lanes,
    )

    async def _load_channels():
        try:
            # Recovery before ingress: stranded admissions reset/adopted so
            # the first drained lanes see a clean state machine.
            await recover_interrupted()
            await prune_tombstones()
            await adopt_orphaned_links()
            await load_all_channels()
            await resume_accepted_lanes()
        except Exception:
            logging.getLogger("agentos.main").exception(
                "Channel loading failed — some channels may be unavailable"
            )

    channel_task = asyncio.create_task(_load_channels())
    channel_task.add_done_callback(
        lambda t: t.exception() if not t.cancelled() and t.exception() else None
    )

    async def _admission_lease_maintenance():
        while True:
            await asyncio.sleep(LEASE_SWEEP_SECONDS)
            try:
                await resume_expired_lease_lanes()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.getLogger("agentos.main").exception(
                    "Channel admission lease maintenance failed"
                )

    admission_lease_task = asyncio.create_task(_admission_lease_maintenance())

    # W11 catalog worker — polls the auto-refresh toggle (60s tick), never
    # blocks on network. Schedules configured-provider discovery in the
    # background so the picker has local offerings without a live fetch.
    from .models.provider import Provider
    from .providers.catalog import start_catalog_worker, stop_catalog_worker
    from .providers.model_catalog import schedule_provider_refresh
    from .providers.service_types import SERVICE_PROVIDER_TYPES

    start_catalog_worker()

    async def _discover_providers() -> None:
        async with async_session_factory() as db:
            result = await db.execute(
                select(Provider.id).where(Provider.type.not_in(SERVICE_PROVIDER_TYPES))
            )
            for (pid,) in result.all():
                schedule_provider_refresh(pid)

    asyncio.create_task(_discover_providers())

    yield

    await stop_catalog_worker()

    # Shutdown: kill every background terminal process group and browser
    # session first — agents must not orphan processes on gateway exit.
    from .terminal.registry import terminal_registry

    await terminal_registry.shutdown_all()
    from .runtime_installer import _INSTALLER

    if _INSTALLER is not None:
        await _INSTALLER.shutdown()

    from .browser.registry import browser_registry

    await browser_registry.shutdown_all()

    # W7: desktop ownership is in-memory — release it and stop the native
    # helper so no held input or orphaned process survives gateway exit.
    from .desktop.registry import desktop_registry

    await desktop_registry.shutdown_all()

    # Shutdown: disconnect all MCP servers
    await mcp_registry.disconnect_all()

    # Shutdown: stop all channel polling tasks
    from .channels import stop_all_channels

    await stop_all_channels()

    # Shutdown: stop the scheduler
    await scheduler_service.stop_scheduler()

    # Shutdown: cancel admission lease maintenance and the session sweeper
    admission_lease_task.cancel()
    if _sweeper_task:
        _sweeper_task.cancel()


def _get_app_version() -> str:
    """Get the application version from package metadata."""
    try:
        from importlib.metadata import version

        return version("agentos")
    except Exception:
        return "unknown"


app = FastAPI(
    title="CaberOS",
    description="Local-first AI Agent Operating System",
    version=_get_app_version(),
    lifespan=lifespan,
)


@app.exception_handler(OperationalError)
async def handle_database_operational_error(_request: Request, error: OperationalError):
    if is_database_locked(error):
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "1", "X-Error-Code": "database_busy"},
            content={
                "detail": {
                    "code": "database_busy",
                    "message": "The database is busy. Nothing was saved; please retry.",
                }
            },
        )
    return JSONResponse(
        status_code=500,
        content={"detail": "A database operation failed."},
    )


# CORS — allow the Vite dev server (localhost:5173) to call the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://tauri.localhost",
        "tauri://localhost",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(auth_router)
app.include_router(providers.router)
app.include_router(agents.router)
app.include_router(agent_files.router)
app.include_router(deck_exports.router)
app.include_router(chat.router)
app.include_router(home.router)
app.include_router(approvals.router)
app.include_router(elicitation.router)
app.include_router(knowledge.router)
app.include_router(skills.router)
app.include_router(scheduler.router)
app.include_router(schedules.router)
app.include_router(mcp.router)
app.include_router(notifications.router)
app.include_router(channels.router)
app.include_router(observability.router)
app.include_router(settings.router)
app.include_router(data.router)
app.include_router(browser.router)
app.include_router(desktop.router)
app.include_router(dependencies.router)
app.include_router(fs.router)
app.include_router(speech.router)
app.include_router(rooms.router)


@app.exception_handler(SpeechError)
async def handle_speech_error(_request: Request, error: SpeechError):
    return JSONResponse(status_code=error.status_code, content={"detail": str(error)})


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/version")
async def get_version() -> dict[str, str]:
    """Return the application version.

    Used by the About page in web mode to display the runtime version
    without importing Tauri APIs.
    """
    return {"version": _get_app_version()}
