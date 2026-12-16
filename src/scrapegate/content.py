"""HTML conversion and block/challenge detection."""

from __future__ import annotations

import re

import trafilatura
from markdownify import markdownify
from selectolax.lexbor import LexborHTMLParser as HTMLParser

BLOCK_MARKERS = [
    "cf-chl-", "challenge-platform", "just a moment...", "attention required! | cloudflare",
    "please verify you are a human", "are you a robot", "captcha-delivery.com", "px-captcha",
    "/_incapsula_resource", "access denied</title>", "request unsuccessful. incapsula",
    "enable javascript and cookies to continue", "datadome", "perimeterx",
]
JS_SHELL_MARKERS = ["you need to enable javascript", "please enable javascript", "<noscript>"]


def title_of(html: str) -> str | None:
    try:
        node = HTMLParser(html).css_first("title")
        return node.text(strip=True) if node else None
    except Exception:
        return None


def looks_blocked(status: int, html: str) -> str | None:
    """Return a reason string if the response looks like a bot wall."""
    head = html[:20000].lower()
    if status in (403, 429, 503) and any(m in head for m in BLOCK_MARKERS + ["captcha", "cloudflare"]):
        return f"bot wall (HTTP {status})"
    if any(m in head for m in BLOCK_MARKERS) and len(visible_text(html)) < 1500:
        return "bot challenge page"
    return None


def visible_text(html: str) -> str:
    try:
        tree = HTMLParser(html)
        for tag in tree.css("script, style, noscript, template, svg"):
            tag.decompose()
        body = tree.body or tree.root
        return re.sub(r"\s+", " ", body.text(separator=" ") if body else "").strip()
    except Exception:
        return ""


def needs_js(html: str, extracted: str) -> bool:
    """Heuristic: page is a client-rendered shell with little server-side content."""
    if len(extracted) >= 300:
        return False
    low = html[:30000].lower()
    # Thin page that ships scripts: probably client-rendered. Re-rendering is free (tier-0 browser).
    return any(m in low for m in JS_SHELL_MARKERS) or "<script" in low or len(extracted) < 100


def convert(html: str, fmt: str, url: str | None = None, main_content: bool = True) -> str:
    if fmt == "html":
        return html
    if main_content:
        out = trafilatura.extract(
            html, url=url, output_format="markdown" if fmt == "markdown" else "txt",
            include_links=fmt == "markdown", include_tables=True, include_images=False, favor_recall=True,
        )
        if out and len(out) > 200:
            return out.strip()
    if fmt == "markdown":
        try:
            tree = HTMLParser(html)
            for tag in tree.css("script, style, noscript, template, svg, iframe"):
                tag.decompose()
            md = markdownify(tree.body.html if tree.body else html, heading_style="ATX")
            return re.sub(r"\n{3,}", "\n\n", md).strip()
        except Exception:
            pass
    return visible_text(html)
