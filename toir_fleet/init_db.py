"""Инициализация SQLite и загрузка CSV (запуск из корня проекта Mech)."""

from __future__ import annotations

import sys
from pathlib import Path

_root = Path(__file__).resolve().parent.parent
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

from toir_fleet.database import get_engine
from toir_fleet.loader import run_full_reload


def main() -> None:
    engine = get_engine()
    run_full_reload(engine)


if __name__ == "__main__":
    main()
