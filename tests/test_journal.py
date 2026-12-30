from datetime import date
from decimal import Decimal

import pytest

from steamfolio.currencies import Currency
from steamfolio.journal import JournalError

RUB, USD, CNY = Currency.RUB, Currency.USD, Currency.CNY
CASE = "Kilowatt Case"
D = date.fromisoformat


def pos(journal, acc, currency=RUB, item=CASE):
    """Все строки (покупки) предмета в валюте на аккаунте вместе."""
    return journal.ledger().total(item, acc, currency)


# ---------- покупки, продажи, строки ----------

def test_tz_example_buy_1000_sell_2000(journal, acc):
    """ТЗ: купил за 1000 ₽, продал за 2000 ₽ — позиции нет, +1000 вложено, +2000 продано, +1000 прибыли."""
    journal.buy(CASE, acc, RUB, 1, 100000, D("2026-01-10"))
    journal.sell(CASE, acc, RUB, 1, 200000, D("2026-02-10"))
    ledger = journal.ledger()
    assert ledger.open_positions == []
    assert len(ledger.closed_positions) == 1
    sale = ledger.sales[0]
    assert sale.profit == 100000
    assert sale.profit_pct == 100
    # по курсу 80: вложено $12.50, продано $25.00, прибыль $12.50
    assert ledger.invested_usd == 1250
    assert ledger.sold_usd == 2500
    assert ledger.profit_usd == 1250


def test_each_purchase_is_its_own_row_and_sale_uses_its_price(journal, acc):
    first = journal.buy(CASE, acc, RUB, 10, 10000, D("2026-01-10"))
    second = journal.buy(CASE, acc, RUB, 10, 20000, D("2026-01-11"))
    ledger = journal.ledger()
    assert sorted((p.key.lot, p.quantity, p.avg_price) for p in ledger.open_positions) == \
        [(first, 10, 10000), (second, 10, 20000)]  # строки не складываются
    journal.sell(second, 5, 30000, D("2026-01-12"))  # продажа — из конкретной строки
    ledger = journal.ledger()
    assert ledger.sales[0].profit == (30000 - 20000) * 5
    assert ledger.lot(second).quantity == 5 and ledger.lot(first).quantity == 10
    assert pos(journal, acc).quantity == 15


def test_profit_in_usd_uses_rates_of_purchase_and_sale_dates(journal, fx, acc):
    fx.by_date[(RUB, D("2026-01-10"))] = Decimal(85)
    fx.by_date[(RUB, D("2026-03-01"))] = Decimal(100)
    lot = journal.buy(CASE, acc, RUB, 2, 850000, D("2026-01-10"))  # 17 000 ₽ = $200
    journal.sell(lot, 2, 1000000, D("2026-03-01"))  # выручка 20 000 ₽ = $200
    sale = journal.ledger().sales[0]
    assert sale.profit == 2 * (1000000 - 850000)  # 3000 ₽ в рублях
    assert sale.profit_usd == 0  # а в долларах ноль: рубль подешевел


def test_reopened_position_resets_average_and_first_date(journal, acc):
    journal.buy(CASE, acc, RUB, 2, 10000, D("2026-01-01"))
    journal.sell(CASE, acc, RUB, 2, 15000, D("2026-02-01"))
    journal.buy(CASE, acc, RUB, 1, 50000, D("2026-03-01"))
    p = pos(journal, acc)
    assert p.quantity == 1
    assert p.avg_price == 50000
    assert p.first_buy_date == D("2026-03-01")


def test_rows_are_split_by_account_and_currency(journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 1, 1000, D("2026-01-01"))
    journal.buy(CASE, acc2, RUB, 2, 2000, D("2026-01-01"))
    journal.buy(CASE, acc, CNY, 3, 100, D("2026-01-01"))
    keys = {p.key[:3]: p.quantity for p in journal.ledger().open_positions}
    assert keys == {(CASE, acc, RUB): 1, (CASE, acc2, RUB): 2, (CASE, acc, CNY): 3}


def test_months_held(journal, acc):
    journal.buy(CASE, acc, RUB, 1, 1000, D("2026-01-01"))
    journal.sell(CASE, acc, RUB, 1, 2000, D("2026-04-01"))  # 90 дней
    assert journal.ledger().sales[0].months == Decimal("3.0")


def test_cannot_sell_more_than_owned(journal, acc):
    lot = journal.buy(CASE, acc, RUB, 1, 1000, D("2026-01-01"))
    with pytest.raises(JournalError, match="при остатке 1"):
        journal.sell(lot, 2, 1000, D("2026-01-02"))
    with pytest.raises(JournalError, match="раньше даты покупки позиции с ID 1"):  # продажа раньше покупки
        journal.sell(lot, 1, 1000, D("2025-12-31"))


def test_backdated_purchase_is_a_separate_row(journal, acc):
    lot = journal.buy(CASE, acc, RUB, 1, 10000, D("2026-01-10"))
    journal.sell(lot, 1, 20000, D("2026-02-01"))
    journal.buy(CASE, acc, RUB, 1, 30000, D("2026-01-15"))  # внесена позже, датирована до продажи — своя строка
    ledger = journal.ledger()
    assert (ledger.sales[0].avg_price, ledger.sales[0].profit) == (10000, 10000)  # прошлая продажа не меняется
    assert pos(journal, acc).quantity == 1


def test_validation(journal, acc):
    with pytest.raises(JournalError, match="валют Steam"):
        journal.buy(CASE, acc, None, 1, 100, D("2026-01-01"))
    with pytest.raises(JournalError):
        journal.buy(CASE, acc, RUB, 0, 100, D("2026-01-01"))
    with pytest.raises(JournalError):
        journal.buy(CASE, 999, RUB, 1, 100, D("2026-01-01"))
    with pytest.raises(JournalError, match="будущем"):
        journal.buy(CASE, acc, RUB, 1, 100, D("2099-01-01"))


def test_manual_rate_is_kept(journal, acc):
    op_id = journal.buy(CASE, acc, RUB, 1, 9000, D("2026-01-01"), fx_rate=Decimal("90"))
    op = journal.op(op_id)
    assert (op.fx_rate, op.fx_source) == (Decimal(90), "manual")
    assert pos(journal, acc).cost_usd == 100


# ---------- перенос между аккаунтами ----------

def test_transfer_moves_quantity_with_average_and_first_date(journal, fx, acc, acc2):
    fx.by_date[(RUB, D("2026-01-10"))] = Decimal(100)
    journal.buy(CASE, acc, RUB, 100, 1000, D("2026-01-10"))  # 10 ₽ = $0.10 за штуку
    journal.transfer(CASE, acc, acc2, RUB, 30, D("2026-02-01"))
    src, dst = pos(journal, acc), pos(journal, acc2)
    assert (src.quantity, src.avg_price, src.avg_price_usd) == (70, 1000, 10)
    assert (dst.quantity, dst.avg_price, dst.avg_price_usd) == (30, 1000, 10)
    assert dst.first_buy_date == D("2026-01-10")
    ledger = journal.ledger()
    assert ledger.invested_usd == 1000  # перенос не покупка
    assert ledger.sales == []


def test_transfer_into_existing_row_averages(journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-10"))
    journal.buy(CASE, acc2, RUB, 10, 2000, D("2026-01-05"))
    journal.transfer(CASE, acc, acc2, RUB, 10, D("2026-01-20"))
    dst = pos(journal, acc2)
    assert (dst.quantity, dst.avg_price, dst.first_buy_date) == (20, 1500, D("2026-01-05"))
    assert pos(journal, acc).quantity == 0


def test_sale_after_transfer_uses_carried_cost(journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-01"))
    journal.transfer(CASE, acc, acc2, RUB, 4, D("2026-01-02"))
    journal.sell(CASE, acc2, RUB, 4, 1500, D("2026-04-01"))
    sale = journal.ledger().sales[0]
    assert sale.profit == 4 * 500
    assert sale.months == Decimal("3.0")  # срок — от первой покупки на исходном аккаунте


def _arrival(journal, transfer_id):
    return next(op for op in journal.ops() if op.kind == "buy" and op.target_id == transfer_id)


def test_transfer_validation(journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 5, 1000, D("2026-01-01"))
    with pytest.raises(JournalError, match="при остатке 5"):
        journal.transfer(CASE, acc, acc2, RUB, 6, D("2026-01-02"))
    with pytest.raises(JournalError, match="совпадают"):
        journal.transfer(CASE, acc, acc, RUB, 1, D("2026-01-02"))
    with pytest.raises(JournalError):
        journal.transfer(CASE, acc, 999, RUB, 1, D("2026-01-02"))
    moved = journal.transfer(CASE, acc, acc2, RUB, 3, D("2026-01-02"))
    with pytest.raises(JournalError, match="только покупки и продажи"):
        journal.edit(moved, quantity=1)


def test_whole_row_transfer_keeps_position_id(journal, acc, acc2):
    lot = journal.buy(CASE, acc, RUB, 5, 1000, D("2026-01-01"))
    assert journal.transfer(lot, acc2, 5, comment="туда") == lot  # та же строка переехала
    op = journal.op(lot)
    assert (op.account_id, op.position_no, op.comment, len(journal.ops())) == (acc2, 1, "туда", 1)
    # из позиции продавали — её ID уже в «Закрытых позициях»: переносится новой строкой с новым ID
    journal.sell(lot, 2, 2000, D("2026-01-05"))
    moved = journal.transfer(lot, acc, 3)
    arrival = next(o for o in journal.ops() if o.target_id == moved)
    assert (arrival.account_id, arrival.position_no) == (acc, 2)


def test_transferred_row_is_an_editable_buy(journal, fx, acc, acc2):
    fx.by_date[(RUB, D("2026-01-10"))] = Decimal(100)
    journal.buy(CASE, acc, RUB, 100, 1000, D("2026-01-10"))
    moved = journal.transfer(CASE, acc, acc2, RUB, 30, comment="на второй")
    buy = _arrival(journal, moved)
    # покупка на новом аккаунте: цена, дата покупки и курс исходной строки
    assert (buy.account_id, buy.quantity, buy.price, buy.op_date, buy.fx_rate, buy.comment) == \
        (acc2, 30, 1000, D("2026-01-10"), Decimal(100), "на второй")
    assert journal.ledger().invested_usd == 1000  # перенос не покупка: «Всего вложено» то же
    # правится как любая покупка — исходная строка не меняется
    journal.edit(buy.id, price=1200, currency=USD)
    assert pos(journal, acc2, USD).quantity == 30 and pos(journal, acc2).quantity == 0
    assert pos(journal, acc).quantity == 70


def test_deleting_transferred_buy_returns_items(journal, acc, acc2):
    journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-10"))
    moved = journal.transfer(CASE, acc, acc2, RUB, 4)
    sale = journal.sell(CASE, acc2, RUB, 2, 1500)
    with pytest.raises(JournalError, match=f"#{sale}"):  # привезённое уже продано
        journal.delete(_arrival(journal, moved).id)
    journal.delete(sale)
    journal.delete(_arrival(journal, moved).id)
    assert (pos(journal, acc).quantity, pos(journal, acc2).quantity) == (10, 0)
    assert [op.kind for op in journal.ops()] == ["buy"]  # перенос удалён вместе с покупкой


def test_transfer_does_not_mix_with_earlier_history_of_target_row(journal, acc, acc2):
    # На acc2 раньше уже была своя строка: куплена и продана до переноса. Привезённая покупка датирована
    # первой покупкой исходной строки (01.01), но в прошлую продажу не вмешивается.
    journal.buy(CASE, acc, RUB, 10, 2000, D("2026-01-01"))
    journal.buy(CASE, acc2, RUB, 10, 1000, D("2026-01-05"))
    journal.sell(CASE, acc2, RUB, 10, 1500, D("2026-01-06"))
    journal.transfer(CASE, acc, acc2, RUB, 10)
    ledger = journal.ledger()
    assert ledger.sales[0].profit == 10 * 500
    dst = pos(journal, acc2)
    assert (dst.quantity, dst.avg_price, dst.first_buy_date) == (10, 2000, D("2026-01-01"))


def test_transfer_not_counted_twice_on_chart(journal, acc, acc2):
    from steamfolio.ledger import daily_holdings

    journal.buy(CASE, acc, RUB, 100, 1000, D("2026-01-10"))
    journal.transfer(CASE, acc, acc2, RUB, 30)  # сегодня; покупка на acc2 датирована 10.01
    by_day = {day: {k.account_id: v[0] for k, v in s.items()} for day, s in daily_holdings(journal.ops())}
    assert by_day[D("2026-01-10")] == {acc: 100}
    assert list(by_day.values())[-1] == {acc: 70, acc2: 30}


# ---------- ордера ----------

def order_state(journal, order_id):
    return next((o for o in journal.orders() if o.order_id == order_id), None)


def test_order_partial_then_full_fill(journal, acc):
    order = journal.place_order(CASE, acc, RUB, 10, 5000)
    journal.fill_order(order, quantity=4)
    assert order_state(journal, order).quantity == 6
    assert pos(journal, acc).quantity == 4
    journal.fill_order(order, price=4900)  # «Куплено всё», фактическая цена отличалась
    assert journal.orders() == []  # купленный ордер не хранится
    p = pos(journal, acc)
    assert p.quantity == 10
    assert p.avg_price == Decimal(4 * 5000 + 6 * 4900) / 10


def test_order_fill_cannot_exceed_remaining(journal, acc):
    order = journal.place_order(CASE, acc, RUB, 2, 5000)
    with pytest.raises(JournalError, match="больше, чем в ордере"):
        journal.fill_order(order, quantity=3)
    assert order_state(journal, order).quantity == 2 and journal.ops() == []


def test_order_change_account_and_currency(journal, acc, acc2):
    # Перевыставление на другой аккаунт и в другой валюте: покупка идёт уже туда.
    order = journal.place_order(CASE, acc, RUB, 10, 5000)
    journal.change_order(order, price=70, quantity=10, account_id=acc2, currency=USD)
    o = order_state(journal, order)
    assert (o.account_id, o.currency, o.price) == (acc2, USD, 70)
    journal.fill_order(order)
    assert pos(journal, acc2, USD).quantity == 10 and pos(journal, acc).quantity == 0


def test_order_change_and_remove(journal, acc):
    order = journal.place_order(CASE, acc, RUB, 10, 5000, comment="старт")
    journal.change_order(order, price=5500, quantity=8, comment="перебили")
    o = order_state(journal, order)
    assert (o.price, o.quantity, o.comment) == (5500, 8, "перебили")
    journal.remove_order(order)
    assert journal.orders() == []
    with pytest.raises(JournalError, match="не найден"):
        journal.fill_order(order)


def test_orders_are_not_in_statistics(journal, acc):
    journal.place_order(CASE, acc, RUB, 10, 5000)
    ledger = journal.ledger()
    assert ledger.invested_usd == 0
    assert ledger.positions == {}


def test_editing_fill_does_not_touch_order(journal, acc, acc2):
    order = journal.place_order(CASE, acc, RUB, 10, 5000)
    fill = journal.fill_order(order, quantity=4)
    journal.edit(fill, account_id=acc2, currency=USD, quantity=7, price=60)
    assert order_state(journal, order).quantity == 6  # ордер как был
    assert pos(journal, acc2, USD).quantity == 7 and pos(journal, acc).quantity == 0


def test_each_order_fill_is_its_own_row_with_order_comment(journal, acc):
    # Каждая покупка по ордеру — отдельная строка с комментарием ордера.
    first = journal.place_order(CASE, acc, RUB, 10, 5000, comment="под мажор")
    a = journal.fill_order(first, quantity=4)
    b = journal.fill_order(first)
    second = journal.place_order(CASE, acc, RUB, 5, 4000, comment="докупка на просадке")
    c = journal.fill_order(second, quantity=5)
    quiet = journal.fill_order(journal.place_order(CASE, acc, RUB, 1, 4000))
    rows = {p.key.lot: p.quantity for p in journal.ledger().open_positions}
    assert rows == {a: 4, b: 6, c: 5, quiet: 1}
    assert [journal.op(i).comment for i in (a, b, c, quiet)] == ["под мажор", "под мажор", "докупка на просадке", ""]


# ---------- «ID позиции» ----------

def test_new_position_id_fills_erased_gaps(journal, acc, acc2):
    a = journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-01"))
    b = journal.fill_order(journal.place_order(CASE, acc, RUB, 5, 1000))
    c = journal.buy(CASE, acc, RUB, 3, 1000, D("2026-01-02"))
    assert [journal.op(i).position_no for i in (a, b, c)] == [1, 2, 3]
    journal.remove_position(b)  # корзина в середине — номер 2 стёрт отовсюду и вернётся
    d = journal.buy(CASE, acc, RUB, 1, 1000, D("2026-01-03"))
    assert journal.op(d).position_no == 2
    journal.sell(c, 3, 2000, D("2026-01-05"))  # строка 3 продана целиком — её ID остаётся в «Закрытых позициях»
    e = journal.buy(CASE, acc, RUB, 1, 1000, D("2026-01-06"))
    assert journal.op(e).position_no == 4  # пропусков нет — на 1 больше наибольшего
    journal.sell(a, 2, 2000, D("2026-01-07"))
    journal.remove_position(a)  # из позиции 1 продавали — после корзины её ID остаётся в «Закрытых позициях»
    moved = journal.transfer(e, acc2, 1)  # вся позиция без продаж — тот же ID
    assert journal.op(moved).position_no == 4
    assert journal.op(journal.buy(CASE, acc, RUB, 1, 1000, D("2026-01-08"))).position_no == 5


def test_date_messages_and_purchase_date_after_partial_transfer(journal, acc, acc2):
    lot = journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-10"))
    sale = journal.sell(lot, 2, 2000, D("2026-01-20"))
    with pytest.raises(JournalError) as err:
        journal.edit(sale, op_date=D("2026-01-05"))
    assert str(err.value) == ("Дата продажи (05.01.2026) не может быть раньше даты покупки позиции с ID 1 (10.01.2026). "
                              "При необходимости, удалите продажу и измените дату покупки во вкладке «Текущий портфель»")
    with pytest.raises(JournalError) as err:
        journal.edit(lot, op_date=D("2026-01-25"))
    assert str(err.value) == ("Дата покупки (25.01.2026) не может быть позже даты продажи позиции с ID 1 (20.01.2026). "
                              "При необходимости, измените дату продажи во вкладке «Закрытые позиции»")
    # перенос части 15.01, потом дату покупки исходной позиции сдвинули на 18.01 — это разрешено:
    # перенесённая часть — уже отдельная позиция
    other = journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-10"))
    journal.transfer(other, acc2, 4, op_date=D("2026-01-15"))
    journal.edit(other, op_date=D("2026-01-18"))
    ledger = journal.ledger()
    assert ledger.lot(other).quantity == 6 and ledger.total(CASE, acc2, RUB).quantity == 4 and not ledger.violations


def test_sold_row_keeps_account_currency_and_item(journal, acc, acc2):
    lot = journal.buy(CASE, acc, RUB, 10, 1000, D("2026-01-01"))
    journal.edit(lot, account_id=acc2)  # продаж нет — можно (исправление ошибки)
    journal.sell(lot, 2, 2000, D("2026-01-05"))
    for change in ({"account_id": acc}, {"currency": USD}, {"market_hash_name": "AK"}):
        with pytest.raises(JournalError, match="позиции с ID 1 редактировать нельзя"):
            journal.edit(lot, **change)
    journal.edit(lot, price=900)  # цена, дата, количество — по-прежнему правятся
    assert journal.op(lot).price == 900


def test_sale_above_bought_names_position(journal, acc, acc2):
    lot = journal.buy(CASE, acc, RUB, 1000, 1000, D("2026-01-01"))
    sale = journal.sell(lot, 400, 1500, D("2026-01-05"))
    journal.sell(lot, 500, 1500, D("2026-01-06"))
    journal.transfer(lot, acc2, 50)  # перенесённое — уже другая позиция
    with pytest.raises(JournalError) as err:
        journal.edit(sale, quantity=460)
    # купленное по позиции = остаток 50 + продано 400 + 500
    assert str(err.value) == ("Количество продаваемых предметов по позиции с ID 1 не может превышать общее количество "
                              "купленного по данной позиции (950 шт.). См. «Текущий портфель», позиция ID 1.")


# ---------- изменение и удаление ----------

def test_edit_changes_record_in_place(journal, acc):
    buy = journal.buy(CASE, acc, RUB, 2, 10000, D("2026-01-01"))
    journal.edit(buy, price=12000)
    assert pos(journal, acc).avg_price == 12000
    assert [(op.id, op.price) for op in journal.ops()] == [(buy, 12000)]  # та же запись, без истории правок


def test_edit_date_refreshes_rate(journal, fx, acc):
    fx.by_date[(RUB, D("2026-01-05"))] = Decimal(100)
    buy = journal.buy(CASE, acc, RUB, 1, 10000, D("2026-01-01"))
    journal.edit(buy, op_date=D("2026-01-05"))
    assert pos(journal, acc).cost_usd == 100


def test_edit_that_breaks_later_sale_is_rejected(journal, acc):
    buy = journal.buy(CASE, acc, RUB, 5, 1000, D("2026-01-01"))
    sale = journal.sell(CASE, acc, RUB, 4, 2000, D("2026-01-02"))
    with pytest.raises(JournalError, match=f"#{sale}"):
        journal.edit(buy, quantity=3)
    assert journal.op(buy).quantity == 5


def test_delete_buy_blocked_by_sale(journal, acc):
    buy = journal.buy(CASE, acc, RUB, 5, 1000, D("2026-01-01"))
    sale = journal.sell(CASE, acc, RUB, 3, 2000, D("2026-01-05"))
    with pytest.raises(JournalError, match=f"#{sale}"):
        journal.delete(buy)
    journal.delete(sale)
    journal.delete(buy)
    assert journal.ops() == [] and pos(journal, acc).quantity == 0
    with pytest.raises(JournalError, match="не найдена"):
        journal.edit(buy, price=5)


def test_edit_sale(journal, acc):
    journal.buy(CASE, acc, RUB, 2, 1000, D("2026-01-01"))
    sale = journal.sell(CASE, acc, RUB, 2, 1500, D("2026-01-02"))
    journal.edit(sale, price=2000)
    assert journal.ledger().sales[0].profit == 2000




# ---------- сторонние маркеты ----------

def test_market_buy_and_sale_keep_deal_currency_and_cbr_rate(journal, conn, acc):
    """На маркете цена — в валюте сделки, курс — ЦБ (в FakeFx на 1 больше курса Steam); строка имеет выбранную валюту сделки."""
    lot = journal.buy(CASE, acc, RUB, 2, 7000, D("2026-01-10"), market="buff163", deal_currency=CNY)
    op = journal.op(lot)
    # валюта строки совпадает с валютой сделки, даже при старом клиенте
    assert (op.market, op.deal_currency, op.currency, op.price_currency) == ("buff163", CNY, CNY, CNY)
    assert (op.fx_rate, op.fx_source) == (8, "cbr")
    sale = journal.sell(lot, 1, 9000, D("2026-02-10"), market="csfloat", deal_currency=USD)
    s = journal.op(sale)
    assert (s.market, s.deal_currency, s.currency, s.fx_rate) == ("csfloat", USD, CNY, 1)
    # остаток продан в Steam за рубли кошелька: валюта сделки — RUB, курс Steam
    steam = journal.sell(lot, 1, 80000, D("2026-02-11"), deal_currency=RUB)
    s = journal.op(steam)
    assert (s.market, s.currency, s.deal_currency, s.price_currency, s.fx_rate, s.fx_source) == \
        ("steam", CNY, RUB, RUB, 80, "steam")
    assert journal.ledger().sales[-1].steam_profit_usd == 1000  # 800 ₽ / 80 — вся выручка
    stored = conn.execute("SELECT market, deal_currency FROM operations WHERE id = ?", (lot,)).fetchone()
    assert tuple(stored) == ("buff163", int(CNY))


def test_market_validation(journal, acc):
    with pytest.raises(JournalError, match="Неизвестный маркет"):
        journal.buy(CASE, acc, RUB, 1, 100, D("2026-01-10"), market="ebay", deal_currency=USD)
    with pytest.raises(JournalError, match="валюта сделки"):
        journal.buy(CASE, acc, RUB, 1, 100, D("2026-01-10"), market="skinport")
    lot = journal.buy(CASE, acc, RUB, 1, 100, D("2026-01-10"), deal_currency=USD)  # у Steam валюты сделки нет
    assert journal.op(lot).deal_currency is None


def test_old_records_are_steam(journal, conn, acc):
    conn.execute("""INSERT INTO operations (portfolio_id, kind, op_date, created_at, market_hash_name, account_id,
                        currency, quantity, price, fx_rate, fx_source, position_no)
                    VALUES (1, 'buy', '2026-01-10', '2026-01-10T00:00:00+00:00', ?, ?, 5, 1, 100, '80', 'steam', 1)""",
                 (CASE, acc))  # запись, как до доработки: без маркета
    lot = journal.ops()[-1].id
    assert journal.op(lot).market == "steam" and journal.op(lot).price_currency == RUB


def test_market_of_buy_with_sales_cannot_change(journal, acc):
    lot = journal.buy(CASE, acc, RUB, 2, 100000, D("2026-01-10"))
    journal.edit(lot, market="lis_skins", deal_currency=RUB)  # продаж нет — можно
    op = journal.op(lot)
    assert (op.market, op.deal_currency, op.fx_rate, op.fx_source) == ("lis_skins", RUB, 81, "cbr")
    journal.sell(lot, 1, 150000, D("2026-01-20"))
    with pytest.raises(JournalError, match="Маркет покупки по позиции с ID 1 изменить нельзя"):
        journal.edit(lot, market="steam")
    journal.edit(lot, price=110000)  # цена — можно


def test_sale_market_can_change_and_back_to_steam(journal, acc):
    lot = journal.buy(CASE, acc, RUB, 1, 100000, D("2026-01-10"))
    sale = journal.sell(lot, 1, 150000, D("2026-01-20"))
    journal.edit(sale, market="dmarket", deal_currency=USD)
    assert (journal.op(sale).market, journal.op(sale).fx_rate, journal.op(sale).fx_source) == ("dmarket", 1, "usd")
    journal.edit(sale, market="steam")
    s = journal.op(sale)
    assert (s.market, s.deal_currency, s.fx_rate, s.fx_source) == ("steam", None, 80, "steam")


def test_market_lot_moves_to_other_account_with_its_market(journal, acc, acc2):
    lot = journal.buy(CASE, acc, RUB, 3, 5000, D("2026-01-10"), market="youpin898", deal_currency=CNY)
    journal.sell(lot, 1, 6000, D("2026-01-20"), market="youpin898", deal_currency=CNY)
    transfer = journal.transfer(lot, acc2, 1)
    arrival = next(op for op in journal.ops() if op.kind == "buy" and op.target_id == transfer)
    assert (arrival.market, arrival.deal_currency, arrival.fx_rate) == ("youpin898", CNY, 8)


def test_contours_steam_and_external(journal, acc):
    """Контур Steam и внешний: курс Steam RUB 80, ЦБ — 81, CNY 7 / 8 (FakeFx)."""
    a = journal.buy(CASE, acc, RUB, 2, 8000, D("2026-01-10"))  # Steam: $2.00
    b = journal.buy(CASE, acc, RUB, 1, 7000, D("2026-01-10"), market="buff163", deal_currency=CNY)  # 70 ¥ = $8.75
    journal.sell(a, 1, 12000, D("2026-02-01"))  # Steam → Steam: выручка $1.50, прибыль $0.50
    journal.sell(a, 1, 300, D("2026-02-01"), market="csfloat", deal_currency=USD)  # Steam → маркет за $3
    journal.sell(b, 1, 16000, D("2026-02-01"), deal_currency=RUB)  # маркет → Steam за рубли: вся выручка $2.00
    ledger = journal.ledger()
    assert ledger.invested_usd == 200 and ledger.sold_usd == 350
    assert ledger.profit_usd == 50 - 100 + 200  # минус цена покупки проданного на маркет
    assert ledger.ext_invested_usd == 875 and ledger.ext_sold_usd == 300
    s1, s2, s3 = ledger.sales
    assert (s1.cross, s2.cross, s3.cross) == (False, True, True)
    assert (s2.steam_profit_usd, s2.steam_profit, s3.steam_profit_usd, s3.steam_profit) == (-100, -8000, 200, 16000)


def test_market_to_market_in_other_currency_profit_via_usd(journal, acc):
    lot = journal.buy(CASE, acc, RUB, 2, 7000, D("2026-01-10"), market="buff163", deal_currency=CNY)  # $8.75 за шт.
    journal.sell(lot, 1, 1000, D("2026-02-01"), market="csfloat", deal_currency=USD)  # $10
    [s] = journal.ledger().sales
    assert not s.cross and not s.same_currency and s.steam_profit_usd == 0
    assert s.profit_usd == 125 and round(s.profit_pct, 4) == Decimal("14.2857")
    ledger = journal.ledger()
    assert ledger.profit_usd == 0 and ledger.ext_invested_usd == 1750 and ledger.ext_sold_usd == 1000


def test_transfer_of_market_lot_does_not_count_twice(journal, acc, acc2):
    lot = journal.buy(CASE, acc, RUB, 4, 7000, D("2026-01-10"), market="buff163", deal_currency=CNY)
    journal.transfer(lot, acc2, 1)
    ledger = journal.ledger()
    assert ledger.ext_invested_usd == 3500 and ledger.invested_usd == 0


def test_market_lot_currency_matches_deal_currency(journal, acc):
    lot = journal.buy(CASE, acc, RUB, 1, 100000, D("2026-01-10"))
    journal.edit(lot, market="skinport", deal_currency=CNY)
    assert journal.op(lot).currency == CNY
    journal.edit(lot, currency=RUB)
    assert (journal.op(lot).currency, journal.op(lot).deal_currency, journal.op(lot).fx_rate) == (RUB, RUB, 81)
    journal.edit(lot, market="skinport", deal_currency=CNY)
    assert (journal.op(lot).currency, journal.op(lot).deal_currency) == (CNY, CNY)
    with pytest.raises(JournalError, match="совпадать"):
        journal.edit(lot, currency=USD, market="skinport", deal_currency=CNY)


def test_migration_moves_market_rows_to_usd(conn, journal, acc):
    """Миграция 14 на данных, внесённых до неё: строка с маркета в рублях и её продажа в Steam за рубли."""
    from steamfolio import db
    lot = journal.buy(CASE, acc, RUB, 2, 7000, D("2026-01-10"), market="buff163", deal_currency=CNY)
    sale = journal.sell(lot, 1, 80000, D("2026-02-11"), deal_currency=RUB)
    conn.execute("UPDATE operations SET currency = 5 WHERE id IN (?, ?)", (lot, sale))
    conn.execute("UPDATE operations SET deal_currency = NULL WHERE id = ?", (sale,))
    conn.executescript(f"BEGIN; {db.MIGRATIONS[13]} COMMIT;")
    b, s = journal.op(lot), journal.op(sale)
    assert (b.currency, b.deal_currency) == (USD, CNY)
    assert (s.currency, s.deal_currency, s.price_currency, s.price) == (USD, RUB, RUB, 80000)


def test_migration_restores_external_lot_currency_without_reinterpreting_sales(conn, journal, acc, acc2):
    from steamfolio import db
    lot = journal.buy(CASE, acc, RUB, 4, 7000, D("2026-01-10"), market="buff163", deal_currency=CNY)
    usd_sale = journal.sell(lot, 1, 1000, D("2026-02-01"), deal_currency=USD)
    rub_sale = journal.sell(lot, 1, 80000, D("2026-02-02"), deal_currency=RUB)
    transfer = journal.transfer(lot, acc2, 1)
    arrival = next(op for op in journal.ops() if op.kind == "buy" and op.target_id == transfer)
    ext_sale = journal.sell(arrival.id, 1, 1500, market="csfloat", deal_currency=USD)
    # Состояние схемы 15: все строки с внешнего маркета, продажи и переносы имеют currency=USD.
    conn.execute("UPDATE operations SET currency=1 WHERE id IN (?,?,?,?,?,?)",
                 (lot, usd_sale, rub_sale, transfer, arrival.id, ext_sale))
    conn.execute("UPDATE operations SET deal_currency=NULL WHERE id=?", (usd_sale,))
    before = journal.ledger()
    before_ops = {op.id: (op.price, op.price_currency, op.fx_rate, op.fx_source, op.quantity, op.op_date)
                  for op in journal.ops() if op.kind in ("buy", "sell")}
    # Проверяем именно миграцию 16; последующие изменения схемы к этому тесту не относятся.
    conn.executescript(f"BEGIN; {db.MIGRATIONS[15]} COMMIT;")
    assert all(journal.op(i).currency == CNY for i in (lot, usd_sale, rub_sale, transfer, arrival.id, ext_sale))
    assert {op.id: (op.price, op.price_currency, op.fx_rate, op.fx_source, op.quantity, op.op_date)
            for op in journal.ops() if op.kind in ("buy", "sell")} == before_ops
    after = journal.ledger()
    assert not after.violations
    assert (after.invested_usd, after.profit_usd, after.ext_invested_usd, after.ext_sold_usd) == (
        before.invested_usd, before.profit_usd, before.ext_invested_usd, before.ext_sold_usd)
    assert [(s.op_id, s.sale_currency, s.steam_profit_usd, s.profit_usd) for s in after.sales] == [
        (s.op_id, s.sale_currency, s.steam_profit_usd, s.profit_usd) for s in before.sales]


def test_order_placement_date_migration_preserves_existing_orders(conn, journal, acc):
    from steamfolio import db
    old_order = journal.place_order(CASE, acc, RUB, 10, 5000, comment="старый")
    # Simulate the actual v16 schema with a UTC timestamp close to Moscow midnight.
    with conn:
        conn.execute("UPDATE orders SET created_at='2026-12-29T22:30:00+00:00' WHERE id=?", (old_order,))
        conn.execute("ALTER TABLE orders DROP COLUMN placed_on")
        conn.execute("PRAGMA user_version=16")
    db.migrate(conn)
    [order] = journal.orders()
    assert order.order_id == old_order and order.quantity == 10 and order.price == 5000
    assert order.created_at == "2026-12-29T22:30:00+00:00"
    assert order.placed_on == D("2026-12-30") and order.comment == "старый"


def test_date_only_order_change_keeps_created_at_and_other_fields(journal, acc):
    old_id = journal.place_order(CASE, acc, RUB, 10, 5000, comment="старт", placed_on=D("2020-12-11"))
    old = order_state(journal, old_id)
    journal.change_order_date(old_id, D("2020-11-11"))
    changed = order_state(journal, old_id)
    from dataclasses import replace
    assert changed == replace(old, placed_on=D("2020-11-11"))
    assert journal.ops() == []
    with pytest.raises(JournalError, match="будущем"):
        journal.change_order_date(old_id, D("2099-12-31"))
    assert order_state(journal, old_id) == changed


def test_unknown_order_date_survives_reload_change_and_partial_fill(journal, acc):
    ident = journal.place_order(CASE, acc, RUB, 10, 5000, comment="без даты")
    original = order_state(journal, ident)
    assert original.placed_on is None
    journal.change_order(ident, 5100, 10)
    assert order_state(journal, ident).placed_on is None
    journal.change_order_date(ident, D("2020-12-11"))
    assert order_state(journal, ident).placed_on == D("2020-12-11")
    journal.change_order_date(ident, None)
    cleared = order_state(journal, ident)
    assert cleared.placed_on is None and cleared.created_at == original.created_at
    journal.fill_order(ident, quantity=1, op_date=D("2021-01-02"))
    assert order_state(journal, ident).placed_on is None and order_state(journal, ident).quantity == 9
