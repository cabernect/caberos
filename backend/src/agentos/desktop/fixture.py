"""FixtureAdapter — synthetic desktop for tests and helper-less dev.

Implements :class:`DesktopAdapter` entirely in memory so mediation,
ownership, stale-reference and protected-surface logic can be tested
without a real macOS accessibility tree. Tests script apps/windows/
elements and can simulate permission denial, target mutation between
observe and act, and protected CaberOS windows.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from .adapter import (
    ACTION_TYPES,
    DesktopApp,
    DesktopElement,
    DesktopObservation,
    DesktopScreenshot,
    DesktopWindow,
    LaunchOutcome,
)
from .errors import (
    HELPER_ERROR,
    INVALID_TARGET,
    PERMISSION_DENIED,
    PROTECTED_TARGET,
    STALE_REFERENCE,
    DesktopError,
)


class FixtureAdapter:
    def __init__(self) -> None:
        self.apps: list[DesktopApp] = []
        self._elements: dict[tuple[int, int], list[DesktopElement]] = {}
        self._permissions = {
            "accessibility": "granted",
            "screen_recording": "granted",
        }
        self._protected_bundle_ids: set[str] = set()
        self._held_input: list[str] = []
        self._act_log: list[dict[str, Any]] = []
        self._closed = False
        # Test hooks: mutate an element after observe to simulate staleness.
        self.mutate_on_next_act: bool = False
        self.screenshot_size = (1, 1)

    # -- test scripting helpers -------------------------------------------

    def add_app(
        self,
        name: str,
        *,
        pid: int | None = None,
        bundle_id: str | None = None,
        active: bool = False,
        windows: list[DesktopWindow] | None = None,
    ) -> DesktopApp:
        app = DesktopApp(
            pid=pid if pid is not None else 1000 + len(self.apps),
            name=name,
            bundle_id=bundle_id,
            active=active,
            windows=windows or [],
        )
        self.apps.append(app)
        return app

    def set_elements(self, pid: int, window_id: int, elements: list[DesktopElement]) -> None:
        self._elements[(pid, window_id)] = elements

    def set_permission(self, key: str, value: str) -> None:
        self._permissions[key] = value

    def protect_bundle(self, bundle_id: str) -> None:
        self._protected_bundle_ids.add(bundle_id)

    @property
    def act_log(self) -> list[dict[str, Any]]:
        return list(self._act_log)

    @property
    def held_input(self) -> list[str]:
        return list(self._held_input)

    # -- adapter interface -------------------------------------------------

    async def permissions(self) -> dict[str, str]:
        return dict(self._permissions)

    async def list_apps(self) -> list[DesktopApp]:
        self._check_open()
        return [DesktopApp(**{**a.__dict__, "windows": list(a.windows)}) for a in self.apps]

    async def activate(self, app: str) -> DesktopApp:
        self._check_open()
        target = self._find_app(app)
        if target is None:
            raise DesktopError(INVALID_TARGET, f"no running app matching {app!r}")
        for a in self.apps:
            a.active = a is target
        return target

    async def launch(self, app: str) -> LaunchOutcome:
        resolved = await self.activate(app)
        return LaunchOutcome(name=resolved.name, app=resolved, verified=True)

    async def observe(
        self,
        *,
        app: str | None,
        window_id: int | None,
        max_depth: int,
        max_elements: int,
    ) -> DesktopObservation:
        self._require_permissions()
        self._check_open()
        target_app, window = self._resolve_target(app, window_id)
        elements = list(self._elements.get((target_app.pid, window.window_id), []))
        truncated = len(elements) > max_elements
        elements = elements[:max_elements]
        lines = [f"{target_app.name} — {window.title or 'untitled'}"]
        for i, el in enumerate(elements, 1):
            label = el.title or el.value or ""
            lines.append(f"  e{i} {el.role} {label!r} [{el.x:.0f},{el.y:.0f}]")
        text = "\n".join(lines)[:50_000]
        return DesktopObservation(
            app_pid=target_app.pid,
            app_name=target_app.name,
            bundle_id=target_app.bundle_id,
            window_id=window.window_id,
            window_title=window.title,
            elements=elements,
            truncated=truncated,
            text=text,
            window_frame=replace(window),
        )

    async def screenshot(self, *, window_id: int | None) -> DesktopScreenshot:
        self._check_open()
        if self._permissions.get("screen_recording") != "granted":
            raise DesktopError(
                PERMISSION_DENIED,
                "screen recording permission not granted — enable it in "
                "System Settings → Privacy & Security → Screen Recording",
            )
        # Valid blank PNG at the claimed dimensions — bytes and metadata
        # must agree or downstream image processing (annotation, vision
        # providers) breaks in ways the real helper never would.
        import io

        from PIL import Image

        buf = io.BytesIO()
        w, h = self.screenshot_size
        Image.new("RGB", (max(1, w), max(1, h)), (32, 32, 32)).save(buf, format="PNG")
        png = buf.getvalue()
        _, window = self._resolve_target(None, window_id)
        return DesktopScreenshot(
            png,
            *self.screenshot_size,
            {"x": window.x, "y": window.y, "width": window.width, "height": window.height},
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
        self._require_permissions()
        self._check_open()
        action_type = action.get("type")
        if action_type not in ACTION_TYPES:
            raise DesktopError(INVALID_TARGET, f"unknown action type {action_type!r}")
        if self.mutate_on_next_act:
            # Simulate the UI changing between observe and act.
            self.mutate_on_next_act = False
            self._mutate_first_element()
        if element_path is not None:
            # Re-resolve and fingerprint-check — a changed target is stale.
            # Paths are only unique within their window; window_id scopes
            # the lookup so identical paths in other apps can't collide.
            self._resolve_element(element_path, fingerprint, window_id)
        self._check_protected(element_path, x, y, window_id, action)
        app, window = self._resolve_target(None, window_id)
        if expected_window is not None:
            current = {
                "pid": app.pid,
                "title": window.title,
                "x": window.x,
                "y": window.y,
                "width": window.width,
                "height": window.height,
            }
            if current != expected_window:
                raise DesktopError(STALE_REFERENCE, "window changed — re-observe")
        if action_type == "key" and not app.active:
            raise DesktopError(
                STALE_REFERENCE, "observed app is not frontmost — activate and observe"
            )
        if (
            x is not None
            and y is not None
            and not (
                window.x <= x < window.x + window.width and window.y <= y < window.y + window.height
            )
        ):
            raise DesktopError(PROTECTED_TARGET, "point is outside the observed window")
        record = {"action": action, "element_path": element_path, "x": x, "y": y}
        self._act_log.append(record)
        if action_type == "key":
            for key in action.get("keys", []):
                self._held_input.append(key)
        if action.get("release") is False and action_type == "key":
            pass
        return {"ok": True, "detail": f"{action_type} delivered"}

    async def release_held_input(self) -> None:
        self._held_input.clear()

    async def shutdown(self) -> None:
        self._closed = True
        await self.release_held_input()

    # -- internals ----------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise DesktopError(HELPER_ERROR, "desktop adapter is shut down")

    def _require_permissions(self) -> None:
        missing = [k for k in ("accessibility",) if self._permissions.get(k) != "granted"]
        if missing:
            raise DesktopError(
                PERMISSION_DENIED,
                "Accessibility permission not granted — enable CaberOS in "
                "System Settings → Privacy & Security → Accessibility",
            )

    def _find_app(self, app: str) -> DesktopApp | None:
        needle = app.strip().lower()
        for a in self.apps:
            if needle in (a.name.lower(), (a.bundle_id or "").lower()):
                return a
        return None

    def _resolve_target(
        self, app: str | None, window_id: int | None
    ) -> tuple[DesktopApp, DesktopWindow]:
        if window_id is not None:
            for a in self.apps:
                for w in a.windows:
                    if w.window_id == window_id:
                        return a, w
            raise DesktopError(INVALID_TARGET, f"no window with id {window_id}")
        if app is None:
            front = next((a for a in self.apps if a.active), None)
            if front is None or not front.windows:
                raise DesktopError(
                    INVALID_TARGET,
                    "no target — pass an app name or window_id (no app is currently active)",
                )
            return front, front.windows[0]
        target = self._find_app(app)
        if target is None:
            raise DesktopError(INVALID_TARGET, f"no running app matching {app!r}")
        if not target.windows:
            raise DesktopError(INVALID_TARGET, f"{target.name} has no windows")
        return target, target.windows[0]

    def _resolve_element(
        self,
        path: tuple[int, ...],
        fingerprint: dict[str, Any] | None,
        window_id: int | None = None,
    ) -> DesktopElement:
        for (pid, wid), elements in self._elements.items():
            if window_id is not None and wid != window_id:
                continue
            for el in elements:
                if el.path == path:
                    if fingerprint is not None:
                        fp = el.fingerprint
                        for key in ("role", "title"):
                            if fingerprint.get(key) != fp.get(key):
                                raise DesktopError(
                                    STALE_REFERENCE,
                                    "target changed since observation — "
                                    "call computer_observe again",
                                )
                        # Frame drift beyond 2px counts as moved.
                        for axis in ("x", "y"):
                            if abs(float(fingerprint.get(axis, 0)) - float(fp.get(axis, 0))) > 2:
                                raise DesktopError(
                                    STALE_REFERENCE,
                                    "target moved since observation — call computer_observe again",
                                )
                    return el
        raise DesktopError(
            STALE_REFERENCE, "element reference is stale — call computer_observe again"
        )

    def _check_protected(
        self,
        element_path: tuple[int, ...] | None,
        x: float | None,
        y: float | None,
        window_id: int | None,
        action: dict[str, Any],
    ) -> None:
        """Refuse actions that would operate CaberOS's own consent surface.

        Element actions resolve their owning window via the element path;
        coordinate actions use the window under the point (or the explicit
        window_id); bare keyboard input checks the frontmost app. Any
        ambiguity fails closed.
        """
        if not self._protected_bundle_ids:
            return
        owner_bundle: str | None = None
        if element_path is not None:
            owner_bundle = self._bundle_for_element(element_path, window_id)
        elif x is not None and y is not None:
            owner_bundle = self._bundle_at_point(x, y, window_id)
        elif action.get("type") == "key":
            front = next((a for a in self.apps if a.active), None)
            owner_bundle = front.bundle_id if front else None
        if owner_bundle == "<ambiguous>":
            raise DesktopError(
                PROTECTED_TARGET,
                "cannot prove the click target is outside CaberOS windows — "
                "refusing ambiguous coordinate action",
            )
        if owner_bundle and owner_bundle in self._protected_bundle_ids:
            raise DesktopError(
                PROTECTED_TARGET,
                "refusing to act on CaberOS's own windows — consent, grant "
                "and approval controls are operator-only",
            )

    def _bundle_for_element(
        self, path: tuple[int, ...], window_id: int | None = None
    ) -> str | None:
        # Element paths are unique per window — resolve the owning app
        # through the window the action targets.
        for (pid, wid), elements in self._elements.items():
            if window_id is not None and wid != window_id:
                continue
            if any(el.path == path for el in elements):
                app = next((a for a in self.apps if a.pid == pid), None)
                return app.bundle_id if app else None
        return None

    def _bundle_at_point(self, x: float, y: float, window_id: int | None) -> str | None:
        candidates = []
        for a in self.apps:
            for w in a.windows:
                if window_id is not None and w.window_id != window_id:
                    continue
                if w.x <= x <= w.x + w.width and w.y <= y <= w.y + w.height:
                    candidates.append((a, w))
        if len(candidates) != 1:
            # Ambiguous or no hit — fail closed when protection is armed.
            return "<ambiguous>" if self._protected_bundle_ids else None
        return candidates[0][0].bundle_id

    def _mutate_first_element(self) -> None:
        for elements in self._elements.values():
            if elements:
                elements[0] = DesktopElement(
                    path=elements[0].path,
                    role=elements[0].role,
                    title="mutated",
                    x=elements[0].x + 50,
                    y=elements[0].y,
                    width=elements[0].width,
                    height=elements[0].height,
                    actions=elements[0].actions,
                )
                return
