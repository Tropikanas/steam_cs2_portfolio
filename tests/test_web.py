from dataclasses import replace
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from steamfolio import auth, db
from steamfolio.currencies import Currency
from steamfolio.settings import load_settings
from steamfolio.web import create_app

PASSWORD = "correct horse battery"


@pytest.fixture
def client(tmp_path):
    settings = replace(load_settings(), db_path=tmp_path / "web.db", backup_dir=tmp_path / "backups",
                       telegram_token_file=tmp_path / "telegram_token")
    conn = db.connect(settings.db_path)
    auth.set_password(conn, "admin", PASSWORD)
    with conn:
        conn.execute("INSERT INTO items (market_hash_name, icon_url, auto_type, updated_at) VALUES ('Kilowatt Case', NULL, 'Кейсы', '')")
    conn.close()
    app = create_app(settings, cbr_fetch=lambda day: {Currency.RUB: Decimal(80), Currency.CNY: Decimal(7),
                                                      Currency.UAH: Decimal(40)}, on_demand_prices=False)
    return TestClient(app)


def login(client, password=PASSWORD):
    return client.post("/login", data={"login": "admin", "password": password}, follow_redirects=False)


def test_pages_require_login(client):
    assert client.get("/portfolio", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/api/portfolio").status_code == 401


def test_login_and_lockout(client):
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    assert login(client).status_code == 429  # пауза даже для верного пароля
    assert client.get("/api/portfolio").status_code == 401


def rows_of(client, closed=False):
    return client.get(f"/api/portfolio?closed={'true' if closed else 'false'}").json()["rows"]


def test_buy_transfer_and_order_flow(client):
    assert login(client).status_code == 303
    acc1 = client.post("/api/accounts", json={"name": "Основной"}).json()["id"]
    acc2 = client.post("/api/accounts", json={"name": "Твинк"}).json()["id"]

    bad = client.post("/api/buy", json={"item": "Нет такого", "account_id": acc1, "currency": "RUB", "quantity": 1, "price": "1"})
    assert bad.status_code == 400 and "справочнике" in bad.json()["error"]

    r = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc1, "currency": "RUB",
                                      "quantity": 100, "price": "9,45", "date": "2021-11-15"})
    assert r.status_code == 200, r.text
    lot = r.json()["op_id"]
    r = client.post("/api/transfer", json={"lot_id": lot, "to_account_id": acc2, "quantity": 30})
    assert r.status_code == 200, r.text
    rows = {row["account"]: row for row in rows_of(client)}
    assert rows["Основной"]["quantity"] == 70 and rows["Твинк"]["quantity"] == 30
    assert rows["Твинк"]["avg_price"] == 9.45 and rows["Твинк"]["first_buy_date"] == "2021-11-15"

    too_many = client.post("/api/sell", json={"lot_id": rows["Твинк"]["lot_id"], "quantity": 31, "price": "10"})
    assert too_many.status_code == 400 and too_many.json()["violations"]

    # комментарий строки — комментарий её покупки
    assert client.post(f"/api/ops/{rows['Твинк']['lot_id']}/edit", json={"comment": "Тест"}).status_code == 200
    rows = {row["account"]: row for row in rows_of(client)}
    assert rows["Твинк"]["comment"] == "Тест"

    order = client.post("/api/orders", json={"item": "Kilowatt Case", "account_id": acc1, "currency": "RUB",
                                             "quantity": 5, "price": "9"}).json()["order_id"]
    assert client.post(f"/api/orders/{order}/fill", json={"quantity": 2}).status_code == 200
    [o] = client.get("/api/orders").json()["rows"]
    assert o["quantity"] == 3
    assert client.post(f"/api/orders/{order}/remove").status_code == 200
    assert client.get("/api/orders").json()["rows"] == []

    # аккаунт с операциями удалить нельзя, только скрыть
    assert client.post(f"/api/accounts/{acc2}/delete").status_code == 400
    assert client.post(f"/api/accounts/{acc2}", json={"hidden": True}).status_code == 200
    meta = client.get("/api/meta").json()
    assert [a["hidden"] for a in meta["accounts"] if a["id"] == acc2] == [True]


def test_edit_and_delete_records(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "Основной"}).json()["id"]
    trade = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB"}
    buy = client.post("/api/buy", json={**trade, "quantity": 10, "price": "10", "date": "2026-01-10"}).json()["op_id"]
    sale = client.post("/api/sell", json={"lot_id": buy, "quantity": 4, "price": "15", "date": "2026-01-20"}).json()["op_id"]
    # покупку с продажей удалить нельзя — ошибка называет продажу
    r = client.post(f"/api/ops/{buy}/delete")
    assert r.status_code == 400 and f"#{sale}" in r.json()["violations"][0]
    # правка меняет саму покупку; строка — по-прежнему одна покупка
    assert client.post(f"/api/ops/{buy}/edit", json={"price": "12", "quantity": 10}).status_code == 200
    [pos] = rows_of(client)
    assert (pos["avg_price"], pos["quantity"], pos["bought"], pos["single_op"]["op_id"]) == (12.0, 6, 10, buy)
    assert client.post(f"/api/ops/{buy}/edit", json={"price": "12"}).json()["error"] == "Ничего не изменилось"
    # удаление продажи — насовсем, штуки возвращаются в свою строку
    assert client.post(f"/api/ops/{sale}/delete").status_code == 200
    assert rows_of(client)[0]["quantity"] == 10
    assert client.get("/journal").status_code == 404 and client.get("/api/journal").status_code == 404


def test_edit_sale_in_closed_positions(client):
    # Продажу правят в «Закрытых позициях»: количество возвращается в портфель или уходит из него.
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    lot = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB",
                                        "quantity": 10, "price": "10", "date": "2026-01-10"}).json()["op_id"]
    sale = client.post("/api/sell", json={"lot_id": lot, "quantity": 4, "price": "15", "date": "2026-01-20"}).json()["op_id"]
    assert client.post(f"/api/ops/{sale}/edit", json={"quantity": 6, "price": "20", "date": "2026-01-25"}).status_code == 200
    [closed] = rows_of(client, closed=True)
    assert (closed["quantity"], closed["sale_price"], closed["sale_date"], closed["profit"]) == (6, 20.0, "2026-01-25", 60.0)
    assert closed["position_no"] == rows_of(client)[0]["position_no"] == 1  # продано из позиции ID 1
    assert client.get("/api/portfolio?collapse=true").json()["rows"][0]["position_no"] is None
    assert rows_of(client)[0]["quantity"] == 4
    assert client.post(f"/api/ops/{sale}/edit", json={"quantity": 11}).status_code == 400  # больше, чем куплено
    assert client.post(f"/api/ops/{sale}/edit", json={"quantity": 2}).status_code == 200
    assert rows_of(client)[0]["quantity"] == 8
    assert client.get("/api/stats").json()["summary"]["total_sold_usd"] == 0.5  # 2 × 20 ₽ по курсу 80
    # плитка «Реализованная прибыль» в «Закрытых позициях» — та же цифра, что в Статистике
    closed_summary = client.get("/api/portfolio?closed=true").json()["summary"]
    assert closed_summary["total_profit_usd"] == client.get("/api/stats").json()["summary"]["total_profit_usd"] == 0.25
    # у строки с продажами — признак, чтобы сайт переспросил перед правкой покупки
    assert rows_of(client)[0]["has_sales"] is True
    other = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB",
                                          "quantity": 1, "price": "10"}).json()["op_id"]
    assert next(r for r in rows_of(client) if r["lot_id"] == other)["has_sales"] is False


def test_sale_has_its_own_comment(client):
    # Комментарий строки портфеля в «Закрытые позиции» не копируется — у продажи свой.
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    lot = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "quantity": 5,
                                        "price": "10", "comment": "на долгий срок"}).json()["op_id"]
    client.post("/api/sell", json={"lot_id": lot, "quantity": 2, "price": "20"})
    client.post("/api/sell", json={"lot_id": lot, "quantity": 1, "price": "25", "comment": "продал на пике"})
    assert sorted(r["comment"] for r in rows_of(client, closed=True)) == ["", "продал на пике"]
    assert rows_of(client)[0]["comment"] == "на долгий срок"
    # комментарий продажи правится в «Закрытых позициях» и не трогает строку портфеля
    sale = next(r for r in rows_of(client, closed=True) if not r["comment"])
    assert client.post(f"/api/ops/{sale['op_id']}/edit", json={"comment": "в обмен"}).status_code == 200
    assert sorted(r["comment"] for r in rows_of(client, closed=True)) == ["в обмен", "продал на пике"]
    assert rows_of(client)[0]["comment"] == "на долгий срок"


def test_each_order_fill_is_its_own_row(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    order = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "quantity": 10, "price": "5"}
    first = client.post("/api/orders", json={**order, "comment": "на лето"}).json()["order_id"]
    client.post(f"/api/orders/{first}/fill", json={"quantity": 4})
    client.post(f"/api/orders/{first}/fill", json={"quantity": 2})
    second = client.post("/api/orders", json={**order, "comment": "добор"}).json()["order_id"]
    client.post(f"/api/orders/{second}/fill", json={})
    assert sorted((r["quantity"], r["comment"]) for r in rows_of(client)) == [(2, "на лето"), (4, "на лето"), (10, "добор")]
    [merged] = client.get("/api/portfolio?collapse=true").json()["rows"]
    assert (merged["quantity"], merged["lots"], merged["comment"], merged["single_op"]) == (16, 3, "на лето; добор", None)
    assert [o["quantity"] for o in client.get("/api/orders").json()["rows"]] == [4]


def test_fx_endpoint_uses_cbr_before_steam_history(client):
    login(client)
    assert client.get("/api/fx?currency=RUB&on=2021-11-15").json() == {"rate": 80.0, "source": "cbr"}


def test_money_parsing(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    r = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "quantity": 1, "price": "1,234"})
    assert r.status_code == 400


def test_remove_position_endpoint(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    lot = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "USD", "quantity": 2,
                                        "price": "0,50"}).json()["op_id"]
    r = client.post("/api/remove-position", json={"lot_id": lot})
    assert r.status_code == 200 and r.json()["removed"] == 2
    assert rows_of(client) == []
    assert client.get("/api/stats").json()["summary"]["total_invested_usd"] == 0
    assert client.post("/api/remove-position", json={"lot_id": lot}).status_code == 400


def test_stats_series_by_currency(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "quantity": 2, "price": "50"})
    assert client.get("/api/stats/series?currency=RUB").json()["currency"] == "RUB"
    assert client.get("/api/stats/series?currency=TOTAL").json()["currency"] == "USD"
    assert client.get("/api/stats/series?currency=KZT").json()["value"] == []  # любая валюта Steam
    assert client.get("/api/stats/series?currency=BYN").status_code == 400  # Steam её не поддерживает
    assert [c["code"] for c in client.get("/api/stats").json()["chart_currencies"]] == ["RUB"]
    assert len(client.get("/api/meta").json()["currencies"]) == 39


def test_portfolio_tabs_and_rows_per_purchase(client):
    login(client)
    assert client.get("/orders", follow_redirects=False).headers["location"] == "/portfolio#orders"
    page = client.get("/portfolio").text
    assert "Текущий портфель" in page and "Закрытые позиции" in page and 'id="o-table"' in page
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    acc2 = client.post("/api/accounts", json={"name": "B"}).json()["id"]
    trade = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB"}
    one = client.post("/api/buy", json={**trade, "quantity": 5, "price": "10"}).json()["op_id"]
    [row] = rows_of(client)
    assert row["single_op"]["op_id"] == one and row["lot_id"] == one
    assert client.post(f"/api/ops/{one}/edit", json={"quantity": 7}).status_code == 200
    two = client.post("/api/buy", json={**trade, "quantity": 1, "price": "20"}).json()["op_id"]
    # покупки не складываются: две строки, у каждой своя цена
    assert sorted((r["lot_id"], r["quantity"], r["avg_price"]) for r in rows_of(client)) == [(one, 7, 10.0), (two, 1, 20.0)]
    client.post("/api/transfer", json={"lot_id": one, "to_account_id": acc2, "quantity": 2})
    moved = next(r for r in rows_of(client) if r["account_id"] == acc2)
    # получена переносом — это обычная покупка по цене исходной строки, её можно править в ячейке
    assert moved["single_op"]["kind"] == "buy" and moved["quantity"] == 2 and moved["avg_price"] == 10.0


def test_transfer_carries_date_and_comment(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    acc2 = client.post("/api/accounts", json={"name": "B"}).json()["id"]
    lot = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "quantity": 10,
                                        "price": "15", "date": "2024-11-02"}).json()["op_id"]
    client.post("/api/transfer", json={"lot_id": lot, "to_account_id": acc2, "quantity": 10, "comment": "с A"})
    [row] = rows_of(client)
    assert (row["account_id"], row["first_buy_date"], row["comment"]) == (acc2, "2024-11-02", "с A")


def test_delete_closed_row_returns_to_its_row(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    trade = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB"}
    first = client.post("/api/buy", json={**trade, "quantity": 3, "price": "10"}).json()["op_id"]
    client.post("/api/buy", json={**trade, "quantity": 5, "price": "30"})
    client.post("/api/sell", json={"lot_id": first, "quantity": 3, "price": "50"})
    [sale] = rows_of(client, closed=True)
    assert (sale["lot_id"], sale["avg_price"], sale["profit"]) == (first, 10.0, 120.0)
    assert [r["quantity"] for r in rows_of(client)] == [5]
    assert client.post(f"/api/ops/{sale['op_id']}/delete").status_code == 200
    assert rows_of(client, closed=True) == []
    assert sorted((r["lot_id"] == first, r["quantity"]) for r in rows_of(client)) == [(False, 5), (True, 3)]
    assert client.get("/api/stats").json()["summary"]["total_profit_usd"] == 0


def test_settings_page_and_api(client):
    assert client.get("/api/settings").status_code == 401
    login(client)
    assert "Уведомления о ценах" in client.get("/settings").text
    s = client.get("/api/settings").json()
    assert s["alerts"]["min_price_usd"] == 0.1 and s["telegram"] == {"token": False, "chat": None}
    body = {**s["alerts"], "min_price_usd": 0.25, "day_pct": 40}
    assert client.post("/api/settings/alerts", json=body).json()["min_price_usd"] == 0.25
    assert client.get("/api/settings").json()["alerts"]["day_pct"] == 40
    bad = client.post("/api/settings/alerts", json={**body, "week3_pct": 50})
    assert bad.status_code == 400 and "×3" in bad.json()["error"]
    assert client.post("/api/settings/telegram-test").status_code == 400  # бот не подключён


def test_market_columns_and_collapse_by_contour(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    trade = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "date": "2026-01-10"}
    steam = client.post("/api/buy", json={**trade, "quantity": 2, "price": "100"}).json()["op_id"]
    ext = client.post("/api/buy", json={**trade, "quantity": 3, "price": "7", "market": "buff163", "deal_currency": "CNY"})
    assert ext.status_code == 200, ext.text
    no_deal = client.post("/api/buy", json={**trade, "quantity": 1, "price": "7", "market": "buff163"})
    assert no_deal.status_code == 400 and "валюта сделки" in no_deal.json()["error"]
    rows = {r["lot_id"]: r for r in rows_of(client)}
    e = rows[ext.json()["op_id"]]
    assert (e["market"], e["buy_currency"], e["currency"], e["pct_avg"]) == ("buff163", "CNY", "CNY", None)
    assert (rows[steam]["market"], rows[steam]["buy_currency"]) == ("steam", "RUB")
    # «Объединить строки» не смешивает купленное в Steam и на маркетах
    collapsed = client.get("/api/portfolio?collapse=true").json()["rows"]
    assert sorted((r["markets"], r["quantity"]) for r in collapsed) == [(["buff163"], 3), (["steam"], 2)]
    # курс сделки на маркете — ЦБ
    assert client.get("/api/fx?currency=CNY&on=2026-01-10&market=buff163").json()["source"] == "cbr"
    # продажа предмета из Steam на маркете
    sale = client.post("/api/sell", json={"lot_id": steam, "quantity": 1, "price": "15", "date": "2026-01-20",
                                          "market": "csfloat", "deal_currency": "USD"}).json()["op_id"]
    [closed] = rows_of(client, closed=True)
    assert (closed["buy_market"], closed["sale_market"], closed["buy_currency"], closed["sale_currency"]) == \
        ("steam", "csfloat", "RUB", "USD")
    # маркет покупки у позиции с продажами не меняется, у продажи — меняется
    r = client.post(f"/api/ops/{steam}/edit", json={"market": "skinport", "deal_currency": "EUR"})
    assert r.status_code == 400 and "изменить нельзя" in r.json()["error"]
    assert client.post(f"/api/ops/{sale}/edit", json={"market": "steam"}).status_code == 200
    assert rows_of(client, closed=True)[0]["sale_market"] == "steam"
    assert [m["name"] for m in client.get("/api/meta").json()["markets"]][:8] == \
        ["Steam", "Market.CSGO", "Lis-Skins", "CS.Money", "Buff163", "Youpin898", "C5Game", "Skinport"]


def test_real_total_fields_and_external_tiles(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "A"}).json()["id"]
    assert client.get("/api/stats").json()["real_total"] == {"coef": None, "steam_balance_usd": None}
    r = client.post("/api/stats/real-total", json={"coef": "0,7", "steam_balance_usd": "12,5"})
    assert r.status_code == 200 and r.json() == {"coef": 0.7, "steam_balance_usd": 12.5}
    assert client.get("/api/stats").json()["real_total"] == {"coef": 0.7, "steam_balance_usd": 12.5}
    for coef in ("5", "1,01", "-0,1"):
        assert client.post("/api/stats/real-total", json={"coef": coef}).status_code == 400
    for coef in ("0", "1"):
        assert client.post("/api/stats/real-total", json={"coef": coef}).status_code == 200
    assert client.post("/api/stats/real-total", json={"coef": "0,7", "steam_balance_usd": "-1"}).status_code == 400
    assert client.post("/api/stats/real-total", json={"coef": "abc"}).status_code == 400
    # плитки внешних маркетов — в сводке «Текущего портфеля» и баланс — в «Закрытых позициях»
    client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB", "quantity": 1,
                                  "price": "7", "date": "2026-01-10", "market": "buff163", "deal_currency": "CNY"})
    summary = client.get("/api/portfolio").json()["summary"]
    assert (summary["ext_invested_usd"], summary["ext_sold_usd"], summary["ext_balance_usd"]) == (1.0, 0.0, -1.0)
    assert client.get("/api/portfolio?closed=true").json()["summary"]["ext_balance_usd"] == -1.0


def test_help_page(client):
    assert client.get("/help", follow_redirects=False).headers["location"] == "/login"
    login(client)
    page = client.get("/help")
    assert page.status_code == 200
    assert page.text.count("<tr>") + page.text.count('<tr class="cross">') == 8  # два ряда заголовка и 6 действий
    header = page.text.split("<thead>", 1)[1].split("</thead>", 1)[0]
    assert '<th class="help-action" scope="col" rowspan="2">Действие</th>' in header
    assert '<th class="help-result" scope="colgroup" colspan="9">Результат действия</th>' in header
    assert header.count('<th scope="col">') == 9
    assert "Всего продано на ТП Steam" in page.text and 'href="/help"' in page.text
    assert '<colgroup><col class="help-action-col"></colgroup>' in page.text
    assert '<colgroup><col class="help-result-col" span="9"></colgroup>' in page.text
    assert '/static/style.css?v=44' in page.text
    css = client.get('/static/style.css?v=44').text
    assert '.help-table .help-action-col { width: 196px; }' in css
    assert 'width: 196px; min-width: 196px;' in css
    charts = page.text.split('data-help-block="charts">', 1)[1].split("</div>", 1)[0]
    assert charts.count('<li>') == 4
    assert charts.count('<p class="help-indent">') == 4
    assert '<b>График Total Steam</b>' in charts and '<b>График Total+</b>' in charts
    assert '<b>Повалютные графики (RUB, CNY…)</b>' in charts
    assert '<b>«Total Внешние»</b>' in charts
    assert ('на ТП Steam). Учитывает также предметы, купленные на внешних маркетах. Предметы оцениваются по наивысшему '
            'ордеру на покупку в Steam. Если его нет — берётся 0. Стоимость портфеля до начала сбора цен сайтом '
            'оценивается сайтом по истории продаж Steam и отражается пунктиром.' in charts)
    assert 'это прогнозный итог Вашего инвестирования в Steam. Считается по формуле:</li>' in charts
    assert '<p class="help-indent"><b>«Итог в реальных деньгах»</b> = Баланс внешних маркетов' in charts
    assert 'Коэффициент вывода из Steam (от 0 до 1).' in charts


def test_help_texts_edit_and_reset(client):
    from steamfolio import help_texts
    login(client)
    page = client.get("/help").text
    assert "<b>деньги Steam</b>" in page and '<ul class="help-list">' in page
    r = client.post("/api/help", json={"texts": {"other": "Новый абзац с **жирным** и <script>x</script>\n\n- пункт 1\n- пункт 2"}})
    assert r.status_code == 200
    page = client.get("/help").text
    assert "Новый абзац с <b>жирным</b> и &lt;script&gt;x&lt;/script&gt;" in page  # HTML не проходит
    assert "<li>пункт 1</li><li>пункт 2</li>" in page
    assert "Перенос на другой аккаунт" not in page.split('data-help-block="other"')[1].split("</div>")[0]
    # остальные блоки не тронуты — исходный текст
    assert r.json()["texts"]["charts"] == help_texts.DEFAULTS["charts"][1]
    assert client.post("/api/help", json={"texts": {"nope": "x"}}).status_code == 400
    assert client.post("/api/help", json={"reset": True}).json()["texts"]["other"] == help_texts.DEFAULTS["other"][1]


def test_help_render():
    from steamfolio.help_texts import render
    assert render("a\nb\n\n- x\n  y\n- z", "muted") == '<p class="muted">a<br>b</p>\n<ul class="help-list"><li>x y</li><li>z</li></ul>'


def test_help_indented_paragraph_render_and_edit(client):
    from steamfolio.help_texts import render
    raw = "- **Раздел**\n\n> Абзац с **жирным** и <script>x</script>\nперенос\n\nОбычный абзац"
    expected = ('<ul class="help-list"><li><b>Раздел</b></li></ul>\n'
                '<p class="help-indent">Абзац с <b>жирным</b> и &lt;script&gt;x&lt;/script&gt;<br>перенос</p>\n'
                '<p>Обычный абзац</p>')
    assert render(raw) == expected
    assert render("> Отступ", "muted small") == '<p class="muted small help-indent">Отступ</p>'
    login(client)
    response = client.post("/api/help", json={"texts": {"charts": raw}})
    assert response.status_code == 200 and response.json()["texts"]["charts"] == raw
    assert expected in client.get("/help").text


def test_marketdb_source_reaches_authenticated_rates_and_trade_form(client, tmp_path):
    from steamfolio.currencies import RATE_CURRENCIES
    at = "2026-12-29T12:08:30+00:00"
    conn = db.connect(tmp_path / "web.db")
    with conn:
        run = conn.execute("INSERT INTO collector_runs(started_at, status, rates_ok) VALUES (?, 'ok', 1)", (at,)).lastrowid
        conn.execute("INSERT INTO fx_run_sources VALUES (?, 'marketdb', '2026-12-28T22:00:00+00:00')", (run,))
        conn.executemany("INSERT INTO fx_snapshots VALUES (?, ?, ?, ?, 0, 0)",
                         [(run, at, int(c), 82.564 if c == Currency.RUB else 2) for c in RATE_CURRENCIES])
    conn.close()
    login(client)
    data = client.get("/api/rates").json()
    assert data["source"] == "marketdb" and data["taken_at"] == at and len(data["rates"]) == 38
    assert client.get("/api/fx?currency=RUB&on=2026-12-29").json() == {
        "rate": 82.564, "source": "steam", "taken_at": at, "provider": "marketdb"}
    assert client.get("/api/fx?currency=RUB&on=2026-12-29&market=buff163").json() == {"rate": 80.0, "source": "cbr"}
    page = client.get("/portfolio").text
    assert 'id="rates-source"' in page and 'id="rates-status"' in page and 'app.js?v=104' in page


def test_unrealized_profit_comment_is_shared_and_count_matches(client):
    login(client)
    acc1 = client.post("/api/accounts", json={"name": "Основной"}).json()["id"]
    acc2 = client.post("/api/accounts", json={"name": "Второй"}).json()["id"]
    # Две покупки одного предмета без цены: объединение строк — только режим просмотра.
    for acc in (acc1, acc2):
        response = client.post("/api/buy", json={"item": "Kilowatt Case", "account_id": acc, "currency": "RUB",
                                                  "quantity": 1, "price": "80", "date": "2026-01-10"})
        assert response.status_code == 200
    normal = client.get("/api/portfolio?collapse=false").json()
    grouped = client.get("/api/portfolio?collapse=true").json()
    stats = client.get("/api/stats").json()["summary"]
    assert len(normal["rows"]) == 2 and len(grouped["rows"]) == 1
    assert normal["summary"]["unpriced"] == grouped["summary"]["unpriced"] == stats["unpriced"] == 2
    assert normal["summary"]["unpriced_missing"] == grouped["summary"]["unpriced_missing"] == stats["unpriced_missing"] == 2
    for key in ("invested_usd", "value_usd", "profit_usd"):
        assert normal["summary"][key] == grouped["summary"][key] == stats[key]
    # Обе страницы используют одну функцию вывода и один текст, без разных обработчиков.
    js = client.get("/static/app.js?v=104").text
    assert js.count('без цены: ${s.unpriced} — нет ордеров, оценены в 0') == 1
    assert js.count('holdingTiles(s)') == 2
    assert 'holdingTiles(s,' not in js
    for path in ("/portfolio", "/stats"):
        assert '/static/app.js?v=104' in client.get(path).text


def test_external_purchase_keeps_selected_currency_and_totals(client, tmp_path):
    from steamfolio.collector import targets

    login(client)
    acc = client.post("/api/accounts", json={"name": "Основной"}).json()["id"]
    trade = {"item": "Kilowatt Case", "account_id": acc, "currency": "USD",
             "market": "buff163", "deal_currency": "CNY", "quantity": 2, "price": "70", "date": "2026-01-10"}
    # Даже клиент со старым принудительным USD сохраняет выбранную валюту сделки.
    response = client.post("/api/buy", json=trade)
    assert response.status_code == 200
    lot = response.json()["op_id"]
    [row] = rows_of(client)
    assert (row["currency"], row["buy_currency"], row["avg_price"], row["cost_usd"]) == ("CNY", "CNY", 70, 20)

    conn = db.connect(tmp_path / "web.db")
    assert set(targets(conn)[0].currencies) >= {Currency.CNY, Currency.USD}
    ts = "2026-12-29T12:00:00+00:00"
    with conn:
        run = conn.execute("INSERT INTO collector_runs(started_at, finished_at, status) VALUES (?, ?, 'ok')", (ts, ts)).lastrowid
        conn.execute("INSERT INTO fx_snapshots VALUES (?, ?, ?, 7, 0, 0)", (run, ts, int(Currency.CNY)))
        conn.execute("INSERT INTO price_snapshots VALUES (?, ?, 'Kilowatt Case', ?, 1000, NULL, 'histogram')",
                     (run, ts, int(Currency.USD)))
    [row] = rows_of(client)
    assert (row["currency"], row["price"], row["value_usd"]) == ("CNY", 70, 20)
    with conn:
        conn.execute("INSERT INTO price_snapshots VALUES (?, ?, 'Kilowatt Case', ?, 7100, NULL, 'histogram')",
                     (run, ts, int(Currency.CNY)))
    conn.close()
    [row] = rows_of(client)
    assert row["price"] == 71 and row["value_usd"] == 20
    # Внешняя покупка не меняет вложения Steam и не входит в Total Steam.
    summary = client.get("/api/stats").json()["summary"]
    assert summary["invested_usd"] == 0 and summary["ext_invested_usd"] == 20 and summary["value_usd"] == 20
    total = client.get("/api/stats/series?currency=TOTAL").json()
    plus = client.get("/api/stats/series?currency=TOTAL_PLUS").json()
    assert total["value"] == [] and plus["value"][-1][1] == 20 and plus["invested"][-1][1] == 0
    ext = client.get("/api/stats/external?currency=CNY").json()
    assert ext["points"][-1][1] == -140
    assert client.get("/api/stats/external?currency=TOTAL").json()["points"][-1][1] == -20

    # Продажа в Steam за другую валюту кошелька: цена/валюта продажи не подменяются валютой строки.
    r = client.post("/api/sell", json={"lot_id": lot, "quantity": 1, "price": "800",
                                     "date": "2026-02-01", "deal_currency": "RUB"})
    assert r.status_code == 200, r.text
    [closed] = rows_of(client, closed=True)
    assert (closed["buy_currency"], closed["sale_currency"], closed["sale_price"]) == ("CNY", "RUB", 800)
    assert rows_of(client)[0]["currency"] == "CNY"


def test_external_purchase_does_not_set_steam_wallet_currency(client):
    login(client)
    js = client.get("/static/app.js?v=104").text
    # В форме продажи купленного на маркете предмета используется выбранная ранее валюта Steam,
    # а не валюта покупки на внешнем маркете.
    assert 'marketFields("Маркет продажи", "steam", isExternal(r.market) ? store.get("currency", "RUB") : null)' in js
    assert 'marketFields("Маркет продажи", "steam", isExternal(r.market) ? r.currency : null)' not in js


def test_order_placement_date_stored_shown_and_preserved(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "Основной"}).json()["id"]
    order = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB",
             "quantity": 3, "price": "80"}
    response = client.post("/api/orders", json={**order, "date": "2020-12-11"})
    assert response.status_code == 200, response.text
    ident = response.json()["order_id"]
    [row] = client.get("/api/orders").json()["rows"]
    assert row["placed_on"] == "2020-12-11"
    assert client.post(f"/api/orders/{ident}/change", json={"price": "81", "quantity": 3}).status_code == 200
    assert client.post(f"/api/orders/{ident}/fill", json={"quantity": 1, "date": "2021-01-02"}).status_code == 200
    [row] = client.get("/api/orders").json()["rows"]
    assert row["quantity"] == 2 and row["placed_on"] == "2020-12-11"
    assert rows_of(client)[0]["first_buy_date"] == "2021-01-02"
    # Если дата не указана, она остаётся неизвестной, а не подменяется датой ввода.
    new = client.post("/api/orders", json=order)
    assert new.status_code == 200
    assert any(r["order_id"] == new.json()["order_id"] and r["placed_on"] is None
               for r in client.get("/api/orders").json()["rows"])
    bad = client.post("/api/orders", json={**order, "date": "2099-12-31"})
    assert bad.status_code == 400 and "будущем" in bad.json()["error"]


def test_edit_order_placement_date_only(client):
    login(client)
    acc = client.post("/api/accounts", json={"name": "Основной"}).json()["id"]
    order = {"item": "Kilowatt Case", "account_id": acc, "currency": "RUB",
             "quantity": 3, "price": "80", "comment": "не менять", "date": "2020-12-11"}
    ident = client.post("/api/orders", json=order).json()["order_id"]
    [before] = client.get("/api/orders").json()["rows"]
    response = client.post(f"/api/orders/{ident}/date", json={"date": "2020-11-11"})
    assert response.status_code == 200 and response.json()["order_id"] == ident
    [after] = client.get("/api/orders").json()["rows"]
    assert after == {**before, "placed_on": "2020-11-11"}
    response = client.post(f"/api/orders/{ident}/date", json={"date": "2099-12-31"})
    assert response.status_code == 400
    assert client.get("/api/orders").json()["rows"] == [after]
    response = client.post(f"/api/orders/{ident}/date", json={"date": "2020-02-31"})
    assert response.status_code == 422
    assert client.get("/api/orders").json()["rows"] == [after]
    assert client.get("/api/portfolio").json()["rows"] == []
    # Явный null стирает только выбранную дату; остальные поля и ордер остаются.
    response = client.post(f"/api/orders/{ident}/date", json={"date": None})
    assert response.status_code == 200
    [cleared] = client.get("/api/orders").json()["rows"]
    assert cleared == {**after, "placed_on": None}
    assert client.post(f"/api/orders/{ident}/change", json={"price": "81", "quantity": 3,
                                                            "comment": "не менять"}).status_code == 200
    assert client.get("/api/orders").json()["rows"][0]["placed_on"] is None
    assert client.post(f"/api/orders/{ident}/date", json={"date": "2021-01-02"}).status_code == 200
    assert client.get("/api/orders").json()["rows"][0]["placed_on"] == "2021-01-02"



def test_closed_positions_purchase_market_precedes_sale_market(client):
    login(client)
    js = client.get("/static/app.js?v=104").text
    columns = js.split("const closedColumns = () => [", 1)[1].split("const openColumns", 1)[0]
    between = columns.split('{ id: "buy_market"', 1)[1].split('{ id: "sale_market"', 1)[0]
    assert '{ id: "' not in between
    assert 'title: "Маркет покупки"' in between
