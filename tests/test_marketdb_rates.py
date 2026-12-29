from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from steamfolio import collector, views
from steamfolio.currencies import Currency, RATE_CURRENCIES
from steamfolio.fx import FxResolver
from steamfolio.market.http import SteamHttp, retry_after
from steamfolio.market.marketdb_rates import fetch_marketdb_rates, parse_marketdb_rates, URL
from steamfolio.market.types import MarketError, RateLimited
from steamfolio.settings import load_settings

NOW = datetime(2026, 12, 29, 19, 0, tzinfo=UTC)
OBSERVED = NOW - timedelta(hours=2)
EFFECTIVE = NOW - timedelta(hours=21)


def payload():
    rate_values = {Currency.USD: 1.0, Currency.RUB: 82.564, Currency.CNY: 6.707, Currency.UAH: 45.083}
    return {"base": "USD", "timestamp": int(EFFECTIVE.timestamp() * 1000),
            "last_checked": int(OBSERVED.timestamp() * 1000),
            "rates": [{"code": c.name, "currency_id": int(c), "market_id": 2000 + int(c),
                       "rate": rate_values.get(c, 2.0)} for c in Currency]}


def start(conn, when=NOW):
    with conn:
        return conn.execute("INSERT INTO collector_runs(started_at, status) VALUES (?, 'running')",
                            (when.isoformat(),)).lastrowid


def seed(conn):
    old = start(conn, NOW - timedelta(days=26))
    with conn:
        conn.executemany("INSERT INTO fx_snapshots VALUES (?, ?, ?, 80, 3, 0)",
                         [(old, (NOW - timedelta(days=26)).isoformat(), int(c)) for c in RATE_CURRENCIES])
    return old


def test_marketdb_contract():
    result = parse_marketdb_rates(payload(), NOW)
    assert len(result.rates) == 39 and result.rates[Currency.USD] == 1
    assert result.rates[Currency.RUB] == 82.564 and result.rates[Currency.CNY] == 6.707
    assert result.observed_at == OBSERVED and result.effective_at == EFFECTIVE


@pytest.mark.parametrize("problem", ["base", "missing", "zero", "bad_usd", "wrong_id", "duplicate", "nan", "stale", "future", "no_check", "wrong_order", "bool"])
def test_marketdb_rejects_bad_sets(problem):
    data = payload()
    if problem == "base": data["base"] = "EUR"
    if problem == "missing": data["rates"].pop()
    if problem == "zero": data["rates"][4]["rate"] = 0
    if problem == "bad_usd": data["rates"][0]["rate"] = 2
    if problem == "wrong_id": data["rates"][4]["currency_id"] = 1
    if problem == "duplicate": data["rates"].append(data["rates"][4])
    if problem == "nan": data["rates"][4]["rate"] = float("nan")
    if problem == "stale":
        data["timestamp"] = int((NOW - timedelta(days=3)).timestamp() * 1000)
        data["last_checked"] = int((NOW - timedelta(days=2)).timestamp() * 1000)
    if problem == "future": data["last_checked"] = int((NOW + timedelta(hours=1)).timestamp() * 1000)
    if problem == "no_check": data["last_checked"] = None
    if problem == "wrong_order": data["timestamp"] = int(NOW.timestamp() * 1000)
    if problem == "bool": data["rates"][0]["rate"] = True
    with pytest.raises(MarketError):
        parse_marketdb_rates(data, NOW)


def test_provider_called_once_on_429(monkeypatch):
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        return httpx.Response(429, request=httpx.Request("GET", url), headers={"Retry-After": "600"})
    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(MarketError, match="429"):
        fetch_marketdb_rates()
    assert calls == [URL]


def test_provider_full_publication_preserves_history(conn, monkeypatch):
    old = seed(conn)
    run = start(conn)
    batch = parse_marketdb_rates(payload(), NOW)
    monkeypatch.setattr(collector, "fetch_marketdb_rates", lambda: batch)
    assert collector._collect_rates(conn, object(), load_settings(), run, [])  # no Steam lot calls
    assert conn.execute("SELECT COUNT(*) FROM fx_snapshots WHERE run_id = ?", (run,)).fetchone()[0] == 38
    assert conn.execute("SELECT COUNT(*) FROM fx_samples WHERE run_id = ?", (run,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM fx_snapshots WHERE run_id = ? AND rate=80", (old,)).fetchone()[0] == 38
    view = views.steam_rates(conn)
    assert view["taken_at"] == OBSERVED.isoformat() and view["effective_at"] == EFFECTIVE.isoformat()
    assert view["source"] == "marketdb" and len(view["rates"]) == 38
    assert view["rates"][0]["samples"] is None and view["items"] == []
    assert FxResolver(conn).steam_snapshot(Currency.RUB, NOW.date())["provider"] == "marketdb"
    assert collector.latest_rates(conn)[Currency.RUB] == 82.564


def test_throttled_fallback_keeps_old_set(conn, monkeypatch):
    old = seed(conn)
    run = start(conn)
    def unavailable(): raise MarketError("MarketDB unavailable")
    monkeypatch.setattr(collector, "fetch_marketdb_rates", unavailable)
    calls = []
    class Limited:
        def rate_price(self, name, currency):
            calls.append((name, currency))
            raise RateLimited(600)
    problems = []
    assert not collector._collect_rates(conn, Limited(), load_settings(), run, problems)
    assert len(calls) == 1 and calls[0][1] == Currency.USD
    assert conn.execute("SELECT COUNT(*) FROM fx_snapshots WHERE run_id = ?", (run,)).fetchone()[0] == 0
    assert views.steam_rates(conn)["taken_at"] == (NOW - timedelta(days=26)).isoformat()
    assert len(views.steam_rates(conn)["rates"]) == 38
    assert any("429" in message for message in problems)


def test_partial_direct_sample_does_not_replace_table(conn, monkeypatch):
    seed(conn)
    run = start(conn)
    monkeypatch.setattr(collector, "RATE_CURRENCIES", (Currency.RUB, Currency.EUR))
    settings = replace(load_settings(), rate_items=("a", "b", "c"), min_rate_samples=3)
    class Partial:
        def rate_price(self, name, currency):
            return {Currency.USD: 100000, Currency.RUB: 8200000, Currency.EUR: None}[currency]
    assert not collector._collect_item_rates(conn, Partial(), settings, run, [])
    assert conn.execute("SELECT COUNT(*) FROM fx_samples WHERE run_id=?", (run,)).fetchone()[0] == 9
    assert len(views.steam_rates(conn)["rates"]) == 38


def test_marketdb_older_confirmation_does_not_overwrite(conn, monkeypatch):
    new = start(conn)
    with conn:
        conn.execute("INSERT INTO fx_snapshots VALUES (?, ?, ?, 83, 3, 0)", (new, NOW.isoformat(), int(Currency.RUB)))
    run = start(conn)
    monkeypatch.setattr(collector, "fetch_marketdb_rates", lambda: parse_marketdb_rates(payload(), NOW))
    class Limited:
        def rate_price(self, name, currency): raise RateLimited(60)
    assert not collector._collect_rates(conn, Limited(), load_settings(), run, [])
    assert collector.latest_rates(conn)[Currency.RUB] == 83


def test_http_retry_after_blocks_requests_without_repeated_calls(monkeypatch):
    client = SteamHttp(0)
    calls = []
    def respond(request):
        calls.append(request.url)
        return httpx.Response(429, headers={"Retry-After": "600"})
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(RateLimited) as caught:
            client.get_json("https://steamcommunity.com/market/priceoverview/", {}, retry=False)
        assert caught.value.retry_after == 600
        with pytest.raises(RateLimited):
            client.get_json("https://steamcommunity.com/market/orderbook", {})
        assert len(calls) == 1
    finally:
        client.close()
    assert retry_after(None) == 60 and retry_after("nonsense") == 60
