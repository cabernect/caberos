"""Web capabilities — web_search and web_fetch.

web_search uses the ddgs package (free, no API key required).
web_fetch retrieves a URL and returns the text content.

Both are egress capabilities — they access the network, so they require approval
by default (the operator can disable this per-agent).
"""

import asyncio
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select

from ... import netpolicy
from ...models.web_source import WebSource
from ...providers.search import search_provider
from ...ssl_utils import SSL_CERT_PATH

# Extraction libraries — trafilatura for main-content → markdown,
# BeautifulSoup.get_text() as last resort when trafilatura is thin.
try:
    import trafilatura

    _TRAFILATURA_AVAILABLE = True
except ImportError:
    _TRAFILATURA_AVAILABLE = False


async def web_search(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Search the web (DDGS — free, no API key).

    Engine order/region/safesearch come from the resolved search.web tool
    binding (Settings → Tools); unconfigured uses the default cascade.

    Args:
        query: Search query
        max_results: Maximum number of results (default: 5)
    """
    query = args["query"]
    max_results = args.get("max_results", 5)

    binding = kwargs.get("tool_binding")
    if binding and binding.options.get("backend", "ddgs") != "ddgs":
        if not binding.ready or binding.provider is None:
            return {"error": "Search provider is not ready."}
        return await search_provider(
            binding.provider,
            query,
            max_results,
            options=binding.options,
        )

    # Frozen binding options injected by the mediator (validated server-side);
    # absent binding = built-in defaults (valid ddgs 9.x backend keys only).
    options = kwargs.get("tool_options") or {}
    engines = options.get("engines") or [
        "duckduckgo",
        "brave",
        "startpage",
        "yahoo",
        "mojeek",
        "wikipedia",
    ]
    region = options.get("region") or "wt-wt"
    safesearch = options.get("safesearch") or "moderate"

    try:
        from ddgs import DDGS

        def _sync_search() -> list[dict[str, str]]:
            with DDGS() as ddgs:
                # ddgs 9.x selects engines via backend=<name> (the old
                # engine= kwarg is silently swallowed — it landed in
                # **kwargs and made every attempt TypeError).
                for engine in engines:
                    try:
                        hits = list(
                            ddgs.text(
                                query,
                                max_results=max_results,
                                backend=engine,
                                region=region,
                                safesearch=safesearch,
                            )
                        )
                        if hits:
                            return hits
                    except Exception:
                        continue
                return []

        results = await asyncio.to_thread(_sync_search)
    except ImportError:
        # Fallback: raw HTML scraping (may hit captcha pages)
        return await _web_search_html(query, max_results)
    except Exception as e:
        # Fallback: try HTML scraping if the package fails
        fallback = await _web_search_html(query, max_results)
        if fallback.get("count", 0) > 0:
            return fallback
        return {"error": f"Search failed: {e}"}

    formatted: list[dict[str, str]] = []
    for r in results:
        formatted.append(
            {
                "title": r.get("title", ""),
                "url": r.get("href", r.get("url", "")),
                "snippet": r.get("body", r.get("snippet", "")),
            }
        )

    return {
        "query": query,
        "results": formatted,
        "count": len(formatted),
    }


async def _persist_fetched_source(url: str, title: str, text: str, kwargs: dict[str, Any]) -> None:
    """Persist a fetched page so the assistant response can cite it."""
    db = kwargs.get("db")
    run_id = kwargs.get("run_id")
    if not db or not run_id:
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
            db.add(
                WebSource(
                    run_id=run_id,
                    url=url,
                    title=title,
                    excerpt=text[:500],
                    rank=rank,
                )
            )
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

        await retry_locked_transaction(_persist, db, "record web source")


async def _web_search_html(query: str, max_results: int) -> dict[str, Any]:
    """Fallback: search DuckDuckGo via HTML scraping (may hit captcha)."""
    try:
        async with httpx.AsyncClient(
            timeout=15, follow_redirects=True, verify=SSL_CERT_PATH
        ) as client:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    )
                },
            )
            resp.raise_for_status()
    except httpx.HTTPError as e:
        return {"error": f"Search failed: {e}"}

    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict[str, str]] = []

    for block in soup.select(".result"):
        title_el = block.select_one(".result__title a")
        snippet_el = block.select_one(".result__snippet")
        if not title_el:
            continue
        title = title_el.get_text(strip=True)
        href = title_el.get("href", "")
        url_match = re.search(r"uddg=([^&]+)", href)
        url = (
            __import__("urllib.parse", fromlist=["unquote"]).unquote(url_match.group(1))
            if url_match
            else href
        )
        snippet = snippet_el.get_text(strip=True) if snippet_el else ""
        results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= max_results:
            break

    return {
        "query": query,
        "results": results,
        "count": len(results),
    }


# Hard context ceiling — system-controlled, not model-overridable.
# The model can request more via offset/has_more, but cannot exceed this.
_WEB_FETCH_HARD_CEILING = 50_000


def _extract_markdown(html: str) -> str:
    """Extract main content as markdown.

    Tries trafilatura first (best boilerplate removal), falls back to
    BeautifulSoup plain text when trafilatura returns thin.
    """
    # trafilatura — best for articles/blogs, removes nav/ads/footers.
    # Guard with try/except: in the PyInstaller bundle its settings.cfg data
    # file may be missing, making extract() raise — fall back to BeautifulSoup.
    if _TRAFILATURA_AVAILABLE:
        try:
            text = trafilatura.extract(html, output_format="markdown", include_comments=False)
        except Exception:
            text = None
        if text and len(text) > 100:
            return text

    # Last resort — BeautifulSoup plain text
    soup = BeautifulSoup(html, "html.parser")
    for script in soup(["script", "style"]):
        script.decompose()
    return soup.get_text(separator="\n", strip=True)


async def web_fetch(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Fetch a URL and return its text content.

    Args:
        url: The URL to fetch
        max_chars: Maximum characters to return (default: 8000, capped at hard ceiling)
        offset: Character offset to start reading from (default: 0)
    """
    url = args["url"]
    max_chars = args.get("max_chars", 8000)
    offset = args.get("offset", 0)

    # Cap max_chars at the hard ceiling — the model cannot exceed this
    max_chars = min(max_chars, _WEB_FETCH_HARD_CEILING)

    # Destination policy: http(s) only, no URL credentials, DNS answers checked
    # at connect time, every redirect hop re-validated, body bounded. Private
    # destinations require an operator allowlist entry (Settings → Network).
    try:
        final_url, resp, body = await netpolicy.policy_fetch(
            url,
            allowlist=netpolicy.private_allowlist(),
            timeout=20,
            headers={"User-Agent": "CaberOS/0.1 (local-first agent OS)"},
            verify=SSL_CERT_PATH,
        )
        resp.raise_for_status()
    except netpolicy.DestinationError as e:
        return {"error": f"Fetch blocked: {e}"}
    except httpx.HTTPError as e:
        return {"error": f"Fetch failed: {e}"}

    text_body = body.decode("utf-8", errors="replace")

    # Extract main content as markdown (system-controlled, not a model option).
    # Non-HTML responses (raw files, plain text, JSON) skip extraction entirely —
    # running trafilatura on non-HTML would corrupt the content.
    content_type = resp.headers.get("content-type", "")
    if "html" in content_type:
        soup = BeautifulSoup(text_body, "html.parser")
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        text = _extract_markdown(text_body)
    else:
        title = ""
        text = text_body

    # Persist the landed page (post-redirect URL) as a source — references are
    # visited URLs, not merely requested ones.
    await _persist_fetched_source(str(final_url), title, text, kwargs)

    # Apply offset and max_chars
    content = text[offset : offset + max_chars]
    has_more = (offset + len(content)) < len(text)

    return {
        "url": str(final_url),
        "content": content,
        "title": title,
        "offset": offset,
        "has_more": has_more,
        "total_chars": len(text),
    }
