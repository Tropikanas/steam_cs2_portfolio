from dataclasses import replace

import pytest

from steamfolio import collector, db
from steamfolio.currencies import Currency
from steamfolio.market import Market
from steamfolio.market.rate_prices import PRICE_OVERVIEW_URL, fetch_rate_price, parse_lowest_price
from steamfolio.market.types import MarketError
from steamfolio.settings import load_settings


# Реальные форматы lowest_price, полученные от Steam priceoverview.
@pytest.mark.parametrize("code,value,minor", [
    ("USD", "$963.25", 96325),
    ("GBP", "£753.63", 75363),
    ("EUR", "899,99€", 89999),
    ("CHF", "CHF 832.25", 83225),
    ("RUB", "79060,33 руб.", 7906033),
    ("PLN", "3\xa0983,86 zł", 398386),
    ("BRL", "R$ 5.445,83", 544583),
    ("JPY", "¥ 156,042", 15604200),
    ("NOK", "9.590,85 kr", 959085),
    ("IDR", "Rp 17 765 405", 1776540500),
    ("MYR", "RM4,012.77", 401277),
    ("PHP", "P62,306.48", 6230648),
    ("SGD", "S$1,251.93", 125193),
    ("THB", "฿32,695.99", 3269599),
    ("VND", "25.058.500₫", 2505850000),
    ("KRW", "₩ 1,285,950", 128595000),
    ("TRY", "49.758,35 TL", 4975835),
    ("UAH", "43 321₴", 4332100),
    ("MXN", "Mex$ 19,179.87", 1917987),
    ("CAD", "CDN$ 1,382.25", 138225),
    ("AUD", "A$ 1,477.71", 147771),
    ("NZD", "NZ$ 1,787.01", 178701),
    ("CNY", "¥ 6,462.09", 646209),
    ("INR", "₹ 89,532", 8953200),
    ("INR", "₹ 1,23,456.78", 12345678),
    ("CLP", "CLP$ 979.769", 97976900),
    ("PEN", "S/.3,370.71", 337071),
    ("COP", "COL$ 3.268.212", 326821200),
    ("ZAR", "R 17 079.03", 1707903),
    ("HKD", "HK$ 7,556.12", 755612),
    ("TWD", "NT$ 31,823", 3182300),
    ("SAR", "3,616.70 SR", 361670),
    ("AED", "3,540.93 AED", 354093),
    ("ARS", "ARS$ 1.571.174,96", 157117496),
    ("ILS", "₪3,181.49", 318149),
    ("KZT", "441 271₸", 44127100),
    ("KWD", "298.95 KD", 29895),
    ("QAR", "3,522.05 QR", 352205),
    ("CRC", "₡427.980", 42798000),
    ("UYU", "$U39.994", 3999400),
])
def test_steam_price_formats(code, value, minor):
    assert parse_lowest_price(value, Currency[code]) == minor


@pytest.mark.parametrize("code,value", [
    ("RUB", "$963.25"), ("USD", "CDN$ 963.25"), ("USD", "963.25"),
    ("USD", "$0.00"), ("USD", "-$1.00"), ("USD", "$1,234,56"),
    ("USD", "$1.234.56"), ("USD", "$12,34,567.00"),
    ("VND", "-21.474.836,48₫"), ("EUR", "€1,234.5 USD"),
])
def test_invalid_or_wrong_currency_never_becomes_price(code, value):
    with pytest.raises(MarketError):
        parse_lowest_price(value, Currency[code])


class FakeHttp:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get_json(self, url, params, *, retry=True):
        assert retry is False
        self.calls.append((url, params))
        return self.response


def test_priceoverview_explicitly_requests_currency(conn):
    http = FakeHttp({"success": True, "lowest_price": "79060,33 руб.", "median_price": "123 руб."})
    assert Market(conn, http).rate_price("knife", Currency.RUB) == 7906033
    assert http.calls == [(PRICE_OVERVIEW_URL, {
        "appid": 730, "country": "US", "language": "english", "currency": 5, "market_hash_name": "knife",
    })]


def test_no_lots_does_not_use_median_price():
    assert fetch_rate_price(FakeHttp({"success": True, "median_price": "$999.99"}), "knife", Currency.USD) is None
    with pytest.raises(MarketError):
        fetch_rate_price(FakeHttp({"success": False}), "knife", Currency.USD)


def test_collect_rates_from_new_source_writes_fresh_snapshots(conn, monkeypatch):
    monkeypatch.setattr(collector, "RATE_CURRENCIES", (Currency.RUB, Currency.EUR))
    settings = replace(load_settings(), rate_items=("cheap", "no-lots", "a", "b", "c"),
                       min_rate_item_usd=500, min_rate_samples=3)
    calls = []

    class RateMarket:
        def rate_price(self, name, currency):
            calls.append((name, currency))
            usd = {"a": 100000, "b": 120000, "c": 90000, "cheap": 1000, "no-lots": None}[name]
            if currency == Currency.USD:
                return usd
            return round(usd * {Currency.RUB: 82, Currency.EUR: 0.9}[currency])

    with conn:
        old_run = conn.execute("INSERT INTO collector_runs(started_at, status) VALUES ('2026-12-03T00:00:00+00:00', 'ok')").lastrowid
        conn.execute("INSERT INTO fx_snapshots(run_id, taken_at, currency, rate, samples, spread_pct) VALUES (?, ?, ?, ?, ?, ?)",
                     (old_run, '2026-12-03T00:00:00+00:00', int(Currency.RUB), 80, 3, 0))
        run_id = conn.execute("INSERT INTO collector_runs(started_at, status) VALUES (?, 'running')", (db.utcnow(),)).lastrowid
    errors = []
    assert collector._collect_item_rates(conn, RateMarket(), settings, run_id, errors)
    rows = conn.execute("SELECT currency, rate, samples FROM fx_snapshots WHERE run_id = ? ORDER BY currency", (run_id,)).fetchall()
    assert [tuple(r) for r in rows] == [(int(Currency.EUR), 0.9, 3), (int(Currency.RUB), 82, 3)]
    assert conn.execute("SELECT rate FROM fx_snapshots WHERE run_id = ?", (old_run,)).fetchone()[0] == 80
    assert not any(name in ("cheap", "no-lots") and c != Currency.USD for name, c in calls)
    assert any("cheap" in e for e in errors)
