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
from backend.config_manager import ConfigManager  # noqa: E402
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
        self.assertTrue(result['icon'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(result['source'], 'cache')

    def test_payload_has_no_decky_envelope_keys(self):
        """Панель разворачивает ответы unwrap(): поля result и data она считает конвертом."""
        self._monitor('steam:1088710')
        result = asyncio.run(main.Plugin().get_game_icon())
        self.assertEqual({'result', 'data'} & set(result), set(),
                         'иконка должна ехать в поле icon, иначе unwrap вернёт пустоту')

    def test_no_game_and_non_steam_game_return_empty(self):
        for game in (None, 'default'):
            self._monitor(game)
            result = asyncio.run(main.Plugin().get_game_icon())
            self.assertIsNone(result['icon'])
            self.assertEqual(result['game'], game)


class GameSettingsRpcTest(unittest.TestCase):
    """RPC-слой передаёт изменения настроек TDP в монитор: они запоминаются по игре."""

    def setUp(self):
        self._cfg = main.S.cfg
        self._monitor = main.S.monitor
        self.cfg = ConfigManager(tempfile.mkdtemp(prefix='autotdp-cfg-'))
        self.cfg.load_config()

        class MonitorStub:
            def __init__(self):
                self.remembered = []
                self.params = []
                self.polls = 0

            def poll_game(self):
                self.polls += 1
                return True

            def get_stats(self):
                return {'state': 'stopped'}

            def remember_settings(self, values):
                self.remembered.append(dict(values))
                return True

            def set_parameters(self, min_tdp=None, max_tdp=None, target_fps=None):
                self.params.append((min_tdp, max_tdp, target_fps))
                return True

            def refresh_bounds(self):
                return True

        self.monitor = MonitorStub()
        main.S.cfg = self.cfg
        main.S.monitor = self.monitor

        self._active = main.S.active
        main.S.active = True

    def tearDown(self):
        main.S.cfg = self._cfg
        main.S.monitor = self._monitor
        main.S.active = self._active

    def test_set_config_value_passes_tdp_settings_to_monitor(self):
        self.assertTrue(asyncio.run(main.Plugin().set_config_value('target_fps', 50)))
        self.assertEqual(self.monitor.remembered, [{'target_fps': 50}])
        self.assertEqual(self.cfg.get_value('target_fps'), 50)

    def test_other_keys_are_not_game_settings(self):
        self.assertTrue(asyncio.run(main.Plugin().set_config_value('language', 'ru')))
        self.assertEqual(self.monitor.remembered, [{'language': 'ru'}])
        # Монитор сам отфильтрует не-настройки; проверяем, что ключа нет в SETTING_KEYS.
        from backend.game_stats import SETTING_KEYS
        self.assertNotIn('language', SETTING_KEYS)

    def test_update_monitor_params_remembers_limits(self):
        asyncio.run(main.Plugin().update_monitor_params(min_tdp=18, max_tdp=65, target_fps=45))
        self.assertEqual(self.monitor.params, [(18, 65, 45)])
        self.assertEqual(self.monitor.remembered,
                         [{'min_tdp': 18.0, 'max_tdp': 65.0, 'target_fps': 45}])
        self.assertEqual(self.cfg.get_value('max_tdp'), 65.0)

    def test_stats_detect_the_game_while_auto_tdp_is_off(self):
        """Панель опрашивает состояние раз в 2 с — этим и определяется игра без Auto TDP."""
        asyncio.run(main.Plugin().get_stats())
        self.assertEqual(self.monitor.polls, 1)
        main.S.active = False
        asyncio.run(main.Plugin().get_stats())
        self.assertEqual(self.monitor.polls, 1, 'выключенный плагин ничего не определяет')

    def test_rejected_value_is_not_remembered(self):
        self.assertFalse(asyncio.run(main.Plugin().set_config_value('target_fps', 500)))
        self.assertEqual(self.monitor.remembered, [])


if __name__ == '__main__':
    unittest.main()
