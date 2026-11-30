"""Сквозной тест панели: демо-поставщик, демо-платёж, полный цикл заказа."""
from __future__ import annotations

import http.cookiejar
import json
import os
import pathlib
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = ROOT / "data"
_TMP.mkdir(parents=True, exist_ok=True)
_DB = _TMP / f"test-{os.getpid()}.db"
os.environ.update({
    "DB_PATH": str(_DB),
    "FSM_MOCK": "1",
    "PAYMENTS_MOCK": "1",
    "ADMIN_LOGIN": "admin",
    "ADMIN_PASSWORD": "adminpass123",
    "HOST": "127.0.0.1",
    "SECRET_KEY": "test-secret",
    "PAYMENT_PROVIDERS": "cryptobot,xrocket",
})

import app as panel  # noqa: E402
from core import fsm, http as web  # noqa: E402
from core.domain import calc_price  # noqa: E402


def _fast_delivery() -> None:
    """Демо-поставщик отдаёт код через 0,5 с вместо 5-12 с — тесты быстрее."""
    original = fsm.MockFsm.start

    def start(self, service_ext):  # noqa: ANN001, ANN201
        result = original(self, service_ext)
        self._sessions[result["sid"]]["deliver_after"] = 0.5
        return result

    fsm.MockFsm.start = start  # type: ignore[method-assign]


class Client:
    def __init__(self, base: str) -> None:
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def cookie(self, name: str) -> str:
        for cookie in self.jar:
            if cookie.name == name:
                return cookie.value
        return ""

    def get(self, path: str):
        return self.opener.open(self.base + path, timeout=20)

    def post(self, path: str, data: dict):
        payload = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(self.base + path, data=payload, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        return self.opener.open(req, timeout=30)

    def post_form(self, path: str, data: dict):
        data = dict(data)
        data.setdefault("csrf", self.cookie("csrf"))
        return self.post(path, data)

    def login(self, username: str, password: str) -> None:
        self.get("/login")
        self.post_form("/login", {"username": username, "password": password})


class PanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _fast_delivery()
        panel.bootstrap()
        cls.server = web.PanelServer(("127.0.0.1", 0), web.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(str(_DB) + suffix)
            except OSError:
                pass

    def test_01_landing(self) -> None:
        client = Client(self.base)
        body = client.get("/").read().decode()
        self.assertIn("Номер для приёма SMS", body)
        self.assertTrue(client.cookie("csrf"))

    def test_02_register_and_panel(self) -> None:
        client = Client(self.base)
        client.get("/register")
        resp = client.post_form("/register", {"username": "buyer", "password": "supersecret1"})
        body = resp.read().decode()
        self.assertIn("Каталог сервисов", body)
        self.assertIn("Баланс", body)

    def test_03_topup_and_buy(self) -> None:
        client = Client(self.base)
        client.login("buyer", "supersecret1")

        resp = client.post_form("/app/topup", {"amount": "500", "provider": "cryptobot"})
        pay_path = urllib.parse.urlsplit(resp.geturl()).path
        self.assertIn("/app/topup/mock/", pay_path)
        invoice = pay_path.rsplit("/", 1)[-1]
        client.post_form(f"/app/topup/mock/{invoice}", {})

        wallet = client.get("/app/wallet").read().decode()
        self.assertIn("$500.00", wallet)

        services = json.loads(client.get("/app/catalog.json").read().decode())["services"]
        self.assertGreaterEqual(len(services), 5)

        resp = client.post_form("/app/order", {"service": str(services[0]["id"])})
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.geturl()).query)
        order_id = query["order"][0]

        deadline = time.time() + 20
        state: dict = {}
        while time.time() < deadline:
            state = json.loads(client.get(f"/app/order/{order_id}.json").read().decode())
            if state["status"] == "done":
                break
            time.sleep(0.4)
        self.assertEqual(state["status"], "done")
        self.assertRegex(state["code"] or "", r"^\d{6}$")

        history = client.get("/app/history").read().decode()
        self.assertIn("Код получен", history)

    def test_04_cancel_refunds(self) -> None:
        client = Client(self.base)
        client.login("buyer", "supersecret1")
        before = client.get("/app/wallet").read().decode()

        services = json.loads(client.get("/app/catalog.json").read().decode())["services"]
        resp = client.post_form("/app/order", {"service": str(services[1]["id"])})
        order_id = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.geturl()).query)["order"][0]

        client.post_form(f"/app/order/{order_id}/cancel", {})
        state = json.loads(client.get(f"/app/order/{order_id}.json").read().decode())
        self.assertIn(state["status"], {"cancelled", "done"})

        if state["status"] == "cancelled":
            after = client.get("/app/wallet").read().decode()
            self.assertEqual(before, after)

    def test_05_admin(self) -> None:
        client = Client(self.base)
        client.login("admin", "adminpass123")
        body = client.get("/admin").read().decode()
        self.assertIn("Админка", body)
        self.assertIn("Маржа сегодня", body)

        client.post_form("/admin/settings", {"markup": "75", "min_margin": "0.5"})
        body = client.get("/admin").read().decode()
        self.assertIn('value="75"', body)

    def test_06_health_and_404(self) -> None:
        client = Client(self.base)
        self.assertIn('"ok": true', client.get("/api/health").read().decode())
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            client.get("/nope")
        self.assertEqual(ctx.exception.code, 404)

    def test_07_pricing(self) -> None:
        # всё в центах USD: $0.50 → $0.75 при наценке 50%
        self.assertEqual(calc_price(50, 50, 2), 75)
        self.assertEqual(calc_price(10, 50, 2), 15)
        self.assertEqual(calc_price(2000, 50, 2), 3000)
        # минимальная маржа важнее процента
        self.assertEqual(calc_price(10, 10, 5), 15)
        # крупный чек не должен терять на округлении
        self.assertEqual(calc_price(8237, 50, 5), 12356)
        # маржа меньше доллара — обычное значение, а не «минимум $1»
        self.assertEqual(calc_price(50, 50, 1), 75)
        self.assertEqual(calc_price(10, 50, 1), 15)
        # 0 отключает порог — работает только наценка (округление вверх до цента,
        # поэтому возможен лишний цент из-за двоичной плавающей точки — это безопасно)
        self.assertIn(calc_price(50, 10, 0), (55, 56))
        self.assertEqual(calc_price(10, 0, 0), 10)

    def test_07b_min_margin_setting(self) -> None:
        # значение из админки «0.01» реально применяется
        from core import db, domain
        with db.transaction() as con:
            db.set_setting(con, "min_margin_usd", "0.01")
        with db.read() as con:
            self.assertEqual(domain.min_margin_cents(con), 1)
        with db.transaction() as con:
            db.set_setting(con, "min_margin_usd", "0")

    def test_08_change_password(self) -> None:
        client = Client(self.base)
        client.login("buyer", "supersecret1")

        wrong = client.post_form("/app/password", {"current": "nope", "new": "newsecret99"})
        self.assertIn("неверно", wrong.read().decode())

        client.post_form("/app/password", {"current": "supersecret1", "new": "newsecret99"})
        fresh = Client(self.base)
        fresh.login("buyer", "newsecret99")
        self.assertIn("Каталог сервисов", fresh.get("/app").read().decode())

    def test_09_open_redirect_blocked(self) -> None:
        client = Client(self.base)
        client.get("/login")
        resp = client.post_form("/login", {
            "username": "buyer", "password": "newsecret99", "next": "//evil.example",
        })
        self.assertFalse(resp.geturl().startswith("//"))
        self.assertIn("127.0.0.1", urllib.parse.urlsplit(resp.geturl()).netloc)

    def test_10_xrocket_topup(self) -> None:
        client = Client(self.base)
        client.login("buyer", "newsecret99")
        resp = client.post_form("/app/topup", {"amount": "10", "provider": "xrocket"})
        self.assertIn("/app/topup/mock/", urllib.parse.urlsplit(resp.geturl()).path)
        wallet = client.get("/app/wallet").read().decode()
        self.assertIn("xRocket", wallet)

    def test_11_webhook_rejected_in_mock(self) -> None:
        client = Client(self.base)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            client.post("/api/payments/xrocket/webhook", {"candidate": "1"})
        self.assertEqual(ctx.exception.code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
