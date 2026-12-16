"""SSRF guard: refuse to fetch private/internal addresses from this host."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import time
from urllib.parse import urlparse

CACHE_TTL = 300
CACHE_MAX = 2048
_cache: dict[str, float] = {}  # host -> expiry of a "public" verdict
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_ULA = ipaddress.ip_network("fc00::/7")


class BlockedTarget(Exception):
    """Raised when a URL points at a non-public address."""


def is_public_ip(ip: str) -> bool:
    """True only for globally routable unicast addresses."""
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in _ULA:
            return False
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
                or addr.is_reserved or addr.is_unspecified)


async def _resolve(host: str, port: int) -> list[str]:
    """Resolve host to IP strings (module-level so tests can monkeypatch)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [i[4][0] for i in infos]


def _blocked(msg: str) -> BlockedTarget:
    return BlockedTarget(f"blocked target: {msg}")


async def check_url(url: str) -> None:
    """Raise BlockedTarget unless url is http(s) and every resolved address is public."""
    if os.environ.get("SCRAPEGATE_ALLOW_PRIVATE") == "1":
        return
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as e:
        raise _blocked(f"invalid URL ({e})") from e
    if parsed.scheme not in ("http", "https"):
        raise _blocked(f"scheme {parsed.scheme!r} not allowed")
    if not host:
        raise _blocked("no host in URL")
    allow = {h.strip().lower() for h in os.environ.get("SCRAPEGATE_ALLOW_HOSTS", "").split(",") if h.strip()}
    if host in allow:
        return
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False
    if is_literal:
        if not is_public_ip(host):
            raise _blocked(f"{host} is a private/internal address")
        return
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise _blocked(f"{host} is an internal hostname")
    now = time.monotonic()
    if _cache.get(host, 0) > now:
        return
    try:
        ips = await _resolve(host, port)
    except OSError as e:
        raise _blocked(f"cannot resolve {host} ({e})") from e
    if not ips:
        raise _blocked(f"cannot resolve {host}")
    for ip in ips:
        if not is_public_ip(ip):
            raise _blocked(f"{host} resolves to private/internal address {ip}")
    if len(_cache) >= CACHE_MAX:
        for k in [k for k, exp in _cache.items() if exp <= now] or list(_cache)[: CACHE_MAX // 2]:
            _cache.pop(k, None)
    _cache[host] = now + CACHE_TTL
