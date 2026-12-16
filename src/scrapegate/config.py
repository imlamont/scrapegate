"""Settings from env (.env) plus provider/key config from YAML files."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import AliasChoices, BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    db_path: Path = Field(Path("data/scrapegate.db"), alias="SCRAPEGATE_DB")
    providers_file: Path = Field(Path("config/providers.yaml"), alias="SCRAPEGATE_PROVIDERS")
    keys_file: Path = Field(Path("config/keys.yaml"), alias="SCRAPEGATE_KEYS")
    searxng_url: str = Field("http://localhost:8001", alias="SEARXNG_URL")
    user_agent: str = Field(
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0 Safari/537.36",
        alias="SCRAPEGATE_USER_AGENT",
    )
    http_timeout: float = Field(30.0, alias="SCRAPEGATE_HTTP_TIMEOUT")

    # Provider API keys: a provider is enabled only when its key is set.
    exa_api_key: str | None = Field(None, validation_alias=AliasChoices("EXA_API_KEY", "EXA_KEY"))
    scrapfly_api_key: str | None = Field(None, validation_alias=AliasChoices("SCRAPFLY_API_KEY", "SCRAPFLY_KEY"))
    tavily_api_key: str | None = Field(None, validation_alias=AliasChoices("TAVILY_API_KEY", "TAVILY_KEY"))
    brave_api_key: str | None = Field(None, validation_alias=AliasChoices("BRAVE_API_KEY", "BRAVE_KEY"))
    serper_api_key: str | None = Field(None, validation_alias=AliasChoices("SERPER_API_KEY", "SERPER_KEY"))
    firecrawl_api_key: str | None = Field(None, validation_alias=AliasChoices("FIRECRAWL_API_KEY", "FIRECRAWL_KEY"))
    scraperapi_api_key: str | None = Field(None, validation_alias=AliasChoices("SCRAPERAPI_API_KEY", "SCRAPERAPI_KEY"))
    jina_api_key: str | None = Field(None, validation_alias=AliasChoices("JINA_API_KEY", "JINA_KEY"))


class OpConfig(BaseModel):
    rank: int = 100
    cost: float = 1
    cost_js: float | None = None
    cost_antibot: float | None = None


class RateLimit(BaseModel):
    """Client-side limits applied before calling a provider (so we never trip its server-side limiter)."""
    rps: float | None = None
    burst: int = 1
    concurrency: int | None = None


class ProviderConfig(BaseModel):
    tier: int = 1
    kind: Literal["monthly", "one_time", "unlimited"] = "monthly"
    monthly_cap: float | None = None
    reset_day: int = 1
    ops: dict[str, OpConfig] = {}
    rate_limit: RateLimit | None = None


class LevelPacing(BaseModel):
    host_interval: float = 1.0  # min seconds between request starts to the same target host
    host_concurrency: int = 2  # max concurrent requests per target host


DEFAULT_PACING = {0: LevelPacing(host_interval=3.0, host_concurrency=1),
                  1: LevelPacing(host_interval=1.0, host_concurrency=2),
                  2: LevelPacing(host_interval=1.0, host_concurrency=2),
                  3: LevelPacing(host_interval=0.25, host_concurrency=4)}


class RudenessConfig(BaseModel):
    levels: dict[int, LevelPacing] = {}
    memory_days: float = 7  # how long a domain's successful level is remembered

    @model_validator(mode="after")
    def _fill_defaults(self) -> "RudenessConfig":
        for n, pacing in DEFAULT_PACING.items():
            self.levels.setdefault(n, pacing)
        return self


class ProvidersFile(BaseModel):
    providers: dict[str, ProviderConfig]
    rudeness: RudenessConfig = RudenessConfig()
    cache_ttl: dict[str, int] = {"search": 21600, "scrape": 86400, "map": 86400}


class Policy(BaseModel):
    name: str
    max_tier: int = 2
    allowed_providers: list[str] | None = None  # None = any within max_tier
    rudeness_default: int = Field(1, ge=0, le=3)  # level used when a request does not ask for one
    rudeness_max: int = Field(1, ge=0, le=3)  # highest level this key may request


POLICIES = {
    "full": Policy(name="full", max_tier=2, rudeness_default=2, rudeness_max=3),
    "free": Policy(name="free", max_tier=0, rudeness_default=1, rudeness_max=1),
}


class KeyEntry(BaseModel):
    name: str
    sha256: str
    policy: str = "full"
    rudeness_default: int | None = Field(None, ge=0, le=3)
    rudeness_max: int | None = Field(None, ge=0, le=3)


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_providers_config() -> ProvidersFile:
    data = yaml.safe_load(get_settings().providers_file.read_text())
    return ProvidersFile.model_validate(data)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@lru_cache
def get_keys() -> dict[str, tuple[str, Policy]]:
    """sha256(key) -> (key name, policy)."""
    path = get_settings().keys_file
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    out: dict[str, tuple[str, Policy]] = {}
    for raw in data.get("keys", []):
        entry = KeyEntry.model_validate(raw)
        policy = POLICIES[entry.policy]
        upd = {k: v for k, v in (("rudeness_default", entry.rudeness_default),
                                 ("rudeness_max", entry.rudeness_max)) if v is not None}
        if upd:
            policy = policy.model_copy(update=upd)
        out[entry.sha256] = (entry.name, policy)
    return out


def resolve_key(key: str | None) -> tuple[str, Policy] | None:
    if not key:
        return None
    return get_keys().get(hash_key(key))
