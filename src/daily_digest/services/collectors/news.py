"""RSS and Atom news feed collector with SSRF protection and deduplication."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import feedparser
import httpx

from daily_digest.security import UnsafeURLError, validate_public_url_async


@dataclass(frozen=True, slots=True)
class NewsItem:
    """Single deduplicated news headline."""

    title: str
    link: str
    source: str
    published: str | None = None


@dataclass(frozen=True, slots=True)
class NewsDigest:
    """Aggregated news items and non-fatal per-feed errors."""

    items: list[NewsItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _source_label(parsed_feed: feedparser.FeedParserDict, url: str) -> str:
    feed_meta = getattr(parsed_feed, "feed", {}) or {}
    title = str(feed_meta.get("title", "")).strip()
    if title:
        return title
    host = urlparse(url).hostname or url
    return host.removeprefix("www.")


async def _safe_fetch_feed(
    http: httpx.AsyncClient,
    url: str,
    *,
    allow_private: bool,
    max_redirects: int = 3,
) -> tuple[str, bytes]:
    current_url = await validate_public_url_async(url, allow_private=allow_private)
    for _ in range(max_redirects + 1):
        response = await http.get(
            current_url,
            headers={"User-Agent": "telegram-daily-digest-bot/0.1 (+https://github.com)"},
            follow_redirects=False,
        )
        if response.is_redirect and "location" in response.headers:
            next_url = urljoin(current_url, response.headers["location"])
            current_url = await validate_public_url_async(next_url, allow_private=allow_private)
            continue
        response.raise_for_status()
        return current_url, response.content
    raise httpx.TooManyRedirects(f"Exceeded {max_redirects} redirects for {url}")


async def _collect_single_feed(
    http: httpx.AsyncClient,
    feed_spec: str | tuple[str, str],
    *,
    max_items: int,
    allow_private: bool,
) -> tuple[list[NewsItem], str | None]:
    if isinstance(feed_spec, tuple):
        url, label_override = feed_spec
    else:
        url, label_override = feed_spec, ""

    try:
        final_url, raw_bytes = await _safe_fetch_feed(http, url, allow_private=allow_private)
    except UnsafeURLError as exc:
        return [], f"{url}: blocked ({exc})"
    except Exception as exc:
        return [], f"{url}: {exc}"

    parsed = await asyncio.to_thread(feedparser.parse, raw_bytes)
    source = label_override.strip() or _source_label(parsed, final_url)
    entries = getattr(parsed, "entries", []) or []

    collected: list[NewsItem] = []
    for entry in entries:
        title = " ".join(str(entry.get("title", "")).split()).strip()
        link = str(entry.get("link", "")).strip()
        if not title:
            continue
        published = str(entry.get("published") or entry.get("updated") or "").strip() or None
        collected.append(NewsItem(title=title, link=link, source=source, published=published))
        if len(collected) >= max_items:
            break
    return collected, None


async def collect_news(
    feeds: Sequence[str | tuple[str, str]],
    *,
    max_per_feed: int = 3,
    timeout: float = 10.0,
    allow_private: bool = False,
    client: httpx.AsyncClient | None = None,
) -> NewsDigest:
    """Fetch, parse, and deduplicate headlines from RSS/Atom feeds concurrently."""
    if not feeds:
        return NewsDigest()

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        results = await asyncio.gather(
            *(
                _collect_single_feed(
                    http,
                    spec,
                    max_items=max_per_feed,
                    allow_private=allow_private,
                )
                for spec in feeds
            )
        )
    finally:
        if owns_client:
            await http.aclose()

    seen_links: set[str] = set()
    seen_titles: set[str] = set()
    deduped: list[NewsItem] = []
    errors: list[str] = []

    for items, err in results:
        if err:
            errors.append(err)
        for item in items:
            norm_title = item.title.casefold()
            norm_link = item.link.strip().rstrip("/")
            if norm_title in seen_titles:
                continue
            if norm_link and norm_link in seen_links:
                continue
            seen_titles.add(norm_title)
            if norm_link:
                seen_links.add(norm_link)
            deduped.append(item)

    return NewsDigest(items=deduped, errors=errors)
