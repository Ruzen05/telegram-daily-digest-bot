"""Tests for weather, RSS/Atom news + SSRF, GitHub activity, and todo collectors."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from daily_digest.db import Database
from daily_digest.security import UnsafeURLError, validate_public_url
from daily_digest.services.collectors.github_activity import collect_github_activity
from daily_digest.services.collectors.news import collect_news
from daily_digest.services.collectors.todos import collect_todos, parse_markdown_todos
from daily_digest.services.collectors.weather import collect_weather, geocode_city


async def test_collect_weather_open_meteo() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.open-meteo.com"
        assert request.url.params["latitude"] == "28.6139"
        payload = {
            "current": {
                "temperature_2m": 22.4,
                "apparent_temperature": 21.8,
                "weather_code": 2,
                "wind_speed_10m": 11.5,
            },
            "daily": {
                "weather_code": [2],
                "temperature_2m_max": [27.1],
                "temperature_2m_min": [14.3],
                "precipitation_probability_max": [15],
            },
        }
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await collect_weather(
            city="New Delhi",
            latitude=28.6139,
            longitude=77.2090,
            timezone="Asia/Kolkata",
            client=client,
        )

    assert report.city == "New Delhi"
    assert report.temperature_c == pytest.approx(22.4)
    assert report.apparent_temp_c == pytest.approx(21.8)
    assert report.temp_max_c == pytest.approx(27.1)
    assert report.temp_min_c == pytest.approx(14.3)
    assert report.precipitation_prob == 15
    assert report.wind_speed_kmh == pytest.approx(11.5)
    assert report.emoji == "⛅"
    assert report.condition == "Partly cloudy"


async def test_geocode_city() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "geocoding-api.open-meteo.com"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "name": "Tokyo",
                        "country": "Japan",
                        "latitude": 35.6895,
                        "longitude": 139.6917,
                        "timezone": "Asia/Tokyo",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        geo = await geocode_city("Tokyo", client=client)

    assert geo is not None
    assert geo.name == "Tokyo"
    assert geo.country == "Japan"
    assert geo.latitude == pytest.approx(35.6895)


async def test_collect_news_rss_atom_dedup_and_error_isolation() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8" ?>
    <rss version="2.0"><channel><title>Tech Wire</title>
      <item><title>Python 3.13 Released</title><link>https://example.org/py313</link></item>
      <item><title>Async SQLite Tips</title><link>https://example.org/sqlite</link></item>
      <item><title>Extra Item 3</title><link>https://example.org/item3</link></item>
      <item><title>Capped Item 4</title><link>https://example.org/item4</link></item>
    </channel></rss>"""

    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><title>Dev Atom</title>
      <entry><title>Python 3.13 Released</title><link href="https://example.org/py313"/></entry>
      <entry><title>Ruff Formatter Guide</title><link href="https://example.org/ruff"/></entry>
    </feed>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "rss.xml" in url:
            return httpx.Response(200, text=rss_xml)
        if "atom.xml" in url:
            return httpx.Response(200, text=atom_xml)
        return httpx.Response(503, text="Upstream error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        digest = await collect_news(
            [
                ("https://news.example.com/rss.xml", "Tech Wire"),
                ("https://blog.example.com/atom.xml", "Dev Atom"),
                ("https://broken.example.com/feed.xml", "Broken"),
            ],
            max_per_feed=3,
            client=client,
        )

    titles = [item.title for item in digest.items]
    assert "Python 3.13 Released" in titles
    assert titles.count("Python 3.13 Released") == 1  # deduplicated
    assert "Capped Item 4" not in titles  # capped at 3 per feed
    assert "Ruff Formatter Guide" in titles
    assert len(digest.errors) == 1
    assert "503" in digest.errors[0]


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/feed.xml",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.1/rss",
        "http://192.168.1.50/rss",
        "http://[::1]/rss",
        "http://localhost:8080/rss",
        "http://service.internal/rss",
        "file:///etc/passwd",
        "https://user:pass@example.com/rss",
    ],
)
def test_ssrf_blocks_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(UnsafeURLError):
        validate_public_url(bad_url, allow_private=False)


def test_ssrf_blocks_dns_resolving_to_loopback() -> None:
    with pytest.raises(UnsafeURLError):
        validate_public_url(
            "https://rebind.example.com/rss",
            allow_private=False,
            dns_lookup=lambda _h, _p: ["127.0.0.1"],
        )


async def test_collect_news_blocks_ssrf_and_unsafe_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "redirect.example.com" in str(request.url):
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})
        raise AssertionError(f"Should never fetch unsafe URL: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        digest = await collect_news(
            [
                "http://127.0.0.1/secret.xml",
                "https://redirect.example.com/feed.xml",
            ],
            allow_private=False,
            client=client,
        )

    assert digest.items == []
    assert len(digest.errors) == 2
    assert all("blocked" in err.lower() for err in digest.errors)


async def test_collect_github_activity_with_token_and_notifications() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer ghp_test_token"
        if request.url.path == "/users/Ruzen05/events":
            events = [
                {
                    "type": "PushEvent",
                    "repo": {"name": "Ruzen05/daily-digest"},
                    "payload": {
                        "ref": "refs/heads/main",
                        "size": 2,
                        "commits": [{"message": "feat: add digest builder"}],
                    },
                    "created_at": "2026-12-05T07:00:00Z",
                },
                {
                    "type": "PullRequestEvent",
                    "repo": {"name": "Ruzen05/daily-digest"},
                    "payload": {
                        "action": "opened",
                        "pull_request": {
                            "number": 12,
                            "title": "Add CI workflow",
                            "html_url": "https://github.com/Ruzen05/daily-digest/pull/12",
                        },
                    },
                },
                {
                    "type": "IssuesEvent",
                    "repo": {"name": "Ruzen05/daily-digest"},
                    "payload": {
                        "action": "closed",
                        "issue": {
                            "number": 5,
                            "title": "Fix chunking",
                            "html_url": "https://github.com/Ruzen05/daily-digest/issues/5",
                        },
                    },
                },
                {
                    "type": "ReleaseEvent",
                    "repo": {"name": "Ruzen05/daily-digest"},
                    "payload": {
                        "release": {
                            "tag_name": "v0.1.0",
                            "html_url": "https://github.com/Ruzen05/daily-digest/releases/tag/v0.1.0",
                        }
                    },
                },
            ]
            return httpx.Response(200, content=json.dumps(events))
        if request.url.path == "/notifications":
            return httpx.Response(200, json=[{"id": "1"}, {"id": "2"}])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await collect_github_activity(
            username="Ruzen05",
            token="ghp_test_token",
            client=client,
        )

    assert report.configured is True
    assert report.commit_count == 2
    assert report.pr_count == 1
    assert report.issue_count == 1
    assert report.release_count == 1
    assert report.unread_notifications == 2
    assert len(report.items) == 4
    assert "feat: add digest builder" in report.items[0].summary


async def test_collect_todos_merges_sqlite_and_markdown_sorted(tmp_path: Path) -> None:
    todo_md = tmp_path / "TODO.md"
    todo_md.write_text(
        "\n".join(
            [
                "# Inbox",
                "- [x] Completed task should be ignored",
                "- [ ] Water plants [low]",
                "- [ ] Renew passport [high] due:2026-12-06",
                "* [ ] Read paper due:2026-12-10",
            ]
        ),
        encoding="utf-8",
    )

    parsed_md = parse_markdown_todos(todo_md.read_text(encoding="utf-8"))
    assert len(parsed_md) == 3

    async with Database(tmp_path / "test.db") as db:
        await db.add_todo("100", "Submit tax form", priority="high", due_date="2026-12-05")
        await db.add_todo("100", "Refactor CLI", priority="medium")
        done = await db.add_todo("100", "Old done item", priority="high")
        await db.mark_todo_done("100", done.id)

        todos = await collect_todos(db=db, chat_id="100", markdown_path=todo_md)

    assert [t.title for t in todos] == [
        "Submit tax form",  # high, due 2026-12-05
        "Renew passport",  # high, due 2026-12-06
        "Read paper",  # medium, due 2026-12-10
        "Refactor CLI",  # medium, no due date
        "Water plants",  # low, no due date
    ]
    assert todos[0].source == "db"
    assert todos[1].source == "markdown"
