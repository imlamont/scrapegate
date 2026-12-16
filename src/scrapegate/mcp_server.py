"""MCP tools (streamable HTTP at /mcp). Same service layer and key policy as REST."""

from __future__ import annotations

import math
from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer

from scrapegate.config import POLICIES, Policy
from scrapegate.router.engine import RoutingError
from scrapegate.schemas import CrawlRequest, MapRequest, ScrapeRequest, SearchRequest

mcp = MCPServer(
    "scrapegate",
    instructions="Web search, page scraping, site mapping and crawling through a self-hosted gateway. "
                 "web_search is the quick default; scrape_url returns a page as markdown.",
)
_state: dict[str, Any] = {}  # {"service": Service}, set by main.py at startup


def _caller(ctx: Context) -> tuple[str | None, Policy]:
    try:
        req = ctx.request_context.request
        state = req.state  # starlette Request
        return getattr(state, "key_name", None), getattr(state, "policy", POLICIES["free"])
    except Exception:
        return None, POLICIES["free"]  # fail safe: unknown callers get the free policy


def _svc():
    return _state["service"]


def _err(e: RoutingError) -> str:
    tried = "; ".join(f"{'L%d ' % a.level if a.level is not None else ''}{a.provider}: {a.reason}"
                      for a in e.attempts if a.reason)
    wait = f" (retry after {math.ceil(e.retry_after)}s)" if e.retry_after is not None else ""
    return f"Error ({e.status}): {e.message}{wait}" + (f" [{tried}]" if tried else "")


@mcp.tool()
async def web_search(query: str, num_results: int = 5, ctx: Context = None) -> str:  # type: ignore[assignment]
    """Search the web (self-hosted SearXNG first, other engines as fallback).

    Args:
        query: The search query.
        num_results: Max number of results to return (default 5, max 20).
    """
    num_results = max(1, min(num_results, 20))
    key_name, policy = _caller(ctx)
    try:
        resp = await _svc().search(SearchRequest(q=query, n=num_results), policy, key_name)
    except RoutingError as e:
        if e.status == 502 and all(a.reason and "empty" in a.reason for a in e.attempts if a.outcome == "failed"):
            return "No results found."
        return _err(e)
    if not resp.results:
        return "No results found."
    return "\n\n".join(f"{i}. {r.title or 'Untitled'}\n   {r.url}\n   {r.snippet}"
                       for i, r in enumerate(resp.results[:num_results], 1))


@mcp.tool()
async def search(query: str, num_results: int = 10, type: Literal["web", "news"] = "web",
                 mode: Literal["auto", "neural"] = "auto", provider: str | None = None,
                 ctx: Context = None) -> dict[str, Any]:  # type: ignore[assignment]
    """Structured web/news search. Returns JSON results plus which provider answered.

    Args:
        query: The search query.
        num_results: Number of results (1-50).
        type: "web" or "news".
        mode: "auto", or "neural" for semantic search (Exa; needs a full-access key).
        provider: Force a specific provider (optional).
    """
    key_name, policy = _caller(ctx)
    try:
        resp = await _svc().search(SearchRequest(q=query, n=max(1, min(num_results, 50)), type=type, mode=mode,
                                                 provider=provider), policy, key_name)
    except RoutingError as e:
        return {"error": _err(e)}
    return resp.model_dump(exclude_none=True)


@mcp.tool()
async def scrape_url(url: str, format: Literal["markdown", "text", "html"] = "markdown", render_js: bool = False,
                     main_content: bool = True, max_chars: int = 30000, rudeness: int | None = None,
                     ctx: Context = None) -> str:  # type: ignore[assignment]
    """Fetch a web page and return its content (markdown by default).

    Args:
        url: Absolute http(s) URL.
        format: "markdown", "text" or "html".
        render_js: Render JavaScript first (for client-side rendered pages).
        main_content: Strip navigation/boilerplate and keep the main article content.
        max_chars: Truncate the returned content to this many characters.
        rudeness: Highest scraping level to try, 0 polite .. 3 rude; default from your API key.
    """
    key_name, policy = _caller(ctx)
    try:
        r = await _svc().scrape(ScrapeRequest(url=url, format=format, render_js=render_js,
                                              main_content=main_content, rudeness=rudeness), policy, key_name)
    except RoutingError as e:
        return _err(e)
    except ValueError as e:
        return f"Error: {e}"
    content = r.content if len(r.content) <= max_chars else r.content[:max_chars] + "\n\n[...truncated]"
    head = f"# {r.title}\n" if r.title else ""
    lvl = f", level {r.meta.rudeness_used}" if r.meta.rudeness_used is not None else ""
    return f"{head}Source: {r.final_url or r.url} (via {r.meta.provider}{lvl})\n\n{content}"


@mcp.tool()
async def map_site(url: str, limit: int = 200, rudeness: int | None = None,
                   ctx: Context = None) -> dict[str, Any]:  # type: ignore[assignment]
    """List URLs on a website (sitemaps + on-page links).

    Args:
        url: Site or start URL.
        limit: Max URLs to return.
        rudeness: Level to use, 0 polite .. 3 rude; default from your API key.
    """
    key_name, policy = _caller(ctx)
    try:
        r = await _svc().map(MapRequest(url=url, limit=max(1, min(limit, 5000)), rudeness=rudeness), policy,
                                 key_name)
    except RoutingError as e:
        return {"error": _err(e)}
    return {"url": r.url, "count": len(r.links), "links": r.links, "provider": r.meta.provider}


@mcp.tool()
async def crawl_site(url: str, limit: int = 20, max_depth: int = 2, include: list[str] | None = None,
                     exclude: list[str] | None = None, rudeness: int | None = None,
                     ctx: Context = None) -> dict[str, Any]:  # type: ignore[assignment]
    """Start a background crawl of a site (same host only). Poll with crawl_status.

    Args:
        url: Start URL.
        limit: Max pages (1-500).
        max_depth: Max link depth from the start URL.
        include: Regexes; only URLs matching one are followed.
        exclude: Regexes; matching URLs are skipped.
        rudeness: Highest level to use for every page, 0 polite .. 3 rude; default from your API key.
    """
    key_name, policy = _caller(ctx)
    try:
        job = await _svc().crawl_start(CrawlRequest(url=url, limit=max(1, min(limit, 500)), max_depth=max_depth,
                                                    include=include or [], exclude=exclude or [],
                                                    rudeness=rudeness), policy, key_name)
    except RoutingError as e:
        return {"error": _err(e)}
    return {"job_id": job.id, "status": job.status}


@mcp.tool()
async def crawl_status(job_id: str, include_content: bool = False, max_chars_per_page: int = 3000) -> dict[str, Any]:
    """Check a crawl job and optionally return page contents.

    Args:
        job_id: Id from crawl_site.
        include_content: Include page contents (truncated per page).
        max_chars_per_page: Truncation length per page when include_content is true.
    """
    job = await _svc().crawl_get(job_id)
    if job is None:
        return {"error": "unknown crawl job"}
    pages = [{"url": p.url, "title": p.title, "error": p.error,
              **({"content": p.content[:max_chars_per_page]} if include_content else {})} for p in job.pages]
    return {"job_id": job.id, "status": job.status, "pages_done": job.pages_done, "limit": job.limit,
            "error": job.error, "pages": pages}


@mcp.tool()
async def provider_usage() -> dict[str, Any]:
    """Show each provider's free-quota usage, cap and reset date."""
    return await _svc().usage()
