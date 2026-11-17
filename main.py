# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
import asyncio, functools, logging, os, sys, time
from pathlib import Path
_PLUGIN_DIR=os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path: sys.path.insert(0,_PLUGIN_DIR)
try:
 import decky as _decky
 SETTINGS_DIR=getattr(_decky, 'DECKY_PLUGIN_SETTINGS_DIR', os.environ.get('DECKY_PLUGIN_SETTINGS_DIR', '/tmp/autotdpfps'))
 LOG_DIR=getattr(_decky, 'DECKY_PLUGIN_LOG_DIR', os.environ.get('DECKY_PLUGIN_LOG_DIR', '/tmp'))
except ImportError:
 try:
  import decky_plugin as _decky
  SETTINGS_DIR=getattr(_decky, 'DECKY_PLUGIN_SETTINGS_DIR', os.environ.get('DECKY_PLUGIN_SETTINGS_DIR', '/tmp/autotdpfps'))
  LOG_DIR=getattr(_decky, 'DECKY_PLUGIN_LOG_DIR', os.environ.get('DECKY_PLUGIN_LOG_DIR', '/tmp'))
 except ImportError:
  SETTINGS_DIR=os.environ.get('DECKY_PLUGIN_SETTINGS_DIR','/tmp/autotdpfps'); LOG_DIR=os.environ.get('DECKY_PLUGIN_LOG_DIR','/tmp')
try:
 Path(LOG_DIR).mkdir(parents=True,exist_ok=True)
 _handlers=[logging.StreamHandler(), logging.FileHandler(Path(LOG_DIR)/'plugin.log')]
except Exception:
 _handlers=[logging.StreamHandler()]
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s',handlers=_handlers)
logger=logging.getLogger('autotdp')

def _vendor_ryzenadj():
 try:
  local=Path(_PLUGIN_DIR)/'bin'/'ryzenadj'
  # 3.5.0: ryzenadj входит в архив плагина. Decky распаковывает zip средствами Python,
  # а они не сохраняют бит исполнения — возвращаем его сами.
  if local.is_file() and not os.access(local,os.X_OK):
   os.chmod(local,0o755)
   logger.info('AutoTDP: restored executable bit on bundled ryzenadj')
  if local.is_file() and os.access(local,os.X_OK):
   return str(local)
  # Запасной путь: файла нет (старая установка) — копируем из PowerControl.
  candidates=[
   Path(os.environ.get('DECKY_HOME','/home/deck/homebrew'))/'plugins/PowerControl/bin/ryzenadj',
   Path('/home/deck/homebrew/plugins/PowerControl/bin/ryzenadj'),
  ]
  source=next((p for p in candidates if p.is_file() and os.access(p,os.X_OK)),None)
  if source is not None:
   local.parent.mkdir(parents=True,exist_ok=True)
   import shutil
   shutil.copy2(source,local)
   os.chmod(local,0o755)
   logger.info('AutoTDP: vendored ryzenadj from PowerControl: %s',source)
 except Exception as e:
  logger.warning('AutoTDP: could not vendor ryzenadj: %s',e)

_vendor_ryzenadj()
from backend.config_manager import ConfigManager, ConfigException
from backend.tdp_controller import TDPController, TDPControllerException
from backend.monitor import TDPMonitor, TDPMonitorException, MAX_INTERVAL_SEC
from backend.cpu_online import restore_all_cpus
from backend.fan_controller import FanController, FanControllerException
from backend.mangohud_controller import MangoHudController
from backend.version import version as build_version
from backend import gui_lock
try:
 from backend.epp_controller import EPPController, EPPNotAvailableException
except Exception: EPPController=None

# ---------------------------------------------------------------------------
# Состояние плагина хранится в модульном объекте, а не в self.
# Причина (лог 1.3.0): Decky вызывал _main с классом Plugin вместо экземпляра,
# из-за чего self.cfg и self._startup_watchdog() ломались.
# Все функции ниже не зависят от того, чем является первый аргумент.
# ---------------------------------------------------------------------------
class _State: pass
S=_State()
S.cfg=None; S.tdp=None; S.fan=None; S.mangohud=None; S.epp=None
S.monitor=None; S.watchdog_task=None; S.init_errors=[]
# Полное отключение (3.3.0): плагин активен, только если включён общий переключатель
# plugin_enabled И окно tdp_gui.py не держит блокировку. Неактивный плагин не пишет
# ни TDP, ни вентилятор: монитор остановлен, вентилятор отдан прошивке.
S.active=False; S.suspended_for=None; S.gui_task=None
S.state_lock=asyncio.Lock()
GUI_POLL_S=1.0

WATCHDOG_TIMEOUT_S=10.0
WATCHDOG_COOLDOWN_S=30.0

def _safe(default, label):
 """Декоратор: исключение RPC не уходит в Decky, а логируется и заменяется значением по умолчанию."""
 def deco(fn):
  @functools.wraps(fn)
  async def wrapper(*args, **kwargs):
   try:
    return await fn(*args, **kwargs)
   except asyncio.CancelledError:
    raise
   except Exception as e:
    logger.exception("AutoTDP: %s failed: %s", label, e)
    return default() if callable(default) else default
  return wrapper
 return deco

async def _stop_runtime():
 old_monitor=S.monitor
 if old_monitor:
  try: old_monitor.stop(reset_to_initial=False)
  except Exception: logger.exception("AutoTDP: monitor cleanup failed during restart")
 old_fan=S.fan
 if old_fan:
  try: old_fan.disable()
  except Exception: logger.exception("AutoTDP: fan cleanup failed during restart")
 for attr in ('monitor','fan','tdp','mangohud','epp','cfg'):
  setattr(S, attr, None)
 S.active=False

async def _initialize():
 logger.info("AutoTDP: initialization start")
 ok=True
 S.init_errors=[]
 try:
  S.cfg=ConfigManager(SETTINGS_DIR); S.cfg.load_config(); logger.info("AutoTDP: config ready")
 except Exception as e:
  ok=False; S.init_errors.append(f"config: {e}"); logger.exception("AutoTDP: config initialization failed: %s", e)
 try:
  S.tdp=TDPController(); logger.info("AutoTDP: TDP ready backend=%s", S.tdp.backend)
 except Exception as e:
  ok=False; S.init_errors.append(f"tdp: {e}"); logger.exception("AutoTDP: TDP initialization failed: %s", e)
 try:
  S.fan=FanController(); logger.info("AutoTDP: fan ready available=%s", S.fan.is_available())
 except Exception as e:
  ok=False; S.init_errors.append(f"fan: {e}"); logger.exception("AutoTDP: fan initialization failed: %s", e)
 try:
  S.mangohud=MangoHudController(); logger.info("AutoTDP: MangoHud config=%s", S.mangohud.get_path())
  try: S.mangohud.set_display(bool(S.cfg.get_value("mangohud_display", False)))
  except Exception as e: logger.warning("MangoHud visibility setup failed: %s", e)
 except Exception as e:
  ok=False; S.init_errors.append(f"mangohud: {e}"); logger.exception("AutoTDP: MangoHud initialization failed: %s", e)
 try:
  # Версия 2.3.0: управление ядрами удалено. Если прошлая версия оставила ядра отключёнными,
  # возвращаем все CPU онлайн, чтобы система работала на полном числе ядер.
  restore_all_cpus()
 except Exception as e:
  logger.exception("AutoTDP: restoring CPUs failed: %s", e)
 S.epp=None
 if EPPController:
  try: S.epp=EPPController()
  except Exception as e: logger.info('EPP unavailable: %s', e)
 logger.info("AutoTDP: EPP stage complete")
 try:
  S.monitor=TDPMonitor(S.tdp,S.cfg,S.fan); logger.info("AutoTDP: monitor ready")
 except Exception as e:
  ok=False; S.init_errors.append(f"monitor: {e}"); logger.exception("AutoTDP: monitor initialization failed: %s", e)
 want,gui=_want_active()
 if want: _start_services()
 else: logger.info("AutoTDP: not starting services (plugin_enabled=%s, tdp_gui pid=%s)", _master_enabled(), gui)
 S.active=want; S.suspended_for=None if want else gui
 gui_lock.write_plugin_state(S.active,S.suspended_for)
 logger.info("AutoTDP: initialization complete ok=%s active=%s", ok, S.active)
 return ok

def _master_enabled():
 try: return bool(S.cfg.get_value('plugin_enabled',True)) if S.cfg else True
 except Exception: return True

def _want_active():
 """(должен ли плагин работать, PID окна tdp_gui.py или None)."""
 gui=gui_lock.holder()
 return _master_enabled() and gui is None, gui

def _start_services():
 """Восстанавливает кривую вентилятора и AutoTDP по сохранённому конфигу."""
 try:
  if S.cfg and S.fan and S.fan.is_available():
   fc=S.cfg.get_value('fan_control',{})
   mode=_fan_mode(fc)
   try:
    S.fan.set_curve(fc.get('curve',S.fan.get_current_curve()))
    if mode=='curve':
     S.fan.enable(); logger.info("AutoTDP: fan curve enabled")
    elif mode=='manual':
     S.fan.set_manual(_fan_pct(fc.get('manual_pct',50))); logger.info("AutoTDP: fan fixed at %s%%", fc.get('manual_pct',50))
   except Exception as e: logger.exception("Fan initialization failed: %s", e)
 except Exception as e:
  logger.exception("AutoTDP: fan restore failed: %s", e)
 try:
  if S.cfg and S.monitor and S.cfg.get_value('enabled',False) and S.tdp and S.tdp.available():
   S.monitor.start(S.cfg.get_value('min_tdp',15),S.cfg.get_value('max_tdp',80),S.cfg.get_value('target_fps',40),S.cfg.get_value('initial_tdp',35))
   logger.info("AutoTDP: restored running state")
 except Exception as e: logger.exception("Saved AutoTDP start failed: %s", e)

def _fan_mode(fc):
 """Режим вентилятора из конфига: firmware | curve | manual (старые конфиги — по enabled)."""
 mode=(fc or {}).get('mode')
 if mode in FanController.MODES: return mode
 return 'curve' if (fc or {}).get('enabled',True) else 'firmware'

def _fan_pct(v):
 try: return max(0.0,min(100.0,float(v)))
 except (TypeError,ValueError): return 50.0

def _stop_services():
 """Останавливает всё, что пишет в систему. Конфиг (enabled, fan_control) не меняется."""
 if S.monitor:
  try: S.monitor.stop(reset_to_initial=False)
  except Exception: logger.exception("AutoTDP: monitor stop failed")
 if S.fan:
  try: S.fan.disable()
  except Exception: logger.exception("AutoTDP: fan release failed")

async def _sync_active():
 """Приводит состояние к нужному: общий переключатель и окно tdp_gui.py."""
 async with S.state_lock:
  want,gui=_want_active()
  if want!=S.active:
   if want:
    await asyncio.to_thread(_start_services)
    logger.info("AutoTDP: resumed")
   else:
    await asyncio.to_thread(_stop_services)
    logger.info("AutoTDP: stopped (plugin_enabled=%s, tdp_gui pid=%s)", _master_enabled(), gui)
   S.active=want
  S.suspended_for=None if want else gui
  gui_lock.write_plugin_state(S.active,S.suspended_for)

async def _gui_watch():
 while True:
  try:
   if S.cfg is not None: await _sync_active()
  except asyncio.CancelledError:
   raise
  except Exception:
   logger.exception("AutoTDP: gui watch error")
  await asyncio.sleep(GUI_POLL_S)

async def _reinitialize(reason='watchdog'):
 logger.warning("AutoTDP: restarting plugin initialization: %s", reason)
 async with S.state_lock:
  try:
   await _stop_runtime()
  finally:
   await asyncio.sleep(0.5)
  return await _initialize()

async def _startup_watchdog():
 logger.info("AutoTDP: startup watchdog enabled (waiting timeout=%.0fs)", WATCHDOG_TIMEOUT_S)
 last_restart=0.0
 while True:
  await asyncio.sleep(2.0)
  try:
   monitor=S.monitor
   if not monitor or not S.active:
    continue
   stats=monitor.get_stats()
   waiting_for=float(stats.get('waiting_seconds') or 0.0)
   if stats.get('state') == TDPMonitor.STATE_WAITING and waiting_for > WATCHDOG_TIMEOUT_S:
    now=time.monotonic()
    if now-last_restart < WATCHDOG_COOLDOWN_S:
     continue
    last_restart=now
    logger.warning("AutoTDP: monitor stuck in waiting for %.1fs; performing full reinitialization", waiting_for)
    await _reinitialize(f"monitor waiting for {waiting_for:.1f}s")
  except asyncio.CancelledError:
   raise
  except Exception:
   logger.exception("AutoTDP: startup watchdog error")

def _watchdog_done(task):
 if task.cancelled(): return
 exc=task.exception()
 if exc: logger.error("AutoTDP: watchdog task ended with error: %r", exc)

class Plugin:
 async def _main(self):
  logger.info("AutoTDP: _main start")
  S.watchdog_task=asyncio.create_task(_startup_watchdog())
  S.watchdog_task.add_done_callback(_watchdog_done)
  ok=await _initialize()
  S.gui_task=asyncio.create_task(_gui_watch())
  S.gui_task.add_done_callback(_watchdog_done)
  return ok

 async def _unload(self):
  try:
   for task in (S.watchdog_task,S.gui_task):
    if task:
     task.cancel()
     try: await task
     except asyncio.CancelledError: pass
  except Exception: logger.exception("Unload failed")
  # Неактивный плагин (выключен или приостановлен окном tdp_gui.py) при выгрузке
  # ничего не пишет: иначе сброс TDP перебил бы лимит, выставленный окном.
  if S.active:
   if S.monitor:
    try: S.monitor.stop()
    except Exception: logger.exception("Unload: monitor stop failed")
   if S.fan:
    try: S.fan.disable()
    except Exception: logger.exception("Unload: fan release failed")
   S.active=False
  try: restore_all_cpus()
  except Exception: logger.exception("Restoring CPUs on unload failed")
  gui_lock.clear_plugin_state()

 # ---- конфигурация ----------------------------------------------------
 async def get_config(self):
  try:
   if S.cfg is None: raise RuntimeError("config storage is not initialized")
   return await asyncio.to_thread(S.cfg.get_config)
  except asyncio.CancelledError:
   raise
  except Exception as e:
   logger.exception("AutoTDP: get_config failed, returning defaults: %s", e)
   cfg=ConfigManager.get_default_config()
   cfg["_backend_error"]=str(e)
   return cfg

 @_safe(False, 'set_config_value')
 async def set_config_value(self,key,value):
  if S.cfg is None: return False
  return bool(await asyncio.to_thread(S.cfg.set_value,key,value))

 @_safe(False, 'set_language')
 async def set_language(self,language):
  """Сохраняет язык интерфейса (auto|en|ru) в config.json. auto — язык Steam. Неизвестный язык отклоняется."""
  if S.cfg is None: return False
  if language not in ('auto','en','ru'): return False
  return bool(await asyncio.to_thread(S.cfg.set_value,'language',language))

 @_safe(False, 'set_plugin_enabled')
 async def set_plugin_enabled(self,enabled):
  """Общий переключатель. Выключенный плагин не трогает TDP и вентилятор."""
  if S.cfg is None: return False
  await asyncio.to_thread(S.cfg.set_value,'plugin_enabled',bool(enabled))
  await _sync_active()
  return True

 @_safe(False, 'reset_config')
 async def reset_config(self):
  if S.cfg is None: return False
  return bool(await asyncio.to_thread(S.cfg.reset_to_defaults))

 @_safe(False, 'set_config')
 async def set_config(self,config):
  if S.cfg is None: return False
  ok,msg=S.cfg.validate_config(config)
  if not ok: return False
  return bool(await asyncio.to_thread(S.cfg.set_config,config))

 # ---- статистика ------------------------------------------------------
 @_safe(dict, 'get_stats')
 async def get_stats(self):
  def _stats():
   r={'tdp':S.tdp.stats() if S.tdp else {'backend':'none'},
      'fan':S.fan.get_stats() if S.fan else {'available':False},
      'epp_ok':S.epp is not None,'build':build_version(),'init_errors':list(S.init_errors),
      'plugin_enabled':_master_enabled(),'active':S.active,'gui_pid':S.suspended_for}
   if S.epp: r.update(S.epp.get_current_stats())
   r['monitor']=S.monitor.get_stats() if S.monitor else {'state':'stopped'}
   return r
  return await asyncio.to_thread(_stats)

 # ---- AutoTDP ---------------------------------------------------------
 @_safe(False, 'start_monitor')
 async def start_monitor(self,min_tdp=15,max_tdp=80,target_fps=40,enable_auto=True):
  if not S.active: return False
  if S.monitor is None or S.cfg is None: return False
  initial=await asyncio.to_thread(S.cfg.get_value,'initial_tdp',35)
  ok=await asyncio.to_thread(S.monitor.start,min_tdp,max_tdp,target_fps,initial)
  await asyncio.to_thread(S.cfg.set_value,'enabled',ok)
  return ok

 @_safe(False, 'stop_monitor')
 async def stop_monitor(self):
  try:
   ok=await asyncio.to_thread(S.monitor.stop,True) if S.monitor else True
  except Exception as e:
   logger.exception('stop_monitor: %s',e); ok=False
  if S.cfg: await asyncio.to_thread(S.cfg.set_value,'enabled',False)
  return ok

 @_safe(False, 'update_monitor_params')
 async def update_monitor_params(self,min_tdp=None,max_tdp=None,target_fps=None):
  ok=await asyncio.to_thread(S.monitor.set_parameters,min_tdp,max_tdp,target_fps) if S.monitor else False
  if S.cfg:
   if min_tdp is not None: await asyncio.to_thread(S.cfg.set_value,'min_tdp',float(min_tdp))
   if max_tdp is not None: await asyncio.to_thread(S.cfg.set_value,'max_tdp',float(max_tdp))
   if target_fps is not None: await asyncio.to_thread(S.cfg.set_value,'target_fps',int(target_fps))
  return ok

 @_safe(False, 'set_check_interval')
 async def set_check_interval(self,seconds):
  """Меняет период опроса на лету. Допустимо 0.5–5 с: те же границы, что у ползунка в интерфейсе."""
  v=max(0.5,min(MAX_INTERVAL_SEC,float(seconds)))
  if S.cfg:
   await asyncio.to_thread(S.cfg.set_value,'check_interval_sec',v)
  if S.monitor:
   # Контроллер подстраивает интервал подъёма и окно плато под новый период.
   await asyncio.to_thread(S.monitor.refresh_bounds)
  return True

 @_safe(False, 'set_tdp')
 async def set_tdp(self,value):
  if not S.active: return False
  v=float(value)
  ok=await asyncio.to_thread(S.tdp.set_tdp,v)
  if ok and S.cfg: await asyncio.to_thread(S.cfg.set_value,'last_tdp',v)
  return ok

 @_safe(dict, 'get_tdp_stats')
 async def get_tdp_stats(self):
  return await asyncio.to_thread(S.tdp.stats)

 @_safe(dict, 'get_fan_stats')
 async def get_fan_stats(self):
  return await asyncio.to_thread(S.fan.get_stats)

 @_safe(False, 'set_mangohud_display')
 async def set_mangohud_display(self,enabled):
  enabled=bool(enabled)
  ok=await asyncio.to_thread(S.mangohud.set_display,enabled)
  if ok and S.cfg: await asyncio.to_thread(S.cfg.set_value,"mangohud_display",enabled)
  return ok

 # ---- вентилятор ------------------------------------------------------
 @_safe(False, 'set_fan_speed')
 async def set_fan_speed(self,speed):
  if not S.active: return False
  return await asyncio.to_thread(S.fan.set_fan_speed,int(speed))

 @_safe(list, 'get_fan_curve')
 async def get_fan_curve(self):
  return await asyncio.to_thread(S.fan.get_current_curve)

 @_safe({'ok':False,'error':'internal error'}, 'set_fan_curve')
 async def set_fan_curve(self,curve):
  """Возвращает {ok, error}. При ошибке валидации кривой error содержит причину."""
  try:
   await asyncio.to_thread(S.fan.set_curve,curve)
  except FanControllerException as e:
   return {'ok':False,'error':str(e)}
  if S.cfg: await asyncio.to_thread(S.cfg.set_internal,'fan_control.curve',S.fan.get_current_curve())
  return {'ok':True,'error':''}

 @_safe({'ok':False,'error':'internal error'}, 'reset_fan_curve')
 async def reset_fan_curve(self):
  await asyncio.to_thread(S.fan.reset_curve)
  if S.cfg: await asyncio.to_thread(S.cfg.set_internal,'fan_control.curve',S.fan.get_current_curve())
  return {'ok':True,'error':''}

 @_safe({'ok':False,'error':'internal error'}, 'set_fan_mode')
 async def set_fan_mode(self,mode,pct=None):
  """Режим вентилятора: firmware | curve | manual (pct — фиксированная скорость, %).
  Сохраняется в fan_control.mode / manual_pct; enabled = режим не firmware."""
  if mode not in FanController.MODES: return {'ok':False,'error':f'unknown mode {mode}'}
  if not S.active: return {'ok':False,'error':'plugin is off or paused'}
  if S.fan is None or not S.fan.is_available(): return {'ok':False,'error':'fan not available'}
  if mode=='manual':
   value=_fan_pct(pct if pct is not None else (S.cfg.get_value('fan_control.manual_pct',50) if S.cfg else 50))
   ok=await asyncio.to_thread(S.fan.set_manual,value)
  elif mode=='curve':
   ok=await asyncio.to_thread(S.fan.enable)
  else:
   ok=await asyncio.to_thread(S.fan.disable)
  if S.cfg:
   await asyncio.to_thread(S.cfg.set_internal,'fan_control.mode',mode)
   await asyncio.to_thread(S.cfg.set_internal,'fan_control.enabled',mode!='firmware')
   if mode=='manual': await asyncio.to_thread(S.cfg.set_internal,'fan_control.manual_pct',round(value))
  return {'ok':bool(ok),'error':'' if ok else 'sysfs write failed'}

 @_safe(False, 'enable_fan_control')
 async def enable_fan_control(self):
  if not S.active: return False
  ok=await asyncio.to_thread(S.fan.enable)
  if S.cfg:
   await asyncio.to_thread(S.cfg.set_value,'fan_control.enabled',ok)
   if ok: await asyncio.to_thread(S.cfg.set_internal,'fan_control.mode','curve')
  return ok

 @_safe(False, 'disable_fan_control')
 async def disable_fan_control(self):
  ok=await asyncio.to_thread(S.fan.disable)
  if S.cfg:
   await asyncio.to_thread(S.cfg.set_value,'fan_control.enabled',False)
   await asyncio.to_thread(S.cfg.set_internal,'fan_control.mode','firmware')
  return ok

 # ---- профили ---------------------------------------------------------
 @_safe(dict, 'get_profiles')
 async def get_profiles(self):
  return S.cfg.get_all_profiles() if S.cfg else {}

 @_safe(False, 'load_profile')
 async def load_profile(self,name):
  p=S.cfg.get_profile(name)
  if not p: return False
  for k in ('min_tdp','max_tdp','target_fps'):
   if k in p: S.cfg.set_internal(k,p[k])
  S.cfg.set_internal('current_profile',name); return True

 @_safe(False, 'save_profile')
 async def save_profile(self,name,tdp_min,tdp_max,target_fps,description=''):
  return S.cfg.save_profile(name,{'min_tdp':tdp_min,'max_tdp':tdp_max,'target_fps':target_fps,'description':description})

 @_safe(False, 'delete_profile')
 async def delete_profile(self,name):
  return S.cfg.delete_profile(name)

 # ---- EPP / платформа -------------------------------------------------
 @_safe(False, 'set_epp')
 async def set_epp(self,value):
  if not S.epp: return False
  try: return S.epp.write_epp(int(value))
  except Exception: return False

 @_safe(-1, 'read_epp')
 async def read_epp(self):
  if not S.epp: return -1
  try: return S.epp.read_epp(0)
  except Exception: return -1

 @_safe(False, 'set_platform_profile')
 async def set_platform_profile(self,profile):
  if not S.epp: return False
  try: return S.epp.write_platform_profile(profile)
  except Exception: return False
