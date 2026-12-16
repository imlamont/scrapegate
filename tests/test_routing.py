import httpx
import pytest
import respx

from scrapegate.config import POLICIES
from scrapegate.router.engine import RoutingError
from scrapegate.router.quota import period_bounds
from scrapegate.config import ProviderConfig
from scrapegate.schemas import ScrapeRequest, SearchRequest
from datetime import datetime, timezone

FULL, FREE = POLICIES["full"], POLICIES["free"]
SX = {"results": [{"title": f"r{i}", "url": f"https://e.com/{i}", "content": "c", "engines": ["x"]}
                  for i in range(10)]}
TAVILY = {"results": [{"title": "t", "url": "https://t.com", "content": "c"}]}
BRAVE = {"web": {"results": [{"title": "b", "url": "https://b.com", "description": "d"}]}}
ARTICLE = "<html><head><title>A</title></head><body><article>" + "<p>hello world text</p>" * 80 + "</article></body></html>"
WALL = "<html><head><title>Just a moment...</title></head><body>cf-chl- challenge</body></html>"


@respx.mock
async def test_searxng_first(make_service):
    svc = await make_service(tavily_api_key="k")
    respx.get("http://searxng.test/search").respond(json=SX)
    tav = respx.post("https://api.tavily.com/search").respond(json=TAVILY)
    r = await svc.search(SearchRequest(q="x", n=5), FULL)
    assert r.meta.provider == "searxng" and len(r.results) == 5
    assert not tav.called


@respx.mock
async def test_search_falls_back_when_searxng_down(make_service):
    svc = await make_service(tavily_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    respx.post("https://api.tavily.com/search").respond(json=TAVILY)
    r = await svc.search(SearchRequest(q="x"), FULL)
    assert r.meta.provider == "tavily"
    assert (await svc.usage())["tavily"]["used"] == 1


@respx.mock
async def test_free_policy_never_calls_paid(make_service):
    svc = await make_service(tavily_api_key="k", brave_api_key="k", serper_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    paid = [respx.post("https://api.tavily.com/search").respond(json=TAVILY),
            respx.get(url__startswith="https://api.search.brave.com").respond(json=BRAVE),
            respx.post("https://google.serper.dev/search").respond(json={"organic": []})]
    with pytest.raises(RoutingError) as ei:
        await svc.search(SearchRequest(q="x"), FREE)
    assert ei.value.status == 502 and "free" in ei.value.message
    assert not any(r.called for r in paid)


@respx.mock
async def test_cap_reached_skips_provider(make_service):
    svc = await make_service(caps={"tavily": 1}, tavily_api_key="k", brave_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    tav = respx.post("https://api.tavily.com/search").respond(json=TAVILY)
    respx.get(url__startswith="https://api.search.brave.com").respond(json=BRAVE)
    first = await svc.search(SearchRequest(q="a", fresh=True), FULL)
    second = await svc.search(SearchRequest(q="b", fresh=True), FULL)
    providers = {first.meta.provider, second.meta.provider}
    assert providers == {"tavily", "brave"}
    assert tav.call_count == 1  # never more than its cap


@respx.mock
async def test_all_capped_returns_429(make_service):
    svc = await make_service(caps={"tavily": 0}, tavily_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    tav = respx.post("https://api.tavily.com/search").respond(json=TAVILY)
    with pytest.raises(RoutingError) as ei:
        await svc.search(SearchRequest(q="x", provider="tavily"), FULL)
    assert ei.value.status == 429 and "tavily" in ei.value.resets
    assert not tav.called


@respx.mock
async def test_cache_hit_costs_nothing(make_service):
    svc = await make_service(tavily_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    tav = respx.post("https://api.tavily.com/search").respond(json=TAVILY)
    await svc.search(SearchRequest(q="x"), FULL)
    r = await svc.search(SearchRequest(q="x"), FULL)
    assert r.meta.cached and tav.call_count == 1


@respx.mock
async def test_scrape_local_ok(make_service):
    svc = await make_service()
    respx.get("https://site.test/a").respond(html=ARTICLE)
    r = await svc.scrape(ScrapeRequest(url="https://site.test/a"), FREE)
    assert r.meta.provider == "local" and "hello world" in r.content and r.title == "A"


@respx.mock
async def test_scrape_block_escalates_with_antibot(make_service):
    svc = await make_service(scrapfly_api_key="k")
    respx.get("https://site.test/b").respond(403, html=WALL)
    respx.get(url__startswith="https://r.jina.ai/").respond(451, json={"code": 451})
    sf = respx.get(url__startswith="https://api.scrapfly.io/scrape").respond(
        json={"result": {"success": True, "content": ARTICLE, "status_code": 200, "url": "https://site.test/b"}},
        headers={"x-scrapfly-api-cost": "30"})
    r = await svc.scrape(ScrapeRequest(url="https://site.test/b"), FULL)
    assert r.meta.provider == "scrapfly" and r.meta.credits_used == 30
    assert "asp=true" in str(sf.calls.last.request.url)
    # domain hint: next request skips straight to scrapfly
    r2 = await svc.scrape(ScrapeRequest(url="https://site.test/b?2"), FULL)
    assert [a.provider for a in r2.meta.attempts] == ["scrapfly"]


@respx.mock
async def test_scrape_404_stops(make_service):
    svc = await make_service(scrapfly_api_key="k")
    respx.get("https://site.test/missing").respond(404, html="nope")
    sf = respx.get(url__startswith="https://api.scrapfly.io/scrape")
    with pytest.raises(RoutingError) as ei:
        await svc.scrape(ScrapeRequest(url="https://site.test/missing"), FULL)
    assert ei.value.status == 404 and not sf.called


@respx.mock
async def test_failed_call_releases_reservation(make_service):
    svc = await make_service(tavily_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    respx.post("https://api.tavily.com/search").respond(500, text="boom")
    with pytest.raises(RoutingError):
        await svc.search(SearchRequest(q="x"), FULL)
    assert (await svc.usage())["tavily"]["used"] == 0


@respx.mock
async def test_bad_key_cools_down(make_service):
    svc = await make_service(tavily_api_key="k", brave_api_key="k")
    respx.get("http://searxng.test/search").mock(side_effect=httpx.ConnectError("down"))
    tav = respx.post("https://api.tavily.com/search").respond(401, text="invalid api key")
    respx.get(url__startswith="https://api.search.brave.com").respond(json=BRAVE)
    await svc.search(SearchRequest(q="a"), FULL)
    await svc.search(SearchRequest(q="b"), FULL)
    assert tav.call_count == 1


def test_period_bounds():
    cfg = ProviderConfig(kind="monthly", reset_day=15)
    s, n = period_bounds(cfg, datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert (s.month, s.day, n.month, n.day) == (11, 15, 12, 15)
    s, n = period_bounds(ProviderConfig(kind="monthly", reset_day=31), datetime(2027, 2, 28, 5, tzinfo=timezone.utc))
    assert (s.month, s.day, n.month, n.day) == (2, 28, 3, 31)


@respx.mock
async def test_local_browser_retry_rescues_js_shell(make_service, monkeypatch):
    from scrapegate.browser import pool
    svc = await make_service(scrapfly_api_key="k")
    monkeypatch.setattr(type(pool), "available", property(lambda self: True))

    async def fake_render(url, ua, timeout_ms=45000):
        return ARTICLE, 200, url
    monkeypatch.setattr(pool, "render", fake_render)
    respx.get("https://site.test/spa").respond(html="<html><body><div id=root></div>" + "<script></script>" * 6
                                                   + "</body></html>")
    sf = respx.get(url__startswith="https://api.scrapfly.io/scrape")
    r = await svc.scrape(ScrapeRequest(url="https://site.test/spa"), FREE)
    assert r.meta.provider == "local" and "hello world" in r.content and not sf.called


@respx.mock
async def test_browser_failure_keeps_blocked_signal(make_service, monkeypatch):
    from scrapegate.browser import pool
    svc = await make_service(scrapfly_api_key="k")
    monkeypatch.setattr(type(pool), "available", property(lambda self: True))

    async def broken_render(url, ua, timeout_ms=45000):
        raise RuntimeError("browser down")
    monkeypatch.setattr(pool, "render", broken_render)
    respx.get("https://site.test/w").respond(403, html=WALL)
    respx.get(url__startswith="https://r.jina.ai/").respond(451, json={"code": 451})
    sf = respx.get(url__startswith="https://api.scrapfly.io/scrape").respond(
        json={"result": {"success": True, "content": ARTICLE, "status_code": 200}})
    r = await svc.scrape(ScrapeRequest(url="https://site.test/w"), FULL)
    assert r.meta.provider == "scrapfly" and "asp=true" in str(sf.calls.last.request.url)
