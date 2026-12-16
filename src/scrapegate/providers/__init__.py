"""Provider registry: name -> adapter class."""

from scrapegate.providers.base import Provider, ProviderError
from scrapegate.providers.local import Local
from scrapegate.providers.scrape_apis import BrightData, Firecrawl, Jina, ScraperAPI, Scrapfly
from scrapegate.providers.search_apis import Brave, Exa, Serper, Tavily
from scrapegate.providers.searxng import SearXNG

ADAPTERS: dict[str, type[Provider]] = {
    cls.name: cls
    for cls in (SearXNG, Local, Jina, Tavily, Brave, Exa, Firecrawl, ScraperAPI, Scrapfly, BrightData, Serper)
}

__all__ = ["ADAPTERS", "Provider", "ProviderError"]
