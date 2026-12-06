"""Tests for concurrent digest assembly, HTML escaping, chunking, and morning idempotency."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from daily_digest.config import AppConfig
from daily_digest.db import Database
from daily_digest.services.collectors.github_activity import (
    GitHubActivityItem,
    GitHubActivityReport,
)
from daily_digest.services.collectors.news import NewsDigest, NewsItem
from daily_digest.services.collectors.todos import UnifiedTodo
from daily_digest.services.collectors.weather import WeatherReport
from daily_digest.services.digest import (
    DigestBundle,
    chunk_html_message,
    collect_digest_bundle,
    dispatch_digest_for_chat,
    format_digest_html,
    send_telegram_chunks,
)


async def test_collect_digest_bundle_isolates_failing_collector(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.open-meteo.com":
            return httpx.Response(500, text="Weather service down")
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=[])
        return httpx.Response(200, text="<rss><channel></channel></rss>")

    config = AppConfig(
        database_path=tmp_path / "digest.db",
        github_username="Ruzen05",
        weather_city="New Delhi",
        timezone="Asia/Kolkata",
    )

    async with Database(config.database_path) as db:
        settings = await db.ensure_settings("42", config)
        await db.add_todo("42", "Write integration tests", priority="high")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            bundle = await collect_digest_bundle(
                db=db,
                config=config,
                settings=settings,
                http_client=client,
            )

    assert bundle.weather is None
    assert bundle.weather_error is not None
    assert "500" in bundle.weather_error
    assert bundle.github is not None
    assert bundle.todos is not None
    assert len(bundle.todos) == 1

    rendered = format_digest_html(bundle)
    assert "Unavailable:" in rendered
    assert "Write integration tests" in rendered


def test_format_digest_html_escapes_untrusted_text() -> None:
    bundle = DigestBundle(
        date_label="Saturday, 05 Dec 2026",
        date_iso="2026-12-05",
        timezone="Asia/Kolkata",
        weather=WeatherReport(
            city="Delhi <NCR> & Co",
            temperature_c=24.0,
            apparent_temp_c=23.5,
            temp_max_c=28.0,
            temp_min_c=15.0,
            precipitation_prob=10,
            wind_speed_kmh=8.0,
            weather_code=0,
            emoji="☀️",
            condition="Clear & Sunny",
        ),
        news=NewsDigest(
            items=[
                NewsItem(
                    title="A < B & C > D",
                    link="https://example.com/a?x=1&y=2",
                    source="News <Feed>",
                ),
                NewsItem(
                    title="Unsafe Link Item",
                    link="javascript:alert(1)",
                    source="Sketchy",
                ),
            ]
        ),
        github=GitHubActivityReport(
            username="dev_user",
            items=[
                GitHubActivityItem(
                    event_type="PushEvent",
                    repo="dev/repo",
                    summary="fix: handle <tag> & quotes",
                    url="https://github.com/dev/repo",
                )
            ],
            commit_count=1,
        ),
        todos=[
            UnifiedTodo(
                source="db",
                id=7,
                title="Review <PR> & merge",
                priority="high",
                due_date="2026-12-06",
            )
        ],
    )

    rendered = format_digest_html(bundle)
    assert "<script>" not in rendered
    assert "javascript:alert" not in rendered
    assert "Delhi &lt;NCR&gt; &amp; Co" in rendered
    assert "A &lt; B &amp; C &gt; D" in rendered
    assert 'href="https://example.com/a?x=1&amp;y=2"' in rendered
    assert "fix: handle &lt;tag&gt; &amp; quotes" in rendered
    assert "Review &lt;PR&gt; &amp; merge" in rendered


def test_chunk_html_message_respects_4096_limit() -> None:
    long_lines = [f"• <b>Item {i}</b> — {'x' * 180}" for i in range(60)]
    text = "<b>Header</b>\n\n" + "\n".join(long_lines) + "\n\n" + f"<b>VeryLong</b> {'z' * 5000}"

    chunks = chunk_html_message(text, max_length=4096)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk) <= 4096
        assert chunk.count("<b>") == chunk.count("</b>")


async def test_dispatch_digest_morning_idempotency(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.open-meteo.com":
            return httpx.Response(
                200,
                json={
                    "current": {
                        "temperature_2m": 20.0,
                        "apparent_temperature": 20.0,
                        "weather_code": 0,
                    },
                    "daily": {"temperature_2m_max": [25.0], "temperature_2m_min": [12.0]},
                },
            )
        return httpx.Response(200, json=[])

    config = AppConfig(
        database_path=tmp_path / "idempotent.db",
        timezone="Asia/Kolkata",
    )
    sent_payloads: list[tuple[str, list[str]]] = []

    async def fake_send(chat_id: str, chunks: list[str]) -> None:
        sent_payloads.append((chat_id, chunks))

    day1 = datetime(2026, 12, 5, 8, 5, tzinfo=ZoneInfo("Asia/Kolkata"))
    day2 = datetime(2026, 12, 6, 8, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    async with (
        Database(config.database_path) as db,
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client,
    ):
        res1 = await dispatch_digest_for_chat(
            db=db,
            config=config,
            chat_id="999",
            force=False,
            now=day1,
            send_fn=fake_send,
            http_client=client,
        )
        res2 = await dispatch_digest_for_chat(
            db=db,
            config=config,
            chat_id="999",
            force=False,
            now=day1,
            send_fn=fake_send,
            http_client=client,
        )
        res3 = await dispatch_digest_for_chat(
            db=db,
            config=config,
            chat_id="999",
            force=False,
            now=day2,
            send_fn=fake_send,
            http_client=client,
        )
        runs = await db.list_digest_runs("999")
        settings = await db.get_settings("999")

    assert res1.sent is True
    assert res2.sent is False
    assert res2.skipped_reason == "already_sent"
    assert res3.sent is True
    assert len(sent_payloads) == 2
    assert len(runs) == 2
    assert settings is not None
    assert settings.last_sent_date == "2026-12-06"


async def test_send_telegram_chunks_http() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/bot123:ABC/sendMessage"
        import json

        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await send_telegram_chunks(
            bot_token="123:ABC",
            chat_id="555",
            chunks=["<b>Part 1</b>", "<b>Part 2</b>"],
            client=client,
        )

    assert len(captured) == 2
    assert captured[0]["parse_mode"] == "HTML"
    assert captured[1]["text"] == "<b>Part 2</b>"
