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
MAX_RATE_LIMIT_RETRIES = 8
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
        self._fixed_pause: float | None = None
        self._robots_cache: dict[str, _Robots] = {}

    def set_pause(self, seconds: float | None) -> None:
        """Фиксированная пауза между запросами (None — случайная 1–2с)."""
        if seconds is None:
            self._fixed_pause = None
        else:
            self._fixed_pause = max(0.0, float(seconds))

    def _current_pause(self) -> float:
        if self._fixed_pause is not None:
            return self._fixed_pause
        return random.uniform(PAUSE_MIN, PAUSE_MAX)

    def _pause(self) -> None:
        delay = self._current_pause()
        if delay <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < delay:
            time.sleep(delay - elapsed)

    def _increase_pause(self, retry_after: str = "", status: int = 429) -> None:
        """Увеличивает паузу при 429/квоте, чтобы не долбить сервис."""
        current = self._fixed_pause if self._fixed_pause is not None else PAUSE_MIN
        new_pause = max(current * 1.5, current + 1.0)
        retry = (retry_after or "").strip()
        if retry.isdigit():
            new_pause = max(new_pause, min(float(retry), 60.0))
        new_pause = min(new_pause, 60.0)
        self._fixed_pause = new_pause
        logger.warning(
            "HTTP %s: увеличиваю паузу между запросами до %.1fс", status, new_pause
        )

    def _rate_limit_wait(self, response: requests.Response, attempt: int) -> float:
        retry_after = (response.headers.get("Retry-After") or "").strip()
        wait = min(2 ** attempt, 60.0)
        if retry_after.isdigit():
            wait = max(wait, min(float(retry_after), 60.0))
        if self._fixed_pause is not None:
            wait = max(wait, self._fixed_pause)
        return min(wait, 120.0)

    def _raw_get(self, url: str, *, retries: int = MAX_RETRIES) -> requests.Response:
        """GET с таймаутом 10с, ретраями с backoff и отдельными повторами при 429."""
        last_error: Exception | None = None
        attempt = 0
        rate_attempt = 0
        while attempt <= retries:
            self._pause()
            try:
                response = self.session.get(url, timeout=TIMEOUT)
                self._last_request_at = time.monotonic()
            except requests.RequestException as exc:
                self._last_request_at = time.monotonic()
                last_error = exc
                attempt += 1
                if attempt > retries:
                    break
                backoff = 2 ** (attempt - 1)
                logger.warning(
                    "Ошибка запроса %s (%s), повтор %s/%s через %sс",
                    url, exc, attempt, retries, backoff,
                )
                time.sleep(backoff)
                continue

            status = response.status_code
            text = response.text if response.content else ""
            if _looks_like_captcha(status, text):
                raise CaptchaBlocked(
                    f"Капча/защита на {url} (HTTP {status}); обход не выполняется"
                )
            if status == 429:
                last_error = FetchError(f"HTTP 429 для {url}")
                self._increase_pause(response.headers.get("Retry-After", ""), status=status)
                if rate_attempt >= MAX_RATE_LIMIT_RETRIES:
                    break
                wait = self._rate_limit_wait(response, rate_attempt)
                rate_attempt += 1
                logger.warning(
                    "HTTP 429 для %s, повтор %s/%s через %.1fс (пауза запросов %.1fс)",
                    url, rate_attempt, MAX_RATE_LIMIT_RETRIES, wait,
                    self._fixed_pause or 0.0,
                )
                time.sleep(wait)
                continue
            if 500 <= status < 600:
                last_error = FetchError(f"HTTP {status} для {url}")
                attempt += 1
                if attempt > retries:
                    break
                retry_after = response.headers.get("Retry-After", "")
                backoff = 2 ** (attempt - 1)
                if retry_after.isdigit():
                    backoff = min(max(backoff, int(retry_after)), 30)
                logger.warning(
                    "HTTP %s для %s, повтор %s/%s через %sс",
                    status, url, attempt, retries, backoff,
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

    def post_json(
        self,
        url: str,
        payload: dict,
        *,
        referer: str | None = None,
    ) -> dict | None:
        """POST JSON с AJAX-заголовками; None — 404 (конец пагинации)."""
        if not self.can_fetch(url):
            raise RobotsDisallowed(f"robots.txt запрещает {url}")
        last_error: Exception | None = None
        parsed = urllib.parse.urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": origin,
            "Referer": referer or origin,
        }
        attempt = 0
        rate_attempt = 0
        while attempt <= MAX_RETRIES:
            self._pause()
            try:
                response = self.session.post(url, json=payload, headers=headers, timeout=TIMEOUT)
                self._last_request_at = time.monotonic()
            except requests.RequestException as exc:
                self._last_request_at = time.monotonic()
                last_error = exc
                attempt += 1
                if attempt > MAX_RETRIES:
                    break
                backoff = 2 ** (attempt - 1)
                logger.warning(
                    "Ошибка POST %s (%s), повтор %s/%s через %sс",
                    url, exc, attempt, MAX_RETRIES, backoff,
                )
                time.sleep(backoff)
                continue

            status = response.status_code
            text = response.text if response.content else ""
            if _looks_like_captcha(status, text):
                raise CaptchaBlocked(
                    f"Капча/защита на {url} (HTTP {status}); обход не выполняется"
                )
            if status == 404:
                return None
            if status == 429:
                last_error = FetchError(f"HTTP 429 для {url}")
                self._increase_pause(response.headers.get("Retry-After", ""), status=status)
                if rate_attempt >= MAX_RATE_LIMIT_RETRIES:
                    break
                wait = self._rate_limit_wait(response, rate_attempt)
                rate_attempt += 1
                logger.warning(
                    "HTTP 429 для POST %s, повтор %s/%s через %.1fс (пауза запросов %.1fс)",
                    url, rate_attempt, MAX_RATE_LIMIT_RETRIES, wait,
                    self._fixed_pause or 0.0,
                )
                time.sleep(wait)
                continue
            if 500 <= status < 600:
                last_error = FetchError(f"HTTP {status} для {url}")
                attempt += 1
                if attempt > MAX_RETRIES:
                    break
                retry_after = response.headers.get("Retry-After", "")
                backoff = 2 ** (attempt - 1)
                if retry_after.isdigit():
                    backoff = min(max(backoff, int(retry_after)), 30)
                logger.warning(
                    "HTTP %s для POST %s, повтор %s/%s через %sс",
                    status, url, attempt, MAX_RETRIES, backoff,
                )
                time.sleep(backoff)
                continue
            if status >= 400:
                raise FetchError(f"HTTP {status} для {url}")
            try:
                return response.json()
            except ValueError as exc:
                raise FetchError(f"Некорректный JSON от {url}: {exc}") from exc
        if isinstance(last_error, FetchError):
            raise last_error
        raise FetchError(f"Не удалось отправить POST {url}: {last_error}")


_default_session: PoliteSession | None = None


def get_session() -> PoliteSession:
    global _default_session
    if _default_session is None:
        _default_session = PoliteSession()
    return _default_session
