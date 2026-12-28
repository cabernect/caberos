"""Desktop adapter contract — the seam between the registry and native code.

Both the real helper (:mod:`helper`) and the test/dev fixture
(:mod:`fixture`) implement this interface. Element references are *paths*
(child-index routes from the application root) plus a fingerprint
(role/title/frame); the adapter re-resolves the path at act time and
rejects the action when the target changed — stale references never act
on whatever now sits at the old coordinates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class DesktopWindow:
    window_id: int
    title: str
    x: float
    y: float
    width: float
    height: float
    on_screen: bool = True


@dataclass
class DesktopApp:
    pid: int
    name: str
    bundle_id: str | None
    active: bool = False
    windows: list[DesktopWindow] = field(default_factory=list)


@dataclass
class LaunchOutcome:
    """Result of a launch request. An accepted launch is undispatchable once
    open(1) succeeds — interruption after that point cannot cancel it, only
    cut verification short. `verified=False` means the application may be
    starting but nobody confirmed it, and `app` stays None because resolving
    it was never (and must never be) attempted for released ownership.
    """

    name: str
    app: DesktopApp | None
    verified: bool
    detail: str | None = None


@dataclass
class DesktopElement:
    """One addressable accessibility element inside an observation."""

    path: tuple[int, ...]
    role: str
    title: str = ""
    value: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0
    actions: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "title": self.title[:120],
            "x": self.x,
            "y": self.y,
            "w": self.width,
            "h": self.height,
        }


@dataclass
class DesktopObservation:
    app_pid: int
    app_name: str
    bundle_id: str | None
    window_id: int
    window_title: str
    elements: list[DesktopElement]
    truncated: bool = False
    text: str = ""  # bounded serialized tree for the model
    window_frame: DesktopWindow | None = None


@dataclass
class DesktopScreenshot:
    """Transient pixels and their exact global desktop-point bounds."""

    png: bytes = field(repr=False)
    width: int
    height: int
    bounds: dict[str, float]

    def metadata(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "bounds": dict(self.bounds),
            "coordinate_space": "screenshot",
        }


# Action verbs the adapter understands. Element actions resolve ``path``;
# coordinate actions carry ``x``/``y`` (+ optional ``window_id``); ``key``
# carries ``keys``. The adapter enforces protected surfaces for ALL of
# them — element, coordinate and keyboard paths alike.
ACTION_TYPES = frozenset({"press", "set_text", "scroll", "key", "click", "drag"})


class DesktopAdapter(Protocol):
    """Native desktop backend. All methods raise DesktopError."""

    async def permissions(self) -> dict[str, str]:
        """TCC/OS permission status: accessibility, screen_recording."""
        ...

    async def list_apps(self) -> list[DesktopApp]:
        """Running apps with their windows (read-only)."""
        ...

    async def activate(self, app: str) -> DesktopApp:
        """Bring an app to the front — an action, not a read."""
        ...

    async def observe(
        self,
        *,
        app: str | None,
        window_id: int | None,
        max_depth: int,
        max_elements: int,
    ) -> DesktopObservation:
        """Bounded accessibility tree for one app/window."""
        ...

    async def screenshot(self, *, window_id: int | None) -> DesktopScreenshot:
        """In-memory PNG, pixel dimensions, and desktop-point bounds."""
        ...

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
        """Perform one validated action; returns a small result dict."""
        ...

    async def release_held_input(self) -> None:
        """Release any keys/buttons the adapter is holding (best effort)."""
        ...

    async def shutdown(self) -> None:
        """Tear down the adapter; idempotent."""
        ...
