"""Отчёт о возможных секретах в репозитории (аналог detect-secrets).

Запуск: python tools/scan_secrets.py — вернёт 1, если что-то найдено.
"""
from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

SKIP_DIRS = {".git", "__pycache__", "data", "node_modules"}
SKIP_FILES = {".env"}

PATTERNS = {
    "CryptoBot token": re.compile(r"\b\d{4,12}:[A-Za-z0-9_-]{30,}\b"),
    "xRocket / JWT": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    "приватный ключ": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "пароль в коде": re.compile(r"(?i)(password|secret|token)\s*=\s*['\"][^'\"\s]{6,}['\"]"),
}

ALLOWED_SNIPPETS = (
    "ADMIN_PASSWORD=\"\"",
    "CRYPTOBOT_TOKEN=\"\"",
    "XROCKET_TOKEN=\"\"",
    "SECRET_KEY=\"\"",
    "XROCKET_WEBHOOK_SECRET=\"\"",
)


def iter_files() -> list[pathlib.Path]:
    out = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.name in SKIP_FILES or path.suffix in {".db", ".pyc"}:
            continue
        if path.stat().st_size > 512_000:
            continue
        out.append(path)
    return out


def main() -> int:
    findings = 0
    for path in iter_files():
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if any(snippet in line for snippet in ALLOWED_SNIPPETS):
                continue
            for label, pattern in PATTERNS.items():
                if pattern.search(line):
                    print(f"  НАЙДЕНО {label}: {path.relative_to(ROOT)}:{number}")
                    findings += 1
    print("проверено файлов:", len(iter_files()))
    print("находок:", findings)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
