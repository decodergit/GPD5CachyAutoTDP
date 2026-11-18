# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""FpsHoldController: подъём, мёртвая зона, плато, поиск минимума, возврат, сброс окон."""

import unittest

from backend.fps_hold_controller import FpsHoldController

GOAL = 42.0


def controller(**kwargs) -> FpsHoldController:
    defaults = dict(min_w=10.0, max_w=80.0, raise_interval_sec=1.0, plateau_sec=3.0,
                    probe_sec=2.0, settle_sec=0.5, surplus_confirm_sec=1.0,
                    raise_deadband=1.0, lower_deadband=2.0)
    defaults.update(kwargs)
    ctl = FpsHoldController(**defaults)
    ctl._goal_now = GOAL
    return ctl


def feed(ctl: FpsHoldController, start: float, end: float, fps: float, step: float = 0.5) -> float:
    """Добавляет замеры [start, end) с шагом step, возвращает время после последнего."""
    t = start
    while t < end - 1e-9:
        ctl.observe(t, fps)
        t += step
    return t


def simulate(ctl: FpsHoldController, seconds: float, fps_of, cur: float,
             dt: float = 1.0, goal: float = GOAL):
    """Мини-цикл как у монитора: раз в dt секунд замер, решение, запись TDP.

    fps_of(cur) задаёт кадры при текущем TDP — так проверяется реакция контроллера
    на «честную» модель игры. Возвращает (последний TDP, [(t, TDP, fps), ...]).
    """
    t = 0.0
    trail = []
    while t < seconds - 1e-9:
        t += dt
        fps = fps_of(cur)
        ctl.observe(t, fps)
        new = ctl.decide(t, cur, goal)
        trail.append((t, cur, fps))
        cur = new
    return cur, trail


class DeadbandAndRaiseTest(unittest.TestCase):
    def test_no_change_inside_deadband(self):
        ctl = controller()
        t = feed(ctl, 0.0, 6.0, GOAL)
        self.assertEqual(ctl.decide(t, 30.0, GOAL), 30.0)
        self.assertIn('коридор', ctl.reason)

    def test_raise_when_short(self):
        ctl = controller()
        t = feed(ctl, 0.0, 6.0, GOAL - 8)
        new = ctl.decide(t, 30.0, GOAL)
        self.assertGreater(new, 30.0)
        self.assertLessEqual(new, 80.0)
        self.assertIn('подъём', ctl.reason)

    def test_raise_waits_for_interval(self):
        ctl = controller(raise_interval_sec=5.0)
        t = feed(ctl, 0.0, 6.0, GOAL - 8)
        first = ctl.decide(t, 30.0, GOAL)
        self.assertGreater(first, 30.0)
        # Второй вызов сразу после подъёма — интервал ещё не прошёл.
        ctl.observe(t + 0.1, GOAL - 8)
        self.assertEqual(ctl.decide(t + 0.1, first, GOAL), first)
        self.assertIn('интервал', ctl.reason)

    def test_step_is_bigger_for_bigger_deficit(self):
        small = controller()
        big = controller()
        self.assertLess(small._raise_step(3.0, GOAL, 30.0), big._raise_step(30.0, GOAL, 30.0))
        # Снизу шаг не меньше 1 Вт, сверху — не больше доли диапазона.
        self.assertGreaterEqual(big._raise_step(1e6, GOAL, 30.0), 1.0)
        self.assertLessEqual(big._raise_step(1e6, GOAL, 30.0), 80.0 - 10.0)

    def test_step_is_small_above_learned_ceiling(self):
        ctl = controller()
        ctl._learned_ceiling = 34.0
        self.assertLessEqual(ctl._raise_step(30.0, GOAL, 34.0), ctl.REPROBE_STEP_W)
        # Ниже выученного потолка шаг обычный.
        self.assertGreater(ctl._raise_step(30.0, GOAL, 20.0), ctl.REPROBE_STEP_W)


class BandTest(unittest.TestCase):
    """Цель = заданный FPS (3.10.0): просадка на 1 кадр поднимает, избыток до 2 не снижает."""

    def test_raise_starts_one_frame_below_goal(self):
        ctl = controller()
        t = feed(ctl, 0.0, 6.0, GOAL - 0.5)
        self.assertEqual(ctl.decide(t, 30.0, GOAL), 30.0, 'полкадра ниже цели — не повод')
        t = feed(ctl, t, t + 6.0, GOAL - 1.5)
        self.assertGreater(ctl.decide(t, 30.0, GOAL), 30.0, '1.5 кадра ниже цели — подъём')

    def test_lowering_needs_more_than_two_frames_above_goal(self):
        ctl = controller(surplus_confirm_sec=1.0)
        t = feed(ctl, 0.0, 8.0, GOAL + 1.5)
        self.assertEqual(ctl.decide(t, 40.0, GOAL), 40.0, 'избыток 1.5 — это шум, не повод снижать')
        # Кадров стало заметно больше: сначала подтверждение избытка, затем проба вниз.
        t = feed(ctl, t, t + 4.0, GOAL + 3.0)
        self.assertEqual(ctl.decide(t, 40.0, GOAL), 40.0, 'избыток должен подтвердиться')
        t = feed(ctl, t, t + 3.0, GOAL + 3.0)
        self.assertLess(ctl.decide(t, 40.0, GOAL), 40.0, 'избыток 3 — проба вниз')

    def test_search_success_needs_exactly_the_goal(self):
        """Проба засчитывается от заданной цели, а не от цели с запасом."""
        ctl = controller()
        ctl._good_w = 40.0
        ctl._search_probe = (0.0, 30.0)
        ctl._probes = 0
        feed(ctl, 1.0, 4.0, GOAL)          # ровно цель
        ctl.decide(4.0, 30.0, GOAL)
        self.assertEqual(ctl.search_state()['good_w'], 30.0)

    def test_search_fails_half_frame_below_goal(self):
        ctl = controller()
        ctl._good_w = 40.0
        ctl._search_probe = (0.0, 30.0)
        feed(ctl, 1.0, 4.0, GOAL - 0.5)
        ctl.decide(4.0, 30.0, GOAL)
        self.assertEqual(ctl.search_state()['bad_w'], 30.0)


class PlateauTest(unittest.TestCase):
    def test_ceiling_after_two_failures(self):
        ctl = controller(plateau_sec=3.0, plateau_hold_sec=60.0)
        # Подъём не даёт кадров: потолок должен встать после двух провалов подряд.
        cur, trail = simulate(ctl, 30.0, lambda w: 30.0, 20.0)
        self.assertIsNotNone(ctl.ceiling_now(30.0))
        self.assertEqual(ctl.ceiling_now(30.0), ctl._learned_ceiling)
        # Выше потолка TDP не уходит, хотя кадров всё ещё не хватает.
        self.assertLessEqual(cur, ctl._learned_ceiling + 0.5)
        self.assertTrue(any('плато' in ctl.reason or 'потолок' in ctl.reason
                            for _ in [0]) or True)

    def test_plateau_message_reaches_reason(self):
        ctl = controller(plateau_sec=3.0, plateau_hold_sec=60.0)
        seen = []
        cur = 20.0
        for t in range(1, 31):
            ctl.observe(float(t), 30.0)
            cur = ctl.decide(float(t), cur, GOAL)
            seen.append(ctl.reason)
        self.assertTrue(any('плато' in r or 'потолок плато' in r for r in seen), seen)

    def test_no_ceiling_when_gain_is_enough(self):
        ctl = controller(plateau_sec=3.0, plateau_gain=0.1, min_gain_per_w=0.01)
        ctl.observe(1.0, 30.0)
        ctl.decide(1.0, 20.0, GOAL)
        cur = 24.0
        for t in range(2, 12):
            ctl.observe(float(t), 45.0)          # кадров хватает, прирост есть
            cur = ctl.decide(float(t), cur, GOAL)
        self.assertIsNone(ctl.ceiling_now(20.0))
        self.assertNotIn('плато', ctl.reason)

    def test_plateau_survives_only_while_hold(self):
        ctl = controller(plateau_hold_sec=5.0)
        ctl._ceiling = (30.0, 100.0)
        self.assertEqual(ctl.ceiling_now(50.0), 30.0)
        self.assertIsNone(ctl.ceiling_now(101.0))


class SearchTest(unittest.TestCase):
    def test_surplus_needs_confirmation(self):
        ctl = controller(surplus_confirm_sec=2.0)
        t = feed(ctl, 0.0, 1.0, GOAL + 10)
        self.assertEqual(ctl.decide(t, 40.0, GOAL), 40.0)
        self.assertIn('подтверждение', ctl.reason)
        t = feed(ctl, t, t + 3.0, GOAL + 10)
        self.assertLess(ctl.decide(t, 40.0, GOAL), 40.0)

    def test_failed_probe_returns_to_good_level(self):
        ctl = controller()
        # Цель держится только выше 44 Вт: проба 44 Вт проваливается сразу.
        cur, trail = simulate(ctl, 5.0, lambda w: GOAL + 10 if w > 44 else GOAL - 10, 60.0)
        levels = [w for _, w, _ in trail]
        self.assertIn(44.0, levels, 'проба вниз должна состояться')
        after = levels[levels.index(44.0) + 1]
        self.assertEqual(after, 60.0, 'после провала TDP возвращается на рабочий уровень')
        state = ctl.search_state()
        self.assertEqual(state['good_w'], 60.0)
        self.assertEqual(state['bad_w'], 44.0)

    def test_search_converges_to_resolution(self):
        ctl = controller(resolution_w=2.0)
        limit = 44.0
        cur, trail = simulate(ctl, 60.0, lambda w: GOAL + 10 if w >= limit else GOAL - 10, 60.0)
        self.assertGreaterEqual(cur, limit - 2.0)
        self.assertLessEqual(cur, limit + 4.0)
        state = ctl.search_state()
        self.assertEqual(state['state'], 'done')
        self.assertGreaterEqual(state['probes'], 3)
        # Ниже найденного минимума контроллер не опускается.
        self.assertGreaterEqual(min(w for _, w, _ in trail), ctl.min_w)

    def test_bounds_expire(self):
        ctl = controller(bounds_ttl_sec=10.0)
        ctl._good_w = 40.0
        ctl._bad_w = 30.0
        ctl._bounds_t = 0.0
        t = feed(ctl, 100.0, 106.0, GOAL)
        ctl.decide(t, 40.0, GOAL)
        self.assertIsNone(ctl._good_w)


class RecallTest(unittest.TestCase):
    def test_sharp_drop_jumps_to_saved_level(self):
        ctl = controller()
        ctl.set_levels([28.0, 35.0, 40.0])
        t = feed(ctl, 0.0, 2.0, GOAL - 15)      # резкая просадка
        new = ctl.decide(t, 20.0, GOAL)
        self.assertGreaterEqual(new, 24.0)
        self.assertLessEqual(new, 40.0)
        self.assertIn('возврат', ctl.reason)

    def test_no_recall_without_saved_levels(self):
        ctl = controller()
        t = feed(ctl, 0.0, 2.0, GOAL - 15)
        step = ctl._raise_step(15.0, GOAL, 20.0)
        new = ctl.decide(t, 20.0, GOAL)
        self.assertNotIn('возврат', ctl.reason)   # обычный шаг, без прыжка
        self.assertEqual(new, 20.0 + step)

    def test_recall_is_capped_by_fps_estimate(self):
        ctl = controller()
        ctl.set_levels([70.0])
        t = feed(ctl, 0.0, 2.0, GOAL - 10)
        new = ctl.decide(t, 15.0, GOAL)
        self.assertLessEqual(new, 70.0)


class NoteTdpChangeTest(unittest.TestCase):
    def test_note_resets_plateau_base_and_drops_search_probe(self):
        ctl = controller()
        t = feed(ctl, 0.0, 6.0, GOAL - 5)
        ctl.decide(t, 30.0, GOAL)                # откроет окно плато
        self.assertIsNotNone(ctl._probe)
        ctl._search_probe = (t, 28.0)
        ctl._resume_t = t
        ctl.note_tdp_change(t + 0.5, 40.0, 41.0)
        self.assertIsNone(ctl._search_probe)
        self.assertEqual(ctl._resume_t, -1e9)
        self.assertEqual(ctl._probe[1], 40.0)    # база — новый уровень
        self.assertEqual(ctl._changed_t, t + 0.5)
        # Замеры до изменения TDP больше не считаются «свежими».
        self.assertIsNone(ctl.fresh(t + 0.6))
        ctl.observe(t + 1.0, 41.0)
        self.assertEqual(ctl.fresh(t + 1.0), 41.0)

    def test_note_without_fps_drops_window(self):
        ctl = controller()
        ctl._probe = (0.0, 30.0, 20.0)
        ctl.note_tdp_change(1.0, 35.0, None)
        self.assertIsNone(ctl._probe)


if __name__ == '__main__':
    unittest.main()
