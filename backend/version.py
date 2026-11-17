# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""Версия сборки (3.9.0): единственный источник — plugin.json рядом с backend/.

Раньше номер был вписан вручную в plugin.json, package.json, main.py (строка «Build»
в диагностике) и config_manager.py, и они могли разойтись. Теперь бэкенд читает
plugin.json: он всегда лежит в архиве плагина рядом с main.py.
"""

import json
import logging
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

PLUGIN_JSON = Path(__file__).resolve().parent.parent / 'plugin.json'
FALLBACK = '0.0.0'


@lru_cache(maxsize=1)
def version() -> str:
    try:
        data = json.loads(PLUGIN_JSON.read_text())
        value = data.get('version')
        if isinstance(value, str) and value.strip():
            return value.strip()
        logger.warning('plugin.json has no version: %s', PLUGIN_JSON)
    except (OSError, ValueError) as e:
        logger.warning('cannot read %s: %s', PLUGIN_JSON, e)
    return FALLBACK
