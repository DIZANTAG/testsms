"""Пароли, сессии, CSRF, подписи вебхуков."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from .config import cfg

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
SESSION_TTL_DAYS = 30

# хеш-заглушка: тратим одинаковое время на проверку несуществующего пользователя
_DUMMY_HASH = (
    "scrypt$16384$8$1$AAAAAAAAAAAAAAAAAAAAAA==$"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt,
            n=int(n), r=int(r), p=int(p), dklen=len(expected),
        )
        return hmac.compare_digest(digest, expected)
    except Exception:
        return False


def burn_password_check(password: str) -> None:
    """Выполняет ту же работу, что и проверка пароля — против утечки по времени."""
    verify_password(password, _DUMMY_HASH)


def new_token(length: int = 32) -> str:
    return secrets.token_urlsafe(length)


def hash_token(token: str) -> str:
    """В БД хранится только хеш сессионного токена: утечка базы не даёт войти."""
    return hashlib.sha256((cfg.SECRET_KEY + "|" + token).encode()).hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_expiry() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)).isoformat(timespec="seconds")


def _sign(value: str) -> str:
    return hmac.new(cfg.SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()[:32]


def csrf_issue() -> str:
    """Подписанный CSRF-токен: значение + подпись, подделать нельзя."""
    value = secrets.token_urlsafe(18)
    return f"{value}.{_sign(value)}"


def csrf_valid(token: str) -> bool:
    if not token or "." not in token:
        return False
    value, signature = token.rsplit(".", 1)
    return hmac.compare_digest(_sign(value), signature)


def webhook_signature(token: str, body: bytes) -> str:
    """Подпись вебхука CryptoBot: HMAC-SHA256 от тела, ключ = sha256(token)."""
    key = hashlib.sha256(token.encode()).digest()
    return hmac.new(key, body, hashlib.sha256).hexdigest()
