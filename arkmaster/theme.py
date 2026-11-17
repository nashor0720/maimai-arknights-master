"""调色板与字体管理（可变字重 Noto Sans SC，带多级回退）。

设计目标：与 bilibili 泰拉旅社式干员卡一致的浅色紫白主题。
"""

from __future__ import annotations

import os
from typing import Dict, Tuple

from PIL import ImageFont

# ---------------------------------------------------------------- 配色
PAGE_BG = (246, 247, 250)
CARD_BG = (255, 255, 255)
CARD_BORDER = (233, 236, 241)
OUTER_BORDER = (226, 230, 236)

TEXT = (38, 43, 52)
TEXT_STRONG = (20, 24, 30)
TEXT_DIM = (109, 117, 129)
TEXT_FAINT = (150, 158, 169)
TITLE = (26, 31, 38)

BLUE = (58, 122, 214)          # 数值高亮
BLUE_SOFT = (92, 146, 222)
TEAL = (16, 158, 140)          # 备注行
TEAL_BG = (223, 243, 238)
TEAL_TX = (13, 148, 132)
GRAY_BG = (236, 239, 243)
GRAY_TX = (94, 103, 114)

DIVIDER = (234, 237, 242)
DIVIDER_STRONG = (222, 226, 233)

BANNER_BG = (28, 30, 36)
BANNER_TX = (255, 255, 255)

ACCENT = (108, 92, 231)        # 干员卡主题紫
ACCENT_SOFT = (240, 238, 253)

RARITY_COLORS = {
    6: (246, 158, 60),
    5: (250, 205, 90),
    4: (170, 130, 220),
    3: (100, 170, 220),
    2: (130, 190, 130),
    1: (160, 160, 160),
}

# ---------------------------------------------------------------- 字体


class FontLibrary:
    """按 (字号, 字重) 缓存字体对象，优先使用系统可变字体 Noto Sans SC。"""

    _VF_CANDIDATES = (
        r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
        r"C:\Windows\Fonts\NotoSansSC-Regular.otf",
    )
    _REGULAR_CANDIDATES = (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    )
    _BOLD_CANDIDATES = (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    )

    def __init__(self, extra_dirs: Tuple[str, ...] = ()):
        self._cache: Dict[Tuple[int, int], ImageFont.FreeTypeFont] = {}
        self._vf = None
        for d in extra_dirs:
            self._REGULAR_CANDIDATES = (os.path.join(d, "NotoSansSC-Regular.otf"),) + self._REGULAR_CANDIDATES
            self._BOLD_CANDIDATES = (os.path.join(d, "NotoSansSC-Bold.otf"),) + self._BOLD_CANDIDATES
        for p in self._VF_CANDIDATES:
            if os.path.exists(p):
                self._vf = p
                break

    @staticmethod
    def _first_existing(paths) -> str | None:
        for p in paths:
            if p and os.path.exists(p):
                return p
        return None

    def get(self, size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
        key = (size, weight)
        hit = self._cache.get(key)
        if hit is not None:
            return hit

        font = None
        if self._vf:
            try:
                font = ImageFont.truetype(self._vf, size)
                font.set_variation_by_axes([weight])
            except Exception:
                font = None

        if font is None:
            bold = weight >= 600
            path = self._first_existing(self._BOLD_CANDIDATES if bold else self._REGULAR_CANDIDATES)
            if path is None:
                font = ImageFont.load_default()
            else:
                font = ImageFont.truetype(path, size)

        self._cache[key] = font
        return font

    # 便捷别名 ------------------------------------------------------
    def title(self, size: int = 27) -> ImageFont.FreeTypeFont:
        return self.get(size, 700)

    def bold(self, size: int = 16) -> ImageFont.FreeTypeFont:
        return self.get(size, 600)

    def regular(self, size: int = 16) -> ImageFont.FreeTypeFont:
        return self.get(size, 400)

    def medium(self, size: int = 16) -> ImageFont.FreeTypeFont:
        return self.get(size, 500)


_LIB: FontLibrary | None = None


def fonts() -> FontLibrary:
    global _LIB
    if _LIB is None:
        _LIB = FontLibrary()
    return _LIB
