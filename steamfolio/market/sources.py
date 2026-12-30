"""Два способа получить стакан предмета.

histogram — старый API itemordershistogram. Валюта задаётся явно, но нужен item_nameid,
            который Steam больше нигде не показывает (берём из открытого справочника).
orderbook  — внутренний запрос новых страниц Market Beta. Работает по названию,
            но валюту Steam выбирает по стране IP (для сервера в Нидерландах — EUR).
"""

import json
from typing import Any

from steamfolio.currencies import Currency
from steamfolio.market.http import SteamHttp
from steamfolio.market.types import MarketError, Quote

APP_ID = 730
HISTOGRAM_URL = "https://steamcommunity.com/market/itemordershistogram"
ORDERBOOK_URL = "https://steamcommunity.com/market/orderbook"
ACTIONS_URL = "https://steamcommunity.com/market/actions"


def _minor(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def fetch_histogram(http: SteamHttp, name: str, item_nameid: int, currency: Currency) -> Quote:
    data = http.get_json(
        HISTOGRAM_URL,
        {
            "country": "US",
            "language": "english",
            "currency": int(currency),
            "item_nameid": item_nameid,
            "two_factor": 0,
        },
    )
    if not isinstance(data, dict) or data.get("success") != 1:
        raise MarketError(f"histogram: неуспешный ответ для {name!r}: {str(data)[:200]}")
    return Quote(name, currency, _minor(data.get("highest_buy_order")), _minor(data.get("lowest_sell_order")), "histogram")


def fetch_price_history(http: SteamHttp, name: str) -> tuple[Currency, list[tuple[int, float, int]]]:
    """История продаж Market Beta: [(unix-время, медианная цена в единицах валюты, число продаж)].

    Точки дневные, за последний месяц — почасовые. Валюту Steam выбирает по стране IP (EUR).
    """
    data = http.get_json(
        ACTIONS_URL,
        {"q": "QueryPriceHistory", "qp": json.dumps([APP_ID, name], ensure_ascii=False)},
        headers={"x-valve-request-type": "queryAction"},
    )
    try:
        body = data["data"]
        currency = Currency(body["ecurrency"])
        points = [(int(p["time"]), float(p["price_median"]), int(p.get("purchases") or 0)) for p in body["prices"]]
    except (KeyError, TypeError) as e:
        raise MarketError(f"pricehistory: неожиданный формат ответа для {name!r}: {e!r}") from e
    except ValueError as e:
        raise MarketError(f"pricehistory: неизвестная валюта для {name!r}") from e
    return currency, points


def _book_integer(value: Any) -> int:
    """Целое неотрицательное число API без неявного округления, bool или дробей."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError("ожидалось целое неотрицательное число")


def _book_side(book: dict, count_field: str, price_field: str) -> int | None:
    # Только нулевое число ордеров подтверждает пустую сторону стакана.
    count = _book_integer(book[count_field])
    value = book.get(price_field)
    if count == 0:
        if value is not None and value != "" and _book_integer(value) != 0:
            raise ValueError(f"{count_field}=0 при положительной цене {price_field}")
        return None
    if price_field not in book:
        raise KeyError(price_field)
    price = _book_integer(value)
    if price == 0:
        raise ValueError(f"{price_field}=0 при наличии ордеров")
    return price


def fetch_orderbook(http: SteamHttp, name: str) -> Quote:
    data = http.get_json(
        ORDERBOOK_URL,
        {"q": "Load", "qp": json.dumps([APP_ID, name], ensure_ascii=False)},
        headers={"x-valve-request-type": "queryAction"},
    )
    try:
        envelope = data["data"]
        if envelope["success"] not in (True, 1):
            raise MarketError(f"orderbook: неуспешный ответ для {name!r}")
        book = envelope["data"]
        currency = Currency(_book_integer(book["eCurrency"]))
        buy = _book_side(book, "cBuyOrders", "amtMaxBuyOrder")
        sell = _book_side(book, "cSellOrders", "amtMinSellOrder")
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MarketError(f"orderbook: неожиданный формат ответа для {name!r}: {e!r}") from e
    return Quote(name, currency, buy, sell, "orderbook")
