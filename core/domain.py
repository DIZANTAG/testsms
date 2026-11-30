"""Бизнес-логика: пользователи, каталог, заказы, деньги."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import secrets
from datetime import datetime, timedelta, timezone

from . import db, fsm
from .config import cfg
from .security import burn_password_check, hash_password, hash_token, now_iso, verify_password

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

# --- пользователи -----------------------------------------------------------


def ensure_admin() -> str | None:
    """Создаёт администратора при первом запуске. Возвращает пароль, если создали."""
    with db.transaction() as con:
        row = con.execute("SELECT COUNT(*) AS c FROM users WHERE role='admin'").fetchone()
        if row["c"]:
            return None
        password = cfg.ADMIN_PASSWORD or secrets.token_urlsafe(9)
        con.execute(
            "INSERT INTO users(username, password_hash, role, balance, created_at) VALUES(?,?,?,0,?)",
            (cfg.ADMIN_LOGIN, hash_password(password), "admin", now_iso()),
        )
    return password if not cfg.ADMIN_PASSWORD else None


def create_user(username: str, password: str) -> int:
    username = username.strip()
    if not USERNAME_RE.match(username):
        raise ValueError("Логин: 3–32 символа, латиница, цифры, точка, дефис, подчёркивание")
    with db.transaction() as con:
        existing = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if existing:
            raise ValueError("Этот логин уже занят")
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, balance, created_at) VALUES(?,?,?,0,?)",
            (username, hash_password(password), "user", now_iso()),
        )
        return int(cur.lastrowid)


def authenticate(username: str, password: str) -> dict | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM users WHERE username=?", (username.strip(),)).fetchone()
    if row is None:
        burn_password_check(password)  # не даём отличить «нет такого» по времени ответа
        return None
    if not row["is_active"]:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return dict(row)


def open_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
    with db.transaction() as con:
        con.execute(
            "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?,?,?,?)",
            (hash_token(token), user_id, now_iso(), expires),
        )
    return token


def close_session(token: str) -> None:
    with db.transaction() as con:
        con.execute("DELETE FROM sessions WHERE token=?", (hash_token(token),))


def get_user(user_id: int) -> dict | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return dict(row) if row else None


def change_password(user_id: int, current: str, new: str) -> bool:
    """Меняет пароль, если текущий указан верно. Остальные сессии сбрасываются."""
    with db.read() as con:
        row = con.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None or not verify_password(current, row["password_hash"]):
        return False
    with db.transaction() as con:
        con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), user_id))
        con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    return True


# --- цены -------------------------------------------------------------------


def markup_percent(con: sqlite3.Connection) -> float:
    raw = db.get_setting(con, "markup_percent", "50")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return cfg.MARKUP_PERCENT


def min_margin_cents(con: sqlite3.Connection) -> int:
    raw = db.get_setting(con, "min_margin_usd", str(cfg.MIN_MARGIN_USD))
    try:
        # 0 допустим: значит «наценка решает», без floor-порога
        return max(0, int(round(float(raw) * 100)))
    except (TypeError, ValueError):
        return max(0, int(round(cfg.MIN_MARGIN_USD * 100)))


def calc_price(base: int, markup: float, min_margin: int) -> int:
    """Цена для клиента в центах: закупка в центах + наценка, но не меньше минимальной маржи.

    Всё считается в долларах 1:1 с поставщиком, поэтому округление — до цента.
    min_margin == 0 — порог отключён, работает только процент наценки.
    """
    base = max(0, int(base))
    price = int(math.ceil(base * (1 + markup / 100.0)))
    if min_margin <= 0:
        return price
    return max(price, base + int(min_margin))


# --- каталог ----------------------------------------------------------------


def sync_services() -> int:
    items = fsm.client().services()
    ids = [int(item["ext_id"]) for item in items]
    with db.transaction() as con:
        for item in items:
            base_usd = int(round(float(item.get("price_usd") or 0) * 100))
            con.execute(
                "INSERT INTO services(ext_id, name, base_usd, free_count, synced_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(ext_id) DO UPDATE SET "
                "name=excluded.name, base_usd=excluded.base_usd, synced_at=excluded.synced_at",
                (item["ext_id"], item["name"], base_usd,
                 int(item["free_count"] or 0), now_iso()),
            )
            if item["free_count"] is not None:
                con.execute(
                    "UPDATE services SET free_count=? WHERE ext_id=?",
                    (int(item["free_count"]), item["ext_id"]),
                )
        # сервисы, которых больше нет у поставщика, убираем из витрины
        if ids:
            marks = ",".join("?" for _ in ids)
            con.execute(f"DELETE FROM services WHERE ext_id NOT IN ({marks})", ids)
    return len(items)


def refresh_free_counts() -> None:
    """Обновляет «свободно номеров» отдельными запросами к поставщику (дорого, поэтому редко)."""
    if cfg.FSM_MOCK:
        return
    with db.read() as con:
        rows = con.execute("SELECT ext_id FROM services WHERE enabled=1").fetchall()
    client = fsm.client()
    values: list[tuple[int, int]] = []
    for row in rows:
        try:
            values.append((client.free_count(int(row["ext_id"])), int(row["ext_id"])))
        except fsm.FsmError:
            continue
    if not values:
        return
    with db.transaction() as con:
        for free, ext_id in values:
            con.execute("UPDATE services SET free_count=? WHERE ext_id=?", (free, ext_id))


def _price_row(con: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """Считает цену клиента: цена поставщика в центах USD + наценка. Без конвертаций."""
    item = dict(row)
    base_cents = int(item.get("base_usd") or 0)
    markup = item["markup_override"]
    if markup is None:
        markup = markup_percent(con)
    price = calc_price(base_cents, float(markup), min_margin_cents(con))
    item.update(
        base_price=base_cents,
        price=price,
        margin=price - base_cents,
        markup=float(markup),
        price_usd=base_cents / 100,
    )
    return item


def list_services(only_enabled: bool = True) -> list[dict]:
    with db.read() as con:
        sql = "SELECT * FROM services"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY base_usd, name"
        rows = con.execute(sql).fetchall()
        return [_price_row(con, row) for row in rows]


def get_service(ext_id: int) -> dict | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM services WHERE ext_id=?", (ext_id,)).fetchone()
        if row is None:
            return None
        return _price_row(con, row)


# --- деньги -----------------------------------------------------------------


def _txn(con: sqlite3.Connection, user_id: int, kind: str, amount: int,
         order_id: int | None = None, note: str = "") -> None:
    con.execute(
        "INSERT INTO txns(user_id, kind, amount, order_id, note, created_at) VALUES(?,?,?,?,?,?)",
        (user_id, kind, amount, order_id, note, now_iso()),
    )


def credit(user_id: int, amount: int, kind: str = "topup", note: str = "",
           order_id: int | None = None) -> None:
    with db.transaction() as con:
        con.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, user_id))
        _txn(con, user_id, kind, amount, order_id, note)


def admin_adjust(user_id: int, amount: int, note: str = "") -> None:
    credit(user_id, amount, kind="adjust", note=note or "Корректировка администратором")


# --- заказы -----------------------------------------------------------------


class OrderError(Exception):
    pass


def create_order(user_id: int, service_ext: int) -> dict:
    service = get_service(service_ext)
    if service is None:
        raise OrderError("Сервис не найден")
    if not service["enabled"]:
        raise OrderError("Сервис временно отключён")

    price = int(service["price"])
    with db.transaction() as con:
        # атомарное списание: два параллельных запроса не уведут баланс в минус
        cur = con.execute(
            "UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?",
            (price, user_id, price),
        )
        if cur.rowcount != 1:
            raise OrderError("Недостаточно средств на балансе")
        now = now_iso()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=cfg.WAIT_SECONDS)).isoformat(timespec="seconds")
        cur = con.execute(
            "INSERT INTO orders(user_id, service_ext, service_name, base_cost, price, status, created_at, expires_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, service_ext, service["name"], service["base_price"], price, "created", now, expires, now),
        )
        order_id = int(cur.lastrowid)
        _txn(con, user_id, "charge", -price, order_id, f"Номер для {service['name']}")

    try:
        issued = fsm.client().start(service_ext)
    except fsm.FsmError as exc:
        with db.transaction() as con:
            con.execute("UPDATE users SET balance = balance + ? WHERE id=?", (price, user_id))
            con.execute("UPDATE orders SET status='error', updated_at=? WHERE id=?", (now_iso(), order_id))
            _txn(con, user_id, "refund", price, order_id, "Возврат: номер не выдан")
        raise OrderError(f"Поставщик не выдал номер: {exc}") from exc

    base_cost = int(issued.get("base_cost") or service["base_price"])
    with db.transaction() as con:
        con.execute(
            "UPDATE orders SET sid=?, phone=?, status='waiting', base_cost=?, raw=?, updated_at=? WHERE id=?",
            (issued["sid"], issued["phone"], base_cost,
             json.dumps(issued.get("raw", {}), ensure_ascii=False)[:4000], now_iso(), order_id),
        )
    return get_order(order_id) or {}


def get_order(order_id: int) -> dict | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def _expire_if_needed(order: dict) -> dict:
    if order["status"] in ("waiting", "created") and order["expires_at"] <= now_iso():
        with db.transaction() as con:
            cur = con.execute(
                "UPDATE orders SET status='expired', updated_at=? WHERE id=? AND status IN ('waiting','created')",
                (now_iso(), order["id"]),
            )
        if cur.rowcount == 1:
            order = dict(order, status="expired")
    return order


def _finish(order: dict, status: str, code: str | None = None) -> bool:
    """Атомарно переводит заказ в терминальный статус. True — если перешли мы."""
    with db.transaction() as con:
        cur = con.execute(
            "UPDATE orders SET status=?, code=COALESCE(?, code), updated_at=? "
            "WHERE id=? AND status IN ('waiting','created')",
            (status, code, now_iso(), order["id"]),
        )
    return cur.rowcount == 1


def poll_order(order: dict) -> dict:
    order = _expire_if_needed(order)
    if order["status"] != "waiting" or not order["sid"]:
        return order

    try:
        result = fsm.client().poll(order["sid"], wait_seconds=15)
    except fsm.FsmError:
        return order

    code = result.get("code")
    state = (result.get("status") or "").lower()

    if code:
        if _finish(order, "done", str(code)):
            return dict(order, status="done", code=str(code))
        return get_order(order["id"]) or order

    if state in ("cancelled", "expired", "released"):
        # закрываем заказ и возвращаем деньги ровно один раз
        with db.transaction() as con:
            cur = con.execute(
                "UPDATE orders SET status='expired', updated_at=? WHERE id=? AND status IN ('waiting','created')",
                (now_iso(), order["id"]),
            )
            if cur.rowcount == 1:
                con.execute("UPDATE users SET balance = balance + ? WHERE id=?",
                            (order["price"], order["user_id"]))
                _txn(con, order["user_id"], "refund", order["price"], order["id"],
                     "Автовозврат: сессия закрыта поставщиком")
        return dict(order, status="expired")

    return order


def cancel_order(order: dict, user_id: int) -> dict:
    if order["user_id"] != user_id:
        raise OrderError("Чужой заказ")
    if order["status"] != "waiting":
        raise OrderError("Отменить можно только ожидание SMS")

    # если код уже пришёл — отдаём его, деньги не возвращаем
    try:
        result = fsm.client().poll(order["sid"], wait_seconds=1)
    except fsm.FsmError:
        result = {}
    if result.get("code"):
        if _finish(order, "done", str(result["code"])):
            return dict(order, status="done", code=str(result["code"]))
        return get_order(order["id"]) or order

    now = now_iso()
    with db.transaction() as con:
        # сначала «забираем» заказ, потом возвращаем деньги — иначе два клика дадут два возврата
        cur = con.execute(
            "UPDATE orders SET status='cancelled', updated_at=? WHERE id=? AND status='waiting'",
            (now, order["id"]),
        )
        if cur.rowcount != 1:
            raise OrderError("Заказ уже закрыт — обновите страницу")
        con.execute("UPDATE users SET balance = balance + ? WHERE id=?", (order["price"], user_id))
        _txn(con, user_id, "refund", order["price"], order["id"], "Отмена ожидания SMS")

    try:
        fsm.client().cancel(order["sid"])
    except fsm.FsmError:
        pass
    return dict(order, status="cancelled")


def user_orders(user_id: int, limit: int = 50) -> list[dict]:
    with db.read() as con:
        rows = con.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
        ).fetchall()
    out = []
    for row in rows:
        order = _expire_if_needed(dict(row))
        out.append(order)
    return out


def active_order(user_id: int) -> dict | None:
    with db.read() as con:
        row = con.execute(
            "SELECT * FROM orders WHERE user_id=? AND status IN ('waiting','created') ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    return _expire_if_needed(dict(row))


# --- пополнения -------------------------------------------------------------


def create_topup(user_id: int, amount_cents: int, provider: str = "cryptobot") -> dict:
    from . import payments

    low = int(round(cfg.MIN_TOPUP_USD * 100))
    high = int(round(cfg.MAX_TOPUP_USD * 100))
    if amount_cents < low or amount_cents > high:
        raise OrderError(
            f"Сумма должна быть от ${cfg.MIN_TOPUP_USD:g} до ${cfg.MAX_TOPUP_USD:g}"
        )
    if provider not in payments.available_providers():
        raise OrderError("Этот способ оплаты недоступен")
    with db.transaction() as con:
        cur = con.execute(
            "INSERT INTO topups(user_id, provider, amount, status, created_at) VALUES(?,?,?,?,?)",
            (user_id, provider, amount_cents, "pending", now_iso()),
        )
        topup_id = int(cur.lastrowid)

    try:
        invoice = payments.create_invoice(
            provider, amount_cents, f"Пополнение баланса #{topup_id}", f"topup:{topup_id}"
        )
    except payments.PaymentError:
        with db.transaction() as con:
            con.execute("UPDATE topups SET status='failed' WHERE id=?", (topup_id,))
        raise
    with db.transaction() as con:
        con.execute(
            "UPDATE topups SET invoice_id=?, pay_url=? WHERE id=?",
            (invoice["invoice_id"], invoice["pay_url"], topup_id),
        )
    return get_topup(topup_id) or {}


def get_topup(topup_id: int) -> dict | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM topups WHERE id=?", (topup_id,)).fetchone()
    return dict(row) if row else None


def mark_topup_paid(topup_id: int) -> bool:
    """Идемпотентно зачисляет пополнение. True — если зачисление произошло сейчас."""
    with db.transaction() as con:
        row = con.execute("SELECT * FROM topups WHERE id=?", (topup_id,)).fetchone()
        if row is None or row["status"] == "paid":
            return False
        cur = con.execute(
            "UPDATE topups SET status='paid', paid_at=? WHERE id=? AND status<>'paid'",
            (now_iso(), topup_id),
        )
        if cur.rowcount != 1:
            return False
        con.execute("UPDATE users SET balance = balance + ? WHERE id=?", (row["amount"], row["user_id"]))
        _txn(con, row["user_id"], "topup", row["amount"], None, "Пополнение баланса")
    return True


def topup_by_invoice(invoice_id: str) -> dict | None:
    with db.read() as con:
        row = con.execute("SELECT * FROM topups WHERE invoice_id=?", (invoice_id,)).fetchone()
    return dict(row) if row else None


def pending_topups(limit: int = 50) -> list[dict]:
    with db.read() as con:
        rows = con.execute(
            "SELECT * FROM topups WHERE status='pending' AND invoice_id IS NOT NULL "
            "ORDER BY id LIMIT ?", (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def reconcile_topups() -> int:
    """Сверяет «висящие» счета с платёжным сервисом — на случай, если вебхук не дошёл."""
    from . import payments

    credited = 0
    for row in pending_topups():
        status = payments.invoice_status(row["provider"], row["invoice_id"] or "")
        if status == "paid":
            if mark_topup_paid(row["id"]):
                credited += 1
        elif status in ("expired", "cancelled"):
            with db.transaction() as con:
                con.execute("UPDATE topups SET status='failed' WHERE id=? AND status='pending'", (row["id"],))
    return credited


def user_topups(user_id: int, limit: int = 20) -> list[dict]:
    with db.read() as con:
        rows = con.execute(
            "SELECT * FROM topups WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
        ).fetchall()
    return [dict(r) for r in rows]


def user_txns(user_id: int, limit: int = 50) -> list[dict]:
    with db.read() as con:
        rows = con.execute(
            "SELECT * FROM txns WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
        ).fetchall()
    return [dict(r) for r in rows]


# --- админ-статистика -------------------------------------------------------


def stats() -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    with db.read() as con:
        users = con.execute("SELECT COUNT(*) c FROM users WHERE role='user'").fetchone()["c"]
        orders_today = con.execute(
            "SELECT COUNT(*) c FROM orders WHERE created_at >= ?", (today,)
        ).fetchone()["c"]
        done_today = con.execute(
            "SELECT COUNT(*) c FROM orders WHERE status='done' AND created_at >= ?", (today,)
        ).fetchone()["c"]
        revenue = con.execute(
            "SELECT COALESCE(SUM(price),0) s FROM orders WHERE status='done' AND created_at >= ?", (today,)
        ).fetchone()["s"]
        cost = con.execute(
            "SELECT COALESCE(SUM(base_cost),0) s FROM orders WHERE status='done' AND created_at >= ?", (today,)
        ).fetchone()["s"]
        waiting = con.execute("SELECT COUNT(*) c FROM orders WHERE status='waiting'").fetchone()["c"]
        balance = con.execute("SELECT COALESCE(SUM(balance),0) s FROM users").fetchone()["s"]
    avg_check = int(revenue / done_today) if done_today else 0
    return {
        "users": users,
        "orders_today": orders_today,
        "done_today": done_today,
        "revenue_today": revenue,
        "margin_today": revenue - cost,
        "avg_check": avg_check,
        "waiting": waiting,
        "balance_total": balance,
        "conversion": round(done_today / orders_today * 100, 1) if orders_today else 0.0,
    }


def all_orders(limit: int = 100) -> list[dict]:
    with db.read() as con:
        rows = con.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def all_users(limit: int = 100) -> list[dict]:
    with db.read() as con:
        rows = con.execute(
            "SELECT id, username, role, balance, is_active, created_at FROM users ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]
