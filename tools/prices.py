"""Таблица цен: закупка у поставщика → цена клиента при текущей наценке (всё в USD)."""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as panel  # noqa: E402
from core import domain  # noqa: E402


def main() -> None:
    panel.bootstrap()
    rows = sorted(domain.list_services(only_enabled=False), key=lambda s: s["base_price"])
    print(f"сервисов: {len(rows)}\n")
    print(f"{'сервис':26}{'закупка':>10}{'цена':>9}{'маржа':>9}{'%':>7}")
    print("-" * 61)
    for s in rows:
        base = s["base_price"] / 100
        price = s["price"] / 100
        margin = price - base
        pct = (margin / base * 100) if base else 0
        print(f"{s['name'][:26]:26}{base:10.2f}{price:9.2f}{margin:9.2f}{pct:6.0f}%")


if __name__ == "__main__":
    main()
