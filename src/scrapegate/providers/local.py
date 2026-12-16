"""Direct fetch from this host (tier 0): scrape + sitemap/link discovery for map."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from scrapegate.content import convert, looks_blocked, needs_js, title_of
from scrapegate.providers.base import MapOut, Provider, ProviderError, ScrapeOut
from scrapegate.schemas import MapRequest, ScrapeRequest

try:  # optional: tier-0 JS rendering
    from playwright.async_api import async_playwright  # type: ignore
    HAS_PLAYWRIGHT = True
except ImportError:  # pragma: no cover
    HAS_PLAYWRIGHT = False

LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I | re.S)
SKIP_EXT = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|ico|css|js|pdf|zip|gz|mp4|mp3|woff2?|ttf)(\?|$)", re.I)


class Local(Provider):
    name = "local"
    capabilities = {"scrape", "map"} | ({"js"} if HAS_PLAYWRIGHT else set())

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.settings.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    async def _fetch(self, url: str):
        try:
            return await self.client.get(url, headers=self._headers(), follow_redirects=True)
        except Exception as e:  # network errors -> transient
            raise ProviderError("transient", f"{type(e).__name__}: {e}") from e

    async def _render(self, url: str) -> tuple[str, int, str]:
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            try:
                page = await browser.new_page(user_agent=self.settings.user_agent)
                resp = await page.goto(url, wait_until="networkidle", timeout=45000)
                return await page.content(), (resp.status if resp else 200), page.url
            finally:
                await browser.close()

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        url = str(req.url)
        if req.antibot:
            raise ProviderError("unsupported", "antibot requested")
        if req.render_js:
            if not HAS_PLAYWRIGHT:
                raise ProviderError("unsupported", "JS rendering not available locally")
            html, status, final = await self._render(url)
        else:
            resp = await self._fetch(url)
            status, final = resp.status_code, str(resp.url)
            ctype = resp.headers.get("content-type", "")
            if status < 400 and ctype and "html" not in ctype and "xml" not in ctype:
                if ctype.startswith("text/") or "json" in ctype:
                    return ScrapeOut(content=resp.text, format="text", final_url=final, status_code=status)
                raise ProviderError("unsupported", f"non-HTML content-type {ctype}")
            html = resp.text
        blocked = looks_blocked(status, html)
        if blocked:
            raise ProviderError("blocked", blocked, status=status)
        if status >= 400:
            kind = "bad_request" if status in (404, 410) else ("blocked" if status in (401, 403, 429) else "transient")
            raise ProviderError(kind, f"HTTP {status}", status=status)
        content = convert(html, req.format, final, req.main_content)
        out = ScrapeOut(content=content, format=req.format, final_url=final, status_code=status,
                        title=title_of(html), credits=0, raw={"html": html} if req.include_raw else None)
        if req.format != "html" and needs_js(html, content):
            err = ProviderError("empty", f"thin content ({len(content)} chars), page likely needs JS")
            if content.strip():
                err.partial = out
            raise err
        return out

    async def map(self, req: MapRequest) -> MapOut:
        start = str(req.url)
        parsed = urlparse(start)
        root = f"{parsed.scheme}://{parsed.netloc}"
        host = parsed.netloc.removeprefix("www.")
        links: dict[str, None] = {}

        def add(u: str) -> None:
            u = u.split("#")[0].strip()
            if not u or SKIP_EXT.search(u):
                return
            p = urlparse(u)
            if p.scheme in ("http", "https") and p.netloc.removeprefix("www.") == host:
                links.setdefault(u, None)

        sitemaps: list[str] = []
        try:
            r = await self._fetch(f"{root}/robots.txt")
            if r.status_code == 200:
                sitemaps += [m.strip() for m in re.findall(r"(?im)^sitemap:\s*(\S+)", r.text)]
        except ProviderError:
            pass
        sitemaps += [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"]
        seen_maps: set[str] = set()
        while sitemaps and len(seen_maps) < 25 and len(links) < req.limit:
            sm = sitemaps.pop(0)
            if sm in seen_maps:
                continue
            seen_maps.add(sm)
            try:
                r = await self._fetch(sm)
            except ProviderError:
                continue
            if r.status_code != 200 or "<" not in r.text[:200]:
                continue
            for loc in LOC_RE.findall(r.text):
                loc = loc.replace("&amp;", "&")
                if "<sitemapindex" in r.text[:2000].lower() or loc.endswith(".xml") or ".xml?" in loc:
                    sitemaps.append(loc)
                else:
                    add(loc)
            await asyncio.sleep(0)
        # links from the start page itself
        try:
            r = await self._fetch(start)
            if r.status_code < 400:
                for a in HTMLParser(r.text).css("a[href]"):
                    add(urljoin(str(r.url), a.attributes.get("href") or ""))
        except ProviderError:
            pass
        if not links:
            raise ProviderError("empty", "no sitemap or same-site links found")
        return MapOut(links=list(links)[: req.limit], credits=0)
