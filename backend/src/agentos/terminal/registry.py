"""TerminalRegistry — owns background terminal processes for the gateway.

Design (v0.2 workstream 01):
- Every terminal runs in its own process group (start_new_session) so
  killpg() terminates the whole tree, including grandchildren.
- stdout/stderr are spooled to bounded files under data/terminals/ — never
  held in memory wholesale and never auto-injected into model context.
- read_terminal returns incremental output via a byte cursor; callers keep
  the cursor and pass it back for the next read.
- Ownership is scoped to (agent_id, session_id, run_id) — another run cannot
  read or close a terminal it did not start.
- On gateway startup, known external resources are reconciled. An interrupted
  local record does not prove that all descendants stopped.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..capabilities.tools.terminal import open_mode_shell
from ..config import settings
from ..models.terminal import TerminalSession
from ..sandbox import get_backend
from ..sandbox.base import SandboxBackend, SandboxLaunch, kill_process_group
from ..sandbox.process import OUTPUT_CAP_BYTES, drain_output
from ..terminal_environment import open_terminal_environment, prepare_terminal_runtimes
from .resolution import resolve_terminal_backend
from .transport import LOCAL_TRANSPORT, SpawnedProcess, TerminalTransport

# Output spool cap per stream — beyond this we keep draining (so the child
# never blocks on a full pipe) but stop persisting, and flag truncation.
SPOOL_CAP_BYTES = OUTPUT_CAP_BYTES
# How often the long-poll checks for new output.
POLL_INTERVAL_SECONDS = 0.1


@dataclass
class _ManagedTerminal:
    """In-memory handle for a live (or recently finished) process."""

    id: str
    agent_id: str
    session_id: str | None
    run_id: str
    proc: SpawnedProcess
    pgid: int | None
    stdout_path: Path
    stderr_path: Path
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    truncated: bool = False
    status: str = "running"
    exit_code: int | None = None
    pump_tasks: list[asyncio.Task] = field(default_factory=list)
    monitor_task: asyncio.Task | None = None
    backend: SandboxBackend | None = None
    launch: SandboxLaunch | None = None
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _terminals_dir() -> Path:
    d = settings.db_path.parent / "terminals"
    d.mkdir(parents=True, exist_ok=True)
    return d


class TerminalRegistry:
    """Process-wide registry — one per gateway."""

    def __init__(self) -> None:
        self._terminals: dict[str, _ManagedTerminal] = {}

    async def start(
        self,
        db: AsyncSession,
        *,
        command: str,
        workspace_path: str,
        sandbox_mode: str,
        agent_id: str,
        session_id: str | None,
        run_id: str,
        call_id: str | None = None,
        sub_agent_id: str | None = None,
        db_lock: asyncio.Lock | None = None,
        transport: TerminalTransport = LOCAL_TRANSPORT,
    ) -> dict[str, Any]:
        """Spawn a background process and return its terminal handle."""
        terminal_id = uuid.uuid4().hex
        tdir = _terminals_dir()
        stdout_path = tdir / f"{terminal_id}.stdout"
        stderr_path = tdir / f"{terminal_id}.stderr"
        stdout_path.touch()
        stderr_path.touch()

        backend = None
        launch = None
        binding_revision = None
        await prepare_terminal_runtimes()
        if sandbox_mode == "open":
            argv = open_mode_shell(command)
            env = open_terminal_environment()
        else:
            backend, binding_revision = await resolve_terminal_backend(db, native=get_backend)
            launch = backend.plan_launch(workspace_path, command, allow_network=True)
            argv, env = launch.argv, launch.env

        row = TerminalSession(
            id=terminal_id,
            agent_id=agent_id,
            session_id=session_id,
            run_id=run_id,
            call_id=call_id,
            sub_agent_id=sub_agent_id,
            workspace_path=workspace_path,
            backend_kind=backend.kind if backend is not None else "open",
            resource_id=launch.resource_id if launch is not None else None,
            binding_revision=binding_revision,
            status="starting",
            command=command[:2048],
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
        )
        # The shared write lock commits on clean exit. Persist the resource
        # identity before any external create request can reach the daemon.
        await self._save_start(db, row, db_lock)

        # Host-side cwd matters for seatbelt; bwrap overrides with --chdir.
        # Remote transports interpret argv/env/cwd on their own substrate —
        # the local spawn flags live inside LocalTransport, not here.
        try:
            if backend is not None and launch is not None:
                await backend.activate_launch(launch)
            proc = await transport.spawn(argv, env=env, cwd=workspace_path)
        except BaseException:
            if backend is not None and launch is not None:
                await backend.cleanup_launch(launch, None)
            # A disconnected create call may still have reached the daemon.
            row.status = "orphaned" if launch is not None and launch.resource_id else "failed"
            await asyncio.shield(self._save_start(db, row, db_lock))
            raise
        try:
            # Windows has no process groups; the pid stands in and
            # kill_process_group walks the tree with taskkill instead.
            pgid = proc.pid if sys.platform == "win32" else os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError):
            pgid = proc.pid

        t = _ManagedTerminal(
            id=terminal_id,
            agent_id=agent_id,
            session_id=session_id,
            run_id=run_id,
            proc=proc,
            pgid=pgid,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            backend=backend,
            launch=launch,
        )
        t.pump_tasks = [
            asyncio.create_task(self._pump(t, proc.stdout, stdout_path, "stdout")),
            asyncio.create_task(self._pump(t, proc.stderr, stderr_path, "stderr")),
        ]
        self._terminals[terminal_id] = t

        row.process_group_id = pgid
        row.status = "running"
        try:
            await self._save_start(db, row, db_lock)
        except BaseException:
            await self._stop(t)
            raise
        # A fast command must not finalize before its durable row exists.
        t.monitor_task = asyncio.create_task(self._monitor(t))

        return {"terminal_id": terminal_id, "status": "running", "pid": proc.pid}

    async def read(
        self,
        terminal_id: str,
        *,
        agent_id: str,
        session_id: str | None,
        run_id: str,
        offset: int = 0,
        max_chars: int = 8192,
        wait_ms: int = 0,
    ) -> dict[str, Any]:
        """Incremental read: returns stdout bytes since `offset` + stderr tail.

        With wait_ms>0, long-polls until output grows or the process exits.
        """
        t = self._get_owned(terminal_id, agent_id, session_id, run_id)
        deadline = time.monotonic() + wait_ms / 1000

        while True:
            stdout_size = t.stdout_path.stat().st_size if t.stdout_path.exists() else 0
            if stdout_size > offset or t.status != "running" or time.monotonic() >= deadline:
                break
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

        chunk, next_offset = self._read_spool(t.stdout_path, offset, max_chars)
        stderr_tail, _ = self._tail(t.stderr_path, 4096)
        return {
            "terminal_id": terminal_id,
            "status": t.status,
            "exit_code": t.exit_code,
            "stdout": chunk,
            "stderr": stderr_tail,
            "next_offset": next_offset,
            "stdout_bytes": t.stdout_bytes,
            "truncated": t.truncated,
        }

    async def close(
        self,
        terminal_id: str,
        *,
        agent_id: str,
        session_id: str | None,
        run_id: str,
    ) -> dict[str, Any]:
        """Terminate the process group if running; idempotent."""
        t = self._get_owned(terminal_id, agent_id, session_id, run_id)
        if t.status in {"running", "closing", "orphaned"}:
            await self._stop(t)
        # Always return whatever output remains unread — bounded tail.
        stdout, _ = self._tail(t.stdout_path, 8192)
        stderr, _ = self._tail(t.stderr_path, 4096)
        return {
            "terminal_id": terminal_id,
            "status": t.status,
            "exit_code": t.exit_code,
            "stdout_tail": stdout,
            "stderr_tail": stderr,
            "truncated": t.truncated,
            "error": "Termination could not be confirmed; cleanup must be retried."
            if t.status == "orphaned"
            else None,
        }

    async def active_for_run(self, run_id: str) -> list[str]:
        """Terminal IDs still running for a run — used by the run-end guard."""
        return [
            tid
            for tid, t in self._terminals.items()
            if t.run_id == run_id and t.status in {"running", "closing", "orphaned"}
        ]

    async def close_for_run(self, run_id: str) -> int:
        """Terminate every terminal a run owns — used when the run is
        cancelled so it never orphans process groups."""
        closed = 0
        for t in list(self._terminals.values()):
            if t.run_id == run_id and t.status in {"running", "closing", "orphaned"}:
                closed += int(await self._stop(t))
        return closed

    async def reconcile_startup(self, db: AsyncSession) -> int:
        """Reconcile known external resources; interrupted does not prove termination."""
        from ..sandbox.docker import DockerBackend

        resources = (
            await db.scalars(
                select(TerminalSession).where(
                    TerminalSession.backend_kind == "docker",
                    TerminalSession.status.in_(["starting", "running", "orphaned"]),
                )
            )
        ).all()
        for row in resources:
            confirmed = await DockerBackend().cleanup_launch(
                SandboxLaunch(argv=[], env=None, resource_id=row.resource_id), None
            )
            row.status = "interrupted" if confirmed else "orphaned"
            row.completed_at = datetime.now(UTC)
        await db.flush()
        result = await db.execute(
            update(TerminalSession)
            .where(TerminalSession.status.in_(["starting", "running"]))
            .values(status="interrupted", completed_at=datetime.now(UTC))
        )
        return len(resources) + (result.rowcount or 0)

    async def shutdown_all(self) -> None:
        """Kill every running process group — called on gateway shutdown."""
        for t in self._terminals.values():
            if t.status in {"running", "closing", "orphaned"}:
                await self._stop(t)

    # --- internals -------------------------------------------------------

    @staticmethod
    async def _save_start(db: AsyncSession, row: TerminalSession, db_lock: Any) -> None:
        if db_lock is not None:
            async with db_lock:
                db.add(row)
                await db.flush()
        else:
            from ..db import retry_locked_transaction

            async def _persist_start() -> None:
                # Re-add inside the op — a lock rollback expunges the
                # pending row; the client-side uuid keeps the id stable.
                db.add(row)
                await db.commit()

            await retry_locked_transaction(_persist_start, db, "save terminal start")

    async def _stop(self, t: _ManagedTerminal) -> bool:
        async with t.stop_lock:
            if t.status in {"closed", "completed", "failed"}:
                return True
            t.status = "closing"
            try:
                confirmed = await self._cleanup(t)
            except BaseException:
                t.status = "orphaned"
                await asyncio.shield(self._persist(t))
                raise
            t.status = "closed" if confirmed else "orphaned"
            t.exit_code = t.proc.returncode
            await self._finalize(t)
            await self._persist(t)
            return confirmed

    @staticmethod
    async def _cleanup(t: _ManagedTerminal) -> bool:
        try:
            if t.backend is not None and t.launch is not None:
                return await t.backend.cleanup_launch(t.launch, t.proc)
            await kill_process_group(t.proc)
            return t.proc.returncode is not None
        except Exception:
            return False

    def _get_owned(
        self, terminal_id: str, agent_id: str, session_id: str | None, run_id: str
    ) -> _ManagedTerminal:
        t = self._terminals.get(terminal_id)
        if t is None or t.agent_id != agent_id or t.session_id != session_id or t.run_id != run_id:
            raise ValueError("terminal not found")
        return t

    async def _pump(
        self, t: _ManagedTerminal, stream: asyncio.StreamReader | None, path: Path, which: str
    ) -> None:
        """Drain the pipe to the spool file; keep draining past the cap so
        the child never blocks, but stop persisting."""

        def progress(count: int, truncated: bool) -> None:
            if which == "stdout":
                t.stdout_bytes += count
            else:
                t.stderr_bytes += count
            t.truncated = t.truncated or truncated

        try:
            with open(path, "ab") as f:

                def write(chunk: bytes) -> None:
                    if f.write(chunk) != len(chunk):
                        raise OSError("Terminal output could not be fully retained.")
                    f.flush()

                await drain_output(stream, write, limit=SPOOL_CAP_BYTES, progress=progress)
        except (OSError, ValueError):
            t.truncated = True
            await drain_output(stream, None, limit=0, progress=progress)

    async def _monitor(self, t: _ManagedTerminal) -> None:
        try:
            code = await t.proc.wait()
            async with t.stop_lock:
                if t.status != "running":
                    return
                t.exit_code = code
                confirmed = await self._cleanup(t)
                t.status = ("completed" if code == 0 else "failed") if confirmed else "orphaned"
                await self._finalize(t)
                await self._persist(t)
        except asyncio.CancelledError:
            pass
        except Exception:
            if t.status == "running":
                await self._stop(t)

    async def _finalize(self, t: _ManagedTerminal) -> None:
        """Allow buffered output to drain, but do not wait forever on inherited pipes."""
        if not t.pump_tasks:
            return
        _, pending = await asyncio.wait(t.pump_tasks, timeout=1.0)
        if pending:
            t.truncated = True
        for task in pending:
            task.cancel()
        await asyncio.gather(*t.pump_tasks, return_exceptions=True)

    @staticmethod
    async def _persist(t: _ManagedTerminal) -> None:
        """Best-effort persist on a fresh session — the request-scoped
        session that created the terminal is long gone by this point."""
        try:
            from ..db import async_session_factory, retry_locked_transaction

            async with async_session_factory() as db:

                async def _persist() -> None:
                    # All values come from the in-memory terminal handle —
                    # re-executing the conditional UPDATE is idempotent.
                    await db.execute(
                        update(TerminalSession)
                        .where(TerminalSession.id == t.id)
                        .values(
                            status=t.status,
                            exit_code=t.exit_code,
                            stdout_bytes=t.stdout_bytes,
                            stderr_bytes=t.stderr_bytes,
                            truncated=t.truncated,
                            completed_at=datetime.now(UTC),
                        )
                    )
                    await db.commit()

                await retry_locked_transaction(_persist, db, "persist terminal state")
        except Exception:
            # Persistence is observability, not correctness — never crash the
            # monitor task on a DB hiccup.
            import logging

            logging.getLogger(__name__).warning("terminal %s: failed to persist final state", t.id)

    @staticmethod
    def _read_spool(path: Path, offset: int, max_chars: int) -> tuple[str, int]:
        if not path.exists():
            return "", offset
        size = path.stat().st_size
        if offset >= size:
            return "", offset
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read(max_chars)
        return data.decode("utf-8", errors="replace"), offset + len(data)

    @staticmethod
    def _tail(path: Path, max_chars: int) -> tuple[str, int]:
        if not path.exists():
            return "", 0
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - max_chars))
            data = f.read(max_chars)
        return data.decode("utf-8", errors="replace"), size


# Process-wide singleton — like approval_registry.
terminal_registry = TerminalRegistry()
