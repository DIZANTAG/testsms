"""Конфигурация панели.

Все значения читаются из переменных окружения, а также из файла ``.env``
в корне проекта (см. ``.env.example``).
"""
from __future__ import annotations

import os
import pathlib
import secrets

PROJECT = pathlib.Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT / "data"


def _load_dotenv(path: pathlib.Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


_load_dotenv(PROJECT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)) or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "1" if default else "0").lower()
    return raw in {"1", "true", "yes", "on"}


def _secret_key() -> str:
    """Постоянный ключ подписи. Если не задан — генерируем и сохраняем в файл."""
    explicit = _env("SECRET_KEY")
    if explicit:
        return explicit
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / ".secret"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    value = secrets.token_urlsafe(48)
    path.write_text(value, encoding="utf-8")
    return value


class Config:
    # --- Общее ---------------------------------------------------------
    BRAND = _env("BRAND_NAME", "SMS HUB")
    BRAND_MARK = _env("BRAND_MARK", "") or _env("BRAND_NAME", "SMS HUB")[:1].upper()
    TAGLINE = _env("BRAND_TAGLINE", "Номера для приёма SMS — быстро и без лишнего")
    SUPPORT_CONTACT = _env("SUPPORT_CONTACT", "@your_support")
    BASE_URL = _env("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    HOST = _env("HOST", "127.0.0.1")
    PORT = _env_int("PORT", 8000)
    SECRET_KEY = _secret_key()
    DB_PATH = pathlib.Path(_env("DB_PATH", str(DATA_DIR / "panel.db")))
    COOKIE_SECURE = _env_bool("COOKIE_SECURE", False)
    TRUST_PROXY = _env_bool("TRUST_PROXY", False)
    CURRENCY = "USD"
    CURRENCY_SIGN = "$"

    # --- Поставщик (f-sms.pro) -----------------------------------------
    FSM_BASE_URL = _env("FSM_BASE_URL", "https://f-sms.pro").rstrip("/")
    FSM_MOCK = _env_bool("FSM_MOCK", True)
    FSM_LOGIN = _env("FSM_LOGIN")
    FSM_PASSWORD = _env("FSM_PASSWORD")
    FSM_API_KEY = _env("FSM_API_KEY")
    FSM_API_KEY_HEADER = _env("FSM_API_KEY_HEADER", "X-API-Key")
    FSM_TIMEOUT = _env_int("FSM_TIMEOUT", 20)

    # --- Экономика (всё в долларах, как у поставщика) -------------------
    MARKUP_PERCENT = _env_float("MARKUP_PERCENT", 50.0)
    MIN_MARGIN_USD = _env_float("MIN_MARGIN_USD", 0.02)
    WAIT_SECONDS = _env_int("WAIT_SECONDS", 900)
    MIN_TOPUP_USD = _env_float("MIN_TOPUP_USD", 5.0)
    MAX_TOPUP_USD = _env_float("MAX_TOPUP_USD", 1000.0)

    # --- Платежи --------------------------------------------------------
    PAYMENTS_MOCK = _env_bool("PAYMENTS_MOCK", True)
    PAYMENT_PROVIDERS = [p.strip() for p in _env("PAYMENT_PROVIDERS", "cryptobot,xrocket").split(",") if p.strip()]
    DEFAULT_PROVIDER = _env("DEFAULT_PROVIDER", "cryptobot")

    CRYPTOBOT_TOKEN = _env("CRYPTOBOT_TOKEN")
    CRYPTOBOT_API = _env("CRYPTOBOT_API", "https://pay.crypt.bot/api")
    CRYPTOBOT_ASSET = _env("CRYPTOBOT_ASSET", "USDT")

    XROCKET_TOKEN = _env("XROCKET_TOKEN")
    XROCKET_API = _env("XROCKET_API", "https://pay.api.xrocket.exchange")
    XROCKET_WEBHOOK_SECRET = _env("XROCKET_WEBHOOK_SECRET")
    XROCKET_PRICE_CURRENCY = _env("XROCKET_PRICE_CURRENCY", "USD")
    XROCKET_PAY_CURRENCIES = [c.strip() for c in _env("XROCKET_PAY_CURRENCIES", "USDT").split(",") if c.strip()]
    XROCKET_EXPIRES_MS = _env_int("XROCKET_EXPIRES_MS", 3600000)

    # --- Администратор (создаётся при первом запуске) --------------------
    ADMIN_LOGIN = _env("ADMIN_LOGIN", "admin")
    ADMIN_PASSWORD = _env("ADMIN_PASSWORD")


cfg = Config()
