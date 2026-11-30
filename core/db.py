"""Доступ к SQLite: схема, подключение, мелкие помощники."""
from __future__ import annotations

import contextlib
import os
import pathlib
import sqlite3
from typing import Iterator

from .config import cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',
    balance       INTEGER NOT NULL DEFAULT 0,   -- центы USD
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS services (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ext_id          INTEGER NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    base_usd        INTEGER NOT NULL DEFAULT 0,   -- цена поставщика, центы USD
    enabled         INTEGER NOT NULL DEFAULT 1,
    markup_override REAL,                         -- %, NULL = глобальная наценка
    free_count      INTEGER NOT NULL DEFAULT 0,
    sort            INTEGER NOT NULL DEFAULT 100,
    synced_at       TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    service_ext INTEGER NOT NULL,
    service_name TEXT NOT NULL,
    sid         TEXT,
    phone       TEXT,
    base_cost   INTEGER NOT NULL DEFAULT 0,   -- копейки
    price       INTEGER NOT NULL DEFAULT 0,   -- копейки, списано с клиента
    status      TEXT NOT NULL DEFAULT 'waiting',
    code        TEXT,
    raw         TEXT,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

CREATE TABLE IF NOT EXISTS txns (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    kind       TEXT NOT NULL,            -- topup | charge | refund | adjust
    amount     INTEGER NOT NULL,         -- копейки, знак уже учтён
    order_id   INTEGER,
    note       TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_txns_user ON txns(user_id, id DESC);

CREATE TABLE IF NOT EXISTS topups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    provider   TEXT NOT NULL,            -- cryptobot | manual
    amount     INTEGER NOT NULL,         -- копейки
    invoice_id TEXT,
    pay_url    TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',  -- pending | paid | failed
    created_at TEXT NOT NULL,
    paid_at    TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _prepare_files(path: "os.PathLike[str]") -> None:
    """Готовит каталог и пустые файлы БД.

    SQLite создаёт файл сам, но в некоторых песочницах/WSL-обёртках создание
    через sqlite3 блокируется, тогда как обычное открытие файла — нет.
    Предварительное создание пустых файлов делает запуск устойчивым
    и ничего не ломает в обычной среде.
    """
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = pathlib.Path(str(path) + suffix)
        if not candidate.exists():
            try:
                with open(candidate, "ab"):
                    pass
            except OSError:
                pass


def connect() -> sqlite3.Connection:
    _prepare_files(cfg.DB_PATH)
    con = sqlite3.connect(str(cfg.DB_PATH), timeout=20, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=10000")
    return con


@contextlib.contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """Соединение с явной транзакцией: всё или ничего."""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


@contextlib.contextmanager
def read() -> Iterator[sqlite3.Connection]:
    con = connect()
    try:
        yield con
    finally:
        con.close()


def init_db() -> None:
    con = connect()
    try:
        con.executescript(SCHEMA)
        columns = {row["name"] for row in con.execute("PRAGMA table_info(services)")}
        if "base_usd" not in columns:  # миграция старых баз
            con.execute("ALTER TABLE services ADD COLUMN base_usd INTEGER NOT NULL DEFAULT 0")
        user_columns = {row["name"] for row in con.execute("PRAGMA table_info(users)")}
        if "username" not in user_columns and "email" in user_columns:
            con.execute("ALTER TABLE users ADD COLUMN username TEXT")
            con.execute("UPDATE users SET username = lower(substr(email, 1, instr(email, '@') - 1)) "
                        "WHERE username IS NULL")
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username)")
    finally:
        con.close()


# --- settings ---------------------------------------------------------------

DEFAULTS = {
    "markup_percent": "50",
    "min_margin_usd": "0.02",
}


def get_setting(con: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is not None:
        return row["value"]
    return DEFAULTS.get(key, default)


def set_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO settings(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def seed_settings(defaults: dict[str, str]) -> None:
    """Записывает настройки из .env только если их ещё нет в БД (не перетирает правки админа)."""
    with transaction() as con:
        for key, value in defaults.items():
            con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (key, value))
