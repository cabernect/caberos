"""HelperAdapter — drives the native ``caberos-desktop-helper`` binary.

The helper is a small Rust process speaking JSON-RPC 2.0 over stdio
(one JSON object per line). It is spawned lazily on first use, killed with
its process group on shutdown, and its death surfaces as ``unavailable``
rather than a hang. Resolution order:

1. ``CABEROS_DESKTOP_HELPER_PATH`` env var (packaged apps inject this,
   mirroring ``CABEROS_MXC_EXE_PATH``)
2. the signed copy installed by ``scripts/build-desktop-helper.sh``
3. ``caberos-desktop-helper`` on PATH
4. the Tauri build output next to this checkout (last resort — unsigned
   rebuilds poison macOS TCC state for that path; see the build script)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .adapter import (
    DesktopApp,
    DesktopElement,
    DesktopObservation,
    DesktopScreenshot,
    DesktopWindow,
    LaunchOutcome,
)
from .errors import (
    HELPER_ERROR,
    TIMEOUT,
    UNAVAILABLE,
    DesktopError,
)

log = logging.getLogger("agentos.desktop.helper")

_REQUEST_TIMEOUT_S = 30.0
# Screenshot responses are single JSON lines carrying base64 PNGs — far
# beyond asyncio's default 64 KiB stream limit.
_STREAM_LIMIT = 64 * 1024 * 1024


def _candidate_paths() -> list[Path]:
    candidates: list[Path] = []
    env = os.environ.get("CABEROS_DESKTOP_HELPER_PATH")
    if env:
        candidates.append(Path(env))
    # Managed dev install: signed with a stable identity so macOS TCC
    # grants survive rebuilds, installed under the binary's own cdhash —
    # overwriting one path in place poisons it permanently (see the build
    # script), so the unversioned legacy name is deliberately never used.
    # Newest mtime wins when several builds coexist.
    install_dir = Path.home() / "Library" / "Application Support" / "CaberOS" / "bin"
    try:
        versioned = sorted(
            install_dir.glob("caberos-desktop-helper-*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        versioned = []
    candidates.extend(versioned)
    on_path = shutil.which("caberos-desktop-helper")
    if on_path:
        candidates.append(Path(on_path))
    # Dev convenience: the helper builds from its own standalone crate
    # (separate from the Tauri app crate — multiple bin targets there made
    # tauri build swap the app binary for the helper).
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "frontend" / "desktop-helper").is_dir():
            for profile in ("release", "debug"):
                candidates.append(
                    parent
                    / "frontend"
                    / "desktop-helper"
                    / "target"
                    / profile
                    / "caberos-desktop-helper"
                )
            break
    return candidates


def find_helper_binary() -> Path | None:
    for candidate in _candidate_paths():
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def platform_supported() -> bool:
    return sys.platform == "darwin"


class HelperAdapter:
    """JSON-RPC client + DesktopAdapter implementation over the helper."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._start_lock = asyncio.Lock()
        self._dead = False

    # -- process lifecycle ---------------------------------------------------

    async def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        async with self._start_lock:
            if self._proc is not None and self._proc.returncode is None:
                return
            if not platform_supported():
                raise DesktopError(
                    UNAVAILABLE,
                    "computer use is only supported on macOS in this release",
                )
            binary = find_helper_binary()
            if binary is None:
                raise DesktopError(
                    UNAVAILABLE,
                    "desktop helper not installed — computer use requires the "
                    "CaberOS desktop app (or CABEROS_DESKTOP_HELPER_PATH)",
                )
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    str(binary),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    limit=_STREAM_LIMIT,
                )
            except OSError as e:
                raise DesktopError(UNAVAILABLE, f"could not start desktop helper: {e}") from e
            self._dead = False
            self._reader_task = asyncio.create_task(self._read_loop())
            try:
                result = await self.call("initialize", {"protocol": 2}, timeout=10.0)
                if not isinstance(result, dict) or result.get("protocol") != 2:
                    raise DesktopError(
                        UNAVAILABLE,
                        "desktop helper protocol mismatch — rebuild caberos-desktop-helper "
                        "and restart the backend",
                    )
            except BaseException:
                await self._kill()
                raise

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.warning("desktop helper sent non-JSON line: %r", line[:200])
                    continue
                if isinstance(msg, dict) and "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            code = (
                                err.get("code", HELPER_ERROR)
                                if isinstance(err, dict)
                                else HELPER_ERROR
                            )
                            message = (
                                err.get("message", "helper error")
                                if isinstance(err, dict)
                                else str(err)
                            )
                            fut.set_exception(DesktopError(code, message))
                        else:
                            fut.set_result(msg.get("result"))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("desktop helper read loop failed")
        finally:
            self._dead = True
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(DesktopError(UNAVAILABLE, "desktop helper exited"))
            self._pending.clear()

    async def _kill(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        except ProcessLookupError:
            pass
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None

    async def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> Any:
        await self._ensure_started()
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise DesktopError(UNAVAILABLE, "desktop helper is not running")
        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            proc.stdin.write((json.dumps(payload) + "\n").encode())
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            self._pending.pop(req_id, None)
            raise DesktopError(UNAVAILABLE, "desktop helper pipe closed") from e
        try:
            return await asyncio.wait_for(fut, timeout=timeout or _REQUEST_TIMEOUT_S)
        except TimeoutError as e:
            self._pending.pop(req_id, None)
            raise DesktopError(TIMEOUT, f"desktop helper timed out on {method}") from e

    # -- DesktopAdapter -------------------------------------------------------

    async def permissions(self) -> dict[str, str]:
        result = await self.call("permissions")
        return result if isinstance(result, dict) else {}

    async def list_apps(self) -> list[DesktopApp]:
        result = await self.call("list_apps")
        apps = []
        for raw in result.get("apps", []) if isinstance(result, dict) else []:
            apps.append(
                DesktopApp(
                    pid=raw.get("pid", 0),
                    name=raw.get("name", ""),
                    bundle_id=raw.get("bundle_id"),
                    active=bool(raw.get("active")),
                    windows=[
                        DesktopWindow(
                            window_id=w.get("window_id", 0),
                            title=w.get("title", ""),
                            x=w.get("x", 0.0),
                            y=w.get("y", 0.0),
                            width=w.get("width", 0.0),
                            height=w.get("height", 0.0),
                            on_screen=bool(w.get("on_screen", True)),
                        )
                        for w in raw.get("windows", [])
                    ],
                )
            )
        return apps

    async def activate(self, app: str) -> DesktopApp:
        await self.call("activate", {"app": app})
        needle = app.lower()
        matches = [a for a in await self.list_apps() if needle in a.name.lower()]
        if not matches:
            raise DesktopError(HELPER_ERROR, f"activated but cannot find {app!r}")
        # Helper-process windows name themselves after the host app
        # ("AutoFill (Dia)") — exact matches must outrank substring hits.
        matches.sort(
            key=lambda a: (a.name.lower() != needle, not a.name.lower().startswith(needle))
        )
        return matches[0]

    async def launch(self, app: str) -> LaunchOutcome:
        result = await self.call("launch", {"app": app}, timeout=15.0)
        if not isinstance(result, dict):
            raise DesktopError(HELPER_ERROR, "malformed launch response")
        launched = result.get("launched", app)
        if result.get("verified") is False:
            # open(1) accepted the launch but ownership was released before
            # the process appeared. Activating now would be a fresh desktop
            # mutation for dead ownership — written after release_input it
            # carries the NEW generation, so the helper's interruption
            # machinery cannot stop it. Only never sending it can.
            return LaunchOutcome(
                name=launched,
                app=None,
                verified=False,
                detail=(
                    result.get("detail")
                    or "launch accepted but unverified"
                    " — ownership released before the process appeared"
                ),
            )
        # Resolve full app details now that the process exists.
        resolved = await self.activate(launched)
        return LaunchOutcome(name=resolved.name, app=resolved, verified=True)

    async def observe(
        self,
        *,
        app: str | None,
        window_id: int | None,
        max_depth: int,
        max_elements: int,
    ) -> DesktopObservation:
        params: dict[str, Any] = {
            "max_depth": max_depth,
            "max_elements": max_elements,
        }
        if app is not None:
            params["app"] = app
        if window_id is not None:
            params["window_id"] = window_id
        result = await self.call("observe", params, timeout=60.0)
        if not isinstance(result, dict):
            raise DesktopError(HELPER_ERROR, "malformed observe response")
        win = result.get("window", {})
        elements = [
            DesktopElement(
                path=tuple(el.get("path", [])),
                role=el.get("role", ""),
                title=el.get("title", ""),
                value=el.get("value", ""),
                x=el.get("x", 0.0),
                y=el.get("y", 0.0),
                width=el.get("width", 0.0),
                height=el.get("height", 0.0),
                actions=list(el.get("actions", [])),
            )
            for el in result.get("elements", [])
        ]
        return DesktopObservation(
            app_pid=result.get("app_pid", 0),
            app_name=result.get("app_name", ""),
            bundle_id=result.get("bundle_id"),
            window_id=win.get("window_id", window_id or 0),
            window_title=win.get("title", ""),
            elements=elements,
            truncated=bool(result.get("truncated")),
            text=result.get("text", ""),
            window_frame=DesktopWindow(
                window_id=win.get("window_id", 0),
                title=win.get("title", ""),
                x=win.get("x", 0),
                y=win.get("y", 0),
                width=win.get("width", 0),
                height=win.get("height", 0),
            ),
        )

    async def screenshot(self, *, window_id: int | None) -> DesktopScreenshot:
        import base64

        params = {"window_id": window_id} if window_id is not None else {}
        result = await self.call("screenshot", params, timeout=60.0)
        if not isinstance(result, dict) or "png_base64" not in result:
            raise DesktopError(HELPER_ERROR, "malformed screenshot response")
        png = base64.b64decode(result["png_base64"])
        bounds = result.get("bounds")
        if not isinstance(bounds, dict) or any(
            k not in bounds for k in ("x", "y", "width", "height")
        ):
            raise DesktopError(HELPER_ERROR, "screenshot geometry missing — rebuild desktop helper")
        return DesktopScreenshot(
            png, int(result.get("width", 0)), int(result.get("height", 0)), bounds
        )

    async def act(
        self,
        *,
        element_path: tuple[int, ...] | None,
        fingerprint: dict[str, Any] | None,
        x: float | None,
        y: float | None,
        window_id: int | None,
        action: dict[str, Any],
        expected_window: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"action": action}
        if element_path is not None:
            params["element"] = {
                "path": list(element_path),
                "fingerprint": fingerprint or {},
            }
        if x is not None:
            params["x"] = x
        if y is not None:
            params["y"] = y
        if window_id is not None:
            params["window_id"] = window_id
        if expected_window is not None:
            params["expected_window"] = expected_window
        result = await self.call("act", params)
        return result if isinstance(result, dict) else {"ok": True}

    async def release_held_input(self) -> None:
        try:
            await self.call("release_input", timeout=5.0)
        except DesktopError:
            pass

    async def shutdown(self) -> None:
        try:
            if self._proc is not None and self._proc.returncode is None:
                await self.call("shutdown", timeout=3.0)
        except DesktopError:
            pass
        await self._kill()
