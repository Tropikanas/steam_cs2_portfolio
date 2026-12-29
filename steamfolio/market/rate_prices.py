"""Цены лотов в выбранной валюте через Steam Market priceoverview.

В отличие от Market Beta orderbook этот ответ не привязан к валюте IP.
Steam возвращает форматированный текст, а не число: проверяем обозначение
валюты и разделители, прежде чем сохранять цену в сотых долях.
"""

import re
import unicodedata

from steamfolio.currencies import Currency, SYMBOLS
from steamfolio.market.http import SteamHttp
from steamfolio.market.types import MarketError

PRICE_OVERVIEW_URL = "https://steamcommunity.com/market/priceoverview/"

# У priceoverview некоторые обозначения отличаются от интерфейса Steamfolio.
_EXTRA_MARKERS: dict[Currency, tuple[str, ...]] = {
    Currency.RUB: ("руб.",),
    Currency.JPY: ("¥",),
    Currency.PHP: ("P",),
}


def parse_lowest_price(value: str, currency: Currency) -> int:
    """Строго разбирает локализованную цену Steam; неверная валюта не даёт курс."""
    if not isinstance(value, str):
        raise MarketError("priceoverview: цена не является строкой")
    clean = unicodedata.normalize("NFKC", value).strip()
    clean = re.sub(r"\s+", " ", clean)
    match = re.fullmatch(r"([^0-9]*)([0-9](?:[0-9., ]*[0-9])?)([^0-9]*)", clean)
    if not match:
        raise MarketError(f"priceoverview: неверный формат цены {value!r}")
    prefix, number, suffix = (part.strip() for part in match.groups())
    markers = {unicodedata.normalize("NFKC", m) for m in (SYMBOLS[currency], *_EXTRA_MARKERS.get(currency, ()))}
    if (prefix and suffix) or (prefix or suffix) not in markers:
        raise MarketError(f"priceoverview: цена {value!r} не в ожидаемой валюте {currency.name}")

    # Steam хранит суммы в сотых долях и показывает либо до двух десятичных
    # цифр, либо целые значения. Последняя группа из трёх цифр — тысячи.
    decimal = re.search(r"[.,]([0-9]{1,2})$", number)
    if decimal:
        whole, fraction = number[:decimal.start()], decimal.group(1).ljust(2, "0")
    else:
        whole, fraction = number, "00"
    if not whole.isascii() or not whole:
        raise MarketError(f"priceoverview: неверная целая часть {value!r}")
    if not whole.isdigit():
        grouped = re.fullmatch(r"[0-9]{1,3}([., ])[0-9]{3}(?:\1[0-9]{3})*", whole)
        indian = re.fullmatch(r"[0-9]{1,2}(,[0-9]{2})*,[0-9]{3}", whole) if currency == Currency.INR else None
        if not (grouped or indian):
            raise MarketError(f"priceoverview: неверные разделители {value!r}")
        if decimal and decimal.group()[0] in whole:
            raise MarketError(f"priceoverview: неоднозначные разделители {value!r}")
    amount = int(re.sub(r"[., ]", "", whole)) * 100 + int(fraction)
    if amount <= 0:
        raise MarketError(f"priceoverview: неположительная цена {value!r}")
    return amount


def fetch_rate_price(http: SteamHttp, name: str, currency: Currency) -> int | None:
    """Минимальная цена лота (с комиссией, как на площадке) в заданной валюте."""
    data = http.get_json(PRICE_OVERVIEW_URL, {
        "appid": 730, "country": "US", "language": "english",
        "currency": int(currency), "market_hash_name": name,
    }, retry=False)
    if not isinstance(data, dict) or data.get("success") is not True:
        raise MarketError(f"priceoverview: неуспешный ответ для {name!r} {currency.name}")
    price = data.get("lowest_price")
    if price is None or price == "":
        return None  # лотов нет; медиана продаж не заменяет цену лота
    return parse_lowest_price(price, currency)
