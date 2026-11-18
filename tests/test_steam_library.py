# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""Библиотека Steam: название игры, иконка, разбор shortcuts.vdf — на поддельном ~/.steam."""

import shutil
import struct
import tempfile
import unittest
from pathlib import Path

from backend import steam_library as sl

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 32
WEBP = b'RIFF' + struct.pack('<I', 20) + b'WEBP' + b'\x00' * 16


def shortcuts_vdf(entries):
    """Бинарный shortcuts.vdf: [(appid, name, icon), ...].

    appid можно задавать беззнаковым, как в `SteamLaunch AppId=`: в файле он хранится
    со знаком (int32), поэтому переводим к дополнению до двух.
    """
    out = bytearray(b'\x00shortcuts\x00')
    for index, (appid, name, icon) in enumerate(entries):
        value = appid & 0xFFFFFFFF
        if value >= 2 ** 31:
            value -= 2 ** 32
        out += b'\x00' + str(index).encode() + b'\x00'
        out += b'\x02appid\x00' + struct.pack('<i', value)
        out += b'\x01AppName\x00' + name.encode() + b'\x00'
        out += b'\x01icon\x00' + icon.encode() + b'\x00'
        out += b'\x08'
    out += b'\x08'
    return bytes(out)


class SteamHome:
    """Поддельная установка Steam в домашнем каталоге."""

    def __init__(self, home: Path):
        self.home = home
        self.root = home / '.local/share/Steam'
        self.cache = self.root / 'appcache' / 'librarycache'
        self.cache.mkdir(parents=True)
        self.steamapps = self.root / 'steamapps'
        self.steamapps.mkdir()
        self.uid = self.root / 'userdata' / '118266166' / 'config'
        self.grid = self.uid / 'grid'
        self.grid.mkdir(parents=True)

    def app(self, appid: str) -> Path:
        folder = self.cache / appid
        folder.mkdir()
        (folder / 'header.jpg').write_bytes(JPEG + b'header' * 100)
        return folder

    def acf(self, appid: str, name: str) -> None:
        (self.steamapps / f'appmanifest_{appid}.acf').write_text(
            '"AppState"\n{\n\t"appid"\t\t"%s"\n\t"name"\t\t"%s"\n}\n' % (appid, name))

    def shortcuts(self, entries) -> None:
        (self.uid / 'shortcuts.vdf').write_bytes(shortcuts_vdf(entries))


class SteamLibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='autotdp-steam-'))
        self.home = self.tmp / 'home'
        self.home.mkdir()
        self.steam = SteamHome(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- корни и имя ------------------------------------------------------
    def test_roots_prefer_local_share(self):
        roots = sl.steam_roots(self.home)
        self.assertEqual(roots, [self.steam.root.resolve()])
        self.assertEqual(sl.steam_roots(self.tmp / 'nowhere'), [])

    def test_name_from_appmanifest(self):
        self.steam.acf('1088710', 'Yakuza 3 Remastered')
        self.assertEqual(sl.game_name('steam:1088710', self.home), 'Yakuza 3 Remastered')

    def test_name_from_shortcuts(self):
        self.steam.shortcuts([(2278109183, 'Mozilla Firefox', '')])
        self.assertEqual(sl.game_name('steam:2278109183', self.home), 'Mozilla Firefox')

    def test_name_of_unknown_game_is_none(self):
        self.assertIsNone(sl.game_name('steam:1', self.home))
        self.assertIsNone(sl.game_name('default', self.home))
        self.assertIsNone(sl.game_name('steam:not-a-number', self.home))

    # --- shortcuts.vdf ----------------------------------------------------
    def test_shortcuts_are_keyed_by_unsigned_appid(self):
        self.steam.shortcuts([(2278109183, 'Firefox', '/tmp/icon.png'),
                              (3781036084, 'WiVRn server', '/tmp/dir')])
        shortcuts = sl.read_shortcuts(self.home)
        self.assertEqual(shortcuts['2278109183']['name'], 'Firefox')
        self.assertEqual(shortcuts['2278109183']['icon'], '/tmp/icon.png')
        self.assertEqual(shortcuts['3781036084']['name'], 'WiVRn server')

    def test_broken_shortcuts_file_is_ignored(self):
        (self.steam.uid / 'shortcuts.vdf').write_bytes(b'\x00shortcuts\x00\x00broken')
        self.assertEqual(sl.read_shortcuts(self.home), {})
        self.assertIsNone(sl.game_name('steam:1', self.home))

    def test_binary_vdf_reader(self):
        data = b'\x00root\x00\x00nested\x00\x01key\x00value\x00\x08\x02num\x00' + struct.pack('<i', 7) + b'\x08'
        parsed, _ = sl.read_map(data)
        self.assertEqual(parsed, {'root': {'nested': {'key': 'value'}, 'num': 7}})
        with self.assertRaises(ValueError):
            sl.read_map(b'\x01not-a-map\x00')

    # --- иконка -----------------------------------------------------------
    def test_icon_is_the_small_file_in_the_app_folder(self):
        folder = self.steam.app('1088710')
        (folder / 'library_600x900.jpg').write_bytes(JPEG + b'cover' * 200)
        (folder / 'deadbeef.jpg').write_bytes(JPEG + b'icon')
        path, source = sl.find_icon('steam:1088710', self.home)
        self.assertEqual(path.name, 'deadbeef.jpg')
        self.assertEqual(source, 'cache')

    def test_icon_falls_back_to_logo(self):
        folder = self.steam.app('5')
        (folder / 'logo.png').write_bytes(PNG)
        path, source = sl.find_icon('steam:5', self.home)
        self.assertEqual((path.name, source), ('logo.png', 'logo'))

    def test_grid_icon_wins(self):
        self.steam.app('1088710')
        grid_icon = self.steam.grid / '1088710_icon.png'
        grid_icon.write_bytes(PNG)
        path, source = sl.find_icon('steam:1088710', self.home)
        self.assertEqual((path, source), (grid_icon, 'grid'))

    def test_shortcut_icon_is_used_without_grid(self):
        custom = self.tmp / 'custom-icon.png'
        custom.write_bytes(PNG)
        self.steam.shortcuts([(3781036084, 'WiVRn server', str(custom))])
        path, source = sl.find_icon('steam:3781036084', self.home)
        self.assertEqual((path, source), (custom, 'shortcut'))

    def test_old_flat_icon_layout(self):
        (self.steam.cache / '42_icon.jpg').write_bytes(JPEG + b'icon')
        path, source = sl.find_icon('steam:42', self.home)
        self.assertEqual((path.name, source), ('42_icon.jpg', 'cache'))

    def test_icon_missing(self):
        self.assertIsNone(sl.find_icon('steam:1', self.home))
        self.assertIsNone(sl.find_icon('default', self.home))

    # --- data URL ---------------------------------------------------------
    def test_data_url_mime(self):
        for data, mime in ((PNG, 'image/png'), (JPEG, 'image/jpeg'), (WEBP, 'image/webp')):
            path = self.tmp / 'icon.bin'
            path.write_bytes(data)
            self.assertTrue(sl.icon_data_url(path).startswith(f'data:{mime};base64,'))

    def test_data_url_rejects_non_images_and_big_files(self):
        path = self.tmp / 'icon.bin'
        path.write_bytes(b'not an image at all')
        self.assertIsNone(sl.icon_data_url(path))
        path.write_bytes(PNG + b'\x00' * (sl.MAX_ICON_BYTES + 1))
        self.assertIsNone(sl.icon_data_url(path))

    def test_icon_for_game_is_cached_until_file_changes(self):
        folder = self.steam.app('7')
        icon = folder / 'hash.jpg'
        icon.write_bytes(JPEG + b'icon')
        first = sl.icon_for_game('steam:7', self.home)
        self.assertTrue(first['icon'].startswith('data:image/jpeg'))
        self.assertEqual(first['source'], 'cache')
        self.assertIs(sl.icon_for_game('steam:7', self.home), first, 'второй вызов берёт кеш')
        icon.write_bytes(JPEG + b'icon-changed')
        second = sl.icon_for_game('steam:7', self.home)
        self.assertIsNot(second, first)
        self.assertNotEqual(second['icon'], first['icon'])

    def test_icon_for_game_without_icon(self):
        result = sl.icon_for_game('steam:9', self.home)
        self.assertIsNone(result['icon'])
        self.assertIsNone(result['source'])


if __name__ == '__main__':
    unittest.main()
