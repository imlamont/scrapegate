"""Scraping API providers: Jina, Firecrawl, ScraperAPI, Scrapfly, Bright Data."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote_plus

from scrapegate.content import convert, looks_blocked, title_of
from scrapegate.providers.base import (
    MapOut, Provider, ProviderError, RemoteUsage, ScrapeOut, SearchOut, classify_status,
)
from scrapegate.schemas import MapRequest, ScrapeRequest, SearchRequest, SearchResult


def _check_html(html: str, status: int | None, provider: str) -> None:
    reason = looks_blocked(status or 200, html)
    if reason:
        raise ProviderError("blocked", f"{provider} returned {reason}", status=status)


class Jina(Provider):
    name = "jina"
    capabilities = {"scrape", "js"}
    key_attr = None  # works without a key (rate limited); JINA_API_KEY raises limits

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        if req.antibot:
            raise ProviderError("unsupported", "antibot requested")
        headers = {"Accept": "application/json",
                   "X-Return-Format": {"markdown": "markdown", "html": "html", "text": "text"}[req.format]}
        if self.settings.jina_api_key:
            headers["Authorization"] = f"Bearer {self.settings.jina_api_key}"
        if req.fresh:
            headers["X-No-Cache"] = "true"
        resp = await self._request("GET", f"https://r.jina.ai/{req.url}", headers=headers, timeout=60)
        data = (resp.json() or {}).get("data") or {}
        content = data.get("content") or data.get("html") or data.get("text") or ""
        if len(content.strip()) < 50:
            raise ProviderError("empty", "jina returned no content")
        if req.format == "html":
            _check_html(content, None, "jina")
        return ScrapeOut(content=content, format=req.format, final_url=data.get("url"), title=data.get("title"),
                         raw=data)


class Firecrawl(Provider):
    name = "firecrawl"
    capabilities = {"search", "news", "scrape", "js", "map", "crawl"}
    key_attr = "firecrawl_api_key"
    BASE = "https://api.firecrawl.dev/v2"

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def search(self, req: SearchRequest) -> SearchOut:
        src = "news" if req.type == "news" else "web"
        resp = await self._request("POST", f"{self.BASE}/search", headers=self._h(),
                                   json={"query": req.q, "limit": min(req.n, 50), "sources": [{"type": src}]})
        data = resp.json()
        d = data.get("data")
        items = d.get(src, []) if isinstance(d, dict) else (d or [])
        res = [SearchResult(title=r.get("title") or "", url=r["url"],
                            snippet=(r.get("description") or r.get("snippet") or "").strip(),
                            published_at=r.get("date"), position=i + 1, raw=r if req.include_raw else None)
               for i, r in enumerate(items) if r.get("url")][: req.n]
        if not res:
            raise ProviderError("empty", "no results")
        return SearchOut(results=res, credits=data.get("creditsUsed"), raw=data)

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        fmt = {"markdown": "markdown", "html": "html", "text": "markdown"}[req.format]
        body: dict[str, Any] = {"url": str(req.url), "formats": [fmt], "onlyMainContent": req.main_content}
        if req.antibot:
            body["proxy"] = "stealth"
        if req.fresh:
            body["maxAge"] = 0
        resp = await self._request("POST", f"{self.BASE}/scrape", headers=self._h(), json=body, timeout=90)
        data = resp.json()
        d = data.get("data") or {}
        md = d.get("metadata") or {}
        content = d.get(fmt) or ""
        status = md.get("statusCode")
        if status and status >= 400:
            raise ProviderError("blocked" if status in (401, 403, 429) else "bad_request",
                                f"target returned HTTP {status}", status=status)
        if not content.strip():
            raise ProviderError("empty", "firecrawl returned no content")
        return ScrapeOut(content=content, format=req.format, final_url=md.get("url") or md.get("sourceURL"),
                         status_code=status, title=md.get("title"), credits=md.get("creditsUsed"), raw=data)

    async def map(self, req: MapRequest) -> MapOut:
        resp = await self._request("POST", f"{self.BASE}/map", headers=self._h(),
                                   json={"url": str(req.url), "limit": req.limit})
        links = [l if isinstance(l, str) else l.get("url") for l in resp.json().get("links", [])]
        links = [l for l in links if l]
        if not links:
            raise ProviderError("empty", "no links")
        return MapOut(links=links[: req.limit])

    async def crawl_start(self, url: str, limit: int, max_depth: int, include: list[str],
                          exclude: list[str]) -> str:
        body: dict[str, Any] = {"url": url, "limit": limit, "maxDiscoveryDepth": max_depth,
                                "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True}}
        if include:
            body["includePaths"] = include
        if exclude:
            body["excludePaths"] = exclude
        resp = await self._request("POST", f"{self.BASE}/crawl", headers=self._h(), json=body)
        return resp.json()["id"]

    async def crawl_status(self, job_id: str) -> dict[str, Any]:
        resp = await self._request("GET", f"{self.BASE}/crawl/{job_id}", headers=self._h(), timeout=60)
        data = resp.json()
        pages = list(data.get("data") or [])
        nxt = data.get("next")
        while nxt and data.get("status") == "completed":
            more = (await self._request("GET", nxt, headers=self._h(), timeout=60)).json()
            pages += more.get("data") or []
            nxt = more.get("next")
        data["data"] = pages
        return data

    async def remote_usage(self) -> RemoteUsage | None:
        resp = await self._request("GET", f"{self.BASE}/team/credit-usage", headers=self._h())
        d = resp.json().get("data") or {}
        remaining = d.get("remainingCredits", d.get("remaining_credits"))
        limit = d.get("planCredits", d.get("plan_credits"))
        used = max(0, limit - remaining) if (limit is not None and remaining is not None) else None  # bonus credits
        return RemoteUsage(used=used, limit=limit, remaining=remaining, extra=d)


class ScraperAPI(Provider):
    name = "scraperapi"
    capabilities = {"scrape", "js", "antibot"}
    key_attr = "scraperapi_api_key"

    def estimate(self, op: str, req: Any = None) -> float:
        if isinstance(req, ScrapeRequest) and op == "scrape":
            if req.antibot:
                return 25 if req.render_js else 10
            return 10 if req.render_js else 1
        return super().estimate(op, req)

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        params: dict[str, Any] = {"api_key": self.api_key, "url": str(req.url)}
        if req.render_js:
            params["render"] = "true"
        if req.antibot:
            params["premium"] = "true"
        if req.format in ("markdown", "text") and not req.main_content:
            params["output_format"] = req.format
        resp = await self._request("GET", "https://api.scraperapi.com/", params=params, timeout=90)
        body = resp.text
        if "output_format" in params:
            return ScrapeOut(content=body, format=req.format, status_code=resp.status_code,
                             credits=self.estimate("scrape", req))
        _check_html(body, resp.status_code, "scraperapi")
        return ScrapeOut(content=convert(body, req.format, str(req.url), req.main_content), format=req.format,
                         status_code=resp.status_code, title=title_of(body), credits=self.estimate("scrape", req),
                         raw={"html": body})

    async def remote_usage(self) -> RemoteUsage | None:
        resp = await self._request("GET", "https://api.scraperapi.com/account", params={"api_key": self.api_key})
        d = resp.json()
        return RemoteUsage(used=d.get("requestCount"), limit=d.get("requestLimit"), extra=d)


class Scrapfly(Provider):
    name = "scrapfly"
    capabilities = {"scrape", "js", "antibot"}
    key_attr = "scrapfly_api_key"
    BASE = "https://api.scrapfly.io"

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        params: dict[str, Any] = {"key": self.api_key, "url": str(req.url)}
        if req.render_js:
            params["render_js"] = "true"
        if req.antibot:
            params["asp"] = "true"
        if req.format != "html" and not req.main_content:
            params["format"] = req.format
        try:
            resp = await self.client.get(f"{self.BASE}/scrape", params=params, timeout=150)
        except Exception as e:
            raise ProviderError("transient", f"{type(e).__name__}: {e}") from e
        cost = float(resp.headers.get("x-scrapfly-api-cost", 0) or 0)
        try:
            data = resp.json()
        except ValueError:
            raise ProviderError(classify_status(resp.status_code, resp.text), resp.text[:300],
                                status=resp.status_code, credits=cost)
        result = data.get("result") or {}
        if resp.status_code >= 400 or not result.get("success", True):
            code = str(data.get("code") or (result.get("error") or {}).get("code") or "")
            msg = data.get("message") or (result.get("error") or {}).get("message") or code
            if "QUOTA" in code or "PAYMENT" in code or resp.status_code == 402:
                kind = "quota"
            elif "THROTTLE" in code or "CONCURRENCY" in code or resp.status_code == 429:
                kind = "rate_limited"
            elif "ASP" in code or "PROXY" in code or "BLOCK" in code or result.get("status_code") in (403, 429):
                kind = "blocked"
            elif resp.status_code in (401, 403) or "AUTH" in code or "KEY" in code:
                kind = "auth"
            else:
                kind = "transient"
            raise ProviderError(kind, f"{code}: {msg}", status=resp.status_code, credits=cost)
        content = result.get("content") or ""
        status = result.get("status_code")
        if "format" in params:
            return ScrapeOut(content=content, format=req.format, final_url=result.get("url"), status_code=status,
                             credits=cost or None, raw=data)
        _check_html(content, status, "scrapfly")
        return ScrapeOut(content=convert(content, req.format, result.get("url"), req.main_content),
                         format=req.format, final_url=result.get("url"), status_code=status,
                         title=title_of(content), credits=cost or None, raw=data)

    async def remote_usage(self) -> RemoteUsage | None:
        resp = await self._request("GET", f"{self.BASE}/account", params={"key": self.api_key})
        d = resp.json()
        scrape = ((d.get("subscription") or {}).get("usage") or {}).get("scrape") or {}
        return RemoteUsage(used=scrape.get("current"), limit=scrape.get("limit"),
                           remaining=scrape.get("remaining"), extra={"subscription": d.get("subscription")})


class BrightData(Provider):
    name = "brightdata"
    capabilities = {"scrape", "js", "antibot", "search", "news"}
    key_attr = "brightdata_api_key"

    def supports(self, op: str) -> bool:
        if op == "search":
            return super().supports(op) and bool(self.settings.brightdata_serp_zone)
        if op == "scrape":
            return super().supports(op) and bool(self.settings.brightdata_zone)
        return super().supports(op)

    async def _req(self, zone: str, url: str, data_format: str | None = None):
        body: dict[str, Any] = {"zone": zone, "url": url, "format": "raw"}
        if data_format:
            body["data_format"] = data_format
        return await self._request("POST", "https://api.brightdata.com/request",
                                   headers={"Authorization": f"Bearer {self.api_key}"}, json=body, timeout=120)

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        md = req.format == "markdown" and not req.main_content
        resp = await self._req(self.settings.brightdata_zone or "", str(req.url), "markdown" if md else None)
        body = resp.text
        if md:
            return ScrapeOut(content=body, format="markdown", status_code=resp.status_code)
        _check_html(body, resp.status_code, "brightdata")
        return ScrapeOut(content=convert(body, req.format, str(req.url), req.main_content), format=req.format,
                         status_code=resp.status_code, title=title_of(body), raw={"html": body})

    async def search(self, req: SearchRequest) -> SearchOut:
        url = f"https://www.google.com/search?q={quote_plus(req.q)}&num={min(req.n, 100)}&brd_json=1"
        if req.type == "news":
            url += "&tbm=nws"
        resp = await self._req(self.settings.brightdata_serp_zone or "", url)
        data = resp.json()
        items = data.get("news") or data.get("organic") or []
        res = [SearchResult(title=r.get("title") or "", url=r.get("link") or r.get("url"),
                            snippet=(r.get("description") or r.get("snippet") or "").strip(),
                            published_at=r.get("date"), position=i + 1, raw=r if req.include_raw else None)
               for i, r in enumerate(items) if r.get("link") or r.get("url")][: req.n]
        if not res:
            raise ProviderError("empty", "no results")
        return SearchOut(results=res, raw=data)
