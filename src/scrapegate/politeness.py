"""Polite-client helpers: Retry-After parsing, backoff, per-host pacing, provider rate limits, robots.txt."""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import logging
import os
import random
import time
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger("scrapegate.politeness")

# Single indirection for waits that tests may want to skip/record (HostLimiter pacing uses real time).
_sleep = asyncio.sleep


async def sleep(seconds: float) -> None:
    await _sleep(seconds)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def robots_mode() -> str:
    """'crawl' (default: only the crawler obeys robots.txt) | 'all' | 'off'."""
    mode = os.environ.get("SCRAPEGATE_ROBOTS", "crawl").strip().lower()
    return mode if mode in ("crawl", "all", "off") else "crawl"


def crawl_delay_floor() -> float:
    return max(0.0, _env_float("SCRAPEGATE_CRAWL_DELAY", 1.0))


def _clamp(v: float) -> float:
    return max(0.0, min(3600.0, v))


def parse_retry_after(headers: Any) -> float | None:
    """Seconds to wait per Retry-After (delta or HTTP-date) or rate-limit reset headers; None if absent."""
    if headers is None:
        return None

    def get(name: str) -> str | None:
        try:
            v = headers.get(name)
        except Exception:
            v = None
        if v is None and isinstance(headers, dict):
            for k, val in headers.items():
                if str(k).lower() == name.lower():
                    return str(val)
        return None if v is None else str(v)

    ra = get("Retry-After")
    if ra is not None:
        ra = ra.strip()
        try:
            return _clamp(float(ra))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(ra)
                return _clamp(dt.timestamp() - time.time())
            except (TypeError, ValueError, IndexError):
                pass
    for name in ("X-RateLimit-Reset", "RateLimit-Reset", "X-Ratelimit-Reset"):
        v = get(name)
        if v is None:
            continue
        try:
            n = float(v.strip())
        except ValueError:
            continue
        return _clamp(n - time.time() if n > 1e9 else n)
    return None


def backoff_delay(attempt: int, base: float = 0.5, cap: float = 30.0) -> float:
    """Exponential backoff with full jitter."""
    return random.uniform(0, min(cap, base * (2 ** attempt)))


def host_key(host_or_url: str) -> str:
    h = host_or_url
    if "//" in h:
        h = urlparse(h).netloc
    h = h.lower().rsplit("@", 1)[-1]
    if h.startswith("["):  # IPv6 literal
        h = h.split("]")[0] + "]"
    else:
        h = h.split(":")[0]
    return h.removeprefix("www.")


class HostLimiter:
    """Per-host pacing + backoff for direct fetches to target sites."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.interval = max(0.0, _env_float("SCRAPEGATE_HOST_INTERVAL", 1.0))
        self.concurrency = max(1, _env_int("SCRAPEGATE_HOST_CONCURRENCY", 2))
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._next_ok: dict[str, float] = {}  # earliest next request start (monotonic)
        self._blocked_until: dict[str, float] = {}

    def _sem(self, host: str) -> asyncio.Semaphore:
        sem = self._sems.get(host)
        if sem is None:
            sem = self._sems[host] = asyncio.Semaphore(self.concurrency)
        return sem

    @contextlib.asynccontextmanager
    async def slot(self, host: str, min_interval: float | None = None) -> AsyncIterator[None]:
        host = host_key(host)
        interval = self.interval if min_interval is None else min_interval
        async with self._sem(host):
            # Reserve our start time synchronously (no await between read and write) so waiters queue up.
            now = time.monotonic()
            start = max(now, self._next_ok.get(host, 0.0))
            self._next_ok[host] = start + interval
            if start > now:
                await asyncio.sleep(start - now)
            yield

    def backoff(self, host: str, seconds: float) -> None:
        host = host_key(host)
        until = time.monotonic() + max(0.0, seconds)
        self._blocked_until[host] = max(self._blocked_until.get(host, 0.0), until)

    def blocked_for(self, host: str) -> float:
        rem = self._blocked_until.get(host_key(host), 0.0) - time.monotonic()
        return rem if rem > 0 else 0.0


host_limiter = HostLimiter()


class ProviderLimiter:
    """Client-side limit for a provider API: token bucket (rps/burst) plus a concurrency cap."""

    def __init__(self, rps: float | None = None, burst: int = 1, concurrency: int | None = None):
        self.rps = rps
        self.burst = max(1, burst)
        self._tokens = float(self.burst)
        self._last = time.monotonic()
        self._sem = asyncio.Semaphore(concurrency) if concurrency else None
        self._lock = asyncio.Lock()

    @property
    def unlimited(self) -> bool:
        return self.rps is None and self._sem is None

    async def _take_token(self, deadline: float) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rps)  # type: ignore[operator]
                self._last = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                wait = (1 - self._tokens) / self.rps  # type: ignore[operator]
            if time.monotonic() + wait > deadline:
                raise asyncio.TimeoutError
            await asyncio.sleep(wait)

    @contextlib.asynccontextmanager
    async def acquire(self, timeout: float = 10.0) -> AsyncIterator[None]:
        deadline = time.monotonic() + timeout
        if self._sem is not None:
            await asyncio.wait_for(self._sem.acquire(), timeout)
        try:
            if self.rps:
                await self._take_token(deadline)
            yield
        finally:
            if self._sem is not None:
                self._sem.release()


Fetch = Callable[[str], Awaitable[httpx.Response]]


class RobotsCache:
    """robots.txt checker (RFC 9309 semantics), cached per scheme+netloc."""

    OK_TTL = 3600.0
    FAIL_TTL = 600.0

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._cache: dict[str, tuple[float, RobotFileParser | None]] = {}  # None = disallow all
        self.ua = os.environ.get("SCRAPEGATE_ROBOTS_UA", "scrapegate")

    async def _get(self, url: str, fetch: Fetch) -> RobotFileParser | None:
        p = urlparse(url)
        key = f"{p.scheme}://{p.netloc.lower()}"
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        rp: RobotFileParser | None
        ttl = self.OK_TTL
        try:
            resp = await fetch(f"{key}/robots.txt")
            if resp.status_code == 200:
                rp = RobotFileParser()
                rp.parse(resp.text.splitlines())
            elif 400 <= resp.status_code < 500:
                rp = RobotFileParser()
                rp.parse([])  # allow all
            else:
                rp, ttl = None, self.FAIL_TTL
        except Exception as e:
            log.info("robots.txt unreachable for %s: %s", key, e)
            rp, ttl = None, self.FAIL_TTL
        self._cache[key] = (time.monotonic() + ttl, rp)
        return rp

    async def can_fetch(self, url: str, fetch: Fetch) -> bool:
        rp = await self._get(url, fetch)
        return False if rp is None else rp.can_fetch(self.ua, url)

    async def crawl_delay(self, url: str, fetch: Fetch) -> float | None:
        rp = await self._get(url, fetch)
        if rp is None:
            return None
        d = rp.crawl_delay(self.ua)
        if d is not None:
            return float(d)
        rr = rp.request_rate(self.ua)
        if rr is not None and rr.requests:
            return rr.seconds / rr.requests
        return None


robots = RobotsCache()
