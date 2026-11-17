# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""
AutoTDP backend package.

Imports are relative (`.config_manager`) so the package works regardless of
whether it is imported as `backend` (after main.py inserts the plugin dir
into sys.path) or under any other package name.
"""

from .config_manager import ConfigManager, ConfigException
from .fan_controller import FanController, FanControllerException
from .fps_reader import FPSReader
from .monitor import TDPMonitor, TDPMonitorException
from .tdp_controller import TDPController, TDPControllerException

__all__ = [
    "ConfigManager", "ConfigException",
    "FanController", "FanControllerException",
    "FPSReader",
    "TDPMonitor", "TDPMonitorException",
    "TDPController", "TDPControllerException",
]
