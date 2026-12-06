"""Todo collector aggregating SQLite todos and optional local TODO.md checkboxes."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from daily_digest.db import Database

PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}

CHECKBOX_LINE_RE = re.compile(r"^\s*[-*]\s+\[\s\]\s+(?P<body>.+)$")
PRIORITY_TAG_RE = re.compile(
    r"(?:^|\s)(?:\[(high|medium|low)\]|#(high|medium|low)|\((high|medium|low)\))(?=\s|$)",
    re.IGNORECASE,
)
DUE_TAG_RE = re.compile(r"(?:^|\s)(?:due:|@due\()(\d{4}-\d{2}-\d{2})\)?(?=\s|$)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class UnifiedTodo:
    """Normalized active task from SQLite or TODO.md."""

    source: str
    id: int | None
    title: str
    priority: str
    due_date: str | None = None


def parse_markdown_todos(markdown_text: str) -> list[UnifiedTodo]:
    """Parse unchecked Markdown checkboxes (`- [ ] ...`) into `UnifiedTodo` entries."""
    tasks: list[UnifiedTodo] = []
    for raw_line in markdown_text.splitlines():
        match = CHECKBOX_LINE_RE.match(raw_line)
        if not match:
            continue
        body = match.group("body").strip()
        if not body:
            continue

        priority = "medium"
        prio_match = PRIORITY_TAG_RE.search(body)
        if prio_match:
            found = next((g for g in prio_match.groups() if g), "medium")
            priority = found.lower()
            body = PRIORITY_TAG_RE.sub(" ", body).strip()

        due_date: str | None = None
        due_match = DUE_TAG_RE.search(body)
        if due_match:
            due_date = due_match.group(1)
            body = DUE_TAG_RE.sub(" ", body).strip()

        clean_title = " ".join(body.split())
        if clean_title:
            tasks.append(
                UnifiedTodo(
                    source="markdown",
                    id=None,
                    title=clean_title,
                    priority=priority,
                    due_date=due_date,
                )
            )
    return tasks


def sort_todos(items: list[UnifiedTodo]) -> list[UnifiedTodo]:
    """Sort tasks by priority (high -> medium -> low), then due date, then title."""
    return sorted(
        items,
        key=lambda item: (
            PRIORITY_RANK.get(item.priority, 1),
            0 if item.due_date else 1,
            item.due_date or "9999-12-31",
            item.source,
            item.id or 0,
            item.title.casefold(),
        ),
    )


async def collect_todos(
    *,
    db: Database,
    chat_id: str,
    markdown_path: Path | None = None,
) -> list[UnifiedTodo]:
    """Aggregate active SQLite todos and optional `TODO.md` tasks, sorted by priority & due date."""
    db_items = await db.list_todos(chat_id, include_done=False)
    unified: list[UnifiedTodo] = [
        UnifiedTodo(
            source="db",
            id=item.id,
            title=item.title,
            priority=item.priority,
            due_date=item.due_date,
        )
        for item in db_items
    ]

    if markdown_path is not None and markdown_path.exists() and markdown_path.is_file():
        content = await asyncio.to_thread(markdown_path.read_text, encoding="utf-8")
        unified.extend(parse_markdown_todos(content))

    return sort_todos(unified)
