# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""Заглушки вместо железа для тестов: TDP, источник FPS, каталог настроек."""

import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterable, List, Optional

from backend.config_manager import ConfigManager


class FakeTDP:
    """TDPController без sysfs/ryzenadj: помнит уставку и записывает все вызовы."""

    def __init__(self, min_w: float = 5.0, max_w: float = 80.0,
                 current_w: Optional[float] = 30.0, delay: float = 0.0):
        self.min_w = min_w
        self.max_w = max_w
        self.current_w = current_w
        self.delay = delay
        self.writes: List[float] = []
        self._lock = threading.Lock()

    def available(self) -> bool:
        return True

    def set_tdp(self, watts: float) -> bool:
        with self._lock:
            if self.delay:
                time.sleep(self.delay)
            watts = max(self.min_w, min(self.max_w, float(watts)))
            self.current_w = watts
            self.writes.append(watts)
        return True

    def read_tdp(self) -> Optional[float]:
        with self._lock:
            return self.current_w

    def stats(self) -> dict:
        return {'available': True, 'backend': 'fake', 'current_tdp': self.current_w,
                'min_tdp': self.min_w, 'max_tdp': self.max_w}


class FakeFPS:
    """Подмена FPSReader: отдаёт заранее заданные замеры (последний повторяется)."""

    def __init__(self, readings: Optional[Iterable[dict]] = None,
                 default: Optional[dict] = None):
        self.path = Path('/tmp/mangoapp_fake.csv')
        self._readings = list(readings or [])
        self._default = default or {'fps': None, 'cpu_load': None, 'gpu_load': None}
        self._lock = threading.Lock()

    def push(self, **metrics) -> None:
        with self._lock:
            self._readings.append(dict(metrics))

    def read_metrics(self) -> dict:
        with self._lock:
            if self._readings:
                value = {**self._default, **self._readings.pop(0)}
                self._default = value
                return value
            return dict(self._default)


class TempSettings:
    """Подмешивается к unittest.TestCase: временный каталог настроек и ConfigManager."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='autotdp-test-'))
        self.settings_dir = self.tmp / 'settings'
        self.settings_dir.mkdir()
        self.cfg = ConfigManager(str(self.settings_dir))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fast_interval(self, seconds: float = 0.02) -> None:
        """Период опроса для тестов без ожидания: схема допускает только 0.5 с."""
        self.cfg.set_internal('check_interval_sec', seconds)
