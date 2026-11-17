# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""GameStats и определение игры/режима экрана на поддельных /proc и /sys."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from backend.game_stats import (DEFAULT_GAME, GameStats, detect_display, detect_game,
                                stats_key)


class GameStatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='autotdp-stats-'))
        self.stats = GameStats(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_levels_round_trip(self):
        key = stats_key('steam:1091500', 'handheld-1920x1080')
        self.assertEqual(self.stats.levels(key), [])
        self.stats.put_levels(key, [35, 40.4, 42], name='Cyberpunk 2077')
        again = GameStats(self.tmp).levels(key)
        self.assertEqual(again, [35.0, 40.4, 42.0])
        self.assertEqual(GameStats(self.tmp).name(key), 'Cyberpunk 2077')

    def test_levels_are_per_display_mode(self):
        handheld = stats_key('steam:1091500', 'handheld-1920x1080')
        external = stats_key('steam:1091500', 'external-3840x2160')
        self.stats.put_levels(handheld, [30])
        self.stats.put_levels(external, [68])
        self.assertEqual(self.stats.levels(handheld), [30.0])
        self.assertEqual(self.stats.levels(external), [68.0])

    def test_name_is_found_across_display_modes(self):
        self.stats.put_levels(stats_key('steam:1', 'handheld-1920x1080'), [30], name='Game')
        self.assertEqual(self.stats.name_for_game('steam:1'), 'Game')

    def test_eviction_keeps_newest(self):
        for i in range(6):
            self.stats.put_levels(f'steam:{i}', [30 + i])
        from backend import game_stats
        limit = game_stats.MAX_GAMES
        try:
            game_stats.MAX_GAMES = 3
            for i in range(6, 9):
                self.stats.put_levels(f'steam:{i}', [30])
            data = json.loads((self.tmp / 'game_stats.json').read_text())
            self.assertLessEqual(len(data), 4)
            self.assertIn('steam:8', data)
            self.assertNotIn('steam:0', data)
        finally:
            game_stats.MAX_GAMES = limit

    def test_corrupt_file_starts_empty(self):
        (self.tmp / 'game_stats.json').write_text('{ broken')
        stats = GameStats(self.tmp)
        self.assertEqual(stats.levels('steam:1'), [])

    def test_settings_round_trip(self):
        self.assertEqual(self.stats.settings('steam:1091500'), {})
        self.assertTrue(self.stats.put_settings('steam:1091500', {
            'target_fps': 45, 'min_tdp': 12, 'max_tdp': 60, 'initial_tdp': 30,
            'load_boost_enabled': False, 'load_boost_threshold': 92}, name='Cyberpunk 2077'))
        again = GameStats(self.tmp)
        self.assertEqual(again.settings('steam:1091500'), {
            'target_fps': 45, 'min_tdp': 12.0, 'max_tdp': 60.0, 'initial_tdp': 30.0,
            'load_boost_enabled': False, 'load_boost_threshold': 92.0})
        self.assertEqual(again.name('steam:1091500'), 'Cyberpunk 2077')

    def test_settings_merge_partial_update(self):
        self.stats.put_settings('steam:1', {'target_fps': 45, 'min_tdp': 12})
        self.stats.put_settings('steam:1', {'target_fps': 50})
        self.assertEqual(self.stats.settings('steam:1'), {'target_fps': 50, 'min_tdp': 12.0})

    def test_settings_reject_unknown_keys_and_bad_types(self):
        self.assertFalse(self.stats.put_settings('steam:1', {'nonsense': 1}))
        self.assertFalse(self.stats.put_settings('steam:1', {}))
        self.stats.put_settings('steam:1', {'target_fps': 'fast', 'min_tdp': True,
                                            'load_boost_enabled': 'yes', 'max_tdp': 55})
        self.assertEqual(self.stats.settings('steam:1'), {'max_tdp': 55.0})

    def test_settings_are_not_stored_for_default_game(self):
        self.assertFalse(self.stats.put_settings('default', {'target_fps': 30}))
        self.assertEqual(self.stats.settings('default'), {})

    def test_settings_and_levels_live_side_by_side(self):
        key = stats_key('steam:1', 'handheld-1920x1080')
        self.stats.put_levels(key, [35])
        self.stats.put_settings('steam:1', {'target_fps': 40})
        data = json.loads((self.tmp / 'game_stats.json').read_text())
        self.assertEqual(data[key]['levels'], [35.0])
        self.assertEqual(data['steam:1']['settings'], {'target_fps': 40})

    def test_defaults_without_settings_dir(self):
        stats = GameStats(None)
        stats.put_levels('steam:1', [40])
        self.assertEqual(stats.levels('steam:1'), [40.0])


class DetectGameTest(unittest.TestCase):
    def setUp(self):
        self.proc = Path(tempfile.mkdtemp(prefix='autotdp-proc-'))

    def tearDown(self):
        shutil.rmtree(self.proc, ignore_errors=True)

    def add_process(self, pid: int, cmdline: bytes):
        (self.proc / str(pid)).mkdir()
        (self.proc / str(pid) / 'cmdline').write_bytes(cmdline)

    def test_detects_steam_launch_appid(self):
        self.add_process(10, b'/bin/sh\x00-c\x00reaper SteamLaunch AppId=1091500 -- /game\x00')
        self.assertEqual(detect_game(self.proc), 'steam:1091500')

    def test_ignores_appid_zero_and_other_processes(self):
        self.add_process(11, b'reaper SteamLaunch AppId=0 -- /steam\x00')
        self.add_process(12, b'/usr/bin/firefox\x00')
        self.assertIsNone(detect_game(self.proc))

    def test_missing_proc_returns_none(self):
        self.assertIsNone(detect_game(self.proc / 'nope'))


class DetectDisplayTest(unittest.TestCase):
    def setUp(self):
        self.drm = Path(tempfile.mkdtemp(prefix='autotdp-drm-'))

    def tearDown(self):
        shutil.rmtree(self.drm, ignore_errors=True)

    def connector(self, name: str, status: str, enabled: str, mode: str):
        d = self.drm / f'card0-{name}'
        d.mkdir()
        (d / 'status').write_text(status + '\n')
        (d / 'enabled').write_text(enabled + '\n')
        (d / 'modes').write_text(mode + '\n' + '640x480\n')

    def test_handheld_only(self):
        self.connector('eDP-1', 'connected', 'enabled', '2560x1600')
        self.connector('DP-1', 'disconnected', 'disabled', '3840x2160')
        self.assertEqual(detect_display(self.drm), 'handheld-2560x1600')

    def test_external_wins_and_largest_is_used(self):
        self.connector('eDP-1', 'connected', 'enabled', '2560x1600')
        self.connector('DP-1', 'connected', 'enabled', '2560x1440')
        self.connector('HDMI-A-1', 'connected', 'enabled', '3840x2160')
        self.assertEqual(detect_display(self.drm), 'external-3840x2160')

    def test_nothing_connected(self):
        self.connector('eDP-1', 'disconnected', 'disabled', '2560x1600')
        self.assertIsNone(detect_display(self.drm))

    def test_missing_drm(self):
        self.assertIsNone(detect_display(self.drm / 'nope'))

    def test_stats_key(self):
        self.assertEqual(stats_key(DEFAULT_GAME, 'handheld-2560x1600'),
                         'default@handheld-2560x1600')
        self.assertEqual(stats_key('steam:1', None), 'steam:1')


if __name__ == '__main__':
    unittest.main()
