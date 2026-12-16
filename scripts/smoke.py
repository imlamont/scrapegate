"""Live smoke test: one cheap real call per enabled provider, then show usage deltas.

usage: uv run python scripts/smoke.py [base_url]     (reads SCRAPEGATE_ADMIN_KEY from .env)
Costs ~1 credit per paid provider. Tier-0 providers are free.
"""

import os
import sys

import httpx
from dotenv import dotenv_values  # type: ignore[import-not-found]

base = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SCRAPEGATE_URL", "http://localhost:8003")
key = dotenv_values(".env").get("SCRAPEGATE_ADMIN_KEY")
c = httpx.Client(base_url=base, headers={"X-API-Key": key or ""}, timeout=180)

before = c.get("/usage").json()["providers"]
providers = c.get("/providers").json()["providers"]
for name, p in providers.items():
    if not p["enabled"]:
        continue
    for op in p["ops"]:
        if op == "search":
            r = c.get("/search", params={"q": "open source web scraping", "n": 3, "provider": name, "fresh": True})
        elif op == "scrape":
            r = c.get("/scrape", params={"url": "https://example.com", "provider": name, "fresh": True})
        elif op == "map":
            r = c.post("/map", json={"url": "https://example.com", "limit": 5, "provider": name, "fresh": True})
        else:
            continue
        ok = r.status_code == 200
        detail = r.json().get("meta", {}).get("credits_used") if ok else r.text[:160]
        print(f"{'OK ' if ok else 'ERR'} {name:<11} {op:<7} {detail}")

after = c.get("/usage", params={"refresh": True}).json()
print("\nprovider     used(before->after)   cap    remote")
for name, u in after["providers"].items():
    if u["enabled"]:
        print(f"{name:<12} {before[name]['used']:>6} -> {u['used']:<8} {u['cap']!s:<6} {u.get('remote')}")
