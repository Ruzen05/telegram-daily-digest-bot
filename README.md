# Telegram Daily Digest Bot

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://docs.astral.sh/ruff/)
[![Tests: pytest](https://img.shields.io/badge/tests-pytest-0A9EDC.svg)](https://docs.pytest.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A production-grade async Telegram morning briefing bot and Rich CLI that aggregates **live Open-Meteo weather**, **SSRF-safe RSS/Atom news feeds**, **GitHub activity**, and **prioritized todos** (SQLite + optional `TODO.md`) into a clean, HTML-formatted daily digest.

---

## Architecture

```mermaid
flowchart LR
    subgraph Collectors["Morning Data Collectors (asyncio.gather)"]
        W["Open-Meteo Weather\n(No API key)"]
        N["RSS/Atom News\n(SSRF-safe + Dedup)"]
        G["GitHub Activity\n(Events + Notifications)"]
        T["Todos Aggregator\n(SQLite + TODO.md)"]
    end

    F["HTML Formatter & Chunker\n(HTML-escaped, <= 4096 chars)"]
    S["Croniter Scheduler\n(Daily Idempotent Dispatch)"]
    B["Telegram Bot & CLI\n(python-telegram-bot + Typer/Rich)"]
    DB[("Async SQLite\nWAL + Migrations")]

    W --> F
    N --> F
    G --> F
    T --> F
    DB <--> T
    DB <--> S
    F --> S
    S --> B
    F --> B
```

### Key Highlights

- **Fault-Tolerant Concurrent Collection**: All 4 collectors execute via `asyncio.gather(..., return_exceptions=True)` so one flaky feed or upstream outage never breaks your morning briefing.
- **SSRF-Safe Feed Ingestion**: Blocks private/loopback/link-local IPs, `.local`/`.internal` hostnames, embedded credentials, and unsafe HTTP redirects before fetching RSS/Atom feeds.
- **Morning Idempotency**: Tracks `last_sent_date` per chat in SQLite (`digest_settings`) plus audit logs (`digest_runs`) so scheduled dispatches fire at most once per calendar day.
- **Zero-Key Weather**: Powered by Open-Meteo forecast and geocoding APIs with full WMO weather code mapping.
- **Telegram-Safe HTML & Chunking**: Escapes all untrusted feed/GitHub/todo strings and splits messages cleanly under Telegram's 4,096-character limit without tearing HTML tags.

---

## Quick Start

### 1. Create a Telegram Bot via BotFather

1. Open Telegram and message [@BotFather](https://t.me/BotFather).
2. Send `/newbot`, choose a display name and username ending in `bot`.
3. Copy the HTTP API token into `TELEGRAM_BOT_TOKEN`.
4. To find your `TELEGRAM_CHAT_ID`, message your new bot once, or message [@userinfobot](https://t.me/userinfobot) / inspect `https://api.telegram.org/bot<TOKEN>/getUpdates`.

### 2. Install & Configure

```bash
git clone https://github.com/Ruzen05/telegram-daily-digest-bot.git
cd telegram-daily-digest-bot

cp .env.example .env
# Edit .env with your TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, NEWS_FEEDS, etc.

uv sync --python 3.12
```

### 3. Preview, Dispatch, or Run the Bot

```bash
# Preview today's digest in your terminal
uv run daily-digest preview

# Dispatch once right now via Telegram HTTP API
uv run daily-digest send-now

# Run the long-polling Telegram bot + daily morning scheduler
uv run daily-digest run-bot

# Or invoke as a Python module
uv run python -m daily_digest --help
```

---

## Telegram Commands

| Command | Description |
| :--- | :--- |
| `/start` | Initialize chat settings and display command overview |
| `/digest` | Generate and send today's live digest immediately |
| `/weather [city]` | Fetch live forecast for configured coordinates or any city name |
| `/todo add <title> [--high\|--medium\|--low] [--due YYYY-MM-DD]` | Add a prioritized task to SQLite |
| `/todo list` | List open tasks from SQLite and `TODO.md` sorted by priority & due date |
| `/todo done <id>` | Mark a SQLite task as completed |
| `/todo clear` | Delete completed SQLite tasks |
| `/feed add <url> [label]` | Validate (SSRF-checked) and subscribe to an RSS/Atom feed |
| `/feed list` | List subscribed feeds with IDs |
| `/feed remove <id\|url>` | Unsubscribe from a feed |
| `/settings` | View current preferences (`time`, `tz`, `city`, `github`, `pause`, `resume`) |

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `daily-digest preview [--chat-id ID] [--env-file PATH]` | Render today's compiled digest in a Rich terminal panel |
| `daily-digest send-now [--idempotent] [--no-mark-sent]` | Dispatch today's digest once via Telegram Bot HTTP API |
| `daily-digest run-bot [--poll-interval 30]` | Start `python-telegram-bot` polling + `croniter` morning scheduler |
| `daily-digest todo add <title> [-p high\|medium\|low] [-d YYYY-MM-DD]` | Add a task to SQLite |
| `daily-digest todo list [--all]` | Display tasks in a Rich table |
| `daily-digest todo done <id>` | Mark task completed |
| `daily-digest todo clear` | Purge completed tasks |

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | `""` | Bot token from `@BotFather` (required for `send-now` / `run-bot`) |
| `TELEGRAM_CHAT_ID` | `""` | Default target chat ID |
| `DATABASE_PATH` | `data/daily_digest.db` | SQLite database file path |
| `TIMEZONE` | `Asia/Kolkata` | IANA timezone for dates and morning schedule |
| `MORNING_HOUR` | `8` | Scheduled morning hour (`0`-`23`) |
| `MORNING_MINUTE` | `0` | Scheduled morning minute (`0`-`59`) |
| `WEATHER_LAT` | `28.6139` | Default latitude |
| `WEATHER_LON` | `77.2090` | Default longitude |
| `WEATHER_CITY` | `New Delhi` | Display city name |
| `NEWS_FEEDS` | `""` | Comma-separated RSS/Atom URLs seeded on chat initialization |
| `GITHUB_USERNAME` | `""` | GitHub username for recent events |
| `GITHUB_TOKEN` | `""` | Optional PAT for higher rate limits and `/notifications` |
| `TODO_MARKDOWN_PATH` | `""` | Optional path to a local `TODO.md` with `- [ ]` checkboxes |
| `HTTP_TIMEOUT_SECONDS` | `10.0` | HTTP request timeout in seconds |
| `ALLOW_PRIVATE_URLS` | `false` | Allow private/localhost RSS URLs (keep `false` in production) |

---

## Docker & Docker Compose

```bash
cp .env.example .env
# Populate TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env
docker compose up -d --build
docker compose logs -f
```

SQLite data is persisted to `./data` on the host.

---

## Development & Testing

```bash
uv run ruff format --check .
uv run ruff check .
uv run pytest -v
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md) for contribution guidelines and release notes.

## License

MIT License — Copyright (c) 2026 Ruzen05. See [LICENSE](LICENSE).
