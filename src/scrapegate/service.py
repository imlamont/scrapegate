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
from scrapegate.config import POLICIES, Policy, ProvidersFile, Settings
from scrapegate.db import DB
from scrapegate import politeness
from scrapegate.netguard import BlockedTarget, check_url
from scrapegate.politeness import backoff_delay, robots
from scrapegate.providers import Provider, ProviderError
from scrapegate.router.engine import Outcome, Router, RoutingError
from scrapegate.schemas import (
    CrawlJob, CrawlPage, CrawlRequest, MapRequest, MapResponse, Meta, ScrapeRequest, ScrapeResponse,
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
        t0 = time.monotonic()
        ck = _cache_key("scrape", req.model_dump(include={"url", "format", "render_js", "antibot", "main_content",
                                                           "provider"}))
        if not req.fresh and (hit := await self.db.cache_get(ck)):
            resp = ScrapeResponse.model_validate(hit)
            resp.meta = Meta(provider=resp.meta.provider, cached=True, latency_ms=int((time.monotonic() - t0) * 1000))
            if not req.include_raw:
                resp.raw = None
            await self._log(key_name, "scrape", resp.meta, True)
            return resp
        needs = {"scrape"} | ({"js"} if req.render_js else set()) | ({"antibot"} if req.antibot else set())
        domain = urlparse(str(req.url)).netloc.lower()
        start_after = None
        if not req.provider and (hint := await self.db.hint_get(domain)):
            name, _, flags = hint.partition(":")
            start_after = (name, req.model_copy(update={"render_js": req.render_js or "js" in flags,
                                                        "antibot": req.antibot or "antibot" in flags}))
        try:
            out = await self.router.execute(
                "scrape", req, policy, lambda p, r: p.scrape(r), needs=needs, explicit=req.provider,
                max_credits=req.max_credits, escalate=_scrape_escalate, start_after=start_after,
                better=lambda a, b: len(a.content) > len(b.content),
            )
        except RoutingError as e:
            await self._log(key_name, "scrape", Meta(attempts=e.attempts), False, e.message)
            raise
        v = out.value
        resp = ScrapeResponse(url=str(req.url), final_url=v.final_url, status_code=v.status_code, title=v.title,
                              format=req.format, content=v.content, meta=self._meta(out, t0),
                              raw=v.raw if req.include_raw and isinstance(v.raw, dict) else None)
        if not out.partial:
            flags = ",".join(f for f in ("js" if out.request.render_js else "",
                                         "antibot" if out.request.antibot else "") if f)
            await self.db.hint_set(domain, f"{out.provider}:{flags}")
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
        page_policy = policy if req.allow_paid else POLICIES["free"]
        inc = [re.compile(x) for x in req.include]
        exc = [re.compile(x) for x in req.exclude]
        host = urlparse(str(req.url)).netloc.removeprefix("www.")
        queue: deque[tuple[str, int]] = deque([(str(req.url), 0)])
        seen = {str(req.url)}
        job.status = "running"
        use_robots = politeness.robots_mode() != "off"
        fetch = self.router.providers["local"]._fetch
        delay = politeness.crawl_delay_floor()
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
                            r = await self.scrape(ScrapeRequest(url=url, format="html"), page_policy, key_name)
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
