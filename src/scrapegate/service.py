"""High-level operations shared by REST and MCP: caching, routing, escalation, logging, crawl jobs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections import deque
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from scrapegate.content import convert
from scrapegate.config import Policy, ProvidersFile, Settings
from scrapegate.db import DB
from scrapegate import politeness, rudeness
from scrapegate.netguard import BlockedTarget, check_url
from scrapegate.politeness import backoff_delay, host_key, robots
from scrapegate.providers import Provider, ProviderError
from scrapegate.router.engine import Outcome, Router, RoutingError
from scrapegate.rudeness import LEVELS
from scrapegate.schemas import (
    Attempt, CrawlJob, CrawlPage, CrawlRequest, MapRequest, MapResponse, Meta, ScrapeRequest, ScrapeResponse,
    SearchRequest, SearchResponse,
)

log = logging.getLogger("scrapegate")


def _cache_key(op: str, payload: dict[str, Any]) -> str:
    return op + ":" + hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _scrape_escalate(req: ScrapeRequest, errors: list[ProviderError], p: Provider) -> ScrapeRequest:
    kinds = {e.kind for e in errors}
    upd: dict[str, Any] = {}
    if "blocked" in kinds and "antibot" in p.capabilities:
        upd["antibot"] = True
    if ("empty" in kinds or "blocked" in kinds) and "js" in p.capabilities:
        upd["render_js"] = True
    return req.model_copy(update=upd) if upd else req


class Service:
    def __init__(self, settings: Settings, pconf: ProvidersFile, db: DB, client: httpx.AsyncClient):
        self.settings = settings
        self.pconf = pconf
        self.db = db
        self.client = client
        self.router = Router(settings, pconf, db, client)
        rudeness.configure(pconf.rudeness)
        self._tasks: set[asyncio.Task] = set()

    # ---------- helpers ----------
    async def _log(self, key_name: str | None, op: str, meta: Meta, ok: bool, detail: str | None = None) -> None:
        try:
            await self.db.log_request(key_name=key_name, op=op, provider=meta.provider, ok=ok, cached=meta.cached,
                                      credits=meta.credits_used, latency_ms=meta.latency_ms, detail=detail)
        except Exception:  # logging must never break a request
            log.exception("request log failed")

    def _meta(self, out: Outcome, t0: float) -> Meta:
        return Meta(provider=out.provider, credits_used=out.credits, cached=False,
                    latency_ms=int((time.monotonic() - t0) * 1000), attempts=out.attempts)

    @staticmethod
    def _top_level(requested: int | None, policy: Policy) -> int:
        """The highest level this request may use: the request's value, else the key's default."""
        top = requested if requested is not None else min(policy.rudeness_default, policy.rudeness_max)
        if top > policy.rudeness_max:
            raise RoutingError(403, f"rudeness {top} exceeds this API key's max ({policy.rudeness_max})", [])
        return top

    async def _scrape_level(self, req: ScrapeRequest, policy: Policy, level: int, needs: set[str]) -> Outcome:
        """One rung of the ladder: run the router restricted to what `level` allows."""
        lvl = LEVELS[level]
        lreq = req.model_copy(update={"level": level})
        only: set[str] | None = None
        stop_on: set[str] = set()
        if req.provider:  # explicit provider: no ladder restrictions
            pass
        elif lvl.providers == "local":
            only = {"local"}
        elif lvl.providers == "free":
            only = {n for n, p in self.router.providers.items() if "antibot" not in p.capabilities}
            lreq = lreq.model_copy(update={"antibot": False})
            needs = needs - {"antibot"}
        else:
            lreq = lreq.model_copy(update={"antibot": True, "render_js": True})
            needs = needs | {"antibot"}
        if lvl.on_challenge == "stop" and not req.provider:
            stop_on = {"blocked"}
        return await self.router.execute(
            "scrape", lreq, policy, lambda p, r: p.scrape(r), needs=needs, explicit=req.provider,
            max_credits=req.max_credits, escalate=_scrape_escalate, better=lambda a, b: len(a.content) > len(b.content),
            only=only, stop_on=stop_on, honor_target_limits=lvl.honor_target_429)

    @staticmethod
    def _tag(attempts: list[Attempt], level: int) -> list[Attempt]:
        for a in attempts:
            if a.level is None:
                a.level = level
        return attempts

    @staticmethod
    def _fail(e: RoutingError, attempts: list[Attempt], top: int, policy: Policy,
              remembered: int | None) -> RoutingError:
        """Final error for a scrape that could not climb any further, with a hint about what might work."""
        hints: list[str] = []
        needed: int | None = None
        if e.kind == "blocked" and top < 3:
            hints.append(f"blocked at level {top}, site may need level {top + 1} (your max is {policy.rudeness_max})")
            needed = top + 1
        elif e.kind == "target_rate_limited" and top < 3:
            hints.append(f"level 3 would push through target rate limits (your max is {policy.rudeness_max})")
            needed = 3
        elif e.kind == "robots_disallowed" and top < 3:
            hints.append(f"single scrapes ignore robots.txt from level 1 (your max is {policy.rudeness_max})")
            needed = 1
        if remembered is not None and remembered > top:
            hints.append(f"site needed level {remembered} last time")
            needed = remembered
        msg = e.message + "".join(f"; {h}" for h in hints)
        return RoutingError(403 if e.kind == "blocked" else e.status, msg, attempts, e.resets, e.retry_after,
                            kind=e.kind, rudeness={"used_max": top, "needed": needed})

    # ---------- search ----------
    async def search(self, req: SearchRequest, policy: Policy, key_name: str | None = None) -> SearchResponse:
        t0 = time.monotonic()
        ck = _cache_key("search", req.model_dump(include={"q", "n", "type", "mode", "provider"}))
        if not req.fresh and (hit := await self.db.cache_get(ck)):
            resp = SearchResponse.model_validate(hit)
            resp.meta = Meta(provider=resp.meta.provider, cached=True, latency_ms=int((time.monotonic() - t0) * 1000))
            if not req.include_raw:
                for r in resp.results:
                    r.raw = None
            await self._log(key_name, "search", resp.meta, True)
            return resp
        needs = {"search"} | ({"news"} if req.type == "news" else set()) | ({"neural"} if req.mode == "neural" else set())
        try:
            out = await self.router.execute(
                "search", req, policy, lambda p, r: p.search(r), needs=needs, explicit=req.provider,
                max_credits=req.max_credits, better=lambda a, b: len(a.results) > len(b.results),
            )
        except RoutingError as e:
            await self._log(key_name, "search", Meta(attempts=e.attempts), False, e.message)
            raise
        resp = SearchResponse(query=req.q, results=out.value.results, meta=self._meta(out, t0))
        if not out.partial:
            await self.db.cache_set(ck, resp.model_dump(), self.pconf.cache_ttl.get("search", 21600))
        await self._log(key_name, "search", resp.meta, True)
        return resp

    # ---------- scrape ----------
    async def scrape(self, req: ScrapeRequest, policy: Policy, key_name: str | None = None) -> ScrapeResponse:
        try:
            await check_url(str(req.url))
        except BlockedTarget as e:
            raise RoutingError(400, str(e), []) from e
        top = self._top_level(req.rudeness, policy)
        t0 = time.monotonic()
        ck = _cache_key("scrape", req.model_dump(include={"url", "format", "render_js", "antibot", "main_content",
                                                           "provider"}))
        if not req.fresh and (hit := await self.db.cache_get(ck)):
            resp = ScrapeResponse.model_validate(hit)
            resp.meta = Meta(provider=resp.meta.provider, cached=True, latency_ms=int((time.monotonic() - t0) * 1000),
                             rudeness_used=resp.meta.rudeness_used, rudeness_max=top)
            if not req.include_raw:
                resp.raw = None
            await self._log(key_name, "scrape", resp.meta, True)
            return resp
        needs = {"scrape"} | ({"js"} if req.render_js else set()) | ({"antibot"} if req.antibot else set())
        domain = host_key(str(req.url))
        remembered = await self.db.level_get(domain, rudeness.memory_seconds())
        start = min(remembered or 0, top)
        if req.antibot:  # the caller insists on anti-bot handling: nothing below level 2 can provide it
            if top < 2:
                raise RoutingError(403, f"antibot needs rudeness level 2 or higher (your max is {policy.rudeness_max})",
                                   [], rudeness={"used_max": top, "needed": 2})
            start = max(start, 2)
        if req.provider:  # explicit provider: a single pass, no climbing
            start = top
        attempts: list[Attempt] = []
        best: Outcome | None = None
        best_level = start
        last: RoutingError | None = None
        level = start
        out: Outcome | None = None
        while level <= top:
            try:
                res = await self._scrape_level(req, policy, level, needs)
            except RoutingError as e:
                attempts += self._tag(e.attempts, level)
                if e.kind == "target_rate_limited" and level < 3 and top == 3:
                    last, level = e, 3  # the site is throttling us: only level 3 pushes through
                    continue
                if e.kind == "robots_disallowed" and level < top:
                    last, level = e, level + 1  # the next level does not consult robots.txt for single scrapes
                    continue
                if e.kind in ("target_rate_limited", "robots_disallowed") or not (
                        e.kind == "blocked" or e.status in (502, 503)):
                    err = self._fail(e, attempts, top, policy, remembered)
                    await self._log(key_name, "scrape", Meta(attempts=attempts), False, err.message)
                    raise err from e
                if e.kind != "unavailable" or last is None:  # "no provider at this level" is not informative
                    last = e
                level += 1
                continue
            attempts += self._tag(res.attempts, level)
            if res.partial:
                if best is None or len(res.value.content) > len(best.value.content):
                    best, best_level = res, level
                level += 1
                continue
            out = res
            break
        if out is None and best is None:
            assert last is not None
            err = self._fail(last, attempts, top, policy, remembered)
            await self._log(key_name, "scrape", Meta(attempts=attempts), False, err.message)
            raise err from last
        final = out or best
        assert final is not None
        final.attempts = attempts
        meta = self._meta(final, t0)
        meta.rudeness_used, meta.rudeness_max = (best_level if out is None else level), top
        v = final.value
        resp = ScrapeResponse(url=str(req.url), final_url=v.final_url, status_code=v.status_code, title=v.title,
                              format=req.format, content=v.content, meta=meta,
                              raw=v.raw if req.include_raw and isinstance(v.raw, dict) else None)
        if out is not None:
            if not req.provider:
                await self.db.level_set(domain, level)
            cached = resp.model_dump()
            cached["raw"] = None  # raw HTML can be large; not cached
            await self.db.cache_set(ck, cached, self.pconf.cache_ttl.get("scrape", 86400))
        await self._log(key_name, "scrape", resp.meta, True)
        return resp

    # ---------- map ----------
    async def map(self, req: MapRequest, policy: Policy, key_name: str | None = None) -> MapResponse:
        try:
            await check_url(str(req.url))
        except BlockedTarget as e:
            raise RoutingError(400, str(e), []) from e
        req = req.model_copy(update={"level": self._top_level(req.rudeness, policy)})
        t0 = time.monotonic()
        ck = _cache_key("map", req.model_dump(include={"url", "limit", "provider"}))
        if not req.fresh and (hit := await self.db.cache_get(ck)):
            resp = MapResponse.model_validate(hit)
            resp.meta = Meta(provider=resp.meta.provider, cached=True)
            return resp
        try:
            out = await self.router.execute("map", req, policy, lambda p, r: p.map(r), explicit=req.provider)
        except RoutingError as e:
            await self._log(key_name, "map", Meta(attempts=e.attempts), False, e.message)
            raise
        resp = MapResponse(url=str(req.url), links=out.value.links, meta=self._meta(out, t0))
        await self.db.cache_set(ck, resp.model_dump(), self.pconf.cache_ttl.get("map", 86400))
        await self._log(key_name, "map", resp.meta, True)
        return resp

    # ---------- crawl ----------
    async def crawl_start(self, req: CrawlRequest, policy: Policy, key_name: str | None = None) -> CrawlJob:
        try:
            await check_url(str(req.url))
        except BlockedTarget as e:
            raise RoutingError(400, str(e), []) from e
        req = req.model_copy(update={"rudeness": self._top_level(req.rudeness, policy)})
        job = CrawlJob(id=uuid.uuid4().hex[:16], status="queued", url=str(req.url), limit=req.limit,
                       provider=req.provider or "local")
        if req.provider and req.provider != "local":
            if req.provider != "firecrawl":
                raise RoutingError(400, "crawl supports provider 'local' (default) or 'firecrawl'", [])
            self.router.candidates("crawl", policy, explicit="firecrawl")  # raises if not permitted/enabled
        await self.db.crawl_save(job.id, job.model_dump())
        coro = self._crawl_firecrawl(job, req) if job.provider == "firecrawl" else self._crawl_local(job, req, policy,
                                                                                                    key_name)
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def crawl_get(self, job_id: str) -> CrawlJob | None:
        data = await self.db.crawl_get(job_id)
        return CrawlJob.model_validate(data) if data else None

    async def _crawl_local(self, job: CrawlJob, req: CrawlRequest, policy: Policy, key_name: str | None) -> None:
        level = req.rudeness if req.rudeness is not None else self._top_level(None, policy)
        lvl = LEVELS[level]
        # Keep the key's rudeness limits; allow_paid only controls whether pages may use paid providers.
        page_policy = policy if req.allow_paid else policy.model_copy(update={"max_tier": 0})
        inc = [re.compile(x) for x in req.include]
        exc = [re.compile(x) for x in req.exclude]
        host = urlparse(str(req.url)).netloc.removeprefix("www.")
        queue: deque[tuple[str, int]] = deque([(str(req.url), 0)])
        seen = {str(req.url)}
        job.status = "running"
        use_robots = lvl.robots_crawl
        local = self.router.providers["local"]

        async def fetch(u: str):
            return await local._fetch(u, level)

        delay = max(politeness.crawl_delay_floor(), rudeness.pacing(level)[0])
        consecutive_429 = 0
        try:
            if use_robots:
                if not await robots.can_fetch(str(req.url), fetch):
                    job.status, job.error = "failed", "start URL disallowed by robots.txt"
                    await self.db.crawl_save(job.id, job.model_dump())
                    return
                delay = max(delay, await robots.crawl_delay(str(req.url), fetch) or 0.0)
            while queue and job.pages_done < req.limit:
                url, depth = queue.popleft()
                if use_robots and not await robots.can_fetch(url, fetch):
                    job.skipped_robots += 1
                    continue
                page = CrawlPage(url=url)
                try:
                    attempt = 0
                    while True:
                        try:
                            r = await self.scrape(ScrapeRequest(url=url, format="html", rudeness=level), page_policy,
                                                  key_name)
                            break
                        except RoutingError as e:
                            if e.status != 429 or attempt >= 2:
                                raise
                            wait = (e.retry_after or backoff_delay(attempt, base=5.0, cap=60.0)) * (2 ** attempt)
                            await politeness.sleep(min(300.0, wait))
                            attempt += 1
                    consecutive_429 = 0
                    html = r.content
                    page.title, page.provider = r.title, r.meta.provider
                    job.credits_used += r.meta.credits_used
                    page.content = convert(html, req.format, r.final_url or url) if req.format != "html" else html
                    if depth < req.max_depth:
                        for a in HTMLParser(html).css("a[href]"):
                            link = urljoin(r.final_url or url, a.attributes.get("href") or "").split("#")[0]
                            p = urlparse(link)
                            if p.scheme not in ("http", "https") or p.netloc.removeprefix("www.") != host:
                                continue
                            if link in seen or (inc and not any(x.search(link) for x in inc)) or \
                                    any(x.search(link) for x in exc):
                                continue
                            seen.add(link)
                            queue.append((link, depth + 1))
                except RoutingError as e:
                    page.error = e.message
                    consecutive_429 = consecutive_429 + 1 if e.status == 429 else 0
                job.pages.append(page)
                job.pages_done += 1
                await self.db.crawl_save(job.id, job.model_dump())
                if consecutive_429 >= 3:
                    job.error = "stopped early: target rate limiting"
                    break
                if queue and job.pages_done < req.limit:  # no wait after the last page
                    await politeness.sleep(delay)  # crawl delay: robots Crawl-delay, floor SCRAPEGATE_CRAWL_DELAY
            job.status = "completed"
        except Exception as e:  # pragma: no cover
            log.exception("crawl %s failed", job.id)
            job.status, job.error = "failed", str(e)
        await self.db.crawl_save(job.id, job.model_dump())

    async def _crawl_firecrawl(self, job: CrawlJob, req: CrawlRequest) -> None:
        fc = self.router.providers["firecrawl"]
        cost = fc.estimate("crawl") * req.limit
        ledger = await self.router.quota.try_reserve("firecrawl", fc.config, "crawl", cost)
        if ledger is None:
            job.status, job.error = "failed", f"firecrawl free quota cannot cover {cost} credits"
            await self.db.crawl_save(job.id, job.model_dump())
            return
        used = cost
        try:
            fid = await fc.crawl_start(str(req.url), req.limit, req.max_depth, req.include, req.exclude)
            job.status = "running"
            await self.db.crawl_save(job.id, job.model_dump())
            while True:
                await asyncio.sleep(5)
                st = await fc.crawl_status(fid)
                job.pages_done = int(st.get("completed") or 0)
                if st.get("status") in ("completed", "failed", "cancelled"):
                    used = float(st.get("creditsUsed") or job.pages_done)
                    job.pages = [CrawlPage(url=(d.get("metadata") or {}).get("sourceURL") or "",
                                           title=(d.get("metadata") or {}).get("title"),
                                           content=d.get("markdown") or "", provider="firecrawl")
                                 for d in st.get("data") or []]
                    job.status = "completed" if st["status"] == "completed" else "failed"
                    break
                await self.db.crawl_save(job.id, job.model_dump())
        except ProviderError as e:
            job.status, job.error = "failed", str(e)
            used = e.credits
        except Exception as e:  # pragma: no cover
            log.exception("firecrawl crawl failed")
            job.status, job.error = "failed", str(e)
        job.credits_used = used
        await self.router.quota.settle(ledger, used)
        await self.db.crawl_save(job.id, job.model_dump())

    # ---------- usage / reconciliation ----------
    async def usage(self) -> dict[str, Any]:
        remote = await self.db.get_remote_usage()
        cooldowns = self.router.status_cooldowns()
        out = {}
        for name, p in self.router.providers.items():
            st = await self.router.quota.status(name, p.config)
            out[name] = {
                "enabled": p.enabled, "tier": p.tier, "kind": p.config.kind,
                "ops": sorted(op for op in p.config.ops if p.supports(op)),
                "cap": st.cap, "used": round(st.used, 2),
                "remaining": round(st.remaining, 2) if st.remaining is not None else None,
                "period_start": st.period_start.isoformat() if st.period_start and p.config.kind == "monthly" else None,
                "resets_at": st.resets_at.isoformat() if st.resets_at else None,
                "cooldown": cooldowns.get(name), "remote": remote.get(name),
            }
        return out

    async def reconcile(self) -> dict[str, Any]:
        """Pull provider-reported usage; if a provider reports more use than our ledger, record the gap."""
        report: dict[str, Any] = {}
        for name, p in self.router.providers.items():
            if not p.enabled or type(p).remote_usage is Provider.remote_usage:
                continue
            try:
                ru = await p.remote_usage()
            except Exception as e:
                report[name] = {"error": str(e)[:200]}
                continue
            if ru is None:
                continue
            data = {"used": ru.used, "limit": ru.limit, "remaining": ru.remaining}
            await self.db.set_remote_usage(name, data)
            st = await self.router.quota.status(name, p.config)
            remote_used = ru.used
            if remote_used is None and ru.remaining is not None and ru.limit is not None:
                remote_used = ru.limit - ru.remaining
            if remote_used is not None and st.cap is not None and remote_used > st.used + 0.5:
                gap = float(remote_used) - st.used
                await self.db.adjust(name, gap, f"reconcile: provider reports {remote_used}, ledger {st.used}")
                data["adjusted_by"] = gap
            report[name] = data
        return report

    async def health(self) -> dict[str, Any]:
        sx = {"ok": False}
        try:
            r = await self.client.get(f"{self.settings.searxng_url.rstrip('/')}/healthz", timeout=5)
            sx = {"ok": r.status_code == 200, "status": r.status_code}
        except Exception as e:
            sx["error"] = str(e)[:200]
        return {"status": "ok" if sx["ok"] else "degraded", "searxng": sx,
                "providers_enabled": [n for n, p in self.router.providers.items() if p.enabled]}
