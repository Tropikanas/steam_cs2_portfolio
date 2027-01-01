from datetime import UTC, date, datetime, timedelta

import pytest

from steamfolio import catalog, views
from steamfolio.currencies import Currency

RUB, USD = Currency.RUB, Currency.USD
CASE = "Kilowatt Case"
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
NO_EXTERNAL = {"ext_invested_usd": 0.0, "ext_sold_usd": 0.0, "ext_balance_usd": 0.0}  # сделок на маркетах нет


def snapshot(conn, item, currency, best_buy, when, rate=None):
    with conn:
        run = conn.execute("INSERT INTO collector_runs (started_at, finished_at, status) VALUES (?, ?, 'ok')",
                           (when.isoformat(), when.isoformat())).lastrowid
        conn.execute(
            """INSERT INTO price_snapshots (run_id, taken_at, market_hash_name, currency, best_buy, lowest_sell, source)
               VALUES (?, ?, ?, ?, ?, NULL, 'histogram')""",
            (run, when.isoformat(timespec="seconds"), item, int(currency), best_buy),
        )
        if rate:
            conn.execute("INSERT INTO fx_snapshots VALUES (?, ?, 5, ?, 5, 0)", (run, when.isoformat(timespec="seconds"), rate))


def test_classify():
    assert catalog.classify("crates.json", {"type": "Case"}) == catalog.CASES
    assert catalog.classify("crates.json", {"type": "Autograph Capsule"}) == catalog.CAPSULES
    assert catalog.classify("crates.json", {"type": "Souvenir"}) == catalog.SOUVENIRS
    assert catalog.classify("crates.json", {"type": "Music Kit Box"}) == catalog.OTHER
    assert catalog.classify("stickers.json", {"tournament": {"name": "Austin 2025"}}) == catalog.TOURNAMENT_STICKERS
    assert catalog.classify("stickers.json", {"crates": [{"name": "Operation Riptide Sticker Collection"}]}) == catalog.OPERATION_STICKERS
    assert catalog.classify("stickers.json", {"crates": [{"name": "Community Sticker Capsule 1"}]}) == catalog.OTHER_STICKERS
    for c in ("Broken Fang Sticker Collection", "Shattered Web Sticker Collection", "Riptide Surf Shop Sticker Collection",
              "Recoil Sticker Collection"):
        assert catalog.classify("stickers.json", {"collections": [{"name": c}]}) == catalog.OPERATION_STICKERS
    for c in catalog.ARMORY_COLLECTIONS:
        assert catalog.classify("stickers.json", {"crates": [{"name": c}]}) == catalog.ARMORY_STICKERS
    assert catalog.category(catalog.ARMORY_STICKERS) == catalog.STICKERS
    assert catalog.classify("stickers.json", {"crates": [{"name": "Sugarface Capsule"}]}) == catalog.OTHER_STICKERS
    assert catalog.classify("skins_not_grouped.json", {"category": {"name": "Gloves"}}) == catalog.GLOVES
    assert catalog.classify("skins_not_grouped.json", {"category": {"name": "Knives"}}) == catalog.KNIVES
    assert catalog.classify("skins_not_grouped.json", {"category": {"name": "Rifles"}}) == catalog.WEAPONS
    assert catalog.classify("agents.json", {}) == catalog.AGENTS
    assert catalog.classify("patches.json", {}) == catalog.PATCHES
    assert catalog.classify("keychains.json", {}) == catalog.OTHER
    [(_, _, kind, rarity)] = catalog.parse("agents.json", [{"name": "Agent X", "rarity": {"name": "Master"}}])
    assert (kind, rarity) == (catalog.AGENTS, "Master")
    # наградные наклейки, которых нет на площадке, в справочник не попадают
    assert list(catalog.parse("stickers.json", [{"name": "Sticker | Mirage (Gold)"}])) == []


def test_categories_and_subcategories():
    assert catalog.category(catalog.OPERATION_STICKERS) == catalog.STICKERS
    assert catalog.category(catalog.GLOVES) == catalog.KNIVES_GLOVES
    assert catalog.category(catalog.CASES) == catalog.CASES
    assert catalog.subcategory(catalog.CASES, None) is None
    assert catalog.subcategory(catalog.WEAPONS, "Classified")[:2] == ("Засекреченное", "#d32ce6")
    assert catalog.subcategory(catalog.AGENTS, "Distinguished")[:2] == ("Заслуженный", "#4b69ff")
    assert catalog.subcategory(catalog.WEAPONS, None)[0] == "Редкость неизвестна"
    assert catalog.subcategory(catalog.KNIVES, "Covert")[:2] == (catalog.KNIVES, None)


def test_search_prefers_prefix(conn):
    with conn:
        conn.executemany(
            "INSERT INTO items (market_hash_name, icon_url, auto_type, updated_at) VALUES (?, ?, ?, '')",
            [("Kilowatt Case", "x", catalog.CASES), ("Sticker | Kilowatt", "y", catalog.OTHER_STICKERS),
             ("Fever Case", "z", catalog.CASES)],
        )
    assert [i["name"] for i in catalog.search(conn, "kilo")] == ["Kilowatt Case", "Sticker | Kilowatt"]
    assert [i["name"] for i in catalog.search(conn, "case fev")] == ["Fever Case"]


def test_portfolio_row_prices_and_periods(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 10, 1000, date(2026, 10, 1))  # 10 ₽, курс 80
    snapshot(conn, CASE, RUB, 800, NOW - timedelta(days=30, hours=1))
    snapshot(conn, CASE, RUB, 1000, NOW - timedelta(days=7))
    snapshot(conn, CASE, RUB, 1200, NOW - timedelta(days=1, hours=1))
    snapshot(conn, CASE, RUB, 1500, NOW - timedelta(hours=2))
    snapshot(conn, CASE, USD, 20, NOW - timedelta(hours=2))
    data = views.portfolio(conn, journal.ledger(), now=NOW)
    [row] = data["rows"]
    assert row["quantity"] == 10
    assert row["avg_price"] == 10.0
    assert row["price"] == 15.0
    assert row["pct_avg"] == 50.0
    assert row["pct_1d"] == 25.0
    assert row["pct_7d"] == 50.0
    assert row["pct_30d"] == 87.5
    assert data["summary"] == {"invested_usd": 1.25, "value_usd": 2.0, "profit_usd": 0.75, "unpriced": 0, "unpriced_missing": 0, **NO_EXTERNAL}


def test_period_is_empty_without_old_enough_history(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 1, 1000, date(2026, 10, 1))
    snapshot(conn, CASE, RUB, 1500, NOW - timedelta(hours=2))
    [row] = views.portfolio(conn, journal.ledger(), now=NOW)["rows"]
    assert row["pct_1d"] is None and row["pct_7d"] is None and row["pct_30d"] is None


def test_periods_do_not_reuse_a_remote_snapshot(conn, journal, acc):
    item = "Recoil Case"
    journal.buy(item, acc, RUB, 1, 90, date(2026, 9, 1))
    snapshot(conn, item, RUB, 90, NOW - timedelta(days=40))
    snapshot(conn, item, RUB, 100, NOW - timedelta(hours=1))
    # Other currencies must not fill any baseline gap.
    for days in (1, 7, 30):
        snapshot(conn, item, USD, 90, NOW - timedelta(days=days))
    [row] = views.portfolio(conn, journal.ledger(), now=NOW)["rows"]
    assert row["price"] == 1.0
    assert [row[c] for c in views.PERIODS] == [None, None, None]


def test_equal_period_changes_with_actual_equal_baselines(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 1, 90, date(2026, 9, 1))
    for days in (1, 7, 30):
        snapshot(conn, CASE, RUB, 90, NOW - timedelta(days=days))
    snapshot(conn, CASE, RUB, 100, NOW - timedelta(hours=1))
    [row] = views.portfolio(conn, journal.ledger(), now=NOW)["rows"]
    assert [row[c] for c in views.PERIODS] == [11.11, 11.11, 11.11]


@pytest.mark.parametrize("offset, expected", [
    (-10801, None), (-10800, 90), (10800, 90), (10801, None),
])
def test_period_baseline_tolerance(conn, offset, expected):
    target = NOW - timedelta(days=1)
    snapshot(conn, CASE, RUB, 90, target + timedelta(seconds=offset))
    assert views.Prices(conn, NOW).at(CASE, RUB, target) == expected


def test_period_selects_nearest_not_latest_in_window(conn):
    target = NOW - timedelta(days=7)
    snapshot(conn, CASE, RUB, 90, target - timedelta(minutes=30))
    snapshot(conn, CASE, RUB, 80, target + timedelta(hours=2))
    assert views.Prices(conn, NOW).at(CASE, RUB, target) == 90
    # Prefer the newer observation on exact ties.
    snapshot(conn, CASE, RUB, 95, target + timedelta(minutes=30))
    assert views.Prices(conn, NOW).at(CASE, RUB, target) == 95


@pytest.mark.parametrize("empty", [None, 0])
def test_period_does_not_skip_nearest_empty_book(conn, journal, acc, empty):
    journal.buy(CASE, acc, RUB, 1, 90, date(2026, 9, 1))
    target = NOW - timedelta(days=1)
    snapshot(conn, CASE, RUB, 90, target - timedelta(hours=1))
    snapshot(conn, CASE, RUB, empty, target)
    snapshot(conn, CASE, RUB, 95, target + timedelta(hours=1))
    snapshot(conn, CASE, RUB, 100, NOW - timedelta(hours=1))
    [row] = views.portfolio(conn, journal.ledger(), now=NOW)["rows"]
    assert row["pct_1d"] is None


def test_collapse_accounts_weighted_average(conn, journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 1, 1000, date(2026, 10, 1))
    journal.buy(CASE, acc2, RUB, 3, 2000, date(2026, 10, 5))
    journal.buy(CASE, acc2, USD, 1, 50, date(2026, 10, 5))
    data = views.portfolio(conn, journal.ledger(), collapse=True, now=NOW)
    rows = {(r["currency"]): r for r in data["rows"]}
    assert len(data["rows"]) == 2  # валюты не схлопываются
    assert rows["RUB"]["quantity"] == 4
    assert rows["RUB"]["avg_price"] == 17.5
    assert rows["RUB"]["first_buy_date"] == "2026-10-01"
    assert {a["quantity"] for a in rows["RUB"]["accounts"]} == {1, 3}


def test_unpriced_item_valued_at_zero(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 2, 1000, date(2026, 10, 1))
    summary = views.portfolio(conn, journal.ledger(), now=NOW)["summary"]
    assert summary == {"invested_usd": 0.25, "value_usd": 0.0, "profit_usd": -0.25, "unpriced": 1, "unpriced_missing": 1, **NO_EXTERNAL}


def test_closed_positions_are_sales(conn, journal, acc):
    first = journal.buy(CASE, acc, RUB, 4, 1000, date(2026, 9, 1))  # 10 ₽
    second = journal.buy(CASE, acc, RUB, 4, 2000, date(2026, 9, 11))  # 20 ₽ — своя строка
    journal.sell(first, 4, 2000, date(2026, 10, 1))  # по 20 ₽: +100 %, 30 дней с 01.09
    journal.sell(second, 4, 2000, date(2026, 10, 1))  # по 20 ₽: 0 %, 20 дней с 11.09
    third = journal.buy(CASE, acc, RUB, 1, 1000, date(2026, 10, 2))
    journal.sell(third, 1, 1100, date(2026, 10, 2))  # в тот же день: +10 % за 1 день
    assert views.portfolio(conn, journal.ledger(), now=NOW)["rows"] == []
    rows = views.portfolio(conn, journal.ledger(), closed=True, now=NOW, ops=journal.ops())["rows"]
    got = [(r["lot_id"], r["quantity"], r["avg_price"], r["sale_price"], r["first_buy_date"], r["sale_date"], r["days"],
            r["profit_pct"], r["annual_pct"]) for r in rows]
    assert got == [
        (third, 1, 10.0, 11.0, "2026-10-02", "2026-10-02", 1, 10.0, 3650.0),
        (second, 4, 20.0, 20.0, "2026-09-11", "2026-10-01", 20, 0.0, 0.0),
        (first, 4, 10.0, 20.0, "2026-09-01", "2026-10-01", 30, 100.0, 1216.67),
    ]


def test_orders_view_outbid_and_reserved(conn, journal, acc):
    snapshot(conn, CASE, RUB, 1100, NOW - timedelta(hours=1), rate=80.0)
    journal.place_order(CASE, acc, RUB, 10, 1000)
    data = views.orders(conn, journal.orders())
    [row] = data["rows"]
    assert row["outbid"] is True
    assert row["total"] == 100.0
    assert data["summary"]["reserved_usd"] == pytest.approx(1.25)
