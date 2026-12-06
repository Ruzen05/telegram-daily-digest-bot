"""Typer + Rich CLI for previewing, dispatching, managing todos, and running the bot."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from daily_digest.bot import build_application
from daily_digest.config import AppConfig, load_config
from daily_digest.db import VALID_PRIORITIES, Database
from daily_digest.services.collectors import collect_todos
from daily_digest.services.digest import (
    collect_digest_bundle,
    dispatch_digest_for_chat,
    format_digest_html,
)

app = typer.Typer(
    name="daily-digest",
    help="Telegram Daily Digest Bot — morning weather, RSS/Atom news, GitHub & todos.",
    no_args_is_help=True,
)
todo_app = typer.Typer(help="Manage todos stored in SQLite and preview TODO.md tasks.")
app.add_typer(todo_app, name="todo")

console = Console()
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _resolve_chat_id(config: AppConfig, chat_id: str | None) -> str:
    if chat_id and chat_id.strip():
        return chat_id.strip()
    if config.telegram_chat_id:
        return config.telegram_chat_id
    return "local"


def _html_to_terminal_text(raw_html: str) -> str:
    """Convert Telegram HTML formatting into clean plain text for terminal preview."""
    text = re.sub(r'<a\s+href="([^"]+)">([^<]+)</a>', r"\2 (\1)", raw_html)
    text = _HTML_TAG_RE.sub("", text)
    return html.unescape(text)


@app.command("preview")
def preview_command(
    chat_id: str | None = typer.Option(None, "--chat-id", help="Target chat ID in SQLite."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Collect live morning data and preview today's digest in the terminal."""
    config = load_config(env_file=env_file)
    resolved_chat = _resolve_chat_id(config, chat_id)

    async def _run() -> tuple[str, str]:
        async with Database(config.database_path) as db:
            settings = await db.ensure_settings(resolved_chat, config)
            bundle = await collect_digest_bundle(db=db, config=config, settings=settings)
            return bundle.date_label, format_digest_html(bundle)

    date_label, digest_html = asyncio.run(_run())
    terminal_body = _html_to_terminal_text(digest_html)
    console.print(
        Panel(
            terminal_body,
            title=f"Daily Digest Preview — {date_label}",
            subtitle=f"chat_id={resolved_chat}",
            border_style="cyan",
        )
    )


@app.command("send-now")
def send_now_command(
    chat_id: str | None = typer.Option(None, "--chat-id", help="Override TELEGRAM_CHAT_ID."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
    idempotent: bool = typer.Option(
        False,
        "--idempotent",
        help="Skip if today's scheduled digest was already sent.",
    ),
    mark_sent: bool = typer.Option(
        True,
        "--mark-sent/--no-mark-sent",
        help="Update last_sent_date for today after sending.",
    ),
) -> None:
    """Build and send today's digest once via the Telegram Bot HTTP API."""
    config = load_config(env_file=env_file)
    try:
        config.require_telegram_token()
        target_chat = (
            chat_id.strip() if chat_id and chat_id.strip() else config.require_telegram_chat_id()
        )
    except ValueError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    async def _run():
        async with Database(config.database_path) as db:
            return await dispatch_digest_for_chat(
                db=db,
                config=config,
                chat_id=target_chat,
                force=not idempotent,
                mark_daily_sent=mark_sent,
            )

    result = asyncio.run(_run())
    if not result.sent:
        console.print(
            f"[yellow]Skipped:[/yellow] Digest for {result.sent_date} already sent "
            f"({result.skipped_reason})."
        )
        return
    console.print(
        f"[green]Sent![/green] Dispatched {len(result.chunks)} message(s) "
        f"({result.total_length} chars) to chat {target_chat} for {result.sent_date}."
    )


@app.command("run-bot")
def run_bot_command(
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
    poll_interval: float = typer.Option(
        30.0, "--poll-interval", min=5.0, help="Scheduler check interval in seconds."
    ),
    log_level: str = typer.Option("INFO", "--log-level", help="Logging level."),
) -> None:
    """Start the Telegram bot long-polling server and morning cron scheduler."""
    logging.basicConfig(
        level=getattr(logging, log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    config = load_config(env_file=env_file)
    try:
        config.require_telegram_token()
    except ValueError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    db = Database(config.database_path)
    application = build_application(
        config,
        db,
        enable_scheduler=True,
        poll_interval_seconds=poll_interval,
        manage_db_lifecycle=True,
    )
    console.print(
        f"[bold green]Starting Daily Digest Bot[/bold green] "
        f"(morning={config.morning_time} {config.timezone}, db={config.database_path})"
    )
    application.run_polling(drop_pending_updates=False)


@todo_app.command("add")
def todo_add_command(
    title: str = typer.Argument(..., help="Task title."),
    priority: str = typer.Option("medium", "--priority", "-p", help="high, medium, or low."),
    due: str | None = typer.Option(None, "--due", "-d", help="Optional due date YYYY-MM-DD."),
    chat_id: str | None = typer.Option(None, "--chat-id", help="Target chat ID."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Add a new todo item to SQLite."""
    if priority.lower() not in VALID_PRIORITIES:
        console.print(f"[red]Invalid priority:[/red] {priority}. Use high, medium, or low.")
        raise typer.Exit(code=1)

    config = load_config(env_file=env_file)
    resolved_chat = _resolve_chat_id(config, chat_id)

    async def _run():
        async with Database(config.database_path) as db:
            await db.ensure_settings(resolved_chat, config)
            return await db.add_todo(resolved_chat, title=title, priority=priority, due_date=due)

    item = asyncio.run(_run())
    console.print(
        f"[green]Added #{item.id}[/green] [{item.priority.upper()}] {item.title}"
        + (f" (due {item.due_date})" if item.due_date else "")
    )


@todo_app.command("list")
def todo_list_command(
    all_items: bool = typer.Option(False, "--all", help="Include completed SQLite tasks."),
    chat_id: str | None = typer.Option(None, "--chat-id", help="Target chat ID."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """List prioritized tasks from SQLite and optional TODO.md."""
    config = load_config(env_file=env_file)
    resolved_chat = _resolve_chat_id(config, chat_id)

    async def _run():
        async with Database(config.database_path) as db:
            await db.ensure_settings(resolved_chat, config)
            if all_items:
                return await db.list_todos(resolved_chat, include_done=True), True
            return await collect_todos(
                db=db, chat_id=resolved_chat, markdown_path=config.todo_markdown_path
            ), False

    items, raw_mode = asyncio.run(_run())
    table = Table(title=f"Todos ({resolved_chat})")
    table.add_column("ID / Source", style="cyan")
    table.add_column("Priority", style="magenta")
    table.add_column("Title", style="white")
    table.add_column("Due", style="yellow")
    if raw_mode:
        table.add_column("Status", style="green")

    for item in items:
        if raw_mode:
            table.add_row(
                f"#{item.id}",
                item.priority.upper(),
                item.title,
                item.due_date or "-",
                "Done" if item.is_done else "Open",
            )
        else:
            ref = f"#{item.id}" if item.id is not None else "TODO.md"
            table.add_row(ref, item.priority.upper(), item.title, item.due_date or "-")

    console.print(table)


@todo_app.command("done")
def todo_done_command(
    todo_id: int = typer.Argument(..., help="Numeric ID of the SQLite todo."),
    chat_id: str | None = typer.Option(None, "--chat-id", help="Target chat ID."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Mark a SQLite todo as done."""
    config = load_config(env_file=env_file)
    resolved_chat = _resolve_chat_id(config, chat_id)

    async def _run():
        async with Database(config.database_path) as db:
            return await db.mark_todo_done(resolved_chat, todo_id)

    updated = asyncio.run(_run())
    if updated is None:
        console.print(f"[red]Todo #{todo_id} not found for chat {resolved_chat}.[/red]")
        raise typer.Exit(code=1)
    console.print(f"[green]Completed #{updated.id}:[/green] {updated.title}")


@todo_app.command("clear")
def todo_clear_command(
    chat_id: str | None = typer.Option(None, "--chat-id", help="Target chat ID."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Remove all completed todos for the target chat."""
    config = load_config(env_file=env_file)
    resolved_chat = _resolve_chat_id(config, chat_id)

    async def _run() -> int:
        async with Database(config.database_path) as db:
            return await db.clear_done_todos(resolved_chat)

    removed = asyncio.run(_run())
    console.print(f"[green]Cleared {removed} completed task(s).[/green]")
