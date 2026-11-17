# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""FanController на поддельном hwmon: кривая, сглаживание, режимы, защита от перегрева."""

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from backend.fan_controller import FanController, FanControllerException


class FakeHwmon:
    """Дерево hwmon в временном каталоге: каналы вентилятора и датчики температуры."""

    def __init__(self, root: Path):
        self.root = root
        fan = root / 'hwmon1'
        fan.mkdir()
        (fan / 'name').write_text('gpd_fan\n')
        (fan / 'pwm1').write_text('0\n')
        (fan / 'pwm1_enable').write_text('2\n')
        (fan / 'fan1_input').write_text('1800\n')
        temp = root / 'hwmon0'
        temp.mkdir()
        (temp / 'name').write_text('k10temp\n')
        self.pwm = fan / 'pwm1'
        self.enable = fan / 'pwm1_enable'
        self.temps = [temp / 'temp1_input', temp / 'temp2_input']
        for p in self.temps:
            p.write_text('52000\n')
        self.temps[1].write_text('61000\n')

    def set_temp(self, celsius: float) -> None:
        for p in self.temps:
            p.write_text(f'{int(celsius * 1000)}\n')

    def pwm_percent(self) -> float:
        return int(self.pwm.read_text().strip()) * 100.0 / 255.0


class FanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='autotdp-fan-'))
        self.hw = FakeHwmon(self.tmp)
        self.fan = FanController()
        # У настоящего контроллера каналы найдены в /sys/class/hwmon — подменяем на временные.
        self.fan.devices = [(self.hw.pwm, self.hw.enable)]
        self.fan.temp_paths = list(self.hw.temps)
        self.fan.temp_path = self.hw.temps[0]
        self.writes = []
        original = self.fan.set_fan_speed

        def counting(speed):
            self.writes.append(round(float(speed), 1))
            return original(speed)

        self.fan.set_fan_speed = counting

    def stop_background(self):
        self.fan._stop.set()
        if self.fan._thread is not None:
            self.fan._thread.join(2)

    def tearDown(self):
        self.fan.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- измерения --------------------------------------------------------
    def test_available_needs_channels_and_sensors(self):
        self.assertTrue(self.fan.is_available())
        self.fan.temp_paths = []
        self.assertFalse(self.fan.is_available())

    def test_temperature_is_max_of_all_sensors(self):
        self.assertEqual(self.fan.read_temperature(), 61.0)
        self.hw.set_temp(70.0)
        self.assertEqual(self.fan.read_temperature(), 70.0)

    # --- кривая -----------------------------------------------------------
    def test_calc_interpolates_and_clamps(self):
        self.assertEqual(self.fan.calc(50), 20.0)
        self.assertEqual(self.fan.calc(58), 24.0)      # 20 + 8 * (25-20) / 10
        self.assertEqual(self.fan.calc(10), 20.0)      # ниже первой точки
        self.assertEqual(self.fan.calc(120), 100.0)    # выше последней
        self.fan.curve = {}
        self.assertEqual(self.fan.calc(70), 100.0)     # пустая кривая не выключает охлаждение
        self.assertEqual(self.fan.calc(None), 100.0)

    def test_validate_curve(self):
        self.assertTrue(self.fan.validate_curve({50: 20, 90: 100})[0])
        ok, msg = self.fan.validate_curve({50: 20})
        self.assertFalse(ok)
        self.assertIn('2 points', msg)
        ok, msg = self.fan.validate_curve({50: 60, 60: 40})
        self.assertFalse(ok)
        self.assertIn('must not decrease', msg)
        ok, msg = self.fan.validate_curve({10: 20, 120: 30})
        self.assertFalse(ok)
        self.assertIn('out of range', msg)

    def test_set_curve_rejects_bad_curve(self):
        with self.assertRaises(FanControllerException):
            self.fan.set_curve({50: 60, 60: 40})
        self.fan.set_curve({'50': 20, '60': 30})
        self.assertEqual(self.fan.get_current_curve(), {50: 20, 60: 30})

    # --- сглаживание ------------------------------------------------------
    def test_hysteresis_keeps_target_until_temperature_moves(self):
        self.hw.set_temp(70)
        first = self.fan.compute_target(1.0)
        self.assertEqual(first, float(self.fan.calc(70)))
        self.hw.set_temp(71.5)                        # меньше 2 °C — пересчёта нет
        self.assertEqual(self.fan.compute_target(2.0), first)
        self.hw.set_temp(75)                          # больше 2 °C — пересчёт
        self.assertEqual(self.fan.compute_target(3.0), float(self.fan.calc(75)))

    def test_ramp_limits_up_and_down(self):
        self.fan._applied_pct = 50.0
        self.fan._last_write_t = 0.0
        self.assertEqual(self.fan.smooth(100.0, 1.0), 75.0)    # +25 %/с
        self.assertEqual(self.fan.smooth(0.0, 1.0), 40.0)      # −10 %/с
        self.assertEqual(self.fan.smooth(0.0, 10.0), 18.0)     # минимум 18 %

    def test_deadband_skips_small_change(self):
        self.fan.enabled = True
        self.hw.set_temp(70)
        self.assertTrue(self.fan.apply(1.0))
        self.assertFalse(self.fan.apply(1.5))          # 1.5 с: изменение < 2 %
        self.assertEqual(len(self.writes), 1)

    def test_enable_sets_manual_channel_and_minimum(self):
        self.assertTrue(self.fan.enable())
        self.assertEqual(self.hw.enable.read_text().strip(), '1', 'канал переведён в ручной режим')
        self.fan.disable()
        self.assertEqual(self.hw.enable.read_text().strip(), '2', 'прошивка вернула контроль')

    # --- фиксированная скорость и перегрев --------------------------------
    def test_manual_speed_is_written(self):
        self.assertTrue(self.fan.set_manual(30))
        self.assertEqual(self.fan.mode, 'manual')
        self.assertAlmostEqual(self.hw.pwm_percent(), 30.0, delta=0.5)
        self.assertEqual(self.fan.get_stats()['mode'], 'manual')

    def test_manual_speed_raised_to_curve_above_90c(self):
        self.fan.set_manual(20)
        self.stop_background()                 # дальше шаги задаёт сам тест
        self.hw.set_temp(95)
        self.fan._apply_manual(time.monotonic() + 10, force=True)
        self.assertTrue(self.fan.safety_active)
        self.assertAlmostEqual(self.hw.pwm_percent(), 100.0, delta=0.5)
        self.hw.set_temp(70)
        self.fan._apply_manual(time.monotonic() + 20, force=True)
        self.assertFalse(self.fan.safety_active)
        self.assertAlmostEqual(self.hw.pwm_percent(), 20.0, delta=0.5)

    # --- опережение по TDP ------------------------------------------------
    def test_feed_forward_only_on_raise(self):
        self.fan.note_tdp_change(30, 40)
        self.assertAlmostEqual(self.fan._tdp_boost_pct, 15.0)
        self.fan.note_tdp_change(40, 60)
        self.assertEqual(self.fan._tdp_boost_pct, 30.0)    # не больше 30 %
        self.fan._tdp_boost_until = 0.0
        self.fan.note_tdp_change(60, 40)
        self.assertEqual(self.fan._tdp_boost_now(time.monotonic()), 0.0)

    def test_target_includes_feed_forward(self):
        self.hw.set_temp(70)
        base = self.fan.compute_target(1.0)
        self.fan.note_tdp_change(30, 40)
        self.assertAlmostEqual(self.fan.compute_target(2.0), min(100.0, base + 15.0))


if __name__ == '__main__':
    unittest.main()
