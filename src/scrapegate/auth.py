"""API-key auth as pure ASGI middleware (safe for streaming MCP responses).

Accepts `X-API-Key: <key>` or `Authorization: Bearer <key>`. Sets request.state.key_name/policy.
Fails closed: with no keys configured, every protected request is rejected.
"""

from __future__ import annotations

import json

from scrapegate.config import get_keys, resolve_key

OPEN_PATHS = {"/health", "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}


class APIKeyMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        key = headers.get("x-api-key")
        auth = headers.get("authorization", "")
        if not key and auth.lower().startswith("bearer "):
            key = auth[7:].strip()
        resolved = resolve_key(key)
        if resolved is None:
            msg = "missing or invalid API key" if get_keys() else "no API keys configured (run scripts/genkey.py)"
            body = json.dumps({"error": msg}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"www-authenticate", b'Bearer realm="scrapegate"')]})
            await send({"type": "http.response.body", "body": body})
            return
        scope.setdefault("state", {})
        scope["state"]["key_name"], scope["state"]["policy"] = resolved
        return await self.app(scope, receive, send)
