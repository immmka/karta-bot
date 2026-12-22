# Запись и чтение Google Sheets через gspread-клиент из auth.py.
import logging
import os
import time
from typing import Iterable

from auth import get_gspread_client

from ..dedupe import Deduper
from ..normalize import Venue, today_msk

logger = logging.getLogger(__name__)

HEADERS = [
    "Название заведения",
    "Адрес",
    "Категория",
    "Status",
    "Менеджер",
    "lat",
    "lng",
    "phone",
    "notes",
    "update",
]
DEFAULT_SPREADSHEET_ID = "11nvKladxDSIc1zqJtOQ0_M-KD_su-bR2a1bBQfsN894"
BATCH_SIZE = 50

# Соответствие заголовков таблицы (в т.ч. старых листов с пробелами/опечатками)
# каноническим полям. Сами заголовки и структура столбцов не меняются.
HEADER_ALIASES = {
    "название заведения": "name",
    "название": "name",
    "адрес": "address",
    "address": "address",
    "категория": "category",
    "категории": "category",
    "status": "status",
    "статус": "status",
    "менеджер": "manager",
    "lat": "lat",
    "широта": "lat",
    "lng": "lng",
    "долгота": "lng",
    "phone": "phone",
    "телефон": "phone",
    "notes": "notes",
    "заметки": "notes",
    "update": "update",
    "дата обновления": "update",
}
CANONICAL_FIELDS = ("name", "address", "category", "status", "manager",
                    "lat", "lng", "phone", "notes", "update")
FIELD_HEADERS = {
    "name": "Название заведения",
    "address": "Адрес",
    "category": "Категория",
    "status": "Status",
    "manager": "Менеджер",
    "lat": "lat",
    "lng": "lng",
    "phone": "phone",
    "notes": "notes",
    "update": "update",
}


def _is_quota_error(exc: Exception) -> bool:
    text = str(exc).lower()
    if any(marker in text for marker in ("quota", "rate limit", "too many requests", "429")):
        return True
    code = getattr(exc, "code", None)
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(response, "status", None)
    return code == 429 or status == 429


def _quota_retry(func, *, pause: float = 1.5, label: str = "Google Sheets"):
    """Повторяет операцию при 429/квоте, увеличивая паузу и не роняя обход."""
    attempts = 12
    base = max(float(pause), 0.2)
    for attempt in range(attempts):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001
            if not _is_quota_error(exc) or attempt == attempts - 1:
                raise
            wait = min(base * (2 ** attempt), 60.0)
            logger.warning(
                "%s: квота/429 (%s), увеличиваю паузу до %.1fс и продолжаю",
                label, exc, wait,
            )
            time.sleep(wait)


def _col_letter(index: int) -> str:
    """1 -> A, 27 -> AA."""
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _field_for_header(header: str) -> str | None:
    key = str(header or "").strip().lower().replace("ё", "е")
    if key in HEADER_ALIASES:
        return HEADER_ALIASES[key]
    for alias, field in HEADER_ALIASES.items():
        if alias in key:
            return field
    return None


def _venue_fields(venue) -> dict[str, str]:
    if isinstance(venue, Venue):
        data = {
            "name": venue.name,
            "address": venue.address,
            "category": venue.category,
            "status": venue.status,
            "manager": venue.manager,
            "lat": venue.lat,
            "lng": venue.lng,
            "phone": venue.phone,
            "notes": venue.notes,
            "update": venue.update or today_msk(),
        }
    elif isinstance(venue, dict):
        data = {}
        for field in CANONICAL_FIELDS:
            value = venue.get(field)
            if value is None:
                value = venue.get(FIELD_HEADERS[field])
            data[field] = value
    else:
        values = list(venue)
        data = {
            field: (values[idx] if idx < len(values) else "")
            for idx, field in enumerate(CANONICAL_FIELDS)
        }
    return {key: str(value or "") for key, value in data.items()}


def _row_for_fields(venue, fields: list[str | None]) -> list[str]:
    data = _venue_fields(venue)
    return [data.get(field, "") if field else "" for field in fields]


class SheetsSink:
    def __init__(
        self,
        spreadsheet_id: str | None = None,
        sheet_name: str | None = None,
    ):
        self.spreadsheet_id = (
            spreadsheet_id
            or os.getenv("SPREADSHEET_ID", "").strip()
            or DEFAULT_SPREADSHEET_ID
        )
        self.sheet_name = (sheet_name or os.getenv("PARSER_SHEET_NAME", "")).strip() or None
        self._spreadsheet = None
        self._worksheet = None

    def _get_spreadsheet(self):
        if self._spreadsheet is None:
            client = get_gspread_client()
            self._spreadsheet = client.open_by_key(self.spreadsheet_id)
        return self._spreadsheet

    def _get_worksheet(self):
        if self._worksheet is None:
            spreadsheet = self._get_spreadsheet()
            if self.sheet_name:
                self._worksheet = spreadsheet.worksheet(self.sheet_name)
            else:
                self._worksheet = spreadsheet.get_worksheet(0)
        return self._worksheet

    def _header_fields(self, worksheet) -> list[str | None]:
        headers = worksheet.row_values(1)
        if not headers or not any(str(h).strip() for h in headers):
            raise RuntimeError(
                "В листе нет заголовков; схема таблицы не должна меняться парсером"
            )
        fields = [_field_for_header(header) for header in headers]
        missing = [
            FIELD_HEADERS[field]
            for field in ("name", "address")
            if field not in fields
        ]
        if missing:
            raise RuntimeError(
                f"В листе {getattr(worksheet, 'title', '?')} нет обязательных столбцов: "
                f"{', '.join(missing)}"
            )
        return fields

    def existing_deduper(self, all_sheets: bool = True, pause: float = 0.0) -> Deduper:
        """Собирает дедупер по существующим строкам, читая пачки по 50 строк."""
        spreadsheet = self._get_spreadsheet()
        worksheets = _quota_retry(
            lambda: spreadsheet.worksheets() if all_sheets else [self._get_worksheet()],
            pause=pause,
            label="get sheets",
        )
        deduper = Deduper()
        for ws in worksheets:
            try:
                fields = _quota_retry(
                    lambda: self._header_fields(ws), pause=pause, label="get header"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Лист %s пропущен при дедупе: %s", getattr(ws, "title", "?"), exc)
                continue
            name_col = fields.index("name") + 1
            address_col = fields.index("address") + 1
            min_col = min(name_col, address_col)
            max_col = max(name_col, address_col)
            name_off = name_col - min_col
            address_off = address_col - min_col
            row_count = getattr(ws, "row_count", 0) or 0
            empty_chunks = 0
            for start in range(2, row_count + 1, BATCH_SIZE):
                end = min(start + BATCH_SIZE - 1, row_count)
                cell_range = (
                    f"{_col_letter(min_col)}{start}:{_col_letter(max_col)}{end}"
                )
                values = _quota_retry(
                    lambda: ws.get(cell_range) or [], pause=pause, label="get rows"
                )
                if not any(any(str(cell).strip() for cell in row) for row in values):
                    empty_chunks += 1
                    if empty_chunks >= 2:
                        break
                    continue
                empty_chunks = 0
                for row in values:
                    name = str(row[name_off]).strip() if len(row) > name_off else ""
                    address = str(row[address_off]).strip() if len(row) > address_off else ""
                    if name or address:
                        deduper.add(name, address)
                if pause > 0 and end < row_count:
                    time.sleep(pause)
        logger.info("Существующие ключи для дедупа: %s", len(deduper))
        return deduper

    def append(
        self,
        venues: Iterable,
        batch_size: int = BATCH_SIZE,
        pause: float = 0.0,
    ) -> int:
        """Добавляет строки пачками по 50, не меняя схему столбцов."""
        worksheet = self._get_worksheet()
        fields = _quota_retry(
            lambda: self._header_fields(worksheet), pause=pause, label="get header"
        )  # проверка схемы перед записью
        total = 0
        batch: list[list[str]] = []

        def write(rows: list[list[str]]) -> None:
            _quota_retry(
                lambda: worksheet.append_rows(
                    rows,
                    value_input_option="RAW",
                    insert_data_option="INSERT_ROWS",
                ),
                pause=pause,
                label="append rows",
            )

        for venue in venues:
            batch.append(_row_for_fields(venue, fields))
            if len(batch) >= batch_size:
                write(batch)
                total += len(batch)
                batch = []
                if pause > 0:
                    time.sleep(pause)
        if batch:
            write(batch)
            total += len(batch)
        return total
