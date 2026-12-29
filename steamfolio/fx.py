"""Курс валюты к USD на дату операции.

С начала истории Steam — курс Steam из ближайшего снимка не позже этой даты.
Для более ранних дат — курс ЦБ РФ на эту дату, пересчитанный к USD через рубль.
"""

import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx

from steamfolio.clock import msk_day_end_utc
from steamfolio.currencies import Currency

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"


class FxUnavailable(Exception):
    """Курс не найден — нужно ввести вручную."""


def parse_cbr(xml: bytes) -> dict[Currency, Decimal]:
    """XML ЦБ (рублей за nominal единиц) → единиц валюты за 1 USD."""
    rub_per_unit: dict[str, Decimal] = {}
    for valute in ET.fromstring(xml).iter("Valute"):
        code = valute.findtext("CharCode")
        value = Decimal(valute.findtext("Value", "0").replace(",", "."))
        nominal = Decimal(valute.findtext("Nominal", "1"))
        rub_per_unit[code] = value / nominal
    usd = rub_per_unit.get("USD")
    if not usd:
        raise FxUnavailable("В ответе ЦБ нет курса доллара")
    rates = {Currency.RUB: usd}
    # ЦБ публикует не все валюты Steam — для остальных курс до начала истории Steam вводится вручную.
    for currency in Currency:
        if currency not in (Currency.RUB, Currency.USD) and rub_per_unit.get(currency.name):
            rates[currency] = usd / rub_per_unit[currency.name]
    return rates


CBR_DYNAMIC_URL = "https://www.cbr.ru/scripts/XML_dynamic.asp"
CBR_IDS = {Currency.USD: "R01235", Currency.EUR: "R01239", Currency.CNY: "R01375", Currency.UAH: "R01720"}


def parse_cbr_dynamic(xml: bytes) -> dict[date, Decimal]:
    """Динамика курса одной валюты: дата → рублей за 1 единицу."""
    result = {}
    for record in ET.fromstring(xml).iter("Record"):
        day = datetime.strptime(record.get("Date"), "%d.%m.%Y").date()
        value = Decimal(record.findtext("Value", "0").replace(",", "."))
        result[day] = value / Decimal(record.findtext("Nominal", "1"))
    return result


def cbr_rub_per_unit(currency: Currency, start: date, end: date) -> dict[date, Decimal]:
    """Курс ЦБ за период одним запросом (для истории цен за годы)."""
    response = httpx.get(CBR_DYNAMIC_URL, timeout=60, params={
        "date_req1": start.strftime("%d/%m/%Y"), "date_req2": end.strftime("%d/%m/%Y"), "VAL_NM_RQ": CBR_IDS[currency],
    })
    response.raise_for_status()
    return parse_cbr_dynamic(response.content)


def fetch_cbr(day: date) -> dict[Currency, Decimal]:
    response = httpx.get(CBR_URL, params={"date_req": day.strftime("%d/%m/%Y")}, timeout=30)
    response.raise_for_status()
    return parse_cbr(response.content)


# ---------- валюты Steam, которых нет у ЦБ ----------
# Для сделок на сторонних маркетах их курс берётся из Yahoo Finance (дневное закрытие пары USD/XXX, история с
# 2019 г. и раньше), если Yahoo не ответил — из fawazahmed0 currency-api (история с марта 2024 г.).

NOT_IN_CBR = frozenset(Currency[c] for c in ("ARS", "CLP", "COP", "CRC", "ILS", "KWD", "MXN", "MYR", "PEN", "PHP",
                                             "TWD", "UYU"))
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/USD{code}=X"
FAWAZ_URLS = ("https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{day}/v1/currencies/usd.json",
              "https://{day}.currency-api.pages.dev/v1/currencies/usd.json")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def parse_yahoo(data: dict, day: date, strict: bool = True) -> Decimal | None:
    """Ответ Yahoo chart → курс последнего торгового дня не позже day (выходные — курс пятницы).

    У малоторгуемых валют Yahoo иногда отдаёт ошибочное закрытие — вне диапазона дня (ниже минимума или выше
    максимума). strict: такое закрытие не берём (None — курс возьмётся из fawazahmed0); иначе — середина
    диапазона дня (последний запасной вариант, когда fawazahmed0 не знает дату)."""
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        return None
    res = result[0]
    offset = (res.get("meta") or {}).get("gmtoffset") or 0
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    stamps = res.get("timestamp") or []
    blank = [None] * len(stamps)  # нет high/low — закрытие без проверки диапазона
    candles = zip(stamps, quote.get("close") or blank, quote.get("high") or blank, quote.get("low") or blank)
    best = None
    for ts, close, high, low in candles:
        if close and datetime.fromtimestamp(ts + offset, UTC).date() <= day:
            best = (close, high, low)
    if best is None:
        return None
    close, high, low = best
    if high and low and not low <= close <= high:
        if strict:
            return None
        close = (high + low) / 2
    return Decimal(str(close))


def fetch_yahoo(currency: Currency, day: date, strict: bool = True) -> Decimal:
    start = datetime(day.year, day.month, day.day) - timedelta(days=10)
    end = datetime(day.year, day.month, day.day) + timedelta(days=1)
    epoch = datetime(1970, 1, 1)
    response = httpx.get(YAHOO_URL.format(code=currency.name), timeout=30, headers={"User-Agent": USER_AGENT}, params={
        "period1": int((start - epoch).total_seconds()), "period2": int((end - epoch).total_seconds()), "interval": "1d",
    })
    response.raise_for_status()
    rate = parse_yahoo(response.json(), day, strict)
    if rate is None:
        raise FxUnavailable(f"У Yahoo нет надёжного курса {currency.name} на {day:%d.%m.%Y}")
    return rate


def fetch_fawaz(currency: Currency, day: date) -> Decimal:
    error: Exception | None = None
    for url in FAWAZ_URLS:
        try:
            response = httpx.get(url.format(day=day.isoformat()), timeout=30, follow_redirects=True)
            response.raise_for_status()
            value = response.json()["usd"].get(currency.name.lower())
            if value:
                return Decimal(str(value))
            error = FxUnavailable(f"У fawazahmed0 нет курса {currency.name} на {day:%d.%m.%Y}")
        except (httpx.HTTPError, ValueError, KeyError) as e:
            error = e
    raise FxUnavailable(f"fawazahmed0: {error!r}")


# По порядку: закрытие дня Yahoo (если оно в диапазоне дня), fawazahmed0, середина диапазона дня Yahoo.
OTHER_SOURCES: tuple[tuple[str, Callable[[Currency, date], Decimal]], ...] = (
    ("yahoo", fetch_yahoo), ("fawaz", fetch_fawaz), ("yahoo", lambda c, d: fetch_yahoo(c, d, strict=False)))


class FxResolver:
    def __init__(self, conn: sqlite3.Connection, cbr_fetch: Callable[[date], dict[Currency, Decimal]] = fetch_cbr,
                 other_sources: tuple[tuple[str, Callable[[Currency, date], Decimal]], ...] = OTHER_SOURCES):
        self._conn = conn
        self._cbr_fetch = cbr_fetch
        self._other_sources = other_sources

    def steam_snapshot(self, currency: Currency, day: date):
        return self._conn.execute(
            """SELECT f.rate, f.taken_at, COALESCE(s.source, 'steam_items') AS provider
               FROM fx_snapshots f LEFT JOIN fx_run_sources s ON s.run_id = f.run_id
               WHERE f.currency = ? AND f.taken_at < ? ORDER BY f.taken_at DESC, f.run_id DESC LIMIT 1""",
            (int(currency), msk_day_end_utc(day)),
        ).fetchone()

    def rate(self, currency: Currency, day: date) -> tuple[Decimal, str]:
        """(единиц валюты за 1 USD, источник: usd | steam | cbr)."""
        if currency == Currency.USD:
            return Decimal(1), "usd"
        row = self.steam_snapshot(currency, day)
        if row is not None:
            return Decimal(str(row["rate"])), "steam"
        return self._cbr(currency, day), "cbr"

    def real_rate(self, currency: Currency, day: date) -> tuple[Decimal, str]:
        """Курс реальных денег — для сделок на сторонних маркетах: ЦБ РФ на дату сделки; валюты, которых у ЦБ
        нет, — Yahoo Finance, запасной — fawazahmed0. Курс на дату запоминается в базе."""
        if currency == Currency.USD:
            return Decimal(1), "usd"
        if currency not in NOT_IN_CBR:
            return self._cbr(currency, day), "cbr"
        row = self._conn.execute(
            "SELECT rate, source FROM fx_other WHERE date = ? AND currency = ?", (day.isoformat(), int(currency))
        ).fetchone()
        if row:
            return Decimal(row[0]), row[1]
        errors = []
        for source, fetch in self._other_sources:
            try:
                rate = fetch(currency, day)
            except (httpx.HTTPError, FxUnavailable, ValueError, KeyError) as e:
                errors.append(f"{source}: {e}")
                continue
            if rate <= 0:
                errors.append(f"{source}: курс {rate}")
                continue
            with self._conn:
                self._conn.execute("INSERT OR REPLACE INTO fx_other (date, currency, rate, source) VALUES (?, ?, ?, ?)",
                                   (day.isoformat(), int(currency), str(rate), source))
            return rate, source
        raise FxUnavailable(f"Нет курса {currency.name} на {day:%d.%m.%Y} ни в Yahoo, ни в fawazahmed0")

    def _cbr(self, currency: Currency, day: date) -> Decimal:
        row = self._conn.execute(
            "SELECT rate FROM fx_cbr WHERE date = ? AND currency = ?", (day.isoformat(), int(currency))
        ).fetchone()
        if row:
            return Decimal(row[0])
        try:
            rates = self._cbr_fetch(day)
        except (httpx.HTTPError, ET.ParseError) as e:
            raise FxUnavailable(f"ЦБ не ответил: {e!r}") from e
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO fx_cbr (date, currency, rate) VALUES (?, ?, ?)",
                [(day.isoformat(), int(c), str(r)) for c, r in rates.items()],
            )
        if currency not in rates:
            raise FxUnavailable(f"У ЦБ нет курса {currency.name} на {day:%d.%m.%Y}")
        return rates[currency]
