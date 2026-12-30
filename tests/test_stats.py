from datetime import UTC, date, datetime
from decimal import Decimal

from steamfolio import catalog, stats
from steamfolio.currencies import Currency
from steamfolio.fx import parse_cbr_dynamic
from steamfolio.ledger import replay

RUB, USD = Currency.RUB, Currency.USD
CASE, AK = "Kilowatt Case", "AK-47 | Redline (Field-Tested)"
D = date.fromisoformat


def run_with_prices(conn, finished_at, prices):
    """Плановый запуск сборщика с ценами {(предмет, валюта): лучший ордер}."""
    with conn:
        run = conn.execute(
            "INSERT INTO collector_runs (started_at, finished_at, status) VALUES (?, ?, 'ok')", (finished_at, finished_at)
        ).lastrowid
        for (item, cur), price in prices.items():
            conn.execute(
                """INSERT INTO price_snapshots (run_id, taken_at, market_hash_name, currency, best_buy, lowest_sell, source)
                   VALUES (?, ?, ?, ?, ?, NULL, 'histogram')""",
                (run, finished_at, item, int(cur), price),
            )


def points(series):
    return [(datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="minutes"), y) for ms, y in series]


def test_series_value_and_invested(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-28"))  # $1.00 по курсу 80
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, USD): 12})
    journal.buy(CASE, acc, RUB, 10, 1600, D("2026-09-29"))  # ещё $2.00
    run_with_prices(conn, "2026-09-29T06:00:00+00:00", {(CASE, USD): 15})
    journal.sell(CASE, acc, RUB, 5, 2000, D("2026-09-30"))  # из первой строки: себестоимость проданного $0.50
    run_with_prices(conn, "2026-09-30T06:00:00+00:00", {(CASE, USD): 20})

    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 30, 6, tzinfo=UTC))
    assert s["launch"] == "2026-09-28"
    assert s["value_estimate"] == []
    assert [y for _, y in s["value"]] == [1.2, 3.0, 3.0]  # 10×12¢, 20×15¢, 15×20¢
    assert [y for _, y in s["invested"]] == [1.0, 3.0, 2.5]


def test_series_adds_current_point_after_last_run(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-27"))
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, USD): 12})
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-28"))  # сегодняшняя — видна сразу, в точке «сейчас»
    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 28, 9, tzinfo=UTC))
    # 27.09 — конец дня (до первого сбора), сбор сегодня утром — ещё без сегодняшней покупки, «сейчас» — с ней
    assert [y for _, y in s["invested"]] == [1.0, 1.0, 2.0]
    assert [y for _, y in s["value"]] == [1.2, 2.4]


def test_day_changes_go_to_last_point_of_that_day(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-27"))  # $1.00
    for hour in (0, 6, 12, 18):
        run_with_prices(conn, f"2026-09-28T{hour:02}:00:00+00:00", {(CASE, USD): 12})
    run_with_prices(conn, "2026-09-29T00:00:00+00:00", {(CASE, USD): 12})
    journal.buy(CASE, acc, RUB, 10, 1600, D("2026-09-28"))  # ещё $2.00 — внесена задним числом за 28.09
    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 29, 0, tzinfo=UTC))
    # 28.09 по МСК: сборы в 03, 09, 15, 21 — покупка дня только в последнем (21:00), дальше остаётся
    assert [y for _, y in s["invested"]] == [1.0, 1.0, 1.0, 1.0, 3.0, 3.0]


def test_series_starts_at_first_remaining_purchase(conn, journal, acc):
    # Ошибочная покупка 27.10 удалена — сборы цен до настоящей покупки 01.11 на график не попадают.
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-10-27"))
    run_with_prices(conn, "2026-10-28T06:00:00+00:00", {(CASE, USD): 12})
    journal.remove_position(CASE, acc, RUB)
    journal.buy(AK, acc, USD, 1, 300, D("2026-11-01"))
    run_with_prices(conn, "2026-11-01T06:00:00+00:00", {(AK, USD): 400})
    s = stats.series(conn, journal.ops(), now=datetime(2026, 11, 1, 6, tzinfo=UTC))
    assert points(s["invested"]) == [("2026-11-01T06:00+00:00", 3.0)] and [y for _, y in s["value"]] == [4.0]


def test_series_starts_at_first_purchase_even_if_sold(conn, journal, acc):
    # Первая покупка уже продана (закрытая позиция) — график всё равно начинается с неё.
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-10-27"))
    run_with_prices(conn, "2026-10-28T06:00:00+00:00", {(CASE, USD): 12})
    journal.sell(CASE, acc, RUB, 10, 1600, D("2026-10-29"))
    journal.buy(AK, acc, USD, 1, 300, D("2026-11-01"))
    run_with_prices(conn, "2026-11-01T06:00:00+00:00", {(AK, USD): 400})
    s = stats.series(conn, journal.ops(), now=datetime(2026, 11, 1, 6, tzinfo=UTC))
    # 27.10 — конец дня покупки (оценка до первого сбора цен), затем сборы 28.10 и 01.11
    assert points(s["invested"]) == [
        ("2026-10-27T20:59+00:00", 1.0), ("2026-10-28T06:00+00:00", 1.0), ("2026-11-01T06:00+00:00", 3.0)]


def test_removed_position_disappears_from_chart_history(conn, journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-01"))  # $1.00 — потом удалена целиком
    journal.buy(AK, acc, USD, 1, 300, D("2026-09-01"))
    journal.buy(CASE, acc2, RUB, 5, 800, D("2026-09-02"))  # $0.50 — другой аккаунт, остаётся
    journal.sell(AK, acc, USD, 1, 400, D("2026-09-05"))
    run_with_prices(conn, "2026-09-03T06:00:00+00:00", {})
    run_with_prices(conn, "2026-09-10T06:00:00+00:00", {})
    journal.remove_position(CASE, acc, RUB)
    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 10, 6, tzinfo=UTC))
    invested = dict(points(s["invested"]))
    # до удаления строка «кейс на 1-м аккаунте» уже не учитывается: только AK $3 и кейс на 2-м аккаунте $0.50
    assert invested["2026-09-03T06:00+00:00"] == 3.5
    assert invested["2026-09-10T06:00+00:00"] == 0.5
    assert all(y != 4.5 for _, y in s["invested"])


def test_partial_history_kept_when_part_was_sold_before_removal(journal, acc):
    from steamfolio.ledger import daily_holdings

    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-01"))
    journal.sell(CASE, acc, RUB, 4, 800, D("2026-09-05"))
    journal.remove_position(CASE, acc, RUB)  # удалены оставшиеся 6
    by_day = {day: state for day, state in daily_holdings(journal.ops())}
    first = by_day[D("2026-09-01")]
    (qty, cost_usd, cost), = first.values()
    assert qty == 4 and cost_usd == 40 and cost == 3200  # остались только проданные потом 4 шт. по $0.10 (8 ₽)
    assert by_day[D("2026-09-05")] == {}


def test_series_by_currency_only_that_currency_in_its_units(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-28"))  # 80 ₽ / $1.00
    journal.buy(AK, acc, USD, 1, 300, D("2026-09-28"))  # $3.00
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, RUB): 1000, (CASE, USD): 12, (AK, USD): 400})
    now = datetime(2026, 9, 28, 6, tzinfo=UTC)
    total = stats.series(conn, journal.ops(), now=now)
    rub = stats.series(conn, journal.ops(), now=now, currency=RUB)
    usd = stats.series(conn, journal.ops(), now=now, currency=USD)
    cny = stats.series(conn, journal.ops(), now=now, currency=Currency.CNY)
    assert (total["currency"], total["invested"][-1][1], total["value"][-1][1]) == ("USD", 4.0, 5.2)
    assert (rub["currency"], rub["invested"][-1][1], rub["value"][-1][1]) == ("RUB", 80.0, 100.0)  # 10 × 10 ₽
    assert (usd["invested"][-1][1], usd["value"][-1][1]) == (3.0, 4.0)
    assert cny["value"] == [] and cny["invested"] == []


def test_realized_profit_line(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 1000, D("2026-09-28"))  # 10 шт. по 10 ₽ ($0.125)
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, RUB): 900})
    journal.sell(CASE, acc, RUB, 10, 5000, D("2026-09-29"))  # по 50 ₽: прибыль 400 ₽ = $5.00
    run_with_prices(conn, "2026-09-29T06:00:00+00:00", {(CASE, RUB): 900})
    now = datetime(2026, 9, 29, 6, tzinfo=UTC)
    assert [y for _, y in stats.series(conn, journal.ops(), now=now)["profit"]] == [0.0, 5.0]
    assert [y for _, y in stats.series(conn, journal.ops(), now=now, currency=RUB)["profit"]] == [0.0, 400.0]
    assert [y for _, y in stats.series(conn, journal.ops(), now=now, currency=USD)["profit"]] == []


def test_currency_estimate_uses_cbr_rate_of_the_day(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2021-11-15"))
    with conn:
        conn.execute("INSERT INTO price_history VALUES (?, '2021-11-15', 30, 1)", (CASE,))
        conn.execute("INSERT OR REPLACE INTO fx_cbr VALUES ('2021-11-15', ?, '72.5')", (int(RUB),))
    run_with_prices(conn, "2021-11-17T06:00:00+00:00", {(CASE, RUB): 2000})
    s = stats.series(conn, journal.ops(), now=datetime(2021, 11, 17, 6, tzinfo=UTC), currency=RUB)
    # 15.11 и 16.11: 10 шт. × 30¢ × 72.5 = 217.50 ₽; затем стык со снимком 10 × 20 ₽
    assert [y for _, y in s["value_estimate"]] == [217.5, 217.5, 200.0]


def test_cache_cbr_rates_fills_history_range(conn):
    from steamfolio.history import cache_cbr_rates

    with conn:
        conn.executemany("INSERT INTO price_history VALUES (?, ?, 10, 1)", [(CASE, "2021-11-13"), (CASE, "2021-11-16")])
    calls = []

    def rub_rates(currency, start, end):
        calls.append(currency)
        return {D("2021-11-13"): {USD: Decimal(70), Currency.CNY: Decimal(11), Currency.UAH: Decimal("2.8")}[currency]}

    assert cache_cbr_rates(conn, rub_rates)
    rows = dict(conn.execute("SELECT currency || ' ' || date, rate FROM fx_cbr").fetchall())
    assert Decimal(rows[f"{int(RUB)} 2021-11-16"]) == 70  # выходные — последний известный курс
    assert Decimal(rows[f"{int(Currency.UAH)} 2021-11-13"]) == 25
    assert len(rows) == 4 * 3
    assert not cache_cbr_rates(conn, rub_rates)  # период уже покрыт — повторно не запрашиваем
    assert len(calls) == 3


def test_removal_does_not_erase_earlier_purchases(journal, acc):
    """Удалены штуки, купленные позже, — более ранняя покупка той же строки остаётся на графике."""
    from steamfolio.ledger import daily_holdings

    journal.buy(CASE, acc, RUB, 1200, 8000, D("2026-09-20"))
    journal.remove_position(CASE, acc, RUB)  # удалены эти 1200
    journal.buy(CASE, acc, RUB, 500, 8000, D("2026-09-01"))  # покупка, внесённая потом задним числом
    by_day = {day: {k.market_hash_name: v[0] for k, v in state.items()} for day, state in daily_holdings(journal.ops())}
    assert by_day == {D("2026-09-01"): {CASE: 500}}  # дня ошибочной покупки на графике нет вовсе


def test_removal_follows_transfer_to_source_account(journal, acc, acc2):
    from steamfolio.ledger import daily_holdings

    journal.buy(CASE, acc, RUB, 200, 8000, D("2026-09-02"))
    journal.transfer(CASE, acc, acc2, RUB, 100, D("2026-09-10"))
    journal.remove_position(CASE, acc2, RUB)  # перенесённые 100 — ошибочные
    journal.remove_position(CASE, acc, RUB)  # и оставшиеся 100
    assert daily_holdings(journal.ops()) == []  # на графике их не было никогда


def test_removal_erases_only_its_row(journal, acc):
    from steamfolio.ledger import daily_holdings

    journal.buy(CASE, acc, RUB, 500, 8000, D("2026-09-01"))  # остаётся
    sold = journal.buy(CASE, acc, RUB, 1200, 8000, D("2026-09-20"))
    journal.sell(sold, 1200, 8000, D("2026-09-25"))  # эту строку продали целиком
    removed = journal.buy(CASE, acc, RUB, 300, 8000, D("2026-09-26"))
    journal.remove_position(removed)  # удалена только эта строка
    by_day = {day: sum(v[0] for v in state.values()) for day, state in daily_holdings(journal.ops())}
    assert (by_day[D("2026-09-01")], by_day[D("2026-09-20")], by_day[D("2026-09-25")]) == (500, 1700, 500)
    assert D("2026-09-26") not in by_day  # удалённая покупка — как не было


def test_removed_rows_leave_nothing_on_chart(journal, acc):
    # 1200 внесены и удалены; потом задним числом внесены 500 и тоже удалены — на графике не остаётся ничего.
    from steamfolio.ledger import daily_holdings

    journal.buy(CASE, acc, RUB, 1200, 8000, D("2026-09-20"))
    journal.remove_position(CASE, acc, RUB)
    journal.buy(CASE, acc, RUB, 500, 8000, D("2026-09-01"))
    journal.remove_position(CASE, acc, RUB)
    journal.buy(AK, acc, USD, 3, 1000, D("2026-09-25"))
    assert [op.kind for op in journal.ops()] == ["buy"]
    assert [(day, {k.market_hash_name: v[0] for k, v in state.items()}) for day, state in daily_holdings(journal.ops())] \
        == [(D("2026-09-25"), {AK: 3})]


def test_series_estimate_before_launch_uses_history(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2021-11-15"))
    with conn:
        conn.executemany("INSERT INTO price_history VALUES (?, ?, ?, 1)",
                         [(CASE, "2021-11-15", 30), (CASE, "2021-11-17", 50)])
    run_with_prices(conn, "2021-11-18T06:00:00+00:00", {(CASE, USD): 40})
    s = stats.series(conn, journal.ops(), now=datetime(2021, 11, 18, 12, tzinfo=UTC))
    # 15.11 — 30¢, 16.11 — последнее известное (30¢), 17.11 — 50¢; затем стык со снимком
    assert [y for _, y in s["value_estimate"]] == [3.0, 3.0, 5.0, 4.0]
    assert s["value_estimate"][-1] == s["value"][0]


def test_series_falls_back_to_row_currency_and_zero(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 1, 800, D("2026-09-28"))
    journal.buy(AK, acc, RUB, 1, 8000, D("2026-09-28"))
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, RUB): 1600})
    with conn:
        conn.execute("INSERT INTO fx_snapshots VALUES (1, '2026-09-28T05:00:00+00:00', 5, 80.0, 5, 0)")
    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 28, 12, tzinfo=UTC))
    # кейс: 16 ₽ / 80 = $0.20; AK ни ордеров, ни истории продаж — 0 (не цена покупки)
    assert s["value"][0][1] == 0.2


def test_types_and_drilldown(conn, journal, acc):
    with conn:
        conn.executemany(
            "INSERT INTO items (market_hash_name, icon_url, auto_type, rarity, updated_at) VALUES (?, NULL, ?, ?, '')",
            [(CASE, catalog.CASES, None), (AK, catalog.WEAPONS, "Classified")],
        )
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-28"))
    journal.buy(AK, acc, USD, 1, 300, D("2026-09-28"))
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, USD): 10, (AK, USD): 300})
    result = stats.types(conn, replay(journal.ops()))
    assert result["total_usd"] == 4.0
    assert [(t["type"], t["value_usd"], t["share"]) for t in result["types"]] == [
        (catalog.WEAPONS, 3.0, 75.0), (catalog.CASES, 1.0, 25.0)]
    # у оружия — подкатегории по редкости с цветом площадки Steam; у кейсов подкатегорий нет
    weapons, cases = result["types"]
    assert [(s["subtype"], s["color"], s["share"]) for s in weapons["subtypes"]] == [("Засекреченное", "#d32ce6", 100.0)]
    assert weapons["items"][0]["subtype"] == "Засекреченное" and cases["subtypes"] is None
    catalog.set_type(conn, AK, catalog.GLOVES)  # перчатки — в категории «Ножи и перчатки»
    [gloves] = [t for t in stats.types(conn, replay(journal.ops()))["types"] if t["type"] == catalog.KNIVES_GLOVES]
    assert [s["subtype"] for s in gloves["subtypes"]] == [catalog.GLOVES]
    catalog.set_type(conn, AK, catalog.OTHER)
    assert stats.types(conn, replay(journal.ops()))["types"][0]["type"] == catalog.OTHER


def test_summary_and_best_operations(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 1, 100000, D("2026-01-10"))
    journal.sell(CASE, acc, RUB, 1, 200000, D("2026-04-10"))
    journal.buy(AK, acc, USD, 2, 1000, D("2026-01-10"))
    journal.sell(AK, acc, USD, 2, 1100, D("2026-02-10"))
    ledger = replay(journal.ops())
    s = stats.summary(conn, ledger)
    assert (s["total_invested_usd"], s["total_sold_usd"], s["total_profit_usd"]) == (32.5, 47.0, 14.5)
    best = {b["item"]: b for b in stats.best_operations(ledger, journal.ops())}
    assert best[CASE]["profit_pct"] == 100.0 and best[CASE]["profit_usd"] == 12.5 and best[CASE]["months"] == 3.0
    assert best[AK]["profit_pct"] == 10.0 and best[AK]["profit_usd"] == 2.0
    # 10% за 31 день — 117,74% годовых; дата покупки — для колонки перед датой продажи.
    assert best[AK]["first_buy_date"] == "2026-01-10" and best[AK]["days"] == 31 and best[AK]["annual_pct"] == 117.74
    assert best[CASE]["annual_pct"] == 405.56


def test_history_daily_usd_from_eur():
    from steamfolio.history import daily_usd

    def rub_rates(currency, start, end):  # ЦБ: $1 = 70 ₽, €1 = 80 ₽ (только 15.11, дальше — тот же курс)
        return {D("2021-11-15"): Decimal(70) if currency == USD else Decimal(80)}

    ts = lambda iso: int(datetime.fromisoformat(iso).timestamp())  # noqa: E731
    points = [
        (ts("2021-11-15T00:00:00+00:00"), 1.0, 10),
        (ts("2021-11-16T10:00:00+00:00"), 2.0, 1),  # почасовые точки — средневзвешенно по продажам
        (ts("2021-11-16T11:00:00+00:00"), 3.0, 3),
        (ts("2021-11-17T00:00:00+00:00"), 9.0, 1),  # уже день начала снимков — не нужен
    ]
    result = daily_usd(Currency.EUR, points, D("2021-11-17"), rub_rates)
    # €1 = 80/70 $ ⇒ 1 € → 114 ¢; 16.11: (2×1 + 3×3)/4 = 2.75 € → 314 ¢
    assert result == {D("2021-11-15"): 114, D("2021-11-16"): 314}


def test_items_needing_history(conn, journal, acc):
    from steamfolio.history import items_needing_history

    journal.buy(CASE, acc, RUB, 1, 100, D("2021-11-15"))
    journal.buy(AK, acc, RUB, 1, 100, D("2026-09-28"))
    assert items_needing_history(conn, journal.ops(), D("2026-09-27")) == [CASE]
    with conn:
        conn.execute("INSERT INTO price_history_fetched VALUES (?, '', 5, NULL)", (CASE,))
    assert items_needing_history(conn, journal.ops(), D("2026-09-27")) == []


def test_history_needed_for_purchase_before_first_snapshot(conn, journal, acc):
    # Сборы идут с 27.09, а AK внесён задним числом за 01.10 и впервые снят только 05.10.
    from steamfolio.history import items_needing_history

    journal.buy(AK, acc, RUB, 1, 100, D("2026-10-01"))
    run_with_prices(conn, "2026-10-05T06:00:00+00:00", {(AK, USD): 400})
    assert items_needing_history(conn, journal.ops(), D("2026-09-27")) == [AK]
    # уже загружена, но только до начала сборов (старое правило) — до снимка 05.10 не хватает, загрузить заново
    with conn:
        conn.execute("INSERT INTO price_history_fetched VALUES (?, '', 1, NULL)", (AK,))
        conn.execute("INSERT INTO price_history (market_hash_name, day, price_usd, volume) VALUES (?, '2026-09-26', 350, NULL)", (AK,))
    assert items_needing_history(conn, journal.ops(), D("2026-09-27")) == [AK]
    with conn:
        conn.execute("INSERT INTO price_history (market_hash_name, day, price_usd, volume) VALUES (?, '2026-10-04', 360, NULL)", (AK,))
    assert items_needing_history(conn, journal.ops(), D("2026-09-27")) == []


def test_point_without_snapshot_valued_by_sales_history(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-27"))  # $1.00
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, USD): 12})
    journal.buy(AK, acc, USD, 2, 300, D("2026-09-28"))  # внесена позже, в сбор 28.09 AK не снимался
    run_with_prices(conn, "2026-09-29T06:00:00+00:00", {(CASE, USD): 12, (AK, USD): 400})
    with conn:
        conn.execute("INSERT INTO price_history (market_hash_name, day, price_usd, volume) VALUES (?, '2026-09-28', 350, NULL)", (AK,))
    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 29, 6, tzinfo=UTC))
    # 28.09: кейс 10×12¢ + AK 2×$3.50 по истории продаж (а не по цене покупки $3.00); 29.09 — по снимку $4.00
    assert [y for _, y in s["value"]] == [8.2, 9.2]


def test_parse_cbr_dynamic():
    xml = """<?xml version="1.0" encoding="windows-1251"?><ValCurs ID="R01239">
      <Record Date="13.11.2021" Id="R01239"><Nominal>1</Nominal><Value>82,3876</Value></Record>
      <Record Date="16.11.2021" Id="R01239"><Nominal>1</Nominal><Value>82,0000</Value></Record></ValCurs>""".encode("cp1251")
    assert parse_cbr_dynamic(xml) == {D("2021-11-13"): Decimal("82.3876"), D("2021-11-16"): Decimal("82.0000")}


def test_total_and_total_plus_and_external_line(conn, journal, acc):
    """Total — только купленное в Steam; Total+ — и с маркетов: вложено 0, без цены — 0."""
    journal.buy(CASE, acc, RUB, 10, 800, D("2026-09-28"))  # $1.00
    journal.buy(CASE, acc, RUB, 5, 10000, D("2026-09-28"), market="buff163", deal_currency=Currency.CNY)  # 500 ¥
    journal.buy(AK, acc, RUB, 1, 50000, D("2026-09-28"), market="csfloat", deal_currency=USD)  # $500, цены нет
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, USD): 12})
    now = datetime(2026, 9, 28, 6, tzinfo=UTC)
    total = stats.series(conn, journal.ops(), now=now)
    plus = stats.series(conn, journal.ops(), now=now, plus=True)
    assert [y for _, y in total["value"]] == [1.2] and [y for _, y in total["invested"]] == [1.0]
    assert [y for _, y in plus["value"]] == [1.8] and [y for _, y in plus["invested"]] == [1.0]
    assert plus["plus"] is True and total["plus"] is False
    assert [c["code"] for c in stats.chart_currencies(replay(journal.ops()))] == ["RUB"]

    lot = next(op.id for op in journal.ops() if op.market == "buff163")
    journal.sell(lot, 5, 200, D("2026-09-29"), market="buff163", deal_currency=USD)  # 5 × $2 = +$10
    ext = stats.external_series(journal.ops(), now=datetime(2026, 9, 30, tzinfo=UTC))
    # 28.09: −500 ¥ по ЦБ 8 = −$62.50 и −$500; 29.09: +$10
    assert [y for _, y in ext["points"]] == [-562.5, -552.5, -552.5]
    assert [c["code"] for c in ext["currencies"]] == ["USD", "CNY"]
    cny = stats.external_series(journal.ops(), currency=Currency.CNY, now=datetime(2026, 9, 30, tzinfo=UTC))
    assert [y for _, y in cny["points"]] == [-500.0, -500.0]
    # «Лучшие операции» — только внутри контура; сводка — внешний баланс
    assert [s["sale_market"] for s in stats.best_operations(replay(journal.ops()), journal.ops())] == ["buff163"]
    summary = stats.summary(conn, replay(journal.ops()))
    assert (summary["ext_invested_usd"], summary["ext_sold_usd"], summary["ext_balance_usd"]) == (562.5, 10.0, -552.5)
    assert summary["invested_usd"] == 1.0


def test_series_item_without_orders_is_zero_after_tracking_starts(conn, journal, acc):
    """До первого снимка цены предмета — оценка по истории продаж; после — только по ордерам, нет ордеров — 0."""
    journal.buy(AK, acc, RUB, 2, 8000, D("2026-09-27"))
    with conn:
        conn.execute("INSERT INTO price_history VALUES (?, '2026-09-27', 300, 1)", (AK,))
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(CASE, USD): 10})  # AK ещё не снимали
    run_with_prices(conn, "2026-09-29T06:00:00+00:00", {(AK, USD): None})  # снимали, ордеров нет
    s = stats.series(conn, journal.ops(), now=datetime(2026, 9, 29, 6, tzinfo=UTC))
    assert [y for _, y in s["value"]] == [6.0, 0.0]
    assert [y for _, y in s["value_estimate"]][0] == 6.0  # 27.09, до сбора цен — по истории продаж
    assert {y for _, y in s["invested"]} == {2.0}  # вложено не меняется

def test_series_confirmed_empty_orderbook_replaces_old_price(conn, journal, acc):
    journal.buy(AK, acc, USD, 2, 800, D("2026-09-27"))
    run_with_prices(conn, "2026-09-28T06:00:00+00:00", {(AK, USD): 1000})
    run_with_prices(conn, "2026-09-29T06:00:00+00:00", {(AK, USD): None})
    # Следующий запрос AK не удался: нет нового снимка. Сохраняется последнее подтверждённое отсутствие ордеров.
    run_with_prices(conn, "2026-09-30T06:00:00+00:00", {(CASE, USD): 10})
    now = datetime(2026, 9, 30, 6, tzinfo=UTC)
    for currency in [None, USD]:
        s = stats.series(conn, journal.ops(), now=now, currency=currency)
        assert [y for _, y in s["value"]] == [20.0, 0.0, 0.0]
    summary = stats.summary(conn, replay(journal.ops()))
    assert summary["value_usd"] == 0 and summary["unpriced"] == 1


def test_series_currency_fallback_only_until_first_snapshot(conn, journal, acc):
    journal.buy(AK, acc, RUB, 1, 8000, D("2026-09-27"))
    t1 = "2026-09-28T06:00:00+00:00"
    run_with_prices(conn, t1, {(AK, RUB): 80000})
    with conn:
        run = conn.execute("SELECT id FROM collector_runs WHERE finished_at=?", (t1,)).fetchone()[0]
        conn.execute("INSERT INTO fx_snapshots VALUES (?, ?, ?, 80, 0, 0)", (run, t1, int(RUB)))
    # USD до первого снимка: допустима оценка по местной котировке; затем явное отсутствие ордера — 0.
    run_with_prices(conn, "2026-09-29T06:00:00+00:00", {(AK, USD): None})
    now = datetime(2026, 9, 29, 6, tzinfo=UTC)
    s = stats.series(conn, journal.ops(), now=now)
    assert [y for _, y in s["value"]] == [10.0, 0.0]
    summary = stats.summary(conn, replay(journal.ops()))
    assert summary["value_usd"] == 0 and summary["unpriced"] == 1
    # В RUB пустой снимок также должен перебить предыдущую цену, даже при положительном снимке USD.
    run_with_prices(conn, "2026-09-30T06:00:00+00:00", {(AK, USD): 1000, (AK, RUB): None})
    now = datetime(2026, 9, 30, 6, tzinfo=UTC)
    s = stats.series(conn, journal.ops(), now=now, currency=RUB)
    assert [y for _, y in s["value"]] == [800.0, 800.0, 0.0]
