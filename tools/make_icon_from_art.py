"""把用户提供的立绘转成插件图标：白底抠成透明，缩到 512x512 PNG。

用法：python tools/make_icon_from_art.py <源图>
"""

import io
import os
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "assets", "icon.png")
SIZE = 512
SENTINEL = (255, 0, 255)


def cut_background(img: Image.Image) -> Image.Image:
    """从四角泛洪把白底抠成透明（只从边缘出发，避免抠掉角色身上的白色）。"""
    rgb = img.convert("RGB")
    work = rgb.copy()
    w, h = work.size
    seeds = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    for seed in seeds:
        ImageDraw.floodfill(work, seed, SENTINEL, thresh=42)
    arr = np.asarray(work)
    bg = np.all(arr == np.array(SENTINEL, dtype=np.uint8), axis=2)
    # 把背景往外扩 1px（即前景边缘收缩 1px），去掉泛洪残留的浅色描边。
    # 旧写法对 alpha 做 MaxFilter 后判断恒为真，实际是 no-op；这里改为膨胀背景遮罩。
    bg_img = Image.fromarray((bg * 255).astype(np.uint8))
    bg_expanded = np.asarray(bg_img.filter(ImageFilter.MaxFilter(3))) > 0
    alpha = np.where(bg_expanded, 0, 255).astype(np.uint8)
    out = rgb.convert("RGBA")
    out.putalpha(Image.fromarray(alpha))
    return out


def main(argv):
    src = argv[1] if len(argv) > 1 else None
    if not src or not os.path.exists(src):
        raise SystemExit("用法：python tools/make_icon_from_art.py <源图>")
    art = cut_background(Image.open(src))
    # 先按短边裁成正方形再缩放，避免拉伸变形
    side = min(art.size)
    left = (art.size[0] - side) // 2
    top = (art.size[1] - side) // 2
    art = art.crop((left, top, left + side, top + side))
    icon = art.resize((SIZE, SIZE), Image.LANCZOS)
    icon.save(OUT, optimize=True)
    print("saved", OUT, icon.size, f"{os.path.getsize(OUT) // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
