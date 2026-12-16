"""Self-hosted SearXNG (tier 0, unlimited)."""

from __future__ import annotations

from scrapegate.providers.base import Provider, ProviderError, SearchOut
from scrapegate.schemas import SearchRequest, SearchResult


class SearXNG(Provider):
    name = "searxng"
    capabilities = {"search", "news"}

    async def search(self, req: SearchRequest) -> SearchOut:
        base = self.settings.searxng_url.rstrip("/")
        results: list[SearchResult] = []
        seen: set[str] = set()
        raw_pages = []
        unresponsive: list = []
        for page in range(1, 4):
            resp = await self._request("GET", f"{base}/search", params={
                "q": req.q, "format": "json", "pageno": page,
                "categories": "news" if req.type == "news" else "general",
            })
            data = resp.json()
            raw_pages.append(data)
            unresponsive = data.get("unresponsive_engines", [])
            page_results = data.get("results", [])
            for r in page_results:
                url = r.get("url")
                if not url or url in seen:
                    continue
                seen.add(url)
                results.append(SearchResult(
                    title=r.get("title") or "", url=url, snippet=(r.get("content") or "").strip(),
                    published_at=r.get("publishedDate"), position=len(results) + 1,
                    engines=r.get("engines") or ([r["engine"]] if r.get("engine") else []),
                    raw=r if req.include_raw else None,
                ))
            if len(results) >= req.n or not page_results:
                break
        if not results:
            detail = f"; unresponsive engines: {unresponsive}" if unresponsive else ""
            raise ProviderError("empty", f"no results{detail}")
        out = SearchOut(results=results[: req.n], credits=0, raw=raw_pages)
        if len(results) < min(3, req.n):
            err = ProviderError("empty", f"only {len(results)} results")
            err.partial = out
            raise err
        return out
