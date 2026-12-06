"""Tests for Telegram bot command handlers and croniter morning scheduler."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from daily_digest import bot as bot_module
from daily_digest.bot import (
    digest_command,
    feed_command,
    is_morning_digest_due,
    run_scheduler_iteration,
    settings_command,
    start_command,
    todo_command,
)
from daily_digest.config import AppConfig
from daily_digest.db import Database, DigestSettings
from daily_digest.services.collectors.github_activity import GitHubActivityReport
from daily_digest.services.collectors.news import NewsDigest
from daily_digest.services.collectors.weather import WeatherReport


def _make_update_and_context(
    db: Database,
    config: AppConfig,
    *,
    chat_id: int = 12345,
    args: list[str] | None = None,
) -> tuple[SimpleNamespace, SimpleNamespace]:
    reply_text = AsyncMock()
    send_message = AsyncMock()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=SimpleNamespace(reply_text=reply_text),
    )
    context = SimpleNamespace(
        args=args or [],
        bot=SimpleNamespace(send_message=send_message),
        application=SimpleNamespace(bot_data={"db": db, "config": config}),
    )
    return update, context


async def test_start_and_todo_commands(tmp_path: Path) -> None:
    config = AppConfig(database_path=tmp_path / "bot.db", weather_city="Bengaluru")
    async with Database(config.database_path) as db:
        update, ctx = _make_update_and_context(db, config)
        await start_command(update, ctx)
        assert (
            "Welcome to Daily Digest Bot" in update.effective_message.reply_text.call_args.args[0]
        )

        update, ctx = _make_update_and_context(
            db, config, args=["add", "Deploy", "release", "--high", "--due", "2026-12-08"]
        )
        await todo_command(update, ctx)
        add_reply = update.effective_message.reply_text.call_args.args[0]
        assert "#1" in add_reply
        assert "[HIGH]" in add_reply
        assert "Deploy release" in add_reply

        update, ctx = _make_update_and_context(db, config, args=["list"])
        await todo_command(update, ctx)
        list_reply = update.effective_message.reply_text.call_args.args[0]
        assert "Deploy release" in list_reply

        update, ctx = _make_update_and_context(db, config, args=["done", "1"])
        await todo_command(update, ctx)
        done_reply = update.effective_message.reply_text.call_args.args[0]
        assert "Completed" in done_reply

        update, ctx = _make_update_and_context(db, config, args=["clear"])
        await todo_command(update, ctx)
        clear_reply = update.effective_message.reply_text.call_args.args[0]
        assert "Cleared <b>1</b>" in clear_reply


async def test_digest_command_sends_formatted_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_weather(**_kwargs) -> WeatherReport:
        return WeatherReport(
            city="New Delhi",
            temperature_c=21.0,
            apparent_temp_c=20.5,
            temp_max_c=26.0,
            temp_min_c=14.0,
            precipitation_prob=5,
            wind_speed_kmh=9.0,
            weather_code=0,
            emoji="☀️",
            condition="Clear sky",
        )

    async def fake_news(*_args, **_kwargs) -> NewsDigest:
        return NewsDigest()

    async def fake_github(**_kwargs) -> GitHubActivityReport:
        return GitHubActivityReport(username="Ruzen05", configured=True)

    monkeypatch.setattr("daily_digest.services.digest.collect_weather", fake_weather)
    monkeypatch.setattr("daily_digest.services.digest.collect_news", fake_news)
    monkeypatch.setattr("daily_digest.services.digest.collect_github_activity", fake_github)

    config = AppConfig(database_path=tmp_path / "digest_cmd.db")
    async with Database(config.database_path) as db:
        await db.ensure_settings("12345", config)
        await db.add_todo("12345", "Ship v0.1.0", priority="high")

        update, ctx = _make_update_and_context(db, config)
        await digest_command(update, ctx)

        ctx.bot.send_message.assert_awaited_once()
        sent_kwargs = ctx.bot.send_message.call_args.kwargs
        assert sent_kwargs["chat_id"] == "12345"
        assert sent_kwargs["parse_mode"] == "HTML"
        assert "Good Morning" in sent_kwargs["text"]
        assert "Ship v0.1.0" in sent_kwargs["text"]

        # Manual /digest does not suppress today's scheduled morning digest
        settings = await db.get_settings("12345")
        assert settings is not None
        assert settings.last_sent_date is None


async def test_feed_and_settings_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bot_module,
        "validate_public_url_async",
        AsyncMock(side_effect=lambda u, **_kw: _real_validate(u)),
    )

    from daily_digest.security import validate_public_url

    def _real_validate(url: str) -> str:
        return validate_public_url(
            url, allow_private=False, dns_lookup=lambda _h, _p: ["93.184.216.34"]
        )

    config = AppConfig(database_path=tmp_path / "feeds.db")
    async with Database(config.database_path) as db:
        update, ctx = _make_update_and_context(
            db, config, args=["add", "https://example.com/rss.xml", "Example"]
        )
        await feed_command(update, ctx)
        assert "Subscribed" in update.effective_message.reply_text.call_args.args[0]

        update, ctx = _make_update_and_context(
            db, config, args=["add", "http://127.0.0.1/private.xml"]
        )
        await feed_command(update, ctx)
        assert "rejected" in update.effective_message.reply_text.call_args.args[0].lower()

        update, ctx = _make_update_and_context(db, config, args=["time", "07:15"])
        await settings_command(update, ctx)
        assert "07:15" in update.effective_message.reply_text.call_args.args[0]

        update, ctx = _make_update_and_context(db, config, args=["pause"])
        await settings_command(update, ctx)
        settings = await db.get_settings("12345")
        assert settings is not None
        assert settings.enabled is False


def test_is_morning_digest_due_with_croniter() -> None:
    settings = DigestSettings(
        chat_id="1",
        city="New Delhi",
        latitude=28.6139,
        longitude=77.209,
        timezone="Asia/Kolkata",
        morning_time="08:00",
        github_username="",
        enabled=True,
        last_sent_date=None,
    )
    before = datetime(2026, 12, 5, 7, 59, tzinfo=ZoneInfo("Asia/Kolkata"))
    at_time = datetime(2026, 12, 5, 8, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    assert is_morning_digest_due(settings, now_utc=before) is False
    assert is_morning_digest_due(settings, now_utc=at_time) is True

    already_sent = DigestSettings(
        chat_id="1",
        city="New Delhi",
        latitude=28.6139,
        longitude=77.209,
        timezone="Asia/Kolkata",
        morning_time="08:00",
        github_username="",
        enabled=True,
        last_sent_date="2026-12-05",
    )
    assert is_morning_digest_due(already_sent, now_utc=at_time) is False


async def test_scheduler_iteration_dispatches_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_weather(**_kwargs) -> WeatherReport:
        return WeatherReport(
            city="New Delhi",
            temperature_c=20.0,
            apparent_temp_c=19.0,
            temp_max_c=25.0,
            temp_min_c=13.0,
            precipitation_prob=0,
            wind_speed_kmh=5.0,
            weather_code=0,
            emoji="☀️",
            condition="Clear sky",
        )

    async def fake_news(*_args, **_kwargs) -> NewsDigest:
        return NewsDigest()

    async def fake_github(**_kwargs) -> GitHubActivityReport:
        return GitHubActivityReport(username="", configured=False)

    monkeypatch.setattr("daily_digest.services.digest.collect_weather", fake_weather)
    monkeypatch.setattr("daily_digest.services.digest.collect_news", fake_news)
    monkeypatch.setattr("daily_digest.services.digest.collect_github_activity", fake_github)

    config = AppConfig(database_path=tmp_path / "sched.db", morning_hour=8, morning_minute=0)
    mock_bot = SimpleNamespace(send_message=AsyncMock())
    now_local = datetime(2026, 12, 5, 8, 1, tzinfo=ZoneInfo("Asia/Kolkata"))

    async with Database(config.database_path) as db:
        await db.ensure_settings("777", config)
        sent_first = await run_scheduler_iteration(
            db=db, config=config, bot=mock_bot, now_utc=now_local
        )
        sent_second = await run_scheduler_iteration(
            db=db, config=config, bot=mock_bot, now_utc=now_local
        )

    assert sent_first == 1
    assert sent_second == 0
    mock_bot.send_message.assert_awaited_once()
