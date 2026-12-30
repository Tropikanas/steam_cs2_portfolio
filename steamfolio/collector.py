"""Один запуск сборщика: курсы Steam, затем цены всех отслеживаемых предметов."""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from steamfolio.currencies import MAIN_CURRENCIES, RATE_CURRENCIES, USER_CURRENCIES, Currency
from steamfolio.db import utcnow
from steamfolio.ledger import Op, replay
from steamfolio.market import Market, MarketError
from steamfolio.market.marketdb_rates import fetch_marketdb_rates
from steamfolio.market.types import RateLimited
from steamfolio.rates import compute_rates, convert
from steamfolio.settings import Settings

log = logging.getLogger(__name__)

# Столько отказов подряд — признак блокировки, дальше не мучаем Steam.
MAX_CONSECUTIVE_FAILURES = 5
# Сбор раз в 6 часов (+ случайная задержка и время самого сбора): цена старше — устарела.
STALE_AFTER = timedelta(hours=7)


@dataclass(frozen=True)
class Target:
    market_hash_name: str
    currencies: tuple[Currency, ...]


def targets(conn: sqlite3.Connection) -> list[Target]:
    """Предметы портфеля и ордеров — в валютах их строк и в USD; tracked_items — в основных валютах."""
    needed: dict[str, set[Currency]] = {}
    open_items: set[str] = set()
    order_items: set[str] = set()
    tracked_count = 0
    for (portfolio_id,) in conn.execute("SELECT id FROM portfolios").fetchall():
        rows = conn.execute("SELECT * FROM operations WHERE portfolio_id = ?", (portfolio_id,)).fetchall()
        ledger = replay([Op.from_row(r) for r in rows])
        orders = conn.execute("SELECT market_hash_name, currency FROM orders WHERE portfolio_id = ?", (portfolio_id,)).fetchall()
        open_items.update(p.key.market_hash_name for p in ledger.open_positions)
        order_items.update(o["market_hash_name"] for o in orders)
        for item, currency in [(p.key.market_hash_name, p.key.currency) for p in ledger.open_positions] + [
            (o["market_hash_name"], Currency(o["currency"])) for o in orders
        ]:
            needed.setdefault(item, set()).update((currency, Currency.USD))
    for (item,) in conn.execute("SELECT market_hash_name FROM tracked_items ORDER BY rowid").fetchall():
        tracked_count += 1
        needed.setdefault(item, set()).update(MAIN_CURRENCIES)
    log.info("Очередь цен: предметов в позициях %d, в ордерах %d, явных отслеживаемых %d; всего %d предметов, %d пар предмет/валюта",
             len(open_items), len(order_items), tracked_count, len(needed), sum(len(c) for c in needed.values()))
    return [
        Target(item, tuple(c for c in USER_CURRENCIES if c in currencies)) for item, currencies in needed.items()
    ]


def latest_rates(conn: sqlite3.Connection) -> dict[Currency, float]:
    rows = conn.execute(
        """SELECT currency, rate FROM fx_snapshots f
           WHERE taken_at = (SELECT MAX(taken_at) FROM fx_snapshots WHERE currency = f.currency)"""
    ).fetchall()
    return {Currency(row[0]): row[1] for row in rows}


def run(conn: sqlite3.Connection, market: Market, settings: Settings) -> int:
    with conn:
        run_id = conn.execute(
            "INSERT INTO collector_runs (started_at, status) VALUES (?, 'running')", (utcnow(),)
        ).lastrowid
    problems: list[str] = []
    try:
        rates_ok = _collect_rates(conn, market, settings, run_id, problems)
        total, ok = _collect_prices(conn, market, run_id, problems)
    except Exception as e:
        _finish(conn, run_id, "failed", 0, 0, False, problems + [f"сбой: {e!r}"])
        raise
    if ok == 0 and total > 0:
        status = "failed"
    elif ok < total or not rates_ok:
        status = "partial"
    else:
        status = "ok"
    _finish(conn, run_id, status, total, ok, rates_ok, problems)
    log.info("Запуск %d: %s, цен %d/%d, курсы %s", run_id, status, ok, total, "есть" if rates_ok else "НЕТ")
    return run_id


def run_on_demand(conn: sqlite3.Connection, market: Market, wanted: list[Target]) -> int:
    """Цены только что внесённых предметов — не дожидаясь планового сбора. Курсы не снимает."""
    with conn:
        run_id = conn.execute(
            "INSERT INTO collector_runs (started_at, status, kind) VALUES (?, 'running', 'on_demand')", (utcnow(),)
        ).lastrowid
    problems: list[str] = []
    try:
        total, ok = _collect_prices(conn, market, run_id, problems, wanted)
    except Exception as e:
        _finish(conn, run_id, "failed", 0, 0, False, problems + [f"сбой: {e!r}"])
        raise
    _finish(conn, run_id, "ok" if ok == total else "partial" if ok else "failed", total, ok, False, problems)
    return run_id


def stale_targets(conn: sqlite3.Connection, max_age: timedelta = STALE_AFTER, limit: int = 10) -> list[Target]:
    """Предметы портфеля и ордеров, у которых цены нет или она старше max_age (например, позиция вернулась
    в портфель после удаления продажи или отката, а плановые сборы её пропускали)."""
    border = (datetime.now(UTC) - max_age).isoformat(timespec="seconds")
    result = []
    for target in targets(conn):
        stale = tuple(
            c for c in target.currencies
            if (conn.execute(
                "SELECT MAX(taken_at) FROM price_snapshots WHERE market_hash_name = ? AND currency = ?",
                (target.market_hash_name, int(c)),
            ).fetchone()[0] or "") < border
        )
        if stale:
            result.append(Target(target.market_hash_name, stale))
    return result[:limit]


def missing_prices(conn: sqlite3.Connection, item: str, currency: Currency) -> Target | None:
    """Что снять сразу для нового предмета: валюта строки и USD, если по ним ещё нет ни одного снимка."""
    missing = tuple(
        c for c in USER_CURRENCIES if c in (currency, Currency.USD) and conn.execute(
            "SELECT 1 FROM price_snapshots WHERE market_hash_name = ? AND currency = ? LIMIT 1", (item, int(c))
        ).fetchone() is None
    )
    return Target(item, missing) if missing else None


def _collect_rates(conn: sqlite3.Connection, market: Market, settings: Settings, run_id: int, problems: list[str]) -> bool:
    """Сначала один запрос к источнику Steam FX, затем ограниченный прямой сбор как резерв."""
    try:
        batch = fetch_marketdb_rates()
        at = batch.observed_at.isoformat(timespec="seconds")
        newest = conn.execute("SELECT MAX(taken_at) FROM fx_snapshots").fetchone()[0]
        if newest and at < newest:
            raise MarketError("MarketDB: подтверждение старше доступных снимков")
        with conn:
            conn.execute("INSERT INTO fx_run_sources VALUES (?, 'marketdb', ?)",
                         (run_id, batch.effective_at.isoformat(timespec="seconds")))
            conn.executemany(
                "INSERT INTO fx_snapshots (run_id, taken_at, currency, rate, samples, spread_pct) VALUES (?, ?, ?, ?, 0, 0)",
                [(run_id, at, int(c), batch.rates[c]) for c in RATE_CURRENCIES],
            )
        for c in RATE_CURRENCIES:
            log.info("Курс %s: %.4f (MarketDB, проверен %s)", c.name, batch.rates[c], at)
        return True
    except MarketError as exc:
        problems.append(str(exc))
        log.warning("%s; пробуем прямой сбор Steam", exc)
    return _collect_item_rates(conn, market, settings, run_id, problems)


def _collect_item_rates(conn: sqlite3.Connection, market: Market, settings: Settings, run_id: int, problems: list[str]) -> bool:
    # Курсы — для всех валют Steam: вкладка «Курс валют», пересчёт цен в USD и запасной путь Market Beta.
    currencies = RATE_CURRENCIES
    prices: dict[str, dict[Currency, int | None]] = {}
    min_usd_minor = round(settings.min_rate_item_usd * 100)
    for name in settings.rate_items:
        prices[name] = {}
        # Сначала USD: не запрашиваем десятки валют для предмета без лотов
        # или ниже порога точности вычисляемого курса.
        try:
            usd = market.rate_price(name, Currency.USD)
        except RateLimited as e:
            problems.append(f"Сбор курсов Steam остановлен: {e}")
            break
        except MarketError as e:
            problems.append(f"курс, {name} USD: {e}")
            continue
        prices[name][Currency.USD] = usd
        if not usd or usd < min_usd_minor:
            continue
        limited = False
        for currency in currencies:
            try:
                prices[name][currency] = market.rate_price(name, currency)
            except RateLimited as e:
                problems.append(f"Сбор курсов Steam остановлен: {e}")
                limited = True
                break
            except MarketError as e:
                problems.append(f"курс, {name} {currency.name}: {e}")
        if limited:
            break
        # Нет смысла снимать оставшиеся дорогие предметы, когда для каждой валюты уже есть минимум.
        if all(sum(bool(row.get(c)) for row in prices.values()) >= settings.min_rate_samples for c in currencies):
            break
    rates, rate_problems = compute_rates(
        prices, currencies, min_usd_minor, settings.min_rate_samples
    )
    problems.extend(rate_problems)
    now = utcnow()
    with conn:
        conn.executemany(
            "INSERT INTO fx_samples (run_id, market_hash_name, currency, lowest_sell) VALUES (?, ?, ?, ?)",
            [(run_id, name, int(c), price) for name, by_c in prices.items() for c, price in by_c.items()],
        )
        conn.executemany(
            "INSERT INTO fx_snapshots (run_id, taken_at, currency, rate, samples, spread_pct) VALUES (?, ?, ?, ?, ?, ?)",
            [(run_id, now, int(r.currency), r.rate, r.samples, r.spread_pct) for r in rates.values()]
            if len(rates) == len(currencies) else [],
        )
    if len(rates) != len(currencies):
        problems.append(f"Неполный набор {len(rates)}/{len(currencies)} не опубликован; предыдущие курсы сохранены")
        return False
    for r in rates.values():
        log.info("Курс %s: %.4f (предметов %d, разброс %.2f%%)", r.currency.name, r.rate, r.samples, r.spread_pct)
    return len(rates) == len(currencies)


def _collect_prices(
    conn: sqlite3.Connection, market: Market, run_id: int, problems: list[str], wanted: list[Target] | None = None
) -> tuple[int, int]:
    rates = latest_rates(conn)
    total = ok = consecutive_failures = 0
    limited = False
    for target in targets(conn) if wanted is None else wanted:
        for currency in target.currencies:
            total += 1
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                continue
            try:
                quote = market.quote(target.market_hash_name, currency)
            except RateLimited as e:
                limited = True
                consecutive_failures = MAX_CONSECUTIVE_FAILURES
                problems.append(f"Сбор цен остановлен: {e}")
                continue
            except MarketError as e:
                consecutive_failures += 1
                problems.append(f"{target.market_hash_name} {currency.name}: {e}")
                continue
            best_buy, lowest_sell, source = quote.best_buy, quote.lowest_sell, quote.source
            if quote.currency != currency:
                known = {Currency.USD, *rates}
                if quote.currency not in known or currency not in known:
                    consecutive_failures += 1
                    problems.append(f"{target.market_hash_name} {currency.name}: нет курса для пересчёта")
                    continue
                best_buy = convert(best_buy, quote.currency, currency, rates)
                lowest_sell = convert(lowest_sell, quote.currency, currency, rates)
                source = f"{source}_converted"
            consecutive_failures = 0
            ok += 1
            with conn:
                conn.execute(
                    """INSERT INTO price_snapshots
                       (run_id, taken_at, market_hash_name, currency, best_buy, lowest_sell, source)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, utcnow(), target.market_hash_name, int(currency), best_buy, lowest_sell, source),
                )
    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES and not limited:
        problems.append(f"{MAX_CONSECUTIVE_FAILURES} отказов подряд — запуск прерван (возможна блокировка IP)")
    return total, ok


def _finish(
    conn: sqlite3.Connection, run_id: int, status: str, total: int, ok: int, rates_ok: bool, problems: list[str]
) -> None:
    with conn:
        conn.execute(
            """UPDATE collector_runs SET finished_at = ?, status = ?, quotes_total = ?, quotes_ok = ?,
               rates_ok = ?, error = ? WHERE id = ?""",
            (utcnow(), status, total, ok, int(rates_ok), "\n".join(problems) or None, run_id),
        )
