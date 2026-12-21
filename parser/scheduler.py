# Встроенный планировщик парсера для python-telegram-bot JobQueue.
import asyncio
import logging
import os
from datetime import datetime, time as dt_time
from typing import Iterable
from zoneinfo import ZoneInfo

from telegram.ext import Application, ContextTypes

from .cli import append_venues, collect_for_preview, format_preview

logger = logging.getLogger(__name__)
MSK = ZoneInfo("Europe/Moscow")


def _env_int(name: str, default: int | None) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Некорректное значение %s=%r, использую %s", name, raw, default)
        return default
    return value if value > 0 else None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


async def _scheduled_parse(context: ContextTypes.DEFAULT_TYPE) -> None:
    admin_ids = list(context.job.data.get("admin_ids", ())) if context.job else []
    sources = os.getenv("PARSER_SOURCES", "all")
    limit = _env_int("PARSER_LIMIT", 50)
    since_days = _env_int("PARSER_SINCE_DAYS", None)
    dry_run = _env_bool("PARSER_DRY_RUN", True)

    try:
        venues, stats = await asyncio.to_thread(
            collect_for_preview,
            source=sources,
            limit=limit,
            since_days=since_days,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Плановый парсер: ошибка: %s", exc)
        for admin_id in admin_ids:
            try:
                await context.bot.send_message(
                    chat_id=admin_id, text=f"⚠️ Плановый парсер: ошибка: {exc}"
                )
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось отправить ошибку админу %s", admin_id)
        return

    bot_data = getattr(context, "bot_data", None)
    if bot_data is None:
        bot_data = context.application.bot_data
    if dry_run and venues:
        bot_data["parser_last_preview"] = {
            "venues": venues,
            "stats": stats,
            "created_at": datetime.now(MSK).isoformat(timespec="seconds"),
        }

    if not dry_run and venues:
        try:
            added = await asyncio.to_thread(append_venues, venues)
            logger.info("Плановый парсер: записано строк %s", added)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Плановый парсер: ошибка записи: %s", exc)
            for admin_id in admin_ids:
                try:
                    await context.bot.send_message(
                        chat_id=admin_id, text=f"⚠️ Парсер: ошибка записи: {exc}"
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("Не удалось отправить ошибку админу %s", admin_id)
            return

    title = "⏰ Ночной парсер (dry-run)" if dry_run else "⏰ Ночной парсер (запись выполнена)"
    chunks = format_preview(venues, stats, title=title)
    if dry_run and venues:
        chunks.append("Чтобы записать эту партию: /parse_apply")

    for admin_id in admin_ids:
        try:
            for chunk in chunks:
                await context.bot.send_message(chat_id=admin_id, text=chunk)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось отправить превью админу %s", admin_id)


def setup_scheduler(app: Application, admin_ids: Iterable[int]) -> None:
    if os.getenv("PARSER_ENABLED", "0").strip() != "1":
        logger.info("Планировщик парсера выключен (PARSER_ENABLED != 1)")
        return
    if app.job_queue is None:
        logger.error(
            "JobQueue недоступен: установи python-telegram-bot[job-queue]"
        )
        return
    ids = tuple(admin_ids)
    app.job_queue.run_daily(
        _scheduled_parse,
        time=dt_time(hour=4, minute=0, tzinfo=MSK),
        name="parser_daily",
        data={"admin_ids": ids},
        job_kwargs={"coalesce": True, "misfire_grace_time": 3600},
    )
    logger.info("Планировщик парсера: ежедневно в 04:00 МСК")
