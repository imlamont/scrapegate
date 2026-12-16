import asyncio
import time
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from scrapegate import politeness
from scrapegate.config import POLICIES
from scrapegate.main import routing_error
from scrapegate.politeness import (HostLimiter, ProviderLimiter, RobotsCache, backoff_delay, parse_retry_after)
from scrapegate.providers.base import Provider, ProviderError
from scrapegate.router.engine import RoutingError
from scrapegate.schemas import CrawlRequest, ScrapeRequest, SearchRequest

FULL = POLICIES["full"]
ARTICLE = "<html><head><title>A</title></head><body><article>" + "<p>hello world text</p>" * 80 + "</article></body></html>"
WALL = "<html><head><title>Just a moment...</title></head><body>cf-chl- challenge</body></html>"
TAVILY = {"results": [{"title": "t", "url": "https://t.com", "content": "c"}]}


# ---------- parsing / backoff ----------
def test_parse_retry_after_variants():
    assert parse_retry_after({"Retry-After": "7"}) == 7
    assert parse_retry_after(httpx.Headers({"retry-after": "2.5"})) == 2.5
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True)
    assert 85 <= parse_retry_after({"retry-after": future}) <= 90
    assert parse_retry_after({"X-RateLimit-Reset": str(int(time.time()) + 30)}) == pytest.approx(30, abs=2)
    assert parse_retry_after({"RateLimit-Reset": "12"}) == 12
    assert parse_retry_after({"retry-after": "soon"}) is None
    assert parse_retry_after({}) is None
    assert parse_retry_after({"retry-after": "99999"}) == 3600
    assert parse_retry_after({"retry-after": "-5"}) == 0


def test_backoff_delay_bounds():
    for attempt in range(8):
        assert 0 <= backoff_delay(attempt) <= min(30.0, 0.5 * 2 ** attempt)


# ---------- limiters ----------
async def test_host_limiter_interval_and_backoff(monkeypatch):
    monkeypatch.setenv("SCRAPEGATE_HOST_INTERVAL", "0.05")
    lim = HostLimiter()
    t0 = time.monotonic()
    for _ in range(3):
        async with lim.slot("WWW.Example.com:8080"):
            pass
    assert time.monotonic() - t0 >= 0.095
    async with lim.slot("example.com", min_interval=0):
        pass
    assert lim.blocked_for("example.com") == 0
    lim.backoff("www.example.com", 30)
    lim.backoff("example.com", 5)  # keeps the max
    assert 25 < lim.blocked_for("example.com") <= 30


async def test_provider_limiter_concurrency_timeout():
    lim = ProviderLimiter(concurrency=1)
    async with lim.acquire(timeout=0.5):
        with pytest.raises(asyncio.TimeoutError):
            async with lim.acquire(timeout=0.05):
                pass
    async with lim.acquire(timeout=0.05):
        pass


async def test_provider_limiter_rps_timeout():
    lim = ProviderLimiter(rps=0.1, burst=1)
    async with lim.acquire(timeout=0.1):
        pass
    with pytest.raises(asyncio.TimeoutError):
        async with lim.acquire(timeout=0.1):
            pass


# ---------- provider retries ----------
class Dummy(Provider):
    name = "dummy"

    def __init__(self, client):
        self.client = client


@respx.mock
async def test_503_then_200_retried(_politeness_reset):
    route = respx.get("https://api.test/x").mock(side_effect=[httpx.Response(503), httpx.Response(200, json={})])
    async with httpx.AsyncClient() as c:
        r = await Dummy(c)._request("GET", "https://api.test/x")
    assert r.status_code == 200 and route.call_count == 2 and len(_politeness_reset) == 1


@respx.mock
async def test_read_timeout_not_retried():
    route = respx.get("https://api.test/x").mock(side_effect=httpx.ReadTimeout("slow"))
    async with httpx.AsyncClient() as c:
        with pytest.raises(ProviderError) as ei:
            await Dummy(c)._request("GET", "https://api.test/x")
    assert ei.value.kind == "transient" and route.call_count == 1


@respx.mock
async def test_connect_error_retried_twice():
    route = respx.get("https://api.test/x").mock(side_effect=httpx.ConnectError("no"))
    async with httpx.AsyncClient() as c:
        with pytest.raises(ProviderError):
            await Dummy(c)._request("GET", "https://api.test/x")
    assert route.call_count == 3


@respx.mock
async def test_429_short_retry_after_retried_once(_politeness_reset):
    route = respx.get("https://api.test/x").mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200, json={})])
    async with httpx.AsyncClient() as c:
        r = await Dummy(c)._request("GET", "https://api.test/x")
    assert r.status_code == 200 and route.call_count == 2 and _politeness_reset == [2.0]


@respx.mock
async def test_429_long_retry_after_sets_cooldown(make_service):
    svc = await make_service(tavily_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    tav = respx.post("https://api.tavily.com/search").respond(429, headers={"Retry-After": "120"}, text="slow down")
    with pytest.raises(RoutingError) as ei:
        await svc.search(SearchRequest(q="x"), FULL)
    assert tav.call_count == 1
    until, kind = svc.router.cooldowns["tavily"]
    assert kind == "rate_limited" and 115 < until - time.time() <= 120
    assert ei.value.status in (429, 502)


# ---------- target rate limiting ----------
@respx.mock
async def test_target_429_not_escalated(make_service):
    svc = await make_service(scrapfly_api_key="k")
    site = respx.get("https://site.test/a").respond(429, headers={"Retry-After": "60"}, html="slow down")
    jina = respx.get(url__startswith="https://r.jina.ai/").respond(200, text="x")
    sf = respx.get(url__startswith="https://api.scrapfly.io/scrape")
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/a"), FULL)
    assert ei.value.status == 429 and ei.value.retry_after == 60
    assert not jina.called and not sf.called
    n = site.call_count
    with pytest.raises(RoutingError) as ei2:
        await svc.scrape(ScrapeRequest(url="https://site.test/a?2"), FULL)
    assert ei2.value.status == 429 and site.call_count == n
    resp = await routing_error(None, ei2.value)
    assert int(resp.headers["retry-after"]) >= 1


@respx.mock
async def test_target_short_429_waits_and_retries(make_service, _politeness_reset):
    svc = await make_service()
    route = respx.get("https://site.test/b").mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "3"}, html="x"), httpx.Response(200, html=ARTICLE)])
    r = await svc.scrape(ScrapeRequest(url="https://site.test/b"), FULL)
    assert r.meta.provider == "local" and route.call_count == 2 and 3.0 in _politeness_reset


@respx.mock
async def test_cloudflare_challenge_still_escalates(make_service):
    svc = await make_service(scrapfly_api_key="k")
    respx.get("https://site.test/c").respond(403, html=WALL)
    respx.get(url__startswith="https://r.jina.ai/").respond(451, json={"code": 451})
    respx.get(url__startswith="https://api.scrapfly.io/scrape").respond(
        json={"result": {"success": True, "content": ARTICLE, "status_code": 200, "url": "https://site.test/c"}})
    r = await svc.scrape(ScrapeRequest(url="https://site.test/c"), FULL)
    assert r.meta.provider == "scrapfly"


# ---------- robots ----------
ROBOTS = "User-agent: *\nDisallow: /private\nCrawl-delay: 7\n"


async def _fetcher(status, text=""):
    async def fetch(url):
        return httpx.Response(status, text=text)
    return fetch


async def test_robots_status_rules():
    rc = RobotsCache()
    assert await rc.can_fetch("https://a.test/private/x", await _fetcher(200, ROBOTS)) is False
    assert await rc.can_fetch("https://a.test/ok", await _fetcher(200, ROBOTS)) is True  # cached
    assert await rc.crawl_delay("https://a.test/ok", await _fetcher(500)) == 7
    rc.reset()
    assert await rc.can_fetch("https://b.test/private", await _fetcher(404)) is True
    assert await rc.can_fetch("https://c.test/ok", await _fetcher(500)) is False
    assert await rc.crawl_delay("https://c.test/ok", await _fetcher(500)) is None

    async def boom(url):
        raise httpx.ConnectError("x")
    assert await rc.can_fetch("https://d.test/", boom) is False


@respx.mock
async def test_crawl_skips_disallowed_and_honors_delay(make_service, _politeness_reset):
    svc = await make_service()
    respx.get("https://site.test/robots.txt").respond(text=ROBOTS)
    home = '<html><body><a href="/private/x">p</a><a href="/pub">q</a>' + "<p>hello world text</p>" * 80 + "</body></html>"
    respx.get("https://site.test/").respond(html=home)
    respx.get("https://site.test/pub").respond(html=ARTICLE)
    priv = respx.get("https://site.test/private/x").respond(html=ARTICLE)
    job = await svc.crawl_start(CrawlRequest(url="https://site.test/", limit=5, max_depth=1), FULL)
    await asyncio.gather(*svc._tasks)
    done = await svc.crawl_get(job.id)
    assert done.status == "completed" and done.pages_done == 2
    assert done.skipped_robots == 1 and not priv.called
    assert _politeness_reset.count(7.0) == 1  # one delay between the two pages, none after the last


@respx.mock
async def test_crawl_start_disallowed_fails(make_service):
    svc = await make_service()
    respx.get("https://site.test/robots.txt").respond(text="User-agent: *\nDisallow: /\n")
    job = await svc.crawl_start(CrawlRequest(url="https://site.test/x", limit=2), FULL)
    await asyncio.gather(*svc._tasks)
    done = await svc.crawl_get(job.id)
    assert done.status == "failed" and "robots" in done.error


@respx.mock
async def test_crawl_stops_after_three_429(make_service):
    svc = await make_service()
    respx.get("https://site.test/robots.txt").respond(404)
    links = "".join(f'<a href="/p{i}">x</a>' for i in range(6))
    respx.get("https://site.test/").respond(html=f"<html><body>{links}{'<p>hello world text</p>' * 80}</body></html>")
    respx.get(url__regex=r"https://site\.test/p\d").respond(429, headers={"Retry-After": "1"}, html="slow")
    job = await svc.crawl_start(CrawlRequest(url="https://site.test/", limit=10, max_depth=1), FULL)
    await asyncio.gather(*svc._tasks)
    done = await svc.crawl_get(job.id)
    assert done.status == "completed" and done.error == "stopped early: target rate limiting"


@respx.mock
async def test_single_scrape_robots_all(make_service, monkeypatch):
    monkeypatch.setenv("SCRAPEGATE_ROBOTS", "all")
    svc = await make_service(scrapfly_api_key="k")
    respx.get("https://site.test/robots.txt").respond(text=ROBOTS)
    page = respx.get("https://site.test/private/y").respond(html=ARTICLE)
    sf = respx.get(url__startswith="https://api.scrapfly.io/scrape")
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/private/y"), FULL)
    assert ei.value.status == 403 and not page.called and not sf.called


async def test_routing_error_retry_after_header():
    resp = await routing_error(None, RoutingError(429, "slow", [], retry_after=12.2))
    assert resp.status_code == 429 and resp.headers["retry-after"] == "13"
    resp = await routing_error(None, RoutingError(502, "bad", []))
    assert "retry-after" not in resp.headers
