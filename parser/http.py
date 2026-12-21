# HTTP-слой парсера: вежливые запросы, ретраи, robots.txt.
import logging
import os
import random
import re
import time
import urllib.parse
import urllib.robotparser

import requests

logger = logging.getLogger(__name__)

USER_AGENT = os.getenv(
    "PARSER_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
)
TIMEOUT = 10
MAX_RETRIES = 3
PAUSE_MIN = 1.0
PAUSE_MAX = 2.0


class RobotsDisallowed(RuntimeError):
    """URL запрещён в robots.txt."""


class CaptchaBlocked(RuntimeError):
    """Сайт требует капчу/проверку браузера — обходить нельзя."""


class FetchError(RuntimeError):
    """Не удалось получить страницу после ретраев."""


def _looks_like_captcha(status: int, text: str) -> bool:
    head = (text or "")[:5000].lower()
    markers = (
        "ddos-guard",
        "checking your browser",
        "cf-challenge",
        "подтвердите, что вы не робот",
        "не робот",
    )
    if any(marker in head for marker in markers):
        return True
    if status in (403, 429, 503) and "captcha" in head:
        return True
    return False


class _Robots:
    def __init__(self, parser: urllib.robotparser.RobotFileParser | None, allow_all: bool):
        self.parser = parser
        self.allow_all = allow_all

    def can_fetch(self, url: str) -> bool:
        if self.allow_all:
            return True
        if self.parser is None:
            return False
        return self.parser.can_fetch(USER_AGENT, url)


class PoliteSession:
    """Сессия requests с паузами, ретраями и проверкой robots.txt."""

    def __init__(self, user_agent: str = USER_AGENT):
        self.user_agent = user_agent
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
            }
        )
        self._last_request_at = 0.0
        self._robots_cache: dict[str, _Robots] = {}

    def _pause(self) -> None:
        delay = random.uniform(PAUSE_MIN, PAUSE_MAX)
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < delay:
            time.sleep(delay - elapsed)

    def _raw_get(self, url: str, *, retries: int = MAX_RETRIES) -> requests.Response:
        """GET с таймаутом 10с и 3 ретраями с exponential backoff."""
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            self._pause()
            try:
                response = self.session.get(url, timeout=TIMEOUT)
                self._last_request_at = time.monotonic()
            except requests.RequestException as exc:
                self._last_request_at = time.monotonic()
                last_error = exc
                if attempt >= retries:
                    break
                backoff = 2 ** attempt
                logger.warning(
                    "Ошибка запроса %s (%s), повтор %s/%s через %sс",
                    url, exc, attempt + 1, retries, backoff,
                )
                time.sleep(backoff)
                continue

            status = response.status_code
            text = response.text if response.content else ""
            if _looks_like_captcha(status, text):
                raise CaptchaBlocked(
                    f"Капча/защита на {url} (HTTP {status}); обход не выполняется"
                )
            if status == 429 or 500 <= status < 600:
                last_error = FetchError(f"HTTP {status} для {url}")
                if attempt >= retries:
                    break
                retry_after = response.headers.get("Retry-After", "")
                backoff = 2 ** attempt
                if retry_after.isdigit():
                    backoff = min(max(backoff, int(retry_after)), 30)
                logger.warning(
                    "HTTP %s для %s, повтор %s/%s через %sс",
                    status, url, attempt + 1, retries, backoff,
                )
                time.sleep(backoff)
                continue
            if status >= 400:
                raise FetchError(f"HTTP {status} для {url}")
            return response
        if isinstance(last_error, FetchError):
            raise last_error
        raise FetchError(f"Не удалось загрузить {url}: {last_error}")

    def _load_robots(self, scheme: str, netloc: str) -> _Robots:
        key = f"{scheme}://{netloc}"
        cached = self._robots_cache.get(key)
        if cached is not None:
            return cached

        robots_url = f"{key}/robots.txt"
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(robots_url)
        try:
            response = self._raw_get(robots_url)
        except CaptchaBlocked:
            # Не обходим защиту: считаем сайт недоступным для парсера.
            result = _Robots(None, allow_all=False)
        except FetchError as exc:
            message = str(exc)
            match = re.search(r"HTTP (\d{3})", message)
            code = int(match.group(1)) if match else 0
            if 400 <= code < 500 and code not in (401, 403):
                # robots.txt отсутствует — по стандарту можно ходить.
                parser.parse([])
                result = _Robots(parser, allow_all=True)
            elif code in (401, 403):
                result = _Robots(None, allow_all=False)
            else:
                logger.warning("robots.txt недоступен для %s: %s", key, exc)
                result = _Robots(None, allow_all=False)
        else:
            parser.parse(response.text.splitlines())
            result = _Robots(parser, allow_all=False)
        self._robots_cache[key] = result
        return result

    def can_fetch(self, url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        return self._load_robots(parsed.scheme, parsed.netloc).can_fetch(url)

    def get(self, url: str) -> str:
        if not self.can_fetch(url):
            raise RobotsDisallowed(f"robots.txt запрещает {url}")
        response = self._raw_get(url)
        response.encoding = response.apparent_encoding or response.encoding
        return response.text


_default_session: PoliteSession | None = None


def get_session() -> PoliteSession:
    global _default_session
    if _default_session is None:
        _default_session = PoliteSession()
    return _default_session
