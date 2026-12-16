# scrapegate

A self-hosted gateway that puts all the **free tiers** of search and scraping APIs behind one API and one MCP server, with a bundled **SearXNG**.

- **Cheapest source first.** It tries SearXNG and a direct fetch from this host before spending any provider credits. Paid-tier providers are used only when the free sources fail.
- **Hard spend stop.** Each provider has a cap set at or below its free allowance. scrapegate never sends a request that would push usage past the cap. When every provider is capped, you get a `429` with the reset dates.
- **Automatic fallback.** If a site blocks the request, scrapegate retries with JS rendering and anti-bot options on the next provider. It remembers per domain which tier worked and starts there next time.
- **Per-key policies.** A `full` key can use every provider. A `free` key can use only the unlimited sources (SearXNG and the direct fetch). LiteLLM uses a `free` key.

```
                 ┌──────────── scrapegate (docker compose) ─────────────┐
 REST :8003 ───► │ FastAPI ─► router ─► tier 0: searxng, local fetch    │
 MCP  :8003/mcp  │   auth/     quota      tier 1: jina, tavily, brave,  │
                 │   policy    cache      exa, firecrawl, scraperapi,   │
                 │   (SQLite)  fallback   scrapfly, brightdata          │
                 │                        tier 2: serper (one-time)     │
 SearXNG :8001 ◄─┤ searxng container                                    │
 Playwright :8004┤ browser container (shared; JS rendering)            │
                 └──────────────────────────────────────────────────────┘
```

## Running it

```bash
cp .env.example .env                       # add provider keys and SEARXNG_SECRET
uv run python scripts/genkey.py me full    # prints the key once; only its hash is stored
uv run python scripts/genkey.py litellm free
docker compose up -d --build
```

| URL | What |
|---|---|
| `http://192.168.8.117:8003/docs` | REST API docs (Swagger) |
| `http://192.168.8.117:8003/mcp` | MCP over streamable HTTP |
| `http://192.168.8.117:8001` | SearXNG UI and JSON API (`/search?format=json`), unchanged from the old setup |
| `ws://192.168.8.117:8004/<PLAYWRIGHT_TOKEN>` | Shared Playwright server (see below) |

Auth: send `X-API-Key: <key>` or `Authorization: Bearer <key>`. Only `/health` and `/docs` are open.

## Shared browser (Playwright server)
The `browser` service runs `playwright run-server` (headless Chromium/Firefox/WebKit, v1.66). scrapegate uses it for free JS rendering: a plain fetch that comes back as a JS shell or a simple bot wall is re-rendered in the browser before any paid provider is tried. Any other app on the LAN can use it too:

```python
from playwright.async_api import async_playwright   # client must be playwright 1.66.x
async with async_playwright() as p:
    browser = await p.chromium.connect("ws://192.168.8.117:8004/<PLAYWRIGHT_TOKEN>")
```
- The token is in `config/browser.env` (gitignored). A URL without the right path is refused. Rotate it by editing that file and running `docker compose up -d`.
- Each client gets its own browser context, so no cookies or sessions are shared. Concurrency is capped with `--max-clients` (8) and memory with `mem_limit` (3g).
- scrapegate's own browser sessions go through the SSRF guard on every request. **Other clients are not guarded:** anyone with the token can browse your LAN from that container.

## Endpoints

| Endpoint | Notes |
|---|---|
| `GET/POST /search?q=&n=&type=web\|news&mode=auto\|neural` | SearXNG first. `mode=neural` goes to Exa. |
| `GET/POST /scrape?url=&format=markdown\|html\|text&render_js=&antibot=&main_content=` | local → jina → firecrawl/scraperapi/tavily/exa → scrapfly → brightdata |
| `POST /map {url, limit}` | sitemaps and on-page links, then Firecrawl |
| `POST /crawl {url, limit, max_depth, include, exclude, allow_paid, provider}` and `GET /crawl/{id}` | Background job. The local crawler uses free sources only unless `allow_paid` is set. `provider: "firecrawl"` uses Firecrawl's crawler instead. |
| `GET /usage[?refresh=true]` | Per-provider used, cap and reset date. `refresh` pulls provider-reported usage. |
| `GET /providers` | What's enabled and what your key is allowed to use |
| `POST /extract` | Planned (returns 501) |

Common options: `provider=` (force one provider), `fresh=true` (skip the cache), `include_raw=true`, `max_credits=`.
Every response has `meta.provider`, `meta.credits_used`, `meta.cached` and `meta.attempts` (the fallback trail).

### MCP tools
`web_search(query, num_results=5)` is a drop-in replacement for the old searxng-mcp tool: same arguments, same numbered-text output. The other tools are `search`, `scrape_url`, `map_site`, `crawl_site`, `crawl_status` and `provider_usage`.

```bash
claude mcp add --transport http scrapegate http://192.168.8.117:8003/mcp --header "X-API-Key: <key>"
```

## Spend guard details
- Caps, tiers, ranks and per-call costs live in `config/providers.yaml`. **Check each provider's dashboard and set `monthly_cap` at or below the free allowance.** Set `reset_day` to the day the provider's billing cycle resets.
- Credits are reserved before each call, so concurrent requests can't overshoot. A failed call releases its reservation. When a provider reports the actual cost (Scrapfly, Serper, Firecrawl), that number is recorded.
- Once a day, and on `GET /usage?refresh=true`, provider-reported usage is pulled (Scrapfly, ScraperAPI, Firecrawl, Tavily). If a provider reports more usage than the ledger shows, the gap is added to the ledger. Adjustments only ever reduce the remaining allowance.
- Bad keys, rate limits and quota errors put that provider in a cooldown (1h, 60s and 6h respectively).

## SSRF guard
- scrapegate refuses to fetch private/internal targets (loopback, RFC1918 LAN, link-local/cloud metadata, CGNAT, IPv6 ULA, `localhost`, `*.local`, `*.internal`, non-http(s) schemes) and checks every redirect hop. Hostnames are resolved and all addresses must be public. Violations return HTTP 400 `blocked target`.
- `SCRAPEGATE_ALLOW_HOSTS=host1,host2` exempts specific hostnames; `SCRAPEGATE_ALLOW_PRIVATE=1` disables the guard entirely.

## Adding a provider
Subclass `Provider` (`src/scrapegate/providers/base.py`), register it in `providers/__init__.py`, add a block to `config/providers.yaml` and add its key to `config.py` and `.env.example`.

## Development
```bash
uv run pytest                         # mocked tests: routing, caps, policies, escalation
uv run python scripts/smoke.py        # live: one cheap real call per enabled provider
```

## Roadmap: jobs
A `/jobs/*` module built on the scrape router:
- LinkedIn via the public guest endpoints (logged out only)
- Greenhouse, Lever and Ashby public JSON boards
- Remotive and HN Who's Hiring
- Indeed, Glassdoor and ZipRecruiter via the anti-bot tier
- Deduplicated storage, saved searches on a schedule, and a `/jobs/new` feed
