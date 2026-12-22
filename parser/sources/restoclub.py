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


def _as_types(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if isinstance(item, str)]
    return []


def _fetch_detail_info(url: str) -> dict:
    """Телефон, координаты, адрес и тип со страницы заведения restoclub."""
    result = {
        "phone": "",
        "lat": "",
        "lng": "",
        "address": None,
        "name": "",
        "type": "",
        "url": "",
        "text": "",
    }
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
    text_bits: list[str] = []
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
            types = _as_types(obj.get("@type"))
            if not any(item_type in DETAIL_TYPES for item_type in types):
                continue
            name = clean_text(obj.get("name") or "")
            if name and not result["name"]:
                result["name"] = name
            address = obj.get("address")
            if address and not result["address"]:
                result["address"] = address
            phone = extract_phone(clean_text(obj.get("telephone") or ""))
            if phone and not result["phone"]:
                result["phone"] = phone
            geo = obj.get("geo") if isinstance(obj.get("geo"), dict) else {}
            lat = clean_text(geo.get("latitude") or "")
            lng = clean_text(geo.get("longitude") or "")
            if lat and lng and not result["lat"]:
                result["lat"] = lat
                result["lng"] = lng
            if types and not result["type"]:
                result["type"] = types[0]
            if obj.get("url") and not result["url"]:
                result["url"] = clean_text(obj.get("url") or "")
            cuisine = obj.get("servesCuisine")
            if isinstance(cuisine, list):
                text_bits.extend(clean_text(str(x)) for x in cuisine if x)
            elif cuisine:
                text_bits.append(clean_text(str(cuisine)))
            description = clean_text(obj.get("description") or "")
            if description:
                text_bits.append(description)

    if not result["phone"]:
        tel_link = soup.select_one('a[href^="tel:"]')
        if tel_link:
            result["phone"] = extract_phone(str(tel_link.get("href") or ""))
    if not result["address"]:
        addr_el = soup.select_one('[itemprop="streetAddress"], .place-card__address, .place__address')
        if addr_el is not None:
            raw_address = clean_text(addr_el.get_text(" ", strip=True))
            if raw_address:
                result["address"] = raw_address
    result["text"] = clean_text(" ".join(part for part in text_bits if part))
    return result


def _fetch_detail_fields(url: str) -> dict[str, str]:
    """Телефон и координаты со страницы заведения restoclub (JSON-LD + tel:)."""
    info = _fetch_detail_info(url)
    return {"phone": info["phone"], "lat": info["lat"], "lng": info["lng"]}


def _venues_from_items(items: list[dict], enrich: bool = True) -> Iterator[Venue]:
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
        if url and enrich:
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


def _filter_url(url: str) -> str:
    if "/search" in url:
        return url.replace("/search", "/search-filter", 1)
    return "https://www.restoclub.ru/msk/search-filter"


def _cards_from_html(html: str) -> list[dict]:
    """Достаёт карточки каталога из HTML AJAX-ответа restoclub."""
    soup = BeautifulSoup(html, "lxml")
    cards: list[dict] = []
    seen: set[str] = set()
    for card in soup.select(".search-place-card"):
        link = card.select_one('a[href*="/place/"]')
        href = str(link.get("href") or "") if link else ""
        slug = clean_text(card.get("data-slug") or "")
        url = ""
        if href:
            url = href if href.startswith("http") else f"https://www.restoclub.ru{href}"
        elif slug:
            url = f"https://www.restoclub.ru/msk/place/{slug}"
        name = clean_text(card.get("data-name") or "")
        if not name and link is not None:
            name = clean_text(link.get_text(" ", strip=True))
        if not name or not url or url in seen:
            continue
        seen.add(url)
        text = clean_text(card.get_text(" ", strip=True))
        cards.append({"name": name, "url": url, "text": text})

    if not cards:
        for item in soup.select(".page-search__item"):
            link = item.select_one('a[href*="/place/"]')
            if link is None:
                continue
            href = str(link.get("href") or "")
            if not href:
                continue
            url = href if href.startswith("http") else f"https://www.restoclub.ru{href}"
            if url in seen:
                continue
            name = clean_text(link.get("data-name") or link.get_text(" ", strip=True))
            if not name:
                continue
            seen.add(url)
            cards.append(
                {"name": name, "url": url, "text": clean_text(item.get_text(" ", strip=True))}
            )
    return cards


def _iter_card_venues(cards: list[dict]) -> Iterator[Venue]:
    for card in cards:
        url = card["url"]
        detail = _fetch_detail_info(url)
        name = card.get("name") or detail.get("name") or ""
        address = detail.get("address")
        if not name or not address:
            continue
        description = clean_text(f"{card.get('text', '')} {detail.get('text', '')}")
        item = {
            "name": name,
            "url": detail.get("url") or url,
            "address": address,
            "@type": detail.get("type") or "",
            "telephone": detail.get("phone") or extract_phone(card.get("text", "")),
            "geo": (
                {"latitude": detail["lat"], "longitude": detail["lng"]}
                if detail.get("lat") and detail.get("lng")
                else {}
            ),
            "description": description,
        }
        yield from _venues_from_items([item], enrich=False)


def iter_backfill_pages(
    start_url_index: int = 0,
    start_page: int = 1,
    max_pages: int | None = None,
    pause: float = 1.5,
    urls: list[str] | None = None,
) -> Iterator[dict]:
    """Полный обход каталога restoclub через AJAX-пагинацию.

    Каждая страница отдаётся событием с потоковым генератором venues,
    чтобы можно было сохранять чекпоинт после успешной обработки страницы.
    """
    session = get_session()
    if hasattr(session, "set_pause"):
        session.set_pause(pause)
    url_list = _urls(urls)
    if start_url_index < 0:
        start_url_index = 0
    if start_page < 1:
        start_page = 1
    pages = 0
    for url_index in range(start_url_index, len(url_list)):
        url = url_list[url_index]
        page = start_page if url_index == start_url_index else 1
        while True:
            if max_pages is not None and pages >= max_pages:
                return
            data = session.post_json(
                _filter_url(url),
                {"page": page, "expertsChoice": False},
                referer=url,
            )
            if data is None:
                logger.info(
                    "Restoclub backfill: %s — страница %s: 404, каталог закончился",
                    url, page,
                )
                yield {
                    "url_index": url_index,
                    "url": url,
                    "page": page,
                    "has_next": False,
                    "done": url_index == len(url_list) - 1,
                    "venues": iter(()),
                }
                pages += 1
                break
            html = data.get("html") if isinstance(data, dict) else ""
            soup = BeautifulSoup(html or "", "lxml")
            cards = _cards_from_html(html or "")
            has_next = bool(cards) and soup.select_one('a[rel="next"]') is not None
            done = (not has_next) and url_index == len(url_list) - 1
            logger.info(
                "Restoclub backfill: %s — страница %s, карточек: %s, дальше: %s",
                url, page, len(cards), has_next,
            )
            yield {
                "url_index": url_index,
                "url": url,
                "page": page,
                "has_next": has_next,
                "done": done,
                "venues": _iter_card_venues(cards),
            }
            pages += 1
            if not has_next:
                break
            page += 1
