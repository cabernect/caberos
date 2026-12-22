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
import itertools
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .adapter import DesktopAdapter, DesktopApp, DesktopObservation
from .errors import (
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
        """End ownership + invalidate references. Safe to call repeatedly."""
        async with self._op_lock:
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
        """Session close sweeps any ownership held under it."""
        async with self._op_lock:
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
                )
                for i, el in enumerate(obs.elements, 1)
            },
            text=obs.text[:MAX_TEXT_CHARS],
            truncated=obs.truncated,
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
    ) -> tuple[_Observation, DesktopObservation]:
        async with self._op_lock:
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

    async def screenshot(self, run_id: str, *, window_id: int | None) -> tuple[bytes, int, int]:
        """Owner-scoped capture; callers decide model delivery."""
        async with self._op_lock:
            if self._owner is None or self._owner.run_id != run_id:
                raise DesktopError(UNAVAILABLE, "desktop control is not held by this run")
            return await self._get_adapter().screenshot(window_id=window_id)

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
            results: list[dict[str, Any]] = []
            for item in actions:
                element = None
                if item.get("element") is not None:
                    element = self._resolve_element(obs, item["element"])
                result = await adapter.act(
                    element_path=element.path if element else None,
                    fingerprint=element.fingerprint if element else None,
                    x=item.get("x"),
                    y=item.get("y"),
                    window_id=item.get("window_id", obs.window_id),
                    action={
                        "type": item["type"],
                        **{
                            k: v
                            for k, v in item.items()
                            if k not in ("element", "x", "y", "window_id", "type")
                        },
                    },
                )
                results.append(result)
            return results

    async def release(self, run_id: str) -> bool:
        return await self.release_for_run(run_id)


desktop_registry = DesktopRegistry()
