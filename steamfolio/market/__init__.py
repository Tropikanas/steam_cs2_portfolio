"""Сборщик данных торговой площадки Steam.

Всё, что знает о том, как устроена площадка, живёт в этом пакете:
если Valve снова её поменяет, править нужно только здесь.
"""

import sqlite3

from steamfolio.currencies import Currency
from steamfolio.market.http import SteamHttp
from steamfolio.market.rate_prices import fetch_rate_price
from steamfolio.market.sources import fetch_orderbook, fetch_price_history
from steamfolio.market.types import MarketError, Quote

__all__ = ["Market", "MarketError", "Quote", "SteamHttp", "fetch_price_history", "listing_url"]


def listing_url(name: str) -> str:
    from urllib.parse import quote

    return f"https://steamcommunity.com/market/listings/730/{quote(name, safe='')}"


class Market:
    def __init__(self, conn: sqlite3.Connection, http: SteamHttp):
        self._conn = conn
        self._http = http
        self._orderbooks: dict[str, Quote] = {}
        self._errors: dict[str, MarketError] = {}

    def rate_price(self, name: str, currency: Currency) -> int | None:
        """Цена для расчёта курса: только в явным образом заданной валюте Steam."""
        return fetch_rate_price(self._http, name, currency)

    def quote(self, name: str, currency: Currency) -> Quote:
        """Лучшие ордера Market Beta. Один стакан на предмет за сбор, даже для нескольких валют.

        Steam сам выбирает валюту ответа, поэтому quote.currency может отличаться от
        запрошенной. Пересчёт выполняет сборщик по курсу Steam. Устаревший histogram
        больше не опрашивается: он не даёт цен и расходует лимит запросов.
        """
        if name in self._errors:
            raise self._errors[name]
        if name not in self._orderbooks:
            try:
                self._orderbooks[name] = fetch_orderbook(self._http, name)
            except MarketError as exc:
                self._errors[name] = exc
                raise
        return self._orderbooks[name]
