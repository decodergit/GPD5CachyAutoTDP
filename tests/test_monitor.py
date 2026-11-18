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
        # Определение игры и экрана подменяем на изменяемые поля: цикл опрашивает их
        # каждые 10 с в фоновом потоке, поэтому значение не должно «отскакивать»
        # при выходе из with-блока.
        self.detect_game_value = None
        self._patch_detect()

    def _patch_detect(self):
        patchers = [
            mock.patch('backend.monitor.detect_game', side_effect=lambda: self.detect_game_value),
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
    def test_goal_is_exactly_the_target(self):
        """3.10.0: никакого «+2» — в панель уходит ровно заданная цель."""
        self.start(target_fps=40)
        stats = self.mon.get_stats()
        self.assertEqual(stats['goal_fps'], 40.0)
        self.assertEqual(stats['target_fps'], 40)
        self.assertNotIn('effective_target_fps', stats)

    def test_band_does_not_raise_on_half_frame_deficit(self):
        self.fps._default = {'fps': 39.5, 'cpu_load': 10.0, 'gpu_load': 10.0}
        self.start(target_fps=40)
        time.sleep(0.3)
        self.assertEqual(self.tdp.current_w, 30.0, 'просадка меньше кадра — не повод поднимать')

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

    # --- настройки по играм -----------------------------------------------
    def test_game_settings_override_start_arguments(self):
        self.mon.game_stats.put_settings('steam:1088710', {
            'target_fps': 55, 'min_tdp': 20, 'max_tdp': 60, 'load_boost_threshold': 92})
        self.detect_game_value = 'steam:1088710'
        self.start(min_tdp=15, max_tdp=80, target_fps=40)
        self.assertEqual(self.mon.target_fps, 55)
        self.assertEqual(self.mon.min_tdp, 20)
        self.assertEqual(self.mon.max_tdp, 60)
        self.assertEqual(self.mon.fps_ctl.max_w, 60)
        self.assertEqual(self.mon.settings_source, 'game')
        # Применённые значения видны и в конфиге — панель показывает именно их.
        self.assertEqual(self.cfg.get_value('target_fps'), 55)
        self.assertEqual(self.cfg.get_value('max_tdp'), 60)
        self.assertEqual(self.cfg.get_value('load_boost_threshold'), 92)

    def test_game_without_settings_uses_common_values(self):
        self.start(target_fps=45, max_tdp=70)
        self.assertEqual(self.mon.target_fps, 45)
        self.assertEqual(self.mon.max_tdp, 70)
        self.assertEqual(self.mon.settings_source, 'global')

    def test_switching_game_applies_its_settings(self):
        self.mon.game_stats.put_settings('steam:2', {'target_fps': 30, 'max_tdp': 45})
        self.start(target_fps=50)
        self.assertEqual(self.mon.target_fps, 50)
        self.detect_game_value = 'steam:2'
        self.mon._game_checked = -1e9
        self.mon._update_game()
        self.assertEqual(self.mon.target_fps, 30)
        self.assertEqual(self.mon.max_tdp, 45)
        self.assertEqual(self.mon.settings_source, 'game')

    def test_remember_settings_stores_for_current_game(self):
        self.start()
        self.detect_game_value = 'steam:7'
        self.mon._game_checked = -1e9
        self.mon._update_game()
        self.assertTrue(self.mon.remember_settings({'target_fps': 48}))
        self.assertEqual(self.mon.game_stats.settings('steam:7'), {'target_fps': 48})
        self.assertEqual(self.mon.get_stats()['settings_source'], 'game')
        # Данные на диске: следующая игра подставит их.
        self.assertEqual(self.mon.game_stats.settings('steam:7')['target_fps'], 48)

    def test_remember_settings_ignores_unknown_keys(self):
        self.start()
        self.detect_game_value = 'steam:7'
        self.mon._game_checked = -1e9
        self.mon._update_game()
        self.assertFalse(self.mon.remember_settings({'language': 'ru'}))
        self.assertEqual(self.mon.game_stats.settings('steam:7'), {})

    def test_remember_settings_needs_recent_detection(self):
        """Остановленный монитор пишет, только если игру определили недавно (poll_game)."""
        self.start()
        self.detect_game_value = 'steam:7'
        self.mon._game_checked = -1e9
        self.mon._update_game()
        self.mon._running = False
        self.assertTrue(self.mon.remember_settings({'target_fps': 48}),
                        'игру определили только что — писать можно')
        self.mon._game_checked = time.monotonic() - 60.0
        self.assertFalse(self.mon.remember_settings({'target_fps': 52}),
                         'определение устарело: игра могла уже закрыться')
        self.assertEqual(self.mon.game_stats.settings('steam:7'), {'target_fps': 48})

    def test_remember_settings_without_game(self):
        self.start()
        self.assertFalse(self.mon.remember_settings({'target_fps': 48}))

    def test_settings_are_clamped_to_hardware_limits(self):
        self.tdp.max_w = 70.0
        self.mon.game_stats.put_settings('steam:9', {'max_tdp': 200, 'min_tdp': 80,
                                                     'target_fps': 500})
        self.detect_game_value = 'steam:9'
        self.start()
        self.assertEqual(self.mon.max_tdp, 70.0)
        self.assertLessEqual(self.mon.min_tdp, self.mon.max_tdp)
        self.assertEqual(self.mon.target_fps, 120)
        # В конфиг попадают уже проверенные значения, а не 200 и 500 из файла.
        self.assertEqual(self.cfg.get_value('max_tdp'), 70.0)
        self.assertEqual(self.cfg.get_value('target_fps'), 120)
        self.assertLessEqual(self.cfg.get_value('min_tdp'), 70.0)

    def test_start_with_the_same_game_reapplies_settings(self):
        """Перезапуск Auto TDP в той же игре снова подставляет её настройки."""
        self.detect_game_value = 'steam:1088710'
        self.start(min_tdp=15, max_tdp=80, target_fps=40)
        self.mon.remember_settings({'target_fps': 50, 'min_tdp': 20, 'max_tdp': 60})
        self.mon.stop(reset_to_initial=False)
        # Панель при включении передаёт общие значения из конфига — игра главнее.
        self.cfg.set_value('min_tdp', 15)
        self.cfg.set_value('max_tdp', 80)
        self.cfg.set_value('target_fps', 40)
        self.start(min_tdp=15, max_tdp=80, target_fps=40)
        self.assertEqual(self.mon.target_fps, 50)
        self.assertEqual(self.mon.min_tdp, 20)
        self.assertEqual(self.mon.max_tdp, 60)
        self.assertEqual(self.mon.settings_source, 'game')

    def test_game_start_jumps_to_its_start_tdp(self):
        self.mon.game_stats.put_settings('steam:1088710', {'initial_tdp': 48})
        self.fps._default = {'fps': 50.0, 'cpu_load': 10.0, 'gpu_load': 10.0}
        self.start()
        self.detect_game_value = 'steam:1088710'
        self.mon._game_checked = -1e9
        self.mon._update_game(apply_level=True)
        self.assertIn(48.0, self.tdp.writes, 'стартовый TDP игры применён сразу')

    def test_poll_game_detects_and_applies_while_auto_tdp_is_off(self):
        self.mon.game_stats.put_settings('steam:1088710', {'target_fps': 55, 'max_tdp': 60})
        self.detect_game_value = 'steam:1088710'
        self.mon._game_checked = -1e9
        self.assertFalse(self.mon._running)
        self.assertTrue(self.mon.poll_game())
        self.assertEqual(self.mon.game, 'steam:1088710')
        self.assertEqual(self.mon.settings_source, 'game')
        self.assertEqual(self.mon.target_fps, 55)
        self.assertEqual(self.cfg.get_value('target_fps'), 55)
        self.assertEqual(self.mon.max_tdp, 60)

    def test_poll_game_is_throttled(self):
        self.detect_game_value = 'steam:1088710'
        self.mon._game_checked = -1e9
        self.mon.poll_game()
        self.detect_game_value = 'steam:2'
        self.mon.poll_game()                     # чаще, чем раз в GAME_DETECT_SEC
        self.assertEqual(self.mon.game, 'steam:1088710')

    # --- имя игры ---------------------------------------------------------
    def test_game_name_comes_from_steam_library(self):
        home = self.tmp / 'home'
        steamapps = home / '.local/share/Steam/steamapps'
        steamapps.mkdir(parents=True)
        (steamapps / 'appmanifest_1088710.acf').write_text(
            '"AppState"\n{\n\t"name"\t\t"Yakuza 3 Remastered"\n}\n')
        self.detect_game_value = 'steam:1088710'
        with mock.patch.dict(os.environ, {'DECKY_USER_HOME': str(home)}):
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
