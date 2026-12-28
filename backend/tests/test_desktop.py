"""W7 computer-use tests — registry ownership, observations, protected
surfaces, tool validation and mediation gates. All run against
FixtureAdapter: no real desktop or helper process required."""

import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from agentos.capabilities.builtin import register_builtin_capabilities
from agentos.capabilities.registry import registry
from agentos.capabilities.tools import computer as computer_tools
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.desktop.adapter import DesktopElement, DesktopWindow
from agentos.desktop.errors import (
    OWNERSHIP_CONFLICT,
    PERMISSION_DENIED,
    PROTECTED_TARGET,
    STALE_REFERENCE,
    UNAVAILABLE,
    DesktopError,
)
from agentos.desktop.fixture import FixtureAdapter
from agentos.desktop.registry import DesktopRegistry
from agentos.models.audit import AuditRecord
from agentos.syscall.mediator import SyscallHandler
from agentos.syscall.protocol import ToolCall


@pytest.fixture(autouse=True)
def _setup_caps():
    registry._caps.clear()
    register_builtin_capabilities()
    yield
    registry._caps.clear()


def _window(window_id: int = 1, x: float = 0, y: float = 0) -> DesktopWindow:
    return DesktopWindow(window_id=window_id, title="Doc", x=x, y=y, width=800, height=600)


def _element(path: tuple[int, ...], role: str = "AXButton", title: str = "OK") -> DesktopElement:
    return DesktopElement(
        path=path,
        role=role,
        title=title,
        x=10.0,
        y=20.0,
        width=80,
        height=30,
        actions=["AXPress"],
    )


def _desktop() -> tuple[DesktopRegistry, FixtureAdapter]:
    adapter = FixtureAdapter()
    app = adapter.add_app(
        "TextEdit",
        bundle_id="com.apple.TextEdit",
        active=True,
        windows=[_window()],
    )
    adapter.set_elements(app.pid, 1, [_element((0, 0)), _element((0, 1), "AXTextField", "Name")])
    return DesktopRegistry(adapter), adapter


def _kwargs(reg: DesktopRegistry, **extra):
    kw = {
        "desktop_registry": reg,
        "agent_id": "agent-1",
        "run_id": "run-1",
        "session_id": "sess-1",
        "supports_vision": False,
    }
    kw.update(extra)
    return kw


# ---------------------------------------------------------------- registry


class TestOwnership:
    async def test_first_control_call_acquires(self):
        reg, _ = _desktop()
        stored, _raw = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        assert reg.owner_run_id() == "run-1"
        assert stored.obs_id.startswith("obs_")

    async def test_second_run_conflicts(self):
        reg, _ = _desktop()
        await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as ei:
            await reg.observe("run-2", "agent-1", "sess-1", app="TextEdit")
        assert ei.value.code == OWNERSHIP_CONFLICT

    async def test_release_frees_for_next_run(self):
        reg, _ = _desktop()
        await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        assert await reg.release_for_run("run-1") is True
        assert reg.owner_run_id() is None
        stored, _ = await reg.observe("run-2", "agent-1", "sess-1", app="TextEdit")
        assert stored.run_id == "run-2"

    async def test_release_by_non_owner_is_noop(self):
        reg, _ = _desktop()
        await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        assert await reg.release_for_run("run-2") is False
        assert reg.owner_run_id() == "run-1"

    async def test_release_invalidates_references(self):
        reg, _ = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        await reg.release_for_run("run-1")
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-1", stored.obs_id, [{"type": "key", "keys": ["esc"]}])
        assert ei.value.code in (STALE_REFERENCE, UNAVAILABLE)

    async def test_act_requires_ownership(self):
        reg, _ = _desktop()
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-9", "obs_1", [{"type": "key", "keys": ["esc"]}])
        assert ei.value.code == UNAVAILABLE

    async def test_observation_expires(self):
        reg, _ = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        reg._observations[stored.obs_id].created_at = time.monotonic() - 400
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-1", stored.obs_id, [{"type": "key", "keys": ["esc"]}])
        assert ei.value.code == STALE_REFERENCE

    async def test_foreign_observation_rejected(self):
        reg, _ = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        await reg.release_for_run("run-1")
        await reg.observe("run-2", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-2", stored.obs_id, [{"type": "key", "keys": ["esc"]}])
        assert ei.value.code == STALE_REFERENCE


class TestElements:
    async def test_act_by_element_ref(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        results = await reg.act(
            "run-1",
            stored.obs_id,
            [{"type": "press", "element": "e1"}],
        )
        assert results[0]["ok"] is True
        assert adapter.act_log[0]["element_path"] == (0, 0)
        assert adapter.act_log[0]["action"]["type"] == "press"

    async def test_unknown_element_ref_rejected(self):
        reg, _ = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-1", stored.obs_id, [{"type": "press", "element": "e99"}])
        assert ei.value.code == STALE_REFERENCE

    async def test_changed_target_is_stale(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        adapter.mutate_on_next_act = True
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-1", stored.obs_id, [{"type": "press", "element": "e1"}])
        assert ei.value.code == STALE_REFERENCE
        assert adapter.act_log == []  # nothing was delivered

    async def test_batch_aborts_on_stale(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        adapter.mutate_on_next_act = True
        with pytest.raises(DesktopError):
            await reg.act(
                "run-1",
                stored.obs_id,
                [
                    {"type": "key", "keys": ["a"]},
                    {"type": "press", "element": "e1"},
                ],
            )
        # first action delivered, second aborted — batch is sequential
        assert len(adapter.act_log) == 1


class TestProtectedSurfaces:
    async def _protected_setup(self):
        reg, adapter = _desktop()
        caber = adapter.add_app(
            "CaberOS",
            bundle_id="ai.caberos.app",
            active=False,
            windows=[_window(window_id=2, x=900, y=0)],
        )
        adapter.set_elements(caber.pid, 2, [_element((0, 0), "AXButton", "Approve")])
        adapter.protect_bundle("ai.caberos.app")
        return reg, adapter, caber

    async def test_element_action_on_caberos_refused(self):
        reg, adapter, caber = await self._protected_setup()
        await reg.observe("run-1", "agent-1", "sess-1", app="CaberOS")
        stored = next(o for o in reg._observations.values())
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-1", stored.obs_id, [{"type": "press", "element": "e1"}])
        assert ei.value.code == PROTECTED_TARGET
        assert adapter.act_log == []

    async def test_coordinate_action_on_caberos_refused(self):
        reg, adapter, _ = await self._protected_setup()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as ei:
            await reg.act(
                "run-1",
                stored.obs_id,
                [{"type": "click", "x": 950.0, "y": 30.0}],
            )
        assert ei.value.code == PROTECTED_TARGET

    async def test_keyboard_while_caberos_frontmost_refused(self):
        reg, adapter, caber = await self._protected_setup()
        adapter.apps[0].active = False  # TextEdit no longer frontmost
        caber.active = True
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as ei:
            await reg.act("run-1", stored.obs_id, [{"type": "key", "keys": ["cmd", "v"]}])
        assert ei.value.code == PROTECTED_TARGET

    async def test_unprotected_element_still_works(self):
        reg, adapter, _ = await self._protected_setup()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        await reg.act("run-1", stored.obs_id, [{"type": "press", "element": "e1"}])
        assert len(adapter.act_log) == 1


class TestDesktopRecovery:
    async def test_failed_screenshot_preserves_accessibility_refs(self):
        reg, adapter = _desktop()
        adapter.set_permission("screen_recording", "denied")
        out = await computer_tools.computer_observe(
            {"app": "TextEdit", "screenshot": True}, **_kwargs(reg, supports_vision=True)
        )
        assert out["ok"] is True
        assert "e1 AXButton" in out["tree"]
        assert out["screenshot_error"]["code"] == PERMISSION_DENIED
        assert "_model_content" not in out

    async def test_follow_up_does_not_reacquire_released_ownership(self):
        class ReleasedAfterActRegistry(DesktopRegistry):
            async def act(self, run_id, obs_id, actions):
                result = await super().act(run_id, obs_id, actions)
                await self.release_for_run(run_id)
                return result

        _, adapter = _desktop()
        reg = ReleasedAfterActRegistry(adapter)
        before = await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_act(
            {
                "observation_id": before["observation_id"],
                "actions": [{"type": "press", "element": "e1"}],
                "observe_after": {"settle_ms": 0},
            },
            **_kwargs(reg),
        )
        assert out["ok"] is True  # input was delivered before release
        assert out["observation"]["code"] == UNAVAILABLE
        assert reg.owner_run_id() is None

    async def test_input_consumes_observations_for_its_window(self):
        reg, adapter = _desktop()
        older, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        newest, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        await reg.act("run-1", newest.obs_id, [{"type": "press", "element": "e1"}])
        for obs in (older, newest):
            with pytest.raises(DesktopError) as exc:
                await reg.act("run-1", obs.obs_id, [{"type": "press", "element": "e1"}])
            assert exc.value.code == STALE_REFERENCE
        assert len(adapter.act_log) == 1

    async def test_repeated_unchanged_state_stops_more_input(self):
        reg, adapter = _desktop()
        for _ in range(3):
            stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
            await reg.act("run-1", stored.obs_id, [{"type": "press", "element": "e1"}])
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as exc:
            await reg.act("run-1", stored.obs_id, [{"type": "press", "element": "e1"}])
        assert exc.value.code == "no_observed_change"
        assert len(adapter.act_log) == 3

    async def test_screenshot_pixels_map_to_retina_window_points(self):
        reg, adapter = _desktop()
        adapter.apps[0].windows[0] = DesktopWindow(1, "Doc", -100, 33, 800, 600)
        adapter.screenshot_size = (1600, 1200)
        out = await computer_tools.computer_observe(
            {"app": "TextEdit", "screenshot": True}, **_kwargs(reg, supports_vision=True)
        )
        shot = out["screenshot"]
        assert shot["coordinate_space"] == "screenshot"
        assert shot["bounds"] == {"x": -100, "y": 33, "width": 800, "height": 600}
        result = await computer_tools.computer_act(
            {
                "observation_id": out["observation_id"],
                "actions": [
                    {"type": "click", "x": 800, "y": 600, "coordinate_space": "screenshot"}
                ],
            },
            **_kwargs(reg),
        )
        assert result["ok"] is True
        assert adapter.act_log[-1]["x"] == 300
        assert adapter.act_log[-1]["y"] == 333

    async def test_unknown_later_ref_does_not_deliver_first_key(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError):
            await reg.act(
                "run-1",
                stored.obs_id,
                [{"type": "key", "keys": ["cmd", "l"]}, {"type": "press", "element": "e7"}],
            )
        assert adapter.act_log == []

    async def test_observation_cannot_redirect_to_another_window(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError):
            await reg.act(
                "run-1",
                stored.obs_id,
                [{"type": "press", "element": "e1", "window_id": 999}],
            )
        assert adapter.act_log == []

    async def test_moved_window_requires_new_observation(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        adapter.apps[0].windows[0].x = 100
        with pytest.raises(DesktopError) as exc:
            await reg.act("run-1", stored.obs_id, [{"type": "click", "x": 20, "y": 30}])
        assert exc.value.code == STALE_REFERENCE
        assert adapter.act_log == []

    async def test_keyboard_cannot_go_to_different_app(self):
        reg, adapter = _desktop()
        stored, _ = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        adapter.apps[0].active = False
        adapter.add_app("Other", active=True, windows=[_window(2)])
        with pytest.raises(DesktopError):
            await reg.act("run-1", stored.obs_id, [{"type": "key", "keys": ["return"]}])
        assert adapter.act_log == []

    async def test_act_can_return_fresh_observation_and_image(self):
        reg, _ = _desktop()
        kw = _kwargs(reg, supports_vision=True)
        before = await computer_tools.computer_observe({"app": "TextEdit"}, **kw)
        out = await computer_tools.computer_act(
            {
                "observation_id": before["observation_id"],
                "actions": [{"type": "press", "element": "e1"}],
                "observe_after": {"screenshot": True},
            },
            **kw,
        )
        assert out["ok"] is True
        assert out["observation"]["observation_id"] != before["observation_id"]
        parts = out["_model_content"]
        assert json.loads(parts[0]["text"])["observation"]["elements_count"] == 2
        assert any(p["type"] == "image_url" for p in parts)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), True])
    async def test_nonfinite_or_boolean_coordinates_are_rejected(self, value):
        reg, adapter = _desktop()
        out = await computer_tools.computer_act(
            {"observation_id": "obs_1", "actions": [{"type": "click", "x": value, "y": 0}]},
            **_kwargs(reg),
        )
        assert out["code"] == "invalid_target"
        assert adapter.act_log == []


class TestPermissions:
    async def test_accessibility_denied(self):
        reg, adapter = _desktop()
        adapter.set_permission("accessibility", "denied")
        with pytest.raises(DesktopError) as ei:
            await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        assert ei.value.code == PERMISSION_DENIED
        assert "Accessibility" in str(ei.value)

    async def test_screenshot_needs_screen_recording(self):
        reg, adapter = _desktop()
        adapter.set_permission("screen_recording", "denied")
        with pytest.raises(DesktopError) as ei:
            await reg.screenshot("run-1", window_id=1)
        # ownership not held → unavailable fires first; take ownership then retry
        assert ei.value.code == UNAVAILABLE
        await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        with pytest.raises(DesktopError) as ei2:
            await reg.screenshot("run-1", window_id=1)
        assert ei2.value.code == PERMISSION_DENIED


# ------------------------------------------------------------------- tools


class TestToolValidation:
    async def test_observe_returns_refs(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        assert out["ok"] is True
        assert out["observation_id"].startswith("obs_")
        assert "e1 AXButton" in out["tree"]
        assert "e2 AXTextField" in out["tree"]
        assert out["elements_count"] == 2
        assert "actions=['AXPress']" in out["tree"]
        assert "elements" not in out  # merged into the tree — no double encoding

    async def test_act_lenient_when_element_and_coords_both_passed(self):
        reg, adapter = _desktop()
        await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "press", "element": "e1", "x": 100, "y": 200}],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is True, out
        assert out["coordinates_ignored"] == [0]
        # the element path executed — no coordinates reached the adapter
        assert adapter.act_log[0]["element_path"] == (0, 0)
        assert "x" not in adapter.act_log[0]["action"]

    async def test_observe_drops_noise_containers_but_keeps_actable(self):
        reg, adapter = _desktop()
        app = adapter.apps[0]
        adapter.set_elements(
            app.pid,
            1,
            [
                _element((0, 0)),  # titled+actions — visible
                DesktopElement(  # noise container — dropped
                    path=(0, 1),
                    role="AXGroup",
                    title="",
                    x=5.0,
                    y=5.0,
                    width=50,
                    height=50,
                    actions=[],
                ),
                DesktopElement(  # hidden web junk — dropped
                    path=(0, 2),
                    role="AXLink",
                    title="Skip",
                    x=-9999.0,
                    y=65.0,
                    width=80,
                    height=30,
                    actions=["AXPress"],
                ),
                DesktopElement(  # untitled scroll area — must survive
                    path=(0, 3),
                    role="AXScrollArea",
                    title="",
                    x=0.0,
                    y=0.0,
                    width=300,
                    height=400,
                    actions=[],
                ),
            ],
        )
        out = await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        assert out["elements_count"] == 2
        assert out["noise_dropped"] == 2
        assert "e1 AXButton" in out["tree"]
        assert "e4 AXScrollArea" in out["tree"]
        assert "e2" not in out["tree"]
        assert "e3" not in out["tree"]

    async def test_apps_list_drops_invisible_untitled_windows(self):
        reg, adapter = _desktop()
        adapter.apps[0].windows.append(
            DesktopWindow(window_id=99, title="", x=0, y=0, width=10, height=10, on_screen=False)
        )
        out = await computer_tools.computer_apps({"action": "list"}, **_kwargs(reg))
        ids = [w["id"] for w in out["apps"][0]["windows"]]
        assert 99 not in ids
        assert 1 in ids  # the visible titled default window survives

    async def test_act_empty_element_falls_back_to_coordinates(self):
        reg, adapter = _desktop()
        await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "click", "element": "", "x": 100, "y": 200}],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is True, out
        # the coordinate path executed — no element resolution attempted
        assert adapter.act_log[0]["action"]["type"] == "click"
        assert "element" not in adapter.act_log[0]["action"]

    async def test_drag_requires_end_point(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "drag", "element": "e1"}],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is False
        assert "to_element" in out["error"] or "to_x" in out["error"]

    async def test_drag_to_element_resolves_to_center_coordinates(self):
        reg, adapter = _desktop()
        await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "drag", "element": "e1", "to_element": "e2"}],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is True, out
        action = adapter.act_log[0]["action"]
        assert action["type"] == "drag"
        assert "to_element" not in action  # resolved away before dispatch
        # fixture elements sit at x=10,y=20 w=80,h=30 → center is (50, 35)
        assert action["to_x"] == 50.0
        assert action["to_y"] == 35.0
        # the start element stays live-validated helper-side
        assert adapter.act_log[0]["element_path"] == (0, 0)

    async def test_drag_coordinate_end_passes_through(self):
        reg, adapter = _desktop()
        await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "drag", "x": 10, "y": 20, "to_x": 300, "to_y": 400}],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is True, out
        action = adapter.act_log[0]["action"]
        assert action["to_x"] == 300
        assert action["to_y"] == 400

    async def test_drag_lenient_when_end_has_both_element_and_coords(self):
        reg, adapter = _desktop()
        await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [
                    {"type": "drag", "element": "e1", "to_element": "e2", "to_x": 1, "to_y": 2}
                ],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is True, out
        assert out["coordinates_ignored"] == [0]
        # to_element wins — resolved center, not the noise coords
        assert adapter.act_log[0]["action"]["to_x"] == 50.0

    async def test_act_rejects_bad_action_type(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_act(
            {"observation_id": "obs_1", "actions": [{"type": "launch_missiles"}]},
            **_kwargs(reg),
        )
        assert out["ok"] is False
        assert out["code"] == "invalid_target"

    async def test_act_requires_observation_id(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_act(
            {"actions": [{"type": "key", "keys": ["esc"]}]}, **_kwargs(reg)
        )
        assert out["ok"] is False

    async def test_set_text_requires_element(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "set_text", "text": "hi", "x": 1, "y": 2}],
            },
            **_kwargs(reg),
        )
        assert out["ok"] is False
        assert "element" in out["error"]

    async def test_too_many_actions_rejected(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_act(
            {
                "observation_id": "obs_1",
                "actions": [{"type": "key", "keys": ["esc"]}] * 11,
            },
            **_kwargs(reg),
        )
        assert out["ok"] is False
        assert "10" in out["error"]

    async def test_apps_list_needs_no_ownership(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_apps({"action": "list"}, **_kwargs(reg))
        assert out["ok"] is True
        assert out["apps"][0]["name"] == "TextEdit"
        assert reg.owner_run_id() is None  # listing is read-only

    async def test_apps_launch_takes_ownership(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_apps(
            {"action": "launch", "app": "TextEdit"}, **_kwargs(reg)
        )
        assert out["ok"] is True
        assert out["launched"] == "TextEdit"
        assert reg.owner_run_id() is not None

    async def test_unverified_launch_skips_activate_and_propagates(self):
        """Accepted-but-unverified launch: ownership died during verification,
        so activating would be a fresh mutation for dead ownership — written
        after release_input, pipe-order semantics make it legitimate
        new-generation work only the Python layer can withhold. The outcome
        must stay explicitly uncertain all the way to the tool result."""
        from agentos.desktop.adapter import LaunchOutcome

        reg, adapter = _desktop()

        async def uncertain_launch(app: str) -> LaunchOutcome:
            return LaunchOutcome(
                name=app,
                app=None,
                verified=False,
                detail="launch accepted but unverified — ownership released",
            )

        adapter.launch = uncertain_launch  # type: ignore[method-assign]
        out = await computer_tools.computer_apps(
            {"action": "launch", "app": "TextEdit"}, **_kwargs(reg)
        )
        assert out["ok"] is True
        assert out["verified"] is False
        assert out["accepted"] is True
        assert "unverified" in out["detail"]
        assert "pid" not in out  # never fabricate resolution we refused to perform

    async def test_adapter_unverified_launch_never_sends_activate(self, monkeypatch):
        """The reviewer's repro shape: real HelperAdapter, scripted helper
        responses. helper_methods must NOT grow an activate entry."""
        from agentos.desktop.helper import HelperAdapter

        adapter = HelperAdapter()
        methods = []

        async def fake_call(method, params=None, timeout=30.0):
            methods.append(method)
            if method == "launch":
                return {
                    "ok": True,
                    "launched": "SyntheticApp",
                    "accepted": True,
                    "verified": False,
                    "detail": "launch accepted but unverified",
                }
            if method == "activate":
                return {"ok": True, "activated": "SyntheticApp", "pid": 123}
            if method == "list_apps":
                return {
                    "apps": [
                        {
                            "pid": 123,
                            "name": "SyntheticApp",
                            "bundle_id": "x",
                            "active": True,
                            "windows": [],
                        }
                    ]
                }
            raise AssertionError(f"unexpected method {method}")

        monkeypatch.setattr(adapter, "call", fake_call)
        outcome = await adapter.launch("SyntheticApp")
        assert outcome.verified is False
        assert outcome.app is None
        assert "activate" not in methods
        assert "list_apps" not in methods

    async def test_adapter_verified_launch_still_activates(self, monkeypatch):
        """Control: the normal contract — launch means launch+activate+resolve."""
        from agentos.desktop.helper import HelperAdapter

        adapter = HelperAdapter()
        methods = []

        async def fake_call(method, params=None, timeout=30.0):
            methods.append(method)
            if method == "launch":
                return {"ok": True, "launched": "SyntheticApp", "pid": 123}
            if method == "activate":
                return {"ok": True, "activated": "SyntheticApp", "pid": 123}
            if method == "list_apps":
                return {
                    "apps": [
                        {
                            "pid": 123,
                            "name": "SyntheticApp",
                            "bundle_id": "x",
                            "active": True,
                            "windows": [],
                        }
                    ]
                }
            raise AssertionError(f"unexpected method {method}")

        monkeypatch.setattr(adapter, "call", fake_call)
        outcome = await adapter.launch("SyntheticApp")
        assert outcome.verified is True
        assert outcome.app is not None and outcome.app.pid == 123
        assert "activate" in methods

    async def test_apps_activate_takes_ownership(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_apps(
            {"action": "activate", "app": "TextEdit"}, **_kwargs(reg)
        )
        assert out["ok"] is True
        assert reg.owner_run_id() == "run-1"

    async def test_release_tool(self):
        reg, _ = _desktop()
        await computer_tools.computer_observe({"app": "TextEdit"}, **_kwargs(reg))
        out = await computer_tools.computer_release({}, **_kwargs(reg))
        assert out["ok"] is True
        assert out["released"] is True
        assert reg.owner_run_id() is None

    async def test_observe_screenshot_with_vision(self):
        reg, _ = _desktop()
        kw = _kwargs(reg, supports_vision=True)
        out = await computer_tools.computer_observe({"app": "TextEdit", "screenshot": True}, **kw)
        assert out["ok"] is True
        assert "_model_content" in out
        parts = out["_model_content"]
        assert isinstance(parts, list)
        image_parts = [p for p in parts if p.get("type") == "image_url"]
        assert image_parts and image_parts[0]["image_url"]["url"].startswith("data:image/png")
        # The observation JSON must ride along — the model needs
        # observation_id + element refs to act on what it just saw.
        text_parts = [p for p in parts if p.get("type") == "text"]
        assert any("observation_id" in p.get("text", "") for p in text_parts)

    async def test_observe_screenshot_without_vision(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_observe(
            {"app": "TextEdit", "screenshot": True}, **_kwargs(reg)
        )
        assert out["ok"] is True
        assert "_model_content" not in out
        assert "does not support image" in out["screenshot_note"]

    async def test_screenshot_persisted_to_workspace(self, tmp_path):
        reg, _ = _desktop()
        kw = _kwargs(reg, supports_vision=True, workspace_path=str(tmp_path))
        out = await computer_tools.computer_observe({"app": "TextEdit", "screenshot": True}, **kw)
        rel = out["screenshot"]["path"]
        assert rel.startswith("artifacts/desktop/shot-")
        assert rel.endswith(f"-{out['observation_id']}.png")
        stored = tmp_path / rel
        assert stored.exists() and stored.stat().st_size > 0
        text_parts = [p for p in out["_model_content"] if p.get("type") == "text"]
        assert any(rel in p.get("text", "") for p in text_parts)

    async def test_screenshot_persisted_without_vision(self, tmp_path):
        reg, _ = _desktop()
        kw = _kwargs(reg, workspace_path=str(tmp_path))
        out = await computer_tools.computer_observe({"app": "TextEdit", "screenshot": True}, **kw)
        assert "saved to artifacts/desktop/" in out["screenshot_note"]
        assert list((tmp_path / "artifacts" / "desktop").glob("shot-*.png"))

    async def test_screenshot_write_contained_when_artifacts_is_symlink(self, tmp_path):
        """A symlinked artifacts dir must not receive screenshot bytes outside
        the workspace — the write is refused, the observation still succeeds."""
        reg, _ = _desktop()
        workspace = tmp_path / "ws"
        workspace.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (workspace / "artifacts").symlink_to(outside, target_is_directory=True)
        kw = _kwargs(reg, supports_vision=True, workspace_path=str(workspace))
        out = await computer_tools.computer_observe({"app": "TextEdit", "screenshot": True}, **kw)
        assert out["ok"] is True
        assert not list(outside.iterdir()), "screenshot bytes escaped the workspace"
        assert "path" not in out.get("screenshot", {})

    async def test_screenshot_without_workspace_still_observes(self):
        reg, _ = _desktop()
        kw = _kwargs(reg, supports_vision=True)
        out = await computer_tools.computer_observe({"app": "TextEdit", "screenshot": True}, **kw)
        assert out["ok"] is True
        assert "path" not in out["screenshot"]

    async def test_screenshot_annotated_with_element_marks(self, tmp_path):
        reg, adapter = _desktop()
        adapter.screenshot_size = (1600, 1200)  # 2x the 800x600 window
        kw = _kwargs(reg, supports_vision=True, workspace_path=str(tmp_path))
        out = await computer_tools.computer_observe({"app": "TextEdit", "screenshot": True}, **kw)
        import base64 as b64
        import io

        from PIL import Image

        image_part = [p for p in out["_model_content"] if p.get("type") == "image_url"][0]
        png = b64.b64decode(image_part["image_url"]["url"].split(",", 1)[1])
        img = Image.open(io.BytesIO(png)).convert("RGB")
        assert img.size == (1600, 1200)

        # Element e1 at (10,20) 80x30pt → pixels x 20-180, y 40-140 on a 2x
        # capture. The red box outline must be present along that rectangle.
        def reddish(px):
            return px[0] > 180 and px[1] < 110 and px[2] < 110

        hits = sum(
            1 for x in range(20, 180, 4) for y in range(24, 140, 2) if reddish(img.getpixel((x, y)))
        )
        assert hits > 10
        # Persistence stores exactly what the model saw.
        rel = out["screenshot"]["path"]
        assert (tmp_path / rel).read_bytes() == png
        # Guidance explains the numbering scheme.
        texts = [p.get("text", "") for p in out["_model_content"] if p.get("type") == "text"]
        assert any("box N is element eN" in t for t in texts)

    async def test_act_end_to_end(self):
        reg, _ = _desktop()
        kw = _kwargs(reg)
        obs = await computer_tools.computer_observe({"app": "TextEdit"}, **kw)
        out = await computer_tools.computer_act(
            {
                "observation_id": obs["observation_id"],
                "actions": [
                    {"type": "press", "element": "e1"},
                    {"type": "set_text", "element": "e2", "text": "hello"},
                ],
            },
            **kw,
        )
        assert out["ok"] is True
        assert len(out["results"]) == 2


# --------------------------------------------------------------- mediation


def _agent_config(caps: list[str] | None, **grant_kw) -> AgentConfig:
    grants = None if caps is None else [CapabilityGrant(name=c, **grant_kw) for c in caps]
    return AgentConfig(
        id="test-agent",
        name="Test Agent",
        model=ModelConfig(provider_id="p", name="m"),
        capabilities=grants,
    )


def _session(channel: str | None = None):
    return SimpleNamespace(contact_id="c1", id="sess-1", channel=channel)


@pytest.fixture
def desktop_reg(monkeypatch):
    reg, adapter = _desktop()
    monkeypatch.setattr("agentos.desktop.registry.desktop_registry", reg)
    return reg, adapter


class TestMediation:
    async def test_follow_up_observation_requires_its_own_grant(self, db, workspace, desktop_reg):
        reg, adapter = desktop_reg
        stored, _ = await reg.observe("run-1", "test-agent", "sess-1", app="TextEdit")
        handler = SyscallHandler(db=db, workspace_path=workspace)
        config = _agent_config(["computer_act"])
        config.yolo_mode = True
        result = await handler.mediate(
            call=ToolCall(
                id="a",
                name="computer_act",
                args={
                    "observation_id": stored.obs_id,
                    "actions": [{"type": "press", "element": "e1"}],
                    "observe_after": {},
                },
            ),
            session=_session(),
            agent_config=config,
            run_id="run-1",
        )
        assert result.allowed is False
        assert "computer_observe" in result.denied_reason
        assert adapter.act_log == []

    async def test_follow_up_image_crosses_mediation_not_audit(self, db, workspace, desktop_reg):
        reg, _ = desktop_reg
        stored, _ = await reg.observe("run-1", "test-agent", "sess-1", app="TextEdit")
        handler = SyscallHandler(db=db, workspace_path=workspace)
        handler.supports_vision = True
        config = _agent_config(["computer_act", "computer_observe"])
        config.yolo_mode = True
        result = await handler.mediate(
            call=ToolCall(
                id="a",
                name="computer_act",
                args={
                    "observation_id": stored.obs_id,
                    "actions": [{"type": "press", "element": "e1"}],
                    "observe_after": {"screenshot": True, "settle_ms": 0},
                },
            ),
            session=_session(),
            agent_config=config,
            run_id="run-1",
        )
        assert result.allowed is True
        assert result.output["observation"]["ok"] is True
        assert any(p["type"] == "image_url" for p in result.model_content)
        audit = (
            await db.execute(select(AuditRecord).where(AuditRecord.call_id == "a"))
        ).scalar_one()
        assert "base64" not in audit.result
        assert "_model_content" not in audit.result

    async def test_desktop_observation_audit_excludes_screen_contents(
        self, db, workspace, desktop_reg
    ):
        """Raw accessibility text/values are screen contents — D10 audits are
        metadata-only. The model output keeps the tree; the audit row must not."""
        reg, adapter = desktop_reg
        app = adapter.apps[0]
        adapter.set_elements(
            app.pid,
            1,
            [
                DesktopElement(
                    path=(0, 0),
                    role="AXTextField",
                    title="Name",
                    value="synthetic-private-value-9f3a",
                    x=10,
                    y=20,
                    width=80,
                    height=30,
                )
            ],
        )
        handler = SyscallHandler(db=db, workspace_path=workspace)
        config = _agent_config(["computer_observe"])
        config.yolo_mode = True
        result = await handler.mediate(
            call=ToolCall(id="obs-1", name="computer_observe", args={"app": "TextEdit"}),
            session=_session(),
            agent_config=config,
            run_id="run-1",
        )
        assert result.allowed is True
        # the model still receives the observation contents…
        assert "synthetic-private-value-9f3a" in result.output["tree"]
        audit = (
            await db.execute(select(AuditRecord).where(AuditRecord.call_id == "obs-1"))
        ).scalar_one()
        # …but the audit record carries metadata only
        assert "synthetic-private-value-9f3a" not in (audit.result or "")
        assert '"tree"' not in (audit.result or "")

    async def test_desktop_approval_is_run_scoped(self, db, workspace, desktop_reg, monkeypatch):
        reg, adapter = desktop_reg
        stored, _ = await reg.observe("run-1", "test-agent", "sess-1", app="TextEdit")
        handler = SyscallHandler(db=db, workspace_path=workspace)
        config = _agent_config(["computer_act"])
        prompts: list[str] = []

        async def fake_approval(*, call, **kwargs):
            prompts.append(call.id)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        act = {
            "observation_id": stored.obs_id,
            "actions": [{"type": "press", "element": "e1"}],
        }
        first = await handler.mediate(
            call=ToolCall(id="act-1", name="computer_act", args=dict(act)),
            session=_session(),
            agent_config=config,
            run_id="run-1",
        )
        second = await handler.mediate(
            call=ToolCall(id="act-2", name="computer_act", args=dict(act)),
            session=_session(),
            agent_config=config,
            run_id="run-1",
        )
        assert first.allowed and second.allowed
        assert prompts == ["act-1"]  # one prompt per run, not per act
        reasons = [r[0] for r in (await db.execute(select(AuditRecord.gate_reason))).all()]
        assert "operator_review" in reasons
        assert "run_desktop_approval" in reasons

    async def test_run_scope_does_not_leak_across_handlers(
        self, db, workspace, desktop_reg, monkeypatch
    ):
        reg, _ = desktop_reg
        stored, _ = await reg.observe("run-1", "test-agent", "sess-1", app="TextEdit")
        config = _agent_config(["computer_act"])
        prompts: list[str] = []

        async def fake_approval(*, call, **kwargs):
            prompts.append(call.id)
            return "approved"

        act = {
            "observation_id": stored.obs_id,
            "actions": [{"type": "press", "element": "e1"}],
        }
        for run_tag in ("run-a", "run-b"):
            # each run gets its own handler instance in production
            handler = SyscallHandler(db=db, workspace_path=workspace)
            monkeypatch.setattr(handler, "_await_approval", fake_approval)
            result = await handler.mediate(
                call=ToolCall(id=f"act-{run_tag}", name="computer_act", args=dict(act)),
                session=_session(),
                agent_config=config,
                run_id="run-1",
            )
            assert result.allowed
        assert prompts == ["act-run-a", "act-run-b"]  # new run = new prompt

    async def test_legacy_all_tools_grant_excludes_desktop(self, db, workspace, desktop_reg):
        """capabilities=None must never silently enable desktop access."""
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_apps", args={"action": "list"}),
            session=_session(),
            agent_config=_agent_config(None),
            run_id="run-1",
        )
        assert result.allowed is False
        assert result.denied_reason == "not granted"

    async def test_ungranted_desktop_denied(self, db, workspace, desktop_reg):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_observe", args={"app": "TextEdit"}),
            session=_session(),
            agent_config=_agent_config(["read_file"]),
            run_id="run-1",
        )
        assert result.allowed is False
        assert result.denied_reason == "not granted"

    async def test_scheduled_trigger_denied(self, db, workspace, desktop_reg):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_apps", args={"action": "list"}),
            session=_session(),
            agent_config=_agent_config(["computer_apps"]),
            run_id="run-1",
            trigger="schedule",
        )
        assert result.allowed is False
        assert "desktop control requires" in (result.denied_reason or "")

    async def test_heartbeat_trigger_denied(self, db, workspace, desktop_reg):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_release", args={}),
            session=_session(),
            agent_config=_agent_config(["computer_release"]),
            run_id="run-1",
            trigger="heartbeat",
        )
        assert result.allowed is False

    async def test_sub_agent_denied(self, db, workspace, desktop_reg):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_apps", args={"action": "list"}),
            session=_session(),
            agent_config=_agent_config(["computer_apps"]),
            run_id="run-1",
            is_sub_agent=True,
            parent_config=_agent_config(["computer_apps"]),
        )
        assert result.allowed is False
        assert "desktop control requires" in (result.denied_reason or "")

    async def test_observe_executes_with_grant(self, db, workspace, desktop_reg):
        reg, _ = desktop_reg
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_observe", args={"app": "TextEdit"}),
            session=_session(),
            agent_config=_agent_config(["computer_observe"]),
            run_id="run-1",
        )
        assert result.allowed is True
        assert result.output["observation_id"].startswith("obs_")
        assert reg.owner_run_id() == "run-1"

    async def test_channel_run_allowed(self, db, workspace, desktop_reg):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        result = await handler.mediate(
            call=ToolCall(id="1", name="computer_apps", args={"action": "list"}),
            session=_session(channel="telegram"),
            agent_config=_agent_config(["computer_apps"]),
            run_id="run-1",
        )
        assert result.allowed is True

    async def test_act_forces_approval_even_with_bare_grant(
        self, db, workspace, desktop_reg, monkeypatch
    ):
        """computer_act prompts in Standard mode even when the grant's
        require_approval flag is unset — GUI control can't be silent."""
        reg, _ = desktop_reg
        handler = SyscallHandler(db=db, workspace_path=workspace)
        approvals: list[str] = []

        async def fake_approval(*, call, **kwargs):
            approvals.append(call.name)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        # grant with require_approval=False — the default
        agent_config = _agent_config(["computer_observe", "computer_act"], require_approval=False)
        obs = await handler.mediate(
            call=ToolCall(id="o", name="computer_observe", args={"app": "TextEdit"}),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        assert obs.allowed is True
        obs_id = obs.output["observation_id"]
        result = await handler.mediate(
            call=ToolCall(
                id="a",
                name="computer_act",
                args={
                    "observation_id": obs_id,
                    "actions": [{"type": "key", "keys": ["esc"]}],
                },
            ),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        assert approvals == ["computer_act"]
        assert result.allowed is True
        assert reg.owner_run_id() == "run-1"

    async def test_apps_activate_forces_approval_but_list_does_not(
        self, db, workspace, desktop_reg, monkeypatch
    ):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        approvals: list[str] = []

        async def fake_approval(*, call, **kwargs):
            approvals.append(call.name)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        agent_config = _agent_config(["computer_apps"], require_approval=False)
        listed = await handler.mediate(
            call=ToolCall(id="l", name="computer_apps", args={"action": "list"}),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        assert listed.allowed is True
        assert approvals == []
        activated = await handler.mediate(
            call=ToolCall(
                id="c",
                name="computer_apps",
                args={"action": "activate", "app": "TextEdit"},
            ),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        assert activated.allowed is True
        assert approvals == ["computer_apps"]

    async def test_yolo_bypasses_prompt_but_not_grant(
        self, db, workspace, desktop_reg, monkeypatch
    ):
        handler = SyscallHandler(db=db, workspace_path=workspace)
        approvals: list[str] = []

        async def fake_approval(*, call, **kwargs):
            approvals.append(call.name)
            return "approved"

        monkeypatch.setattr(handler, "_await_approval", fake_approval)
        agent_config = _agent_config(["computer_act"], require_approval=False)
        agent_config.yolo_mode = True
        obs = await handler.mediate(
            call=ToolCall(id="o", name="computer_observe", args={"app": "TextEdit"}),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        # computer_observe isn't granted here — grant it too
        assert obs.allowed is False

        agent_config.capabilities.append(CapabilityGrant(name="computer_observe"))
        obs = await handler.mediate(
            call=ToolCall(id="o2", name="computer_observe", args={"app": "TextEdit"}),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        assert obs.allowed is True
        result = await handler.mediate(
            call=ToolCall(
                id="a",
                name="computer_act",
                args={
                    "observation_id": obs.output["observation_id"],
                    "actions": [{"type": "key", "keys": ["esc"]}],
                },
            ),
            session=_session(),
            agent_config=agent_config,
            run_id="run-1",
        )
        assert approvals == []  # yolo bypassed the prompt
        assert result.allowed is True


# ---------------------------------------------------------------- concurrency / Stop


class _GatedFixture(FixtureAdapter):
    """act() blocks on a gate so tests can interleave release/Stop with an
    in-flight batch deterministically."""

    def __init__(self) -> None:
        super().__init__()
        import asyncio

        self.gate = asyncio.Event()
        self.gate.set()
        self.act_started = asyncio.Event()

    async def act(self, **kwargs):
        self.act_started.set()
        await self.gate.wait()
        return await super().act(**kwargs)


def _gated_desktop() -> tuple[DesktopRegistry, _GatedFixture]:
    adapter = _GatedFixture()
    app = adapter.add_app(
        "TextEdit",
        bundle_id="com.apple.TextEdit",
        active=True,
        windows=[_window()],
    )
    adapter.set_elements(app.pid, 1, [_element((0, 0)), _element((0, 1), "AXTextField", "Name")])
    return DesktopRegistry(adapter), adapter


class TestOwnerRaces:
    async def test_concurrent_acquire_exactly_one_winner(self):
        import asyncio

        reg, _adapter = _desktop()
        results = await asyncio.gather(
            *(reg.acquire(f"run-{i}", "agent-1") for i in range(8)),
            return_exceptions=True,
        )
        winners = [r for r in results if r is None]
        conflicts = [
            r for r in results if isinstance(r, DesktopError) and r.code == OWNERSHIP_CONFLICT
        ]
        assert len(winners) == 1
        assert len(conflicts) == 7

    async def test_concurrent_release_exactly_one_effect(self):
        import asyncio

        reg, _adapter = _desktop()
        await reg.acquire("run-1", "agent-1")
        outcomes = await asyncio.gather(*(reg.release_for_run("run-1") for _ in range(6)))
        assert sorted(outcomes) == [False, False, False, False, False, True]
        assert reg.owner_run_id() is None

    async def test_competitor_never_steals_during_owner_activity(self):
        import asyncio

        reg, _adapter = _desktop()
        await reg.acquire("run-1", "agent-1", "sess-1")

        async def owner_work():
            for _ in range(5):
                await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
                await asyncio.sleep(0)

        async def competitor():
            for _ in range(5):
                try:
                    await reg.acquire("run-2", "agent-1")
                    return "stolen"
                except DesktopError as exc:
                    assert exc.code == OWNERSHIP_CONFLICT
                await asyncio.sleep(0)
            return "locked-out"

        await asyncio.gather(owner_work(), competitor())
        assert await competitor() == "locked-out"
        assert reg.owner_run_id() == "run-1"


class TestStopMidAction:
    async def test_release_does_not_queue_behind_inflight_input(self):
        """Stop must reach the adapter immediately — release_held_input is
        what interrupts native input, so it must never queue behind the very
        input it is meant to stop. Batch items not yet started are never
        delivered after ownership ends."""
        import asyncio

        reg, adapter = _gated_desktop()
        await reg.acquire("run-1", "agent-1", "sess-1")
        _stored, obs = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        obs_id = next(iter(reg._observations))

        adapter.gate.clear()
        act_task = asyncio.create_task(
            reg.act(
                "run-1",
                obs_id,
                [
                    {"type": "click", "element": "e1"},
                    {"type": "click", "element": "e1"},
                ],
            )
        )
        await asyncio.wait_for(adapter.act_started.wait(), timeout=1)
        # The first input is still blocked in flight — release must complete
        # without waiting for it, or Stop can never interrupt native work.
        await asyncio.wait_for(reg.release_for_run("run-1"), timeout=0.5)
        assert reg.owner_run_id() is None
        adapter.gate.set()
        with pytest.raises(DesktopError) as err:
            await act_task
        assert err.value.code == UNAVAILABLE
        # The interrupted first item settled; the second was never delivered.
        assert len(adapter.act_log) == 1

    async def test_act_after_stop_delivers_no_input(self):
        reg, adapter = _desktop()
        await reg.acquire("run-1", "agent-1", "sess-1")
        _stored, obs = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        obs_id = next(iter(reg._observations))
        await reg.release_for_run("run-1")  # Stop path in run_manager
        log_before = len(adapter.act_log)
        with pytest.raises(DesktopError) as err:
            await reg.act("run-1", obs_id, [{"type": "click", "element": "e1"}])
        assert err.value.code == UNAVAILABLE
        assert len(adapter.act_log) == log_before

    async def test_followup_observe_after_stop_is_cancelled_honestly(self):
        """observe_after with require_owner must not silently re-acquire the
        desktop after Stop — the follow-up read is cancelled."""
        reg, _adapter = _desktop()
        await reg.acquire("run-1", "agent-1", "sess-1")
        await reg.release_for_run("run-1")
        with pytest.raises(DesktopError) as err:
            await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit", require_owner=True)
        assert err.value.code == UNAVAILABLE
        assert "ownership ended" in str(err.value)
        assert reg.owner_run_id() is None  # no silent re-acquire

    async def test_queued_act_after_release_never_runs(self):
        """An act batch queued behind the release (Stop arrives first) must
        fail without delivering input — not execute against a desktop the
        run no longer owns."""
        import asyncio

        reg, adapter = _gated_desktop()
        await reg.acquire("run-1", "agent-1", "sess-1")
        _stored, obs = await reg.observe("run-1", "agent-1", "sess-1", app="TextEdit")
        obs_id = next(iter(reg._observations))

        # Occupy the op lock with a slow first batch; queue release + a
        # second batch behind it.
        adapter.gate.clear()
        first = asyncio.create_task(reg.act("run-1", obs_id, [{"type": "click", "element": "e1"}]))
        await asyncio.wait_for(adapter.act_started.wait(), timeout=1)
        release = asyncio.create_task(reg.release_for_run("run-1"))
        await asyncio.sleep(0)
        log_before = len(adapter.act_log)
        adapter.gate.set()
        await asyncio.gather(first, release)
        # Second batch arrives after ownership ended.
        with pytest.raises(DesktopError) as err:
            await reg.act("run-1", obs_id, [{"type": "click", "element": "e1"}])
        assert err.value.code == UNAVAILABLE
        assert len(adapter.act_log) == log_before + 1  # only the first batch delivered
