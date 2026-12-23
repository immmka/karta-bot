# Фильтры заведений: категория, регион, исключения.
import os
import re

from .normalize import Venue, clean_text

ALLOWED_CATEGORIES = ("Бар", "Клуб", "Ресторан", "Кафе", "Кибер-лаундж")
MOSCOW_TG_CHANNELS = ("raidedrests", "vkusonomika", "sysoevfm")

MO_CITIES = (
    "балашиха", "богородский", "бронницы", "власиха", "воскресенск",
    "дедовск", "дзержинский", "дмитров", "долгопрудный", "домодедово",
    "дубна", "егорьевск", "жуковский", "зарайск", "звенигород",
    "ивантеевка", "истра", "кашира", "клин", "коломна", "королев",
    "котельники", "красногорск", "краснознаменск", "кубинка", "куровское",
    "лобня", "лосино-петровский", "луховицы", "лыткарино", "люберцы",
    "можайск", "мытищи", "наро-фоминск", "ногинск", "одинцово", "озеры",
    "орехово-зуево", "павловский посад", "пересвет", "подольск", "пушкино",
    "пущино", "раменское", "реутов", "рошаль", "руза", "сергиев посад",
    "серебряные пруды", "серпухов", "солнечногорск", "старая купавна",
    "ступино", "талдом", "фрязино", "химки", "хотьково", "черноголовка",
    "чехов", "шатура", "щелково", "электросталь", "электроугли", "яхрома",
    "коммунарка", "троицк", "щербинка", "московский",
)

OTHER_REGIONS = (
    "санкт-петербург", "спб", "петербург", "казань", "екатеринбург",
    "новосибирск", "нижний новгород", "сочи", "краснодар", "ростов-на-дону",
    "самара", "воронеж", "уфа", "пермь", "челябинск", "красноярск", "омск",
    "тюмень", "саратов", "иркутск", "владивосток", "хабаровск", "сургут",
    "тольятти", "ярославль", "рязань", "тула", "калуга", "тверь", "владимир",
)

# Регионы для /stats и фильтра. Признаки Новой Москвы и Подмосковья
# приоритетнее префикса «Москва,», который ставит источник.
REGION_MOSCOW = "Москва"
REGION_NEW_MOSCOW = "Новая Москва"
REGION_MO = "Подмосковье"
REGION_UNKNOWN = "region_unknown"

NEW_MOSCOW_MARKERS = (
    "новая москва", "тинао", "нао", "троицкий административный округ",
    "троицк", "коммунарка", "щербинка", "московский", "вороново",
    "десеновское", "рязановское", "сосенское", "марушкинское",
    "первомайское", "новофедоровское", "кокошкино", "киевский",
    "краснопахорское", "михайлово-ярцевское", "филимонковское",
)

# Признаки Подмосковья. «район» сам по себе не признак: он считается
# Подмосковьем только вместе с областью/Подмосковьем или городом МО,
# поэтому «Москва, район Хамовники» остаётся Москвой.
MO_MARKERS = (
    "московская обл", "московская область", "подмосковье",
)

BEAUTY_WORDS = (
    "салон красоты", "салон-красоты", "барбершоп", "barbershop", "парикмахер",
    "маникюр", "педикюр", "ногтев", "косметолог", "спа-салон", "спа салон",
    "эпиляц", "наращивание ресниц", "наращивание ногтей", "солярий",
    "beauty", "nail", "brow", "lash", "тату-салон", "тату студия",
)

RETAIL_WORDS = (
    "магазин", "супермаркет", "гипермаркет", "минимаркет", "универмаг",
    "маркетплейс", "маркетплейс", "пункт выдачи", "розничн", "бутик",
    "шоурум", "showroom", "зоомагазин", "аптека", "цветочн", "табачн",
    "электронн", "ювелир", "продукты", "алкомаркет", "винотека-магазин",
)

DONER_WORDS = (
    "донер", "doner", "döner", "шаурм", "шаверм", "shawarma", "shaurma",
    "дюрум", "durum",
)

FASTFOOD_WORDS = (
    "mcdonald", "макдональдс", "вкусно и точка", "вкусно — и точка",
    "вкусно - и точка", "kfc", "кфс", "rostic", "ростикс", "burger king",
    "бургер кинг", "subway", "сабвей", "domino", "доминоз", "додо пицца",
    "dodo pizza", "papa john", "папа джонс", "теремок", "крошка картошка",
    "стардогс", "stardogs",
)

NON_VENUE_WORDS = (
    "фитнес", "спортклуб", "спортивный клуб", "тренажерн", "банкетный зал",
    "кейтеринг", "доставка еды",
)

CYBER_WORDS = (
    "кибер", "cyber", "компьютерн", "киберспорт", "esports", "e-sports",
    "игровом клубе", "игровой клуб", "гейм-клуб", "game club",
)

CLUB_WORDS = (
    "ночной клуб", "nightclub", "night club", "клуб", "покерный клуб",
    "караоке-клуб",
)

BAR_WORDS = (
    "бар", "бары", "бара", "баров", "баре", "паб", "pub", "пивн",
    "пивоварн", "brewery", "крафт", "винотек", "винный бар", "коктейль",
    "cocktail", "гастробар", "винобар", "тапас-бар", "спорт-бар",
)

CAFE_WORDS = (
    "кафе", "кафешка", "кофейн", "кофе", "coffee", "cafe", "эспрессо",
    "пекарн", "bakery", "бранч", "бистро", "bistro", "чайная", "кондитерск",
)

RESTAURANT_WORDS = (
    "ресторан", "restaurant", "ресторанный", "кухн", "гриль", "grill",
    "стейк", "стейкхаус", "ужин", "гастрономия", "ресторан-бар",
)


CLOSURE_RE = re.compile(
    r"🚫|"
    r"(?<![а-яa-z])закрыл(?:ось|ся|ась|и|а|о)?(?![а-яa-z])|"
    r"(?<![а-яa-z])закрыт(?:о|а|ы)?(?![а-яa-z])|"
    r"(?<![а-яa-z])закрыти[ея](?![а-яa-z])|"
    r"#закрыто|"
    r"(?<![а-яa-z])навсегда(?![а-яa-z])|"
    r"прекратил[аио]?\s+работу",
    re.IGNORECASE,
)
OPENING_RE = re.compile(
    r"(?<![а-яa-z])открыл(?:ось|ся|ась|и|а|о)?(?![а-яa-z])|"
    r"(?<![а-яa-z])открыти[ея](?![а-яa-z])|"
    r"(?<![а-яa-z])нов(?:ое|ый|ая|ые|ого|ой)(?![а-яa-z])|"
    r"скоро\s+открытие",
    re.IGNORECASE,
)


def _low(value: str) -> str:
    return clean_text(value).lower().replace("ё", "е")


def is_closure(text: str) -> bool:
    return bool(CLOSURE_RE.search(_low(text)))


def is_opening(text: str) -> bool:
    return bool(OPENING_RE.search(_low(text)))


def _has_word(text: str, word: str) -> bool:
    if len(word) <= 4:
        return re.search(rf"(?<![a-zа-я]){re.escape(word)}(?![a-zа-я])", text) is not None
    return word in text


def _contains_any(text: str, words: tuple[str, ...]) -> bool:
    return any(_has_word(text, word) for word in words)


def is_excluded(name: str, text: str = "") -> bool:
    combined = f"{_low(name)} {_low(text)}"
    for group in (BEAUTY_WORDS, RETAIL_WORDS, DONER_WORDS, FASTFOOD_WORDS, NON_VENUE_WORDS):
        if _contains_any(combined, group):
            return True
    return False


def _is_restoclub_msk(source: str, url: str) -> bool:
    text = f"{source} {url}".lower()
    return "restoclub" in text and "/msk" in text


def _moscow_tg_channels() -> tuple[str, ...]:
    channels = set(MOSCOW_TG_CHANNELS)
    env_value = os.getenv("PARSER_TELEGRAM_CHANNELS", "").strip()
    if env_value:
        channels.update(
            part.strip().lstrip("@").lower()
            for part in env_value.split(",")
            if part.strip()
        )
    return tuple(channels)


def _is_moscow_tg(source: str, url: str) -> bool:
    text = f"{source} {url}".lower()
    return any(
        f"@{channel}" in text or f"t.me/{channel}" in text
        for channel in _moscow_tg_channels()
    )


def _has_region_token(text: str, token: str) -> bool:
    """Название города/признак целиком, не внутри другого слова.

    «Дмитровка» ≠ «Дмитров», «Королёва» ≠ «Королёв», «Серпуховская» ≠ «Серпухов».
    """
    return re.search(
        rf"(?<![a-zа-я]){re.escape(token)}(?![a-zа-я])", text
    ) is not None


def _to_float(value) -> float | None:
    """Приводит координату из таблицы к float; None, если значения нет."""
    if value is None or value == "":
        return None
    try:
        number = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _coord(value) -> float | None:
    """Координата с нормализацией старых листов: 557704968 → 55.7704968."""
    number = _to_float(value)
    if number is None:
        return None
    while abs(number) > 180:
        number /= 10
    return number


def region_by_coords(lat, lng) -> str | None:
    """Регион по координатам для адресов без города.

    Москва: lat 55.55..55.92, lng 37.30..37.90.
    Новая Москва: lat 55.20..55.55, lng 37.00..37.60.
    Южная полоса Москвы: lat 55.45..55.55, lng 37.30..37.90 (проверяется
    после Новой Москвы, чтобы Троицк остался Новой Москвой).
    Иначе — Подмосковье. Без координат (в т.ч. 0/0) — None.
    Граница lat=55.55 отнесена к Москве (проверяется первой).
    """
    lat_value = _coord(lat)
    lng_value = _coord(lng)
    if lat_value is None or lng_value is None:
        return None
    if not (-90 <= lat_value <= 90 and -180 <= lng_value <= 180):
        return None
    if lat_value == 0 and lng_value == 0:
        return None
    if 55.55 <= lat_value <= 55.92 and 37.30 <= lng_value <= 37.90:
        return REGION_MOSCOW
    if 55.20 <= lat_value <= 55.55 and 37.00 <= lng_value <= 37.60:
        return REGION_NEW_MOSCOW
    if 55.45 <= lat_value <= 55.55 and 37.30 <= lng_value <= 37.90:
        return REGION_MOSCOW
    return REGION_MO


def classify_region(
    address: str,
    source: str = "",
    url: str = "",
    lat=None,
    lng=None,
) -> str:
    """Определяет регион: Москва / Новая Москва / Подмосковье / region_unknown.

    Приоритет: текст адреса → координаты → источник по умолчанию.
    Текстовые признаки Новой Москвы и Подмосковья важнее префикса «Москва,»,
    поэтому «Москва, Московская область, Одинцовский район, …» — Подмосковье.
    Если в адресе нет города, регион определяется по lat/lng.
    """
    low_addr = _low(address)
    if low_addr:
        if any(_has_region_token(low_addr, city) for city in OTHER_REGIONS):
            return REGION_UNKNOWN
        if any(_has_region_token(low_addr, marker) for marker in NEW_MOSCOW_MARKERS):
            return REGION_NEW_MOSCOW
        if any(_has_region_token(low_addr, marker) for marker in MO_MARKERS):
            return REGION_MO
        if any(_has_region_token(low_addr, city) for city in MO_CITIES):
            return REGION_MO
        if _has_region_token(low_addr, "москва") or _has_region_token(low_addr, "мск"):
            return REGION_MOSCOW
    by_coords = region_by_coords(lat, lng)
    if by_coords:
        return by_coords
    # Для restoclub (/msk/) и московских TG-каналов регион Москва по умолчанию,
    # если другой город не указан явно.
    if _is_restoclub_msk(source, url) or _is_moscow_tg(source, url):
        return REGION_MOSCOW
    return REGION_UNKNOWN


def is_allowed_region(
    address: str,
    source: str = "",
    url: str = "",
    lat=None,
    lng=None,
) -> bool:
    return (
        classify_region(address, source=source, url=url, lat=lat, lng=lng)
        != REGION_UNKNOWN
    )


def classify_category(
    name: str,
    text: str = "",
    source_type: str = "",
    default: str | None = None,
) -> str | None:
    combined = f"{_low(name)} {_low(text)}"
    if _contains_any(combined, CYBER_WORDS):
        return "Кибер-лаундж"
    if _contains_any(combined, CLUB_WORDS):
        return "Клуб"
    if _contains_any(combined, BAR_WORDS):
        return "Бар"
    if _contains_any(combined, CAFE_WORDS):
        return "Кафе"
    if _contains_any(combined, RESTAURANT_WORDS):
        return "Ресторан"

    schema = (source_type or "").lower()
    if "nightclub" in schema:
        return "Клуб"
    if "barorpub" in schema:
        return "Бар"
    if "cafe" in schema or "coffeeshop" in schema:
        return "Кафе"
    if "restaurant" in schema:
        return "Ресторан"
    return default


def filter_venue(venue: Venue) -> tuple[bool, str]:
    if not clean_text(venue.name):
        return False, "нет названия"
    if is_closure(f"{venue.name} {venue.notes}"):
        return False, "closure"
    if not is_allowed_region(
        venue.address,
        source=venue.notes,
        lat=venue.lat,
        lng=venue.lng,
    ):
        if not clean_text(venue.address):
            note = clean_text(venue.notes)
            venue.notes = f"{note}; region_unknown" if note else "region_unknown"
            return False, "region_unknown"
        return False, "регион"
    if is_excluded(venue.name, venue.notes):
        return False, "исключение"
    category = venue.category or classify_category(venue.name, venue.notes)
    if not category:
        return False, "категория не определена"
    if category not in ALLOWED_CATEGORIES:
        return False, f"категория {category}"
    venue.category = category
    return True, "ok"
