# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""
Данные библиотеки Steam (3.9.0): название игры и иконка для интерфейса.

Игру плагин определяет по процессу `SteamLaunch AppId=<id>` (game_stats.detect_game).
Здесь этот id превращается в название и картинку:

  * Steam-игра: `steamapps/appmanifest_<id>.acf` даёт имя; иконка лежит в
    `appcache/librarycache/<id>/` — это маленький файл (обычно hash.jpg, 0.5–5 КБ),
    а `header.jpg`, `library_600x900.jpg`, `library_hero*.jpg` и `logo.png` — крупные
    обложки. Старые сборки Steam клали иконку рядом: `<id>_icon.jpg`.
  * Ярлык (не Steam-игра): `userdata/<uid>/config/shortcuts.vdf` хранит имя и путь
    к иконке, а сам клиент кладёт картинки в `userdata/<uid>/config/grid/`.

Модуль только читает. Иконка отдаётся интерфейсу как data URL: страница Steam UI
не может сама открыть file://.
"""

import base64
import logging
import os
import re
import struct
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Обложки в папке игры, которые иконкой не являются.
COVER_NAMES = frozenset({
    'header.jpg', 'library_header.jpg', 'library_600x900.jpg',
    'library_hero.jpg', 'library_hero_blur.jpg', 'logo.png', 'logo.jpg',
})
ICON_SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp')
# Больше этой картинки в data URL не вкладываем: интерфейс опрашивает бэкенд часто.
MAX_ICON_BYTES = 1024 * 1024

_DEFAULT_HOME = '/home/deck'


def _home(home: Optional[Path] = None) -> Path:
    if home is not None:
        return Path(home)
    return Path(os.environ.get('DECKY_USER_HOME') or _DEFAULT_HOME)


def steam_roots(home: Optional[Path] = None) -> List[Path]:
    """Каталоги установки Steam пользователя (только существующие, без повторов)."""
    home = _home(home)
    seen, out = set(), []
    for p in (home / '.local/share/Steam', home / '.steam/steam', home / '.steam/root'):
        try:
            real = p.resolve()
        except OSError:
            continue
        if real in seen or not p.is_dir():
            continue
        seen.add(real)
        out.append(real)
    return out


def _userdata_dirs(root: Path) -> List[Path]:
    """Каталоги профилей Steam: userdata/<uid>."""
    try:
        entries = sorted((root / 'userdata').iterdir())
    except OSError:
        return []
    return [e for e in entries if e.is_dir() and e.name.isdigit()]


# ---------------------------------------------------------------- binary VDF

def _read_cstring(data: bytes, pos: int) -> Tuple[str, int]:
    end = data.index(b'\x00', pos)
    return data[pos:end].decode('utf-8', 'replace'), end + 1


def _parse_items(data: bytes, pos: int) -> Tuple[Dict[str, object], int]:
    """Дочерние элементы объекта: type byte, key\\0, value; 0x08 — конец объекта."""
    out: Dict[str, object] = {}
    while pos < len(data):
        typ = data[pos]
        if typ == 0x08:
            return out, pos + 1
        key, pos = _read_cstring(data, pos + 1)
        if typ == 0x00:
            value, pos = _parse_items(data, pos)
        elif typ == 0x01:
            value, pos = _read_cstring(data, pos)
        elif typ in (0x02, 0x04, 0x06):
            value = struct.unpack_from('<i', data, pos)[0]
            pos += 4
        elif typ == 0x03:
            value = struct.unpack_from('<f', data, pos)[0]
            pos += 4
        elif typ == 0x07:
            value = struct.unpack_from('<Q', data, pos)[0]
            pos += 8
        else:  # неизвестный тип: разобрать дальше нельзя
            raise ValueError(f'binary VDF: unknown type {typ:#04x}')
        out[key] = value
    raise ValueError('binary VDF: unexpected end of data')


def read_map(data: bytes, pos: int = 0) -> Tuple[Dict[str, object], int]:
    """Верхний объект бинарного KeyValues: {имя: содержимое}.

    shortcuts.vdf — это один объект `shortcuts`, внутри — записи по номеру
    (`0`, `1`, ...), у каждой поля appid/appname/icon/exe. Формат: 0x00 — объект,
    0x01 — строка, 0x02/0x06 — int32, 0x03 — float, 0x07 — uint64, 0x08 — конец.
    """
    if data[pos] != 0x00:
        raise ValueError('binary VDF: expected a map')
    name, pos = _read_cstring(data, pos + 1)
    children, pos = _parse_items(data, pos)
    return {name: children}, pos


def read_shortcuts(home: Optional[Path] = None) -> Dict[str, Dict[str, str]]:
    """Ярлыки не-Steam: {appid: {'name', 'icon', 'exe'}}.

    В shortcuts.vdf записи ключатся порядковым номером, а appid лежит внутри
    (int32, для ярлыков отрицательный) — в интерфейсе и в `SteamLaunch AppId=`
    используется он же как беззнаковое число.
    """
    out: Dict[str, Dict[str, str]] = {}
    for root in steam_roots(home):
        for ud in _userdata_dirs(root):
            path = ud / 'config' / 'shortcuts.vdf'
            try:
                data = path.read_bytes()
            except OSError:
                continue
            try:
                root_map, _ = read_map(data)
            except (ValueError, IndexError) as e:
                logger.debug('shortcuts.vdf unreadable (%s): %s', path, e)
                continue
            shortcuts = root_map.get('shortcuts')
            if not isinstance(shortcuts, dict):
                continue
            for entry in shortcuts.values():
                if not isinstance(entry, dict):
                    continue
                appid = entry.get('appid')
                if not isinstance(appid, int) or appid == 0:
                    continue
                out.setdefault(str(appid & 0xFFFFFFFF), {
                    'name': str(entry.get('appname') or entry.get('AppName') or ''),
                    'icon': str(entry.get('icon') or entry.get('Icon') or ''),
                    'exe': str(entry.get('exe') or entry.get('Exe') or ''),
                })
    return out


# ---------------------------------------------------------------- имя игры

def _appid(game: str) -> Optional[str]:
    """'steam:1091500' -> '1091500'; иначе None."""
    if not game or not game.startswith('steam:'):
        return None
    appid = game.split(':', 1)[1]
    return appid if appid.isdigit() else None


def game_name(game: str, home: Optional[Path] = None) -> Optional[str]:
    """Название игры: appmanifest основной библиотеки, затем ярлыки."""
    appid = _appid(game)
    if appid is None:
        return None
    for root in steam_roots(home):
        for lib in (root / 'steamapps', root / 'SteamApps'):
            try:
                text = (lib / f'appmanifest_{appid}.acf').read_text(errors='replace')
            except OSError:
                continue
            m = re.search(r'"name"\s+"([^"]+)"', text)
            if m:
                return m.group(1)
    name = read_shortcuts(home).get(appid, {}).get('name')
    return name or None


# ---------------------------------------------------------------- иконка

def _mime(data: bytes) -> Optional[str]:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def _smallest_image(folder: Path) -> Optional[Path]:
    """Наименьшая картинка папки игры, кроме известных обложек.

    Steam кладёт иконку в эту папку под хешированным именем, а обложки — под
    собственными именами, поэтому «самый маленький файл» и есть иконка.
    """
    best: Optional[Tuple[int, Path]] = None
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    for p in entries:
        if not p.is_file() or p.suffix.lower() not in ICON_SUFFIXES:
            continue
        if p.name.lower() in COVER_NAMES:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > MAX_ICON_BYTES:
            continue
        if best is None or size < best[0]:
            best = (size, p)
    return best[1] if best else None


def find_icon(game: str, home: Optional[Path] = None) -> Optional[Tuple[Path, str]]:
    """(путь, откуда взята) — лучшая иконка игры или None.

    Порядок: своя картинка ярлыка в grid/, иконка из shortcuts.vdf, кеш иконок
    Steam (<appid>_icon.jpg или хешированный файл в папке игры), в конце — logo.png.
    """
    appid = _appid(game)
    if appid is None:
        return None
    roots = steam_roots(home)
    shortcuts = read_shortcuts(home)
    shortcut_icon = shortcuts.get(appid, {}).get('icon')

    for root in roots:
        for ud in _userdata_dirs(root):
            for suffix in ICON_SUFFIXES:
                p = ud / 'config' / 'grid' / f'{appid}_icon{suffix}'
                if p.is_file():
                    return p, 'grid'
    if shortcut_icon:
        p = Path(shortcut_icon)
        if p.is_file() and p.suffix.lower() in ICON_SUFFIXES:
            return p, 'shortcut'

    for root in roots:
        cache = root / 'appcache' / 'librarycache'
        for suffix in ICON_SUFFIXES:
            p = cache / f'{appid}_icon{suffix}'
            if p.is_file():
                return p, 'cache'
        folder = cache / appid
        p = _smallest_image(folder)
        if p is not None:
            return p, 'cache'
        p = folder / 'logo.png'
        if p.is_file():
            return p, 'logo'
    return None


def icon_data_url(path: Path) -> Optional[str]:
    """data:image/...;base64,... или None, если файл не картинка или слишком велик."""
    try:
        if path.stat().st_size > MAX_ICON_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    mime = _mime(data)
    if mime is None:
        return None
    return f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')


_icon_cache: Dict[str, Tuple[Tuple[str, int, int], dict]] = {}


def icon_for_game(game: Optional[str], home: Optional[Path] = None) -> dict:
    """{'game', 'name', 'icon', 'source'} для интерфейса. Кешируется по файлу.

    Ключ называется `icon`, а не `data`: панель разворачивает ответы Decky функцией
    unwrap(), и поле `data` она принимает за конверт {data: …} — иконка терялась.
    """
    if not game:
        return {'game': None, 'name': None, 'icon': None, 'source': None}
    found = find_icon(game, home)
    if found is None:
        _icon_cache.pop(game, None)
        return {'game': game, 'name': game_name(game, home), 'icon': None, 'source': None}
    path, source = found
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(path), 0, 0)
    cached = _icon_cache.get(game)
    if cached and cached[0] == key:
        return cached[1]
    result = {'game': game, 'name': game_name(game, home), 'icon': icon_data_url(path),
              'source': source, 'path': str(path)}
    _icon_cache[game] = (key, result)
    return result
