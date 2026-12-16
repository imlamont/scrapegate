"""Rudeness levels: an ordered ladder of increasingly assertive scraping techniques.

A scrape starts at the level remembered for the domain (or 0) and climbs until it succeeds or reaches the caller's
allowed maximum. Search is not affected. Pacing per level is configurable in providers.yaml (`rudeness:`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

from scrapegate import __version__
from scrapegate.config import DEFAULT_PACING, RudenessConfig


@dataclass(frozen=True)
class Level:
    level: int
    name: str
    honest_ua: bool  # identify as scrapegate instead of a browser
    browser: bool  # local fetch may re-render in a real browser
    robots_single: bool  # single scrapes obey robots.txt
    robots_crawl: bool  # crawls obey robots.txt
    providers: Literal["local", "free", "antibot"]  # local only | local + non-antibot APIs | antibot-capable APIs
    on_challenge: Literal["stop", "escalate"]  # a bot challenge ends this level (stop) or tries stronger providers
    honor_target_429: bool  # a target 429 stops the climb (True) or escalates through proxy providers (False)


LEVELS: dict[int, Level] = {
    0: Level(0, "polite", True, False, True, True, "local", "stop", True),
    1: Level(1, "standard", False, True, False, True, "free", "stop", True),
    2: Level(2, "assertive", False, True, False, True, "antibot", "escalate", True),
    3: Level(3, "rude", False, True, False, False, "antibot", "escalate", False),
}

_conf = RudenessConfig()


def configure(conf: RudenessConfig) -> None:
    global _conf
    _conf = conf


def memory_seconds() -> float:
    return _conf.memory_days * 86400


def polite_ua() -> str:
    return os.environ.get("SCRAPEGATE_POLITE_UA") or f"scrapegate/{__version__} (+https://github.com/imlamont/scrapegate)"


def pacing(level: int) -> tuple[float, int]:
    """(host interval seconds, per-host concurrency) for a level. SCRAPEGATE_HOST_INTERVAL overrides every level's
    interval; SCRAPEGATE_HOST_CONCURRENCY overrides every level's concurrency."""
    p = _conf.levels.get(level) or DEFAULT_PACING[level]
    interval, conc = p.host_interval, p.host_concurrency
    env_i = os.environ.get("SCRAPEGATE_HOST_INTERVAL")
    if env_i is not None:
        try:
            interval = max(0.0, float(env_i))
        except ValueError:
            pass
    env_c = os.environ.get("SCRAPEGATE_HOST_CONCURRENCY")
    if env_c is not None:
        try:
            conc = max(1, int(env_c))
        except ValueError:
            pass
    return interval, conc


def user_agent(level: int, browser_ua: str) -> str:
    return polite_ua() if LEVELS[level].honest_ua else browser_ua
