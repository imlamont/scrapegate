import os

os.environ.setdefault("SCRAPEGATE_DISABLE_BROWSER", "1")  # tests never launch a real browser

import httpx
import pytest
import pytest_asyncio
import yaml

from scrapegate.config import ProvidersFile, Settings
from scrapegate.db import DB
from scrapegate.service import Service

PROVIDERS = yaml.safe_load(open("config/providers.yaml"))


def make_settings(**keys) -> Settings:
    # _env_file=None: tests must not pick up real provider keys from a developer's .env
    return Settings(_env_file=None, SEARXNG_URL="http://searxng.test", **{k.upper(): v for k, v in keys.items()})


@pytest_asyncio.fixture
async def make_service():
    made = []

    async def _make(caps: dict | None = None, **keys):
        data = yaml.safe_load(yaml.safe_dump(PROVIDERS))
        for name, cap in (caps or {}).items():
            data["providers"][name]["monthly_cap"] = cap
        db = DB(":memory:")
        await db.connect()
        client = httpx.AsyncClient()
        svc = Service(make_settings(**keys), ProvidersFile.model_validate(data), db, client)
        made.append((db, client))
        return svc

    yield _make
    for db, client in made:
        await client.aclose()
        await db.close()


@pytest.fixture(autouse=True)
def _fake_dns(monkeypatch):
    """Resolve *.test hosts to a public address so mocked tests pass the SSRF guard; other hosts resolve normally."""
    from scrapegate import netguard

    real = netguard._resolve

    async def fake(host: str, port: int) -> list[str]:
        if host.endswith(".test"):
            return ["93.184.215.14"]
        return await real(host, port)

    monkeypatch.setattr(netguard, "_resolve", fake)
    netguard._cache.clear()
    for var in ("SCRAPEGATE_ALLOW_PRIVATE", "SCRAPEGATE_ALLOW_HOSTS"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _politeness_reset(monkeypatch):
    """Fresh limiter/robots state per test; no host pacing so tests stay fast; waits are skipped but recorded."""
    from scrapegate import politeness
    from scrapegate.providers import base

    monkeypatch.setenv("SCRAPEGATE_HOST_INTERVAL", "0")
    monkeypatch.delenv("SCRAPEGATE_CRAWL_DELAY", raising=False)
    politeness.host_limiter.reset()
    politeness.robots.reset()
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(politeness, "_sleep", fake_sleep)
    monkeypatch.setattr(base, "_sleep", fake_sleep)
    monkeypatch.setattr(politeness, "recorded_sleeps", sleeps, raising=False)
    yield sleeps
    politeness.host_limiter.reset()
    politeness.robots.reset()
