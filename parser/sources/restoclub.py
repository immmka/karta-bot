# Источник restoclub.ru: HTML-каталог + JSON-LD ItemList.
import json
import logging
import os
import re
from typing import Iterator

from bs4 import BeautifulSoup

from ..filters import classify_category
from ..http import CaptchaBlocked, FetchError, RobotsDisallowed, get_session
from ..normalize import (
    Venue,
    clean_text,
    extract_phone,
    geocode_address,
    today_msk,
)

logger = logging.getLogger(__name__)

DEFAULT_URLS = ("https://www.restoclub.ru/msk/search",)


def _urls(urls: list[str] | None = None) -> list[str]:
    if urls:
        return urls
    env_value = os.getenv("PARSER_RESTOCLUB_URLS", "").strip()
    if env_value:
        return [part.strip() for part in env_value.split(",") if part.strip()]
    return list(DEFAULT_URLS)


def _iter_ld_objects(value):
    if isinstance(value, list):
        for item in value:
            yield from _iter_ld_objects(item)
    elif isinstance(value, dict):
        yield value
        if "@graph" in value:
            yield from _iter_ld_objects(value["@graph"])
        if "itemListElement" in value:
            yield from _iter_ld_objects(value["itemListElement"])


def _address_from_item(item: dict) -> str:
    address = item.get("address")
    if isinstance(address, str):
        return clean_text(address)
    if not isinstance(address, dict):
        return ""
    parts = [
        clean_text(address.get("addressCountry") or ""),
        clean_text(address.get("addressRegion") or ""),
        clean_text(address.get("addressLocality") or ""),
        clean_text(address.get("streetAddress") or ""),
    ]
    # Страна в таблице не нужна, регион/город оставляем, чтобы фильтр региона работал.
    parts = [part for part in parts[1:] if part]
    result = ", ".join(dict.fromkeys(parts))
    return result


def _extract_json_ld(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    items: list[dict] = []
    seen_urls: set[str] = set()
    for script in soup.find_all("script"):
        script_type = str(script.get("type") or "").lower()
        if "ld+json" not in script_type:
            continue
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.debug("Пропущен некорректный JSON-LD")
            continue
        for obj in _iter_ld_objects(data):
            if "itemListElement" in obj:
                continue
            item = obj.get("item") if isinstance(obj.get("item"), dict) else obj
            if not isinstance(item, dict):
                continue
            name = clean_text(item.get("name") or obj.get("name") or "")
            if not name:
                continue
            url = clean_text(item.get("url") or "")
            key = url or name.lower()
            if key in seen_urls:
                continue
            seen_urls.add(key)
            items.append(item)
    return items


def _extract_dom_fallback(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    items: list[dict] = []
    seen: set[str] = set()
    for link in soup.select('a[href*="/place/"]'):
        href = str(link.get("href") or "")
        if not re.search(r"/(?:msk|mo)/place/", href):
            continue
        name = clean_text(link.get_text(" ", strip=True))
        if not name or len(name) > 120:
            continue
        url = href if href.startswith("http") else f"https://www.restoclub.ru{href}"
        if url in seen:
            continue
        seen.add(url)
        container = link.find_parent(["article", "li", "div"]) or link
        text = clean_text(container.get_text(" ", strip=True))
        addr_match = re.search(
            r"((?:Москва|Московская область|МО)[^|•]{5,140}?\d[^|•]{0,30})",
            text,
        )
        address = clean_text(addr_match.group(1)) if addr_match else ""
        items.append({"name": name, "url": url, "address": address})
    return items


DETAIL_TYPES = {
    "Restaurant",
    "BarOrPub",
    "CafeOrCoffeeShop",
    "NightClub",
    "FoodEstablishment",
    "LocalBusiness",
}


def _fetch_detail_fields(url: str) -> dict[str, str]:
    """Телефон и координаты со страницы заведения restoclub (JSON-LD + tel:)."""
    result = {"phone": "", "lat": "", "lng": ""}
    if not re.match(r"https?://(?:www\.)?restoclub\.ru/", url):
        return result
    try:
        html = get_session().get(url)
    except RobotsDisallowed as exc:
        logger.warning("Restoclub: карточка %s пропущена: %s", url, exc)
        return result
    except CaptchaBlocked as exc:
        logger.error("Restoclub: капча на карточке %s: %s", url, exc)
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("Restoclub: не удалось открыть карточку %s: %s", url, exc)
        return result

    soup = BeautifulSoup(html, "lxml")
    for script in soup.find_all("script"):
        script_type = str(script.get("type") or "").lower()
        if "ld+json" not in script_type:
            continue
        raw = script.string or script.get_text() or ""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for obj in _iter_ld_objects(data):
            if not isinstance(obj, dict):
                continue
            types = obj.get("@type")
            if isinstance(types, str):
                types = [types]
            if not any(item_type in DETAIL_TYPES for item_type in (types or [])):
                continue
            phone = extract_phone(clean_text(obj.get("telephone") or ""))
            if phone and not result["phone"]:
                result["phone"] = phone
            geo = obj.get("geo") if isinstance(obj.get("geo"), dict) else {}
            lat = clean_text(geo.get("latitude") or "")
            lng = clean_text(geo.get("longitude") or "")
            if lat and lng:
                result["lat"] = lat
                result["lng"] = lng
        if result["phone"] and result["lat"] and result["lng"]:
            break

    if not result["phone"]:
        tel_link = soup.select_one('a[href^="tel:"]')
        if tel_link:
            result["phone"] = extract_phone(str(tel_link.get("href") or ""))
    return result


def _venues_from_items(items: list[dict]) -> Iterator[Venue]:
    for item in items:
        name = clean_text(item.get("name") or "")
        address = _address_from_item(item)
        url = clean_text(item.get("url") or "")
        if not name or not address:
            continue
        text_parts = [
            clean_text(item.get("servesCuisine") or ""),
            clean_text(item.get("description") or ""),
            url,
        ]
        text = " ".join(part for part in text_parts if part)
        category = classify_category(
            name,
            text,
            source_type=str(item.get("@type") or ""),
            default="Ресторан",
        )
        geo = item.get("geo") if isinstance(item.get("geo"), dict) else {}
        lat = clean_text(geo.get("latitude") or "")
        lng = clean_text(geo.get("longitude") or "")
        phone = extract_phone(clean_text(item.get("telephone") or ""))
        notes = f"restoclub: {url}" if url else "restoclub"
        if url:
            details = _fetch_detail_fields(url)
            phone = phone or details["phone"]
            lat = lat or details["lat"]
            lng = lng or details["lng"]
        if not lat or not lng:
            coords = geocode_address(address)
            if coords:
                lat, lng = coords
            else:
                notes = f"{notes}; geocode_failed"
        yield Venue(
            name=name,
            address=address,
            category=category or "Ресторан",
            lat=lat,
            lng=lng,
            phone=phone,
            notes=notes,
            update=today_msk(),
        )


def iter_venues(
    urls: list[str] | None = None,
    since_days: int | None = None,
) -> Iterator[Venue]:
    """Генератор заведений из HTML-каталога restoclub.

    В каталоге нет даты публикации, поэтому since_days для этого источника не применяется.
    """
    del since_days
    session = get_session()
    for url in _urls(urls):
        try:
            html = session.get(url)
        except RobotsDisallowed as exc:
            logger.warning("Restoclub пропущен: %s", exc)
            continue
        except CaptchaBlocked as exc:
            logger.error("Restoclub остановлен: %s", exc)
            break
        except FetchError as exc:
            logger.error("Restoclub недоступен (%s): %s", url, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            logger.exception("Restoclub: ошибка загрузки %s: %s", url, exc)
            continue

        items = _extract_json_ld(html)
        if not items:
            logger.info("Restoclub: JSON-LD не найден, пробуем DOM-разбор")
            items = _extract_dom_fallback(html)
        logger.info("Restoclub: %s — найдено карточек: %s", url, len(items))
        yield from _venues_from_items(items)
