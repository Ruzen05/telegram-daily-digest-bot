"""Telegram bot command handlers and croniter-backed morning scheduler."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from telegram import Bot, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from daily_digest.config import AppConfig
from daily_digest.db import VALID_PRIORITIES, Database, DigestSettings
from daily_digest.security import UnsafeURLError, validate_public_url_async
from daily_digest.services.collectors import collect_todos, collect_weather, geocode_city
from daily_digest.services.digest import dispatch_digest_for_chat

logger = logging.getLogger(__name__)

_DUE_ARG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_ARG_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _get_deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Database, AppConfig]:
    db = context.application.bot_data.get("db")
    config = context.application.bot_data.get("config")
    if not isinstance(db, Database) or not isinstance(config, AppConfig):
        raise RuntimeError("Bot application is missing 'db' or 'config' in bot_data.")
    return db, config


def _chat_id_from_update(update: Update) -> str:
    if update.effective_chat is None:
        raise RuntimeError("Update has no effective_chat.")
    return str(update.effective_chat.id)


async def _reply_html(update: Update, text: str) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


def _parse_todo_add_args(args: list[str]) -> tuple[str, str, str | None]:
    """Parse `/todo add` arguments supporting `--high`, `!high`, `--due YYYY-MM-DD`, etc."""
    priority = "medium"
    due_date: str | None = None
    title_parts: list[str] = []

    i = 0
    while i < len(args):
        token = args[i]
        lower = token.lower()
        if lower in {"--high", "-h", "!high", "#high"}:
            priority = "high"
        elif lower in {"--medium", "-m", "!medium", "#medium", "--med"}:
            priority = "medium"
        elif lower in {"--low", "-l", "!low", "#low"}:
            priority = "low"
        elif lower in {"--priority", "-p"} and i + 1 < len(args):
            cand = args[i + 1].lower()
            if cand not in VALID_PRIORITIES:
                raise ValueError(f"Invalid priority {cand!r}; choose high, medium, or low.")
            priority = cand
            i += 1
        elif lower.startswith("priority="):
            cand = lower.split("=", 1)[1]
            if cand not in VALID_PRIORITIES:
                raise ValueError(f"Invalid priority {cand!r}; choose high, medium, or low.")
            priority = cand
        elif lower in {"--due", "-d"} and i + 1 < len(args):
            cand = args[i + 1]
            if not _DUE_ARG_RE.match(cand):
                raise ValueError("Due date must use YYYY-MM-DD format.")
            due_date = cand
            i += 1
        elif lower.startswith("due:"):
            cand = token.split(":", 1)[1]
            if not _DUE_ARG_RE.match(cand):
                raise ValueError("Due date must use YYYY-MM-DD format.")
            due_date = cand
        else:
            title_parts.append(token)
        i += 1

    title = " ".join(title_parts).strip()
    if not title:
        raise ValueError("Please provide a task title.")
    return title, priority, due_date


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/start` — initialize chat settings and present command help."""
    db, config = _get_deps(context)
    chat_id = _chat_id_from_update(update)
    settings = await db.ensure_settings(chat_id, config)
    msg = (
        f"👋 <b>Welcome to Daily Digest Bot!</b>\n\n"
        f"Your chat (<code>{_esc(chat_id)}</code>) is configured for "
        f"<b>{_esc(settings.morning_time)}</b> ({_esc(settings.timezone)}) "
        f"in <b>{_esc(settings.city)}</b>.\n\n"
        "<b>Available Commands:</b>\n"
        "• /digest — Generate and send your digest right now\n"
        "• /weather [city] — Live weather forecast\n"
        "• /todo add &lt;title&gt; [--high|--medium|--low] [--due YYYY-MM-DD]\n"
        "• /todo list | done &lt;id&gt; | clear\n"
        "• /feed add &lt;url&gt; [label] | list | remove &lt;id|url&gt;\n"
        "• /settings — View or update city, time, timezone, GitHub, pause/resume"
    )
    await _reply_html(update, msg)


async def digest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/digest` — build and send today's digest immediately."""
    db, config = _get_deps(context)
    chat_id = _chat_id_from_update(update)

    async def _send_via_bot(target_chat_id: str, chunks: list[str]) -> None:
        for chunk in chunks:
            await context.bot.send_message(
                chat_id=target_chat_id,
                text=chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

    await dispatch_digest_for_chat(
        db=db,
        config=config,
        chat_id=chat_id,
        force=True,
        mark_daily_sent=False,
        send_fn=_send_via_bot,
    )


async def weather_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/weather [city]` — fetch live Open-Meteo weather report."""
    db, config = _get_deps(context)
    chat_id = _chat_id_from_update(update)
    settings = await db.ensure_settings(chat_id, config)

    city_query = " ".join(context.args).strip() if context.args else ""
    if city_query:
        geo = await geocode_city(city_query, timeout=config.http_timeout_seconds)
        if geo is None:
            await _reply_html(update, f"⚠️ Could not find city <b>{_esc(city_query)}</b>.")
            return
        city_name = f"{geo.name}, {geo.country}" if geo.country else geo.name
        lat, lon = geo.latitude, geo.longitude
        tz = geo.timezone or settings.timezone
    else:
        city_name = settings.city
        lat, lon = settings.latitude, settings.longitude
        tz = settings.timezone

    report = await collect_weather(
        city=city_name,
        latitude=lat,
        longitude=lon,
        timezone=tz,
        timeout=config.http_timeout_seconds,
    )
    lines = [
        f"{report.emoji} <b>Weather — {_esc(report.city)}</b>",
        f"• <b>Now:</b> {report.temperature_c:.1f}°C "
        f"(feels like {report.apparent_temp_c:.1f}°C), {_esc(report.condition)}",
        f"• <b>Range:</b> {report.temp_min_c:.1f}°C - {report.temp_max_c:.1f}°C",
    ]
    if report.precipitation_prob is not None:
        lines.append(f"• <b>Precipitation chance:</b> {report.precipitation_prob}%")
    if report.wind_speed_kmh is not None:
        lines.append(f"• <b>Wind:</b> {report.wind_speed_kmh:.1f} km/h")
    await _reply_html(update, "\n".join(lines))


async def todo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/todo add|done|list|clear`."""
    db, config = _get_deps(context)
    chat_id = _chat_id_from_update(update)
    await db.ensure_settings(chat_id, config)

    args = list(context.args or [])
    subcmd = args[0].lower() if args else "list"
    rest = args[1:]

    if subcmd == "add":
        if not rest:
            await _reply_html(
                update,
                "Usage: <code>/todo add Buy coffee --high --due 2026-12-06</code>",
            )
            return
        try:
            title, priority, due_date = _parse_todo_add_args(rest)
            item = await db.add_todo(chat_id, title=title, priority=priority, due_date=due_date)
        except ValueError as exc:
            await _reply_html(update, f"⚠️ {_esc(str(exc))}")
            return
        due_part = f" (due {_esc(item.due_date)})" if item.due_date else ""
        await _reply_html(
            update,
            f"✅ Added task <b>#{item.id}</b> [{_esc(item.priority.upper())}]: "
            f"{_esc(item.title)}{due_part}",
        )
        return

    if subcmd == "done":
        if not rest or not rest[0].isdigit():
            await _reply_html(update, "Usage: <code>/todo done &lt;id&gt;</code>")
            return
        todo_id = int(rest[0])
        updated = await db.mark_todo_done(chat_id, todo_id)
        if updated is None:
            await _reply_html(update, f"⚠️ Task <b>#{todo_id}</b> was not found.")
            return
        await _reply_html(update, f"☑️ Completed <b>#{updated.id}</b>: {_esc(updated.title)}")
        return

    if subcmd == "clear":
        removed = await db.clear_done_todos(chat_id)
        await _reply_html(update, f"🧹 Cleared <b>{removed}</b> completed task(s).")
        return

    if subcmd == "list":
        todos = await collect_todos(db=db, chat_id=chat_id, markdown_path=config.todo_markdown_path)
        if not todos:
            await _reply_html(update, "✅ <b>Active Todos</b>\n• <i>No active tasks!</i>")
            return
        lines = ["✅ <b>Active Todos</b>"]
        for t in todos:
            tag = f"#{t.id}" if t.id is not None else "TODO.md"
            due = f", due {_esc(t.due_date)}" if t.due_date else ""
            lines.append(
                f"• <b>[{_esc(t.priority.upper())}]</b> {_esc(t.title)} <i>({tag}{due})</i>"
            )
        await _reply_html(update, "\n".join(lines))
        return

    await _reply_html(
        update,
        "⚠️ Unknown subcommand. Use <code>/todo add|list|done|clear</code>.",
    )


async def feed_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/feed add|list|remove`."""
    db, config = _get_deps(context)
    chat_id = _chat_id_from_update(update)
    await db.ensure_settings(chat_id, config)

    args = list(context.args or [])
    subcmd = args[0].lower() if args else "list"
    rest = args[1:]

    if subcmd == "add":
        if not rest:
            await _reply_html(update, "Usage: <code>/feed add &lt;url&gt; [label]</code>")
            return
        url = rest[0].strip()
        label = " ".join(rest[1:]).strip() or None
        try:
            safe_url = await validate_public_url_async(url, allow_private=config.allow_private_urls)
        except UnsafeURLError as exc:
            await _reply_html(update, f"🛡️ Feed rejected: {_esc(str(exc))}")
            return
        record = await db.add_feed(chat_id, safe_url, label=label)
        await _reply_html(
            update,
            f"📰 Subscribed <b>#{record.id}</b> ({_esc(record.label)}): "
            f"<code>{_esc(record.url)}</code>",
        )
        return

    if subcmd == "remove":
        if not rest:
            await _reply_html(update, "Usage: <code>/feed remove &lt;id|url&gt;</code>")
            return
        deleted = await db.remove_feed(chat_id, rest[0])
        if not deleted:
            await _reply_html(update, f"⚠️ No feed matching <code>{_esc(rest[0])}</code>.")
            return
        await _reply_html(update, f"🗑️ Removed feed <code>{_esc(rest[0])}</code>.")
        return

    if subcmd == "list":
        feeds = await db.list_feeds(chat_id)
        if not feeds:
            await _reply_html(
                update,
                "📰 <b>Subscribed Feeds</b>\n• <i>None configured. Use /feed add &lt;url&gt;.</i>",
            )
            return
        lines = ["📰 <b>Subscribed Feeds</b>"]
        for f in feeds:
            lines.append(f"• <b>#{f.id}</b> {_esc(f.label)} — <code>{_esc(f.url)}</code>")
        await _reply_html(update, "\n".join(lines))
        return

    await _reply_html(update, "⚠️ Unknown subcommand. Use <code>/feed add|list|remove</code>.")


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/settings` view and updates."""
    db, config = _get_deps(context)
    chat_id = _chat_id_from_update(update)
    settings = await db.ensure_settings(chat_id, config)
    args = list(context.args or [])

    if not args:
        status = "Enabled ✅" if settings.enabled else "Paused ⏸️"
        gh = f"@{settings.github_username}" if settings.github_username else "Not set"
        last_sent = settings.last_sent_date or "Never"
        await _reply_html(
            update,
            "⚙️ <b>Digest Settings</b>\n"
            f"• <b>Status:</b> {status}\n"
            f"• <b>Morning Time:</b> <code>{_esc(settings.morning_time)}</code>\n"
            f"• <b>Timezone:</b> <code>{_esc(settings.timezone)}</code>\n"
            f"• <b>City:</b> {_esc(settings.city)} "
            f"(<code>{settings.latitude:.4f}, {settings.longitude:.4f}</code>)\n"
            f"• <b>GitHub:</b> {_esc(gh)}\n"
            f"• <b>Last Scheduled Send:</b> <code>{_esc(last_sent)}</code>\n\n"
            "<i>Update with:</i>\n"
            "<code>/settings time HH:MM</code>\n"
            "<code>/settings tz Asia/Kolkata</code>\n"
            "<code>/settings city London</code>\n"
            "<code>/settings github username</code>\n"
            "<code>/settings pause</code> | <code>/settings resume</code>",
        )
        return

    key = args[0].lower()
    rest = args[1:]

    if key == "time" and rest:
        match = _TIME_ARG_RE.match(rest[0])
        if not match:
            await _reply_html(update, "⚠️ Time must be 24-hour <code>HH:MM</code> (e.g. 07:30).")
            return
        hh, mm = int(match.group(1)), int(match.group(2))
        formatted = f"{hh:02d}:{mm:02d}"
        await db.update_settings(chat_id, morning_time=formatted)
        await _reply_html(update, f"⏰ Morning digest time set to <b>{formatted}</b>.")
        return

    if key == "tz" and rest:
        tz_name = rest[0].strip()
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            await _reply_html(update, f"⚠️ Unknown IANA timezone: <code>{_esc(tz_name)}</code>.")
            return
        await db.update_settings(chat_id, timezone=tz_name)
        await _reply_html(update, f"🌍 Timezone set to <b>{_esc(tz_name)}</b>.")
        return

    if key == "city" and rest:
        if len(rest) >= 3:
            try:
                lat = float(rest[-2])
                lon = float(rest[-1])
                city_name = " ".join(rest[:-2]).strip()
                if not city_name or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
                    raise ValueError
            except ValueError:
                await _reply_html(
                    update, "Usage: <code>/settings city &lt;name&gt; [lat lon]</code>"
                )
                return
            await db.update_settings(chat_id, city=city_name, latitude=lat, longitude=lon)
            await _reply_html(
                update,
                f"📍 Location set to <b>{_esc(city_name)}</b> ({lat:.4f}, {lon:.4f}).",
            )
            return

        query = " ".join(rest).strip()
        geo = await geocode_city(query, timeout=config.http_timeout_seconds)
        if geo is None:
            await _reply_html(update, f"⚠️ Could not find city <b>{_esc(query)}</b>.")
            return
        city_name = f"{geo.name}, {geo.country}" if geo.country else geo.name
        await db.update_settings(
            chat_id, city=city_name, latitude=geo.latitude, longitude=geo.longitude
        )
        await _reply_html(
            update,
            f"📍 Location set to <b>{_esc(city_name)}</b> "
            f"({geo.latitude:.4f}, {geo.longitude:.4f}).",
        )
        return

    if key == "github" and rest:
        gh_user = "" if rest[0].lower() in {"none", "clear", "-"} else rest[0].strip()
        await db.update_settings(chat_id, github_username=gh_user)
        label = f"@{gh_user}" if gh_user else "cleared"
        await _reply_html(update, f"🐙 GitHub username {label}.")
        return

    if key == "pause":
        await db.update_settings(chat_id, enabled=False)
        await _reply_html(update, "⏸️ Scheduled daily digests paused.")
        return

    if key == "resume":
        await db.update_settings(chat_id, enabled=True)
        await _reply_html(update, "▶️ Scheduled daily digests resumed.")
        return

    await _reply_html(update, "⚠️ Invalid /settings command. Send /settings for usage.")


def is_morning_digest_due(settings: DigestSettings, now_utc: datetime | None = None) -> bool:
    """Return True if the chat's daily cron time has passed today and hasn't sent yet."""
    if not settings.enabled:
        return False

    match = _TIME_ARG_RE.match(settings.morning_time.strip())
    if not match:
        return False
    hour, minute = int(match.group(1)), int(match.group(2))

    tz = ZoneInfo(settings.timezone)
    ref_utc = now_utc if now_utc is not None else datetime.now(UTC)
    local_now = ref_utc.astimezone(tz)
    today_iso = local_now.date().isoformat()
    if settings.last_sent_date == today_iso:
        return False

    cron_expr = f"{minute} {hour} * * *"
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    scheduled_today = croniter(cron_expr, day_start - timedelta(seconds=1)).get_next(datetime)
    return local_now >= scheduled_today


async def run_scheduler_iteration(
    *,
    db: Database,
    config: AppConfig,
    bot: Bot,
    now_utc: datetime | None = None,
) -> int:
    """Evaluate all enabled chats and dispatch due morning digests. Returns sent count."""
    enabled_chats = await db.list_enabled_settings()
    sent_count = 0

    async def _send_via_bot(target_chat_id: str, chunks: list[str]) -> None:
        for chunk in chunks:
            await bot.send_message(
                chat_id=target_chat_id,
                text=chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

    for settings in enabled_chats:
        if not is_morning_digest_due(settings, now_utc=now_utc):
            continue
        try:
            result = await dispatch_digest_for_chat(
                db=db,
                config=config,
                chat_id=settings.chat_id,
                force=False,
                mark_daily_sent=True,
                now=now_utc,
                send_fn=_send_via_bot,
            )
            if result.sent:
                sent_count += 1
        except Exception:
            logger.exception("Failed scheduled digest for chat_id=%s", settings.chat_id)
    return sent_count


async def _scheduler_loop(app: Application, poll_interval_seconds: float = 30.0) -> None:
    db: Database = app.bot_data["db"]
    config: AppConfig = app.bot_data["config"]
    while True:
        try:
            await run_scheduler_iteration(db=db, config=config, bot=app.bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in morning digest scheduler loop")
        await asyncio.sleep(poll_interval_seconds)


def build_application(
    config: AppConfig,
    db: Database,
    *,
    enable_scheduler: bool = True,
    poll_interval_seconds: float = 30.0,
    manage_db_lifecycle: bool = False,
) -> Application:
    """Build and configure the `python-telegram-bot` `Application`."""
    token = config.require_telegram_token()

    async def _post_init(application: Application) -> None:
        if manage_db_lifecycle:
            await db.initialize()
        if config.telegram_chat_id:
            await db.ensure_settings(config.telegram_chat_id, config)
        if enable_scheduler:
            task = asyncio.create_task(
                _scheduler_loop(application, poll_interval_seconds=poll_interval_seconds),
                name="daily-digest-scheduler",
            )
            application.bot_data["scheduler_task"] = task

    async def _post_shutdown(application: Application) -> None:
        task = application.bot_data.pop("scheduler_task", None)
        if isinstance(task, asyncio.Task):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if manage_db_lifecycle:
            await db.close()

    application = (
        Application.builder()
        .token(token)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    application.bot_data["db"] = db
    application.bot_data["config"] = config

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("digest", digest_command))
    application.add_handler(CommandHandler("weather", weather_command))
    application.add_handler(CommandHandler("todo", todo_command))
    application.add_handler(CommandHandler("feed", feed_command))
    application.add_handler(CommandHandler("settings", settings_command))

    return application
