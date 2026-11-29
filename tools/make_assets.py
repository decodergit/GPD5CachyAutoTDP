#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 GPD5CachyAutoTDP Contributors
"""
Обложка и логотип плагина для каталогов (deckyloader.ru, официальный store).

Рисуются из assets/icon.svg, поэтому иконка в панели, в assets/icon.svg и на
обложке — один и тот же рисунок. Иконку растрирует rsvg-convert, текст и фон
рисует Pillow: SVG-текст с кириллицей зависит от шрифтов системы, а PNG нужен
детерминированный.

    python3 tools/make_assets.py

Результат:
    assets/logo.png    512x512   — квадратный логотип для карточки каталога
    assets/preview.png 1920x1080 — обложка: иконка, название, ключевые функции
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SVG = ROOT / 'assets' / 'icon.svg'
LOGO = ROOT / 'assets' / 'logo.png'
PREVIEW = ROOT / 'assets' / 'preview.png'

# Цвета панели плагина (src/Widgets.tsx)
ACCENT = (26, 159, 255)
ACCENT_SOFT = (26, 159, 255, 40)
TEXT = (220, 222, 223)
DIM = (139, 146, 154)
BG_TOP = (15, 19, 25)
BG_BOTTOM = (23, 29, 38)
ORANGE = (255, 179, 71)

FONT_DIRS = ('/usr/share/fonts/TTF', '/usr/share/fonts/truetype/dejavu')
FONT_FILES = {
    'regular': 'DejaVuSans.ttf',
    'bold': 'DejaVuSans-Bold.ttf',
}


def font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    for directory in FONT_DIRS:
        path = Path(directory) / FONT_FILES[kind]
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    raise SystemExit(f'нет шрифта {FONT_FILES[kind]} — поставьте пакет ttf-dejavu')


def render_icon(size: int, color: str) -> Image.Image:
    """Иконка из assets/icon.svg нужного цвета: currentColor в SVG не задать снаружи."""
    tool = shutil.which('rsvg-convert')
    if not tool:
        raise SystemExit('нужен rsvg-convert (пакет librsvg)')
    svg = SVG.read_text().replace('currentColor', color)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / 'icon.svg'
        out = Path(tmp) / 'icon.png'
        src.write_text(svg)
        subprocess.run([tool, '-w', str(size), '-h', str(size), '-o', str(out), str(src)],
                       check=True)
        return Image.open(out).convert('RGBA')


def gradient(size, top, bottom) -> Image.Image:
    img = Image.new('RGB', size, top)
    draw = ImageDraw.Draw(img)
    for y in range(size[1]):
        k = y / max(1, size[1] - 1)
        draw.line([(0, y), (size[0], y)],
                  fill=tuple(int(top[i] + (bottom[i] - top[i]) * k) for i in range(3)))
    return img


def rounded_icon(img: Image.Image, size: int, padding: int) -> Image.Image:
    """Логотип: тёмный скруглённый квадрат с иконкой акцентного цвета."""
    icon = render_icon(size - 2 * padding, '#1a9fff')
    canvas = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([(0, 0), (size - 1, size - 1)], radius=int(size * 0.18),
                           fill=BG_BOTTOM + (255,))
    draw.rounded_rectangle([(0, 0), (size - 1, size - 1)], radius=int(size * 0.18),
                           outline=ACCENT + (110,), width=max(2, size // 96))
    canvas.paste(icon, (padding, padding), icon)
    return canvas


def logo() -> None:
    rounded_icon(Image.new('RGBA', (1, 1)), 512, 96).save(LOGO)
    print(f'{LOGO.relative_to(ROOT)}: 512x512')


def preview() -> None:
    W, H = 1920, 1080
    img = gradient((W, H), BG_TOP, BG_BOTTOM).convert('RGBA')
    draw = ImageDraw.Draw(img, 'RGBA')

    # Мягкое свечение акцента слева сверху (размытое, без видимого края) и рамка.
    glow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([-700, -900, 1500, 1100], fill=ACCENT_SOFT)
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(180)))
    draw.rounded_rectangle([(48, 48), (W - 48, H - 48)], radius=28,
                           outline=(255, 255, 255, 28), width=2)

    icon = render_icon(300, '#1a9fff')
    img.paste(icon, (150, 150), icon)

    title = font('bold', 104)
    draw.text((510, 168), 'GPD5CachyAutoTDP', font=title, fill=TEXT)
    subtitle = font('regular', 46)
    draw.text((514, 300), 'TDP по целевому FPS и вентилятор GPD WIN 5',
              font=subtitle, fill=DIM)

    bullet_font = font('bold', 38)
    bullet_text = font('regular', 34)
    rows = [
        ('Держит заданный FPS минимальным TDP', 'поднимает и снижает мощность сам, без запаса сверху'),
        ('Свои настройки для каждой игры', 'цель, лимиты, стартовый TDP, буст по нагрузке'),
        ('Вентилятор: кривая, фиксированная скорость', 'защита от перегрева выше 90 °C'),
        ('Работает в Game Mode', 'русский и английский интерфейс, MangoHud и gamepad'),
    ]
    y = 452
    for head, tail in rows:
        draw.ellipse([(158, y + 15), (172, y + 29)], fill=ACCENT)
        draw.text((200, y), head, font=bullet_font, fill=TEXT)
        draw.text((200, y + 50), tail, font=bullet_text, fill=DIM)
        y += 104

    foot = font('regular', 32)
    draw.text((150, H - 112), 'GPD WIN 5 · Ryzen AI MAX+ 395 (Strix Halo) · CachyOS Handheld',
              font=foot, fill=DIM)
    right = 'Decky Loader · MIT'
    w = draw.textlength(right, font=foot)
    draw.text((W - 150 - w, H - 112), right, font=foot, fill=ORANGE)

    img.convert('RGB').save(PREVIEW, optimize=True)
    print(f'{PREVIEW.relative_to(ROOT)}: {W}x{H}')


def main() -> int:
    if not SVG.is_file():
        print(f'нет {SVG}', file=sys.stderr)
        return 1
    logo()
    preview()
    return 0


if __name__ == '__main__':
    sys.exit(main())
