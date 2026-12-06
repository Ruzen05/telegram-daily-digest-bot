# Changelog

All notable changes to this project will be documented in this file.

## [0.1.0] - 2026-12-05

### Added
- Typed `.env` configuration loader (`AppConfig`) with timezone and coordinate validation.
- Async SQLite repository (`WAL`, `foreign_keys=ON`, `schema_migrations`, serialized write lock) managing `todos`, `news_feeds`, `digest_settings`, and `digest_runs`.
- Four concurrent morning collectors: Open-Meteo weather + geocoding, SSRF-safe RSS/Atom news with deduplication, GitHub events/notifications, and SQLite + `TODO.md` priority aggregator.
- Fault-tolerant HTML digest builder with automatic 4,096-character chunking and morning calendar-day idempotency.
- `python-telegram-bot` command handlers (`/start`, `/digest`, `/weather`, `/todo`, `/feed`, `/settings`) and `croniter` daily scheduler loop.
- Typer + Rich CLI (`preview`, `send-now`, `run-bot`, `todo add|list|done|clear`).
- Docker, Docker Compose, GitHub Actions CI, and unit/integration test suite.
