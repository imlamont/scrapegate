"""Shared headless Chromium (Playwright) for tier-0 JS rendering.

If SCRAPEGATE_BROWSER_WS is set (docker compose: the `browser` service), we connect to that
Playwright server; otherwise a local Chromium is launched (dev). The browser is reused; each
render gets a fresh context. Every request the page makes passes the SSRF guard.
"""

from __future__ import annotations

import asyncio
import logging
import os

from scrapegate.netguard import BlockedTarget, check_url

log = logging.getLogger("scrapegate.browser")

try:
    from playwright.async_api import async_playwright
    HAS_PLAYWRIGHT = True
except ImportError:  # pragma: no cover
    HAS_PLAYWRIGHT = False

BLOCK_TYPES = {"image", "media", "font"}


class BrowserPool:
    def __init__(self, max_pages: int = int(os.environ.get("SCRAPEGATE_BROWSER_PAGES", "3"))):
        self._sem = asyncio.Semaphore(max_pages)
        self._lock = asyncio.Lock()
        self._pw = None
        self._browser = None

    @property
    def available(self) -> bool:
        return HAS_PLAYWRIGHT and os.environ.get("SCRAPEGATE_DISABLE_BROWSER", "") != "1"

    async def _ensure(self):
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                if self._pw is None:
                    self._pw = await async_playwright().start()
                ws = os.environ.get("SCRAPEGATE_BROWSER_WS")
                if ws:
                    self._browser = await self._pw.chromium.connect(ws, timeout=20000)
                    log.info("connected to remote playwright server")
                else:
                    self._browser = await self._pw.chromium.launch(
                        args=["--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"])
                    log.info("local chromium launched")
            return self._browser

    async def render(self, url: str, user_agent: str, timeout_ms: int = 45000) -> tuple[str, int, str]:
        """Return (html, status, final_url)."""
        async with self._sem:
            browser = await self._ensure()
            ctx = await browser.new_context(user_agent=user_agent, locale="en-US",
                                            viewport={"width": 1366, "height": 900})
            try:
                page = await ctx.new_page()

                async def _route(route):
                    req = route.request
                    if req.resource_type in BLOCK_TYPES:
                        return await route.abort()
                    if req.url.startswith(("http://", "https://")):
                        try:
                            await check_url(req.url)  # also covers redirects and subresources
                        except BlockedTarget:
                            log.warning("browser blocked request to %s", req.url[:200])
                            return await route.abort("blockedbyclient")
                    await route.continue_()

                await page.route("**/*", _route)
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:  # let client-side rendering settle, but don't wait forever on chatty pages
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                html = await page.content()
                low = html[:20000].lower()
                if "just a moment" in low or "cf-chl-" in low:  # simple JS challenges often clear in a few s
                    await page.wait_for_timeout(6000)
                    html = await page.content()
                return html, (resp.status if resp else 200), page.url
            finally:
                await ctx.close()

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None


pool = BrowserPool()
