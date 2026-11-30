"""Точка входа: маршруты панели.  Запуск:  python app.py"""
from __future__ import annotations

import collections
import re
import threading
import time
import urllib.parse

from core import db, domain, fsm, payments
from core import http as web
from core.config import cfg
from core.http import HttpError, Response, route, safe_path, site_render
from core.util import (full_dt, money, money_short, seconds_left, short_dt,
                       status_label, usd_to_cents)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
LOGIN_WINDOW = 600
LOGIN_LIMIT = 12

# простое скользящее окно: ключ -> список отметок времени
_BUCKETS: dict[str, collections.deque] = {}
_BUCKETS_LOCK = threading.Lock()


def _hit(key: str, limit: int, window: int) -> bool:
    """True, если лимит превышен. Заодно чистит старые записи."""
    now = time.time()
    with _BUCKETS_LOCK:
        bucket = _BUCKETS.setdefault(key, collections.deque(maxlen=limit * 2))
        while bucket and now - bucket[0] > window:
            bucket.popleft()
        if len(bucket) >= limit:
            return True
        bucket.append(now)
        if len(_BUCKETS) > 5000:  # защита от роста памяти
            for stale in [k for k, v in _BUCKETS.items() if not v or now - v[-1] > window]:
                _BUCKETS.pop(stale, None)
        return False


def _base_ctx() -> dict:
    return {
        "money": money,
        "money_short": money_short,
        "status_label": status_label,
        "short_dt": short_dt,
        "full_dt": full_dt,
        "seconds_left": seconds_left,
        "min_topup": cfg.MIN_TOPUP_USD,
        "max_topup": cfg.MAX_TOPUP_USD,
        "cfg": cfg,
    }


def _toast_redirect(url: str, *, ok: str = "", err: str = "") -> Response:
    sep = "&" if "?" in url else "?"
    suffix = ("ok=" + urllib.parse.quote(ok, safe="")) if ok else (
        ("err=" + urllib.parse.quote(err, safe="")) if err else "")
    return Response.redirect(safe_path(url) + (sep + suffix if suffix else ""))


# --- публичные страницы -----------------------------------------------------


@route("GET", "/", guard=None)
def landing(req: web.Request) -> Response:
    if req.user:
        return Response.redirect("/app")
    services = domain.list_services(only_enabled=True)
    cheapest = min((s["price"] for s in services), default=None)
    return Response.html(site_render(
        "landing.html", req, services=services[:8], cheapest=cheapest, **_base_ctx(),
    ))


@route("GET", "/login", guard=None)
def login_page(req: web.Request) -> Response:
    if req.user:
        return Response.redirect("/app")
    return Response.html(site_render(
        "login.html", req, next=safe_path(req.query.get("next", "/app")), **_base_ctx(),
    ))


@route("POST", "/login", guard=None)
def login_submit(req: web.Request) -> Response:
    if _hit(f"login:{req.client_ip}", LOGIN_LIMIT, LOGIN_WINDOW):
        return _toast_redirect("/login", err="Слишком много попыток. Подождите 10 минут.")
    username = req.get("username").strip()[:64]
    password = req.get("password")[:128]
    if not username or not password:
        return _toast_redirect("/login", err="Введите логин и пароль")
    user = domain.authenticate(username, password)
    if user is None:
        return _toast_redirect("/login", err="Неверный логин или пароль")
    token = domain.open_session(user["id"])
    resp = Response.redirect(safe_path(req.get("next") or "/app"))
    resp.set_cookie("sid", token, max_age=60 * 60 * 24 * 30)
    return resp


@route("GET", "/register", guard=None)
def register_page(req: web.Request) -> Response:
    if req.user:
        return Response.redirect("/app")
    return Response.html(site_render("register.html", req, **_base_ctx()))


@route("POST", "/register", guard=None)
def register_submit(req: web.Request) -> Response:
    if _hit(f"register:{req.client_ip}", 8, LOGIN_WINDOW):
        return _toast_redirect("/register", err="Слишком много попыток. Подождите немного.")
    username = req.get("username").strip()
    password = req.get("password")
    if not USERNAME_RE.match(username):
        return _toast_redirect("/register", err="Логин: 3–32 символа — латиница, цифры, . - _")
    if len(password) < 8:
        return _toast_redirect("/register", err="Пароль — минимум 8 символов")
    try:
        user_id = domain.create_user(username, password)
    except ValueError as exc:
        return _toast_redirect("/register", err=str(exc))
    token = domain.open_session(user_id)
    resp = Response.redirect("/app")
    resp.set_cookie("sid", token, max_age=60 * 60 * 24 * 30)
    return resp


@route("GET", "/logout", guard=None)
def logout(req: web.Request) -> Response:
    if req.session_token:
        domain.close_session(req.session_token)
    resp = Response.redirect("/")
    resp.delete_cookie("sid")
    return resp


@route("GET", "/terms", guard=None)
def terms(req: web.Request) -> Response:
    return Response.html(site_render("terms.html", req, **_base_ctx()))


@route("GET", "/api/health", guard=None)
def health(req: web.Request) -> Response:
    return Response.json({"ok": True, "brand": cfg.BRAND, "provider": "mock" if cfg.FSM_MOCK else "live"})


# --- кабинет ----------------------------------------------------------------


@route("GET", "/app")
def panel(req: web.Request) -> Response:
    services = domain.list_services(only_enabled=True)
    for service in services:
        service["disabled_attr"] = ""
    order = domain.active_order(req.user["id"])
    return Response.html(site_render(
        "app.html", req, services=services, order=order,
        balance=req.user["balance"], **_base_ctx(),
    ))


@route("GET", "/app/catalog.json")
def catalog_json(req: web.Request) -> Response:
    services = domain.list_services(only_enabled=True)
    return Response.json({"services": [
        {"id": s["ext_id"], "name": s["name"], "price": s["price"],
         "price_text": money(s["price"]), "free": s["free_count"]}
        for s in services
    ]})


@route("POST", "/app/order")
def create_order(req: web.Request) -> Response:
    if _hit(f"order:{req.user['id']}", 20, 60):
        return _toast_redirect("/app", err="Слишком часто. Подождите минуту.")
    try:
        service_ext = int(req.get("service"))
    except (TypeError, ValueError):
        return _toast_redirect("/app", err="Некорректный сервис")
    try:
        order = domain.create_order(req.user["id"], service_ext)
    except domain.OrderError as exc:
        return _toast_redirect("/app", err=str(exc))
    except fsm.FsmError as exc:
        return _toast_redirect("/app", err=f"Ошибка поставщика: {exc}")
    return Response.redirect(f"/app?order={order['id']}")


@route("GET", r"/app/order/(?P<order_id>\d+)\.json")
def order_json(req: web.Request, order_id: str) -> Response:
    order = domain.get_order(int(order_id))
    if order is None or order["user_id"] != req.user["id"]:
        return Response.json({"error": "not found"}, 404)
    order = domain.poll_order(order)
    return Response.json({
        "id": order["id"],
        "status": order["status"],
        "status_label": status_label(order["status"]),
        "code": order["code"],
        "phone": order["phone"],
        "price": order["price"],
        "price_text": money(order["price"]),
        "seconds_left": seconds_left(order["expires_at"]),
        "can_cancel": order["status"] == "waiting",
    })


@route("POST", r"/app/order/(?P<order_id>\d+)/cancel")
def cancel_order(req: web.Request, order_id: str) -> Response:
    order = domain.get_order(int(order_id))
    if order is None or order["user_id"] != req.user["id"]:
        raise HttpError(404, "Заказ не найден")
    try:
        result = domain.cancel_order(order, req.user["id"])
    except domain.OrderError as exc:
        return _toast_redirect("/app", err=str(exc))
    if result["status"] == "done":
        return _toast_redirect(f"/app?order={order['id']}", ok="Код уже пришёл — заберите его выше")
    return _toast_redirect("/app", ok="Ожидание отменено, деньги вернулись на баланс")


@route("GET", "/app/history")
def history(req: web.Request) -> Response:
    orders = domain.user_orders(req.user["id"], limit=100)
    return Response.html(site_render(
        "history.html", req, orders=orders, balance=req.user["balance"], **_base_ctx(),
    ))


@route("GET", "/app/password")
def password_page(req: web.Request) -> Response:
    return Response.html(site_render("password.html", req, **_base_ctx()))


@route("POST", "/app/password")
def password_submit(req: web.Request) -> Response:
    if _hit(f"pwd:{req.user['id']}", 5, 600):
        return _toast_redirect("/app/password", err="Слишком много попыток. Подождите.")
    current = req.get("current")[:128]
    new = req.get("new")[:128]
    if len(new) < 8:
        return _toast_redirect("/app/password", err="Новый пароль — минимум 8 символов")
    if not domain.change_password(req.user["id"], current, new):
        return _toast_redirect("/app/password", err="Текущий пароль указан неверно")
    resp = _toast_redirect("/login", ok="Пароль изменён — войдите заново")
    resp.delete_cookie("sid")
    return resp


# --- кошелёк ----------------------------------------------------------------


@route("GET", "/app/wallet")
def wallet(req: web.Request) -> Response:
    names = payments.available_providers()
    methods = [
        {"name": name, "title": payments.provider_title(name),
         "checked": "checked" if name == cfg.DEFAULT_PROVIDER or (len(names) == 1) else ""}
        for name in names
    ]
    return Response.html(site_render(
        "wallet.html", req,
        balance=req.user["balance"],
        topups=domain.user_topups(req.user["id"]),
        txns=domain.user_txns(req.user["id"], limit=30),
        methods=methods,
        **_base_ctx(),
    ))


@route("POST", "/app/topup")
def topup(req: web.Request) -> Response:
    if _hit(f"topup:{req.user['id']}", 10, 600):
        return _toast_redirect("/app/wallet", err="Слишком много счетов. Подождите.")
    amount = usd_to_cents(req.get("amount"))
    if amount <= 0:
        return _toast_redirect("/app/wallet", err="Некорректная сумма")
    provider = req.get("provider") or cfg.DEFAULT_PROVIDER
    try:
        record = domain.create_topup(req.user["id"], amount, provider)
    except domain.OrderError as exc:
        return _toast_redirect("/app/wallet", err=str(exc))
    except payments.PaymentError as exc:
        return _toast_redirect("/app/wallet", err=str(exc))
    return Response.redirect(record["pay_url"] or "/app/wallet")


@route("GET", r"/app/topup/mock/(?P<invoice>[-\w:.]+)")
def mock_topup_page(req: web.Request, invoice: str) -> Response:
    if not cfg.PAYMENTS_MOCK:
        raise HttpError(404, "Страница недоступна")
    return Response.html(site_render("mock_pay.html", req, invoice=invoice, **_base_ctx()))


@route("POST", r"/app/topup/mock/(?P<invoice>[-\w:.]+)")
def mock_topup_confirm(req: web.Request, invoice: str) -> Response:
    if not cfg.PAYMENTS_MOCK:
        raise HttpError(404, "Страница недоступна")
    record = domain.topup_by_invoice(invoice)
    if record is None or record["user_id"] != req.user["id"]:
        return _toast_redirect("/app/wallet", err="Счёт не найден")
    if domain.mark_topup_paid(record["id"]):
        return _toast_redirect("/app/wallet", ok="Баланс пополнен (демо-платёж)")
    return _toast_redirect("/app/wallet", err="Платёж уже зачислен")


@route("POST", "/api/payments/cryptobot/webhook", guard=None)
def cryptobot_webhook(req: web.Request) -> Response:
    if not payments.verify_webhook("cryptobot", req.headers, req.body):
        raise HttpError(403, "Bad signature")
    data = req.json()
    payload = str(data.get("payload", ""))
    status = str(data.get("status", "")).lower()
    if payload.startswith("topup:") and status == "paid":
        raw_id = payload.split(":", 1)[1]
        if raw_id.isdigit():
            domain.mark_topup_paid(int(raw_id))
    return Response.json({"ok": True})


@route("POST", "/api/payments/xrocket/webhook", guard=None)
def xrocket_webhook(req: web.Request) -> Response:
    if not payments.verify_webhook("xrocket", req.headers, req.body):
        raise HttpError(403, "Bad signature")
    data = req.json()
    body = data.get("data") or {}
    invoice = body.get("invoice") or body
    status = str(invoice.get("status") or body.get("status") or "").lower()
    client_id = str(invoice.get("clientInvoiceId") or "")
    if status == "paid" and client_id.startswith("topup:"):
        raw_id = client_id.split(":", 1)[1]
        if raw_id.isdigit():
            domain.mark_topup_paid(int(raw_id))
    return Response.json({"ok": True})


# --- админка ----------------------------------------------------------------


def _markup_value() -> str:
    with db.read() as con:
        return db.get_setting(con, "markup_percent", "50") or "50"


def _min_margin_value() -> str:
    with db.read() as con:
        return db.get_setting(con, "min_margin_usd", "0.02") or "0.02"


@route("GET", "/admin", guard="admin")
def admin_index(req: web.Request) -> Response:
    services = domain.list_services(only_enabled=False)
    example = services[0] if services else None
    return Response.html(site_render(
        "admin.html", req,
        stats=domain.stats(),
        services=services,
        orders=domain.all_orders(limit=30),
        users=domain.all_users(limit=30),
        markup=_markup_value(),
        min_margin=_min_margin_value(),
        example=example,
        **_base_ctx(),
    ))


@route("POST", "/admin/settings", guard="admin")
def admin_settings(req: web.Request) -> Response:
    try:
        markup = float(req.get("markup").replace(",", "."))
        min_margin = float(req.get("min_margin").replace(",", "."))
    except (TypeError, ValueError):
        return _toast_redirect("/admin", err="Некорректные числа")
    if not (0 <= markup <= 1000):
        return _toast_redirect("/admin", err="Наценка должна быть в пределах 0…1000 %")
    if not (0 <= min_margin <= 100):
        return _toast_redirect("/admin", err="Минимальная маржа — от 0 до 100 $")
    with db.transaction() as con:
        db.set_setting(con, "markup_percent", f"{markup:g}")
        db.set_setting(con, "min_margin_usd", f"{min_margin:g}")
    return _toast_redirect("/admin", ok="Настройки сохранены")


@route("POST", "/admin/sync", guard="admin")
def admin_sync(req: web.Request) -> Response:
    try:
        count = domain.sync_services()
    except fsm.FsmError as exc:
        return _toast_redirect("/admin", err=f"Синхронизация не удалась: {exc}")
    return _toast_redirect("/admin", ok=f"Загружено сервисов: {count}")


@route("POST", r"/admin/service/(?P<ext_id>\d+)", guard="admin")
def admin_service(req: web.Request, ext_id: str) -> Response:
    enabled = 1 if req.get("enabled") == "1" else 0
    raw_markup = req.get("markup_override", "").strip().replace(",", ".")
    markup: float | None
    if raw_markup == "":
        markup = None
    else:
        try:
            markup = float(raw_markup)
        except ValueError:
            return _toast_redirect("/admin", err="Наценка сервиса — число или пусто")
        if not (0 <= markup <= 1000):
            return _toast_redirect("/admin", err="Наценка сервиса — от 0 до 1000 %")
    with db.transaction() as con:
        con.execute(
            "UPDATE services SET enabled=?, markup_override=? WHERE ext_id=?",
            (enabled, markup, int(ext_id)),
        )
    return _toast_redirect("/admin", ok="Сервис обновлён")


@route("POST", r"/admin/user/(?P<user_id>\d+)/balance", guard="admin")
def admin_user_balance(req: web.Request, user_id: str) -> Response:
    amount = usd_to_cents(req.get("amount"))
    if amount == 0:
        return _toast_redirect("/admin", err="Сумма равна нулю")
    if abs(amount) > 100_000_00:
        return _toast_redirect("/admin", err="Слишком большая сумма")
    note = req.get("note", "").strip()[:200]
    domain.admin_adjust(int(user_id), amount, note)
    return _toast_redirect("/admin", ok="Баланс изменён")


# --- фон и запуск -----------------------------------------------------------


def _background_tasks() -> None:
    """Доступность номеров и сверка неоплаченных счетов."""
    time.sleep(10)
    while True:
        try:
            domain.refresh_free_counts()
        except Exception:  # noqa: BLE001
            pass
        try:
            domain.reconcile_topups()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(180)


def bootstrap() -> None:
    db.init_db()
    db.seed_settings({
        "markup_percent": f"{cfg.MARKUP_PERCENT:g}",
        "min_margin_usd": f"{cfg.MIN_MARGIN_USD:g}",
    })
    password = domain.ensure_admin()
    if password:
        print("\n  Создан администратор:")
        print(f"    логин:  {cfg.ADMIN_LOGIN}")
        print(f"    пароль: {password}")
        print("  Сохраните его и задайте ADMIN_PASSWORD в .env\n")
    with db.read() as con:
        count = con.execute("SELECT COUNT(*) c FROM services").fetchone()["c"]
    if count == 0:
        try:
            domain.sync_services()
        except Exception as exc:  # поставщик может быть недоступен — не падаем
            print(f"  Каталог не загружен: {exc}")
    threading.Thread(target=_background_tasks, daemon=True).start()


if __name__ == "__main__":
    bootstrap()
    web.serve()
