import os
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)
from auth import get_gspread_client
from parser.cli import collect_for_preview, format_preview, append_venues
from parser.filters import (
    classify_region,
    REGION_MOSCOW,
    REGION_NEW_MOSCOW,
    REGION_MO,
    REGION_UNKNOWN,
)
from parser.scheduler import setup_scheduler

# ==================== ДОСТУП ====================
ALLOWED_USERS = {
    698287290,
    8050404253,
}

def admin_only(func):
    """Декоратор: только для разрешённых пользователей"""
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        if user_id not in ALLOWED_USERS:
            await update.message.reply_text("⛔ Доступ запрещён")
            return
        return await func(update, context)
    return wrapper

# ==================== КОНСТАНТЫ ====================
MANAGERS = ["Дима б", "Лера", "Алина", "Дима ч", "Антон", "Артур", "Александр"]
CATEGORIES = ["Ресторан", "Бар", "Клуб", "Лаундж", "Кибер-лаундж", "Покерный клуб", "Бильярд", "Кафе"]

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
if not TELEGRAM_TOKEN:
    raise RuntimeError("TELEGRAM_TOKEN не задан")

SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "11nvKladxDSIc1zqJtOQ0_M-KD_su-bR2a1bBQfsN894")
MAP_URL = "https://immmka.github.io/khm/"
# Чекпоинт ночного backfill, который пишет parser/cli.py
STATE_PATH = Path(__file__).resolve().parent / "parser" / "state.json"
MSK_TZ = timezone(timedelta(hours=3))

# ==================== ЛОГИ ====================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ==================== GOOGLE SHEETS ====================
def get_spreadsheet():
    client = get_gspread_client()
    return client.open_by_key(SPREADSHEET_ID)

# ==================== КОМАНДЫ ====================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Публичная команда"""
    user_id = update.effective_user.id
    if user_id in ALLOWED_USERS:
        keyboard = [
            [KeyboardButton("➕ Добавить"), KeyboardButton("🔍 Найти")],
            [KeyboardButton("🗺 Карта"), KeyboardButton("❓ Помощь")]
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True)
        await update.message.reply_text(
            f"Привет! Твой ID: {user_id}\n\nДоступ разрешён.",
            reply_markup=reply_markup
        )
    else:
        await update.message.reply_text(
            f"⛔ Доступ запрещён\n\nТвой ID: {user_id}\nОбратись к администратору."
        )

@admin_only
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Команды:\n"
        "/add — добавить заведение\n"
        "/search <название> — найти\n"
        "/status <название> <статус> — изменить статус\n"
        "/delete <название> — удалить\n"
        "/stats — сводка по базе\n"
        "/progress — чекпоинт ночного backfill\n"
        "/map — ссылка на карту\n"
        "/parse — сухой прогон парсера (превью)\n"
        "/parse_apply — записать последнюю превью-партию"
    )

@admin_only
async def map_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"🗺 Карта: {MAP_URL}")

@admin_only
async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Отправь данные в формате:\n"
        "Название | Адрес | Категория | Статус\n\n"
        "Пример:\n"
        "Orange Bar | Петровка 23 | Бар | potential"
    )

@admin_only
async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Использование: /search название")
        return
    
    query = " ".join(context.args).lower()
    try:
        spreadsheet = get_spreadsheet()
        found = []
        for ws in spreadsheet.worksheets():
            records = ws.get_all_records()
            for r in records:
                name = str(r.get("Название заведения", "")).lower()
                if query in name:
                    found.append(f"• {r.get('Название заведения')} — {r.get('Адрес', '—')} [{r.get('Status', '—')}]")
        
        if found:
            await update.message.reply_text(f"Найдено ({len(found)}):\n" + "\n".join(found[:10]))
        else:
            await update.message.reply_text("Не найдено")
    except Exception as e:
        logger.error(f"Search error: {e}")
        await update.message.reply_text(f"Ошибка: {e}")

@admin_only
async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text("Использование: /status название статус")
        return
    
    name = " ".join(context.args[:-1])
    new_status = context.args[-1]
    
    try:
        spreadsheet = get_spreadsheet()
        for ws in spreadsheet.worksheets():
            records = ws.get_all_records()
            headers = ws.row_values(1)
            name_col = next((i for i, h in enumerate(headers) if "название" in h.lower()), None)
            status_col = next((i for i, h in enumerate(headers) if h.lower() == "status"), None)
            
            if name_col is None or status_col is None:
                continue
            
            for i, r in enumerate(records):
                if str(r.get("Название заведения", "")).lower() == name.lower():
                    ws.update_cell(i + 2, status_col + 1, new_status)
                    await update.message.reply_text(f"✅ {name}: статус → {new_status}")
                    return
        
        await update.message.reply_text("Не найдено")
    except Exception as e:
        logger.error(f"Status error: {e}")
        await update.message.reply_text(f"Ошибка: {e}")

@admin_only
async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Использование: /delete название")
        return
    
    name = " ".join(context.args)
    
    try:
        spreadsheet = get_spreadsheet()
        for ws in spreadsheet.worksheets():
            records = ws.get_all_records()
            for i, r in enumerate(records):
                if str(r.get("Название заведения", "")).lower() == name.lower():
                    ws.delete_rows(i + 2)
                    await update.message.reply_text(f"🗑 Удалено: {name}")
                    return
        
        await update.message.reply_text("Не найдено")
    except Exception as e:
        logger.error(f"Delete error: {e}")
        await update.message.reply_text(f"Ошибка: {e}")

@admin_only
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сводка по базе: статусы, категории и менеджеры."""
    try:
        spreadsheet = get_spreadsheet()
        records = []
        for ws in spreadsheet.worksheets():
            records.extend(ws.get_all_records())

        total = len(records)
        if not total:
            await update.message.reply_text("📊 База заведений (всего 0)\n\nНет данных")
            return

        def format_group(title: str, field: str) -> str:
            counts = {}
            for r in records:
                value = str(r.get(field, "")).strip() or "Не указан"
                counts[value] = counts.get(value, 0) + 1
            logger.info(f"Stats {field}: уникальных значений — {len(counts)}")
            items = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
            rows = [f"• {value}: {count}" for value, count in items[:10]]
            rest = items[10:]
            if rest:
                rest_total = sum(count for _, count in rest)
                rows.append(f"• Прочие ({len(rest)}): {rest_total}")
            return f"{title}:\n" + "\n".join(rows)

        def first_value(record: dict, *keys: str) -> str:
            """Первое непустое значение по возможным заголовкам столбца."""
            for key in keys:
                value = record.get(key)
                if value not in (None, ""):
                    return str(value)
            return ""

        def region_block() -> str:
            counts = {REGION_MOSCOW: 0, REGION_NEW_MOSCOW: 0, REGION_MO: 0, REGION_UNKNOWN: 0}
            for r in records:
                region = classify_region(
                    first_value(r, "Адрес", " address", "address"),
                    source=first_value(r, "notes", "Notes"),
                    lat=r.get("lat"),
                    lng=r.get("lng"),
                )
                counts[region] = counts.get(region, 0) + 1
            rows = [f"• {name}: {count}" for name, count in counts.items()]
            return "По региону:\n" + "\n".join(rows)

        blocks = [
            f"📊 База заведений (всего {total})",
            format_group("По статусу", "Status"),
            format_group("По категории", "Категория"),
            region_block(),
            format_group("По менеджеру", "Менеджер"),
        ]
        text = "\n\n".join(blocks)

        if len(text) <= 3900:
            await update.message.reply_text(text)
            return

        # Разбиваем по блокам, слишком длинный блок — по строкам
        parts = []
        current = ""
        for block in blocks:
            if len(block) > 3900:
                if current:
                    parts.append(current)
                    current = ""
                for line in block.split("\n"):
                    candidate = f"{current}\n{line}" if current else line
                    if len(candidate) > 3900 and current:
                        parts.append(current)
                        current = line
                    else:
                        current = candidate
                continue
            candidate = f"{current}\n\n{block}" if current else block
            if len(candidate) > 3900 and current:
                parts.append(current)
                current = block
            else:
                current = candidate
        if current:
            parts.append(current)

        for part in parts:
            await update.message.reply_text(part)
    except Exception as e:
        logger.error(f"Stats error: {e}")
        await update.message.reply_text(f"Ошибка: {e}")

def _format_checkpoint_time(value: str) -> str:
    """ISO-время из state.json → «дд.мм.гггг чч:мм МСК»."""
    if not value:
        return "—"
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(MSK_TZ).strftime("%d.%m.%Y %H:%M МСК")


def _checkpoint_position(name: str, entry: dict) -> str:
    """Строка позиции источника: страница restoclub или канал/last_id Telegram."""
    parts = []
    if entry.get("last_page") is not None:
        parts.append(f"страница {entry['last_page']}")
    if entry.get("next_page") is not None:
        parts.append(f"далее {entry['next_page']}")
    if entry.get("channel"):
        parts.append(f"канал @{entry['channel']}")
    if entry.get("last_id"):
        parts.append(f"last_id {entry['last_id']}")
    if entry.get("next_channel_index") is not None:
        parts.append(f"канал №{int(entry['next_channel_index']) + 1}")
    if entry.get("done"):
        parts.append("завершён")
    return f"• {name}: " + (", ".join(parts) if parts else "—")


@admin_only
async def progress_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает чекпоинт backfill из parser/state.json."""
    if not STATE_PATH.exists():
        await update.message.reply_text("📍 Чекпоинта нет — backfill ещё не запускался")
        return
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error(f"Progress read error: {exc}")
        await update.message.reply_text(f"⚠️ Не удалось прочитать чекпоинт: {exc}")
        return

    stats = state.get("stats") or {}
    dry_run = bool(state.get("dry_run"))
    source = state.get("requested_source") or state.get("source") or "—"
    written = stats.get("written")
    if written is None:
        # Отдельного счётчика записи в старых чекпоинтах нет: в live-режиме
        # записано примерно столько же, сколько прошло фильтры.
        written = 0 if dry_run else stats.get("accepted", 0)
    lines = [
        "📍 Backfill",
        f"Источник: {source}",
        f"Режим: {'dry-run (без записи)' if dry_run else 'запись в таблицу'}",
        f"Просмотрено: {stats.get('scanned', 0)}",
        f"Прошло фильтры: {stats.get('accepted', 0)}",
        f"Записано: {written}",
        f"Дублей: {stats.get('duplicates', 0)}",
        f"Отфильтровано: {stats.get('filtered', 0)}",
    ]
    categories = stats.get("categories") or {}
    if categories:
        top = sorted(categories.items(), key=lambda x: (-x[1], x[0]))
        lines.append("Категории: " + ", ".join(f"{k}: {v}" for k, v in top))
    reasons = stats.get("reasons") or {}
    if reasons:
        top = sorted(reasons.items(), key=lambda x: (-x[1], x[0]))
        lines.append("Причины фильтра: " + ", ".join(f"{k}: {v}" for k, v in top))
    sources = state.get("sources") or {}
    checkpoints = [
        _checkpoint_position(name, entry)
        for name, entry in sorted(sources.items())
        if isinstance(entry, dict)
    ]
    if checkpoints:
        lines.append("Чекпоинты:")
        lines.extend(checkpoints)
    lines.append(f"Обновлено: {_format_checkpoint_time(state.get('updated_at', ''))}")
    await update.message.reply_text("\n".join(lines))

# ==================== ПАРСЕР ====================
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

@admin_only
async def parse_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сухой прогон парсера и превью в чат."""
    if context.bot_data.get("parser_running"):
        await update.message.reply_text("⏳ Парсер уже выполняется, подожди")
        return
    context.bot_data["parser_running"] = True
    msg = await update.message.reply_text("⏳ Парсер запущен (dry-run)...")
    try:
        sources = os.getenv("PARSER_SOURCES", "all")
        limit = _env_int("PARSER_LIMIT", 50)
        since_days = _env_int("PARSER_SINCE_DAYS", None)
        venues, stats = await asyncio.to_thread(
            collect_for_preview,
            source=sources,
            limit=limit,
            since_days=since_days,
        )
        context.bot_data["parser_last_preview"] = {
            "venues": venues,
            "stats": stats,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        chunks = format_preview(
            venues, stats, title="🧪 Парсер (dry-run, без записи)"
        )
        if venues:
            chunks.append("Чтобы записать эту партию: /parse_apply")
        await msg.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await update.message.reply_text(chunk)
    except Exception as e:
        logger.error(f"Parse error: {e}")
        await msg.edit_text(f"Ошибка парсера: {e}")
    finally:
        context.bot_data.pop("parser_running", None)

@admin_only
async def parse_apply_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запрос подтверждения записи последней превью-партии."""
    preview = context.bot_data.get("parser_last_preview")
    if not preview or not preview.get("venues"):
        await update.message.reply_text(
            "Нет превью-партии. Сначала выполни /parse"
        )
        return
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Записать", callback_data="parser:apply"),
        InlineKeyboardButton("❌ Отмена", callback_data="parser:cancel"),
    ]])
    await update.message.reply_text(
        f"Записать в таблицу {len(preview['venues'])} записей?",
        reply_markup=keyboard,
    )

async def parser_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    if query.from_user.id not in ALLOWED_USERS:
        await query.answer("⛔ Доступ запрещён", show_alert=True)
        return
    await query.answer()
    if query.data == "parser:cancel":
        context.bot_data.pop("parser_last_preview", None)
        await query.edit_message_text("Отменено")
        return
    if query.data != "parser:apply":
        return
    preview = context.bot_data.pop("parser_last_preview", None)
    if not preview or not preview.get("venues"):
        await query.edit_message_text("Превью устарело или пусто")
        return
    if context.bot_data.get("parser_running"):
        await query.edit_message_text("⏳ Парсер уже выполняется, подожди")
        return
    context.bot_data["parser_running"] = True
    try:
        added = await asyncio.to_thread(append_venues, preview["venues"])
        await query.edit_message_text(f"✅ Записано строк: {added}")
    except Exception as e:
        logger.error(f"Parse apply error: {e}")
        await query.edit_message_text(f"Ошибка записи: {e}")
    finally:
        context.bot_data.pop("parser_running", None)

# ==================== ОБРАБОТКА КНОПОК ====================
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    user_id = update.effective_user.id
    
    if user_id not in ALLOWED_USERS:
        await update.message.reply_text("⛔ Доступ запрещён")
        return
    
    if text == "➕ Добавить":
        await add_cmd(update, context)
    elif text == "🔍 Найти":
        await update.message.reply_text("Напиши: /search название")
    elif text == "🗺 Карта":
        await map_cmd(update, context)
    elif text == "❓ Помощь":
        await help_cmd(update, context)

async def on_error(update, context):
    logger.error(f"Unhandled: {context.error}")

# ==================== MAIN ====================
def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("map", map_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("progress", progress_cmd))
    app.add_handler(CommandHandler("parse", parse_cmd))
    app.add_handler(CommandHandler("parse_apply", parse_apply_cmd))
    app.add_handler(CallbackQueryHandler(parser_callback, pattern=r"^parser:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, button_handler))
    app.add_error_handler(on_error)
    setup_scheduler(app, ALLOWED_USERS)
    
    logger.info("Бот запущен")
    app.run_polling()

if __name__ == "__main__":
    main()
