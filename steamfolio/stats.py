"""Вкладка «Статистика»: сводка, ряды графика, разбивка по типам, лучшие операции. Все суммы в USD."""

from __future__ import annotations

import bisect
import sqlite3
from collections import defaultdict
from itertools import accumulate
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from steamfolio import catalog, markets, views
from steamfolio.clock import MSK, msk_date
from steamfolio.currencies import SYMBOLS, Currency
from steamfolio.ledger import Holding, Ledger, Op, RowKey, daily_holdings, effective_ops, is_transfer_buy, replay


def _usd(minor: Decimal | int | None) -> float | None:
    return None if minor is None else round(float(Decimal(minor) / 100), 2)


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


class _Series:
    """Значения по времени с поиском «последнее известное не позже момента»."""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.values: list[Any] = []

    def add(self, key: str, value: Any) -> None:
        self.keys.append(key)
        self.values.append(value)

    def at(self, key: str, default: Any = None) -> Any:
        i = bisect.bisect_right(self.keys, key)
        return self.values[i - 1] if i else default


def _load_snapshots(conn: sqlite3.Connection, items: set[str]) -> dict[tuple[str, int], _Series]:
    result: dict[tuple[str, int], _Series] = defaultdict(_Series)
    if not items:
        return result
    marks = ",".join("?" * len(items))
    rows = conn.execute(
        f"""SELECT market_hash_name, currency, taken_at, best_buy FROM price_snapshots
            WHERE market_hash_name IN ({marks}) ORDER BY taken_at""",
        tuple(items),
    )
    for name, currency, taken_at, best_buy in rows:
        result[(name, currency)].add(taken_at, best_buy)
    return result


def _load_rates(conn: sqlite3.Connection) -> dict[int, _Series]:
    result: dict[int, _Series] = defaultdict(_Series)
    for currency, taken_at, rate in conn.execute("SELECT currency, taken_at, rate FROM fx_snapshots ORDER BY taken_at"):
        result[currency].add(taken_at, Decimal(str(rate)))
    return result


def _load_history(conn: sqlite3.Connection, items: set[str]) -> dict[str, _Series]:
    result: dict[str, _Series] = defaultdict(_Series)
    if not items:
        return result
    marks = ",".join("?" * len(items))
    for name, day, price in conn.execute(
        f"SELECT market_hash_name, day, price_usd FROM price_history WHERE market_hash_name IN ({marks}) ORDER BY day",
        tuple(items),
    ):
        result[name].add(day, price)
    return result


def _tracked_since(conn: sqlite3.Connection, items: set[str]) -> dict[str, str]:
    """Первый снимок цены каждого предмета (в т. ч. без ордеров): дальше оценка — только по ордерам."""
    if not items:
        return {}
    marks = ",".join("?" * len(items))
    return dict(conn.execute(
        f"SELECT market_hash_name, MIN(taken_at) FROM price_snapshots WHERE market_hash_name IN ({marks}) "
        "GROUP BY market_hash_name", tuple(items)).fetchall())


def _load_cbr(conn: sqlite3.Connection, currency: Currency) -> _Series:
    result = _Series()
    for day, rate in conn.execute("SELECT date, rate FROM fx_cbr WHERE currency = ? ORDER BY date", (int(currency),)):
        result.add(day, Decimal(rate))
    return result


def external_lots(ops: list[Op]) -> set[int]:
    """Строки (покупки), купленные на сторонних маркетах (и привезённые из них переносом)."""
    return {op.id for op in ops if op.kind == "buy" and markets.is_external(op.market)}


def series(
    conn: sqlite3.Connection, ops: list[Op], now: datetime | None = None, currency: Currency | None = None,
    plus: bool = False,
) -> dict[str, Any]:
    """Линии «Стоимость портфеля» (снимки раз в 6 ч; до них — оценка по истории продаж) и «Вложено».

    currency=None — все строки в USD (Total Steam); иначе только строки этой валюты, суммы в ней же. Учитываются только
    позиции, купленные в Steam; plus (Total+, только в USD) — ещё и купленные на сторонних маркетах: для Steam они
    «бесплатные» (вложено 0), оценка — по цене Steam, без цены — 0.
    """
    now = now or datetime.now(UTC)
    plus = plus and currency is None
    ext = external_lots(ops)
    holdings = daily_holdings(ops)
    holdings = [(d, {k: v for k, v in state.items()
                     if (currency is None or k.currency == currency) and (plus or k.lot not in ext)})
                for d, state in holdings]
    while holdings and not holdings[0][1]:
        holdings.pop(0)
    meta = {"currency": (currency or Currency.USD).name, "plus": plus}
    if not holdings:
        return {"value": [], "value_estimate": [], "invested": [], "profit": [], "launch": None, **meta}
    days = [d for d, _ in holdings]

    def held(day: date) -> dict[RowKey, Holding]:
        i = bisect.bisect_right(days, day)
        return holdings[i - 1][1] if i else {}

    items = {k.market_hash_name for _, state in holdings for k in state}
    snapshots = _load_snapshots(conn, items)
    rates = _load_rates(conn)
    history = _load_history(conn, items)
    cbr = _load_cbr(conn, currency) if currency not in (None, Currency.USD) else None
    runs = [r[0] for r in conn.execute(
        """SELECT finished_at FROM collector_runs WHERE kind = 'scheduled' AND status IN ('ok', 'partial')
           AND finished_at IS NOT NULL ORDER BY finished_at"""
    )]
    launch = msk_date(runs[0]) if runs else None

    # С какого момента сайт снимает цену предмета (хоть в одной валюте, даже если ордеров не было).
    tracked_since = _tracked_since(conn, items)

    def cost_of(key: RowKey, holding: Holding) -> Decimal:
        """Вложено в строку; купленное на маркете для Steam — 0."""
        if key.lot in ext:
            return Decimal(0)
        return holding[2] if currency is not None else holding[1]

    no_snapshot = object()  # отличается от подтверждённого пустого стакана (None)

    def price_usd(key: RowKey, ts: str) -> Decimal | None:
        price = snapshots[(key.market_hash_name, int(Currency.USD))].at(ts, no_snapshot)
        if price is no_snapshot:
            if key.currency == Currency.USD:
                return None
            local = snapshots[(key.market_hash_name, int(key.currency))].at(ts)
            rate = rates[int(key.currency)].at(ts)
            return Decimal(local) / rate if local is not None and rate else None
        return None if price is None else Decimal(price)

    def price_local(key: RowKey, ts: str) -> Decimal | None:
        """Лучший ордер в валюте строки; пересчёт из USD только до первого снимка этой валюты."""
        local = snapshots[(key.market_hash_name, int(key.currency))].at(ts, no_snapshot)
        if local is not no_snapshot:
            return None if local is None else Decimal(local)
        usd = snapshots[(key.market_hash_name, int(Currency.USD))].at(ts)
        rate = Decimal(1) if key.currency == Currency.USD else rates[int(key.currency)].at(ts)
        return Decimal(usd) * rate if usd is not None and rate else None

    def history_price(key: RowKey, ts: str) -> Decimal | None:
        """Медиана продаж Steam за день точки — для предмета, который на этот момент ещё не снимался."""
        usd = history[key.market_hash_name].at(msk_date(ts).isoformat())
        if usd is None:
            return None
        if currency is None or currency == Currency.USD:
            return Decimal(usd)
        rate = rates[int(currency)].at(ts) or (cbr.at(msk_date(ts).isoformat()) if cbr else None)
        return Decimal(usd) * rate if rate else None

    def value_at(state: dict[RowKey, Holding], ts: str) -> Decimal:
        """Оценка по лучшему ордеру на покупку. Пока сайт ещё не снимал цену предмета — по истории продаж Steam;
        когда снимал, а ордеров нет — 0 (как в плашке «Текущая стоимость»)."""
        total = Decimal(0)
        for key, holding in state.items():
            price = price_usd(key, ts) if currency is None else price_local(key, ts)
            if price is None and not (tracked_since.get(key.market_hash_name) or "~") <= ts:
                price = history_price(key, ts)
            if price is not None:
                total += price * holding[0]
        return total

    def estimate_at(state: dict[RowKey, Holding], day: date) -> Decimal:
        # История продаж хранится в USD; для валюты строки — по курсу ЦБ на этот день. Нет истории — 0.
        rate = Decimal(1) if cbr is None else cbr.at(day.isoformat()) or (cbr.values[0] if cbr.values else None)
        total = Decimal(0)
        for key, holding in state.items():
            price = history[key.market_hash_name].at(day.isoformat())
            if price is not None and rate:
                total += Decimal(price) * rate * holding[0]
        return total

    def invested(state: dict[RowKey, Holding]) -> Decimal:
        return sum((cost_of(k, h) for k, h in state.items()), Decimal(0))

    value, estimate, invested_line = [], [], []
    as_of: list[date] = []  # на конец какого дня взяты остатки каждой точки «Вложено»
    # До первого снимка — ежедневная оценка по истории продаж Steam.
    end = launch or msk_date(now.isoformat())
    day = days[0]
    while day < end:
        state = held(day)
        moment = datetime.combine(day, time(23, 59), MSK)
        estimate.append([_ms(moment), _usd(estimate_at(state, day))])
        invested_line.append([_ms(moment), _usd(invested(state))])
        as_of.append(day)
        day += timedelta(days=1)
    # Последняя точка — «сейчас»: покупки, продажи и удаления видны сразу, не дожидаясь следующего сбора цен.
    moments = list(runs)
    if runs and now > datetime.fromisoformat(runs[-1]):
        moments.append(now.isoformat(timespec="seconds"))
    for i, ts in enumerate(moments):
        # У сделок нет времени, только дата: сделки дня меняют последнюю точку этого дня
        # (сегодня — точку «сейчас»), более ранние точки дня — ещё на конец предыдущего дня.
        day = msk_date(ts)
        last_of_day = i == len(moments) - 1 or msk_date(moments[i + 1]) != day
        state_day = day if last_of_day else day - timedelta(days=1)
        if state_day < days[0]:
            continue  # график начинается с первой покупки, а не с первого сбора цен
        state = held(state_day)
        moment = datetime.fromisoformat(ts)
        value.append([_ms(moment), _usd(value_at(state, ts))])
        invested_line.append([_ms(moment), _usd(invested(state))])
        as_of.append(state_day)
    # Пунктир стыкуется со сплошной линией.
    if estimate and value:
        estimate.append(value[0])
    return {"value": value, "value_estimate": estimate, "invested": invested_line,
            "profit": _realized_line(ops, [(ms, d) for (ms, _), d in zip(invested_line, as_of)], currency, plus),
            "launch": launch.isoformat() if launch else None, **meta}


def chart_currencies(ledger: Ledger) -> list[dict[str, Any]]:
    """Валюты для переключателя графика: с открытыми позициями или продажами (удалённые позиции не в счёт),
    купленными в Steam (купленное на маркетах — только в Total+).

    Порядок — по вложенному сейчас в USD, затем по коду.
    """
    invested: dict[Currency, Decimal] = defaultdict(Decimal)
    for p in ledger.open_positions:
        if not p.external:
            invested[p.key.currency] += p.cost_usd
    for s in ledger.sales:
        if s.buy_market == markets.STEAM:
            invested.setdefault(s.key.currency, Decimal(0))
    ordered = sorted(invested.items(), key=lambda kv: (-kv[1], kv[0].name))
    return [{"code": c.name, "symbol": SYMBOLS[c], "invested_usd": _usd(v)} for c, v in ordered]


def _realized_line(ops: list[Op], moments: list[tuple[int, date]], currency: Currency | None,
                   plus: bool = False) -> list[list[float]]:
    """Реализованная прибыль контура Steam нарастающим итогом на те же моменты, что и «Вложено»: сумма прибыли
    продаж по ту же дату, на конец которой взяты остатки точки. Без plus — только продажи из позиций,
    купленных в Steam (в том числе проданных на маркетах: минус цена покупки); plus — и купленных на маркетах."""
    sales = sorted(
        (s.op_date, s.steam_profit_usd if currency is None else s.steam_profit)
        for s in replay(ops).sales
        if (currency is None or s.key.currency == currency) and (plus or s.buy_market == markets.STEAM)
    )
    days = [d for d, _ in sales]
    running = list(accumulate(p for _, p in sales))
    line = []
    for ms, day in moments:
        i = bisect.bisect_right(days, day)
        line.append([ms, _usd(running[i - 1] if i else Decimal(0))])
    return line


def types(conn: sqlite3.Connection, ledger: Ledger, portfolio_id: int = 1) -> dict[str, Any]:
    """Текущая стоимость по категориям, внутри — по подкатегориям (если есть) и предметам
    (без разбивки на аккаунты и валюты). type у предмета — его тип (его можно поменять вручную)."""
    rows = views.portfolio(conn, ledger, portfolio_id=portfolio_id)["rows"]
    rarity = {name: row["rarity"] for name, row in views._items(conn, {r["item"] for r in rows}).items()}
    by_cat: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in rows:
        value = r.get("value_usd")
        # Нет ордеров на покупку — 0 (как в плашке «Текущая стоимость»).
        estimated = value is None
        value = 0 if value is None else value
        sub = catalog.subcategory(r["type"], rarity.get(r["item"]))
        item = by_cat[catalog.category(r["type"])].setdefault(r["item"], {
            "item": r["item"], "icon": r["icon"], "url": r["url"], "type": r["type"],
            "subtype": sub[0] if sub else None, "subtype_color": sub[1] if sub else None,
            "subtype_order": sub[2] if sub else 0, "quantity": 0, "value_usd": 0.0, "no_price": False})
        item["quantity"] += r["quantity"]
        item["value_usd"] = round(item["value_usd"] + (value or 0), 2)
        item["no_price"] = item["no_price"] or estimated
    total = sum(i["value_usd"] for items in by_cat.values() for i in items.values())
    def share(part: float, whole: float) -> float:
        return round(part / whole * 100, 2) if whole else 0

    result = []
    for kind, items in by_cat.items():
        value = round(sum(i["value_usd"] for i in items.values()), 2)
        subs: dict[str, dict[str, Any]] = {}
        for i in items.values():
            if i["subtype"] is not None:
                s = subs.setdefault(i["subtype"], {"subtype": i["subtype"], "color": i["subtype_color"],
                                                   "order": i["subtype_order"], "value_usd": 0.0})
                s["value_usd"] = round(s["value_usd"] + i["value_usd"], 2)
        result.append({
            "type": kind,
            "value_usd": value,
            "share": share(value, total),
            "subtypes": sorted(({**s, "share": share(s["value_usd"], value)} for s in subs.values()),
                               key=lambda s: -s["value_usd"]) or None,
            "items": sorted(
                ({**i, "share": share(i["value_usd"], value)} for i in items.values()),
                key=lambda i: -i["value_usd"],
            ),
        })
    result.sort(key=lambda t: -t["value_usd"])
    return {"types": result, "total_usd": round(total, 2)}


def best_operations(ledger: Ledger, ops: list[Op]) -> list[dict[str, Any]]:
    """Продажи с прибылью — только внутри одного контура (куплено и продано в Steam или на сторонних маркетах).
    profit — в валюте сделки, если покупка и продажа в одной валюте, иначе None (только USD)."""
    return [
        {
            "op_id": s.op_id,
            "date": s.op_date.isoformat(),
            "first_buy_date": s.first_buy_date.isoformat() if s.first_buy_date else None,
            "item": s.key.market_hash_name,
            "currency": (s.sale_currency or s.key.currency).name,
            "quantity": s.quantity,
            "profit": _usd(s.profit) if s.same_currency else None,
            "profit_usd": _usd(s.profit_usd),
            "profit_pct": round(float(s.profit_pct), 2),
            "annual_pct": round(float(s.annual_pct), 2),
            "days": s.days_held,
            "months": float(s.months),
            "buy_market": s.buy_market,
            "sale_market": s.sale_market,
        }
        for s in ledger.sales if not s.cross
    ]


def external_series(ops: list[Op], currency: Currency | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Линия «Прибыль/убыток от сделок на внешних маркетах» нарастающим итогом: каждая покупка на маркете — минус
    её сумма, каждая продажа на маркете (в том числе предмета, купленного в Steam) — плюс выручка.

    currency=None — «Total Внешние»: в USD по курсу на дату сделки; иначе — только сделки в этой валюте, в ней же.
    Точка — на конец каждого дня со сделками и «сейчас». currencies — валюты сделок для переключателя."""
    now = now or datetime.now(UTC)
    deals: list[tuple[date, Currency, Decimal, Decimal]] = []  # (дата, валюта, сумма, сумма в USD) со знаком
    for op in effective_ops(ops):
        if not markets.is_external(op.market) or op.kind not in ("buy", "sell") or is_transfer_buy(op):
            continue
        amount = Decimal(op.quantity * op.price) * (-1 if op.kind == "buy" else 1)
        deals.append((op.op_date, op.price_currency, amount, amount / op.fx_rate))
    deals.sort(key=lambda d: d[0])
    used: dict[Currency, Decimal] = defaultdict(Decimal)
    for _, cur, _, usd in deals:
        used[cur] += abs(usd)
    currencies = [{"code": c.name, "symbol": SYMBOLS[c]} for c, _ in sorted(used.items(), key=lambda kv: (-kv[1], kv[0].name))]
    points: list[list[float]] = []
    total = Decimal(0)
    for day, cur, amount, usd in deals:
        if currency is not None and cur != currency:
            continue
        total += usd if currency is None else amount
        ms = _ms(datetime.combine(day, time(23, 59), MSK))
        if points and points[-1][0] == ms:
            points[-1][1] = _usd(total)
        else:
            points.append([ms, _usd(total)])
    if points and _ms(now) > points[-1][0]:
        points.append([_ms(now), points[-1][1]])
    return {"points": points, "currency": (currency or Currency.USD).name, "currencies": currencies}


def summary(conn: sqlite3.Connection, ledger: Ledger, portfolio_id: int = 1) -> dict[str, Any]:
    current = views.portfolio(conn, ledger, portfolio_id=portfolio_id)["summary"]
    return {
        **current,
        "total_invested_usd": _usd(ledger.invested_usd),
        "total_sold_usd": _usd(ledger.sold_usd),
        "total_profit_usd": _usd(ledger.profit_usd),
        **views.external_summary(ledger),
    }
