"""Search-only API providers: Tavily, Brave, Serper, Exa."""

from __future__ import annotations

from typing import Any

from scrapegate.providers.base import Provider, ProviderError, RemoteUsage, ScrapeOut, SearchOut
from scrapegate.schemas import ScrapeRequest, SearchRequest, SearchResult


def _results(items: list[dict[str, Any]], req: SearchRequest, *, url: str, title: str = "title",
             snippet: str = "snippet", date: str | None = None) -> list[SearchResult]:
    out = []
    for i, r in enumerate(items):
        if not r.get(url):
            continue
        out.append(SearchResult(
            title=r.get(title) or "", url=r[url], snippet=(r.get(snippet) or "").strip(),
            published_at=r.get(date) if date else None, position=i + 1,
            raw=r if req.include_raw else None,
        ))
    return out[: req.n]


class Tavily(Provider):
    name = "tavily"
    capabilities = {"search", "news", "scrape", "js"}
    key_attr = "tavily_api_key"
    BASE = "https://api.tavily.com"

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def search(self, req: SearchRequest) -> SearchOut:
        resp = await self._request("POST", f"{self.BASE}/search", headers=self._h(), json={
            "query": req.q, "max_results": min(req.n, 20), "search_depth": "basic",
            "topic": "news" if req.type == "news" else "general",
        })
        data = resp.json()
        res = _results(data.get("results", []), req, url="url", snippet="content", date="published_date")
        if not res:
            raise ProviderError("empty", "no results")
        return SearchOut(results=res, raw=data)

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        if req.format == "html":
            raise ProviderError("unsupported", "tavily extract returns text/markdown only")
        resp = await self._request("POST", f"{self.BASE}/extract", headers=self._h(), json={
            "urls": [str(req.url)], "format": "markdown" if req.format == "markdown" else "text",
            "extract_depth": "advanced" if req.antibot else "basic",
        })
        data = resp.json()
        results = data.get("results") or []
        if not results:
            failed = data.get("failed_results") or []
            raise ProviderError("blocked", f"extract failed: {failed[:1]}")
        r = results[0]
        return ScrapeOut(content=r.get("raw_content") or "", format=req.format, final_url=r.get("url"),
                         raw=data, credits=2 if req.antibot else 1)

    async def remote_usage(self) -> RemoteUsage | None:
        resp = await self._request("GET", f"{self.BASE}/usage", headers=self._h())
        d = resp.json()
        acct = d.get("account") or {}
        key = d.get("key") or {}
        used = acct.get("plan_usage", key.get("usage"))
        limit = acct.get("plan_limit", key.get("limit"))
        return RemoteUsage(used=used, limit=limit, extra=d)


class Brave(Provider):
    name = "brave"
    capabilities = {"search", "news"}
    key_attr = "brave_api_key"

    async def search(self, req: SearchRequest) -> SearchOut:
        kind = "news" if req.type == "news" else "web"
        resp = await self._request(
            "GET", f"https://api.search.brave.com/res/v1/{kind}/search",
            headers={"X-Subscription-Token": self.api_key or "", "Accept": "application/json"},
            params={"q": req.q, "count": min(req.n, 20)},
        )
        data = resp.json()
        items = data.get("results", []) if kind == "news" else (data.get("web") or {}).get("results", [])
        res = _results(items, req, url="url", snippet="description", date="page_age")
        if not res:
            raise ProviderError("empty", "no results")
        return SearchOut(results=res, raw=data)


class Serper(Provider):
    name = "serper"
    capabilities = {"search", "news"}
    key_attr = "serper_api_key"

    async def search(self, req: SearchRequest) -> SearchOut:
        kind = "news" if req.type == "news" else "search"
        resp = await self._request(
            "POST", f"https://google.serper.dev/{kind}",
            headers={"X-API-KEY": self.api_key or ""}, json={"q": req.q, "num": min(req.n, 100)},
        )
        data = resp.json()
        items = data.get("news" if kind == "news" else "organic", [])
        res = _results(items, req, url="link", snippet="snippet", date="date")
        if not res:
            raise ProviderError("empty", "no results")
        return SearchOut(results=res, credits=data.get("credits"), raw=data)


class Exa(Provider):
    name = "exa"
    capabilities = {"search", "news", "neural", "scrape", "js"}
    key_attr = "exa_api_key"
    BASE = "https://api.exa.ai"

    def _h(self) -> dict[str, str]:
        return {"x-api-key": self.api_key or ""}

    async def search(self, req: SearchRequest) -> SearchOut:
        body: dict[str, Any] = {
            "query": req.q, "numResults": min(req.n, 25),
            "type": "neural" if req.mode == "neural" else "auto",
            "contents": {"text": {"maxCharacters": 400}},
        }
        if req.type == "news":
            body["category"] = "news"
        resp = await self._request("POST", f"{self.BASE}/search", headers=self._h(), json=body)
        data = resp.json()
        res = _results(data.get("results", []), req, url="url", snippet="text", date="publishedDate")
        if not res:
            raise ProviderError("empty", "no results")
        return SearchOut(results=res, raw=data)

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        text_opt: Any = {"includeHtmlTags": True} if req.format == "html" else True
        resp = await self._request("POST", f"{self.BASE}/contents", headers=self._h(),
                                   json={"urls": [str(req.url)], "text": text_opt,
                                         "livecrawl": "preferred" if req.fresh else "fallback"})
        data = resp.json()
        results = data.get("results") or []
        if not results or not results[0].get("text"):
            raise ProviderError("blocked", f"no content: {data.get('statuses')}")
        r = results[0]
        return ScrapeOut(content=r["text"], format=req.format, final_url=r.get("url"),
                         title=r.get("title"), raw=data)
