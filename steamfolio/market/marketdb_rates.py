"""Публичный источник внутренних курсов ТП Steam (не банковский FX).

Контракт: https://marketdb.info/openapi.json, /api/v1/exchange-rates.
Один запрос без ключа, без данных портфеля, с фактическим временем проверки.
Неполный, некорректный или старый набор не публикуется.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite

import httpx

from steamfolio.currencies import Currency
from steamfolio.market.types import MarketError

URL = "https://marketdb.info/api/v1/exchange-rates"
MAX_AGE = timedelta(hours=26)  # курсы Steam меняются примерно ежедневно
CLOCK_SKEW = timedelta(minutes=5)


@dataclass(frozen=True)
class MarketDbRates:
    rates: dict[Currency, float]
    effective_at: datetime
    observed_at: datetime


def _timestamp(value: object, field: str) -> datetime:
    if type(value) is not int:
        raise MarketError(f"MarketDB: отсутствует или неверно {field}")
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise MarketError(f"MarketDB: неверно {field}") from exc


def parse_marketdb_rates(data: object, now: datetime) -> MarketDbRates:
    if not isinstance(data, dict) or data.get("base") != "USD" or not isinstance(data.get("rates"), list):
        raise MarketError("MarketDB: ожидался набор курсов к USD")
    effective = _timestamp(data.get("timestamp"), "timestamp")
    observed = _timestamp(data.get("last_checked"), "last_checked")
    if not effective <= observed <= now + CLOCK_SKEW or now - observed > MAX_AGE:
        raise MarketError("MarketDB: набор не подтверждён в последние 26 часов или время некорректно")
    rates: dict[Currency, float] = {}
    for row in data["rates"]:
        if not isinstance(row, dict) or not isinstance(row.get("code"), str):
            raise MarketError("MarketDB: неверная строка валюты")
        try:
            currency = Currency[row["code"]]
        except KeyError:
            continue  # новые коды не заменяют обязательные 39
        value = row.get("rate")
        if (type(row.get("currency_id")) is not int or row["currency_id"] != int(currency)
                or row.get("market_id") != 2000 + int(currency) or currency in rates
                or type(value) not in (int, float) or not 0.0001 <= value <= 1_000_000 or not isfinite(value)):
            raise MarketError(f"MarketDB: неверный или дублированный курс {currency.name}")
        rates[currency] = float(value)
    missing = set(Currency) - rates.keys()
    if missing or rates.get(Currency.USD) != 1.0:
        raise MarketError("MarketDB: неполный набор или неверный USD: " + ", ".join(sorted(c.name for c in missing)))
    return MarketDbRates(rates, effective, observed)


def fetch_marketdb_rates() -> MarketDbRates:
    try:
        response = httpx.get(URL, timeout=15, follow_redirects=False, headers={"Accept": "application/json"})
        response.raise_for_status()
        return parse_marketdb_rates(response.json(), datetime.now(UTC))
    except (httpx.HTTPError, ValueError) as exc:
        # Не повторяем запросы в этом запуске, в том числе при 429.
        raise MarketError(f"MarketDB: {exc}") from exc
