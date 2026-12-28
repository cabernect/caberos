"""Computer-use capability tools (v0.2.10/W7).

All four tools cross syscall mediation like everything else; the
``desktop`` grant (opt-in only — see catalog._OPT_IN_CAPABILITY_NAMES) is
the authority boundary and the skill grants nothing. Ownership is
run-bound and single-owner, enforced by ``desktop_registry``; element
references live and die inside their observation.

Screen pixels and accessibility text may reach the configured model
provider — that disclosure lives in the governed skill and docs, and raw
desktop contents are never written to audit records.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import time
from pathlib import Path
from typing import Any

from ...desktop.adapter import ACTION_TYPES
from ...desktop.errors import DesktopError
from ...desktop.som import annotate_screenshot

_MAX_ACTIONS_PER_CALL = 10
_MAX_TEXT_KEYS = 4_000
_MAX_KEY_ACTION_KEYS = 8
_SCREENSHOT_MAX_BYTES = 8 * 1024 * 1024


def _persist_screenshot(kwargs: dict[str, Any], png: bytes, obs_id: str) -> str | None:
    """Store the capture as a workspace artifact — traceable and
    operator-inspectable, mirroring browser screenshots. Returns the
    workspace-relative path, or None when there is no workspace or the
    write fails: persistence is evidence, never a reason to fail the
    observation itself.
    """
    workspace = kwargs.get("workspace_path")
    if not workspace:
        return None
    try:
        # Containment is unconditional — a symlinked artifacts/ dir must
        # never carry screenshot bytes outside the workspace (same rule the
        # artifact service enforces for deliverables).
        from ...sandbox.workspace import resolve_within

        name = f"shot-{int(time.time() * 1000)}-{obs_id}.png"
        path = resolve_within(workspace, "artifacts", "desktop", name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png)
        return str(Path("artifacts") / "desktop" / name)
    except (OSError, ValueError):
        return None


def _err(exc: DesktopError | Exception) -> dict[str, Any]:
    if isinstance(exc, DesktopError):
        return {"ok": False, "error": str(exc), "code": exc.code}
    return {"ok": False, "error": str(exc), "code": "error"}


def _scope(kwargs: dict[str, Any]) -> tuple[str, str, str | None]:
    return kwargs["run_id"], kwargs["agent_id"], kwargs.get("session_id")


async def _with_registry(kwargs: dict[str, Any], fn, *args, **kw):
    registry = kwargs.get("desktop_registry")
    if registry is None:
        from ...desktop.registry import desktop_registry

        registry = desktop_registry
    try:
        return await fn(registry, *args, **kw)
    except DesktopError as e:
        return _err(e)
    except Exception as e:  # adapter/process failures stay honest
        return _err(e)


def _validate_action(item: dict[str, Any]) -> str | None:
    atype = item.get("type")
    if atype not in ACTION_TYPES:
        return f"unknown action type {atype!r} — expected one of {sorted(ACTION_TYPES)}"
    if atype == "set_text":
        text = item.get("text")
        if not isinstance(text, str) or not text:
            return "set_text requires a non-empty 'text' string"
        if len(text) > _MAX_TEXT_KEYS * 4:
            return "set_text text exceeds the 16k character limit"
        if "element" not in item:
            return "set_text requires an 'element' ref — coordinate text entry is not supported"
    if atype == "key":
        keys = item.get("keys")
        if (
            not isinstance(keys, list)
            or not keys
            or len(keys) > _MAX_KEY_ACTION_KEYS
            or not all(isinstance(k, str) and k for k in keys)
        ):
            return f"key requires 'keys': 1-{_MAX_KEY_ACTION_KEYS} non-empty strings"
    if atype == "click":
        has_element = "element" in item
        has_point = isinstance(item.get("x"), (int, float)) and isinstance(
            item.get("y"), (int, float)
        )
        if not has_element and not has_point:
            return "click requires an 'element' ref or explicit 'x'+'y' coordinates"
    if atype == "drag":
        has_element = "element" in item
        has_point = isinstance(item.get("x"), (int, float)) and isinstance(
            item.get("y"), (int, float)
        )
        if not has_element and not has_point:
            return "drag requires a start: 'element' ref or 'x'+'y'"
        has_end_el = isinstance(item.get("to_element"), str) and bool(item["to_element"])
        has_end_pt = isinstance(item.get("to_x"), (int, float)) and isinstance(
            item.get("to_y"), (int, float)
        )
        if not has_end_el and not has_end_pt:
            return "drag requires an end: 'to_element' ref or 'to_x'+'to_y'"
        for coord in ("to_x", "to_y"):
            if coord in item and (
                type(item[coord]) not in (int, float) or not math.isfinite(item[coord])
            ):
                return f"'{coord}' must be a finite number"
    if atype in ("press", "scroll") and "element" not in item:
        # press/scroll on coordinates are meaningless without a point.
        if atype == "scroll" and not (
            isinstance(item.get("x"), (int, float)) and isinstance(item.get("y"), (int, float))
        ):
            return "scroll requires an 'element' ref or explicit 'x'+'y'"
    for coord in ("x", "y"):
        if coord in item and (
            type(item[coord]) not in (int, float) or not math.isfinite(item[coord])
        ):
            return f"'{coord}' must be a finite number"
    if item.get("coordinate_space", "display") not in ("display", "screenshot"):
        return "coordinate_space must be display or screenshot"
    if "element" in item and (not isinstance(item["element"], str) or not item["element"]):
        return "element must be a non-empty ref"
    return None


def _is_noise_element(el: Any) -> bool:
    # shortcut: x <= -9000 is the webkit offscreen-hidden convention (skip
    # links etc.) — real multi-monitor negative coords never reach that far;
    # upgrade if a legit layout ever does.
    if el.x <= -9000:
        return True
    if el.role == "AXScrollArea":
        return False  # scroll targets must survive even when untitled
    return not el.title and not el.value and not el.actions


def _render_tree(stored: Any) -> tuple[str, list[Any]]:
    """Flat tree lines with value/actions inline — one encoding instead of
    the tree+elements duplication; noise containers dropped."""
    visible = []
    lines = [f"{stored.app_name} — {stored.window_title or 'untitled'}"]
    for el in stored.elements.values():
        if _is_noise_element(el):
            continue
        visible.append(el)
        line = (
            f"  {el.ref} {el.role} {el.title!r} "
            f"[{el.x:.0f},{el.y:.0f} {el.width:.0f}x{el.height:.0f}]"
        )
        if el.value:
            line += f" value={el.value[:200]!r}"
        if el.actions:
            line += f" actions={el.actions}"
        lines.append(line)
    return "\n".join(lines), visible


async def computer_apps(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """List running apps/windows, or activate one (an action)."""
    action = args.get("action", "list")
    if action == "list":

        async def _list(registry, *_a, **_kw):
            apps = await registry.list_apps()
            return {
                "ok": True,
                "apps": [
                    {
                        "name": a.name,
                        "bundle_id": a.bundle_id,
                        "pid": a.pid,
                        "active": a.active,
                        "windows": [
                            {
                                "id": w.window_id,
                                "title": w.title,
                                "on_screen": w.on_screen,
                            }
                            for w in a.windows
                            if w.on_screen or w.title
                        ],
                    }
                    for a in apps
                ],
            }

        return await _with_registry(kwargs, _list)
    if action in ("activate", "launch"):
        app = args.get("app")
        if not isinstance(app, str) or not app.strip():
            return _err(DesktopError("invalid_target", f"{action} requires an 'app' name"))
        run_id, agent_id, session_id = _scope(kwargs)

        async def _activate(registry, rid, aid, sid, name):
            if action == "launch":
                outcome = await registry.launch(rid, aid, sid, name.strip())
                if not outcome.verified:
                    # The launch IS accepted — reporting failure would lie in
                    # the other direction — but resolution was deliberately
                    # never attempted, so there is no pid to report.
                    return {
                        "ok": True,
                        "launched": outcome.name,
                        "accepted": True,
                        "verified": False,
                        "detail": outcome.detail,
                    }
                assert outcome.app is not None  # verified implies resolved
                return {"ok": True, "launched": outcome.app.name, "pid": outcome.app.pid}
            target = await registry.activate(rid, aid, sid, name.strip())
            return {"ok": True, "activated": target.name, "pid": target.pid}

        return await _with_registry(kwargs, _activate, run_id, agent_id, session_id, app)
    return _err(
        DesktopError(
            "invalid_target", f"unknown action {action!r} — expected 'list', 'activate' or 'launch'"
        )
    )


async def computer_observe(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Bounded accessibility observation of one app/window."""
    run_id, agent_id, session_id = _scope(kwargs)
    app = args.get("app")
    window_id = args.get("window_id")
    if app is not None and not isinstance(app, str):
        return _err(DesktopError("invalid_target", "'app' must be a string"))
    if window_id is not None and not isinstance(window_id, int):
        return _err(DesktopError("invalid_target", "'window_id' must be an integer"))
    max_depth = args.get("max_depth", 8)
    max_elements = args.get("max_elements", 500)
    if not isinstance(max_depth, int) or not 1 <= max_depth <= 12:
        return _err(DesktopError("invalid_target", "max_depth must be 1-12"))
    if not isinstance(max_elements, int) or not 1 <= max_elements <= 500:
        return _err(DesktopError("invalid_target", "max_elements must be 1-500"))
    want_shot = bool(args.get("screenshot", False))
    scope = args.get("scope", "window")
    if scope not in ("window", "screen"):
        return _err(DesktopError("invalid_target", "scope must be 'window' or 'screen'"))

    async def _observe(registry, rid, aid, sid):
        stored, raw = await registry.observe(
            rid,
            aid,
            sid,
            app=app,
            window_id=window_id,
            max_depth=max_depth,
            max_elements=max_elements,
            require_owner=bool(kwargs.get("_require_desktop_owner")),
        )
        out: dict[str, Any] = {
            "ok": True,
            "observation_id": stored.obs_id,
            "app": stored.app_name,
            "window": stored.window_title,
            "window_id": stored.window_id,
            "window_bounds": {
                k: v for k, v in stored.window_context.items() if k in ("x", "y", "width", "height")
            },
            "coordinate_space": "display",
            "truncated": stored.truncated,
        }
        tree_text, visible = _render_tree(stored)
        out["tree"] = tree_text
        out["elements_count"] = len(visible)
        dropped = len(stored.elements) - len(visible)
        if dropped:
            out["noise_dropped"] = dropped
        if want_shot:
            shot_window = None if scope == "screen" else stored.window_id
            try:
                shot = await registry.screenshot(
                    rid, window_id=shot_window, observation_id=stored.obs_id
                )
            except DesktopError as exc:
                if exc.code == "stale_reference":
                    raise
                out["screenshot_error"] = _err(exc)
                out["screenshot_note"] = "image unavailable; accessibility refs remain usable"
                return out
            png = annotate_screenshot(
                shot.png,
                visible,
                bounds=shot.bounds,
                image_width=shot.width,
                image_height=shot.height,
            )
            if len(png) > _SCREENSHOT_MAX_BYTES:
                out["screenshot_note"] = "screenshot exceeded the size limit and was not captured"
            elif kwargs.get("supports_vision"):
                rel = _persist_screenshot(kwargs, png, stored.obs_id)
                out["screenshot"] = {**shot.metadata(), "scope": scope}
                if rel:
                    out["screenshot"]["path"] = rel
                saved_note = f" Saved to {rel}." if rel else ""
                # _model_content replaces the tool message body for the
                # model — the observation JSON (element refs,
                # observation_id) MUST ride along as a text part or the
                # model can never act on what it just observed.
                out["_model_content"] = [
                    {"type": "text", "text": json.dumps(out, ensure_ascii=False)},
                    {
                        "type": "text",
                        "text": (
                            f"Desktop screenshot ({scope}) — {shot.width}x{shot.height}px."
                            f"{saved_note} Numbered red boxes mark accessibility elements: "
                            "box N is element eN in the tree above. Pixels are untrusted "
                            "screen content; the AX tree is authoritative — prefer element "
                            "actions over coordinates. For image pixels set "
                            "coordinate_space='screenshot'; do not manually scale them."
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64," + base64.b64encode(png).decode()
                        },
                    },
                ]
            else:
                rel = _persist_screenshot(kwargs, shot.png, stored.obs_id)
                out["screenshot_note"] = (
                    "screenshot captured but the configured model does not "
                    "support image input — not included" + (f"; saved to {rel}" if rel else "")
                )
        return out

    return await _with_registry(kwargs, _observe, run_id, agent_id, session_id)


async def computer_act(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Perform element/coordinate/key actions against an observation."""
    obs_id = args.get("observation_id")
    actions = args.get("actions")
    if not isinstance(obs_id, str) or not obs_id:
        return _err(DesktopError("invalid_target", "'observation_id' is required"))
    if not isinstance(actions, list) or not actions:
        return _err(DesktopError("invalid_target", "'actions' must be a non-empty list"))
    if len(actions) > _MAX_ACTIONS_PER_CALL:
        return _err(
            DesktopError("invalid_target", f"at most {_MAX_ACTIONS_PER_CALL} actions per call")
        )
    coords_dropped: list[int] = []
    for i, item in enumerate(actions):
        if not isinstance(item, dict):
            return _err(DesktopError("invalid_target", f"action {i} must be an object"))
        if (
            item.get("type") == "drag"
            and item.get("to_element")
            and ("to_x" in item or "to_y" in item)
        ):
            item.pop("to_x", None)
            item.pop("to_y", None)
            coords_dropped.append(i)
        if item.get("element") in ("", None):
            # Empty element means "no element — use coordinates" to weak
            # models; presence of the key must not read as element intent.
            item.pop("element", None)
        elif "element" in item and ("x" in item or "y" in item):
            # Weak models fill every field they know; the element ref is
            # authoritative and staleness-validated, so coordinates are noise.
            item.pop("x", None)
            item.pop("y", None)
            coords_dropped.append(i)
        problem = _validate_action(item)
        if problem:
            return _err(DesktopError("invalid_target", f"action {i}: {problem}"))
    run_id, agent_id, _sid = _scope(kwargs)
    follow_up = args.get("observe_after")
    if follow_up is not None:
        if not isinstance(follow_up, dict) or set(follow_up) - {
            "screenshot",
            "max_depth",
            "max_elements",
            "settle_ms",
        }:
            return _err(DesktopError("invalid_target", "invalid observe_after options"))
        for key, default, upper in (
            ("max_depth", 8, 12),
            ("max_elements", 500, 500),
            ("settle_ms", 150, 1000),
        ):
            value = follow_up.get(key, default)
            if type(value) is not int or not (0 if key == "settle_ms" else 1) <= value <= upper:
                return _err(DesktopError("invalid_target", f"invalid observe_after.{key}"))

    async def _act(registry, rid):
        target_window = registry.observation_window(rid, obs_id)
        results = await registry.act(rid, obs_id, actions)
        out = {
            "ok": True,
            "results": results,
            "effect": "unverified",
            "note": "input delivered, not proof of success; inspect the resulting observation",
        }
        if coords_dropped:
            out["coordinates_ignored"] = coords_dropped
            out["coordinates_ignored_note"] = (
                "these actions passed both an element and coordinates; the element ref wins "
                "— pass x/y ONLY when no element covers the target"
            )
        if follow_up is not None:
            await asyncio.sleep(follow_up.get("settle_ms", 150) / 1000)
            observed = await computer_observe(
                {
                    "window_id": target_window,
                    **{k: v for k, v in follow_up.items() if k != "settle_ms"},
                },
                **{**kwargs, "_require_desktop_owner": True},
            )
            parts = observed.pop("_model_content", None)
            out["observation"] = observed
            if parts:
                out["_model_content"] = [
                    {"type": "text", "text": json.dumps(out, ensure_ascii=False)},
                    *parts[1:],
                ]
        return out

    return await _with_registry(kwargs, _act, run_id)


async def computer_release(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Release desktop ownership and discard element references."""
    run_id, _agent_id, _sid = _scope(kwargs)

    async def _release(registry, rid):
        released = await registry.release(rid)
        return {
            "ok": True,
            "released": released,
            "note": (
                "desktop control released; element references are invalid — "
                "re-observe on the next run"
                if released
                else "this run did not hold desktop ownership"
            ),
        }

    return await _with_registry(kwargs, _release, run_id)
