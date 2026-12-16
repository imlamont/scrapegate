"""Provider adapter interface and shared helpers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

import httpx

from scrapegate.config import ProviderConfig, Settings
from scrapegate.politeness import backoff_delay, parse_retry_after
from scrapegate.schemas import MapRequest, ScrapeRequest, SearchRequest, SearchResult

ErrorKind = Literal["blocked", "quota", "auth", "rate_limited", "transient", "unsupported", "bad_request", "empty",
                 "target_rate_limited", "robots_disallowed"]

_sleep = asyncio.sleep  # tests monkeypatch this to skip waits


class ProviderError(Exception):
    """A provider call failed. `kind` drives the executor's fallback decision."""

    def __init__(self, kind: ErrorKind, message: str, *, credits: float = 0, status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.credits = credits  # credits charged despite the failure (usually 0)
        self.status = status
        self.retry_after = retry_after
        self.partial: Any = None  # a usable-but-weak result, returned if nothing better is found

    def __str__(self) -> str:
        return f"{self.kind}: {self.message}"


@dataclass
class SearchOut:
    results: list[SearchResult]
    credits: float | None = None  # actual cost if the provider reports it
    raw: Any = None


@dataclass
class ScrapeOut:
    content: str
    format: str
    final_url: str | None = None
    status_code: int | None = None
    title: str | None = None
    credits: float | None = None
    raw: Any = None


@dataclass
class MapOut:
    links: list[str]
    credits: float | None = None


@dataclass
class RemoteUsage:
    used: float | None = None
    limit: float | None = None
    remaining: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def classify_status(status: int, body: str = "") -> ErrorKind:
    if status in (401, 403) and ("key" in body.lower() or "auth" in body.lower() or "token" in body.lower()):
        return "auth"
    if status == 402:
        return "quota"
    if status == 429:
        low = body.lower()
        return "quota" if ("credit" in low or "quota" in low or "limit exceeded" in low) else "rate_limited"
    if status in (401, 403):
        return "auth"
    if status in (400, 404, 405, 422):
        return "bad_request"
    return "transient"


class Provider:
    """Base adapter. Subclasses implement the ops they list in `capabilities`."""

    name: ClassVar[str]
    capabilities: ClassVar[set[str]] = set()  # subset of {search, news, neural, scrape, js, antibot, map, crawl}
    key_attr: ClassVar[str | None] = None  # Settings attribute holding the API key

    def __init__(self, settings: Settings, config: ProviderConfig, client: httpx.AsyncClient):
        self.settings = settings
        self.config = config
        self.client = client

    @property
    def api_key(self) -> str | None:
        return getattr(self.settings, self.key_attr) if self.key_attr else None

    @property
    def enabled(self) -> bool:
        return self.key_attr is None or bool(self.api_key)

    @property
    def tier(self) -> int:
        return self.config.tier

    def supports(self, op: str) -> bool:
        return op in self.config.ops and op in self.capabilities

    def rank(self, op: str) -> int:
        return self.config.ops[op].rank

    def estimate(self, op: str, req: Any = None) -> float:
        oc = self.config.ops.get(op)
        if oc is None:
            return 0
        if isinstance(req, ScrapeRequest):
            if req.antibot and oc.cost_antibot is not None:
                return oc.cost_antibot
            if req.render_js and oc.cost_js is not None:
                return oc.cost_js
        if isinstance(req, SearchRequest) and op == "search" and self.name == "firecrawl":
            return oc.cost * max(1, -(-req.n // 10))
        return oc.cost

    async def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        """Send a request with a conservative retry policy.

        Retried: connection failures (request never processed) and 502/503/504 (<= 2 retries), and one retry of a
        429 whose Retry-After is short. Never retried: read timeouts (the provider may have processed and charged).
        """
        retries = 0
        rate_retried = False
        while True:
            try:
                resp = await self.client.request(method, url, **kw)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # never reached the provider: safe to retry
                if retries < 2:
                    await _sleep(backoff_delay(retries))
                    retries += 1
                    continue
                raise ProviderError("transient", f"http error: {e}") from e
            except httpx.TimeoutException as e:
                raise ProviderError("transient", f"timeout: {e}") from e
            except httpx.HTTPError as e:
                raise ProviderError("transient", f"http error: {e}") from e
            if resp.status_code < 400:
                return resp
            body = resp.text[:500]
            status = resp.status_code
            if status in (502, 503, 504):
                ra = parse_retry_after(resp.headers)
                if retries < 2 and (ra is None or ra <= 10):
                    await _sleep(ra if ra is not None else backoff_delay(retries))
                    retries += 1
                    continue
                raise ProviderError("transient", f"HTTP {status}: {body}", status=status, retry_after=ra)
            if status == 429:
                ra = parse_retry_after(resp.headers)
                kind = classify_status(status, body)
                if kind == "rate_limited" and ra is not None and ra <= 5 and not rate_retried:
                    rate_retried = True
                    await _sleep(ra)
                    continue
                raise ProviderError(kind, f"HTTP {status}: {body}", status=status, retry_after=ra)
            raise ProviderError(classify_status(status, body), f"HTTP {status}: {body}", status=status)

    # ---- ops (override) ----
    async def search(self, req: SearchRequest) -> SearchOut:
        raise ProviderError("unsupported", f"{self.name} does not support search")

    async def scrape(self, req: ScrapeRequest) -> ScrapeOut:
        raise ProviderError("unsupported", f"{self.name} does not support scrape")

    async def map(self, req: MapRequest) -> MapOut:
        raise ProviderError("unsupported", f"{self.name} does not support map")

    async def remote_usage(self) -> RemoteUsage | None:
        """Provider-reported usage, if the provider exposes it."""
        return None
