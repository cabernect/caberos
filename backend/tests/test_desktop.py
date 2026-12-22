"""W7 computer-use tests — registry ownership, observations, protected
surfaces, tool validation and mediation gates. All run against
FixtureAdapter: no real desktop or helper process required."""

import time
from types import SimpleNamespace

import pytest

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
        assert [e["ref"] for e in out["elements"]] == ["e1", "e2"]
        assert "AXButton" in out["tree"]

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
        assert out["_model_content"]["image_url"]["url"].startswith("data:image/png")

    async def test_observe_screenshot_without_vision(self):
        reg, _ = _desktop()
        out = await computer_tools.computer_observe(
            {"app": "TextEdit", "screenshot": True}, **_kwargs(reg)
        )
        assert out["ok"] is True
        assert "_model_content" not in out
        assert "does not support image" in out["screenshot_note"]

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
