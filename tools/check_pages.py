"""Быстрая проверка вёрстки: рендерит все страницы и ищет артефакты шаблонов.

Запуск (из каталога smshub):  python tools/check_pages.py
"""
from __future__ import annotations

import http.cookiejar
import os
import pathlib
import sys
import threading
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DB_PATH", str(ROOT / "data" / "check.db"))
os.environ.setdefault("FSM_MOCK", "1")
os.environ.setdefault("PAYMENTS_MOCK", "1")
os.environ.setdefault("ADMIN_LOGIN", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "adminpass123")
os.environ.setdefault("SECRET_KEY", "check")

import app as panel  # noqa: E402
from core import http as web  # noqa: E402

USER = "user1"


def main() -> int:
    panel.bootstrap()
    server = web.PanelServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def csrf() -> str:
        return next((c.value for c in jar if c.name == "csrf"), "")

    def post(path: str, data: dict) -> str:
        data = {**data, "csrf": csrf()}
        req = urllib.request.Request(base + path, data=urllib.parse.urlencode(data).encode())
        return opener.open(req, timeout=20).read().decode()

    def get(path: str):
        return opener.open(base + path, timeout=20)

    results: list[tuple[str, int, list[str]]] = []

    def check(path: str, name: str) -> None:
        body = get(path).read().decode()
        issues = []
        if "{{" in body or "{%" in body:
            issues.append("неотрендеренный тег")
        if ">None<" in body:
            issues.append("None в разметке")
        results.append((name, len(body), issues))

    for path, name in {"/": "landing", "/login": "login", "/register": "register", "/terms": "terms"}.items():
        check(path, name)

    get("/register")
    landing = post("/register", {"username": USER, "password": "checkpass123"})
    logged_in = "Каталог сервисов" in landing

    for path, name in {"/app": "panel", "/app/history": "history", "/app/wallet": "wallet",
                       "/app/password": "password"}.items():
        check(path, name)

    jar.clear()
    get("/login")
    post("/login", {"username": os.environ["ADMIN_LOGIN"], "password": "adminpass123"})
    check("/admin", "admin")

    problems = 0
    for name, size, issues in results:
        print(f"{name:9} {size:6} байт  {'OK' if not issues else ', '.join(issues)}")
        problems += len(issues)

    print("регистрация:", "вход выполнен" if logged_in else "НЕ УДАЛАСЬ")
    server.shutdown()
    return 1 if problems or not logged_in else 0


if __name__ == "__main__":
    raise SystemExit(main())
