"""Contract tests: Python HelperAdapter against the REAL Rust helper binary.

Read-only surface only — permissions, app listing, observation, screenshot
shape, error mapping, death handling. No input injection: ``act`` against a
live desktop would move the operator's real cursor, so its contract is
covered by fixture-level tests instead.

Skipped off macOS or when no helper binary resolves.
"""

from __future__ import annotations

import asyncio

import pytest

from agentos.desktop.errors import DesktopError
from agentos.desktop.helper import HelperAdapter, find_helper_binary, platform_supported

pytestmark = [
    pytest.mark.skipif(not platform_supported(), reason="macOS only"),
    pytest.mark.skipif(find_helper_binary() is None, reason="no helper binary"),
]


@pytest.fixture
async def adapter():
    a = HelperAdapter()
    yield a
    await a.shutdown()


class TestHelperLifecycle:
    async def test_permissions_shape(self, adapter):
        perms = await adapter.permissions()
        assert set(perms) >= {"accessibility", "screen_recording"}
        assert all(v in ("granted", "denied", "unknown") for v in perms.values())

    async def test_unknown_method_surfaces_helper_error_not_hang(self, adapter):
        with pytest.raises(DesktopError):
            await adapter.call("definitely_not_a_method", timeout=5.0)

    async def test_concurrent_calls_both_resolve(self, adapter):
        first, second = await asyncio.gather(adapter.list_apps(), adapter.permissions())
        assert first and isinstance(second, dict)

    async def test_inflight_death_is_honest_then_self_heals(self, adapter):
        await adapter.list_apps()  # ensure spawned
        proc = adapter._proc
        assert proc is not None
        # a slow observe is in flight when the helper dies — it must surface
        # honestly, never hang
        inflight = asyncio.create_task(
            adapter.observe(app="Finder", window_id=None, max_depth=12, max_elements=500)
        )
        await asyncio.sleep(0)  # let the request hit the wire
        proc.kill()
        try:
            await inflight
            raised = None
        except DesktopError as e:
            raised = e.code
        assert raised in ("unavailable", "helper_error", "timeout")
        # the adapter self-heals: the next call spawns a fresh helper
        apps = await adapter.list_apps()
        assert apps


class TestRealDesktopReads:
    async def test_list_apps_parses_real_shape(self, adapter):
        apps = await adapter.list_apps()
        assert len(apps) > 3  # a live macOS session always has dozens
        finder = next((a for a in apps if a.bundle_id == "com.apple.finder"), None)
        assert finder is not None, "Finder is always running on macOS"
        assert finder.pid > 0
        for a in apps:
            assert isinstance(a.name, str) and isinstance(a.pid, int)
            for w in a.windows:
                assert isinstance(w.window_id, int)
                assert isinstance(w.title, str)
                assert isinstance(w.on_screen, bool)

    async def test_observe_real_window_contract(self, adapter):
        # Target-deterministic: any genuinely on-screen window. App-name
        # resolution of "Finder" is environment-dependent — a windowless
        # Finder has no AX main window to match, which is honest behavior,
        # not a contract violation.
        apps = await adapter.list_apps()
        candidates = [(a, w) for a in apps for w in a.windows if w.on_screen and w.title][:6]
        assert candidates, "no on-screen titled window in this session"
        # Real desktops hold genuinely unobservable windows (transient or
        # mismatched AX state) — the contract is that real windows parse
        # through the full pipeline, so any clean window proves it.
        obs = None
        errors = []
        for _app, win in candidates:
            try:
                obs = await adapter.observe(
                    app=None, window_id=win.window_id, max_depth=8, max_elements=500
                )
                break
            except DesktopError as e:
                errors.append(f"{win.title[:30]}: {e}")
        assert obs is not None, f"no candidate window observed cleanly: {errors}"
        assert obs.app_name
        assert obs.app_pid > 0
        assert isinstance(obs.truncated, bool)
        assert obs.text  # flat tree text is non-empty even for a bare desktop
        for el in obs.elements[:20]:
            assert isinstance(el.path, tuple)
            assert isinstance(el.role, str) and el.role.startswith("AX")
            assert isinstance(el.actions, list)
            assert all(isinstance(v, (int, float)) for v in (el.x, el.y, el.width, el.height))

    async def test_observe_unknown_app_errors_honestly(self, adapter):
        with pytest.raises(DesktopError):
            await adapter.observe(
                app="No Such App XYZ123", window_id=None, max_depth=4, max_elements=50
            )

    async def test_screenshot_shape_and_bounds(self, adapter):
        apps = await adapter.list_apps()
        # pick a genuinely on-screen window anywhere in the session; fall
        # back to a full-screen capture — offscreen windows legitimately
        # refuse capture and that honesty is not what this test measures
        window_id = next(
            (w.window_id for a in apps for w in a.windows if w.on_screen),
            None,
        )
        shot = await adapter.screenshot(window_id=window_id)
        assert shot.png[:8] == b"\x89PNG\r\n\x1a\n"  # real PNG magic bytes
        # Full-screen capture is the deterministic Screen-Recording proof —
        # per-window captures can legitimately fail on transient windows.
        full = await adapter.screenshot(window_id=None)
        assert full.png[:8] == b"\x89PNG\r\n\x1a\n"
        assert full.width > 0 and full.height > 0
        assert shot.width > 0 and shot.height > 0
        assert set(shot.bounds) >= {"x", "y", "width", "height"}


class TestInputInterruption:
    async def test_release_input_interrupts_inflight_work(self, adapter, monkeypatch):
        """Stop semantics at the protocol level: release_input is answered
        while long-running input is still executing — never queued behind it —
        and the in-flight request aborts instead of running to completion.

        Uses the helper's test-only slow-input hook (no real input is ever
        posted); production input loops share the same interruption machinery.
        """
        import time

        monkeypatch.setenv("CABEROS_HELPER_TEST_HOOKS", "1")
        # Spawn + initialize BEFORE the race: first execution of a signed
        # binary can take seconds (Gatekeeper verification), and the pipe —
        # not the clock — defines submission order. A request whose write
        # lands after release_input is legitimately post-release input.
        await adapter.permissions()
        slow = asyncio.create_task(adapter.call("_test_slow_input", {"ms": 4000}, timeout=10.0))
        await asyncio.sleep(0.4)  # let the request reach the worker
        start = time.monotonic()
        await adapter.release_held_input()
        elapsed = time.monotonic() - start
        assert elapsed < 1.5, f"release queued behind in-flight input ({elapsed:.2f}s)"
        with pytest.raises(DesktopError) as err:
            await slow
        assert err.value.code == "cancelled"

    async def test_stale_queued_work_never_executes(self, adapter, monkeypatch):
        """Requests read BEFORE a release must not execute after it — even
        when they were still queued behind in-flight input. activate/launch/
        observe are mutations or wasted work for a dead owner; the worker
        must reject stale-stamped items with 'cancelled' before dispatch.
        """
        monkeypatch.setenv("CABEROS_HELPER_TEST_HOOKS", "1")
        await adapter.permissions()
        slow = asyncio.create_task(adapter.call("_test_slow_input", {"ms": 2000}, timeout=10.0))
        await asyncio.sleep(0.4)
        # Queue behind the in-flight input: a harmless read and more input.
        queued_read = asyncio.create_task(adapter.call("permissions", timeout=10.0))
        queued_input = asyncio.create_task(
            adapter.call("_test_slow_input", {"ms": 1000}, timeout=10.0)
        )
        await asyncio.sleep(0.2)  # both writes land on the pipe before release
        await adapter.release_held_input()
        for task in (queued_read, queued_input):
            with pytest.raises(DesktopError) as err:
                await task
            assert err.value.code == "cancelled", f"stale queued work executed: {err.value.code}"
        with pytest.raises(DesktopError):
            await slow

    async def test_post_release_work_executes_normally(self, adapter, monkeypatch):
        """The generation reset must not poison later work: requests written
        AFTER release_input are new-generation and execute normally."""
        monkeypatch.setenv("CABEROS_HELPER_TEST_HOOKS", "1")
        await adapter.permissions()
        slow = asyncio.create_task(adapter.call("_test_slow_input", {"ms": 2000}, timeout=10.0))
        await asyncio.sleep(0.4)
        await adapter.release_held_input()
        with pytest.raises(DesktopError):
            await slow
        result = await adapter.call("_test_slow_input", {"ms": 100}, timeout=10.0)
        assert result.get("ok") is True

    async def test_eof_exits_promptly_with_inflight_input(self, adapter, monkeypatch):
        """Parent disconnect: closing stdin while input is in flight must
        terminate the helper promptly — invalidating input and releasing
        held state rather than abandoning a stuck button."""
        import time

        monkeypatch.setenv("CABEROS_HELPER_TEST_HOOKS", "1")
        await adapter.permissions()
        slow = asyncio.create_task(adapter.call("_test_slow_input", {"ms": 8000}, timeout=30.0))
        await asyncio.sleep(0.4)
        proc = adapter._proc
        assert proc is not None and proc.stdin is not None
        proc.stdin.close()
        start = time.monotonic()
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        elapsed = time.monotonic() - start
        assert elapsed < 4.0, f"helper outlived its parent by {elapsed:.2f}s"
        slow.cancel()
