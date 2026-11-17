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


if __name__ == '__main__':
    unittest.main()
