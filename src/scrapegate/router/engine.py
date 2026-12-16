"""Registry, candidate selection, and the fallback executor."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from scrapegate.config import Policy, ProvidersFile, Settings
from scrapegate.db import DB
from scrapegate.politeness import ProviderLimiter
from scrapegate.providers import ADAPTERS, Provider, ProviderError
from scrapegate.router.quota import QuotaManager
from scrapegate.schemas import Attempt

log = logging.getLogger("scrapegate.router")

COOLDOWN = {"auth": 3600.0, "rate_limited": 60.0, "quota": 6 * 3600.0}


class RoutingError(Exception):
    """No provider could serve the request."""

    def __init__(self, status: int, message: str, attempts: list[Attempt], resets: dict[str, str] | None = None,
                 retry_after: float | None = None, kind: str | None = None, rudeness: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.attempts = attempts
        self.resets = resets or {}
        self.retry_after = retry_after
        self.kind = kind  # why the request failed (a ProviderError kind, or "unavailable"); None for caps/limits
        self.rudeness = rudeness  # {"used_max": level tried up to, "needed": level that may be needed}

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"error": self.message, "attempts": [a.model_dump() for a in self.attempts]}
        if self.resets:
            d["resets"] = self.resets
        if self.retry_after is not None:
            d["retry_after"] = math.ceil(self.retry_after)
        if self.rudeness is not None:
            d["rudeness"] = self.rudeness
        return d


@dataclass
class Outcome:
    value: Any
    provider: str
    credits: float
    attempts: list[Attempt] = field(default_factory=list)
    request: Any = None  # the (possibly escalated) request that succeeded
    partial: bool = False


class Router:
    def __init__(self, settings: Settings, pconf: ProvidersFile, db: DB, client: httpx.AsyncClient):
        self.settings = settings
        self.pconf = pconf
        self.db = db
        self.quota = QuotaManager(db)
        self.providers: dict[str, Provider] = {}
        for name, cfg in pconf.providers.items():
            cls = ADAPTERS.get(name)
            if cls is None:
                log.warning("providers.yaml lists unknown provider %r: ignored", name)
                continue
            self.providers[name] = cls(settings, cfg, client)
        self.limiters: dict[str, ProviderLimiter] = {}
        for name, p in self.providers.items():
            rl = p.config.rate_limit
            self.limiters[name] = ProviderLimiter(rl.rps, rl.burst, rl.concurrency) if rl else ProviderLimiter()
        self.cooldowns: dict[str, tuple[float, str]] = {}

    # ---------- selection ----------
    def permitted(self, p: Provider, policy: Policy) -> bool:
        if p.tier > policy.max_tier:
            return False
        return policy.allowed_providers is None or p.name in policy.allowed_providers

    def candidates(self, op: str, policy: Policy, needs: set[str] = frozenset(),
                   explicit: str | None = None) -> list[Provider]:
        if explicit:
            p = self.providers.get(explicit)
            if p is None:
                raise RoutingError(400, f"unknown provider {explicit!r}", [])
            if not self.permitted(p, policy):
                raise RoutingError(403, f"provider {explicit!r} not allowed for this API key ({policy.name})", [])
            if not p.enabled:
                raise RoutingError(400, f"provider {explicit!r} has no API key configured", [])
            if not p.supports(op):
                raise RoutingError(400, f"provider {explicit!r} does not support {op}", [])
            return [p]
        return [p for p in self.providers.values()
                if p.enabled and p.supports(op) and self.permitted(p, policy)
                and needs <= p.capabilities]

    async def ordered(self, op: str, cands: list[Provider]) -> list[Provider]:
        keyed = []
        for p in cands:
            st = await self.quota.status(p.name, p.config)
            keyed.append(((p.rank(op), -st.fraction_left, p.name), p))
        return [p for _, p in sorted(keyed, key=lambda kv: kv[0])]

    # ---------- execution ----------
    async def execute(
        self,
        op: str,
        req: Any,
        policy: Policy,
        call: Callable[[Provider, Any], Awaitable[Any]],
        *,
        needs: set[str] = frozenset(),
        explicit: str | None = None,
        max_credits: float | None = None,
        escalate: Callable[[Any, list[ProviderError], Provider], Any] | None = None,
        better: Callable[[Any, Any], bool] | None = None,
        only: set[str] | None = None,
        stop_on: set[str] = frozenset(),
        honor_target_limits: bool = True,
    ) -> Outcome:
        """Try candidates in order until one succeeds.

        escalate(req, errors_so_far, next_provider) may return an upgraded request (e.g. render_js/antibot)
        for later providers after a block.
        only restricts candidates to those names. stop_on lists provider error kinds that end the whole attempt
        chain at once (RoutingError carrying that kind). honor_target_limits=False lets target_rate_limited and
        robots_disallowed fall through to the next candidate instead of raising.
        """
        cands = self.candidates(op, policy, needs, explicit)
        if only is not None:
            cands = [p for p in cands if p.name in only]
        cands = await self.ordered(op, cands)
        if not cands:
            raise RoutingError(503, f"no enabled provider supports {op} under policy '{policy.name}'"
                               + (f" with {sorted(needs)}" if needs else ""), [], kind="unavailable")

        attempts: list[Attempt] = []
        partial: Outcome | None = None
        errors: list[ProviderError] = []
        for p in cands:
            cd = self.cooldowns.get(p.name)
            if cd and cd[0] > time.time():
                attempts.append(Attempt(provider=p.name, outcome="skipped", reason=f"cooling down: {cd[1]}"))
                continue
            preq = escalate(req, errors, p) if (escalate and errors) else req
            cost = p.estimate(op, preq)
            if max_credits is not None and cost > max_credits:
                attempts.append(Attempt(provider=p.name, outcome="skipped",
                                        reason=f"est. {cost} credits > max_credits {max_credits}"))
                continue
            try:
                async with self.limiters[p.name].acquire(timeout=10):
                    ledger_id = await self.quota.try_reserve(p.name, p.config, op, cost)
                    if ledger_id is None:
                        attempts.append(Attempt(provider=p.name, outcome="skipped", reason="free quota cap reached"))
                        continue
                    try:
                        value = await call(p, preq)
                    except ProviderError as e:
                        await self.quota.settle(ledger_id, e.credits, f"failed: {e.kind}")
                        attempts.append(Attempt(provider=p.name, outcome="failed", reason=str(e)[:300]))
                        log.info("%s %s failed: %s", op, p.name, e)
                        if e.kind in COOLDOWN:
                            dur = max(e.retry_after, 1.0) if (e.retry_after is not None
                                                              and e.kind in ("rate_limited", "quota")) \
                                else COOLDOWN[e.kind]
                            self.cooldowns[p.name] = (time.time() + dur, e.kind)
                        if e.partial is not None and (partial is None or (better and better(e.partial, partial.value))):
                            partial = Outcome(e.partial, p.name, e.credits, request=preq, partial=True)
                        if e.kind == "bad_request" and e.status == 400 and "blocked target" in e.message:
                            raise RoutingError(400, e.message, attempts) from e
                        if e.kind == "bad_request" and e.status in (404, 410):
                            raise RoutingError(404, f"target not found (HTTP {e.status})", attempts) from e
                        if e.kind == "target_rate_limited" and honor_target_limits:
                            raise RoutingError(
                                429, f"target site is rate limiting requests; retry after {int(e.retry_after or 0)}s",
                                attempts, retry_after=e.retry_after, kind=e.kind) from e
                        if e.kind == "robots_disallowed" and honor_target_limits:
                            raise RoutingError(403, "disallowed by robots.txt", attempts, kind=e.kind) from e
                        if e.kind in stop_on:
                            if partial is not None:
                                partial.attempts = attempts
                                return partial
                            raise RoutingError(403 if e.kind == "blocked" else 502, f"{p.name} failed: {e}",
                                               attempts, kind=e.kind) from e
                        errors.append(e)
                        continue
                    except Exception as e:  # adapter bug or unexpected payload: treat as transient
                        await self.quota.settle(ledger_id, 0)
                        attempts.append(Attempt(provider=p.name, outcome="failed",
                                                reason=f"{type(e).__name__}: {e}"[:300]))
                        log.exception("%s %s crashed", op, p.name)
                        errors.append(ProviderError("transient", str(e)))
                        continue
            except asyncio.TimeoutError:
                attempts.append(Attempt(provider=p.name, outcome="skipped", reason="client-side rate limit: busy"))
                continue
            credits = getattr(value, "credits", None)
            credits = float(credits) if credits is not None else cost
            await self.quota.settle(ledger_id, credits)
            attempts.append(Attempt(provider=p.name, outcome="ok"))
            return Outcome(value, p.name, credits, attempts, request=preq)

        if partial is not None:
            partial.attempts = attempts
            return partial
        if attempts and all(a.outcome == "skipped" and "quota" in (a.reason or "") for a in attempts):
            resets = {}
            for p in cands:
                st = await self.quota.status(p.name, p.config)
                if st.resets_at:
                    resets[p.name] = st.resets_at.isoformat()
            raise RoutingError(429, "free quota exhausted for every eligible provider", attempts, resets)
        throttled = bool(attempts) and all(
            a.outcome == "skipped" and (a.reason or "").startswith(("cooling down: rate_limited", "cooling down: quota",
                                                                     "client-side rate limit"))
            or a.outcome == "failed" and (a.reason or "").startswith("rate_limited")
            for a in attempts)
        if throttled:
            now = time.time()
            soonest = min((self.cooldowns[p.name][0] - now for p in cands
                           if p.name in self.cooldowns and self.cooldowns[p.name][0] > now), default=None)
            ra = float(math.ceil(soonest)) if soonest is not None else 5.0  # client-side limiter: retry shortly
            raise RoutingError(429, "all eligible providers are rate limited; retry later", attempts, retry_after=ra)
        msg = "all providers failed"
        if policy.max_tier == 0:
            msg += " (this API key is limited to free, unlimited sources)"
        kinds = [e.kind for e in errors]
        kind = next((k for k in ("blocked", "empty", "target_rate_limited", "transient") if k in kinds),
                    kinds[-1] if kinds else "transient")
        raise RoutingError(502, msg, attempts, kind=kind)

    def status_cooldowns(self) -> dict[str, dict[str, Any]]:
        now = time.time()
        return {k: {"until": v[0], "reason": v[1]} for k, v in self.cooldowns.items() if v[0] > now}
