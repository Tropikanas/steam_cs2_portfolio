"""SQLite: подключение и миграции схемы.

Время везде хранится в UTC (ISO 8601); перевод в московское — при показе.
Цены — целые числа в сотых долях валюты (центы, копейки).
"""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MIGRATIONS: list[str] = [
    # 1: сборщик цен и курсов
    """
    CREATE TABLE collector_runs (
        id            INTEGER PRIMARY KEY,
        started_at    TEXT NOT NULL,
        finished_at   TEXT,
        status        TEXT NOT NULL CHECK (status IN ('running', 'ok', 'partial', 'failed')),
        quotes_total  INTEGER NOT NULL DEFAULT 0,
        quotes_ok     INTEGER NOT NULL DEFAULT 0,
        rates_ok      INTEGER NOT NULL DEFAULT 0,
        error         TEXT
    );

    -- Курс Steam: сколько единиц валюты за 1 USD.
    CREATE TABLE fx_snapshots (
        run_id     INTEGER NOT NULL REFERENCES collector_runs(id),
        taken_at   TEXT NOT NULL,
        currency   INTEGER NOT NULL,
        rate       REAL NOT NULL,
        samples    INTEGER NOT NULL,
        spread_pct REAL NOT NULL,
        PRIMARY KEY (run_id, currency)
    );
    CREATE INDEX fx_snapshots_currency_time ON fx_snapshots(currency, taken_at);

    -- Цены лотов эталонных предметов, из которых посчитан курс (для проверки).
    CREATE TABLE fx_samples (
        run_id           INTEGER NOT NULL REFERENCES collector_runs(id),
        market_hash_name TEXT NOT NULL,
        currency         INTEGER NOT NULL,
        lowest_sell      INTEGER,
        PRIMARY KEY (run_id, market_hash_name, currency)
    );

    -- source: histogram — запрос в нужной валюте;
    --         orderbook_converted — запасной путь Market Beta, пересчитано по курсу Steam.
    CREATE TABLE price_snapshots (
        run_id           INTEGER NOT NULL REFERENCES collector_runs(id),
        taken_at         TEXT NOT NULL,
        market_hash_name TEXT NOT NULL,
        currency         INTEGER NOT NULL,
        best_buy         INTEGER,
        lowest_sell      INTEGER,
        source           TEXT NOT NULL,
        PRIMARY KEY (run_id, market_hash_name, currency)
    );
    CREATE INDEX price_snapshots_item_time ON price_snapshots(market_hash_name, currency, taken_at);

    -- source: dataset — открытый справочник; manual — задано вручную, справочник не перезаписывает.
    CREATE TABLE item_nameids (
        market_hash_name TEXT PRIMARY KEY,
        item_nameid      INTEGER NOT NULL,
        source           TEXT NOT NULL CHECK (source IN ('dataset', 'manual')),
        updated_at       TEXT NOT NULL
    );

    -- Предметы, которые сборщик отслеживает помимо портфеля и ордеров (на этапе 1 — тестовые).
    CREATE TABLE tracked_items (
        market_hash_name TEXT PRIMARY KEY,
        comment          TEXT NOT NULL DEFAULT '',
        added_at         TEXT NOT NULL
    );
    """,
    # 2: пользователи, портфели, аккаунты, журнал операций
    """
    CREATE TABLE users (
        id            INTEGER PRIMARY KEY,
        login         TEXT NOT NULL UNIQUE,
        password_hash TEXT,
        created_at    TEXT NOT NULL
    );

    CREATE TABLE portfolios (
        id         INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id),
        name       TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE accounts (
        id           INTEGER PRIMARY KEY,
        portfolio_id INTEGER NOT NULL REFERENCES portfolios(id),
        name         TEXT NOT NULL,
        hidden       INTEGER NOT NULL DEFAULT 0,
        created_at   TEXT NOT NULL,
        UNIQUE (portfolio_id, name)
    );

    -- Журнал — единственный источник данных: портфель, ордера и прибыль пересчитываются из него.
    -- order_id  — ссылка на операцию order_placed (для операций с ордером);
    -- target_id — ссылка на изменяемую или удаляемую операцию (для *_edited, *_deleted);
    -- payload   — для изменений: {"before": {...}, "after": {...}}.
    -- fx_rate   — сколько единиц валюты операции за 1 USD на дату операции (текстом, без потери точности).
    CREATE TABLE operations (
        id               INTEGER PRIMARY KEY,
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        user_id          INTEGER REFERENCES users(id),
        kind             TEXT NOT NULL CHECK (kind IN (
                             'buy', 'sell',
                             'order_placed', 'order_changed', 'order_filled', 'order_removed',
                             'buy_edited', 'buy_deleted', 'sell_edited', 'sell_deleted')),
        op_date          TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        market_hash_name TEXT,
        account_id       INTEGER REFERENCES accounts(id),
        currency         INTEGER,
        quantity         INTEGER,
        price            INTEGER,
        fx_rate          TEXT,
        fx_source        TEXT CHECK (fx_source IN ('usd', 'steam', 'cbr', 'manual')),
        order_id         INTEGER REFERENCES operations(id),
        target_id        INTEGER REFERENCES operations(id),
        payload          TEXT,
        comment          TEXT NOT NULL DEFAULT '',
        cancelled_at     TEXT
    );
    CREATE INDEX operations_portfolio ON operations(portfolio_id, op_date);

    -- История откатов и их отмен.
    CREATE TABLE operation_cancellations (
        id           INTEGER PRIMARY KEY,
        operation_id INTEGER NOT NULL REFERENCES operations(id),
        action       TEXT NOT NULL CHECK (action IN ('cancel', 'restore')),
        user_id      INTEGER REFERENCES users(id),
        at           TEXT NOT NULL
    );

    -- Курсы ЦБ РФ, пересчитанные к USD (единиц валюты за 1 USD), — для дат до начала истории Steam.
    CREATE TABLE fx_cbr (
        date     TEXT NOT NULL,
        currency INTEGER NOT NULL,
        rate     TEXT NOT NULL,
        PRIMARY KEY (date, currency)
    );

    -- Пароль задаётся на этапе 3.
    INSERT INTO users (id, login, created_at) VALUES (1, 'admin', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));
    INSERT INTO portfolios (id, user_id, name, created_at)
        VALUES (1, 1, 'Основной', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));
    """,
    # 3: перенос между аккаунтами, справочник предметов, комментарии строк, вход на сайт
    """
    CREATE TABLE operations_new (
        id               INTEGER PRIMARY KEY,
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        user_id          INTEGER REFERENCES users(id),
        kind             TEXT NOT NULL CHECK (kind IN (
                             'buy', 'sell', 'transfer',
                             'order_placed', 'order_changed', 'order_filled', 'order_removed',
                             'buy_edited', 'buy_deleted', 'sell_edited', 'sell_deleted')),
        op_date          TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        market_hash_name TEXT,
        account_id       INTEGER REFERENCES accounts(id),
        to_account_id    INTEGER REFERENCES accounts(id),
        currency         INTEGER,
        quantity         INTEGER,
        price            INTEGER,
        fx_rate          TEXT,
        fx_source        TEXT CHECK (fx_source IN ('usd', 'steam', 'cbr', 'manual')),
        order_id         INTEGER REFERENCES operations(id),
        target_id        INTEGER REFERENCES operations(id),
        payload          TEXT,
        comment          TEXT NOT NULL DEFAULT '',
        cancelled_at     TEXT
    );
    INSERT INTO operations_new (id, portfolio_id, user_id, kind, op_date, created_at, market_hash_name, account_id,
        currency, quantity, price, fx_rate, fx_source, order_id, target_id, payload, comment, cancelled_at)
    SELECT id, portfolio_id, user_id, kind, op_date, created_at, market_hash_name, account_id,
        currency, quantity, price, fx_rate, fx_source, order_id, target_id, payload, comment, cancelled_at
    FROM operations;
    DROP TABLE operations;
    ALTER TABLE operations_new RENAME TO operations;
    CREATE INDEX operations_portfolio ON operations(portfolio_id, op_date);

    -- scheduled — плановый сбор раз в 6 часов; on_demand — цена нового предмета сразу после ввода.
    ALTER TABLE collector_runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'scheduled';

    -- Справочник предметов CS2. type_override — тип, заданный вручную.
    CREATE TABLE items (
        market_hash_name TEXT PRIMARY KEY,
        icon_url         TEXT,
        auto_type        TEXT NOT NULL,
        type_override    TEXT,
        updated_at       TEXT NOT NULL
    );

    -- Комментарий строки портфеля (колонка 13).
    CREATE TABLE position_comments (
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        market_hash_name TEXT NOT NULL,
        account_id       INTEGER NOT NULL REFERENCES accounts(id),
        currency         INTEGER NOT NULL,
        comment          TEXT NOT NULL,
        PRIMARY KEY (portfolio_id, market_hash_name, account_id, currency)
    );

    -- Сессии входа: храним только хэш токена из cookie.
    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );

    CREATE TABLE login_attempts (
        id      INTEGER PRIMARY KEY,
        login   TEXT NOT NULL,
        ip      TEXT NOT NULL,
        at      TEXT NOT NULL,
        success INTEGER NOT NULL
    );
    CREATE INDEX login_attempts_at ON login_attempts(at);
    """,
    # 4: история цен Steam для оценки стоимости портфеля до начала собственных снимков
    """
    -- Медианная цена продажи за день, пересчитанная в центы USD по курсу ЦБ на тот день.
    CREATE TABLE price_history (
        market_hash_name TEXT NOT NULL,
        day              TEXT NOT NULL,
        price_usd        INTEGER NOT NULL,
        volume           INTEGER,
        PRIMARY KEY (market_hash_name, day)
    );

    -- Для каких предметов история уже загружена (загружается один раз).
    CREATE TABLE price_history_fetched (
        market_hash_name TEXT PRIMARY KEY,
        fetched_at       TEXT NOT NULL,
        points           INTEGER NOT NULL,
        error            TEXT
    );
    """,
    # 5: настройки, которые меняются с сайта; уведомления в Telegram
    """
    -- Пороги уведомлений, чат Telegram, отметки о бэкапах. Значения — JSON.
    CREATE TABLE app_settings (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    -- Отправленные уведомления о ценах — для антиспама и истории.
    CREATE TABLE alerts_sent (
        id               INTEGER PRIMARY KEY,
        market_hash_name TEXT NOT NULL,
        rule             TEXT NOT NULL,
        sent_at          TEXT NOT NULL,
        price_then       INTEGER NOT NULL,
        price_now        INTEGER NOT NULL
    );
    CREATE INDEX alerts_sent_item ON alerts_sent(market_hash_name, rule, sent_at);
    """,
    # 6: операция «позиция удалена» (кнопка «Удалить позицию» в портфеле)
    """
    CREATE TABLE operations_new (
        id               INTEGER PRIMARY KEY,
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        user_id          INTEGER REFERENCES users(id),
        kind             TEXT NOT NULL CHECK (kind IN (
                             'buy', 'sell', 'transfer', 'position_removed',
                             'order_placed', 'order_changed', 'order_filled', 'order_removed',
                             'buy_edited', 'buy_deleted', 'sell_edited', 'sell_deleted')),
        op_date          TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        market_hash_name TEXT,
        account_id       INTEGER REFERENCES accounts(id),
        to_account_id    INTEGER REFERENCES accounts(id),
        currency         INTEGER,
        quantity         INTEGER,
        price            INTEGER,
        fx_rate          TEXT,
        fx_source        TEXT CHECK (fx_source IN ('usd', 'steam', 'cbr', 'manual')),
        order_id         INTEGER REFERENCES operations(id),
        target_id        INTEGER REFERENCES operations(id),
        payload          TEXT,
        comment          TEXT NOT NULL DEFAULT '',
        cancelled_at     TEXT
    );
    INSERT INTO operations_new SELECT id, portfolio_id, user_id, kind, op_date, created_at, market_hash_name, account_id,
        to_account_id, currency, quantity, price, fx_rate, fx_source, order_id, target_id, payload, comment, cancelled_at
    FROM operations;
    DROP TABLE operations;
    ALTER TABLE operations_new RENAME TO operations;
    CREATE INDEX operations_portfolio ON operations(portfolio_id, op_date);
    """,
    # 7: курс «transfer» — у покупки, которой перенос привёз штуки на другой аккаунт (курс исходных покупок)
    """
    CREATE TABLE operations_new (
        id               INTEGER PRIMARY KEY,
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        user_id          INTEGER REFERENCES users(id),
        kind             TEXT NOT NULL CHECK (kind IN (
                             'buy', 'sell', 'transfer', 'position_removed',
                             'order_placed', 'order_changed', 'order_filled', 'order_removed',
                             'buy_edited', 'buy_deleted', 'sell_edited', 'sell_deleted')),
        op_date          TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        market_hash_name TEXT,
        account_id       INTEGER REFERENCES accounts(id),
        to_account_id    INTEGER REFERENCES accounts(id),
        currency         INTEGER,
        quantity         INTEGER,
        price            INTEGER,
        fx_rate          TEXT,
        fx_source        TEXT CHECK (fx_source IN ('usd', 'steam', 'cbr', 'manual', 'transfer')),
        order_id         INTEGER REFERENCES operations(id),
        target_id        INTEGER REFERENCES operations(id),
        payload          TEXT,
        comment          TEXT NOT NULL DEFAULT '',
        cancelled_at     TEXT
    );
    INSERT INTO operations_new SELECT id, portfolio_id, user_id, kind, op_date, created_at, market_hash_name, account_id,
        to_account_id, currency, quantity, price, fx_rate, fx_source, order_id, target_id, payload, comment, cancelled_at
    FROM operations;
    DROP TABLE operations;
    ALTER TABLE operations_new RENAME TO operations;
    CREATE INDEX operations_portfolio ON operations(portfolio_id, op_date);
    """,
    # 8: ордера — отдельные записи, только выставленные. Журнал операций заменён записями покупок, продаж
    # и переносов, которые правятся и удаляются на месте (старые данные перевёл отдельный скрипт; он же мог уже
    # создать эту таблицу — отсюда IF NOT EXISTS).
    """
    CREATE TABLE IF NOT EXISTS orders (
        id               INTEGER PRIMARY KEY,
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        market_hash_name TEXT NOT NULL,
        account_id       INTEGER NOT NULL REFERENCES accounts(id),
        currency         INTEGER NOT NULL,
        quantity         INTEGER NOT NULL CHECK (quantity > 0),
        price            INTEGER NOT NULL CHECK (price >= 0),
        comment          TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL
    );
    """,
    # 9: «ID позиции» — порядковый номер строки портфеля (покупки). Номер стёртой корзиной строки
    # освобождается и достаётся следующей новой строке. Имеющимся покупкам — по порядку ввода.
    """
    ALTER TABLE operations ADD COLUMN position_no INTEGER;
    UPDATE operations SET position_no = (
        SELECT COUNT(*) FROM operations o WHERE o.kind = 'buy' AND o.portfolio_id = operations.portfolio_id
                                            AND o.id <= operations.id)
    WHERE kind = 'buy';
    """,
    # 10: комментарии строк живут в самих покупках, у продажи — свой. Продажам, внесённым до этого
    # (06.11.2026, 21:07 UTC), когда комментарий брался из строки, он возвращается из их покупки.
    # Старая таблица комментариев строк больше не нужна.
    """
    UPDATE operations SET comment = (SELECT b.comment FROM operations b WHERE b.id = operations.target_id)
    WHERE kind = 'sell' AND comment = '' AND target_id IS NOT NULL AND created_at < '2026-11-06T21:07';
    DROP TABLE IF EXISTS position_comments;
    """,
    # 11: круговая диаграмма — категории и подкатегории. У предмета — редкость (подкатегории агентов
    # и оружия); «Ножи и перчатки» делятся на ножи и перчатки; сувенирные наборы — отдельный тип;
    # «Иные наклейки» → «Наклейки иные». Точные типы и редкость придут при обновлении справочника.
    """
    ALTER TABLE items ADD COLUMN rarity TEXT;
    UPDATE items SET auto_type = 'Наклейки иные' WHERE auto_type = 'Иные наклейки';
    UPDATE items SET type_override = 'Наклейки иные' WHERE type_override = 'Иные наклейки';
    UPDATE items SET auto_type = CASE WHEN market_hash_name LIKE '%Gloves%' OR market_hash_name LIKE '%Hand Wraps%'
                                      THEN 'Перчатки' ELSE 'Ножи' END
    WHERE auto_type = 'Ножи и перчатки';
    UPDATE items SET type_override = NULL WHERE type_override = 'Ножи и перчатки';
    UPDATE items SET auto_type = 'Сувенирные наборы' WHERE auto_type = 'Прочее' AND market_hash_name LIKE '%Souvenir%Package%';
    """,
    # 12: сторонние маркеты. market — где куплено (у покупки) или продано (у продажи), всё прежнее — Steam.
    # deal_currency — валюта сделки на стороннем маркете: в ней цена, fx_rate — её курс к USD (ЦБ РФ).
    # currency остаётся валютой строки в Steam (в ней предмет оценивается).
    """
    ALTER TABLE operations ADD COLUMN market TEXT NOT NULL DEFAULT 'steam';
    ALTER TABLE operations ADD COLUMN deal_currency INTEGER;
    """,
    # 13: курсы валют, которых нет у ЦБ (для сделок на сторонних маркетах): Yahoo Finance, запасной — fawazahmed0.
    # Источник курса записи (fx_source) может быть и одним из них — CHECK пересоздаётся вместе с таблицей.
    """
    CREATE TABLE fx_other (
        date     TEXT NOT NULL,
        currency INTEGER NOT NULL,
        rate     TEXT NOT NULL,
        source   TEXT NOT NULL CHECK (source IN ('yahoo', 'fawaz')),
        PRIMARY KEY (date, currency)
    );
    CREATE TABLE operations_new (
        id               INTEGER PRIMARY KEY,
        portfolio_id     INTEGER NOT NULL REFERENCES portfolios(id),
        user_id          INTEGER REFERENCES users(id),
        kind             TEXT NOT NULL CHECK (kind IN (
                             'buy', 'sell', 'transfer', 'position_removed',
                             'order_placed', 'order_changed', 'order_filled', 'order_removed',
                             'buy_edited', 'buy_deleted', 'sell_edited', 'sell_deleted')),
        op_date          TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        market_hash_name TEXT,
        account_id       INTEGER REFERENCES accounts(id),
        to_account_id    INTEGER REFERENCES accounts(id),
        currency         INTEGER,
        quantity         INTEGER,
        price            INTEGER,
        fx_rate          TEXT,
        fx_source        TEXT CHECK (fx_source IN ('usd', 'steam', 'cbr', 'manual', 'transfer', 'yahoo', 'fawaz')),
        order_id         INTEGER REFERENCES operations(id),
        target_id        INTEGER REFERENCES operations(id),
        payload          TEXT,
        comment          TEXT NOT NULL DEFAULT '',
        cancelled_at     TEXT,
        position_no      INTEGER,
        market           TEXT NOT NULL DEFAULT 'steam',
        deal_currency    INTEGER
    );
    INSERT INTO operations_new (id, portfolio_id, user_id, kind, op_date, created_at, market_hash_name, account_id,
        to_account_id, currency, quantity, price, fx_rate, fx_source, order_id, target_id, payload, comment,
        cancelled_at, position_no, market, deal_currency)
    SELECT id, portfolio_id, user_id, kind, op_date, created_at, market_hash_name, account_id,
        to_account_id, currency, quantity, price, fx_rate, fx_source, order_id, target_id, payload, comment,
        cancelled_at, position_no, market, deal_currency
    FROM operations;
    DROP TABLE operations;
    ALTER TABLE operations_new RENAME TO operations;
    CREATE INDEX operations_portfolio ON operations(portfolio_id, op_date);
    """,
    # 14: купленное на внешнем маркете оценивается в Steam по ордерам в долларах — валюта строки USD (1).
    # Продажи из таких строк и переносы — вместе со строкой; продажа в Steam сохраняет свою валюту кошелька
    # как валюту сделки (цена в ней не меняется).
    """
    UPDATE operations SET deal_currency = currency
    WHERE kind = 'sell' AND market = 'steam' AND deal_currency IS NULL AND currency <> 1
      AND target_id IN (SELECT id FROM operations WHERE kind = 'buy' AND market <> 'steam');
    UPDATE operations SET currency = 1
    WHERE (kind = 'sell' AND target_id IN (SELECT id FROM operations WHERE kind = 'buy' AND market <> 'steam'))
       OR (kind = 'transfer' AND json_extract(payload, '$.lot') IN (SELECT id FROM operations WHERE kind = 'buy' AND market <> 'steam'));
    UPDATE operations SET currency = 1 WHERE kind = 'buy' AND market <> 'steam';
    """,
    # 15: происхождение курсов из внешнего публичного источника, не меняет ни одной старой записи.
    """
    CREATE TABLE fx_run_sources (
        run_id INTEGER PRIMARY KEY REFERENCES collector_runs(id),
        source TEXT NOT NULL CHECK (source IN ('marketdb')),
        effective_at TEXT NOT NULL
    );
    """,
    # 16: валюта внешней покупки — выбранная валюта сделки, а не принудительный USD.
    # Валюта цены старых продаж в Steam сохраняется явно до изменения валюты строки.
    # Курсы, цены, количества, даты, идентификаторы и валюта внешних продаж не меняются.
    """
    UPDATE operations SET deal_currency = currency
    WHERE kind = 'sell' AND market = 'steam' AND deal_currency IS NULL
      AND target_id IN (SELECT id FROM operations WHERE kind = 'buy' AND market <> 'steam'
        AND deal_currency IS NOT NULL AND currency <> deal_currency);
    UPDATE operations AS follower SET currency = (
        SELECT b.deal_currency FROM operations b
        WHERE b.id = CASE WHEN follower.kind = 'sell' THEN follower.target_id
                          ELSE json_extract(follower.payload, '$.lot') END
    )
    WHERE follower.kind IN ('sell', 'transfer')
      AND EXISTS (SELECT 1 FROM operations b
        WHERE b.id = CASE WHEN follower.kind = 'sell' THEN follower.target_id
                          ELSE json_extract(follower.payload, '$.lot') END
          AND b.kind = 'buy' AND b.market <> 'steam' AND b.deal_currency IS NOT NULL
          AND b.currency <> b.deal_currency);
    UPDATE operations SET currency = deal_currency
    WHERE kind = 'buy' AND market <> 'steam' AND deal_currency IS NOT NULL AND currency <> deal_currency;
    """,

    # 17: календарная дата размещения ордера, отдельно от фактического времени ввода.
    # У прежних записей восстанавливаем московскую дату из созданного ранее UTC timestamp.
    """
    ALTER TABLE orders ADD COLUMN placed_on TEXT;
    UPDATE orders SET placed_on = date(created_at, '+3 hours') WHERE placed_on IS NULL;
    """,

]


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def get_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return default if row is None else json.loads(row[0])


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    with conn:
        if value is None:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
        else:
            conn.execute(
                """INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (key, json.dumps(value, ensure_ascii=False), utcnow()),
            )


def connect(path: Path, check_same_thread: bool = True) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= len(MIGRATIONS):
        return
    # Пересоздание таблиц (как operations в миграции 3) требует выключенных внешних ключей.
    conn.execute("PRAGMA foreign_keys = OFF")
    for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    broken = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.execute("PRAGMA foreign_keys = ON")
    if broken:
        raise RuntimeError(f"после миграции нарушены внешние ключи: {broken[:5]}")
