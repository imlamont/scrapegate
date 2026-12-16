import asyncio
import time

import httpx
import pytest
import respx

from scrapegate import config, politeness, rudeness
from scrapegate.browser import pool
from scrapegate.config import POLICIES, resolve_key
from scrapegate.router.engine import RoutingError
from scrapegate.schemas import CrawlRequest, MapRequest, ScrapeRequest

FULL, FREE = POLICIES["full"], POLICIES["free"]
MAX1 = FULL.model_copy(update={"rudeness_default": 1, "rudeness_max": 1})
ARTICLE = "<html><head><title>A</title></head><body><article>" + "<p>hello world text</p>" * 80 + "</article></body></html>"
WALL = "<html><head><title>Just a moment...</title></head><body>cf-chl- challenge</body></html>"
SF_OK = {"result": {"success": True, "content": ARTICLE, "status_code": 200, "url": "https://site.test/p"}}
SF = "https://api.scrapfly.io/scrape"


def robots(text: str | None = None):
    r = respx.get("https://site.test/robots.txt")
    return r.respond(404) if text is None else r.respond(text=text)


@respx.mock
async def test_level0_polite_ua_level1_browser_ua(make_service):
    svc = await make_service()
    robots()
    site = respx.get("https://site.test/p").respond(html=ARTICLE)
    r = await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=0), FULL)
    assert r.meta.rudeness_used == 0 and r.meta.rudeness_max == 0
    assert site.calls.last.request.headers["user-agent"].startswith("scrapegate/")
    assert "github.com" in site.calls.last.request.headers["user-agent"]
    await svc.db.level_set("site.test", 1)  # remembered level 1: start there
    await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=1, fresh=True), FULL)
    assert "Mozilla" in site.calls.last.request.headers["user-agent"]


@respx.mock
async def test_polite_ua_env_override(make_service, monkeypatch):
    monkeypatch.setenv("SCRAPEGATE_POLITE_UA", "mybot/9")
    svc = await make_service()
    robots()
    site = respx.get("https://site.test/p").respond(html=ARTICLE)
    await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=0), FULL)
    assert site.calls.last.request.headers["user-agent"] == "mybot/9"


@respx.mock
async def test_challenge_at_max1_fails_with_hint(make_service):
    svc = await make_service(scrapfly_api_key="k")
    robots()
    respx.get("https://site.test/p").respond(403, html=WALL)
    sf = respx.get(SF).respond(json=SF_OK)
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/p"), MAX1)
    e = ei.value
    assert e.status == 403 and e.kind == "blocked"
    assert "may need level 2" in e.message and "your max is 1" in e.message
    assert e.rudeness == {"used_max": 1, "needed": 2} and e.to_dict()["rudeness"]["needed"] == 2
    assert not sf.called
    assert {a.level for a in e.attempts} == {0, 1}


@respx.mock
async def test_climbs_to_level2_and_remembers(make_service):
    svc = await make_service(scrapfly_api_key="k")
    robots()
    site = respx.get("https://site.test/p").respond(403, html=WALL)
    sf = respx.get(SF).respond(json=SF_OK)
    r = await svc.scrape(ScrapeRequest(url="https://site.test/p"), FULL)
    assert r.meta.provider == "scrapfly" and r.meta.rudeness_used == 2 and r.meta.rudeness_max == 2
    assert "asp=true" in str(sf.calls.last.request.url)
    assert [(a.level, a.provider) for a in r.meta.attempts if a.outcome == "failed"] == [(0, "local"), (1, "local")]
    hits = site.call_count
    r2 = await svc.scrape(ScrapeRequest(url="https://site.test/p", fresh=True), FULL)
    assert site.call_count == hits  # started at level 2: the site was not contacted from here again
    assert r2.meta.rudeness_used == 2 and [a.provider for a in r2.meta.attempts] == ["scrapfly"]
    assert sf.call_count == 2


@respx.mock
async def test_memory_decays_after_7_days(make_service):
    svc = await make_service(scrapfly_api_key="k")
    robots()
    site = respx.get("https://site.test/p").respond(403, html=WALL)
    respx.get(SF).respond(json=SF_OK)
    await svc.scrape(ScrapeRequest(url="https://site.test/p"), FULL)
    assert await svc.db.level_get("site.test") == 2
    hits = site.call_count
    await svc.db.c.execute("UPDATE domain_level SET ts=?", (time.time() - 8 * 86400,))
    assert await svc.db.level_get("site.test", 7 * 86400) is None
    await svc.scrape(ScrapeRequest(url="https://site.test/p", fresh=True), FULL)
    assert site.call_count > hits  # started at level 0 again


@respx.mock
async def test_lower_level_overwrites_memory(make_service):
    svc = await make_service()
    robots()
    respx.get("https://site.test/p").respond(html=ARTICLE)
    await svc.db.level_set("site.test", 2)
    r = await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=1), FULL)
    assert r.meta.rudeness_used == 1 and await svc.db.level_get("site.test") == 1


@respx.mock
async def test_remembered_level_above_max_tries_once_then_hints(make_service):
    svc = await make_service(scrapfly_api_key="k")
    robots()
    site = respx.get("https://site.test/p").respond(403, html=WALL)
    sf = respx.get(SF).respond(json=SF_OK)
    await svc.db.level_set("site.test", 2)
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=1), FULL)
    assert site.call_count == 1 and not sf.called
    assert "needed level 2 last time" in ei.value.message
    assert [a.level for a in ei.value.attempts] == [1]


@respx.mock
async def test_target_429_max2_stops_max3_escalates(make_service):
    svc = await make_service(scrapfly_api_key="k")
    robots()
    site = respx.get("https://site.test/p").respond(429, headers={"Retry-After": "60"}, html="slow down")
    sf = respx.get(SF).respond(json=SF_OK)
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=2), FULL)
    assert ei.value.status == 429 and ei.value.retry_after == 60 and not sf.called
    assert "level 3" in ei.value.message
    hits = site.call_count
    r = await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=3), FULL)
    assert r.meta.provider == "scrapfly" and r.meta.rudeness_used == 3 and sf.call_count == 1
    assert "asp=true" in str(sf.calls.last.request.url)
    assert site.call_count == hits  # still backed off: our own IP is not used again


@respx.mock
async def test_robots_single_scrape_levels(make_service):
    svc = await make_service()
    robots("User-agent: *\nDisallow: /private\n")
    page = respx.get("https://site.test/private/y").respond(html=ARTICLE)
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/private/y", rudeness=0), FULL)
    assert ei.value.status == 403 and not page.called
    r = await svc.scrape(ScrapeRequest(url="https://site.test/private/y", rudeness=1), FULL)
    assert r.meta.rudeness_used == 1 and page.called


async def _crawl(svc, level):
    job = await svc.crawl_start(CrawlRequest(url="https://site.test/", limit=5, max_depth=1, rudeness=level), FULL)
    await asyncio.gather(*svc._tasks)
    return await svc.crawl_get(job.id)


@respx.mock
@pytest.mark.parametrize("level,fetched,skipped", [(3, True, 0), (1, False, 1)])
async def test_crawl_robots_by_level(make_service, level, fetched, skipped):
    svc = await make_service()
    robots("User-agent: *\nDisallow: /private\n")
    home = '<html><body><a href="/private/x">p</a><a href="/pub">q</a>' + "<p>hello world text</p>" * 80 + "</body></html>"
    respx.get("https://site.test/").respond(html=home)
    respx.get("https://site.test/pub").respond(html=ARTICLE)
    priv = respx.get("https://site.test/private/x").respond(html=ARTICLE)
    done = await _crawl(svc, level)
    assert done.status == "completed" and priv.called is fetched and done.skipped_robots == skipped


async def test_crawl_level_over_key_max_rejected(make_service):
    svc = await make_service()
    with pytest.raises(RoutingError) as ei:
        await svc.crawl_start(CrawlRequest(url="https://site.test/", rudeness=2), FREE)
    assert ei.value.status == 403


async def test_request_level_above_key_max_rejected(make_service):
    svc = await make_service()
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=3), FREE)
    assert ei.value.status == 403 and "exceeds this API key's max (1)" in ei.value.message
    with pytest.raises(RoutingError):
        await svc.map(MapRequest(url="https://site.test/", rudeness=2), FREE)


def test_key_overrides_in_keys_yaml(tmp_path, monkeypatch):
    keys = tmp_path / "keys.yaml"
    keys.write_text(
        "keys:\n"
        f"- {{name: a, policy: free, sha256: {config.hash_key('ka')}, rudeness_max: 2}}\n"
        f"- {{name: b, policy: full, sha256: {config.hash_key('kb')}, rudeness_default: 0, rudeness_max: 1}}\n"
        f"- {{name: c, policy: full, sha256: {config.hash_key('kc')}}}\n")
    monkeypatch.setenv("SCRAPEGATE_KEYS", str(keys))
    config.get_settings.cache_clear()
    config.get_keys.cache_clear()
    try:
        a, b, c = (resolve_key(k)[1] for k in ("ka", "kb", "kc"))
        assert (a.rudeness_default, a.rudeness_max, a.max_tier) == (1, 2, 0)
        assert (b.rudeness_default, b.rudeness_max) == (0, 1)
        assert (c.rudeness_default, c.rudeness_max) == (2, 3)
        assert POLICIES["free"].rudeness_max == 1  # built-ins untouched
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()
        config.get_keys.cache_clear()


def test_pacing_values(monkeypatch):
    monkeypatch.delenv("SCRAPEGATE_HOST_INTERVAL", raising=False)
    monkeypatch.delenv("SCRAPEGATE_HOST_CONCURRENCY", raising=False)
    assert [rudeness.pacing(n) for n in range(4)] == [(3.0, 1), (1.0, 2), (1.0, 2), (0.25, 4)]
    monkeypatch.setenv("SCRAPEGATE_HOST_INTERVAL", "0")
    assert {rudeness.pacing(n)[0] for n in range(4)} == {0.0}
    conf = config.RudenessConfig.model_validate({"levels": {0: {"host_interval": 9, "host_concurrency": 1}}})
    assert conf.levels[0].host_interval == 9 and conf.levels[3].host_concurrency == 4  # missing levels get defaults
    assert conf.memory_days == 7


@respx.mock
async def test_local_uses_level_pacing(make_service, monkeypatch):
    monkeypatch.delenv("SCRAPEGATE_HOST_INTERVAL", raising=False)
    svc = await make_service(scrapfly_api_key="k")
    respx.get(SF).respond(json=SF_OK)
    robots()
    respx.get("https://site.test/p").respond(html=ARTICLE)
    calls = []
    import contextlib

    @contextlib.asynccontextmanager
    async def slot(host, min_interval=None, concurrency=None):
        calls.append((min_interval, concurrency))
        yield

    monkeypatch.setattr(politeness.host_limiter, "slot", slot)
    await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=0), FULL)
    assert calls and set(calls) == {(3.0, 1)}
    calls.clear()
    await svc.db.level_set("site.test", 3)
    await svc.scrape(ScrapeRequest(url="https://site.test/p", rudeness=3, fresh=True), FULL)  # starts at 3: no local
    assert not calls


async def test_host_limiter_concurrency_per_slot():
    lim = politeness.HostLimiter()
    running = peak = 0

    async def work():
        nonlocal running, peak
        async with lim.slot("a.test", min_interval=0, concurrency=2):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1

    await asyncio.gather(*(work() for _ in range(6)))
    assert peak == 2


@respx.mock
async def test_free_policy_level1_rerenders_locally(make_service, monkeypatch):
    svc = await make_service(scrapfly_api_key="k")
    monkeypatch.setattr(type(pool), "available", property(lambda self: True))
    renders = []

    async def fake_render(url, ua, timeout_ms=45000):
        renders.append(ua)
        return ARTICLE, 200, url
    monkeypatch.setattr(pool, "render", fake_render)
    robots()
    respx.get("https://site.test/spa").respond(html="<html><body><div id=root></div>" + "<script></script>" * 6
                                                   + "</body></html>")
    sf = respx.get(SF)
    r = await svc.scrape(ScrapeRequest(url="https://site.test/spa"), FREE)
    assert r.meta.provider == "local" and r.meta.rudeness_used == 1 and "hello world" in r.content
    assert renders == [svc.settings.user_agent]  # browser UA, never the polite one; no render at level 0
    assert not sf.called


@respx.mock
async def test_map_uses_level_ua(make_service):
    svc = await make_service()
    robots()
    respx.get("https://site.test/sitemap.xml").respond(404)
    respx.get("https://site.test/sitemap_index.xml").respond(404)
    home = respx.get("https://site.test/").respond(html='<a href="/a">a</a>')
    await svc.map(MapRequest(url="https://site.test/", rudeness=0), FULL)
    assert home.calls.last.request.headers["user-agent"].startswith("scrapegate/")
