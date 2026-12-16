"""Direct fetch from this host (tier 0): scrape + sitemap/link discovery for map."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from scrapegate.netguard import BlockedTarget, check_url
from scrapegate.content import convert, looks_blocked, needs_js, title_of
from scrapegate import politeness
from scrapegate import rudeness
from scrapegate.politeness import host_key, host_limiter, parse_retry_after, robots
from scrapegate.providers.base import MapOut, Provider, ProviderError, ScrapeOut
from scrapegate.schemas import MapRequest, ScrapeRequest

from scrapegate.browser import pool

LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I | re.S)
SKIP_EXT = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|ico|css|js|pdf|zip|gz|mp4|mp3|woff2?|ttf)(\?|$)", re.I)


class Local(Provider):
    name = "local"
    capabilities = {"scrape", "map"} | ({"js"} if pool.available else set())

    def _ua(self, level: int) -> str:
        return rudeness.user_agent(level, self.settings.user_agent)

    def _headers(self, level: int = 1) -> dict[str, str]:
        return {
            "User-Agent": self._ua(level),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    async def _fetch(self, url: str, level: int = 1):
        """GET with manual redirect handling so every hop passes the SSRF guard. Pacing and UA follow `level`."""
        interval, conc = rudeness.pacing(level)
        try:
            for _ in range(11):
                await check_url(url)
                host = host_key(url)
                self._check_not_backed_off(host)
                async with host_limiter.slot(host, min_interval=interval, concurrency=conc):
                    resp = await self.client.get(url, headers=self._headers(level), follow_redirects=False)
                loc = resp.headers.get("location")
                if resp.status_code in (301, 302, 303, 307, 308) and loc:
                    url = urljoin(str(resp.url), loc)
                    continue
                return resp
            raise ProviderError("transient", "too many redirects")
        except BlockedTarget as e:
            raise ProviderError("bad_request", str(e), status=400) from e
        except ProviderError:
            raise
        except Exception as e:  # network errors -> transient
            raise ProviderError("transient", f"{type(e).__name__}: {e}") from e

    @staticmethod
    def _check_not_backed_off(host: str) -> None:
        """Refuse (without sending anything) while a target has told us to back off."""
        remaining = host_limiter.blocked_for(host)
        if remaining > 0:
            raise ProviderError("target_rate_limited", f"{host} asked us to back off; {int(remaining)}s remaining",
                                status=429, retry_after=remaining)

    @staticmethod
    def _throttled(status: int, headers, html: str) -> bool:
        """True for a genuine target rate limit (429, or 503 + Retry-After) that is not a bot-challenge page."""
        if status == 429 or (status == 503 and headers is not None and headers.get("retry-after") is not None):
            return not looks_blocked(status, html)
        return False

    @staticmethod
    def _give_up_throttled(host: str, status: int, ra: float) -> None:
        host_limiter.backoff(host, ra)
        raise ProviderError("target_rate_limited", f"HTTP {status}", status=status, retry_after=ra)

    async def _render(self, url: str, level: int = 1) -> tuple[str, int, str]:
        try:
            await check_url(url)
        except BlockedTarget as e:
            raise ProviderError("bad_request", str(e), status=400) from e
        host = host_key(url)
        self._check_not_backed_off(host)
        try:
            interval, conc = rudeness.pacing(level)
            async with host_limiter.slot(host, min_interval=interval, concurrency=conc):
                html, status, final = await pool.render(url, self._ua(level))
        except Exception as e:
            raise ProviderError("transient", f"browser: {type(e).__name__}: {str(e)[:200]}") from e
        if self._throttled(status, None, html):  # browser responses carry no headers here: no Retry-After
            self._give_up_throttled(host, status, 30.0)
        return html, status, final

    def _evaluate(self, req: ScrapeRequest, html: str, status: int, final: str) -> ScrapeOut:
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

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        url = str(req.url)
        level = req.level
        lvl = rudeness.LEVELS[level]
        if req.antibot:
            raise ProviderError("unsupported", "antibot requested")

        async def fetch(u: str):
            return await self._fetch(u, level)

        if lvl.robots_single and not await robots.can_fetch(url, fetch):
            raise ProviderError("robots_disallowed", "disallowed by robots.txt", status=403)
        if req.render_js:
            if not pool.available or not lvl.browser:
                raise ProviderError("unsupported", f"JS rendering not available locally at level {level}")
            return self._evaluate(req, *await self._render(url, level))
        resp = await fetch(url)
        if self._throttled(resp.status_code, resp.headers, resp.text):
            host = host_key(url)
            ra = parse_retry_after(resp.headers)
            ra = 30.0 if ra is None else ra
            if ra > 5:
                self._give_up_throttled(host, resp.status_code, ra)
            await politeness.sleep(ra)
            resp = await fetch(url)
            if self._throttled(resp.status_code, resp.headers, resp.text):
                ra2 = parse_retry_after(resp.headers)
                self._give_up_throttled(host, resp.status_code, 30.0 if ra2 is None else ra2)
        status, final = resp.status_code, str(resp.url)
        ctype = resp.headers.get("content-type", "")
        if status < 400 and ctype and "html" not in ctype and "xml" not in ctype:
            if ctype.startswith("text/") or "json" in ctype:
                return ScrapeOut(content=resp.text, format="text", final_url=final, status_code=status, credits=0)
            raise ProviderError("unsupported", f"non-HTML content-type {ctype}")
        try:
            return self._evaluate(req, resp.text, status, final)
        except ProviderError as e:
            # Plain fetch hit a JS shell or a bot wall: retry once in the real browser (still tier 0, free).
            if e.kind not in ("empty", "blocked") or not pool.available or not lvl.browser:
                raise
            try:
                out = self._evaluate(req, *await self._render(url, level))
            except ProviderError as e2:
                if e2.kind not in ("empty", "blocked"):
                    raise e from e2  # browser itself failed: keep the original signal for escalation
                e2.partial = e2.partial or e.partial
                raise e2 from e
            out.raw = {**(out.raw or {}), "rendered": True} if req.include_raw else None
            return out

    async def map(self, req: MapRequest) -> MapOut:
        start = str(req.url)
        level = req.level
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
            r = await self._fetch(f"{root}/robots.txt", level)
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
                r = await self._fetch(sm, level)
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
            r = await self._fetch(start, level)
            if r.status_code < 400:
                for a in HTMLParser(r.text).css("a[href]"):
                    add(urljoin(str(r.url), a.attributes.get("href") or ""))
        except ProviderError:
            pass
        if not links:
            raise ProviderError("empty", "no sitemap or same-site links found")
        return MapOut(links=list(links)[: req.limit], credits=0)
