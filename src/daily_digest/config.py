"""Typed configuration loaded from environment variables and `.env` files."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {raw!r}")


def _parse_int(raw: str | None, default: int, name: str, min_val: int, max_val: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if not (min_val <= value <= max_val):
        raise ValueError(f"{name} must be between {min_val} and {max_val}, got {value}")
    return value


def _parse_float(
    raw: str | None, default: float, name: str, min_val: float, max_val: float
) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if not (min_val <= value <= max_val):
        raise ValueError(f"{name} must be between {min_val} and {max_val}, got {value}")
    return value


def _parse_feeds(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    seen: set[str] = set()
    feeds: list[str] = []
    for part in raw.split(","):
        url = part.strip()
        if url and url not in seen:
            seen.add(url)
            feeds.append(url)
    return tuple(feeds)


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Application configuration loaded from environment variables."""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    database_path: Path = Path("data/daily_digest.db")
    timezone: str = "Asia/Kolkata"
    morning_hour: int = 8
    morning_minute: int = 0
    weather_lat: float = 28.6139
    weather_lon: float = 77.2090
    weather_city: str = "New Delhi"
    news_feeds: tuple[str, ...] = ()
    github_username: str = ""
    github_token: str | None = None
    todo_markdown_path: Path | None = None
    http_timeout_seconds: float = 10.0
    allow_private_urls: bool = False
    news_max_items_per_feed: int = 3
    github_max_events: int = 8

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid TIMEZONE: {self.timezone!r}") from exc
        if not (0 <= self.morning_hour <= 23):
            raise ValueError(f"MORNING_HOUR must be 0..23, got {self.morning_hour}")
        if not (0 <= self.morning_minute <= 59):
            raise ValueError(f"MORNING_MINUTE must be 0..59, got {self.morning_minute}")
        if not (-90.0 <= self.weather_lat <= 90.0):
            raise ValueError(f"WEATHER_LAT must be -90..90, got {self.weather_lat}")
        if not (-180.0 <= self.weather_lon <= 180.0):
            raise ValueError(f"WEATHER_LON must be -180..180, got {self.weather_lon}")
        if self.http_timeout_seconds <= 0:
            raise ValueError("HTTP_TIMEOUT_SECONDS must be positive")

    @property
    def morning_time(self) -> str:
        """Return scheduled morning time formatted as HH:MM."""
        return f"{self.morning_hour:02d}:{self.morning_minute:02d}"

    @property
    def cron_expression(self) -> str:
        """Return daily 5-field cron expression for the configured morning time."""
        return f"{self.morning_minute} {self.morning_hour} * * *"

    @property
    def zoneinfo(self) -> ZoneInfo:
        """Return the configured ZoneInfo instance."""
        return ZoneInfo(self.timezone)

    def require_telegram_token(self) -> str:
        """Validate and return the configured Telegram bot token."""
        if not self.telegram_bot_token.strip():
            raise ValueError(
                "TELEGRAM_BOT_TOKEN is required. Set it in your .env file or environment."
            )
        return self.telegram_bot_token.strip()

    def require_telegram_chat_id(self) -> str:
        """Validate and return the configured default Telegram chat ID."""
        if not self.telegram_chat_id.strip():
            raise ValueError(
                "TELEGRAM_CHAT_ID is required. Set it in your .env file or environment."
            )
        return self.telegram_chat_id.strip()


def load_config(env_file: str | Path | None = None, *, override: bool = False) -> AppConfig:
    """Load `AppConfig` from `.env` (if present) and process environment variables."""
    if env_file is not None:
        load_dotenv(dotenv_path=Path(env_file), override=override)
    else:
        load_dotenv(override=override)

    todo_md_raw = os.getenv("TODO_MARKDOWN_PATH", "").strip()
    github_token_raw = os.getenv("GITHUB_TOKEN", "").strip()
    db_path_raw = (
        os.getenv("DATABASE_PATH", "data/daily_digest.db").strip() or "data/daily_digest.db"
    )

    return AppConfig(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        database_path=Path(db_path_raw),
        timezone=os.getenv("TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata",
        morning_hour=_parse_int(os.getenv("MORNING_HOUR"), 8, "MORNING_HOUR", 0, 23),
        morning_minute=_parse_int(os.getenv("MORNING_MINUTE"), 0, "MORNING_MINUTE", 0, 59),
        weather_lat=_parse_float(os.getenv("WEATHER_LAT"), 28.6139, "WEATHER_LAT", -90.0, 90.0),
        weather_lon=_parse_float(os.getenv("WEATHER_LON"), 77.2090, "WEATHER_LON", -180.0, 180.0),
        weather_city=os.getenv("WEATHER_CITY", "New Delhi").strip() or "New Delhi",
        news_feeds=_parse_feeds(os.getenv("NEWS_FEEDS")),
        github_username=os.getenv("GITHUB_USERNAME", "").strip(),
        github_token=github_token_raw or None,
        todo_markdown_path=Path(todo_md_raw) if todo_md_raw else None,
        http_timeout_seconds=_parse_float(
            os.getenv("HTTP_TIMEOUT_SECONDS"), 10.0, "HTTP_TIMEOUT_SECONDS", 0.5, 120.0
        ),
        allow_private_urls=_parse_bool(os.getenv("ALLOW_PRIVATE_URLS"), default=False),
        news_max_items_per_feed=_parse_int(
            os.getenv("NEWS_MAX_ITEMS_PER_FEED"), 3, "NEWS_MAX_ITEMS_PER_FEED", 1, 20
        ),
        github_max_events=_parse_int(os.getenv("GITHUB_MAX_EVENTS"), 8, "GITHUB_MAX_EVENTS", 1, 30),
    )
