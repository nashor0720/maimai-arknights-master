"""生成插件图标 assets/icon.png（512×512）。

风格对齐干员卡片：深紫底 + 细金环 + 白色粗体「糕手」。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "assets", "icon.png")
SIZE = 512

FONT_CANDIDATES = [
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),
    (r"C:\Windows\Fonts\simhei.ttf", 0),
    (r"C:\Windows\Fonts\NotoSansSC-VF.ttf", 0),
]


def load_font(size: int) -> ImageFont.FreeTypeFont:
    for path, index in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, size, index=index)
                try:
                    font.set_variation_by_axes([900])
                except Exception:
                    pass
                return font
            except Exception:
                continue
    return ImageFont.load_default()


def main() -> None:
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    base = Image.new("RGB", (SIZE, SIZE), (32, 26, 58))
    draw = ImageDraw.Draw(base)

    # 竖向渐变
    for y in range(SIZE):
        t = y / (SIZE - 1)
        r = int(74 + (32 - 74) * t)
        g = int(63 + (26 - 63) * t)
        b = int(114 + (58 - 114) * t)
        draw.line([(0, y), (SIZE, y)], fill=(r, g, b))

    # 背景细网格（画布是 RGB，4 元组 alpha 会被忽略，直接用预混后的浅色）
    grid_color = (96, 88, 138)
    for i in range(1, 8):
        x = SIZE * i / 8
        draw.line([(x, 0), (x, SIZE)], fill=grid_color, width=1)
        y = SIZE * i / 8
        draw.line([(0, y), (SIZE, y)], fill=grid_color, width=1)

    # 柔光
    glow = Image.new("RGB", (SIZE, SIZE), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([-60, -140, SIZE + 60, SIZE - 40], fill=(120, 96, 190))
    glow = glow.filter(ImageFilter.GaussianBlur(90))
    base = Image.blend(base, Image.blend(base, glow, 0.55), 0.5)
    draw = ImageDraw.Draw(base)

    # 金色细环
    ring = (214, 178, 92)
    draw.arc([28, 28, SIZE - 28, SIZE - 28], start=0, end=360, fill=ring, width=3)
    draw.arc([44, 44, SIZE - 44, SIZE - 44], start=0, end=360, fill=(126, 112, 166), width=1)

    # 中央斜置菱形装饰
    cx = cy = SIZE / 2
    draw.polygon(
        [(cx, cy - 176), (cx + 132, cy), (cx, cy + 176), (cx - 132, cy)],
        outline=(110, 100, 150),
    )

    # 主文字
    font = load_font(150)
    text = "糕手"
    box = draw.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    tx = (SIZE - tw) / 2 - box[0]
    ty = (SIZE - th) / 2 - box[1] - 26
    draw.text((tx + 4, ty + 6), text, font=font, fill=(28, 23, 50))
    draw.text((tx, ty), text, font=font, fill=(255, 255, 255))

    # 底部小字
    small = load_font(30)
    sub = "ARKNIGHTS MASTER"
    sb = draw.textbbox((0, 0), sub, font=small)
    draw.text(((SIZE - (sb[2] - sb[0])) / 2, SIZE - 82), sub, font=small, fill=ring)

    base.save(OUT, format="PNG", optimize=True)
    print(f"图标已生成：{OUT} {base.size}")


if __name__ == "__main__":
    main()
