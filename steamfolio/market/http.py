import logging
import sqlite3
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any

import httpx

from steamfolio import db
from steamfolio.market.types import MarketError, RateLimited

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
RETRY_STATUSES = {500, 502, 503, 504}
# Паузы при временных сетевых ошибках и 5xx. При 429 — отдельная пауза.
BACKOFF = (15, 45, 90, 180)
DEFAULT_COOLDOWN = 60.0
COOLDOWN_KEY = "steam_http_cooldown_until"


def retry_after(value: str | None) -> float:
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(value).astimezone(UTC) - datetime.now(UTC)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                seconds = DEFAULT_COOLDOWN
        if isfinite(seconds):
            return max(DEFAULT_COOLDOWN, seconds)
    return DEFAULT_COOLDOWN


class SteamHttp:
    """HTTP-клиент для steamcommunity.com: пауза между запросами и повторы при отказе."""

    def __init__(self, delay: float, proxy: str | None = None, backoff: tuple[float, ...] = BACKOFF, *,
                 conn: sqlite3.Connection | None = None):
        self._delay = delay
        self._conn = conn
        self._backoff = backoff
        self._last_request = 0.0
        self._cooldown_until = 0.0
        self._client = httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            timeout=30,
            proxy=proxy,
        )

    def get_json(self, url: str, params: dict[str, Any], headers: dict[str, str] | None = None, *, retry: bool = True) -> Any:
        problem = ""
        backoff = self._backoff if retry else ()
        for attempt in range(len(backoff) + 1):
            if attempt:
                pause = backoff[attempt - 1]
                log.warning("Steam: %s, повтор %d через %s с", problem, attempt, pause)
                time.sleep(pause)
            self._throttle()
            try:
                response = self._client.get(url, params=params, headers=headers)
            except httpx.TransportError as e:
                problem = f"сетевая ошибка {e!r}"
                continue
            if response.status_code == 429:
                seconds = retry_after(response.headers.get("Retry-After"))
                self._remember_cooldown(seconds)
                raise RateLimited(seconds)
            if response.status_code in RETRY_STATUSES:
                problem = f"HTTP {response.status_code}"
                continue
            if response.status_code != 200:
                raise MarketError(f"HTTP {response.status_code} для {response.url}")
            try:
                return response.json()
            except ValueError:
                problem = "ответ не JSON"
        raise MarketError(f"{problem} после {len(backoff)} повторов: {url}")

    def _remember_cooldown(self, seconds: float) -> None:
        self._cooldown_until = max(self._cooldown_until, time.monotonic() + seconds)
        if self._conn is not None:
            # Плановый сбор и веб-сбор создают разных клиентов/процессы.
            # Общий срок паузы хранится в той же базе и не сокращается параллельной записью.
            deadline = time.time() + seconds
            with self._conn:
                self._conn.execute(
                    """INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                       WHERE CAST(app_settings.value AS REAL) < CAST(excluded.value AS REAL)""",
                    (COOLDOWN_KEY, str(deadline), db.utcnow()),
                )

    def _check_cooldown(self) -> None:
        wait = self._cooldown_until - time.monotonic()
        if self._conn is not None:
            deadline = db.get_setting(self._conn, COOLDOWN_KEY, 0)
            wait = max(wait, float(deadline) - time.time())
        if wait > 0:
            raise RateLimited(wait)

    def _throttle(self) -> None:
        self._check_cooldown()
        wait = self._last_request + self._delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._check_cooldown()
        self._last_request = time.monotonic()

    def close(self) -> None:
        self._client.close()
