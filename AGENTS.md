# karta-bot
Telegram-бот карты заведений: python-telegram-bot v20+ (async), gspread, хостинг Railway.

## Секреты
- service_account.json, .env, любые ключи: не читать, не выводить, не коммитить.
- Credentials из GOOGLE_SERVICE_ACCOUNT_JSON или legacy GOOGLE_SERVICE_ACCOUNT (Railway Variables);
  локально fallback-файл рядом с auth.py (в .gitignore).
- Токен бота — только переменная окружения.

## Правила работы
- Отвечай и комментируй код по-русски.
- Структуру столбцов Google Таблицы не менять без явного запроса.
- Не откатывать bot.py на старый sync API.
- После правок: python -m py_compile bot.py auth.py.
- Деплой: push в main → Railway деплоит сам.
