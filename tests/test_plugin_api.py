# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""Поверхность RPC плагина: методы на месте, удалённые не вернулись."""

import asyncio
import inspect
import os
import tempfile
import unittest

# main.py при импорте открывает лог, поэтому каталог логов задаём до импорта.
os.environ.setdefault('DECKY_PLUGIN_LOG_DIR', tempfile.mkdtemp(prefix='autotdp-log-'))
os.environ.setdefault('DECKY_PLUGIN_SETTINGS_DIR', tempfile.mkdtemp(prefix='autotdp-cfg-'))

import main  # noqa: E402
from backend.version import version  # noqa: E402

EXPECTED_RPC = {
    'get_config', 'set_config_value', 'set_language', 'set_plugin_enabled', 'reset_config',
    'set_config', 'get_stats', 'start_monitor', 'stop_monitor', 'update_monitor_params',
    'set_check_interval', 'set_tdp', 'get_tdp_stats', 'get_fan_stats',
    'set_mangohud_display', 'set_fan_speed', 'get_fan_curve', 'set_fan_curve',
    'reset_fan_curve', 'set_fan_mode', 'enable_fan_control', 'disable_fan_control',
    'get_game_icon',
}
REMOVED_RPC = {'set_epp', 'read_epp', 'set_platform_profile',
               'get_profiles', 'load_profile', 'save_profile', 'delete_profile'}


def rpc_names():
    return {name for name in dir(main.Plugin)
            if not name.startswith('_') and inspect.iscoroutinefunction(getattr(main.Plugin, name))}


class PluginApiTest(unittest.TestCase):
    def test_expected_rpc_are_present(self):
        missing = EXPECTED_RPC - rpc_names()
        self.assertEqual(missing, set())

    def test_removed_rpc_are_gone(self):
        self.assertEqual(REMOVED_RPC & rpc_names(), set(),
                         'EPP и профили удалены: интерфейс их не вызывал')

    def test_stats_carry_build_version_from_plugin_json(self):
        stats = asyncio.run(main.Plugin().get_stats())
        self.assertEqual(stats['build'], version())
        self.assertNotIn('epp_ok', stats)
        self.assertIn('monitor', stats)
        self.assertIn('fan', stats)

    def test_stats_survive_uninitialized_backend(self):
        """Все части выключены: get_stats не падает и отдаёт заглушки."""
        stats = asyncio.run(main.Plugin().get_stats())
        self.assertEqual(stats['tdp'], {'backend': 'none'})
        self.assertEqual(stats['monitor'], {'state': 'stopped'})


class GameIconRpcTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix='autotdp-icon-')
        self.home = os.path.join(tmp, 'home')
        cache = os.path.join(self.home, '.local/share/Steam/appcache/librarycache/1088710')
        os.makedirs(cache)
        with open(os.path.join(cache, 'hash.jpg'), 'wb') as f:
            f.write(b'\xff\xd8\xff\xe0' + b'\x00' * 32)
        self.monitor = main.S.monitor
        self._env = os.environ.get('DECKY_USER_HOME')
        os.environ['DECKY_USER_HOME'] = self.home

    def tearDown(self):
        main.S.monitor = self.monitor
        if self._env is None:
            os.environ.pop('DECKY_USER_HOME', None)
        else:
            os.environ['DECKY_USER_HOME'] = self._env

    def _monitor(self, game):
        class Stub:
            pass
        stub = Stub()
        stub.game = game
        main.S.monitor = stub
        return stub

    def test_icon_of_the_current_game(self):
        self._monitor('steam:1088710')
        result = asyncio.run(main.Plugin().get_game_icon())
        self.assertEqual(result['game'], 'steam:1088710')
        self.assertTrue(result['data'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(result['source'], 'cache')

    def test_no_game_and_non_steam_game_return_empty(self):
        for game in (None, 'default'):
            self._monitor(game)
            result = asyncio.run(main.Plugin().get_game_icon())
            self.assertIsNone(result['data'])
            self.assertEqual(result['game'], game)


if __name__ == '__main__':
    unittest.main()
