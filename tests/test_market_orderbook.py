"""Price collection regression: Market Beta, conversion, empty books and shared limits."""
from datetime import date
from decimal import Decimal
import json

import httpx
import pytest

from steamfolio import collector, db, views
from steamfolio.currencies import Currency
from steamfolio.market import Market
from steamfolio.market.http import SteamHttp, COOLDOWN_KEY
from steamfolio.market.sources import ORDERBOOK_URL, fetch_orderbook
from steamfolio.market.types import MarketError, RateLimited

USD, EUR, RUB, CNY = Currency.USD, Currency.EUR, Currency.RUB, Currency.CNY
CASE = "CS20 Case"


def body(**changes):
    # The current public Market Beta response has these count/price/currency fields.
    book = {"eCurrency": int(EUR), "cBuyOrders": 20, "amtMaxBuyOrder": 85,
            "cSellOrders": 50, "amtMinSellOrder": 94,
            "rgCompactBuyOrders": [], "rgCompactSellOrders": []}
    book.update(changes)
    return {"data": {"success": True, "data": book}}


def client(respond, conn=None):
    http = SteamHttp(0, backoff=(), conn=conn)
    http._client.close()
    http._client = httpx.Client(transport=httpx.MockTransport(respond))
    return http


def rate_seed(conn):
    at = db.utcnow()
    with conn:
        run = conn.execute("INSERT INTO collector_runs(started_at, status) VALUES (?, 'running')", (at,)).lastrowid
        for c, rate in ((EUR, .937), (RUB, 82.539), (CNY, 6.705)):
            conn.execute("INSERT INTO fx_snapshots VALUES (?, ?, ?, ?, 0, 0)", (run, at, int(c), rate))


def test_orderbook_is_primary_and_cached_across_currencies(conn, journal, acc, caplog):
    journal.buy(CASE, acc, RUB, 1, 1000, date(2026, 12, 1))
    journal.buy(CASE, acc, CNY, 1, 100, date(2026, 12, 1), market="buff163", deal_currency=CNY)
    rate_seed(conn)
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=body())
    http = client(respond, conn)
    try:
        caplog.set_level("INFO")
        targets = collector.targets(conn)
        assert len(targets) == 1 and set(targets[0].currencies) == {USD, RUB, CNY}
        assert "1 предметов, 3 пар предмет/валюта" in caplog.text
        run = collector.run_on_demand(conn, Market(conn, http), targets)
        [req] = calls
        assert str(req.url).startswith(ORDERBOOK_URL + "?")
        assert req.headers["x-valve-request-type"] == "queryAction"
        assert json.loads(req.url.params["qp"]) == [730, CASE]
        snapshots = {Currency(r["currency"]): (r["best_buy"], r["lowest_sell"], r["source"])
                     for r in conn.execute("SELECT * FROM price_snapshots WHERE run_id=?", (run,))}
        assert snapshots == {
            USD: (round(85/.937), round(94/.937), "orderbook_converted"),
            RUB: (round(85/.937*82.539), round(94/.937*82.539), "orderbook_converted"),
            CNY: (round(85/.937*6.705), round(94/.937*6.705), "orderbook_converted"),
        }
        data = views.portfolio(conn, journal.ledger())
        assert len(data["rows"]) == 2 and data["summary"]["unpriced"] == 0
        assert all(r["price"] is not None and r["price_source"] == "orderbook_converted" for r in data["rows"])
    finally:
        http.close()


@pytest.mark.parametrize("price", [0, "0", None, ""])
def test_empty_buy_side_has_explicit_zero_count(price):
    http = client(lambda _: httpx.Response(200, json=body(cBuyOrders=0, amtMaxBuyOrder=price)))
    try:
        q = fetch_orderbook(http, CASE)
        assert q.best_buy is None and q.lowest_sell == 94 and q.currency == EUR
    finally:
        http.close()


@pytest.mark.parametrize("issue", ["missing", "missing_count", "bad", "contradiction", "zero_with_orders", "bool", "fraction"])
def test_malformed_book_is_not_empty_and_retains_prior_snapshot(conn, journal, acc, issue):
    journal.buy(CASE, acc, USD, 1, 100, date(2026, 12, 1))
    rate_seed(conn)
    good = client(lambda _: httpx.Response(200, json=body(eCurrency=int(USD))))
    try:
        collector.run_on_demand(conn, Market(conn, good), collector.targets(conn))
    finally:
        good.close()
    bad = body()
    book = bad["data"]["data"]
    if issue == "missing": del book["amtMaxBuyOrder"]
    if issue == "missing_count": del book["cBuyOrders"]
    if issue == "bad": book["amtMaxBuyOrder"] = "unknown"
    if issue == "contradiction": book["cBuyOrders"] = 0
    if issue == "zero_with_orders": book["amtMaxBuyOrder"] = 0
    if issue == "bool": book["amtMaxBuyOrder"] = True
    if issue == "fraction": book["amtMaxBuyOrder"] = 1.5
    http = client(lambda _: httpx.Response(200, json=bad))
    try:
        with pytest.raises(MarketError, match="неожиданный формат"):
            fetch_orderbook(http, CASE)
        run = collector.run_on_demand(conn, Market(conn, http), collector.targets(conn))
        assert not conn.execute("SELECT 1 FROM price_snapshots WHERE run_id=?", (run,)).fetchone()
        assert views.portfolio(conn, journal.ledger())["rows"][0]["price"] == .85
    finally:
        http.close()


def test_explicit_empty_is_not_missing_quote(conn, journal, acc):
    journal.buy(CASE, acc, USD, 1, 100, date(2026, 12, 1))
    assert views.portfolio(conn, journal.ledger())["summary"]["unpriced_missing"] == 1
    http = client(lambda _: httpx.Response(200, json=body(eCurrency=int(USD), cBuyOrders=0,
                                                         amtMaxBuyOrder=0)))
    try:
        collector.run_on_demand(conn, Market(conn, http), collector.targets(conn))
        data = views.portfolio(conn, journal.ledger())
        assert data["rows"][0]["price"] is None and data["rows"][0]["price_at"]
        assert data["summary"]["unpriced"] == 1 and data["summary"]["unpriced_missing"] == 0
        assert data["summary"]["value_usd"] == 0
    finally:
        http.close()


def test_429_stops_all_quote_requests_and_is_shared_between_clients(conn, journal, acc):
    journal.buy(CASE, acc, RUB, 1, 100, date(2026, 12, 1))
    journal.buy("Kilowatt Case", acc, RUB, 1, 100, date(2026, 12, 1))
    calls = []
    def respond(req):
        calls.append(req.url)
        return httpx.Response(429, headers={"Retry-After": "600"})
    http = client(respond, conn)
    try:
        run = collector.run_on_demand(conn, Market(conn, http), collector.targets(conn))
        row = conn.execute("SELECT * FROM collector_runs WHERE id=?", (run,)).fetchone()
        assert (row["quotes_total"], row["quotes_ok"]) == (4, 0)
        assert "429" in row["error"] and "5 отказов" not in row["error"]
        assert len(calls) == 1 and calls[0].path == "/market/orderbook"
    finally:
        http.close()
    another = client(respond, conn)
    try:
        with pytest.raises(RateLimited):
            fetch_orderbook(another, CASE)
        assert len(calls) == 1
        db.set_setting(conn, COOLDOWN_KEY, 0)  # Simulate the deadline having elapsed.
        with pytest.raises(RateLimited):
            fetch_orderbook(another, CASE)
        assert len(calls) == 2
    finally:
        another.close()


def test_orders_distinguish_converted_comparison_from_native(conn, journal, acc):
    journal.place_order(CASE, acc, RUB, 1, 10000)
    at = db.utcnow()
    with conn:
        run = conn.execute("INSERT INTO collector_runs(started_at, status) VALUES (?, 'running')", (at,)).lastrowid
        conn.execute("""INSERT INTO price_snapshots
            (run_id, taken_at, market_hash_name, currency, best_buy, lowest_sell, source)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run, at, CASE, int(RUB), 10001, 10200, "orderbook_converted"))
    [row] = views.orders(conn, journal.orders())["rows"]
    assert row["outbid"] and row["market_source"] == "orderbook_converted" and not row["market_stale"]
    with conn:
        conn.execute("UPDATE price_snapshots SET taken_at = '2020-01-01T00:00:00+00:00'")
    [row] = views.orders(conn, journal.orders())["rows"]
    assert row["market_stale"]
