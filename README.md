# scrapegate

A self-hosted gateway that puts all the **free tiers** of search and scraping APIs behind one API and one MCP server, with a bundled **SearXNG**.

- **Cheapest source first.** It tries SearXNG and a direct fetch from this host before spending any provider credits. Paid-tier providers are used only when the free sources fail.
- **Hard spend stop.** Each provider has a cap set at or below its free allowance. scrapegate never sends a request that would push usage past the cap. When every provider is capped, you get a `429` with the reset dates.
- **Automatic fallback.** If a site blocks the request, scrapegate retries with JS rendering and anti-bot options on the next provider. It remembers per domain which rudeness level worked and starts there next time.
- **Per-key policies.** A `full` key can use every provider. A `free` key can use only the unlimited sources (SearXNG and the direct fetch). LiteLLM uses a `free` key.

```
                 ┌──────────── scrapegate (docker compose) ─────────────┐
 REST :8003 ───► │ FastAPI ─► router ─► tier 0: searxng, local fetch    │
 MCP  :8003/mcp  │   auth/     quota      tier 1: jina, tavily, brave,  │
                 │   policy    cache      exa, firecrawl, scraperapi,   │
                 │   (SQLite)  fallback   scrapfly                      │
                 │                        tier 2: serper (one-time)     │
 SearXNG :8001 ◄─┤ searxng container                                    │
 Playwright :8004┤ browser container (shared; JS rendering)            │
                 └──────────────────────────────────────────────────────┘
```

## Running it

Requires Docker with compose. Ports bind to `127.0.0.1` unless you set `BIND_IP` (for example your LAN IP) in `.env`.

```bash
cp .env.example .env                       # add provider keys; set SEARXNG_SECRET (e.g. `openssl rand -hex 32`)
printf 'PLAYWRIGHT_TOKEN=%s\n' "$(openssl rand -hex 24)" > config/browser.env
printf 'SCRAPEGATE_BROWSER_WS=ws://browser:3000/%s\n' "$(sed -n 's/PLAYWRIGHT_TOKEN=//p' config/browser.env)" >> config/browser.env
uv run python scripts/genkey.py me full    # prints the key once; only its hash is stored
uv run python scripts/genkey.py litellm free
docker compose up -d --build
```

| URL | What |
|---|---|
| `http://<host>:8003/docs` | REST API docs (Swagger) |
| `http://<host>:8003/mcp` | MCP over streamable HTTP |
| `http://<host>:8001` | SearXNG UI and JSON API (`/search?format=json`) |
| `ws://<host>:8004/<PLAYWRIGHT_TOKEN>` | Shared Playwright server (see below) |

Auth: send `X-API-Key: <key>` or `Authorization: Bearer <key>`. Only `/health` and `/docs` are open.

## Shared browser (Playwright server)
The `browser` service runs `playwright run-server` (headless Chromium/Firefox/WebKit, v1.66). scrapegate uses it for free JS rendering: a plain fetch that comes back as a JS shell or a simple bot wall is re-rendered in the browser before any paid provider is tried. Any other app on the LAN can use it too:

```python
from playwright.async_api import async_playwright   # client must be playwright 1.66.x
async with async_playwright() as p:
    browser = await p.chromium.connect("ws://<host>:8004/<PLAYWRIGHT_TOKEN>")
```
- The token is in `config/browser.env` (gitignored). A URL without the right path is refused. Rotate it by editing that file and running `docker compose up -d`.
- Each client gets its own browser context, so no cookies or sessions are shared. Concurrency is capped with `--max-clients` (8) and memory with `mem_limit` (3g).
- scrapegate's own browser sessions go through the SSRF guard on every request. **Other clients are not guarded:** anyone with the token can browse your LAN from that container.

## Endpoints

| Endpoint | Notes |
|---|---|
| `GET/POST /search?q=&n=&type=web\|news&mode=auto\|neural` | SearXNG first. `mode=neural` goes to Exa. |
| `GET/POST /scrape?url=&format=markdown\|html\|text&render_js=&antibot=&main_content=&rudeness=` | local → jina → firecrawl/scraperapi/tavily/exa → scrapfly |
| `POST /map {url, limit, rudeness}` | sitemaps and on-page links, then Firecrawl |
| `POST /crawl {url, limit, max_depth, include, exclude, allow_paid, provider, rudeness}` and `GET /crawl/{id}` | Background job. The local crawler uses free sources only unless `allow_paid` is set. `provider: "firecrawl"` uses Firecrawl's crawler instead. |
| `GET /usage[?refresh=true]` | Per-provider used, cap and reset date. `refresh` pulls provider-reported usage. |
| `GET /providers` | What's enabled and what your key is allowed to use |
| `POST /extract` | Planned (returns 501) |

Common options: `provider=` (force one provider), `fresh=true` (skip the cache), `include_raw=true`, `max_credits=`.
Every response has `meta.provider`, `meta.credits_used`, `meta.cached` and `meta.attempts` (the fallback trail).

### MCP tools
`web_search(query, num_results=5)` is a drop-in replacement for the old searxng-mcp tool: same arguments, same numbered-text output. The other tools are `search`, `scrape_url`, `map_site`, `crawl_site`, `crawl_status` and `provider_usage`.

```bash
claude mcp add --transport http scrapegate http://<host>:8003/mcp --header "X-API-Key: <key>"
```

## Politeness and rate limits

- **Per-host pacing**: direct fetches to target sites (local fetch, browser renders, crawler) are spaced per
  [rudeness level](#rudeness-levels) (3s, 1s, 1s, 0.25s between request starts; 1, 2, 2, 4 in flight per host),
  configurable under `rudeness:` in `config/providers.yaml`. `SCRAPEGATE_HOST_INTERVAL` and
  `SCRAPEGATE_HOST_CONCURRENCY` override the values for every level.
- **Target rate limits**: if a site answers 429 (or 503 with `Retry-After`) and it is not a bot challenge page,
  scrapegate backs off that host and returns 429 with `Retry-After`. It does not retry through paid proxies or
  scraping APIs, except at level 3 (see below). Short waits (5s or less) are honored with one retry.
- **`Retry-After` is honored** for both targets and provider APIs (also `X-RateLimit-Reset`); provider cooldowns use it
  instead of the fixed default, and REST responses carry a `Retry-After` header when we know the wait.
- **Retry policy**: connection errors and HTTP 502/503/504 are retried (max 2, exponential backoff with jitter); a 429
  with a short `Retry-After` is retried once. Timeouts are never retried, to avoid double charges.
- **robots.txt** is decided by the rudeness level: crawls obey it at levels 0-2 (disallowed URLs are skipped and
  counted in `skipped_robots`, `Crawl-delay` is honored) and single scrapes obey it at level 0 only. Level 3 ignores
  it. `SCRAPEGATE_ROBOTS_UA` sets the matched token (default `scrapegate`) and `SCRAPEGATE_CRAWL_DELAY` the minimum
  delay between crawled pages (default 1s; the level's host interval is a floor too). A crawl stops early after
  repeated 429s.
- **Per-provider limits**: `rate_limit: {rps, burst, concurrency}` in `config/providers.yaml` throttles calls client
  side; a provider that stays busy for 10s is skipped for that request.

## Rudeness levels
Scrapes, maps and crawls climb a ladder of increasingly assertive techniques, up to the level you allow. Search is not affected.

| Level | Name | What it does |
|---|---|---|
| 0 | polite | Direct fetch only, with an honest User-Agent (`SCRAPEGATE_POLITE_UA`, default `scrapegate/<version> (+repo URL)`), no browser. Obeys robots.txt. Stops at bot challenges and rate limits. |
| 1 | standard | Browser User-Agent. Direct fetch, then a local browser re-render for JS pages, then non-anti-bot providers (Jina, Firecrawl, ...) after a thin or transient result. Single scrapes skip robots.txt (crawls still obey it). A bot challenge ends this level. |
| 2 | assertive | Anti-bot providers (Scrapfly, ScraperAPI) with JS rendering. Skips local fetching, which cannot beat challenges. |
| 3 | rude | Like 2, but also ignores robots.txt for crawls and pushes through target 429s by escalating to proxy providers instead of stopping. Use it responsibly. |

- **Choosing a level**: `rudeness=N` on `/scrape`, `/map`, `/crawl` and the MCP tools `scrape_url`, `map_site`, `crawl_site` is the highest level to try. Without it, the key's default is used. A request above the key's max gets a 403. Built-in keys: `full` defaults to 2 and may use 3, `free` defaults to 1 and is capped at 1. Override per key in `config/keys.yaml` (`rudeness_default`, `rudeness_max`) or with `scripts/genkey.py <name> full --rudeness-default 1 --rudeness-max 2`.
- **Climbing**: a request starts at the level remembered for the domain (or 0) and moves up on a bot challenge, empty page or transient failure until it succeeds or hits its max. A robots.txt refusal at level 0 climbs to level 1, which does not check it for single scrapes. A target 429 stops the request with `Retry-After`, unless the max is 3. If it fails, the error says what level might work, for example `blocked at level 1, site may need level 2 (your max is 1)`.
- **Memory**: the level that succeeded is remembered per domain for 7 days (`memory_days`), then the domain starts at 0 again. A success at a lower level overwrites it. If the remembered level is above your max, one attempt is made at your max and the error says `site needed level N last time`. `meta.rudeness_used` and `meta.rudeness_max` report the result, and each `meta.attempts` entry carries its `level`.
- **Crawls**: every page uses the crawl's level. Levels 2 and 3 need paid anti-bot providers, so with `allow_paid=false` a crawl effectively tops out at level 1.
- **Never crossed at any level**: the SSRF guard, provider spend caps, logged-in or credential use, and CAPTCHA solving beyond whatever a provider does by itself.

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

`main` is the release branch: it only gets tested merges from `dev`, and releases are tagged (`v0.1.0`, …). Day-to-day work happens on `dev`, either directly or through feature branches with PRs into `dev`. CI runs the tests and a gitleaks secret scan on both branches.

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

## Security notes
- Secrets live only in `.env`, `config/keys.yaml` and `config/browser.env`. All three are gitignored.
- API keys are stored as SHA-256 hashes. `scripts/genkey.py` prints each key once.
- Never expose the ports to the internet. They're meant for localhost or a trusted LAN.

## License
MIT
