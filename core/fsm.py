"""Клиент API поставщика (f-sms.pro) + демо-режим.

Обёртка намеренно «терпимая»: имена полей в ответах поставщика могут отличаться,
поэтому значения достаются по списку вероятных ключей, а сырой ответ сохраняется
в заказе для отладки. Когда появятся реальные креды — правится только этот файл.
"""
from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import cfg


class FsmError(Exception):
    pass


# Cloudflare у f-sms отбивает запросы без браузерного User-Agent (код 1010),
# поэтому представляемся обычным браузером.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _pick(data: dict, *names, default=None):
    for name in names:
        if isinstance(data, dict) and data.get(name) is not None:
            return data[name]
    return default


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class FsmClient:
    """Боевой клиент. Авторизация — cookie auth_token либо API-ключ."""

    def __init__(self) -> None:
        self.base = cfg.FSM_BASE_URL
        self.timeout = cfg.FSM_TIMEOUT
        self._token: str | None = None
        self._lock = threading.Lock()

    # --- транспорт -----------------------------------------------------
    def _login(self) -> str | None:
        if not (cfg.FSM_LOGIN and cfg.FSM_PASSWORD):
            raise FsmError("Не заданы FSM_LOGIN / FSM_PASSWORD (или FSM_API_KEY)")
        body = json.dumps({"username": cfg.FSM_LOGIN, "password": cfg.FSM_PASSWORD}).encode()
        req = urllib.request.Request(self.base + "/api/login", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", BROWSER_UA)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                cookie = resp.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:120]
            except Exception:
                pass
            raise FsmError(f"Логин не принят: HTTP {exc.code} {detail}".strip()) from exc
        except urllib.error.URLError as exc:
            raise FsmError(f"Поставщик недоступен: {exc.reason}") from exc

        token = None
        for chunk in cookie.split(","):
            for part in chunk.split(";"):
                part = part.strip()
                if part.startswith("auth_token="):
                    token = part.split("=", 1)[1]
        if not token:
            try:
                token = _pick(json.loads(raw or b"{}"), "auth_token", "token")
            except Exception:
                token = None
        if not token:
            raise FsmError("Поставщик не вернул auth_token")
        self._token = token
        return token

    def _auth_token(self) -> str | None:
        if cfg.FSM_API_KEY:
            return None
        with self._lock:
            if not self._token:
                self._login()
            return self._token

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 payload: dict | None = None, retry: bool = True) -> dict:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", BROWSER_UA)
        if data is not None:
            req.add_header("Content-Type", "application/json")

        if cfg.FSM_API_KEY:
            req.add_header(cfg.FSM_API_KEY_HEADER, cfg.FSM_API_KEY)
        else:
            token = self._auth_token()
            req.add_header("Cookie", f"auth_token={token}")

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and retry and not cfg.FSM_API_KEY:
                with self._lock:
                    self._token = None
                return self._request(method, path, params=params, payload=payload, retry=False)
            detail = ""
            try:
                detail = json.loads(exc.read() or b"{}").get("detail", "")
            except Exception:
                pass
            raise FsmError(f"Поставщик вернул HTTP {exc.code} {detail}".strip()) from exc
        except urllib.error.URLError as exc:
            raise FsmError(f"Поставщик недоступен: {exc.reason}") from exc

        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise FsmError("Поставщик вернул не JSON") from exc
        return parsed if isinstance(parsed, dict) else {"items": parsed}

    # --- операции ------------------------------------------------------
    def services(self) -> list[dict]:
        # /api/services доступен только админу поставщика; обычному аккаунту — публичный список
        try:
            data = self._request("GET", "/api/services/public")
        except FsmError:
            data = self._request("GET", "/api/services")
        items = data.get("items") if isinstance(data, dict) else data
        if items is None and isinstance(data, dict):
            for key in ("services", "data", "result"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
        result = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            ext_id = _pick(item, "id", "service_id", "serviceId")
            name = _pick(item, "name", "title", "service", "code")
            if ext_id is None or not name:
                continue
            price = _pick(item, "price", "cost", "amount", "price_rub", default=0)
            free = _pick(item, "free", "free_count", "available")
            try:
                price_usd = float(price)
            except (TypeError, ValueError):
                price_usd = 0.0
            result.append({
                "ext_id": _as_int(ext_id),
                "name": str(name),
                "price_usd": price_usd,          # поставщик считает в долларах
                "free_count": None if free is None else _as_int(free),
            })
        return result

    def free_count(self, service_ext: int) -> int:
        data = self._request("GET", "/api/pool/free-count", params={"service_id": service_ext})
        return _as_int(_pick(data, "free", "count", "free_count", "available"), 0)

    def start(self, service_ext: int) -> dict:
        data = self._request("POST", "/sessions/start", params={"service_id": service_ext})
        sid = _pick(data, "sid", "session_id", "sessionId", "id")
        phone = _pick(data, "phone", "number", "phone_number", "msisdn")
        if not sid or not phone:
            raise FsmError(f"Неожиданный ответ на выдачу номера: {json.dumps(data, ensure_ascii=False)[:300]}")
        # фактическую закупочную цену берём из каталога: в ответе она в долларах,
        # а нам нужны рубли — пересчёт делает вызывающий код
        return {"sid": str(sid), "phone": str(phone), "base_cost": 0, "raw": data}

    def poll(self, sid: str, wait_seconds: int = 20) -> dict:
        data = self._request("POST", "/poll", payload={"sid": sid, "timeout": wait_seconds})
        code = _pick(data, "code", "sms_code", "message_code", "text")
        status = str(_pick(data, "status", "state", default="waiting"))
        return {"code": str(code) if code else None, "status": status, "raw": data}

    def cancel(self, sid: str) -> dict:
        return self._request("POST", f"/sessions/{urllib.parse.quote(sid)}/cancel")

    def release(self, sid: str, mark_used: bool = False) -> dict:
        return self._request(
            "POST", f"/sessions/{urllib.parse.quote(sid)}/release",
            params={"mark_used": "true" if mark_used else "false"},
        )

    def wallet(self) -> dict:
        return self._request("GET", "/api/me/wallet")


class MockFsm:
    """Демо-поставщик: номера выдаются, код «приходит» через несколько секунд."""

    DEMO = [
        ("Telegram", 1.5), ("WhatsApp", 1.2), ("Google", 0.8), ("VK", 0.6),
        ("Discord", 0.9), ("TikTok", 1.0), ("Instagram", 1.4), ("X (Twitter)", 1.3),
        ("Uber", 1.1), ("Steam", 0.7), ("Avito", 0.5), ("Yandex", 0.3),
    ]

    def __init__(self) -> None:
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._seq = 100

    def services(self) -> list[dict]:
        out = []
        for idx, (name, price_usd) in enumerate(self.DEMO, start=1):
            out.append({
                "ext_id": idx,
                "name": name,
                "price_usd": price_usd,
                "free_count": random.randint(0, 40),
            })
        return out

    def free_count(self, service_ext: int) -> int:
        return random.randint(0, 40)

    def start(self, service_ext: int) -> dict:
        with self._lock:
            self._seq += 1
            sid = f"demo-{self._seq}"
            phone = f"+7 9{random.randint(10, 99)} {random.randint(100, 999)}-{random.randint(10, 99)}-{random.randint(10, 99)}"
            self._sessions[sid] = {
                "phone": phone,
                "created": time.time(),
                "code": f"{random.randint(100000, 999999)}",
                "deliver_after": random.uniform(5, 12),
                "state": "waiting",
            }
        return {"sid": sid, "phone": phone, "base_cost": 0, "raw": {"demo": True}}

    def poll(self, sid: str, wait_seconds: int = 20) -> dict:
        deadline = time.time() + min(wait_seconds, 20)
        while time.time() < deadline:
            with self._lock:
                session = self._sessions.get(sid)
                if session is None:
                    return {"code": None, "status": "expired", "raw": {}}
                if session["state"] == "cancelled":
                    return {"code": None, "status": "cancelled", "raw": {}}
                if time.time() - session["created"] >= session["deliver_after"]:
                    session["state"] = "done"
                    return {"code": session["code"], "status": "done", "raw": {"demo": True}}
            time.sleep(0.4)
        return {"code": None, "status": "waiting", "raw": {}}

    def cancel(self, sid: str) -> dict:
        with self._lock:
            if sid in self._sessions:
                self._sessions[sid]["state"] = "cancelled"
        return {"ok": True}

    def release(self, sid: str, mark_used: bool = False) -> dict:
        return self.cancel(sid)

    def wallet(self) -> dict:
        return {"balance": 20000, "currency": "USD", "demo": True}


_client = None


def client():
    global _client
    if _client is None:
        _client = MockFsm() if cfg.FSM_MOCK else FsmClient()
    return _client
