"""调色板与字体管理（可变字重 Noto Sans SC，带多级回退）。

设计目标：与 bilibili 泰拉旅社式干员卡一致的浅色紫白主题。
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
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
        "/usr/share/fonts/google-noto-vf/NotoSansSC-VF.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-VF.ttf.ttc",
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

    _CACHE_MAX = 128

    def __init__(self, extra_dirs: Tuple[str, ...] = ()):
        self._cache: "OrderedDict[Tuple[int, int], ImageFont.FreeTypeFont]" = OrderedDict()
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._fallback_scanned = False
        self._fallback_cjk_path: str | None = None
        self._vf = None
        for d in extra_dirs:
            if not d or not os.path.isdir(d):
                continue
            self._VF_CANDIDATES = (os.path.join(d, "NotoSansSC-VF.ttf"),) + self._VF_CANDIDATES
            self._REGULAR_CANDIDATES = (os.path.join(d, "NotoSansSC-Regular.otf"),) + self._REGULAR_CANDIDATES
            self._BOLD_CANDIDATES = (os.path.join(d, "NotoSansSC-Bold.otf"),) + self._BOLD_CANDIDATES
        for p in self._VF_CANDIDATES:
            if os.path.exists(p):
                self._vf = p
                break

    # 最后兜底：扫描常见字体目录里任何名字像 CJK 字体的文件，避免落到
    # load_default()（它画不了中文，会抛 UnicodeEncodeError 或出豆腐块）。
    _CJK_HINTS = ("cjk", "noto", "simhei", "simsun", "msyh", "wqy", "sourcehan",
                  "sarasa", "lxgw", "arialuni", "deng", "kaiti", "fangsong")
    _FALLBACK_DIRS = (
        r"C:\Windows\Fonts",
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        os.path.expanduser("~/.fonts"),
        "/System/Library/Fonts",
        "/Library/Fonts",
    )

    @classmethod
    def _iter_fallback_cjk(cls):
        for directory in cls._FALLBACK_DIRS:
            if not directory or not os.path.isdir(directory):
                continue
            try:
                for root, _dirs, files in os.walk(directory):
                    for fn in files:
                        low = fn.lower()
                        if not low.endswith((".ttf", ".ttc", ".otf")):
                            continue
                        if any(hint in low for hint in cls._CJK_HINTS):
                            yield os.path.join(root, fn)
            except OSError:
                continue

    def _discover_fallback_cjk(self, size: int) -> ImageFont.FreeTypeFont | None:
        """在缓存锁外按需扫描并记住首个可用系统 CJK 字体路径，避免反复 os.walk 卡住渲染线程。"""
        with self._scan_lock:
            if self._fallback_scanned:
                if self._fallback_cjk_path:
                    try:
                        return ImageFont.truetype(self._fallback_cjk_path, size)
                    except OSError:
                        self._fallback_cjk_path = None
                return None
            seen: set[str] = set()
            for path in self._iter_fallback_cjk():
                if path in seen:
                    continue
                seen.add(path)
                try:
                    font = ImageFont.truetype(path, size)
                except OSError:
                    continue
                self._fallback_cjk_path = path
                self._fallback_scanned = True
                return font
            self._fallback_scanned = True
            return None

    def get(self, size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
        key = (size, weight)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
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
            candidates = self._BOLD_CANDIDATES if bold else self._REGULAR_CANDIDATES
            seen: set[str] = set()
            for path in candidates:
                if not path or path in seen or not os.path.exists(path):
                    continue
                seen.add(path)
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except OSError:
                    continue
            if font is None:
                font = self._discover_fallback_cjk(size)
            if font is None:
                # 实在找不到任何可用 CJK 字体：宁可抛明确异常让上层降级为纯文本，
                # 也不要返回画不了中文的默认字体（会抛 UnicodeEncodeError 或出豆腐块）。
                raise RuntimeError("找不到可渲染中文的字体，无法生成图片卡片")

        with self._lock:
            existing = self._cache.get(key)
            if existing is not None:
                self._cache.move_to_end(key)
                return existing
            self._cache[key] = font
            while len(self._cache) > self._CACHE_MAX:
                self._cache.popitem(last=False)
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
_LIB_LOCK = threading.Lock()


def fonts() -> FontLibrary:
    global _LIB
    if _LIB is None:
        with _LIB_LOCK:
            if _LIB is None:
                # 若插件目录自带字体（assets/fonts/），优先使用，避免依赖系统字体。
                bundled = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "assets", "fonts",
                )
                _LIB = FontLibrary(extra_dirs=(bundled,) if os.path.isdir(bundled) else ())
    return _LIB


def has_cjk_font() -> bool:
    """非抛错探针：启动自检当前环境是否存在可用的中文字体。"""
    try:
        fonts().regular(16)
        return True
    except Exception:
        return False
