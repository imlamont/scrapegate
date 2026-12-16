"""Unified request/response schemas shared by REST and MCP."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl


class Attempt(BaseModel):
    provider: str
    outcome: Literal["ok", "skipped", "failed"]
    reason: str | None = None
    level: int | None = None  # rudeness level this attempt ran at (scrape only)


class Meta(BaseModel):
    provider: str | None = None
    credits_used: float = 0
    cached: bool = False
    latency_ms: int = 0
    attempts: list[Attempt] = []
    rudeness_used: int | None = None
    rudeness_max: int | None = None


# ---------- search ----------

class SearchRequest(BaseModel):
    q: str = Field(min_length=1)
    n: int = Field(10, ge=1, le=50)
    type: Literal["web", "news"] = "web"
    mode: Literal["auto", "neural"] = "auto"
    provider: str | None = None
    fresh: bool = False
    include_raw: bool = False
    max_credits: float | None = None


class SearchResult(BaseModel):
    title: str = ""
    url: str
    snippet: str = ""
    published_at: str | None = None
    position: int = 0
    engines: list[str] = []
    raw: dict[str, Any] | None = None


class SearchResponse(BaseModel):
    query: str
    results: list[SearchResult]
    meta: Meta = Meta()


# ---------- scrape ----------

Format = Literal["markdown", "html", "text"]


class ScrapeRequest(BaseModel):
    url: HttpUrl
    format: Format = "markdown"
    render_js: bool = False
    antibot: bool = False
    main_content: bool = True
    provider: str | None = None
    fresh: bool = False
    include_raw: bool = False
    max_credits: float | None = None
    rudeness: int | None = Field(None, ge=0, le=3)  # max level to climb to; default from the API key
    level: int = Field(1, ge=0, le=3, exclude=True)  # internal: level this attempt runs at (set by Service)


class ScrapeResponse(BaseModel):
    url: str
    final_url: str | None = None
    status_code: int | None = None
    title: str | None = None
    format: Format = "markdown"
    content: str = ""
    meta: Meta = Meta()
    raw: dict[str, Any] | None = None


# ---------- map / crawl ----------

class MapRequest(BaseModel):
    url: HttpUrl
    limit: int = Field(500, ge=1, le=5000)
    provider: str | None = None
    fresh: bool = False
    rudeness: int | None = Field(None, ge=0, le=3)
    level: int = Field(1, ge=0, le=3, exclude=True)  # internal: set by Service


class MapResponse(BaseModel):
    url: str
    links: list[str]
    meta: Meta = Meta()


class CrawlRequest(BaseModel):
    url: HttpUrl
    limit: int = Field(20, ge=1, le=500)
    max_depth: int = Field(2, ge=0, le=10)
    include: list[str] = []  # regexes matched against the full URL
    exclude: list[str] = []
    format: Format = "markdown"
    allow_paid: bool = False  # local crawler: let pages escalate past tier 0
    provider: str | None = None  # "firecrawl" to use Firecrawl's crawler
    rudeness: int | None = Field(None, ge=0, le=3)


class CrawlPage(BaseModel):
    url: str
    title: str | None = None
    content: str = ""
    provider: str | None = None
    error: str | None = None


class CrawlJob(BaseModel):
    id: str
    status: Literal["queued", "running", "completed", "failed"]
    url: str
    provider: str | None = None
    pages_done: int = 0
    skipped_robots: int = 0
    limit: int = 0
    pages: list[CrawlPage] = []
    error: str | None = None
    credits_used: float = 0
