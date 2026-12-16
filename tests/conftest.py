import httpx
import pytest
import pytest_asyncio
import yaml

from scrapegate.config import ProvidersFile, Settings
from scrapegate.db import DB
from scrapegate.service import Service

PROVIDERS = yaml.safe_load(open("config/providers.yaml"))


def make_settings(**keys) -> Settings:
    return Settings(SEARXNG_URL="http://searxng.test", **{k.upper(): v for k, v in keys.items()})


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
