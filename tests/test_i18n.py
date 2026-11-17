# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""Словарь интерфейса: у английского и русского наборов должны совпадать ключи.

Словарь живёт в src/i18n.ts (TypeScript), поэтому проверяем его текстом: набор
ключей каждого блока и наличие ключей, которые строятся в коде по префиксу.
"""

import re
import unittest
from pathlib import Path

I18N = Path(__file__).resolve().parent.parent / 'src' / 'i18n.ts'
SRC = I18N.parent


def block(text: str, name: str) -> str:
    start = re.search(rf'\b{name}:\s*\{{', text)
    assert start, f'блок {name} не найден'
    depth, i = 1, start.end()
    while depth and i < len(text):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
        i += 1
    return text[start.end():i - 1]


def keys(text: str) -> set:
    return set(re.findall(r"'([A-Za-z0-9_.]+)':", text))


class I18nTest(unittest.TestCase):
    def setUp(self):
        self.text = I18N.read_text()
        self.en = keys(block(self.text, 'en'))
        self.ru = keys(block(self.text, 'ru'))

    def test_key_sets_are_equal(self):
        self.assertEqual(self.en - self.ru, set(), 'ключи только в en')
        self.assertEqual(self.ru - self.en, set(), 'ключи только в ru')

    def test_dynamic_keys_exist(self):
        needed = ([f'phase.{p}' for p in ('holding', 'raising', 'lowering', 'probing',
                                          'short', 'boost', 'waiting', 'off')]
                  + [f'search.state.{s}' for s in ('idle', 'probing', 'searching', 'done')]
                  + [f'fan.mode.desc.{m}' for m in ('firmware', 'curve', 'manual')])
        self.assertEqual([k for k in needed if k not in self.en], [])

    def test_keys_used_in_components_exist(self):
        used = set()
        for path in SRC.glob('*.tsx'):
            for match in re.findall(r"tr\('([a-z]+\.[A-Za-z0-9_.]+)'", path.read_text()):
                used.add(match)
        # Ключи, собранные конкатенацией, проверяются отдельным тестом выше.
        used = {k for k in used if not k.endswith('.')}
        self.assertEqual(sorted(used - self.en), [])


if __name__ == '__main__':
    unittest.main()
