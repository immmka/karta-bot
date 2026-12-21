# Нормализация данных заведений.
import hashlib
import html
import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")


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
