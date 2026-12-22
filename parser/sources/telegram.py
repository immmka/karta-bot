# Источник: публичные веб-превью Telegram-каналов https://t.me/s/<channel>.
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Iterator

from bs4 import BeautifulSoup

from ..filters import classify_category, is_closure, is_excluded, is_opening
from ..http import CaptchaBlocked, FetchError, RobotsDisallowed, get_session
from ..normalize import Venue, clean_text, extract_phone, today_msk, truncate

logger = logging.getLogger(__name__)

DEFAULT_CHANNELS = ("raidedrests", "vkusonomika", "sysoevfm")
TG_BASE = "https://t.me"

STREET_RE = re.compile(
    r"(?:ул\.?|улица|пр-т|пр-кт|проспект|пер\.?|переулок|бульвар|бул\.?|"
    r"шоссе|набережная|наб\.?|площадь|пл\.?|микрорайон|мкр\.?|проезд|тупик)",
    re.IGNORECASE,
)
HOUSE_RE = re.compile(r"\b(?:д\.?\s*)?\d+[а-яa-z]?(?:[/с]\d+[а-яa-z]?)?\b", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S+|t\.me/\S+|www\.\S+", re.IGNORECASE)
PHONE_RE = re.compile(
    r"(?:\+7|8)[\s\-\(]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}"
)
GENERIC_LINES = {
    "открытие", "открылись", "открылся", "новая точка", "новое место",
    "анонс", "дайджест", "привет", "друзья", "доброе утро", "что открылось",
    "где поесть", "подборка", "сохраняйте", "читать далее", "подробнее",
}


def _channels(channels: list[str] | None = None) -> list[str]:
    if channels:
        return channels
    env_value = os.getenv("PARSER_TELEGRAM_CHANNELS", "").strip()
    if env_value:
        return [part.strip().lstrip("@") for part in env_value.split(",") if part.strip()]
    return list(DEFAULT_CHANNELS)


def _parse_datetime(value: str) -> datetime | None:
    raw = clean_text(value)
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _clean_line(line: str) -> str:
    text = clean_text(line)
    text = re.sub(r"^[\W_]+", "", text, flags=re.UNICODE)
    text = re.sub(r"[\W_]+$", "", text, flags=re.UNICODE)
    return clean_text(text)


def _strip_urls(text: str) -> str:
    return clean_text(URL_RE.sub(" ", text))


def _extract_address(text: str) -> str:
    lines = [clean_text(line) for line in text.splitlines() if clean_text(line)]
    explicit = re.compile(
        r"^(?:📍\s*)?(?:адрес|локация|где|address)\s*[:\-—–]\s*(.+)$",
        re.IGNORECASE,
    )
    for line in lines:
        match = explicit.match(line)
        if match:
            candidate = _strip_urls(match.group(1))
            candidate = PHONE_RE.sub("", candidate)
            candidate = clean_text(candidate).strip(" ,;—-")
            if candidate:
                return truncate(candidate, 180)

    candidates: list[str] = []
    for line in lines:
        if explicit.match(line):
            continue
        if STREET_RE.search(line) and HOUSE_RE.search(line):
            # Если адрес в конце строки после названия — берём от улицы.
            street_match = STREET_RE.search(line)
            start = street_match.start() if street_match else 0
            candidate = line[start:]
            candidate = _strip_urls(candidate)
            candidate = PHONE_RE.sub("", candidate)
            candidate = clean_text(candidate).strip(" ,;—-")
            if candidate:
                candidates.append(truncate(candidate, 180))
    if candidates:
        # Предпочитаем строку с Москвой/МО, иначе первую подходящую.
        for candidate in candidates:
            low = candidate.lower()
            if "москва" in low or "московск" in low or "подмосков" in low:
                return candidate
        return candidates[0]
    return ""


def _extract_name(text: str, address: str) -> str:
    lines = [clean_text(line) for line in text.splitlines() if clean_text(line)]
    explicit = re.compile(
        r"^(?:название|заведение|место|проект|ресторан|бар|кафе|клуб)\s*[:\-—–]\s*(.+)$",
        re.IGNORECASE,
    )
    for line in lines:
        match = explicit.match(line)
        if match:
            candidate = _clean_line(match.group(1))
            candidate = _strip_urls(candidate)
            if 2 <= len(candidate) <= 90:
                return candidate

    addr_low = address.lower()
    for line in lines:
        if explicit.match(line):
            continue
        candidate = _strip_urls(line)
        candidate = PHONE_RE.sub("", candidate)
        if not candidate or URL_RE.search(candidate):
            continue
        if addr_low and (addr_low in candidate.lower() or candidate.lower() == addr_low):
            # Название и адрес в одной строке: оставляем часть до улицы.
            street_match = STREET_RE.search(candidate)
            if street_match:
                candidate = clean_text(candidate[: street_match.start()]).strip(" ,;—-")
        candidate = _clean_line(candidate)
        if not candidate or len(candidate) < 2 or len(candidate) > 90:
            continue
        low = candidate.lower()
        if low in GENERIC_LINES or low.startswith("#"):
            continue
        if STREET_RE.search(candidate) and HOUSE_RE.search(candidate):
            continue
        if low.startswith(("открыл", "новый ", "новая ", "в москве ")) and len(candidate) > 45:
            continue
        return candidate
    return ""


def _extract_from_message(text: str, channel: str, post_url: str) -> Venue | None:
    cleaned = clean_text(text)
    if not cleaned:
        return None
    address = _extract_address(text)
    if not address:
        return None
    name = _extract_name(text, address)
    if not name:
        return None
    if is_excluded(name, cleaned):
        # Всё равно отдадим запись — окончательно отфильтрует filters.filter_venue,
        # но не дадим мусору попасть в название.
        pass
    category = classify_category(name, cleaned)
    if not category:
        return None
    phone = extract_phone(cleaned)
    note_text = truncate(cleaned, 300)
    notes = f"telegram @{channel}: {post_url} :: {note_text}"
    return Venue(
        name=name,
        address=address,
        category=category,
        phone=phone,
        notes=notes,
        update=today_msk(),
    )


def iter_venues(
    channels: list[str] | None = None,
    since_days: int | None = None,
) -> Iterator[Venue]:
    session = get_session()
    cutoff = None
    if since_days and since_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)

    for channel in _channels(channels):
        url = f"{TG_BASE}/s/{channel}"
        try:
            html = session.get(url)
        except RobotsDisallowed as exc:
            logger.warning("Telegram @%s пропущен: %s", channel, exc)
            continue
        except CaptchaBlocked as exc:
            logger.error("Telegram @%s остановлен: %s", channel, exc)
            break
        except FetchError as exc:
            logger.error("Telegram @%s недоступен: %s", channel, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram @%s: ошибка загрузки: %s", channel, exc)
            continue

        soup = BeautifulSoup(html, "lxml")
        messages = soup.select(".tgme_widget_message")
        kept = 0
        for msg in messages:
            text_el = msg.select_one(".tgme_widget_message_text")
            if text_el is None:
                continue
            post_id = str(msg.get("data-post") or "")
            post_url = f"{TG_BASE}/{post_id}" if post_id else url
            time_el = msg.select_one("time[datetime]")
            dt = _parse_datetime(time_el.get("datetime", "")) if time_el else None
            if cutoff is not None and dt is not None and dt < cutoff:
                continue
            text = text_el.get_text("\n", strip=True)
            venue = _extract_from_message(text, channel, post_url)
            if venue is not None:
                kept += 1
                yield venue
        logger.info("Telegram @%s: сообщений %s, извлечено заведений %s", channel, len(messages), kept)


def _parse_posts(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    posts: list[dict] = []
    for msg in soup.select(".tgme_widget_message"):
        text_el = msg.select_one(".tgme_widget_message_text")
        if text_el is None:
            continue
        post_id_raw = str(msg.get("data-post") or "")
        post_url = f"{TG_BASE}/{post_id_raw}" if post_id_raw else ""
        post_id: int | None = None
        if post_id_raw:
            tail = post_id_raw.rsplit("/", 1)[-1]
            if tail.isdigit():
                post_id = int(tail)
        time_el = msg.select_one("time[datetime]")
        dt = _parse_datetime(time_el.get("datetime", "")) if time_el else None
        posts.append(
            {
                "id": post_id,
                "url": post_url,
                "dt": dt,
                "text": text_el.get_text("\n", strip=True),
            }
        )
    return posts


def iter_backfill_pages(
    start_channel_index: int = 0,
    before: str | None = None,
    max_pages: int | None = None,
    pause: float = 1.5,
    since_days: int | None = None,
    channels: list[str] | None = None,
) -> Iterator[dict]:
    """Листает историю каналов через ?before=<id> до конца.

    В backfill берутся только посты-открытия, закрытия отсекаются.
    """
    channel_list = _channels(channels)
    session = get_session()
    if hasattr(session, "set_pause"):
        session.set_pause(pause)
    cutoff = None
    if since_days and since_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
    if start_channel_index < 0:
        start_channel_index = 0
    pages = 0
    for ci in range(start_channel_index, len(channel_list)):
        if max_pages is not None and pages >= max_pages:
            return
        channel = channel_list[ci]
        channel_before = before if ci == start_channel_index else None
        while True:
            if max_pages is not None and pages >= max_pages:
                return
            url = f"{TG_BASE}/s/{channel}"
            if channel_before:
                url = f"{url}?before={channel_before}"
            try:
                html = session.get(url)
            except RobotsDisallowed as exc:
                logger.warning("Telegram @%s пропущен: %s", channel, exc)
                html = None
            except CaptchaBlocked as exc:
                logger.error("Telegram @%s остановлен: %s", channel, exc)
                raise
            except FetchError as exc:
                logger.error("Telegram @%s недоступен: %s", channel, exc)
                raise

            posts = _parse_posts(html) if html is not None else []
            ids = [post["id"] for post in posts if post["id"] is not None]
            oldest_id = min(ids) if ids else None
            oldest_str = str(oldest_id) if oldest_id is not None else None
            channel_done = False
            if html is None or not posts or oldest_id is None:
                channel_done = True
            else:
                all_old = False
                if cutoff is not None:
                    dated = [post for post in posts if post["dt"] is not None]
                    if len(dated) == len(posts) and all(post["dt"] < cutoff for post in dated):
                        all_old = True
                if all_old:
                    channel_done = True
                elif channel_before is not None:
                    try:
                        before_int = int(channel_before)
                    except (TypeError, ValueError):
                        before_int = None
                    if before_int is not None and oldest_id >= before_int:
                        channel_done = True
                        posts = []

            last_id = None if channel_done else oldest_str

            def _venues(
                page_posts: list[dict] = posts,
                channel_name: str = channel,
                page_url: str = url,
            ) -> Iterator[Venue]:
                for post in page_posts:
                    dt = post["dt"]
                    if cutoff is not None and dt is not None and dt < cutoff:
                        continue
                    text = post["text"]
                    if not text or not is_opening(text) or is_closure(text):
                        continue
                    venue = _extract_from_message(text, channel_name, post["url"] or page_url)
                    if venue is not None:
                        yield venue

            done = channel_done and ci == len(channel_list) - 1
            logger.info(
                "Telegram backfill @%s: %s — сообщений %s, last_id %s, канал завершён: %s",
                channel, url, len(posts), last_id, channel_done,
            )
            yield {
                "channel_index": ci,
                "channel": channel,
                "last_id": last_id,
                "channel_done": channel_done,
                "done": done,
                "resume_channel_index": ci,
                "resume_last_id": last_id,
                "venues": _venues(),
            }
            pages += 1
            if channel_done:
                break
            channel_before = last_id
