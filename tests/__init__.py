# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""Тесты бэкенда плагина (3.9.0). Запуск из корня репозитория:

    python3 -m unittest discover -s tests -t .

Тесты не трогают железо: TDP, вентилятор, датчики и библиотека Steam подменяются
временными каталогами и заглушками.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
