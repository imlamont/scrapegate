from __future__ import annotations

import httpx
import pytest
import respx

from scrapegate import netguard
from scrapegate.config import POLICIES
from scrapegate.netguard import BlockedTarget, check_url, is_public_ip
from scrapegate.router.engine import RoutingError
from scrapegate.schemas import ScrapeRequest


@pytest.mark.parametrize("ip", ["10.0.0.1", "192.168.8.117", "172.16.5.5", "127.0.0.1", "169.254.169.254",
                                "100.64.0.1", "100.127.255.254", "0.0.0.0", "224.0.0.1", "::1", "fe80::1",
                                "fd00::1", "fc00::1", "::ffff:192.168.1.1", "::ffff:127.0.0.1", "garbage"])
def test_private_ips_rejected(ip):
    assert not is_public_ip(ip)


@pytest.mark.parametrize("ip", ["93.184.215.14", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_ips_accepted(ip):
    assert is_public_ip(ip)


@pytest.mark.parametrize("url", ["http://localhost/", "http://foo.localhost/", "http://printer.local/",
                                 "http://db.internal/", "http://192.168.8.1/", "http://[::1]/",
                                 "ftp://93.184.215.14/", "file:///etc/passwd"])
async def test_blocked_urls(url):
    with pytest.raises(BlockedTarget, match="blocked target"):
        await check_url(url)


async def test_public_literal_skips_dns(monkeypatch):
    async def boom(host, port):
        raise AssertionError("DNS used")

    monkeypatch.setattr(netguard, "_resolve", boom)
    await check_url("http://93.184.215.14/")


async def test_hostname_resolving_private_blocked(monkeypatch):
    async def res(host, port):
        return ["93.184.215.14", "10.0.0.5"]

    monkeypatch.setattr(netguard, "_resolve", res)
    with pytest.raises(BlockedTarget):
        await check_url("http://sneaky.example/")


async def test_dns_failure_blocked(monkeypatch):
    async def res(host, port):
        raise OSError("nxdomain")

    monkeypatch.setattr(netguard, "_resolve", res)
    with pytest.raises(BlockedTarget, match="cannot resolve"):
        await check_url("http://nope.example/")


async def test_allow_private_bypass(monkeypatch):
    monkeypatch.setenv("SCRAPEGATE_ALLOW_PRIVATE", "1")
    await check_url("http://127.0.0.1/")


async def test_allow_hosts_bypass(monkeypatch):
    monkeypatch.setenv("SCRAPEGATE_ALLOW_HOSTS", "Nas.local, other")
    await check_url("http://nas.local/")
    with pytest.raises(BlockedTarget):
        await check_url("http://printer.local/")


async def test_service_scrape_blocks_lan(make_service):
    svc = await make_service()
    with respx.mock(assert_all_called=False) as m:
        with pytest.raises(RoutingError) as ei:
            await svc.scrape(ScrapeRequest(url="http://192.168.8.117:4000/"), POLICIES["full"])
        assert ei.value.status == 400
        assert m.calls.call_count == 0


async def test_local_redirect_to_loopback_blocked(make_service):
    svc = await make_service()
    local = svc.router.providers["local"]
    with respx.mock(assert_all_called=False) as m:
        m.get("http://93.184.215.14/").respond(302, headers={"location": "http://127.0.0.1/admin"})
        loopback = m.get("http://127.0.0.1/admin").respond(200, text="secret")
        with pytest.raises(Exception) as ei:
            await local._fetch("http://93.184.215.14/")
        assert ei.value.kind == "bad_request" and ei.value.status == 400
        assert not loopback.called


async def test_local_follows_public_redirect(make_service):
    svc = await make_service()
    local = svc.router.providers["local"]
    with respx.mock() as m:
        m.get("http://93.184.215.14/").respond(301, headers={"location": "/next"})
        m.get("http://93.184.215.14/next").respond(200, text="ok")
        r = await local._fetch("http://93.184.215.14/")
        assert r.status_code == 200 and r.text == "ok" and str(r.url).endswith("/next")
