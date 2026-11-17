# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""ConfigManager: умолчания, миграции, схема RPC, атомарная запись, битый файл."""

import json
import unittest

from backend.config_manager import ConfigException, ConfigManager
from backend.version import version
from tests.fakes import TempSettings


class DefaultsTest(TempSettings, unittest.TestCase):
    def test_defaults_written_when_file_missing(self):
        cfg = self.cfg.load_config()
        self.assertTrue((self.settings_dir / 'config.json').is_file())
        self.assertEqual(cfg['target_fps'], 40)
        self.assertEqual(cfg['max_tdp'], 80)
        self.assertEqual(cfg['plugin_enabled'], True)
        self.assertEqual(cfg['fan_control']['mode'], 'curve')
        self.assertEqual(cfg['language'], 'auto')

    def test_version_comes_from_plugin_json(self):
        self.assertEqual(ConfigManager.DEFAULT_CONFIG['version'], version())

    def test_nested_values_and_round_trip(self):
        self.cfg.load_config()
        self.cfg.set_value('target_fps', 55)
        self.cfg.set_internal('fan_control.mode', 'manual')
        again = ConfigManager(str(self.settings_dir))
        loaded = again.load_config()
        self.assertEqual(loaded['target_fps'], 55)
        self.assertEqual(loaded['fan_control']['mode'], 'manual')


class CorruptionTest(TempSettings, unittest.TestCase):
    def test_corrupt_file_is_quarantined(self):
        (self.settings_dir / 'config.json').write_text('{ this is not json')
        loaded = self.cfg.load_config()
        self.assertEqual(loaded['target_fps'], 40)
        backups = list(self.settings_dir.glob('config.json.corrupt-*'))
        self.assertEqual(len(backups), 1)
        self.assertTrue(json.loads((self.settings_dir / 'config.json').read_text()))

    def test_root_not_object_is_quarantined(self):
        (self.settings_dir / 'config.json').write_text('[1, 2, 3]')
        self.assertEqual(self.cfg.load_config()['target_fps'], 40)
        self.assertEqual(len(list(self.settings_dir.glob('config.json.corrupt-*'))), 1)


class MigrationTest(TempSettings, unittest.TestCase):
    def write(self, data):
        (self.settings_dir / 'config.json').write_text(json.dumps(data))

    def test_max_tdp_55_from_1x_is_raised(self):
        self.write({'enabled': True, 'target_fps': 30, 'max_tdp': 55})
        loaded = self.cfg.load_config()
        self.assertEqual(loaded['max_tdp'], 80)
        self.assertEqual(loaded['config_version'], '2.0.0')
        # Миграция сохранена на диск.
        self.assertEqual(json.loads((self.settings_dir / 'config.json').read_text())['max_tdp'], 80)

    def test_max_tdp_55_kept_when_config_version_present(self):
        self.write({'max_tdp': 55, 'config_version': '3.0.0'})
        self.assertEqual(self.cfg.load_config()['max_tdp'], 55)

    def test_initial_tdp_and_missing_limits(self):
        self.write({'target_fps': 40, 'max_tdp': 20})
        loaded = self.cfg.load_config()
        self.assertEqual(loaded['initial_tdp'], 20)   # min(35, max_tdp)
        self.write({'target_fps': 40})
        loaded = self.cfg.load_config()
        self.assertEqual(loaded['min_tdp'], 15)
        self.assertEqual(loaded['max_tdp'], 80)

    def test_removed_tdp_step_is_dropped(self):
        self.write({'tdp_step': 5, 'config_version': '3.0.0'})
        self.assertNotIn('tdp_step', self.cfg.load_config())

    def test_fan_mode_migrated_from_enabled(self):
        self.write({'fan_control': {'enabled': False, 'curve': {'50': 20, '60': 30}}})
        loaded = self.cfg.load_config()
        self.assertEqual(loaded['fan_control']['mode'], 'firmware')
        self.assertEqual(loaded['fan_control']['manual_pct'], 50)

        self.write({'fan_control': {'enabled': True, 'mode': 'auto'}})
        self.assertEqual(self.cfg.load_config()['fan_control']['mode'], 'curve')


class SchemaTest(TempSettings, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg.load_config()

    def test_rejects_out_of_range_numbers(self):
        for key, value in (('target_fps', 500), ('target_fps', 0), ('min_tdp', 2),
                           ('max_tdp', 120), ('load_boost_threshold', 50),
                           ('check_interval_sec', 6.0), ('check_interval_sec', 0.2)):
            with self.assertRaises(ConfigException, msg=f'{key}={value}'):
                self.cfg.set_value(key, value)

    def test_rejects_wrong_types(self):
        with self.assertRaises(ConfigException):
            self.cfg.set_value('enabled', 'yes')
        with self.assertRaises(ConfigException):
            self.cfg.set_value('target_fps', True)
        with self.assertRaises(ConfigException):
            self.cfg.set_value('target_fps', 40.5)
        with self.assertRaises(ConfigException):
            self.cfg.set_value('language', 'de')

    def test_rejects_unknown_key(self):
        with self.assertRaises(ConfigException):
            self.cfg.set_value('nonsense', 1)

    def test_accepts_interval_up_to_five_seconds(self):
        self.assertTrue(self.cfg.set_value('check_interval_sec', 5.0))
        self.assertEqual(self.cfg.get_value('check_interval_sec'), 5.0)

    def test_validate_config(self):
        self.assertTrue(self.cfg.validate_config({'enabled': True, 'target_fps': 40,
                                                  'min_tdp': 15, 'max_tdp': 80})[0])
        self.assertFalse(self.cfg.validate_config({'enabled': True, 'target_fps': 500})[0])
        self.assertFalse(self.cfg.validate_config({'enabled': True, 'min_tdp': 60,
                                                   'max_tdp': 40})[0])
        self.assertFalse(self.cfg.validate_config({'language': 'de'})[0])

    def test_reset_to_defaults(self):
        self.cfg.set_value('target_fps', 90)
        self.assertTrue(self.cfg.reset_to_defaults())
        self.assertEqual(self.cfg.get_value('target_fps'), 40)


if __name__ == '__main__':
    unittest.main()
