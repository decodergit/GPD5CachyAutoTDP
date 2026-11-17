# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""TDPMonitor: цикл управления на заглушках, буст, остановка, границы, смена режима."""

import os
import time
import unittest
from unittest import mock

from backend.game_stats import stats_key
from backend.monitor import MAX_INTERVAL_SEC, TDPMonitor
from tests.fakes import FakeFPS, FakeTDP, TempSettings


class MonitorTest(TempSettings, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.fast_interval()
        self.tdp = FakeTDP(current_w=30.0)
        self.fps = FakeFPS(default={'fps': 45.0, 'cpu_load': 10.0, 'gpu_load': 10.0})
        self.mon = TDPMonitor(self.tdp, self.cfg, None)
        self.mon.fps = self.fps
        self.display = 'handheld-2560x1600'
        self._patch_detect()

    def _patch_detect(self):
        patchers = [
            mock.patch('backend.monitor.detect_game', return_value=None),
            mock.patch('backend.monitor.detect_display', side_effect=lambda: self.display),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        try:
            self.mon.stop(reset_to_initial=False)
        finally:
            super().tearDown()

    def start(self, **kwargs):
        self.assertTrue(self.mon.start(kwargs.get('min_tdp', 15), kwargs.get('max_tdp', 80),
                                       kwargs.get('target_fps', 40), kwargs.get('initial_tdp', 35)))

    # --- цикл -------------------------------------------------------------
    def test_loop_raises_tdp_when_frames_are_short(self):
        self.fps._default = {'fps': 30.0, 'cpu_load': 10.0, 'gpu_load': 10.0}
        self.start()
        deadline = time.time() + 2.0
        while time.time() < deadline and self.tdp.current_w <= 30.0:
            time.sleep(0.02)
        self.assertGreater(self.tdp.current_w, 30.0)
        self.assertEqual(self.mon.state, TDPMonitor.STATE_RUNNING)

    def test_history_and_fps_are_recorded(self):
        self.start()
        time.sleep(0.2)
        self.assertGreater(len(self.mon.history), 2)
        _, fps, tdp = self.mon.history[-1]
        self.assertEqual(fps, 45.0)
        self.assertGreaterEqual(tdp, 0.0)

    def test_waiting_without_fps(self):
        self.fps._default = {'fps': None, 'cpu_load': None, 'gpu_load': None}
        self.start()
        time.sleep(0.15)
        stats = self.mon.get_stats()
        self.assertEqual(stats['state'], TDPMonitor.STATE_WAITING)
        self.assertGreater(stats['waiting_seconds'], 0.0)
        self.assertEqual(stats['phase'], 'waiting')

    # --- буст по нагрузке -------------------------------------------------
    def test_boost_feeds_fps_controller(self):
        """Замеры во время буста тоже доходят до контроллера (окна средних не пустеют)."""
        self.fps._default = {'fps': 60.0, 'cpu_load': 99.0, 'gpu_load': 10.0}
        self.start()
        time.sleep(0.3)
        self.assertGreater(self.mon._stats['load_boosts_made'], 0)
        self.assertGreater(len(self.mon.fps_ctl._fps), 5, 'контроллер видел замеры во время буста')
        self.assertEqual(self.mon.phase, 'boost')
        # После буста первое решение считается по свежим кадрам, а не по прежним.
        self.fps._default = {'fps': 60.0, 'cpu_load': 10.0, 'gpu_load': 10.0}
        time.sleep(0.2)
        self.assertEqual(self.mon.fps_ctl.fast(time.time()), 60.0)

    def test_boost_marks_controller_window(self):
        self.fps._default = {'fps': 60.0, 'cpu_load': 99.0, 'gpu_load': 10.0}
        self.start()
        time.sleep(0.2)
        self.assertIsNotNone(self.mon.fps_ctl._probe, 'окно плато открыто от уровня буста')

    # --- остановка --------------------------------------------------------
    def test_stop_resets_tdp_and_no_write_follows(self):
        self.tdp.delay = 0.1          # запись длится дольше, чем интервал цикла
        self.fps._default = {'fps': 30.0, 'cpu_load': 10.0, 'gpu_load': 10.0}
        self.start()
        time.sleep(0.15)
        self.assertTrue(self.mon.stop(reset_to_initial=True))
        self.assertEqual(self.tdp.current_w, 35.0, 'сброс на стартовый TDP')
        written = len(self.tdp.writes)
        time.sleep(0.3)
        self.assertEqual(len(self.tdp.writes), written, 'после остановки цикл ничего не пишет')
        self.assertEqual(self.tdp.current_w, 35.0)

    def test_stop_waits_for_a_slow_write(self):
        """Долгая запись TDP (ryzenadj) не должна перебивать сброс на стартовый уровень."""
        self.tdp.delay = 3.2           # больше прежнего join(3) — именно эта гонка и чинилась
        self.fps._default = {'fps': 30.0, 'cpu_load': 10.0, 'gpu_load': 10.0}
        self.start()
        time.sleep(0.2)
        self.assertTrue(self.mon.stop(reset_to_initial=True))
        time.sleep(0.1)
        self.assertEqual(self.tdp.current_w, 35.0)
        self.assertEqual(self.tdp.writes[-1], 35.0, 'стартовый TDP записан последним')

    def test_apply_is_ignored_after_stop(self):
        self.start()
        self.mon.stop(reset_to_initial=False)
        self.assertFalse(self.mon._apply(60.0))

    def test_stop_without_reset_keeps_level(self):
        self.start()
        time.sleep(0.05)
        level = self.tdp.current_w
        self.mon.stop(reset_to_initial=False)
        self.assertEqual(self.tdp.current_w, level)

    # --- параметры и границы ---------------------------------------------
    def test_interval_is_clamped_like_the_ui(self):
        self.cfg.set_internal('check_interval_sec', 20.0)
        self.mon.refresh_bounds()
        self.assertEqual(self.mon.fps_ctl.raise_interval_sec, MAX_INTERVAL_SEC)
        self.assertEqual(self.mon.fps_ctl.plateau_sec, MAX_INTERVAL_SEC * 3)
        self.cfg.set_internal('check_interval_sec', 2.0)
        self.mon.refresh_bounds()
        self.assertEqual(self.mon.fps_ctl.raise_interval_sec, 2.0)
        self.assertEqual(self.mon.fps_ctl.plateau_sec, 6.0)

    def test_parameters_are_persisted_by_rpc_layer(self):
        self.start()
        self.mon.set_parameters(min_tdp=20, max_tdp=60, target_fps=50)
        self.assertEqual(self.mon.min_tdp, 20)
        self.assertEqual(self.mon.max_tdp, 60)
        self.assertEqual(self.mon.target_fps, 50)
        self.assertEqual(self.mon.fps_ctl.max_w, 60)

    # --- имя игры ---------------------------------------------------------
    def test_game_name_comes_from_steam_library(self):
        home = self.tmp / 'home'
        steamapps = home / '.local/share/Steam/steamapps'
        steamapps.mkdir(parents=True)
        (steamapps / 'appmanifest_1088710.acf').write_text(
            '"AppState"\n{\n\t"name"\t\t"Yakuza 3 Remastered"\n}\n')
        with mock.patch.dict(os.environ, {'DECKY_USER_HOME': str(home)}), \
                mock.patch('backend.monitor.detect_game', return_value='steam:1088710'):
            self.mon._game_checked = -1e9
            self.mon._update_game()
        self.assertEqual(self.mon.game, 'steam:1088710')
        self.assertEqual(self.mon.game_name, 'Yakuza 3 Remastered')

    # --- смена режима экрана ---------------------------------------------
    def test_display_switch_jumps_to_saved_level(self):
        external = 'external-3840x2160'
        self.mon.game_stats.put_levels(stats_key('default', external), [60, 62, 64])
        self.start()
        self.assertEqual(self.mon.stats_key, stats_key('default', self.display))
        self.display = external
        self.mon._game_checked = -1e9
        self.mon._update_game(apply_level=True)
        self.assertEqual(self.mon.stats_key, stats_key('default', external))
        self.assertGreaterEqual(self.tdp.current_w, 60.0)
        self.assertLessEqual(self.tdp.current_w, 64.0)


if __name__ == '__main__':
    unittest.main()
