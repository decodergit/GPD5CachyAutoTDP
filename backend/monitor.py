# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""
Цикл автоматического управления TDP (версия 2.4.0).

Решение принимает FpsHoldController. CPU load boost — отдельная ветка с собственным шагом
и тем же потолком плато, что и FPS-удержание.
Границы min/max всегда берутся из параметров пользователя (через _sync_bounds).
"""

import logging
import threading
import time
from collections import deque
from typing import Any

from .tdp_controller import TDPController
from .fps_reader import FPSReader
from .fps_hold_controller import FpsHoldController
from .game_stats import (DEFAULT_GAME, SETTING_KEYS, GameStats, detect_display, detect_game,
                         stats_key, steam_game_name)

logger = logging.getLogger(__name__)


class TDPMonitorException(Exception):
    pass


LOAD_BOOST_STEP_W = 5.0
LOAD_BOOST_INTERVAL_SEC = 1.5
GAME_DETECT_SEC = 10.0
# Тот же предел периода опроса, что у ползунка в интерфейсе и в README.
MAX_INTERVAL_SEC = 5.0


class TDPMonitor:
    STATE_STOPPED = 'stopped'
    STATE_RUNNING = 'running'
    STATE_WAITING = 'waiting'
    STATE_ERROR = 'error'

    def __init__(self, tdp: TDPController, config_manager: Any, fan=None):
        self.tdp = tdp
        self.cfg = config_manager
        self.fan = fan
        self.fps = FPSReader()
        self._lock = threading.Lock()
        # Запись TDP из цикла и сброс TDP в stop() сериализованы: иначе сброс на стартовый
        # уровень мог быть перебит шагом цикла, который уже висел внутри ryzenadj.
        self._write_lock = threading.Lock()
        # Определение игры зовут и цикл, и панель (get_stats): без блокировки они
        # могли одновременно сбросить окна контроллера и дважды записать конфиг.
        self._game_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._running = False
        self.state = self.STATE_STOPPED
        self._waiting_since = None
        self.target_fps = 40
        self.min_tdp = float(tdp.min_w)
        self.max_tdp = float(tdp.max_w)
        self.last_fps = None
        self.last_cpu_load = None
        self.last_gpu_load = None
        self.last_tdp = None
        self.fps_ctl = FpsHoldController(min_w=self.min_tdp, max_w=self.max_tdp)
        # Статистика по играм: рабочие уровни TDP для быстрого возврата после меню.
        self.game_stats = GameStats(getattr(config_manager, 'settings_dir', None))
        self.game = None
        self.game_name = None
        # Настройки текущей игры (3.9.0): подставляются при определении игры и
        # сохраняются, когда пользователь меняет ползунок в этой игре.
        self.game_settings = {}
        self.settings_source = 'global'
        self.display = None          # режим экрана: handheld-1920x1080, external-3840x2160 ...
        self.stats_key = None        # игра@режим: ключ рабочих уровней
        self._game_checked = -1e9
        self.fps_ctl.on_level = self._save_levels
        self.tdp_hold_level = None
        self.tdp_decision = ''
        # Для интерфейса (3.7.0): история за последнюю минуту и короткая фаза решения.
        # holding | raising | lowering | probing | short | boost | waiting
        self.history = deque(maxlen=240)   # (time.time(), fps, tdp)
        self.phase = ''
        self._stats = {'adjustments_made': 0, 'errors': 0, 'last_error': None,
                       'total_runtime_sec': 0, 'load_boosts_made': 0}

    # ------------------------------------------------------------------
    # Управление жизненным циклом
    # ------------------------------------------------------------------
    def start(self, min_tdp=15., max_tdp=80., target_fps=40, initial_tdp=None):
        if not self.tdp.available():
            raise TDPMonitorException('No real TDP backend available')
        if min_tdp > max_tdp or target_fps < 1:
            raise TDPMonitorException('Invalid monitor parameters')
        self._stop.clear()
        with self._lock:
            if self._running:
                return False
            self.min_tdp = max(self.tdp.min_w, float(min_tdp))
            self.max_tdp = min(self.tdp.max_w, float(max_tdp))
            self.target_fps = int(target_fps)
            self._sync_bounds()
            self.fps_ctl.reset()
            self.history.clear()
            self.phase = ''
            # Игру определяем заново: цикл мог остановиться в другой игре, и тогда
            # проверка «ключ не изменился» пропустила бы подстановку её настроек.
            self._game_checked = -1e9
            self.game = None
            self.stats_key = None
            self.game_settings = {}
            self.settings_source = 'global'
            self._update_game()
            cur = self.tdp.current_w
            if cur is None:
                saved_tdp = self.cfg.get_value('last_tdp', None)
                if saved_tdp is not None:
                    cur = saved_tdp
                else:
                    cur = initial_tdp if initial_tdp is not None else self.cfg.get_value('initial_tdp', 35)
            # Стартовый TDP игры главнее сохранённой уставки прошлого запуска.
            if self.settings_source == 'game' and (self.game_settings or {}).get('initial_tdp') is not None:
                cur = self._clamp_w(self.game_settings['initial_tdp'])
            cur = max(self.min_tdp, min(self.max_tdp, float(cur)))
            try:
                with self._write_lock:
                    self.tdp.set_tdp(cur)
            except Exception as e:
                self.state = self.STATE_ERROR
                self._stats['last_error'] = str(e)
                self._stats['errors'] += 1
                raise
            self.last_tdp = cur
            self.cfg.set_internal('last_tdp', cur)
            self._running = True
            self.state = self.STATE_WAITING
        self._thread = threading.Thread(target=self._loop, daemon=True, name='AutoTDP')
        self._thread.start()
        return True

    def stop(self, reset_to_initial=True):
        with self._lock:
            self._running = False
        self._stop.set()
        # Ждём поток столько, сколько длится худший шаг: опрос плюс вызов ryzenadj (4 с).
        # Раньше join(3) сдавался раньше и сброс TDP перебивался записью из цикла.
        if self._thread and self._thread.is_alive():
            self._thread.join(self._join_timeout())
            if self._thread.is_alive():
                logger.warning('AutoTDP: control thread is still finishing a step')
        reset_error = None
        with self._write_lock:
            # _apply проверяет _stop под этой же блокировкой, поэтому после сброса
            # цикл уже ничего не запишет.
            if reset_to_initial:
                try:
                    initial = float(self.cfg.get_value('initial_tdp', 35))
                    initial = max(self.tdp.min_w, min(self.tdp.max_w, initial))
                    self.tdp.set_tdp(initial)
                    self.last_tdp = initial
                    self.cfg.set_internal('last_tdp', initial)
                except Exception as e:
                    reset_error = str(e)
                    logger.error('Failed to restore initial TDP: %s', e, exc_info=True)
        with self._lock:
            self.state = self.STATE_STOPPED
            self._waiting_since = None
            # Потолок плато и окна не должны переходить в следующий запуск.
            self.fps_ctl.reset()
            self.tdp_hold_level = None
            self.tdp_decision = ''
        if reset_error:
            raise TDPMonitorException(reset_error)
        return True

    def _join_timeout(self):
        try:
            interval = float(self.cfg.get_value('check_interval_sec', 1))
        except (TypeError, ValueError):
            interval = 1.0
        # Шаг цикла: ожидание опроса плюс запись TDP (у ryzenadj таймаут 4 с) и запас.
        return max(6.0, interval + 7.0)

    def set_parameters(self, min_tdp=None, max_tdp=None, target_fps=None):
        with self._lock:
            if min_tdp is not None:
                self.min_tdp = float(min_tdp)
            if max_tdp is not None:
                self.max_tdp = float(max_tdp)
            if self.min_tdp > self.max_tdp:
                self.min_tdp, self.max_tdp = self.max_tdp, self.min_tdp
            if target_fps is not None:
                self.target_fps = int(target_fps)
            self._sync_bounds()
        return True

    def _sync_bounds(self):
        # Контроллер работает в границах пользователя, а не в границах железа.
        self.fps_ctl.min_w = float(self.min_tdp)
        self.fps_ctl.max_w = float(self.max_tdp)
        # Интервал подъёма и окно плато привязываем к периоду опроса: если опрашивать
        # чаще, чем разрешён подъём, шаг всё равно ждёт опроса. Плато проверяем на
        # нескольких замерах, иначе при частом опросе решение принимается по шуму.
        try:
            interval = float(self.cfg.get_value('check_interval_sec', 1))
        except (TypeError, ValueError):
            interval = 1.0
        interval = max(0.5, min(MAX_INTERVAL_SEC, interval))
        self.fps_ctl.raise_interval_sec = max(0.5, interval)
        self.fps_ctl.plateau_sec = max(3.0, interval * 3.0)

    def refresh_bounds(self):
        """Пересчитать границы контроллера после смены периода опроса (RPC set_check_interval)."""
        with self._lock:
            self._sync_bounds()
        return True

    # ------------------------------------------------------------------
    # Игра и её статистика
    # ------------------------------------------------------------------
    def _update_game(self, apply_level=False):
        """Раз в GAME_DETECT_SEC определяет игру и режим экрана; при смене любого из них
        загружает рабочие уровни именно этой пары (в руках и в доке на 4K — разные)."""
        now = time.monotonic()
        if now - self._game_checked < GAME_DETECT_SEC:
            return
        if not self._game_lock.acquire(blocking=False):
            return
        self._game_checked = now
        try:
            self._update_game_locked(apply_level=apply_level)
        finally:
            self._game_lock.release()

    def poll_game(self):
        """Определяет игру, даже когда Auto TDP выключен (зовёт панель из get_stats).

        Без этого настройки игры не подставлялись, пока управление не включено, а
        ползунки, подвинутые до включения, не попадали в настройки игры: игра была
        неизвестна, потому что её определял только цикл управления.
        """
        if self._game_lock.locked():
            return False
        self._update_game(apply_level=False)
        return self.game is not None

    def _update_game_locked(self, apply_level=False):
        try:
            game = detect_game() or DEFAULT_GAME
        except Exception as e:  # noqa: BLE001
            logger.debug('game detection failed: %s', e)
            game = DEFAULT_GAME
        try:
            display = detect_display()
        except Exception as e:  # noqa: BLE001
            logger.debug('display detection failed: %s', e)
            display = None
        key = stats_key(game, display)
        if key == self.stats_key:
            return
        game_changed = game != self.game
        if game_changed:
            self.game_name = self.game_stats.name_for_game(game) or steam_game_name(game)
            self.game_settings = self.game_stats.settings(game)
        self.game, self.display, self.stats_key = game, display, key
        # Потолки и границы прошлой игры или прошлого режима экрана здесь не действуют.
        self.fps_ctl.reset()
        self.fps_ctl.set_levels(self.game_stats.levels(key))
        started_at_game_tdp = False
        if game_changed:
            self._apply_game_settings()
            # У игры может быть свой стартовый TDP: начинаем с него, а не набираем шагами.
            started_at_game_tdp = self._apply_game_start_tdp()
        logger.info('AutoTDP: game %s (%s), display %s, saved levels %s, settings %s',
                    game, self.game_name, display, self.fps_ctl.levels(),
                    self.game_settings or 'common')
        # Смена режима посреди игры (док <-> в руках): сразу ставим типичный уровень
        # нового режима, не дожидаясь просадки или долгого поиска вниз.
        typical = self.fps_ctl.typical_level()
        if apply_level and not started_at_game_tdp and typical is not None and self.last_tdp is not None \
                and abs(typical - float(self.last_tdp)) >= 4.0:
            try:
                if self._apply(typical):
                    self.tdp_decision = f'режим {display}: уровень {typical:g} W'
                    logger.info('AutoTDP: switched to saved level %.0f W for %s', typical, key)
            except Exception as e:  # noqa: BLE001
                logger.warning('AutoTDP: applying saved level failed: %s', e)

    def _save_levels(self, levels):
        if self.stats_key:
            self.game_stats.put_levels(self.stats_key, levels, self.game_name)

    def _clamp_w(self, value) -> float:
        return max(float(self.tdp.min_w), min(float(self.tdp.max_w), float(value)))

    def _apply_game_settings(self):
        """Подставляет сохранённые настройки игры (3.9.0).

        Вызывается при смене игры и при старте Auto TDP, до первых решений: у игры
        может быть свой целевой FPS и свои границы TDP, и начинать с чужих нельзя.
        Применённые значения пишутся в конфиг, чтобы панель показывала именно их.
        """
        values = dict(self.game_settings or {})
        if not values:
            self.settings_source = 'global'
            return False
        applied = {}
        if 'target_fps' in values:
            self.target_fps = max(1, min(120, int(values['target_fps'])))
            applied['target_fps'] = self.target_fps
        if 'min_tdp' in values:
            self.min_tdp = self._clamp_w(values['min_tdp'])
            applied['min_tdp'] = self.min_tdp
        if 'max_tdp' in values:
            self.max_tdp = self._clamp_w(values['max_tdp'])
            applied['max_tdp'] = self.max_tdp
        if 'min_tdp' in applied or 'max_tdp' in applied:
            if self.min_tdp > self.max_tdp:
                self.min_tdp, self.max_tdp = self.max_tdp, self.min_tdp
            applied['min_tdp'], applied['max_tdp'] = self.min_tdp, self.max_tdp
        if 'initial_tdp' in values:
            applied['initial_tdp'] = self._clamp_w(values['initial_tdp'])
        if 'load_boost_threshold' in values:
            applied['load_boost_threshold'] = max(90.0, min(100.0, float(values['load_boost_threshold'])))
        if 'load_boost_enabled' in values:
            applied['load_boost_enabled'] = bool(values['load_boost_enabled'])
        self._sync_bounds()
        # В конфиг пишем уже проверенные значения: панель и следующий запуск должны
        # видеть те же цифры, что и контроллер, а не то, что лежало в файле.
        for key, value in applied.items():
            try:
                self.cfg.set_internal(key, value)
            except Exception as e:  # noqa: BLE001 - сохранение не должно ломать управление
                logger.debug('game settings: cannot store %s: %s', key, e)
        self.settings_source = 'game'
        logger.info('AutoTDP: settings of %s applied: %s', self.game, applied)
        return True

    def _apply_game_start_tdp(self) -> bool:
        """Ставит стартовый TDP игры, если он у неё есть. Возвращает True, если записал."""
        if not self._running:
            return False
        value = (self.game_settings or {}).get('initial_tdp')
        if value is None:
            return False
        target = self._clamp_w(value)
        try:
            if not self._apply(target):
                return False
        except Exception as e:  # noqa: BLE001 - ошибка записи не должна ломать цикл
            logger.warning('AutoTDP: game start TDP failed: %s', e)
            return False
        self.tdp_decision = f'стартовый TDP игры {target:g} W'
        return True

    def remember_settings(self, values) -> bool:
        """Запоминает настройки для текущей игры (пользователь подвинул ползунок).

        Без определённой игры (default) ничего не сохраняется: общие значения живут
        в config.json, и запись на каждое изменение там уже есть.
        """
        game = self.game
        if not game or game == DEFAULT_GAME:
            return False
        # Игру определяет цикл или панель (poll_game); если определение устарело,
        # писали бы настройки игры, которая уже закрыта.
        fresh = self._running or (time.monotonic() - self._game_checked <= GAME_DETECT_SEC)
        if not fresh:
            return False
        clean = {k: v for k, v in (values or {}).items() if k in SETTING_KEYS}
        if not clean:
            return False
        merged = dict(self.game_settings or {})
        merged.update(clean)
        self.game_settings = merged
        self.game_stats.put_settings(game, merged, self.game_name)
        self.settings_source = 'game'
        return True

    # ------------------------------------------------------------------
    # Установка TDP
    # ------------------------------------------------------------------
    def _apply(self, new: float, load_boost: bool = False) -> bool:
        """Единственная точка записи TDP в цикле. Возвращает True, если значение реально изменилось."""
        with self._write_lock:
            if self._stop.is_set():
                return False
            cur = self.last_tdp if self.last_tdp is not None else new
            new = max(self.min_tdp, min(self.max_tdp, float(new)))
            if abs(new - cur) < 0.5:
                return False
            self.tdp.set_tdp(new)
            # Опережение вентилятора: температура растёт с задержкой, раскручиваем заранее.
            if self.fan is not None and hasattr(self.fan, 'note_tdp_change'):
                try:
                    self.fan.note_tdp_change(cur, new)
                except Exception as e:
                    logger.debug('fan feed-forward failed: %s', e)
            self.last_tdp = new
            self._stats['adjustments_made'] += 1
            if load_boost:
                self._stats['load_boosts_made'] += 1
            return True

    # ------------------------------------------------------------------
    # Основной цикл
    # ------------------------------------------------------------------
    def _loop(self):
        started = time.time()
        last_boost = 0.0
        while not self._stop.is_set():
            try:
                self._update_game(apply_level=True)
                metrics = self.fps.read_metrics()
                fps = metrics.get('fps')
                cpu = metrics.get('cpu_load')
                gpu = metrics.get('gpu_load')
                self.last_fps = fps
                self.last_cpu_load = cpu
                self.last_gpu_load = gpu
                cur_read = self.tdp.read_tdp()
                if cur_read is not None:
                    self.last_tdp = cur_read
                if fps is None or self.last_tdp is None:
                    if self.state != self.STATE_WAITING or self._waiting_since is None:
                        self._waiting_since = time.monotonic()
                    self.state = self.STATE_WAITING
                    self.phase = 'waiting'
                else:
                    self._waiting_since = None
                    cur = float(self.last_tdp)
                    now = time.time()
                    threshold = float(self.cfg.get_value('load_boost_threshold', 95))
                    boost_enabled = bool(self.cfg.get_value('load_boost_enabled', True))
                    # Цель — ровно заданный FPS (3.10.0): запаса сверху больше нет,
                    # просадку ловит raise_deadband контроллера.
                    goal = float(self.target_fps)
                    high_cpu = cpu is not None and cpu > threshold
                    high_gpu = gpu is not None and gpu > threshold
                    # Замер отдаётся контроллеру всегда, в том числе во время буста: иначе
                    # его окна средних пустеют, и первое решение после буста считается
                    # по устаревшим кадрам (на буст TDP меняет не контроллер).
                    self.fps_ctl.observe(now, fps)
                    # CPU load boost не зависит от FPS (компиляция шейдеров).
                    # GPU load boost — только при дефиците FPS, иначе жёсткий кап FPS поднимет TDP до максимума.
                    load_boost = boost_enabled and (high_cpu or (high_gpu and fps < goal))

                    if load_boost:
                        # Потолок плато действует и на буст: не выше, чем контроллер уже признал бесполезным.
                        ceil = self.fps_ctl.ceiling_now(now)
                        target = cur + LOAD_BOOST_STEP_W
                        if ceil is not None:
                            target = min(target, ceil)
                        if now - last_boost >= LOAD_BOOST_INTERVAL_SEC and target > cur + 0.5:
                            if self._apply(target, load_boost=True):
                                last_boost = now
                                # Уровень выставил буст: окна плато и проба поиска
                                # начинаются от него, а не от прежнего шага.
                                self.fps_ctl.note_tdp_change(now, float(self.last_tdp), fps)
                        self.tdp_hold_level = ceil
                        self.tdp_decision = 'load boost' if target > cur + 0.5 else 'load boost: потолок плато'
                        self.phase = 'boost'
                    else:
                        new_w = self.fps_ctl.decide(now, cur, goal)
                        self.tdp_decision = self.fps_ctl.reason
                        if abs(new_w - cur) >= 0.5:
                            if not self._apply(new_w):
                                # Изменение обрезано границей — проба плато не должна считать его состоявшимся.
                                self.fps_ctl.cancel_probe()
                        self.tdp_hold_level = self.fps_ctl.ceiling_now(now)
                        self.phase = self._phase(cur, new_w, fps, goal)
                    self.history.append((now, float(fps), float(self.last_tdp)))
                    self.state = self.STATE_RUNNING
                self._stats['total_runtime_sec'] = int(time.time() - started)
            except Exception as e:
                logger.error('monitor: %s', e, exc_info=True)
                self._stats['errors'] += 1
                self._stats['last_error'] = str(e)
                self.state = self.STATE_ERROR
            self._stop.wait(float(self.cfg.get_value('check_interval_sec', 1)))

    def _phase(self, cur, new_w, fps, goal):
        if new_w > cur + 0.5:
            return 'raising'
        if new_w < cur - 0.5:
            return 'lowering'
        if self.fps_ctl.search_state().get('state') == 'probing':
            return 'probing'
        if fps < goal - self.fps_ctl.raise_deadband:
            # «Не хватает на пределе» — только если TDP упёрся в максимум или потолок плато;
            # иначе это пауза между шагами подъёма.
            ceil = self.fps_ctl.ceiling_now(time.time())
            limit = min(self.max_tdp, ceil) if ceil is not None else self.max_tdp
            return 'short' if cur >= limit - 0.5 else 'raising'
        return 'holding'

    def history_last(self, seconds=60.0):
        """[[сколько секунд назад, fps, tdp]] за последние seconds, от старых к новым."""
        now = time.time()
        return [[round(now - t, 1), round(f, 1), round(w, 1)]
                for t, f, w in list(self.history) if now - t <= seconds]

    def get_stats(self):
        with self._lock:
            return {
                'state': self.state,
                'running': self._running,
                'target_fps': self.target_fps,
                'min_tdp': self.min_tdp,
                'max_tdp': self.max_tdp,
                'last_fps': self.last_fps,
                'last_cpu_load': self.last_cpu_load,
                'last_gpu_load': self.last_gpu_load,
                'load_boost_enabled': bool(self.cfg.get_value('load_boost_enabled', True)),
                'load_boost_threshold': float(self.cfg.get_value('load_boost_threshold', 95)),
                'last_tdp': self.last_tdp,
                'goal_fps': float(self.target_fps),
                'tdp_hold_level': self.tdp_hold_level,
                'tdp_decision': self.tdp_decision,
                'tdp_search': self.fps_ctl.search_state(),
                'game': self.game,
                'game_name': self.game_name,
                'display': self.display,
                'phase': self.phase if self._running else 'off',
                'history': self.history_last(),
                'game_levels': self.fps_ctl.levels(),
                'settings_source': self.settings_source,
                'game_settings': dict(self.game_settings or {}),
                'recall_level': self.fps_ctl.recall_level(float(self.last_tdp)) if self.last_tdp is not None else None,
                **self._stats,
                'fps_source': self.fps.path and str(self.fps.path),
                'waiting_seconds': (max(0.0, time.monotonic() - self._waiting_since)
                                    if self.state == self.STATE_WAITING and self._waiting_since is not None else 0.0),
            }
