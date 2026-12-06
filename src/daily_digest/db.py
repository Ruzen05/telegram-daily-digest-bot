"""Async SQLite repository with schema migrations and serialized writes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiosqlite

from daily_digest.config import AppConfig

VALID_PRIORITIES = ("high", "medium", "low")
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _default_feed_label(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or url
    return host.removeprefix("www.")


@dataclass(frozen=True, slots=True)
class TodoItem:
    """Stored todo row."""

    id: int
    chat_id: str
    title: str
    priority: str
    due_date: str | None
    is_done: bool
    done_at: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class NewsFeedRecord:
    """Stored RSS/Atom feed subscription."""

    id: int
    chat_id: str
    url: str
    label: str
    created_at: str


@dataclass(frozen=True, slots=True)
class DigestSettings:
    """Per-chat digest preferences and idempotency state."""

    chat_id: str
    city: str
    latitude: float
    longitude: float
    timezone: str
    morning_time: str
    github_username: str
    enabled: bool
    last_sent_date: str | None


@dataclass(frozen=True, slots=True)
class DigestRunRecord:
    """Audit row for a dispatched digest."""

    id: int
    chat_id: str
    sent_date: str
    summary_length: int
    status: str
    created_at: str


class Database:
    """Async SQLite wrapper using WAL mode, foreign keys, and a serialized write lock."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def __aenter__(self) -> Database:
        await self.initialize()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call initialize() first.")
        return self._conn

    async def initialize(self) -> None:
        """Open the SQLite connection, configure pragmas, and apply pending migrations."""
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._apply_migrations()

    async def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _apply_migrations(self) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            cursor = await self.conn.execute("SELECT version FROM schema_migrations")
            applied = {row["version"] for row in await cursor.fetchall()}

            migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
            for path in migration_files:
                version = path.stem
                if version in applied:
                    continue
                sql = path.read_text(encoding="utf-8")
                await self.conn.executescript(sql)
                await self.conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, _utc_now_iso()),
                )
            await self.conn.commit()

    async def ensure_settings(self, chat_id: str, config: AppConfig) -> DigestSettings:
        """Return existing chat settings or initialize them from `AppConfig`."""
        chat_key = str(chat_id).strip()
        async with self._write_lock:
            cursor = await self.conn.execute(
                "SELECT * FROM digest_settings WHERE chat_id = ?", (chat_key,)
            )
            row = await cursor.fetchone()
            if row is None:
                await self.conn.execute(
                    """
                    INSERT INTO digest_settings (
                        chat_id, city, latitude, longitude, timezone,
                        morning_time, github_username, enabled, last_sent_date
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, NULL)
                    """,
                    (
                        chat_key,
                        config.weather_city,
                        config.weather_lat,
                        config.weather_lon,
                        config.timezone,
                        config.morning_time,
                        config.github_username,
                    ),
                )
                for feed_url in config.news_feeds:
                    await self.conn.execute(
                        """
                        INSERT OR IGNORE INTO news_feeds (chat_id, url, label, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (chat_key, feed_url, _default_feed_label(feed_url), _utc_now_iso()),
                    )
                await self.conn.commit()
                cursor = await self.conn.execute(
                    "SELECT * FROM digest_settings WHERE chat_id = ?", (chat_key,)
                )
                row = await cursor.fetchone()
                assert row is not None
            return self._row_to_settings(row)

    async def get_settings(self, chat_id: str) -> DigestSettings | None:
        """Fetch digest settings for a chat, if present."""
        cursor = await self.conn.execute(
            "SELECT * FROM digest_settings WHERE chat_id = ?", (str(chat_id).strip(),)
        )
        row = await cursor.fetchone()
        return self._row_to_settings(row) if row is not None else None

    async def list_enabled_settings(self) -> list[DigestSettings]:
        """List all chats with scheduled daily digests enabled."""
        cursor = await self.conn.execute(
            "SELECT * FROM digest_settings WHERE enabled = 1 ORDER BY chat_id ASC"
        )
        rows = await cursor.fetchall()
        return [self._row_to_settings(r) for r in rows]

    async def update_settings(self, chat_id: str, **fields: Any) -> DigestSettings:
        """Update allowed digest settings fields for an existing chat."""
        allowed = {
            "city",
            "latitude",
            "longitude",
            "timezone",
            "morning_time",
            "github_username",
            "enabled",
            "last_sent_date",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unsupported settings fields: {sorted(unknown)}")
        if not fields:
            current = await self.get_settings(chat_id)
            if current is None:
                raise KeyError(f"No settings found for chat_id={chat_id}")
            return current

        normalized: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "enabled":
                normalized[key] = 1 if value else 0
            else:
                normalized[key] = value

        assignments = ", ".join(f"{col} = ?" for col in normalized)
        values = [*normalized.values(), str(chat_id).strip()]
        async with self._write_lock:
            cursor = await self.conn.execute(
                f"UPDATE digest_settings SET {assignments} WHERE chat_id = ?", values
            )
            if cursor.rowcount == 0:
                raise KeyError(f"No settings found for chat_id={chat_id}")
            await self.conn.commit()
        updated = await self.get_settings(chat_id)
        assert updated is not None
        return updated

    async def add_todo(
        self,
        chat_id: str,
        title: str,
        priority: str = "medium",
        due_date: str | None = None,
    ) -> TodoItem:
        """Insert a new active todo item."""
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Todo title cannot be empty.")
        clean_priority = priority.strip().lower()
        if clean_priority not in VALID_PRIORITIES:
            raise ValueError(f"Priority must be one of {VALID_PRIORITIES}, got {priority!r}")
        clean_due = due_date.strip() if due_date and due_date.strip() else None
        created_at = _utc_now_iso()

        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO todos (chat_id, title, priority, due_date, is_done, done_at, created_at)
                VALUES (?, ?, ?, ?, 0, NULL, ?)
                """,
                (str(chat_id).strip(), clean_title, clean_priority, clean_due, created_at),
            )
            todo_id = cursor.lastrowid
            await self.conn.commit()
            assert todo_id is not None
            row_cur = await self.conn.execute("SELECT * FROM todos WHERE id = ?", (todo_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return self._row_to_todo(row)

    async def list_todos(self, chat_id: str, *, include_done: bool = False) -> list[TodoItem]:
        """List todos for a chat."""
        if include_done:
            cursor = await self.conn.execute(
                "SELECT * FROM todos WHERE chat_id = ? ORDER BY is_done ASC, id ASC",
                (str(chat_id).strip(),),
            )
        else:
            cursor = await self.conn.execute(
                "SELECT * FROM todos WHERE chat_id = ? AND is_done = 0 ORDER BY id ASC",
                (str(chat_id).strip(),),
            )
        rows = await cursor.fetchall()
        return [self._row_to_todo(r) for r in rows]

    async def mark_todo_done(self, chat_id: str, todo_id: int) -> TodoItem | None:
        """Mark a todo as done and return it, or None if not found."""
        done_at = _utc_now_iso()
        chat_key = str(chat_id).strip()
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                UPDATE todos
                SET is_done = 1, done_at = COALESCE(done_at, ?)
                WHERE id = ? AND chat_id = ?
                """,
                (done_at, todo_id, chat_key),
            )
            await self.conn.commit()
            if cursor.rowcount == 0:
                return None
            row_cur = await self.conn.execute(
                "SELECT * FROM todos WHERE id = ? AND chat_id = ?", (todo_id, chat_key)
            )
            row = await row_cur.fetchone()
            return self._row_to_todo(row) if row is not None else None

    async def clear_done_todos(self, chat_id: str) -> int:
        """Delete completed todos for a chat and return the number removed."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "DELETE FROM todos WHERE chat_id = ? AND is_done = 1",
                (str(chat_id).strip(),),
            )
            await self.conn.commit()
            return cursor.rowcount

    async def add_feed(self, chat_id: str, url: str, label: str | None = None) -> NewsFeedRecord:
        """Subscribe a chat to an RSS/Atom feed URL."""
        clean_url = url.strip()
        clean_label = (label or "").strip() or _default_feed_label(clean_url)
        chat_key = str(chat_id).strip()
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO news_feeds (chat_id, url, label, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, url) DO UPDATE SET label = excluded.label
                """,
                (chat_key, clean_url, clean_label, _utc_now_iso()),
            )
            await self.conn.commit()
            cursor = await self.conn.execute(
                "SELECT * FROM news_feeds WHERE chat_id = ? AND url = ?",
                (chat_key, clean_url),
            )
            row = await cursor.fetchone()
            assert row is not None
            return self._row_to_feed(row)

    async def list_feeds(self, chat_id: str) -> list[NewsFeedRecord]:
        """List subscribed RSS/Atom feeds for a chat."""
        cursor = await self.conn.execute(
            "SELECT * FROM news_feeds WHERE chat_id = ? ORDER BY id ASC",
            (str(chat_id).strip(),),
        )
        rows = await cursor.fetchall()
        return [self._row_to_feed(r) for r in rows]

    async def remove_feed(self, chat_id: str, identifier: str | int) -> bool:
        """Remove a feed by numeric ID or exact URL. Returns True if deleted."""
        chat_key = str(chat_id).strip()
        ident_str = str(identifier).strip()
        async with self._write_lock:
            if ident_str.isdigit():
                cursor = await self.conn.execute(
                    "DELETE FROM news_feeds WHERE chat_id = ? AND id = ?",
                    (chat_key, int(ident_str)),
                )
            else:
                cursor = await self.conn.execute(
                    "DELETE FROM news_feeds WHERE chat_id = ? AND url = ?",
                    (chat_key, ident_str),
                )
            await self.conn.commit()
            return cursor.rowcount > 0

    async def record_digest_run(
        self,
        chat_id: str,
        sent_date: str,
        summary_length: int,
        status: str,
        *,
        update_last_sent_date: bool = True,
    ) -> DigestRunRecord:
        """Record a digest dispatch in `digest_runs` and optionally update `last_sent_date`."""
        chat_key = str(chat_id).strip()
        created_at = _utc_now_iso()
        async with self._write_lock:
            if update_last_sent_date:
                await self.conn.execute(
                    "UPDATE digest_settings SET last_sent_date = ? WHERE chat_id = ?",
                    (sent_date, chat_key),
                )
            cursor = await self.conn.execute(
                """
                INSERT INTO digest_runs (chat_id, sent_date, summary_length, status, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (chat_key, sent_date, summary_length, status, created_at),
            )
            run_id = cursor.lastrowid
            await self.conn.commit()
            assert run_id is not None
            row_cur = await self.conn.execute("SELECT * FROM digest_runs WHERE id = ?", (run_id,))
            row = await row_cur.fetchone()
            assert row is not None
            return self._row_to_run(row)

    async def list_digest_runs(self, chat_id: str, limit: int = 20) -> list[DigestRunRecord]:
        """List recent digest runs for a chat."""
        cursor = await self.conn.execute(
            "SELECT * FROM digest_runs WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (str(chat_id).strip(), limit),
        )
        rows = await cursor.fetchall()
        return [self._row_to_run(r) for r in rows]

    @staticmethod
    def _row_to_todo(row: aiosqlite.Row) -> TodoItem:
        return TodoItem(
            id=int(row["id"]),
            chat_id=str(row["chat_id"]),
            title=str(row["title"]),
            priority=str(row["priority"]),
            due_date=row["due_date"],
            is_done=bool(row["is_done"]),
            done_at=row["done_at"],
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_feed(row: aiosqlite.Row) -> NewsFeedRecord:
        return NewsFeedRecord(
            id=int(row["id"]),
            chat_id=str(row["chat_id"]),
            url=str(row["url"]),
            label=str(row["label"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_settings(row: aiosqlite.Row) -> DigestSettings:
        return DigestSettings(
            chat_id=str(row["chat_id"]),
            city=str(row["city"]),
            latitude=float(row["latitude"]),
            longitude=float(row["longitude"]),
            timezone=str(row["timezone"]),
            morning_time=str(row["morning_time"]),
            github_username=str(row["github_username"]),
            enabled=bool(row["enabled"]),
            last_sent_date=row["last_sent_date"],
        )

    @staticmethod
    def _row_to_run(row: aiosqlite.Row) -> DigestRunRecord:
        return DigestRunRecord(
            id=int(row["id"]),
            chat_id=str(row["chat_id"]),
            sent_date=str(row["sent_date"]),
            summary_length=int(row["summary_length"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
        )
