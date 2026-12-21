# Нормализация данных заведений.
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)
MSK = ZoneInfo("Europe/Moscow")

GEO_CACHE_PATH = Path(__file__).resolve().parent / "geocache.json"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = os.getenv(
    "PARSER_NOMINATIM_USER_AGENT",
    "karta-bot/1.0 (https://immmka.github.io/khm/)",
)
GEOCODE_MIN_INTERVAL = 1.0
_geocache: dict[str, dict] | None = None
_geocache_lock = threading.Lock()
_last_geocode_at = 0.0


@dataclass
class Venue:
    name: str
    address: str
    category: str
    status: str = "potential"
    manager: str = ""
    lat: str = ""
    lng: str = ""
    phone: str = ""
    notes: str = ""
    update: str = ""

    def to_row(self) -> list[str]:
        """Строка строго в порядке столбцов таблицы."""
        return [
            str(self.name or ""),
            str(self.address or ""),
            str(self.category or ""),
            str(self.status or ""),
            str(self.manager or ""),
            str(self.lat or ""),
            str(self.lng or ""),
            str(self.phone or ""),
            str(self.notes or ""),
            str(self.update or today_msk()),
        ]


def today_msk() -> str:
    return datetime.now(MSK).date().isoformat()


def clean_text(value: str) -> str:
    if not value:
        return ""
    text = html.unescape(str(value)).replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _fold(value: str) -> str:
    return clean_text(value).lower().replace("ё", "е")


def normalize_name(value: str) -> str:
    text = _fold(value)
    text = re.sub(r"[^a-zа-я0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_address(value: str) -> str:
    text = _fold(value)
    # Убираем общие префиксы региона/страны, чтобы совпадали адреса с "Москва, ..." и без.
    text = re.sub(
        r"(?:^|[\s,])(?:россия|рф|москва|московская\s+область|московская\s+обл\.?)(?:$|[\s,])",
        " ",
        text,
    )
    replacements = (
        (r"\bпр-т\b|\bпр-кт\b|\bпросп\.?\b|\bпр\.\b", " проспект "),
        (r"\bул\.?\b", " улица "),
        (r"\bпер\.?\b", " переулок "),
        (r"\bнаб\.?\b", " набережная "),
        (r"\bбул\.?\b|\bб-р\b", " бульвар "),
        (r"\bпл\.?\b", " площадь "),
        (r"\bмкр-н\b|\bмкр\.?\b", " микрорайон "),
        (r"\bстр\.?\b", " строение "),
        (r"\bд\.\s*", " "),
        (r"\bдом\s+", " "),
        (r"\bвл\.\s*", " "),
    )
    for pattern, repl in replacements:
        text = re.sub(pattern, repl, text)
    text = re.sub(r"[^a-zа-я0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def venue_key(name: str, address: str) -> str:
    raw = f"{normalize_name(name)}\x00{normalize_address(address)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_geocache() -> dict[str, dict]:
    global _geocache
    if _geocache is not None:
        return _geocache
    if GEO_CACHE_PATH.exists():
        try:
            data = json.loads(GEO_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _geocache = data
                return _geocache
            logger.warning("Кэш геокодера повреждён, начинаю заново")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось прочитать %s: %s", GEO_CACHE_PATH, exc)
    _geocache = {}
    return _geocache


def _save_geocache(cache: dict[str, dict]) -> None:
    try:
        GEO_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = GEO_CACHE_PATH.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp_path.replace(GEO_CACHE_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось сохранить кэш геокодера: %s", exc)


def geocode_address(address: str) -> tuple[str, str] | None:
    """Геокодирование через Nominatim: 1 запрос/сек, кэш в parser/geocache.json."""
    global _last_geocode_at
    query = clean_text(address)
    if not query:
        return None
    key = normalize_address(query) or query.lower()

    with _geocache_lock:
        cache = _load_geocache()
        cached = cache.get(key)
        if isinstance(cached, dict):
            if cached.get("status") == "ok" and cached.get("lat") and cached.get("lng"):
                return str(cached["lat"]), str(cached["lng"])
            return None

        params = {
            "q": query,
            "format": "jsonv2",
            "limit": 1,
            "addressdetails": 0,
            "accept-language": "ru",
        }
        headers = {
            "User-Agent": NOMINATIM_USER_AGENT,
            "Accept": "application/json",
        }
        result: dict = {"status": "failed", "query": query}
        try:
            for attempt in range(3):
                wait = GEOCODE_MIN_INTERVAL - (time.monotonic() - _last_geocode_at)
                if wait > 0:
                    time.sleep(wait)
                response = requests.get(
                    NOMINATIM_URL,
                    params=params,
                    headers=headers,
                    timeout=10,
                )
                _last_geocode_at = time.monotonic()
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                        continue
                response.raise_for_status()
                data = response.json()
                if isinstance(data, list) and data:
                    lat = str(data[0].get("lat") or "").strip()
                    lng = str(data[0].get("lon") or "").strip()
                    if lat and lng:
                        result = {
                            "status": "ok",
                            "lat": lat,
                            "lng": lng,
                            "query": query,
                        }
                break
        except Exception as exc:  # noqa: BLE001
            logger.warning("Nominatim не геокодировал %r: %s", query, exc)

        cache[key] = result
        _save_geocache(cache)
        if result["status"] == "ok":
            return str(result["lat"]), str(result["lng"])
        return None


def extract_phone(text: str) -> str:
    if not text:
        return ""
    match = re.search(
        r"(?:\+7|8)[\s\-\(]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}",
        text,
    )
    if not match:
        return ""
    digits = re.sub(r"\D", "", match.group(0))
    if len(digits) == 11:
        if digits[0] == "8":
            digits = "7" + digits[1:]
        return f"+{digits}"
    return match.group(0).strip()


def truncate(value: str, limit: int) -> str:
    text = clean_text(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"
