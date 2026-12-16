"""FastAPI app: REST + MCP (/mcp) on one port."""

from __future__ import annotations

import asyncio
import logging
import math
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from scrapegate import __version__
from scrapegate.api.routes import router
from scrapegate.auth import APIKeyMiddleware
from scrapegate.browser import pool
from scrapegate.config import get_providers_config, get_settings
from scrapegate.db import DB
from scrapegate.mcp_server import _state, mcp
from scrapegate.router.engine import RoutingError
from scrapegate.service import Service

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("scrapegate")

mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                  host="0.0.0.0")


async def _maintenance(service: Service) -> None:
    """Daily: reconcile ledger with provider-reported usage, purge expired cache."""
    while True:
        try:
            await service.db.cache_purge()
            report = await service.reconcile()
            if report:
                log.info("reconcile: %s", report)
        except Exception:
            log.exception("maintenance failed")
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    db = DB(settings.db_path)
    await db.connect()
    async with httpx.AsyncClient(timeout=settings.http_timeout, follow_redirects=True) as client:
        service = Service(settings, get_providers_config(), db, client)
        app.state.service = service
        _state["service"] = service
        task = asyncio.create_task(_maintenance(service))
        enabled = [n for n, p in service.router.providers.items() if p.enabled]
        log.info("scrapegate %s up; providers enabled: %s", __version__, ", ".join(enabled))
        async with mcp.session_manager.run():
            try:
                yield
            finally:
                task.cancel()
                await pool.close()
    await db.close()


app = FastAPI(title="scrapegate", version=__version__, lifespan=lifespan,
              description="Free-tier search/scrape aggregator. Auth: `X-API-Key` or `Authorization: Bearer`.")
app.add_middleware(APIKeyMiddleware)
app.include_router(router)


@app.exception_handler(RoutingError)
async def routing_error(_: Request, e: RoutingError) -> JSONResponse:
    headers = {"Retry-After": str(math.ceil(e.retry_after))} if e.retry_after is not None else None
    return JSONResponse(status_code=e.status, content=e.to_dict(), headers=headers)


app.mount("/", mcp_app)  # serves /mcp; mounted last so REST routes take precedence


def run() -> None:
    import uvicorn
    uvicorn.run("scrapegate.main:app", host="0.0.0.0", port=8003, proxy_headers=True)
