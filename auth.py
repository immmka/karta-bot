# auth.py — авторизация gspread: сначала переменная окружения, потом локальный файл.
import json
import os
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
ENV_JSON = "GOOGLE_SERVICE_ACCOUNT_JSON"
ENV_JSON_LEGACY = "GOOGLE_SERVICE_ACCOUNT"
ENV_FILE = "GOOGLE_SERVICE_ACCOUNT_FILE"
LOCAL_FILE = Path(__file__).resolve().parent / "service_account.json"


def _client(info: dict) -> gspread.Client:
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return gspread.authorize(creds)


def get_gspread_client() -> gspread.Client:
    for name in (ENV_JSON, ENV_JSON_LEGACY):
        raw = os.environ.get(name, "").strip()
        if raw:
            return _client(json.loads(raw))
    path = os.environ.get(ENV_FILE, "").strip()
    if path:
        return _client(json.load(open(path, encoding="utf-8")))
    if LOCAL_FILE.exists():
        return _client(json.load(open(LOCAL_FILE, encoding="utf-8")))
    raise RuntimeError(
        "Нет credentials: задай GOOGLE_SERVICE_ACCOUNT_JSON (или legacy GOOGLE_SERVICE_ACCOUNT) "
        "в Railway Variables, либо GOOGLE_SERVICE_ACCOUNT_FILE, "
        "либо положи service_account.json рядом с auth.py"
    )
