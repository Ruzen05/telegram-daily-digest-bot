"""Concurrent morning digest builder, HTML formatter, chunker, and idempotent dispatcher."""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from daily_digest.config import AppConfig
from daily_digest.db import Database, DigestSettings
from daily_digest.services.collectors import (
    GitHubActivityReport,
    NewsDigest,
    UnifiedTodo,
    WeatherReport,
    collect_github_activity,
    collect_news,
    collect_todos,
    collect_weather,
)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
_TAG_RE = re.compile(r"<[^>]+>")
_PRIORITY_BADGE = {
    "high": "🔴 HIGH",
    "medium": "🟡 MED",
    "low": "🟢 LOW",
}

_CHAT_DISPATCH_LOCKS: dict[str, asyncio.Lock] = {}


def _get_chat_lock(chat_id: str) -> asyncio.Lock:
    lock = _CHAT_DISPATCH_LOCKS.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _CHAT_DISPATCH_LOCKS[chat_id] = lock
    return lock


def _escape(value: str) -> str:
    return html.escape(value, quote=True)


def _safe_href(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return html.escape(cleaned, quote=True)


@dataclass(frozen=True, slots=True)
class DigestBundle:
    """Result of running all four morning data collectors."""

    date_label: str
    date_iso: str
    timezone: str
    weather: WeatherReport | None = None
    weather_error: str | None = None
    news: NewsDigest | None = None
    news_error: str | None = None
    github: GitHubActivityReport | None = None
    github_error: str | None = None
    todos: list[UnifiedTodo] | None = None
    todos_error: str | None = None


@dataclass(frozen=True, slots=True)
class DigestDispatchResult:
    """Outcome of dispatching a digest for a single chat."""

    sent: bool
    sent_date: str
    chunks: list[str]
    total_length: int
    skipped_reason: str | None = None


async def collect_digest_bundle(
    *,
    db: Database,
    config: AppConfig,
    settings: DigestSettings,
    now: datetime | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> DigestBundle:
    """Run all 4 collectors concurrently with per-collector fault isolation."""
    tz = ZoneInfo(settings.timezone)
    local_now = now.astimezone(tz) if now is not None else datetime.now(tz)
    date_label = local_now.strftime("%A, %d %b %Y")
    date_iso = local_now.date().isoformat()

    feed_records = await db.list_feeds(settings.chat_id)
    feed_specs: list[tuple[str, str]] = [(f.url, f.label) for f in feed_records]

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=config.http_timeout_seconds)
    try:
        weather_task = collect_weather(
            city=settings.city,
            latitude=settings.latitude,
            longitude=settings.longitude,
            timezone=settings.timezone,
            timeout=config.http_timeout_seconds,
            client=client,
        )
        news_task = collect_news(
            feed_specs,
            max_per_feed=config.news_max_items_per_feed,
            timeout=config.http_timeout_seconds,
            allow_private=config.allow_private_urls,
            client=client,
        )
        github_task = collect_github_activity(
            username=settings.github_username,
            token=config.github_token,
            max_events=config.github_max_events,
            timeout=config.http_timeout_seconds,
            client=client,
        )
        todos_task = collect_todos(
            db=db,
            chat_id=settings.chat_id,
            markdown_path=config.todo_markdown_path,
        )

        weather_res, news_res, github_res, todos_res = await asyncio.gather(
            weather_task,
            news_task,
            github_task,
            todos_task,
            return_exceptions=True,
        )
    finally:
        if owns_client:
            await client.aclose()

    return DigestBundle(
        date_label=date_label,
        date_iso=date_iso,
        timezone=settings.timezone,
        weather=None if isinstance(weather_res, BaseException) else weather_res,
        weather_error=str(weather_res) if isinstance(weather_res, BaseException) else None,
        news=None if isinstance(news_res, BaseException) else news_res,
        news_error=str(news_res) if isinstance(news_res, BaseException) else None,
        github=None if isinstance(github_res, BaseException) else github_res,
        github_error=str(github_res) if isinstance(github_res, BaseException) else None,
        todos=None if isinstance(todos_res, BaseException) else todos_res,
        todos_error=str(todos_res) if isinstance(todos_res, BaseException) else None,
    )


def format_digest_html(bundle: DigestBundle) -> str:
    """Render a `DigestBundle` into a Telegram-safe HTML string."""
    sections: list[str] = [
        f"☀️ <b>Good Morning — {_escape(bundle.date_label)}</b>\n"
        f"<i>Timezone: {_escape(bundle.timezone)}</i>"
    ]

    # 1. Weather
    if bundle.weather is not None:
        w = bundle.weather
        weather_lines = [
            f"{w.emoji} <b>Weather — {_escape(w.city)}</b>",
            f"• <b>Now:</b> {w.temperature_c:.1f}°C (feels like {w.apparent_temp_c:.1f}°C), "
            f"{_escape(w.condition)}",
            f"• <b>Today:</b> {w.temp_min_c:.1f}°C - {w.temp_max_c:.1f}°C",
        ]
        extras: list[str] = []
        if w.precipitation_prob is not None:
            extras.append(f"Rain: {w.precipitation_prob}%")
        if w.wind_speed_kmh is not None:
            extras.append(f"Wind: {w.wind_speed_kmh:.1f} km/h")
        if extras:
            weather_lines.append(f"• {' | '.join(extras)}")
        sections.append("\n".join(weather_lines))
    else:
        sections.append(
            f"🌦️ <b>Weather</b>\n• <i>Unavailable: {_escape(bundle.weather_error or 'error')}</i>"
        )

    # 2. News
    if bundle.news is not None:
        news_lines = ["📰 <b>Top Headlines</b>"]
        if bundle.news.items:
            for item in bundle.news.items:
                title_esc = _escape(item.title)
                source_esc = _escape(item.source)
                href = _safe_href(item.link)
                if href:
                    news_lines.append(f'• <a href="{href}">{title_esc}</a> — <i>{source_esc}</i>')
                else:
                    news_lines.append(f"• {title_esc} — <i>{source_esc}</i>")
        else:
            news_lines.append("• <i>No headlines available. Use /feed add to subscribe.</i>")
        for err in bundle.news.errors:
            news_lines.append(f"• <i>Feed warning: {_escape(err)}</i>")
        sections.append("\n".join(news_lines))
    else:
        sections.append(
            "📰 <b>Top Headlines</b>\n"
            f"• <i>Unavailable: {_escape(bundle.news_error or 'error')}</i>"
        )

    # 3. GitHub Activity
    if bundle.github is not None:
        gh = bundle.github
        if not gh.configured:
            sections.append(
                "🐙 <b>GitHub Activity</b>\n"
                "• <i>Not configured. Set GITHUB_USERNAME or /settings github &lt;user&gt;.</i>"
            )
        else:
            gh_lines = [f"🐙 <b>GitHub Activity (@{_escape(gh.username)})</b>"]
            stat_parts = [
                f"{gh.commit_count} commits",
                f"{gh.pr_count} PRs",
                f"{gh.issue_count} issues",
                f"{gh.release_count} releases",
            ]
            if gh.unread_notifications is not None:
                stat_parts.append(f"{gh.unread_notifications} unread notifications")
            gh_lines.append(f"• <b>Recent:</b> {', '.join(stat_parts)}")
            if gh.items:
                for item in gh.items:
                    repo_esc = _escape(item.repo)
                    summary_esc = _escape(item.summary)
                    href = _safe_href(item.url)
                    if href:
                        gh_lines.append(
                            f'• <a href="{href}"><code>{repo_esc}</code></a>: {summary_esc}'
                        )
                    else:
                        gh_lines.append(f"• <code>{repo_esc}</code>: {summary_esc}")
            else:
                gh_lines.append("• <i>No recent public events.</i>")
            sections.append("\n".join(gh_lines))
    else:
        sections.append(
            "🐙 <b>GitHub Activity</b>\n"
            f"• <i>Unavailable: {_escape(bundle.github_error or 'error')}</i>"
        )

    # 4. Todos
    if bundle.todos is not None:
        todo_lines = ["✅ <b>Prioritized Todos</b>"]
        if bundle.todos:
            for todo in bundle.todos:
                badge = _PRIORITY_BADGE.get(todo.priority, "🟡 MED")
                title_esc = _escape(todo.title)
                meta_parts: list[str] = []
                if todo.due_date:
                    meta_parts.append(f"due {_escape(todo.due_date)}")
                if todo.source == "db" and todo.id is not None:
                    meta_parts.append(f"#{todo.id}")
                elif todo.source == "markdown":
                    meta_parts.append("TODO.md")
                meta = f" <i>({', '.join(meta_parts)})</i>" if meta_parts else ""
                todo_lines.append(f"• <b>[{badge}]</b> {title_esc}{meta}")
        else:
            todo_lines.append("• <i>All clear! No pending tasks.</i>")
        sections.append("\n".join(todo_lines))
    else:
        sections.append(
            f"✅ <b>Prioritized Todos</b>\n"
            f"• <i>Unavailable: {_escape(bundle.todos_error or 'error')}</i>"
        )

    return "\n\n".join(sections)


def _split_oversized_line(line: str, max_length: int) -> list[str]:
    """Split a single line exceeding `max_length` safely without leaving broken HTML tags."""
    plain = html.unescape(_TAG_RE.sub("", line))
    escaped = _escape(plain)
    if len(escaped) <= max_length:
        return [escaped]

    parts: list[str] = []
    remaining = plain
    while remaining:
        # Take a conservative slice of plain text, then grow/shrink so escaped len <= max_length
        take = min(len(remaining), max_length)
        while take > 1 and len(_escape(remaining[:take])) > max_length:
            take = max(1, take - max(1, (len(_escape(remaining[:take])) - max_length)))
        chunk_plain = remaining[:take]
        parts.append(_escape(chunk_plain))
        remaining = remaining[take:]
    return parts


def chunk_html_message(text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> list[str]:
    """Split a formatted HTML digest into chunks strictly <= `max_length` characters."""
    if max_length < 64:
        raise ValueError("max_length must be at least 64 characters")

    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_length:
        return [stripped]

    chunks: list[str] = []
    current = ""

    for paragraph in stripped.split("\n\n"):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= max_length:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(paragraph) <= max_length:
            current = paragraph
            continue

        # Paragraph exceeds max_length: split by individual lines
        for line in paragraph.split("\n"):
            line_candidate = f"{current}\n{line}" if current else line
            if len(line_candidate) <= max_length:
                current = line_candidate
                continue

            if current:
                chunks.append(current)
                current = ""

            if len(line) <= max_length:
                current = line
            else:
                oversized_parts = _split_oversized_line(line, max_length)
                chunks.extend(oversized_parts[:-1])
                current = oversized_parts[-1]

    if current:
        chunks.append(current)
    return chunks


async def send_telegram_chunks(
    *,
    bot_token: str,
    chat_id: str,
    chunks: list[str],
    timeout: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Send HTML message chunks sequentially via Telegram Bot HTTP API."""
    if not chunks:
        return
    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        for chunk in chunks:
            response = await http.post(
                api_url,
                json={
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok", False):
                raise RuntimeError(f"Telegram API error: {payload}")
    finally:
        if owns_client:
            await http.aclose()


async def dispatch_digest_for_chat(
    *,
    db: Database,
    config: AppConfig,
    chat_id: str,
    force: bool = False,
    mark_daily_sent: bool = True,
    now: datetime | None = None,
    send_fn: Callable[[str, list[str]], Awaitable[None]] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> DigestDispatchResult:
    """Build and send today's digest for `chat_id`, enforcing morning day idempotency."""
    lock = _get_chat_lock(str(chat_id).strip())
    async with lock:
        settings = await db.ensure_settings(chat_id, config)
        tz = ZoneInfo(settings.timezone)
        local_now = now.astimezone(tz) if now is not None else datetime.now(tz)
        today_iso = local_now.date().isoformat()

        if not force and settings.last_sent_date == today_iso:
            return DigestDispatchResult(
                sent=False,
                sent_date=today_iso,
                chunks=[],
                total_length=0,
                skipped_reason="already_sent",
            )

        bundle = await collect_digest_bundle(
            db=db,
            config=config,
            settings=settings,
            now=local_now,
            http_client=http_client,
        )
        html_text = format_digest_html(bundle)
        chunks = chunk_html_message(html_text, TELEGRAM_MAX_MESSAGE_LENGTH)
        total_length = sum(len(c) for c in chunks)

        if send_fn is not None:
            await send_fn(settings.chat_id, chunks)
        else:
            token = config.require_telegram_token()
            await send_telegram_chunks(
                bot_token=token,
                chat_id=settings.chat_id,
                chunks=chunks,
                timeout=config.http_timeout_seconds,
                client=http_client,
            )

        status = "sent" if mark_daily_sent else "manual"
        await db.record_digest_run(
            settings.chat_id,
            today_iso,
            total_length,
            status,
            update_last_sent_date=mark_daily_sent,
        )
        return DigestDispatchResult(
            sent=True,
            sent_date=today_iso,
            chunks=chunks,
            total_length=total_length,
        )
