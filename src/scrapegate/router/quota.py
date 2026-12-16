"""Quota periods and the hard spend stop."""

from __future__ import annotations

import asyncio
import calendar
from dataclasses import dataclass
from datetime import datetime, timezone

from scrapegate.config import ProviderConfig
from scrapegate.db import DB


def _clamp_day(year: int, month: int, day: int) -> int:
    return min(day, calendar.monthrange(year, month)[1])


def period_bounds(cfg: ProviderConfig, now: datetime | None = None) -> tuple[datetime | None, datetime | None]:
    """(period start, next reset) in UTC. one_time -> (epoch, None); unlimited -> (None, None)."""
    if cfg.kind == "unlimited":
        return None, None
    if cfg.kind == "one_time":
        return datetime.fromtimestamp(0, timezone.utc), None
    now = now or datetime.now(timezone.utc)
    d = _clamp_day(now.year, now.month, cfg.reset_day)
    start = now.replace(day=d, hour=0, minute=0, second=0, microsecond=0)
    if now < start:  # reset day not reached yet this month -> period began last month
        y, m = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
        start = start.replace(year=y, month=m, day=_clamp_day(y, m, cfg.reset_day))
    y, m = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    nxt = start.replace(year=y, month=m, day=_clamp_day(y, m, cfg.reset_day))
    return start, nxt


@dataclass
class QuotaStatus:
    cap: float | None
    used: float
    remaining: float | None
    period_start: datetime | None
    resets_at: datetime | None

    @property
    def fraction_left(self) -> float:
        if self.cap is None or self.cap <= 0:
            return 1.0
        return max(0.0, (self.remaining or 0) / self.cap)


class QuotaManager:
    def __init__(self, db: DB):
        self.db = db
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, provider: str) -> asyncio.Lock:
        return self._locks.setdefault(provider, asyncio.Lock())

    async def status(self, provider: str, cfg: ProviderConfig) -> QuotaStatus:
        start, resets = period_bounds(cfg)
        if start is None or cfg.monthly_cap is None:
            used = await self.db.used_since(provider, start.timestamp()) if start else 0.0
            return QuotaStatus(cap=None, used=used, remaining=None, period_start=start, resets_at=resets)
        used = await self.db.used_since(provider, start.timestamp())
        return QuotaStatus(cap=cfg.monthly_cap, used=used, remaining=max(0.0, cfg.monthly_cap - used),
                           period_start=start, resets_at=resets)

    async def try_reserve(self, provider: str, cfg: ProviderConfig, op: str, cost: float) -> int | None:
        """Atomically check the hard cap and reserve `cost`. Returns ledger id, or None if it would exceed."""
        async with self.lock(provider):
            st = await self.status(provider, cfg)
            if st.cap is not None and st.used + cost > st.cap:
                return None
            if cost <= 0 and st.cap is None:
                return -1  # nothing to track
            return await self.db.reserve(provider, op, cost)

    async def settle(self, ledger_id: int, credits: float, note: str | None = None) -> None:
        if ledger_id < 0:
            return
        if credits <= 0:
            await self.db.release(ledger_id)
        else:
            await self.db.finalize(ledger_id, credits, note)
