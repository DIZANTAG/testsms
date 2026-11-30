"""Платежи: CryptoBot и xRocket Pay. Выставление счетов, проверка статуса, вебхуки."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import cfg
from .security import webhook_signature

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

REPLAY_WINDOW_MS = 5 * 60 * 1000


class PaymentError(Exception):
    pass


# --- общее ------------------------------------------------------------------


def available_providers() -> list[str]:
    """Провайдеры, для которых есть токен (в демо-режиме — все включённые)."""
    result = []
    for name in cfg.PAYMENT_PROVIDERS:
        if cfg.PAYMENTS_MOCK:
            result.append(name)
        elif name == "cryptobot" and cfg.CRYPTOBOT_TOKEN:
            result.append(name)
        elif name == "xrocket" and cfg.XROCKET_TOKEN:
            result.append(name)
    return result or [(cfg.PAYMENT_PROVIDERS or ["cryptobot"])[0]]


def to_usdt(amount_cents: int) -> float:
    """Баланс в долларах, счёт в USDT — 1:1, без курсовых конвертаций."""
    return round(amount_cents / 100, 2)


def _http(method: str, url: str, *, headers: dict, payload: dict | None = None,
          timeout: int = 25) -> tuple[int, dict | str]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", UA)
    for key, value in headers.items():
        req.add_header(key, value)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return resp.status, raw[:300].decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read()[:500].decode("utf-8", "replace")
        return exc.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PaymentError(f"платёжный сервис недоступен: {exc}") from exc


# --- CryptoBot --------------------------------------------------------------


def _cryptobot_invoice(amount_cents: int, description: str, payload: str) -> dict:
    body = {
        "asset": cfg.CRYPTOBOT_ASSET,
        "amount": f"{to_usdt(amount_cents):.2f}",
        "description": description[:1024],
        "payload": payload,
        "allow_comments": False,
        "allow_anonymous": True,
        "expires_in": 3600,
    }
    status, data = _http(
        "POST", cfg.CRYPTOBOT_API + "/createInvoice",
        headers={"Crypto-Pay-API-Token": cfg.CRYPTOBOT_TOKEN}, payload=body,
    )
    if status >= 400 or not isinstance(data, dict) or not data.get("ok"):
        raise PaymentError(f"CryptoBot: HTTP {status}")
    result = data.get("result", {})
    url = result.get("bot_invoice_url") or result.get("mini_app_invoice_url") or ""
    return {"invoice_id": str(result.get("invoice_id", "")), "pay_url": url}


def _cryptobot_status(invoice_id: str) -> str:
    url = cfg.CRYPTOBOT_API + "/getInvoices?" + urllib.parse.urlencode({"invoice_ids": invoice_id})
    status, data = _http("GET", url, headers={"Crypto-Pay-API-Token": cfg.CRYPTOBOT_TOKEN})
    if status >= 400 or not isinstance(data, dict) or not data.get("ok"):
        return "unknown"
    items = (data.get("result") or {}).get("items") or []
    if not items:
        return "unknown"
    return str(items[0].get("status", "unknown"))


def _cryptobot_verify(headers: dict, body: bytes) -> bool:
    signature = headers.get("crypto-pay-api-signature", "")
    if not signature or not cfg.CRYPTOBOT_TOKEN:
        return False
    expected = webhook_signature(cfg.CRYPTOBOT_TOKEN, body)
    return hmac.compare_digest(expected, signature)


# --- xRocket ----------------------------------------------------------------


def _xrocket_invoice(amount_cents: int, description: str, payload: str) -> dict:
    pay_currencies = cfg.XROCKET_PAY_CURRENCIES or ["USDT"]
    body = {
        "priceAmount": f"{to_usdt(amount_cents):.2f}",
        # xRocket пока не поддерживает мультивалютность: цена должна быть в той же
        # валюте, что и первый способ оплаты. 1 USDT ≈ $1, поэтому сумма та же.
        "priceCurrency": pay_currencies[0],
        "payoutCurrency": pay_currencies[0],
        "payCurrencies": pay_currencies,
        "clientInvoiceId": payload,
        "description": description[:1000],
        "expiresIn": cfg.XROCKET_EXPIRES_MS,
    }
    status, data = _http(
        "POST", cfg.XROCKET_API + "/api/v1/invoices",
        headers={"Authorization": "Bearer " + cfg.XROCKET_TOKEN}, payload=body,
    )
    if status >= 400 or not isinstance(data, dict):
        raise PaymentError(f"xRocket: HTTP {status}")
    links = data.get("links") or {}
    url = links.get("telegramBotLink") or links.get("telegramMiniAppLink") or links.get("webLink") or ""
    return {"invoice_id": str(data.get("id", "")), "pay_url": url}


def _xrocket_status(invoice_id: str) -> str:
    url = cfg.XROCKET_API + "/api/v1/invoice?" + urllib.parse.urlencode({"invoiceId": invoice_id})
    status, data = _http("GET", url, headers={"Authorization": "Bearer " + cfg.XROCKET_TOKEN})
    if status >= 400 or not isinstance(data, dict):
        return "unknown"
    return str(data.get("status", "unknown"))


def _xrocket_verify(headers: dict, body: bytes) -> bool:
    secret = cfg.XROCKET_WEBHOOK_SECRET
    signature = headers.get("signature", "")
    version = headers.get("signature-version", "")
    timestamp = headers.get("signature-timestamp", "")
    if not (secret and signature and timestamp):
        return False
    if version != "v1":
        return False
    try:
        ts_ms = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() * 1000 - ts_ms) > REPLAY_WINDOW_MS:
        return False
    signed = f"{timestamp}.".encode() + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# --- фасад ------------------------------------------------------------------


def create_invoice(provider: str, amount_cents: int, description: str, payload: str) -> dict:
    if cfg.PAYMENTS_MOCK:
        invoice_id = f"mock-{payload}"
        return {"invoice_id": invoice_id, "pay_url": f"/app/topup/mock/{invoice_id}"}
    try:
        if provider == "xrocket":
            return _xrocket_invoice(amount_cents, description, payload)
        return _cryptobot_invoice(amount_cents, description, payload)
    except PaymentError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PaymentError(f"не удалось создать счёт: {exc}") from exc


def invoice_status(provider: str, invoice_id: str) -> str:
    if cfg.PAYMENTS_MOCK or not invoice_id or invoice_id.startswith("mock-"):
        return "unknown"
    try:
        if provider == "xrocket":
            return _xrocket_status(invoice_id)
        return _cryptobot_status(invoice_id)
    except PaymentError:
        return "unknown"


def verify_webhook(provider: str, headers: dict, body: bytes) -> bool:
    if cfg.PAYMENTS_MOCK:
        # в демо-режиме вебхуки не принимаем вовсе — иначе можно начислить баланс без оплаты
        return False
    if provider == "xrocket":
        return _xrocket_verify(headers, body)
    return _cryptobot_verify(headers, body)


def provider_title(name: str) -> str:
    return {"cryptobot": "CryptoBot (USDT)", "xrocket": "xRocket (USDT)"}.get(name, name)
