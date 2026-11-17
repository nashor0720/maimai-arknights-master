"""生成「资深干员被金色高亮」的合成公招截图，作为回归测试夹具。

用法：python tools/make_recruit_fixture.py
产出：tools/_recruit_gold5.png（1595x1128）
"""

import os
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FONT_PATHS = [
    r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
]

W, H = 1595, 1128
BTN_W, BTN_H = 232, 70
ROW_Y = [570, 660]
COLS_X = [500, 740, 980]
OUT = os.path.join(ROOT, "tools", "_recruit_gold5.png")

LABELS = ["先锋干员", "资深干员", "支援", "群攻", "减速"]
GOLD_INDEX = 1


def load_font(size):
    for path in FONT_PATHS:
        if not os.path.exists(path):
            continue
        try:
            font = ImageFont.truetype(path, size)
        except OSError:
            continue
        try:
            font.set_variation_by_axes([700])
        except Exception:  # noqa: BLE001 - 非可变字体忽略
            pass
        return font
    raise SystemExit("找不到可用字体")


def button(draw, x, y, text, font, *, gold=False):
    draw.rounded_rectangle((x, y, x + BTN_W, y + BTN_H), radius=6, fill=(38, 38, 40))
    if gold:
        # 金色描边 + 网格纹理，贴近游戏里被选中标签的样子
        draw.rounded_rectangle((x + 2, y + 2, x + BTN_W - 2, y + BTN_H - 2),
                               radius=6, outline=(214, 176, 64), width=3)
        for gx in range(x + 8, x + BTN_W - 6, 7):
            for gy in range(y + 8, y + BTN_H - 6, 7):
                draw.point((gx, gy), fill=(120, 96, 28))
        color = (247, 208, 74)
    else:
        color = (238, 238, 242)
    tw = draw.textlength(text, font=font)
    draw.text((x + (BTN_W - tw) / 2, y + BTN_H / 2 - font.size * 0.66),
              text, font=font, fill=color)


def main():
    img = Image.new("RGB", (W, H), (222, 224, 228))
    draw = ImageDraw.Draw(img)
    font = load_font(34)
    for i, text in enumerate(LABELS):
        row, col = divmod(i, 3)
        button(draw, COLS_X[col], ROW_Y[row], text, font, gold=(i == GOLD_INDEX))
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    img.save(OUT)
    print("saved", OUT, img.size)
    return 0


if __name__ == "__main__":
    sys.exit(main())
