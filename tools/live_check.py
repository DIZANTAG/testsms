"""Проверка связи с поставщиком: баланс, каталог, цены.

Запуск из каталога smshub:  python tools/live_check.py
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import fsm  # noqa: E402
from core.config import cfg  # noqa: E402


def main() -> int:
    mode = "MOCK" if cfg.FSM_MOCK else "LIVE"
    print(f"режим: {mode} | адрес: {cfg.FSM_BASE_URL}")

    client = fsm.client()

    if not cfg.FSM_MOCK:
        try:
            wallet = client.wallet()
            print("кошелёк:", wallet)
        except fsm.FsmError as exc:
            print("кошелёк: ошибка —", exc)
            return 1

    try:
        services = client.services()
    except fsm.FsmError as exc:
        print("каталог: ошибка —", exc)
        return 1

    print(f"сервисов: {len(services)}")
    cheapest = sorted(services, key=lambda s: s["base_price"])[:15]
    for service in cheapest:
        print(f"  #{service['ext_id']:<4} {service['name'][:30]:30} "
              f"{service['base_price'] / 100:8.2f} ₽   свободно: {service['free_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
