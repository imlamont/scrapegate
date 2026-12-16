"""REST endpoints."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from scrapegate.config import POLICIES, Policy
from scrapegate.schemas import (
    CrawlJob, CrawlRequest, MapRequest, MapResponse, ScrapeRequest, ScrapeResponse, SearchRequest, SearchResponse,
)
from scrapegate.service import Service

router = APIRouter()


def svc(request: Request) -> Service:
    return request.app.state.service


def caller(request: Request) -> tuple[str | None, Policy]:
    return getattr(request.state, "key_name", None), getattr(request.state, "policy", POLICIES["free"])


Svc = Annotated[Service, Depends(svc)]
Caller = Annotated[tuple[str | None, Policy], Depends(caller)]


@router.get("/health", tags=["meta"])
async def health(s: Svc) -> dict[str, Any]:
    return await s.health()


@router.get("/search", response_model=SearchResponse, tags=["search"])
async def search_get(
    s: Svc, c: Caller,
    q: str, n: int = Query(10, ge=1, le=50), type: Literal["web", "news"] = "web",
    mode: Literal["auto", "neural"] = "auto", provider: str | None = None, fresh: bool = False,
    include_raw: bool = False, max_credits: float | None = None,
) -> SearchResponse:
    req = SearchRequest(q=q, n=n, type=type, mode=mode, provider=provider, fresh=fresh, include_raw=include_raw,
                        max_credits=max_credits)
    return await s.search(req, c[1], c[0])


@router.post("/search", response_model=SearchResponse, tags=["search"])
async def search_post(req: SearchRequest, s: Svc, c: Caller) -> SearchResponse:
    return await s.search(req, c[1], c[0])


@router.post("/scrape", response_model=ScrapeResponse, tags=["scrape"])
async def scrape_post(req: ScrapeRequest, s: Svc, c: Caller) -> ScrapeResponse:
    return await s.scrape(req, c[1], c[0])


@router.get("/scrape", response_model=ScrapeResponse, tags=["scrape"])
async def scrape_get(
    s: Svc, c: Caller, url: str, format: Literal["markdown", "html", "text"] = "markdown",
    render_js: bool = False, antibot: bool = False, main_content: bool = True, provider: str | None = None,
    fresh: bool = False, include_raw: bool = False, max_credits: float | None = None,
    rudeness: int | None = Query(None, ge=0, le=3, description="0 polite .. 3 rude; default from your API key"),
) -> ScrapeResponse:
    req = ScrapeRequest(url=url, format=format, render_js=render_js, antibot=antibot, main_content=main_content,
                        provider=provider, fresh=fresh, include_raw=include_raw, max_credits=max_credits,
                        rudeness=rudeness)
    return await s.scrape(req, c[1], c[0])


@router.post("/map", response_model=MapResponse, tags=["crawl"])
async def map_post(req: MapRequest, s: Svc, c: Caller) -> MapResponse:
    return await s.map(req, c[1], c[0])


@router.post("/crawl", response_model=CrawlJob, status_code=202, tags=["crawl"])
async def crawl_post(req: CrawlRequest, s: Svc, c: Caller) -> CrawlJob:
    return await s.crawl_start(req, c[1], c[0])


@router.get("/crawl/{job_id}", response_model=CrawlJob, tags=["crawl"])
async def crawl_get(job_id: str, s: Svc, include_content: bool = True) -> CrawlJob:
    job = await s.crawl_get(job_id)
    if job is None:
        raise HTTPException(404, "unknown crawl job")
    if not include_content:
        for p in job.pages:
            p.content = ""
    return job


@router.get("/usage", tags=["meta"])
async def usage(s: Svc, refresh: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if refresh:
        out["reconcile"] = await s.reconcile()
    out["providers"] = await s.usage()
    return out


@router.get("/providers", tags=["meta"])
async def providers(s: Svc, c: Caller) -> dict[str, Any]:
    policy = c[1]
    return {
        "policy": policy.model_dump(),
        "rudeness_default": policy.rudeness_default,
        "rudeness_max": policy.rudeness_max,
        "providers": {
            n: {"enabled": p.enabled, "tier": p.tier, "allowed_for_key": s.router.permitted(p, policy),
                "ops": sorted(op for op in p.config.ops if p.supports(op)),
                "capabilities": sorted(p.capabilities)}
            for n, p in s.router.providers.items()
        },
    }


class ExtractRequest(BaseModel):
    url: str
    schema_: dict[str, Any] | None = None
    prompt: str | None = None


@router.post("/extract", status_code=501, tags=["extract"])
async def extract(req: ExtractRequest) -> dict[str, Any]:
    """Planned: scrape -> LLM/provider structured extraction. Not implemented in v1."""
    raise HTTPException(501, "extract is not implemented yet")
