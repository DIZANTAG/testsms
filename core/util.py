"""Форматирование денег (USD, центы) и дат для шаблонов."""
from __future__ import annotations

from datetime import datetime, timezone


def money(cents: int | None) -> str:
    """1250 → '$12.50'. Всё в панели — доллары, как у поставщика."""
    if cents is None:
        return "—"
    sign = "-" if cents < 0 else ""
    value = abs(int(cents))
    return f"{sign}${value // 100}.{value % 100:02d}"


def money_short(cents: int | None) -> str:
    if cents is None:
        return "—"
    value = abs(int(cents)) / 100
    return f"${value:.0f}" if value == int(value) else f"${value:.2f}"


def usd_to_cents(value: float | int | str) -> int:
    try:
        return int(round(float(str(value).replace(",", ".")) * 100))
    except (TypeError, ValueError):
        return 0


def short_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    return dt.astimezone().strftime("%d.%m %H:%M")


def full_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    return dt.astimezone().strftime("%d.%m.%Y %H:%M:%S")


def seconds_left(iso: str | None) -> int:
    if not iso:
        return 0
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int((dt - datetime.now(timezone.utc)).total_seconds()))


STATUS_LABELS = {
    "waiting": "Ждём SMS",
    "done": "Код получен",
    "cancelled": "Отменён",
    "expired": "Время истекло",
    "error": "Ошибка",
    "paid": "Оплачен",
    "pending": "Ожидает оплаты",
    "failed": "Не оплачен",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)
