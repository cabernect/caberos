"""DesktopRegistry — run-bound single-owner control of the desktop (D10).

One run owns the desktop at a time. Ownership is acquired lazily by the
first controlling call (``computer_observe``/``computer_act``/
``computer_apps activate``), serialized through one op lock, and released
on every terminal run outcome, session close, controller disconnect and
shutdown via :meth:`release_for_run` / :meth:`shutdown_all`.

Observations are scoped to their owning run: element refs (``e1``…)
resolve only inside the observation that minted them, expire with it,
and are re-validated against a fingerprint at act time — a changed
target fails stale instead of acting on the wrong element.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .adapter import (
    DesktopAdapter,
    DesktopApp,
    DesktopObservation,
    DesktopScreenshot,
    LaunchOutcome,
)
from .errors import (
    INVALID_TARGET,
    OWNERSHIP_CONFLICT,
    STALE_REFERENCE,
    UNAVAILABLE,
    DesktopError,
)

log = logging.getLogger("agentos.desktop")

MAX_OBSERVATIONS_PER_RUN = 8
MAX_ELEMENTS = 500
MAX_DEPTH = 12
OBSERVATION_TTL_S = 300.0
MAX_TEXT_CHARS = 50_000


@dataclass
class _Element:
    ref: str
    path: tuple[int, ...]
    role: str
    title: str
    value: str
    fingerprint: dict[str, Any]
    actions: list[str]
    # Geometry in desktop points at observe time — the observation IS this
    # snapshot; annotation and grounding must not re-resolve live positions.
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0


@dataclass
class _Observation:
    obs_id: str
    run_id: str
    app_name: str
    window_id: int
    window_title: str
    elements: dict[str, _Element]
    text: str
    truncated: bool
    window_context: dict[str, Any] = field(default_factory=dict)
    screenshot: dict[str, Any] | None = None
    image_digest: str = ""
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class _Ownership:
    run_id: str
    agent_id: str
    session_id: str | None
    acquired_at: float = field(default_factory=time.time)


class DesktopRegistry:
    def __init__(self, adapter: DesktopAdapter | None = None) -> None:
        self._adapter: DesktopAdapter | None = adapter
        self._owner: _Ownership | None = None
        self._observations: dict[str, _Observation] = {}
        self._obs_counter = itertools.count(1)
        self._op_lock = asyncio.Lock()
        self._last_action_state: dict[str, tuple[str, int]] = {}

    # -- adapter resolution --------------------------------------------------

    def _get_adapter(self) -> DesktopAdapter:
        if self._adapter is None:
            from .helper import HelperAdapter

            self._adapter = HelperAdapter()
        return self._adapter

    # -- ownership ------------------------------------------------------------

    def owner_run_id(self) -> str | None:
        return self._owner.run_id if self._owner else None

    def status(self) -> dict[str, Any]:
        """Cheap ownership snapshot for the operator indicator — never
        spawns the helper or touches the desktop."""
        from .helper import platform_supported

        owner = self._owner
        return {
            "supported": platform_supported(),
            "owner": (
                {
                    "run_id": owner.run_id,
                    "agent_id": owner.agent_id,
                    "session_id": owner.session_id,
                    "acquired_at": owner.acquired_at,
                }
                if owner is not None
                else None
            ),
        }

    def _require_owner(self, run_id: str, agent_id: str) -> _Ownership:
        if self._owner is None:
            self._owner = _Ownership(run_id=run_id, agent_id=agent_id, session_id=None)
            return self._owner
        if self._owner.run_id != run_id:
            raise DesktopError(
                OWNERSHIP_CONFLICT,
                "the desktop is currently controlled by another run — "
                "desktop control is single-owner; try again after it finishes",
            )
        return self._owner

    async def acquire(self, run_id: str, agent_id: str, session_id: str | None = None) -> None:
        """Take ownership if free; idempotent for the current owner."""
        async with self._op_lock:
            owner = self._require_owner(run_id, agent_id)
            owner.session_id = session_id

    async def release_for_run(self, run_id: str) -> bool:
        """End ownership + invalidate references. Safe to call repeatedly.

        Stop semantics: ownership is cleared and the adapter is told to
        release/interrupt input WITHOUT waiting for the op lock — queuing
        behind the in-flight input it is meant to stop would make Stop
        useless. The check-and-clear is synchronous, so concurrent
        releasers still see exactly one effect; in-flight batches re-check
        ownership between items and never deliver further input.
        """
        if self._owner is None or self._owner.run_id != run_id:
            return False
        self._owner = None
        self._drop_observations(run_id)
        try:
            await self._get_adapter().release_held_input()
        except Exception:
            log.exception("desktop release_held_input failed for run %s", run_id)
        return True

    async def release_for_session(self, session_id: str) -> int:
        """Session close sweeps any ownership held under it. Same
        interruption ordering as release_for_run — never behind input."""
        if self._owner is None or self._owner.session_id != session_id:
            return 0
        run_id = self._owner.run_id
        self._owner = None
        self._drop_observations(run_id)
        try:
            await self._get_adapter().release_held_input()
        except Exception:
            log.exception("desktop release_held_input failed for session %s", session_id)
        return 1

    async def shutdown_all(self) -> None:
        async with self._op_lock:
            self._owner = None
            self._observations.clear()
        if self._adapter is not None:
            try:
                await self._adapter.shutdown()
            except Exception:
                log.exception("desktop adapter shutdown failed")

    def _drop_observations(self, run_id: str) -> None:
        self._last_action_state.pop(run_id, None)
        for obs_id, obs in list(self._observations.items()):
            if obs.run_id == run_id:
                del self._observations[obs_id]

    # -- observations ---------------------------------------------------------

    def _store_observation(self, run_id: str, obs: DesktopObservation) -> _Observation:
        now = time.monotonic()
        # Evict expired observations first.
        for obs_id, old in list(self._observations.items()):
            if now - old.created_at > OBSERVATION_TTL_S:
                del self._observations[obs_id]
        run_obs = [o for o in self._observations.values() if o.run_id == run_id]
        for old in run_obs[: max(0, len(run_obs) - MAX_OBSERVATIONS_PER_RUN + 1)]:
            self._observations.pop(old.obs_id, None)
        stored = _Observation(
            obs_id=f"obs_{next(self._obs_counter)}",
            run_id=run_id,
            app_name=obs.app_name,
            window_id=obs.window_id,
            window_title=obs.window_title,
            elements={
                f"e{i}": _Element(
                    ref=f"e{i}",
                    path=el.path,
                    role=el.role,
                    title=el.title,
                    value=el.value,
                    fingerprint=el.fingerprint,
                    actions=list(el.actions),
                    x=el.x,
                    y=el.y,
                    width=el.width,
                    height=el.height,
                )
                for i, el in enumerate(obs.elements, 1)
            },
            text=obs.text[:MAX_TEXT_CHARS],
            truncated=obs.truncated,
            window_context=(
                {
                    k: v
                    for k, v in asdict(obs.window_frame).items()
                    if k not in ("window_id", "on_screen")
                }
                | {"pid": obs.app_pid}
                if obs.window_frame
                else {}
            ),
        )
        self._observations[stored.obs_id] = stored
        return stored

    def _get_observation(self, run_id: str, obs_id: str) -> _Observation:
        obs = self._observations.get(obs_id)
        if obs is None or obs.run_id != run_id:
            raise DesktopError(
                STALE_REFERENCE,
                "unknown or expired observation — call computer_observe again",
            )
        if time.monotonic() - obs.created_at > OBSERVATION_TTL_S:
            self._observations.pop(obs_id, None)
            raise DesktopError(
                STALE_REFERENCE,
                "observation expired — call computer_observe again",
            )
        return obs

    def _resolve_element(self, obs: _Observation, ref: str) -> _Element:
        el = obs.elements.get(ref)
        if el is None:
            raise DesktopError(
                STALE_REFERENCE,
                f"unknown element ref {ref!r} — refs are valid only within "
                "their observation; re-observe to get fresh refs",
            )
        return el

    # -- operations -------------------------------------------------------------

    async def permissions(self) -> dict[str, str]:
        return await self._get_adapter().permissions()

    async def list_apps(self) -> list[DesktopApp]:
        return await self._get_adapter().list_apps()

    async def activate(
        self, run_id: str, agent_id: str, session_id: str | None, app: str
    ) -> DesktopApp:
        async with self._op_lock:
            self._require_owner(run_id, agent_id).session_id = session_id
            return await self._get_adapter().activate(app)

    async def launch(
        self, run_id: str, agent_id: str, session_id: str | None, app: str
    ) -> LaunchOutcome:
        async with self._op_lock:
            self._require_owner(run_id, agent_id).session_id = session_id
            adapter = self._get_adapter()
            launch = getattr(adapter, "launch", None)
            if launch is None:
                raise DesktopError(
                    UNAVAILABLE, "desktop helper does not support launch — rebuild it"
                )
            return await launch(app)

    async def observe(
        self,
        run_id: str,
        agent_id: str,
        session_id: str | None,
        *,
        app: str | None = None,
        window_id: int | None = None,
        max_depth: int = 8,
        max_elements: int = MAX_ELEMENTS,
        require_owner: bool = False,
    ) -> tuple[_Observation, DesktopObservation]:
        async with self._op_lock:
            if require_owner and self.owner_run_id() != run_id:
                raise DesktopError(UNAVAILABLE, "desktop ownership ended; follow-up read cancelled")
            self._require_owner(run_id, agent_id).session_id = session_id
            adapter = self._get_adapter()
            raw = await adapter.observe(
                app=app,
                window_id=window_id,
                max_depth=min(max_depth, MAX_DEPTH),
                max_elements=min(max_elements, MAX_ELEMENTS),
            )
            stored = self._store_observation(run_id, raw)
            return stored, raw

    async def screenshot(
        self, run_id: str, *, window_id: int | None, observation_id: str | None = None
    ) -> DesktopScreenshot:
        """Owner-scoped capture; callers decide model delivery."""
        async with self._op_lock:
            if self._owner is None or self._owner.run_id != run_id:
                raise DesktopError(UNAVAILABLE, "desktop control is not held by this run")
            shot = await self._get_adapter().screenshot(window_id=window_id)
            if observation_id is not None:
                obs = self._get_observation(run_id, observation_id)
                if window_id is not None and (
                    window_id != obs.window_id
                    or any(shot.bounds[k] != obs.window_context.get(k) for k in shot.bounds)
                ):
                    raise DesktopError(STALE_REFERENCE, "window moved during capture — re-observe")
                obs.screenshot = shot.metadata()
                obs.image_digest = hashlib.sha256(shot.png).hexdigest()
            return shot

    def observation_window(self, run_id: str, obs_id: str) -> int:
        return self._get_observation(run_id, obs_id).window_id

    async def act(
        self,
        run_id: str,
        obs_id: str,
        actions: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Execute a batch of actions against one observation's elements.

        Every action is re-validated against the stored observation before
        dispatch; the first stale/foreign ref aborts the rest of the batch.
        """
        async with self._op_lock:
            if self._owner is None or self._owner.run_id != run_id:
                raise DesktopError(UNAVAILABLE, "desktop control is not held by this run")
            obs = self._get_observation(run_id, obs_id)
            adapter = self._get_adapter()
            signature = hashlib.sha256(
                json.dumps(
                    [
                        obs.window_id,
                        obs.window_context,
                        obs.text,
                        obs.image_digest,
                        [[e.role, e.title, e.value, e.fingerprint] for e in obs.elements.values()],
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            previous, attempts = self._last_action_state.get(run_id, ("", 0))
            attempts = attempts if previous == signature else 0
            if attempts >= 3:
                raise DesktopError(
                    "no_observed_change",
                    "three action batches saw the same state; stop clicking, explain the "
                    "blocker and ask the operator. A fresh screenshot or more complete "
                    "accessibility observation may show a real change; do not loop or "
                    "switch to terminal input to bypass this.",
                )
            # Validate the complete batch before delivering its first input.
            prepared = []
            for item in actions:
                if item.get("window_id", obs.window_id) != obs.window_id:
                    raise DesktopError(
                        INVALID_TARGET, "actions cannot override the observed window"
                    )
                element = (
                    self._resolve_element(obs, item["element"])
                    if item.get("element") is not None
                    else None
                )

                def _convert_point(cx: Any, cy: Any, space: str) -> tuple[float, float]:
                    if not all(type(v) in (int, float) and math.isfinite(v) for v in (cx, cy)):
                        raise DesktopError(INVALID_TARGET, "coordinates must be finite numbers")
                    if space == "screenshot":
                        shot = obs.screenshot
                        if not shot or not (0 <= cx < shot["width"] and 0 <= cy < shot["height"]):
                            raise DesktopError(
                                INVALID_TARGET, "point requires this observation's screenshot"
                            )
                        b = shot["bounds"]
                        return (
                            b["x"] + cx * b["width"] / shot["width"],
                            b["y"] + cy * b["height"] / shot["height"],
                        )
                    if space != "display":
                        raise DesktopError(INVALID_TARGET, "unknown coordinate space")
                    return float(cx), float(cy)

                space = item.get("coordinate_space", "display")
                x, y = item.get("x"), item.get("y")
                if x is not None or y is not None:
                    x, y = _convert_point(x, y, space)
                # Drag end point: to_element resolves to the element's center
                # from THIS observation's geometry — dropping slightly stale is
                # harmless; grabbing the wrong start element is not (that one
                # stays live-validated helper-side).
                if item.get("type") == "drag":
                    to_ref = item.get("to_element")
                    if to_ref:
                        target = self._resolve_element(obs, to_ref)
                        item = {k: v for k, v in item.items() if k != "to_element"} | {
                            "to_x": target.x + target.width / 2,
                            "to_y": target.y + target.height / 2,
                        }
                    elif item.get("to_x") is not None or item.get("to_y") is not None:
                        ex, ey = _convert_point(item.get("to_x"), item.get("to_y"), space)
                        item = item | {"to_x": ex, "to_y": ey}
                prepared.append((item, element, x, y))
            results: list[dict[str, Any]] = []
            self._last_action_state[run_id] = (signature, attempts + 1)
            # Even a partial batch can change the UI. Never replay refs from
            # this window after input; a follow-up read mints new refs.
            for key, old in list(self._observations.items()):
                if old.run_id == run_id and old.window_id == obs.window_id:
                    del self._observations[key]
            for item, element, x, y in prepared:
                # Stop may land mid-batch (release no longer waits for this
                # loop): ownership is re-validated before every item so
                # input not yet started is never delivered after release.
                # The item already on the wire is invalidated native-side
                # by release_input's generation bump.
                if self._owner is None or self._owner.run_id != run_id:
                    raise DesktopError(
                        UNAVAILABLE,
                        "desktop ownership ended mid-batch — remaining input not delivered",
                    )
                result = await adapter.act(
                    element_path=element.path if element else None,
                    fingerprint=element.fingerprint if element else None,
                    x=x,
                    y=y,
                    window_id=obs.window_id,
                    expected_window=obs.window_context,
                    action={
                        "type": item["type"],
                        **{
                            k: v
                            for k, v in item.items()
                            if k
                            not in ("element", "x", "y", "window_id", "type", "coordinate_space")
                        },
                    },
                )
                results.append(result)
            return results

    async def release(self, run_id: str) -> bool:
        return await self.release_for_run(run_id)


desktop_registry = DesktopRegistry()
