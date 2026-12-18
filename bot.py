import os
import logging
from functools import wraps
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from auth import get_gspread_client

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
        "/map — ссылка на карту"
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

        blocks = [
            f"📊 База заведений (всего {total})",
            format_group("По статусу", "Status"),
            format_group("По категории", "Категория"),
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
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, button_handler))
    app.add_error_handler(on_error)
    
    logger.info("Бот запущен")
    app.run_polling()

if __name__ == "__main__":
    main()
