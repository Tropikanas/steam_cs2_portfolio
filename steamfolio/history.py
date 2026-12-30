"""Оценка стоимости портфеля там, где нет собственных снимков цен: история продаж Steam в USD.

Для каждого предмета, купленного раньше, чем у него появился первый снимок цены (до начала сборов
или внесённого задним числом), один раз загружается история медианных цен продаж. Цены пересчитываются
в центы USD по курсу ЦБ на каждый день (Steam отдаёт их в валюте страны сервера) и сохраняются
за все прошедшие дни: и до начала сборов (пунктир), и для точек сборов, когда предмет ещё не снимался.
"""

from __future__ import annotations

import bisect
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from steamfolio import db
from steamfolio.clock import MSK, msk_date, today_msk
from steamfolio.currencies import Currency
from steamfolio.db import utcnow
from steamfolio.fx import cbr_rub_per_unit
from steamfolio.ledger import Op, effective_ops
from steamfolio.market import MarketError, SteamHttp, fetch_price_history
from steamfolio.market.types import RateLimited

log = logging.getLogger(__name__)

RubRates = Callable[[Currency, date, date], dict[date, Decimal]]


def launch_date(conn: sqlite3.Connection) -> date:
    """День первого планового сбора: с него стоимость считается по собственным снимкам."""
    first = conn.execute(
        "SELECT MIN(finished_at) FROM collector_runs WHERE kind = 'scheduled' AND status IN ('ok', 'partial')"
    ).fetchone()[0]
    return msk_date(first) if first else today_msk()


def items_needing_history(conn: sqlite3.Connection, ops: list[Op], launch: date) -> list[str]:
    """Предметы, купленные раньше своего первого снимка цены (или раньше начала сборов)."""
    first_snapshot = {
        name: msk_date(taken_at) for name, taken_at in
        conn.execute("SELECT market_hash_name, MIN(taken_at) FROM price_snapshots GROUP BY market_hash_name")
    }
    early = sorted({
        op.market_hash_name for op in effective_ops(ops)
        if op.kind in ("buy", "order_filled")
        and op.op_date < max(launch, first_snapshot.get(op.market_hash_name, launch))
    })
    # Загруженная история засчитывается, если доходит до дня перед первым снимком цены (или до вчера):
    # раньше она хранилась только до начала сборов, и для покупок задним числом её не хватало.
    last_day = dict(conn.execute("SELECT market_hash_name, MAX(day) FROM price_history GROUP BY market_hash_name"))
    done = {r[0] for r in conn.execute("SELECT market_hash_name FROM price_history_fetched WHERE error IS NULL")}

    def covered(name: str) -> bool:
        need = min(first_snapshot.get(name, launch), today_msk()) - timedelta(days=1)
        return name in done and (name not in last_day or date.fromisoformat(last_day[name]) >= need - timedelta(days=2))

    return [name for name in early if not covered(name)]


def daily_usd(
    currency: Currency, points: list[tuple[int, float, int]], until: date, rub_rates: RubRates,
) -> dict[date, int]:
    """Дневная цена в центах USD: средняя по продажам за московские сутки, только до until (без него)."""
    by_day: dict[date, list[tuple[float, int]]] = defaultdict(list)
    for ts, price, volume in points:
        day = datetime.fromtimestamp(ts, UTC).astimezone(MSK).date()
        if day < until:
            by_day[day].append((price, volume))
    if not by_day:
        return {}
    start, end = min(by_day), max(by_day)
    if currency == Currency.USD:
        per_usd = lambda day: Decimal(1)  # noqa: E731
    else:
        usd = _carry_forward(rub_rates(Currency.USD, start, end))
        local = _carry_forward(rub_rates(currency, start, end)) if currency != Currency.RUB else None

        def per_usd(day: date) -> Decimal | None:
            usd_rub = usd(day)
            if usd_rub is None:
                return None
            if local is None:
                return usd_rub
            local_rub = local(day)
            return usd_rub / local_rub if local_rub else None

    result = {}
    for day, values in by_day.items():
        volume = sum(v for _, v in values)
        price = sum(p * v for p, v in values) / volume if volume else sum(p for p, _ in values) / len(values)
        rate = per_usd(day)  # единиц валюты Steam за 1 USD
        if rate:
            result[day] = round(Decimal(str(price)) / rate * 100)
    return result


def _carry_forward(rates: dict[date, Decimal]) -> Callable[[date], Decimal | None]:
    """В выходные ЦБ курс не устанавливает — берём последний известный."""
    days = sorted(rates)

    def at(day: date) -> Decimal | None:
        i = bisect.bisect_right(days, day)
        return rates[days[i - 1]] if i else (rates[days[0]] if days else None)

    return at


def backfill(
    conn: sqlite3.Connection, http: SteamHttp, ops: list[Op], rub_rates: RubRates = cbr_rub_per_unit,
    limit: int = 30,
) -> int:
    """Загружает историю для предметов, купленных раньше своих снимков цены. Не больше limit предметов за раз."""
    launch = launch_date(conn)
    loaded = 0
    for name in items_needing_history(conn, ops, launch)[:limit]:
        try:
            currency, points = fetch_price_history(http, name)
            # Все прошедшие дни: история нужна и для точек сборов, когда предмет ещё не снимался.
            prices = daily_usd(currency, points, today_msk(), rub_rates)
            error = None
        except RateLimited as e:
            log.warning("Сбор истории остановлен: %s", e)
            break
        except (MarketError, OSError, ValueError) as e:
            log.warning("История цен %r не загружена: %s", name, e)
            prices, error = {}, str(e)[:300]
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO price_history (market_hash_name, day, price_usd, volume) VALUES (?, ?, ?, NULL)",
                [(name, day.isoformat(), price) for day, price in prices.items()],
            )
            conn.execute(
                """INSERT OR REPLACE INTO price_history_fetched (market_hash_name, fetched_at, points, error)
                   VALUES (?, ?, ?, ?)""",
                (name, utcnow(), len(prices), error),
            )
        loaded += error is None
    if loaded:
        log.info("История цен загружена для %d предметов", loaded)
    try:
        cache_cbr_rates(conn, rub_rates)
    except Exception as e:  # ЦБ недоступен — график в валютах подождёт, сбор цен не страдает
        log.warning("Курсы ЦБ для оценки в валютах не загружены: %r", e)
    return loaded


RATES_KEY = "history_cbr_rates"
LOCAL_CURRENCIES = (Currency.RUB, Currency.CNY, Currency.UAH)


def cache_cbr_rates(conn: sqlite3.Connection, rub_rates: RubRates = cbr_rub_per_unit) -> bool:
    """Курсы ЦБ (единиц валюты за 1 USD) на каждый день истории цен — для графика в рублях, юанях, гривнах.

    Загружаются одним запросом на валюту за весь период истории, повторно — только если период расширился.
    """
    first, last = conn.execute("SELECT MIN(day), MAX(day) FROM price_history").fetchone()
    if first is None:
        return False
    covered = db.get_setting(conn, RATES_KEY)
    if covered and covered["start"] <= first and covered["end"] >= last:
        return False
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    usd = _carry_forward(rub_rates(Currency.USD, start, end))
    local = {c: _carry_forward(rub_rates(c, start, end)) for c in LOCAL_CURRENCIES if c != Currency.RUB}
    rows = []
    day = start
    while day <= end:
        usd_rub = usd(day)
        if usd_rub:
            rows.append((day.isoformat(), int(Currency.RUB), str(usd_rub)))
            for c, rate in local.items():
                if rate(day):
                    rows.append((day.isoformat(), int(c), str(usd_rub / rate(day))))
        day += timedelta(days=1)
    with conn:
        # Курсы на даты операций (их пишет FxResolver) не перезаписываются.
        conn.executemany("INSERT OR IGNORE INTO fx_cbr (date, currency, rate) VALUES (?, ?, ?)", rows)
    db.set_setting(conn, RATES_KEY, {"start": first, "end": last})
    return True
