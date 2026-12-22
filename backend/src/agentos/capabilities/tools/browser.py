"""Browser capabilities — the agent-facing surface of the Browser module.

Five verbs per the W4 plan: open / observe / act / extract / close.
Observations are bounded semantic projections, never raw HTML; actions
return post-action deltas so one act never costs a redundant observe.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...browser.cdp import BrowserError, BrowserSession
from ...browser.registry import browser_registry

_MAX_EXTRACT_CHARS = 20_000


def _ids(kwargs: dict[str, Any]) -> tuple[str, str | None, str]:
    return kwargs["agent_id"], kwargs.get("session_id"), kwargs["run_id"]


async def _persist_browser_source(url: str, title: str, kwargs: dict[str, Any]) -> None:
    """Persist a URL the browser actually landed on as a citable source."""
    from sqlalchemy import func, select

    from ...models.web_source import WebSource

    db = kwargs.get("db")
    run_id = kwargs.get("run_id")
    if not db or not run_id or not url:
        return

    async def _write() -> None:
        exists = await db.scalar(
            select(WebSource.id).where(WebSource.run_id == run_id, WebSource.url == url)
        )
        if exists is None:
            rank = (
                await db.scalar(select(func.count(WebSource.id)).where(WebSource.run_id == run_id))
                or 0
            ) + 1
            db.add(WebSource(run_id=run_id, url=url, title=title, excerpt="", rank=rank))
            await db.flush()

    db_lock = kwargs.get("db_lock")
    if db_lock is not None:
        async with db_lock:
            await _write()
    else:

        async def _persist() -> None:
            # _write re-checks the dedup select, so a lock retry can't
            # double-insert the WebSource row.
            await _write()
            await db.commit()

        from ...db import retry_locked_transaction

        await retry_locked_transaction(_persist, db, "record browser source")


def _observation_url(text: str) -> tuple[str, str]:
    """Pull url/title out of a serialized Observation first line pair."""
    url = title = ""
    for line in text.splitlines()[:2]:
        if line.startswith("url: "):
            url = line[5:].strip()
        elif line.startswith("title: "):
            title = line[7:].strip()
    return url, title


def _delta_url(text: str) -> str:
    """Pull the post-navigation URL out of an act delta ('url: old -> new')."""
    for line in text.splitlines():
        if line.startswith("url: ") and " -> " in line:
            return line.split(" -> ", 1)[1].strip()
    return ""


async def browser_open(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    agent_id, session_id, run_id = _ids(kwargs)
    url = args["url"]
    research = args.get("mode") == "research"
    ws = kwargs.get("workspace_path")
    staging = Path(ws) / "downloads" if ws else None

    # Scheduled/heartbeat runs must never pop a surprise window (plan:
    # "scheduled work never opens surprise windows"). Refuse honestly —
    # the agent can proceed headless or ask the user via agent_ask_user.
    if args.get("visible") and kwargs.get("trigger", "user_message") != "user_message":
        # The operator can't see a headless refusal — surface it so a human
        # can take over the browser session (W9). Once per run.
        try:
            from ...db import async_session_factory, retry_locked_transaction
            from ...notifications import create_notification

            async with async_session_factory() as ndb:

                async def _notify() -> None:
                    await create_notification(
                        ndb,
                        notification_type="browser_takeover_required",
                        severity="warning",
                        title="Browser takeover requested",
                        message=(
                            f"A background run asked for a visible browser at {url} "
                            "— it needs an interactive run to continue (login, "
                            "captcha, or manual steps). Open the agent's chat and "
                            "ask it to open the browser visibly."
                        ),
                        action_path=f"/agents/{kwargs.get('agent_id')}/chat",
                        entity_id=kwargs.get("run_id"),
                        entity_type="run",
                        agent_id=kwargs.get("agent_id"),
                        event_id=f"browser_takeover:{kwargs.get('run_id')}",
                    )
                    await ndb.commit()

                await retry_locked_transaction(_notify, ndb, "browser takeover notification")
        except Exception:
            pass

        return {
            "status": "visible_refused",
            "detail": (
                "visible browser sessions require an interactive run — "
                "open headless or ask the user to take over explicitly"
            ),
        }

    allowed: list[str] | None = None
    profile_name = args.get("profile")
    if profile_name:
        import json

        from sqlalchemy import select

        from ...models.browser_profile import BrowserProfile

        row = (
            await kwargs["db"].execute(
                select(BrowserProfile).where(BrowserProfile.name == profile_name)
            )
        ).scalar_one_or_none()
        if row is None:
            names = (await kwargs["db"].execute(select(BrowserProfile.name))).scalars().all()
            available = ", ".join(sorted(names)) or "none"
            return {
                "status": "profile_not_found",
                "detail": (
                    f"no browser profile named '{profile_name}' (available: {available}) — "
                    "omit the profile arg for a fresh isolated session"
                ),
            }
        allowed = json.loads(row.allowed_domains or "[]") or None

    try:
        _, result = await browser_registry.get_or_open(
            url,
            agent_id=agent_id,
            session_id=session_id,
            run_id=run_id,
            research=research,
            staging_dir=staging,
            profile=profile_name,
            allowed_domains=allowed,
            visible=bool(args.get("visible")),
        )
    except BrowserError as e:
        if str(e).startswith("runtime_unavailable"):
            return {"status": "runtime_unavailable", "detail": str(e)}
        raise
    url, title = _observation_url(result)
    await _persist_browser_source(url, title, kwargs)
    return {"observation": result}


async def browser_observe(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    agent_id, session_id, run_id = _ids(kwargs)
    async with browser_registry.owned(run_id, agent_id, session_id) as session:
        return await _observe(session, args, kwargs)


async def _observe(
    session: BrowserSession, args: dict[str, Any], kwargs: dict[str, Any]
) -> dict[str, Any]:
    tabs = await session.list_tabs()
    if args.get("tabs_only"):
        return {"tabs": tabs}

    if args.get("visual"):
        # On-demand visual observation (plan: screenshots are stored as
        # traceable artifacts, pixels never inline in tool output; the image
        # reaches the model only via _model_content on vision-capable models).
        import base64
        import time
        from pathlib import Path

        png = await session.screenshot()
        shot_dir = Path(kwargs["workspace_path"]) / "artifacts" / "browser"
        shot_dir.mkdir(parents=True, exist_ok=True)
        path = shot_dir / f"shot-{int(time.time())}.png"
        path.write_bytes(png)
        rel = path.relative_to(kwargs["workspace_path"])
        result: dict[str, Any] = {
            "screenshot": str(rel),
            "bytes": len(png),
            "tabs": tabs,
        }
        if kwargs.get("supports_vision"):
            result["_model_content"] = [
                {"type": "text", "text": f"Page screenshot saved to {rel}"},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{base64.b64encode(png).decode()}"},
                },
            ]
        else:
            result["note"] = "saved to workspace; model lacks vision — not sent inline"
        return result

    obs = await session.observe(scope=args.get("scope"))
    out: dict[str, Any] = {"observation": obs.serialize(), "tabs": tabs}
    if session.downloads:
        out["downloads"] = [f"downloads/{d['filename']}" for d in session.downloads]
    if session.blocked_navigations:
        out["blocked_navigations"] = list(session.blocked_navigations)
    return out


async def browser_act(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    agent_id, session_id, run_id = _ids(kwargs)
    async with browser_registry.owned(run_id, agent_id, session_id) as session:
        return await _act(session, args, kwargs)


async def _act(
    session: BrowserSession, args: dict[str, Any], kwargs: dict[str, Any]
) -> dict[str, Any]:
    # Domain-scope widening: an out-of-scope navigation was blocked by the
    # profile's domain policy. Retrying with allow_domain=True widens the
    # session scope — the operator's approval of this call is the decision.
    if args["action"] in ("navigate", "new_tab") and args.get("allow_domain"):
        session.allow_domain_for(args.get("value") or args.get("target") or "")
    delta = await session.act(
        action=args["action"],
        ref=args.get("target", ""),
        value=args.get("value"),
    )
    if landed := _delta_url(delta) or _observation_url(delta)[0]:
        await _persist_browser_source(landed, "", kwargs)
    out: dict[str, Any] = {"delta": delta}
    if args["action"] in ("new_tab", "switch_tab", "close_tab"):
        out["tabs"] = await session.list_tabs()
    if session.blocked_navigations:
        out["blocked_navigations"] = list(session.blocked_navigations)
    return out


async def browser_extract(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    agent_id, session_id, run_id = _ids(kwargs)
    async with browser_registry.owned(run_id, agent_id, session_id) as session:
        return await _extract(session, args, kwargs)


async def _extract(
    session: BrowserSession, args: dict[str, Any], kwargs: dict[str, Any]
) -> dict[str, Any]:
    data = await session.extract(args["expression"])
    ws = kwargs.get("workspace_path")

    # Large extracts are staged as workspace artifacts with a bounded
    # preview — never dumped wholesale into context (plan: extract staging).
    if len(data) > _MAX_EXTRACT_CHARS and ws:
        import time

        out_dir = Path(ws) / "artifacts" / "browser"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"extract-{int(time.time())}.json"
        path.write_text(data)
        return {
            "staged": str(path.relative_to(ws)),
            "bytes": len(data),
            "preview": data[:_MAX_EXTRACT_CHARS],
            "truncated": True,
            "note": "full result written to workspace — read_file for the rest",
        }
    truncated = len(data) > _MAX_EXTRACT_CHARS
    return {
        "data": data[:_MAX_EXTRACT_CHARS],
        **({"truncated": True} if truncated else {}),
    }


async def browser_close(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    agent_id, session_id, run_id = _ids(kwargs)
    closed = await browser_registry.close_owned(run_id, agent_id, session_id)
    return {"closed": closed}
