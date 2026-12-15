"""干员卡渲染器：把 :class:`arkmaster.model.Operator` 画成罗德岛战术档案风格的信息卡。

通用版式（自动适配 1~6★、0~3 技能、0~2+ 模组）：

* 顶栏 Hero（全宽）：深炭黑底板 + 稀有度色带 + 精二立绘渐隐融合 + 职业/阵营/四维/特性
* 中部双栏：
  - 左栏：基础面板（满级白值 + 信赖 + 潜能）/ 精简天赋（去重模组词条）/ 后勤技能
  - 右栏：技能组（每技能单图标 + Lv.7~专三四格技力矩阵 + 专三详述 + 数值成长阶梯）
* 底部全宽：模组（双列并排） / 养成材料（左精英化 + 右技能专精按阶分行） / 页脚
"""

from __future__ import annotations

import inspect
import io
import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import net, theme as T
from .textutil import (
    clean_desc,
    draw_lines,
    ellipsize,
    highlight_numbers,
    split_note_lines,
    wrap_plain,
    wrap_runs,
)

_LOG = logging.getLogger(__name__)

# ------------------------------------------------------------------ 常量

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
COL_GAP = 16
LEFT_W = 432
_MAX_CANVAS_H = 12000
_MAX_SUBCARD_H = 10000
_MAX_INPUT_PIXELS = 32_000_000
_MAX_INPUT_DIM = 10_000


def _image_within_bounds(img: Optional[Image.Image]) -> bool:
    if img is None:
        return False
    w, h = img.size
    return w > 0 and h > 0 and w * h <= _MAX_INPUT_PIXELS and max(w, h) <= _MAX_INPUT_DIM


def _fetch_portrait_compat(assets: Assets, char_id: str, name: str, *, has_e2: bool) -> Optional[Image.Image]:
    """显式检查 assets.portrait 是否声明 has_e2 形参，避免用宽泛 except TypeError 吞掉内部类型错误。"""
    fn = assets.portrait
    supports_has_e2 = False
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        supports_has_e2 = "has_e2" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        supports_has_e2 = False
    if supports_has_e2:
        return fn(char_id, name, has_e2=has_e2)
    return fn(char_id, name)
RIGHT_W = INNER_W - LEFT_W - COL_GAP  # 588
CARD_GAP = 14
CARD_PAD = 20
CARD_RADIUS = 14

Color = Tuple[int, int, int]

PAGE_BG: Color = (238, 241, 246)
HERO_BG: Color = (22, 26, 34)
HERO_PANEL: Color = (32, 38, 49)
HERO_BORDER: Color = (52, 60, 74)
HERO_TEXT: Color = (244, 246, 250)
HERO_SUB: Color = (168, 178, 194)
HERO_DIM: Color = (118, 128, 145)

CARD_BG: Color = (255, 255, 255)
CARD_BORDER: Color = (224, 229, 238)
SUB_BG: Color = (246, 248, 252)
HI_ROW_BG: Color = (238, 244, 255)
POT_BG: Color = (242, 244, 249)

RARITY_ACCENT: Dict[int, Color] = {
    6: (245, 152, 48),   # 6★ 炽橙金
    5: (238, 186, 62),   # 5★ 琥珀金
    4: (162, 118, 222),  # 4★ 紫晶
    3: (86, 158, 224),   # 3★ 钴蓝
    2: (106, 182, 128),  # 2★ 翠绿
    1: (146, 154, 168),  # 1★ 钛灰
}

_NUM_TOKEN_RE = re.compile(r"[+\-]?\d+(?:\.\d+)?%?")


class Assets:
    """资源提供者：返回 PIL 图片或 None（此时渲染占位图形）。"""

    def portrait(self, char_id: str, name: str = "", has_e2: Optional[bool] = None) -> Optional[Image.Image]:
        return None

    def bust_e2(self, char_id: str, name: str = "") -> Optional[Image.Image]:
        return None

    def icon(self, kind: str, name: str) -> Optional[Image.Image]:
        return None


# ------------------------------------------------------------------ 图形原语


def _rarity_stars(op) -> int:
    raw = (op.rarity + 1) if op.rarity is not None else 6
    return max(1, min(6, int(raw)))


def _accent_for(op) -> Color:
    return RARITY_ACCENT.get(_rarity_stars(op), T.ACCENT)


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    """圆角裁切并保留原图原有的透明通道（避免透明角变黑边）。"""
    out = img.convert("RGBA")
    mask = _round_mask(out.size, radius)
    alpha = ImageChops.multiply(out.split()[3], mask)
    out.putalpha(alpha)
    return out


def _fit(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    w, h = img.size
    scale = min(box_w / max(1, w), box_h / max(1, h))
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)


def _fetch_module_icon(assets: Optional[Assets], mod_name: str, icon_id: str = "") -> Optional[Image.Image]:
    """优先按 PRTS 模板提供的 Torappu 图标 ID（uniequip_xxx）取模组图，缺省或未命中时回落中文名。"""
    if assets is None:
        return None
    clean_id = (icon_id or "").strip()
    if clean_id:
        ic = assets.icon("module_id", clean_id)
        if ic is not None:
            return ic
    if mod_name:
        return assets.icon("module", mod_name)
    return None


def _draw_module_thumb(
    base: Image.Image,
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    mod_name: str,
    assets: Assets,
    *,
    size: int = 52,
    radius: int = 10,
    icon_id: str = "",
) -> bool:
    """绘制模组实物图（透明底直接合成，无黑边），返回是否命中图片。"""
    ic = _fetch_module_icon(assets, mod_name, icon_id)
    if ic is None:
        return False
    fitted = _fit(ic.convert("RGBA"), size, size)
    ox = x + (size - fitted.width) // 2
    oy = y + (size - fitted.height) // 2
    base.alpha_composite(fitted, (ox, oy))
    return True


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    bg: Color,
    fg: Color,
    font,
    px: int = 10,
    h: int = 24,
    outline: Optional[Color] = None,
) -> float:
    tw = font.getlength(text)
    w = tw + px * 2
    draw.rounded_rectangle(
        (x, y, x + w, y + h),
        radius=h // 2,
        fill=bg,
        outline=outline,
        width=1 if outline else 0,
    )
    draw.text((x + w / 2, y + h / 2), text, font=font, fill=fg, anchor="mm")
    return w


def _draw_pill_right(
    draw: ImageDraw.ImageDraw,
    x_right: float,
    y: float,
    text: str,
    bg: Color,
    fg: Color,
    font,
    px: int = 10,
    h: int = 24,
) -> float:
    tw = font.getlength(text)
    w = tw + px * 2
    left = x_right - w
    draw.rounded_rectangle((left, y, x_right, y + h), radius=h // 2, fill=bg)
    draw.text((left + w / 2, y + h / 2), text, font=font, fill=fg, anchor="mm")
    return w


def _card_header(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    title: str,
    accent: Color,
    sub: str = "",
) -> int:
    """带左侧战术色条的小节标题，返回占用高度。"""
    ft = T.fonts().title(21)
    draw.rounded_rectangle((x, y + 3, x + 5, y + 23), radius=2, fill=accent)
    draw.text((x + 13, y), title, font=ft, fill=T.TITLE, anchor="la")
    if sub:
        fs = T.fonts().regular(12)
        tw = ft.getlength(title)
        draw.text((x + 13 + tw + 10, y + 8), sub, font=fs, fill=T.TEXT_FAINT, anchor="la")
    return 36


# ------------------------------------------------------------------ 数据精炼


_MOD_COND_RE = re.compile(r"(?:模组|[A-Za-z]{2,4}-[XYΔαβγ\d]+\s*\d*级)")


def _dedup_talents(talents: Sequence) -> List:
    """过滤模组升级条目（含 X/Y/Δ 模组及 ISW-α/SO-β 等特限模组词条），同一天赋组优先保留最高阶段基础效果。"""
    base_rows = [t for t in talents if not _MOD_COND_RE.search(t.condition or "")]
    if not base_rows:
        base_rows = list(talents)
    by_group: Dict[str, object] = {}
    order: List[str] = []
    for t in base_rows:
        key = t.group or t.name
        if key not in by_group:
            order.append(key)
        by_group[key] = t
    return [by_group[k] for k in order]


def _split_talents(talents: Sequence) -> Tuple[List, List]:
    """拆分为 (常规战斗天赋, 特勤/模式专属精通分支)。"""
    deduped = _dedup_talents(talents)
    core = [t for t in deduped if "精通" not in (t.group or "")]
    special = [t for t in deduped if "精通" in (t.group or "")]
    if not core and special:
        return special, []
    return core, special


def _skill_progression(sk) -> List[str]:
    """对比 Lv7 -> M1 -> M2 -> M3 描述中的数值变化，提取成长阶梯。"""
    keys = [k for k in ("7", "M1", "M2", "M3") if k in sk.levels and sk.levels[k].desc]
    if len(keys) < 2:
        return []
    seqs = [_NUM_TOKEN_RE.findall(sk.levels[k].desc) for k in keys]
    if len({len(s) for s in seqs}) != 1:
        return []
    diffs: List[str] = []
    for i in range(len(seqs[0])):
        col = [s[i] for s in seqs]
        if len(set(col)) > 1:
            diffs.append(" → ".join(col))
    return diffs[:4]


# ------------------------------------------------------------------ 1. Hero 顶栏


_FOCUS_CACHE: "OrderedDict[str, Tuple[float, float, float, float]]" = OrderedDict()
_FOCUS_MISS_CACHE: "OrderedDict[str, float]" = OrderedDict()
_FOCUS_MISS_TTL = 3600.0
_E2_FOCUS_MIN_SCORE = 0.48
_FOCUS_DISK_LOCK = threading.Lock()
_FOCUS_DISK_LOADED: Dict[str, "OrderedDict[str, Tuple[float, float, float, float]]"] = {}


def _load_focus_disk(cache_dir: str) -> "OrderedDict[str, Tuple[float, float, float, float]]":
    if cache_dir in _FOCUS_DISK_LOADED:
        return _FOCUS_DISK_LOADED[cache_dir]
    data: "OrderedDict[str, Tuple[float, float, float, float]]" = OrderedDict()
    path = os.path.join(cache_dir, "e2_focus_v2.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, list) and len(v) == 4:
                    try:
                        vals = tuple(float(x) for x in v)
                    except (TypeError, ValueError):
                        continue
                    if not all(math.isfinite(x) for x in vals):
                        continue
                    x0, y0, bw, bh = vals
                    if -0.25 <= x0 <= 1.25 and -0.25 <= y0 <= 1.25 and 0.01 <= bw <= 1.5 and 0.01 <= bh <= 1.5:
                        data[str(k)] = (x0, y0, bw, bh)
    except FileNotFoundError:
        pass
    except Exception as exc:
        _LOG.debug("读取 E2 对焦缓存失败（%s）：%s", path, exc)
    _FOCUS_DISK_LOADED[cache_dir] = data
    return data


def _save_focus_disk(cache_dir: str, key: str, val: Tuple[float, float, float, float]) -> None:
    try:
        with _FOCUS_DISK_LOCK:
            data = _load_focus_disk(cache_dir)
            data[key] = val
            data.move_to_end(key)
            while len(data) > 1024:
                data.popitem(last=False)
            os.makedirs(cache_dir, exist_ok=True)
            path = os.path.join(cache_dir, "e2_focus_v2.json")
            net.atomic_write_text(
                path,
                json.dumps({k: [round(x, 5) for x in v] for k, v in data.items()}, ensure_ascii=False),
            )
    except Exception as exc:
        _LOG.debug("写入 E2 对焦缓存失败：%s", exc)


def _locate_e2_focus_fft(
    splash: Image.Image,
    bust: Image.Image,
    *,
    cache_key: str = "",
) -> Tuple[Optional[Tuple[float, float, float, float]], bool]:
    """Alpha 掩码多尺度归一化互相关（ZNCC + FFT）定位官方半身像在精二立绘中的精确区域。

    返回 ``(bbox_or_none, numpy_available)``，调用方仅在 ``numpy_available=False`` 时走纯 Python 兜底。
    """
    try:
        import numpy as np  # type: ignore[import-not-found]
    except Exception:
        return None, False
    try:
        from scipy import fft as _fft  # type: ignore[import-not-found]
        _next_len = _fft.next_fast_len
    except Exception:
        _fft = np.fft
        _next_len = lambda n: 1 << max(1, (int(n) - 1)).bit_length()

    bw_orig, bh_orig = bust.size
    sw_orig, sh_orig = splash.size
    bu_crop = bust.crop((0, 0, bw_orig, max(16, int(bh_orig * 0.85)))).convert("RGBA")
    crop_aspect = bu_crop.height / float(bu_crop.width)

    def _run_zncc(
        I_rgb, I_a, I_sq, F_I, F_I2, F_Ia, H: int, W: int, PH: int, PW: int,
        tw: int, th: int,
    ) -> Tuple[float, int, int]:
        t_arr = np.asarray(bu_crop.resize((tw, th), Image.BILINEAR), dtype=np.float32)
        M = (t_arr[:, :, 3] > 200).astype(np.float32)
        N = float(M.sum())
        if N < 18.0:
            return (-1.0, 0, 0)
        T_rgb = t_arr[:, :, :3] * (1.0 / 255.0)
        T0 = np.empty_like(T_rgb)
        for c in range(3):
            mu = float((T_rgb[:, :, c] * M).sum()) / N
            T0[:, :, c] = (T_rgb[:, :, c] - mu) * M
        norm_T = float(np.sqrt(np.sum(T0 * T0)))
        if norm_T < 1e-4:
            return (-1.0, 0, 0)
        vy, vx = H - th + 1, W - tw + 1
        FM = np.conj(_fft.rfft2(M, s=(PH, PW)))
        num = np.zeros((vy, vx), dtype=np.float32)
        sIm = np.zeros((vy, vx), dtype=np.float32)
        for c in range(3):
            FTc = np.conj(_fft.rfft2(T0[:, :, c], s=(PH, PW)))
            num += _fft.irfft2(F_I[c] * FTc, s=(PH, PW))[:vy, :vx]
            sI = _fft.irfft2(F_I[c] * FM, s=(PH, PW))[:vy, :vx]
            sIm += sI * sI
        sI2 = _fft.irfft2(F_I2 * FM, s=(PH, PW))[:vy, :vx]
        var_I = np.maximum(1e-5, sI2 - sIm / N)
        zncc = num / (norm_T * np.sqrt(var_I))
        cov = _fft.irfft2(F_Ia * FM, s=(PH, PW))[:vy, :vx] / N
        zncc = np.where(cov >= 0.78, zncc, -1.0)
        idx = int(np.argmax(zncc))
        sc = float(zncc.flat[idx])
        yy, xx = divmod(idx, vx)
        return (sc, xx, yy)

    # 第一级：按长边 <= 160px 全图多尺度稠密搜索（避免极细长竖图导致 H 暴涨引发超大 2D FFT）
    scale1 = 160.0 / float(max(1, sw_orig, sh_orig))
    W = max(24, int(round(sw_orig * scale1)))
    H = max(24, int(round(sh_orig * scale1)))
    sp1_img = splash.resize((W, H), Image.BILINEAR)
    try:
        sp1_rgba = sp1_img.convert("RGBA")
        try:
            sp_arr = np.asarray(sp1_rgba, dtype=np.float32)
        finally:
            sp1_rgba.close()
    finally:
        sp1_img.close()
    I_rgb = sp_arr[:, :, :3] * (1.0 / 255.0)
    I_a = (sp_arr[:, :, 3] > 128).astype(np.float32)
    I_sq = np.sum(I_rgb * I_rgb, axis=2)

    scales: List[float] = []
    s = 0.048
    while s <= 0.44:
        scales.append(s)
        s *= 1.12

    max_tw = min(W - 1, int(round(W * max(scales))))
    max_th = min(H - 1, int(round(max_tw * crop_aspect)))
    PH = int(_next_len(H + max_th - 1))
    PW = int(_next_len(W + max_tw - 1))
    F_I = [_fft.rfft2(I_rgb[:, :, c], s=(PH, PW)) for c in range(3)]
    F_I2 = _fft.rfft2(I_sq, s=(PH, PW))
    F_Ia = _fft.rfft2(I_a, s=(PH, PW))

    best = (-1.0, 0.0, 0.0, 0.14)
    for bw_frac in scales:
        tw = max(7, int(round(W * bw_frac)))
        th = max(12, int(round(tw * crop_aspect)))
        if tw >= W - 1 or th >= H - 1:
            continue
        sc, xx, yy = _run_zncc(I_rgb, I_a, I_sq, F_I, F_I2, F_Ia, H, W, PH, PW, tw, th)
        if sc > best[0]:
            best = (sc, xx / float(W), yy / float(H), tw / float(W))

    # 第二级：按长边 <= 384px 局部窗口精修坐标与尺度（杜绝细长立绘 H2 膨胀数百 MB）
    sc_c, x0_f, y0_f, bwf_c = best
    if sc_c >= 0.35:
        scale2 = 384.0 / float(max(1, sw_orig, sh_orig))
        W2 = max(32, int(round(sw_orig * scale2)))
        H2 = max(32, int(round(sh_orig * scale2)))
        sp2_img = splash.resize((W2, H2), Image.BILINEAR)
        try:
            sp2_rgba = sp2_img.convert("RGBA")
            try:
                sp2_arr = np.asarray(sp2_rgba, dtype=np.float32)
            finally:
                sp2_rgba.close()
        finally:
            sp2_img.close()
        I2_rgb = sp2_arr[:, :, :3] * (1.0 / 255.0)
        I2_a = (sp2_arr[:, :, 3] > 128).astype(np.float32)
        best2 = best
        for mult in (0.93, 0.97, 1.0, 1.03, 1.07):
            bw_frac = max(0.044, min(0.48, bwf_c * mult))
            tw = max(10, int(round(W2 * bw_frac)))
            th = max(16, int(round(tw * crop_aspect)))
            if tw >= W2 or th >= H2:
                continue
            cx0, cy0 = int(round(x0_f * W2)), int(round(y0_f * H2))
            pad = 14
            rx0, ry0 = max(0, cx0 - pad), max(0, cy0 - pad)
            rx1, ry1 = min(W2, cx0 + tw + pad), min(H2, cy0 + th + pad)
            if rx1 - rx0 < tw or ry1 - ry0 < th:
                continue
            sub_rgb = I2_rgb[ry0:ry1, rx0:rx1]
            sub_a = I2_a[ry0:ry1, rx0:rx1]
            sub_sq = np.sum(sub_rgb * sub_rgb, axis=2)
            sH, sW = sub_a.shape
            pH = int(_next_len(sH + th - 1))
            pW = int(_next_len(sW + tw - 1))
            sFI = [_fft.rfft2(sub_rgb[:, :, c], s=(pH, pW)) for c in range(3)]
            sFI2 = _fft.rfft2(sub_sq, s=(pH, pW))
            sFIa = _fft.rfft2(sub_a, s=(pH, pW))
            sc, xx, yy = _run_zncc(sub_rgb, sub_a, sub_sq, sFI, sFI2, sFIa, sH, sW, pH, pW, tw, th)
            if sc > best2[0]:
                best2 = (sc, (rx0 + xx) / float(W2), (ry0 + yy) / float(H2), tw / float(W2))
        best = best2

    bu_crop.close()

    sc_final, x0_f, y0_f, bw_f = best
    if sc_final < _E2_FOCUS_MIN_SCORE:
        _LOG.debug(
            "E2 focus miss key=%s size=%dx%d score=%.3f (<%.2f)",
            cache_key or "-",
            sw_orig,
            sh_orig,
            sc_final,
            _E2_FOCUS_MIN_SCORE,
        )
        return None, True
    bh_f = bw_f * (bh_orig / float(bw_orig)) * (sw_orig / float(sh_orig))
    return (x0_f, y0_f, bw_f, bh_f), True


def _locate_e2_focus(
    splash: Image.Image,
    bust: Image.Image,
    cache_key: str = "",
    cache_dir: Optional[str] = None,
) -> Optional[Tuple[float, float, float, float]]:
    """利用官方精二半身像（180×360）在精二立绘大图中的匹配，定位官方半身像精确边界。

    返回 ``(x0_frac, y0_frac, bw_frac, bh_frac)``：
    优先使用 Alpha 掩码多尺度 ZNCC（约 70ms 含 scipy / 约 350ms 纯 numpy，
    极境/黑键/塔露拉等大背景图互相关 >0.93），命中结果持久化缓存至磁盘（0ms），
    未命中结果按尺寸指纹做 1 小时内存负缓存；缺 numpy 时回退纯 Python 采样匹配。
    """
    bw, bh = bust.size
    if bw < 32 or bh < 32 or splash.width < 64 or splash.height < 64:
        return None

    full_key = f"v2:{cache_key}:{splash.width}x{splash.height}" if cache_key else ""
    if full_key:
        with _FOCUS_DISK_LOCK:
            if full_key in _FOCUS_CACHE:
                _FOCUS_CACHE.move_to_end(full_key)
                return _FOCUS_CACHE[full_key]
            miss_ts = _FOCUS_MISS_CACHE.get(full_key)
            if miss_ts is not None:
                if (time.monotonic() - miss_ts) < _FOCUS_MISS_TTL:
                    _FOCUS_MISS_CACHE.move_to_end(full_key)
                    return None
                _FOCUS_MISS_CACHE.pop(full_key, None)
            if cache_dir:
                disk_data = _load_focus_disk(cache_dir)
                disk_hit = disk_data.get(full_key)
                if disk_hit is not None:
                    disk_data.move_to_end(full_key)
                    _FOCUS_CACHE[full_key] = disk_hit
                    _FOCUS_CACHE.move_to_end(full_key)
                    while len(_FOCUS_CACHE) > 512:
                        _FOCUS_CACHE.popitem(last=False)
                    return disk_hit

    result, np_available = _locate_e2_focus_fft(splash, bust, cache_key=cache_key)
    if result is None and not np_available:
        # 兜底：仅在无 numpy 环境时退回纯 Python Alpha 门控稀疏匹配，避免 ZNCC 未命中时白跑 O(百万) 循环
        b_rgba = bust.convert("RGBA")
        b_px = b_rgba.load()
        samples: List[Tuple[float, float, int, int, int]] = []
        for gy in range(7):
            v = 0.10 + gy * (0.56 / 6.0)
            py = int(bh * v)
            for gx in range(6):
                u = 0.22 + gx * (0.56 / 5.0)
                px = int(bw * u)
                r, g, b, a = b_px[px, py]
                if a > 230:
                    samples.append((u, v, r, g, b))
        if len(samples) >= 10:
            bust_aspect = bh / float(bw)
            scale_fb = 180.0 / float(max(1, splash.width, splash.height))
            cw = max(24, int(round(splash.width * scale_fb)))
            ch = max(24, int(round(splash.height * scale_fb)))
            c_raw = splash.resize((cw, ch), Image.BILINEAR).convert("RGBA").tobytes()
            n_s = len(samples)
            best_coarse = (999.0, 0.5, 0.35, 0.14)
            for bw_frac in (0.152, 0.19, 0.122, 0.24, 0.098, 0.30, 0.078, 0.38, 0.062):
                tw = cw * bw_frac
                th = tw * bust_aspect
                if tw >= cw - 2 or th >= ch - 2:
                    continue
                offsets = [(int(tw * u), int(th * v), r, g, b) for (u, v, r, g, b) in samples]
                max_x, max_y = int(cw - tw), int(ch - th)
                best_err = best_coarse[0] * 3.0 * n_s
                step = 2 if bw_frac < 0.14 else 3
                for y in range(0, max_y, step):
                    row_base = y * cw
                    for x in range(0, max_x, step):
                        err = 0
                        opaque = 0
                        for ox, oy, tr, tg, tb in offsets:
                            idx = ((row_base + oy * cw) + (x + ox)) * 4
                            if c_raw[idx + 3] > 128:
                                opaque += 1
                            err += abs(c_raw[idx] - tr) + abs(c_raw[idx + 1] - tg) + abs(c_raw[idx + 2] - tb)
                            if err >= best_err:
                                break
                        else:
                            if opaque >= n_s * 0.8:
                                best_err = err
                                best_coarse = (err / (3.0 * n_s), x / float(cw), y / float(ch), bw_frac)
            if best_coarse[0] < 45.0:
                _, x0_f, y0_f, bw_f = best_coarse
                bh_f = bw_f * bust_aspect * (splash.width / float(splash.height))
                result = (x0_f, y0_f, bw_f, bh_f)

    if result is not None and full_key:
        with _FOCUS_DISK_LOCK:
            _FOCUS_MISS_CACHE.pop(full_key, None)
            _FOCUS_CACHE[full_key] = result
            _FOCUS_CACHE.move_to_end(full_key)
            while len(_FOCUS_CACHE) > 512:
                _FOCUS_CACHE.popitem(last=False)
        if cache_dir:
            _save_focus_disk(cache_dir, full_key, result)
    elif result is None and full_key:
        with _FOCUS_DISK_LOCK:
            _FOCUS_MISS_CACHE[full_key] = time.monotonic()
            _FOCUS_MISS_CACHE.move_to_end(full_key)
            while len(_FOCUS_MISS_CACHE) > 512:
                _FOCUS_MISS_CACHE.popitem(last=False)
    return result


def _prepare_hero_portrait(
    portrait: Image.Image,
    op,
    art_w: int,
    h: int,
    *,
    assets: Optional[Assets] = None,
    compact: bool = False,
) -> Image.Image:
    """裁切并渐隐 Hero 右侧立绘。

    - 有精二立绘（4★~6★）：通过官方精二半身像在精二立绘中的精确区域 ``(x0, y0, bw, bh)``，
      按官方半身像的取景角度与头肩比例将角色稳定锚定在右侧黄金视觉区（保头顶/双角/耳朵不裁切），
      同时完整呈现周围精二背景气势；
    - 无精二立绘（1★~3★ 等）：原图为紧贴头顶裁切的角色全身立绘/小车图，镜头上移留出头顶呼吸空间，
      避免切掉头顶、兔耳或帽檐。
    """
    if not _image_within_bounds(portrait):
        return Image.new("RGBA", (art_w, h), (0, 0, 0, 0))
    sw, sh = portrait.size
    has_e2 = "e2" in (getattr(op, "elite", None) or {})

    def _crop_then_resize_rgba(cx: int, cy: int, nw: int, nh: int) -> Image.Image:
        """先按原图坐标裁剪视窗区域，再转 RGBA 并缩放到 (art_w, h)，消除整图放大 OOM 尖峰。"""
        sx0 = max(0, int(math.floor(cx * sw / float(nw))))
        sy0 = max(0, int(math.floor(cy * sh / float(nh))))
        sx1 = min(sw, max(sx0 + 1, int(math.ceil((cx + art_w) * sw / float(nw)))))
        sy1 = min(sh, max(sy0 + 1, int(math.ceil((cy + h) * sh / float(nh)))))
        roi = portrait.crop((sx0, sy0, sx1, sy1)).convert("RGBA")
        return roi.resize((art_w, h), Image.LANCZOS)

    if has_e2:
        # 限制极端细长图导致的无界缩放放大
        base_scale = min(4.0, max(art_w / max(1, sw), (h * (1.35 if compact else 1.12)) / max(1, sh)))
        bust = assets.bust_e2(op.char_id, op.name) if (assets is not None and hasattr(assets, "bust_e2")) else None
        cache_dir = getattr(assets, "cache_dir", None) if assets is not None else None
        focus = (
            _locate_e2_focus(portrait, bust, cache_key=op.char_id or op.name, cache_dir=cache_dir)
            if (bust is not None and _image_within_bounds(bust))
            else None
        )
        if focus is not None:
            x0, y0, bw_frac, bh_frac = focus
            # 让官方半身像在 Hero 右栏占据 ~75% 高度（大卡约 128×256，紧凑卡约 88×176），
            # 既保证极境/黑键/塔露拉等大背景干员清晰突出，又保留周围背景气场，上限 1.65x 防止过度放大发虚
            target_bust_w = 88.0 if compact else 128.0
            want_scale = target_bust_w / max(1.0, sw * bw_frac)
            scale = min(1.65, max(base_scale, want_scale))
            nw = max(art_w, int(round(sw * scale)))
            nh = max(h, int(round(sh * scale)))

            bust_cx = nw * (x0 + bw_frac * 0.5)
            bust_top = nh * y0
            bust_h_px = nh * bh_frac

            target_cx = art_w * 0.58
            target_top = (
                max(4.0, min(16.0, (h - bust_h_px) * 0.18))
                if compact
                else max(6.0, min(28.0, (h - bust_h_px) * 0.24))
            )
            cx = min(nw - art_w, max(0, int(round(bust_cx - target_cx))))
            cy = min(nh - h, max(0, int(round(bust_top - target_top))))
            layer = _crop_then_resize_rgba(cx, cy, nw, nh)
        else:
            nw, nh = max(art_w, int(sw * base_scale)), max(h, int(sh * base_scale))
            cx = max(0, (nw - art_w) // 2)
            cy = max(0, int((nh - h) * (0.14 if compact else 0.18)))
            layer = _crop_then_resize_rgba(cx, cy, nw, nh)
    else:
        top_pad = 10 if compact else 14
        layer = Image.new("RGBA", (art_w, h), (0, 0, 0, 0))
        if sh >= sw * 1.15:
            # 人形站姿全身立绘：按上半身比例裁剪可见区域后再转 RGBA 并缩放
            target_h = int((h - top_pad) * (1.85 if compact else 1.65))
            scale = min(4.0, target_h / max(1, sh), (art_w - 24) / max(1, sw))
            nw, nh = max(1, int(sw * scale)), max(1, int(sh * scale))
            ox = min(art_w - nw, max(0, (art_w - nw) // 2 + 18))
            vis_h = min(nh, h - top_pad)
            sy1 = min(sh, max(1, int(math.ceil(vis_h * sh / float(max(1, nh))))))
            piece = portrait.crop((0, 0, sw, sy1)).resize((nw, vis_h), Image.LANCZOS).convert("RGBA")
            layer.alpha_composite(piece, (ox, top_pad))
        else:
            # 近方形立绘（如 1★ 支援机械小车）：先缩放后转 RGBA
            scale = min(4.0, (art_w - 36) / max(1, sw), (h - top_pad - 10) / max(1, sh))
            nw, nh = max(1, int(sw * scale)), max(1, int(sh * scale))
            resized = portrait.resize((nw, nh), Image.LANCZOS).convert("RGBA")
            ox = min(art_w - nw, max(0, (art_w - nw) // 2 + 14))
            oy = max(top_pad, (h - nh) // 2)
            layer.alpha_composite(resized, (ox, oy))

    alpha = layer.split()[3]
    fade = Image.new("L", (art_w, h), 255)
    fd = ImageDraw.Draw(fade)
    fade_w = 140 if compact else 150
    for x in range(fade_w):
        v = int(255 * (x / float(fade_w)) ** 1.5)
        fd.line((x, 0, x, h), fill=v)
    if not compact:
        fade_b = Image.new("L", (art_w, h), 255)
        fdb = ImageDraw.Draw(fade_b)
        for yy in range(h - 28, h):
            v = int(255 * (1.0 - (yy - (h - 28)) / 27.0))
            fdb.line((0, yy, art_w, yy), fill=min(255, max(0, v)))
        fade = ImageChops.multiply(fade, fade_b)
    layer.putalpha(ImageChops.multiply(alpha, fade))
    return layer


def _render_hero(op, assets: Assets) -> Image.Image:
    h = 336
    accent = _accent_for(op)
    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)

    # 顶部稀有度高亮细带
    d.rectangle((0, 0, INNER_W, 4), fill=accent + (255,))

    # 左侧战术斜线底纹 & 英文代号水印（独立 RGBA 层正确 alpha 混合）
    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    for offset in range(-h, 580, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 10), width=1)
    if op.name_en:
        fwm = T.fonts().title(96)
        dd.text((20, 12), op.name_en.upper(), font=fwm, fill=(255, 255, 255, 16), anchor="la")
    hero.alpha_composite(deco, (0, 0))

    # 右侧立绘（半身展示 + 左/底渐隐融合；自动适配有无精二立绘）
    art_w = 500
    has_e2 = "e2" in (getattr(op, "elite", None) or {})
    portrait = _fetch_portrait_compat(assets, op.char_id, op.name, has_e2=has_e2)
    if portrait is not None:
        cropped = _prepare_hero_portrait(portrait, op, art_w, h, assets=assets, compact=False)
        hero.alpha_composite(cropped, (INNER_W - art_w, 0))
    else:
        placeholder = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
        ImageDraw.Draw(placeholder).text(
            (INNER_W - 220, h // 2), op.name, font=T.fonts().title(64), fill=(255, 255, 255, 24), anchor="mm"
        )
        hero.alpha_composite(placeholder, (0, 0))

    # 左侧信息
    lx = 30
    y = 24
    stars_str = "★" * _rarity_stars(op)
    f_star = T.fonts().bold(18)
    d.text((lx, y), stars_str, font=f_star, fill=accent, anchor="la")
    sx = lx + f_star.getlength(stars_str) + 12
    f_pill = T.fonts().medium(12)
    for badge in [op.profession, op.branch, op.position]:
        if badge:
            bw = _draw_pill(d, sx, y - 1, badge, HERO_PANEL, HERO_TEXT, f_pill, px=10, h=22, outline=HERO_BORDER)
            sx += bw + 6
    y += 30

    # 中文名 + 英文代号
    f_name = T.fonts().title(46)
    name_disp = ellipsize(op.name, f_name, 380)
    d.text((lx, y), name_disp, font=f_name, fill=HERO_TEXT, anchor="la")
    if op.name_en:
        f_en = T.fonts().bold(15)
        nw = f_name.getlength(name_disp)
        if nw < 420:
            d.text(
                (lx + nw + 14, y + 26),
                ellipsize(op.name_en.upper(), f_en, 540 - nw - 14),
                font=f_en,
                fill=accent,
                anchor="la",
            )
    y += 62

    # 阵营 / 画师 / CV / 标签
    meta_parts = [x for x in (op.nation, op.org, op.team) if x]
    f_meta = T.fonts().regular(13)
    meta_line = " · ".join(meta_parts) if meta_parts else ""
    if op.painter:
        meta_line = (meta_line + "   " if meta_line else "") + f"画师：{op.painter}"
    if op.cv_cn:
        meta_line += f"   CV：{op.cv_cn}"
    if meta_line:
        d.text((lx, y), ellipsize(meta_line, f_meta, 550), font=f_meta, fill=HERO_SUB, anchor="la")
        y += 24

    tag_parts = list(op.tags or [])
    if tag_parts:
        tx = lx
        for tg in tag_parts[:5]:
            bw = _draw_pill(d, tx, y, tg, (40, 48, 62), (198, 212, 232), T.fonts().regular(11), px=8, h=20)
            tx += bw + 6
        y += 28

    # 核心四维速览条
    stats4 = [
        ("再部署", op.redeploy or "—"),
        ("部署费用", op.cost or "—"),
        ("阻挡数", op.block or "—"),
        ("攻击间隔", op.atk_interval or "—"),
    ]
    bar_w = 540
    bar_h = 56
    d.rounded_rectangle((lx, y, lx + bar_w, y + bar_h), radius=10, fill=HERO_PANEL, outline=HERO_BORDER, width=1)
    cell_w = bar_w / 4.0
    f_kl = T.fonts().regular(11)
    f_kv = T.fonts().bold(16)
    for i, (k, v) in enumerate(stats4):
        cx = lx + i * cell_w
        if i > 0:
            d.line((cx, y + 10, cx, y + bar_h - 10), fill=HERO_BORDER, width=1)
        d.text((cx + cell_w / 2, y + 14), k, font=f_kl, fill=HERO_DIM, anchor="mm")
        d.text((cx + cell_w / 2, y + 38), ellipsize(v, f_kv, cell_w - 12), font=f_kv, fill=HERO_TEXT, anchor="mm")
    y += bar_h + 12

    # 特性（超过 2 行时在第二行末尾加省略号，避免静默截断）
    if op.trait:
        f_tr = T.fonts().regular(13)
        runs = [("特性  ", accent)] + highlight_numbers(op.trait, HERO_SUB, (130, 188, 255))
        lines = wrap_runs(runs, f_tr, bar_w)
        if len(lines) > 2:
            second_txt = "".join(t for t, _ in lines[1])
            clipped = ellipsize(second_txt + "…", f_tr, bar_w)
            lines = [lines[0], highlight_numbers(clipped, HERO_SUB, (130, 188, 255))]
        draw_lines(d, lx, y, lines[:2], f_tr, 20)

    return _roundify(hero, CARD_RADIUS)


# ------------------------------------------------------------------ 2. 左栏卡片


def _render_stat_card(op, width: int, *, extra_h: int = 0) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    elite_keys = [k for k in ("e0", "e1", "e2") if op.elite.get(k)]
    top_key = elite_keys[-1] if elite_keys else ""
    has_trust = any(op.trust.values())
    pot_rows = (len(op.potentials) + 1) // 2 if op.potentials else 0
    extra = max(0, int(extra_h))
    if pot_rows:
        row_step = min(40, 34 + (extra // max(2, len(elite_keys) + 2) if extra > 0 else 0))
        trust_step = 32
        used_rows = len(elite_keys) * (row_step - 34)
        # 保证留给分隔线的余量 rem = 18 + (extra - used_rows - head_extra) 恒 >= 18
        head_extra = 4 if (extra - used_rows) >= 12 else 0
    else:
        rows_cnt = len(elite_keys) + (1 if has_trust else 0)
        row_step = min(50, 34 + (extra // max(1, rows_cnt + 1) if extra > 0 else 0))
        trust_step = 32 + max(0, row_step - 34)
        used_rows = len(elite_keys) * (row_step - 34) + ((trust_step - 32) if has_trust else 0)
        rem = max(0, extra - used_rows)
        # 剩余高度在表头上方与卡片底部均分，保持上下留白对称且总高精确等于 base_h + extra
        head_extra = rem // 2
    base_h = (
        CARD_PAD
        + 36
        + 24
        + len(elite_keys) * 34
        + (32 if has_trust else 0)
        + (18 + pot_rows * 30 if pot_rows else 0)
        + CARD_PAD
    )
    # 无论有无潜能区，都严格吸收全部 extra_h，确保 Bento 双栏底边像素级齐平
    total_h = min(_MAX_SUBCARD_H, max(60, base_h + extra))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "基础面板", accent, "满级白值与潜能")

    label_w = 88
    col_w = (inner - label_w) / 4.0
    fh = T.fonts().medium(12)
    fl = T.fonts().medium(13)
    fn = T.fonts().bold(15)

    for i, head in enumerate(("生命", "攻击", "防御", "法抗")):
        cx = CARD_PAD + label_w + col_w * i + col_w / 2
        d.text((cx, y + 8), head, font=fh, fill=T.TEXT_FAINT, anchor="mm")
    y += 24 + head_extra

    row_y_off = max(0, (row_step - 34) // 2) if not pot_rows else 0
    for key, label in (("e0", "精英0满级"), ("e1", "精英1满级"), ("e2", "精英2满级")):
        blk = op.elite.get(key)
        if blk is None:
            continue
        is_top = key == top_key
        ry = y + row_y_off
        if is_top:
            d.rounded_rectangle((CARD_PAD - 6, ry - 2, width - CARD_PAD + 6, ry + 30), radius=8, fill=HI_ROW_BG)
        d.text(
            (CARD_PAD + 2, ry + 14),
            label,
            font=T.fonts().bold(13) if is_top else fl,
            fill=T.TEXT_STRONG if is_top else T.TEXT_DIM,
            anchor="lm",
        )
        for i, val in enumerate((blk.hp, blk.atk, blk.defense, blk.res)):
            cx = CARD_PAD + label_w + col_w * i + col_w / 2
            d.text(
                (cx, ry + 14),
                str(val),
                font=T.fonts().bold(16) if is_top else fn,
                fill=T.TEXT_STRONG if is_top else T.TEXT,
                anchor="mm",
            )
        y += row_step

    if has_trust:
        ty = y + (max(0, (trust_step - 32) // 2) if not pot_rows else 0)
        d.text((CARD_PAD + 2, ty + 13), "信赖加成", font=fl, fill=T.BLUE, anchor="lm")
        for i, val in enumerate((op.trust.get("hp", 0), op.trust.get("atk", 0), op.trust.get("def", 0), 0)):
            cx = CARD_PAD + label_w + col_w * i + col_w / 2
            txt = f"+{val}" if val else "—"
            d.text((cx, ty + 13), txt, font=fn, fill=T.BLUE if val else T.TEXT_FAINT, anchor="mm")
        y += trust_step

    if op.potentials:
        rem = max(0, total_h - CARD_PAD - (pot_rows * 30) - y)
        if rem >= 18:
            div_pad = max(6, min(rem // 2, rem - 12))
        else:
            div_pad = rem // 2
        after_pad = rem - div_pad
        y += div_pad
        d.line((CARD_PAD, y, width - CARD_PAD, y), fill=T.DIVIDER, width=1)
        y += after_pad
        fp = T.fonts().regular(12)
        fb = T.fonts().bold(11)
        col2 = (inner - 8) // 2
        for i, p in enumerate(op.potentials):
            r, c = divmod(i, 2)
            px = CARD_PAD + c * (col2 + 8)
            py = y + r * 30
            d.rounded_rectangle((px, py, px + col2, py + 24), radius=6, fill=POT_BG)
            d.rounded_rectangle((px + 4, py + 4, px + 34, py + 20), radius=4, fill=accent)
            d.text((px + 19, py + 12), f"潜{i + 2}", font=fb, fill=(255, 255, 255), anchor="mm")
            d.text((px + 40, py + 12), ellipsize(p, fp, col2 - 46), font=fp, fill=T.TEXT, anchor="lm")
        y += pot_rows * 30

    return img


def _render_talent_card(op, width: int, *, talents: Optional[Sequence] = None, extra_h: int = 0) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    rows = list(talents) if talents is not None else _split_talents(op.talents)[0]
    has_mods = any(
        m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
        for m in (op.modules or [])
    )
    fn = T.fonts().bold(15)
    fc = T.fonts().regular(11)
    fd = T.fonts().regular(13)
    lh = 21

    blocks = []
    base_h = CARD_PAD + 36
    for t in rows:
        runs = highlight_numbers(clean_desc(t.desc).replace("\n", " "), T.TEXT, T.BLUE)
        lines = wrap_runs(runs, fd, inner - 20)
        bh = 30 + len(lines) * lh + 10
        blocks.append([t, lines, bh])
        base_h += bh + 10
    if not blocks:
        base_h += 30
    base_h += CARD_PAD - 6

    add_total = max(0, extra_h)
    if blocks and add_total > 0:
        q, r = divmod(add_total, len(blocks))
        for idx, blk in enumerate(blocks):
            blk[2] += q + (1 if idx < r else 0)
    total_h = min(_MAX_SUBCARD_H, max(60, base_h + add_total))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
    y = CARD_PAD
    sub = "满级基础效果（模组强化见下方）" if has_mods else "满级基础效果"
    y += _card_header(d, CARD_PAD, y, "天赋", accent, sub if blocks else "")

    if not blocks:
        d.text((CARD_PAD, y), "暂无天赋数据", font=fd, fill=T.TEXT_FAINT, anchor="la")
        return img

    for t, lines, bh in blocks:
        d.rounded_rectangle((CARD_PAD, y, width - CARD_PAD, y + bh), radius=10, fill=SUB_BG)
        cond = " · ".join(x for x in (t.group, t.condition) if x)
        cond_w = (fc.getlength(cond) + 24) if cond else 0
        d.text((CARD_PAD + 10, y + 8), ellipsize(t.name, fn, max(80, inner - int(cond_w) - 16)), font=fn, fill=T.TEXT_STRONG, anchor="la")
        if cond:
            _draw_pill_right(d, width - CARD_PAD - 8, y + 7, cond, (232, 236, 245), T.TEXT_DIM, fc, px=8, h=20)
        text_h = len(lines) * lh
        avail = max(text_h, bh - 34)
        ty = y + 32 + max(0, (avail - text_h) // 2 - 2)
        draw_lines(d, CARD_PAD + 10, ty, lines, fd, lh)
        y += bh + 10
    return img


def _render_special_talents_card(op, special_talents: Sequence, width: int) -> Optional[Image.Image]:
    """渲染集成战略/特殊模式专属分支强化（如电弧的 6 条「特勤精通」），采用紧凑双列对称排布。"""
    if not special_talents:
        return None
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    col_gap = 14
    col_w = (inner - col_gap) // 2
    fn = T.fonts().bold(15)
    fc = T.fonts().regular(11)
    fd = T.fonts().regular(13)
    lh = 20

    n = len(special_talents)
    pair_end = (n // 2) * 2
    row_specs: List[List[Tuple[object, List, int, int]]] = []
    for i in range(0, pair_end, 2):
        pair_items = []
        for t in special_talents[i : i + 2]:
            runs = highlight_numbers(clean_desc(t.desc).replace("\n", " "), T.TEXT, T.BLUE)
            lines = wrap_runs(runs, fd, col_w - 24)
            bh = 32 + max(1, len(lines)) * lh + 10
            pair_items.append((t, lines, col_w, bh))
        rh = max(it[3] for it in pair_items)
        row_specs.append([(it[0], it[1], it[2], rh) for it in pair_items])
    if n % 2 == 1:
        t = special_talents[-1]
        runs = highlight_numbers(clean_desc(t.desc).replace("\n", " "), T.TEXT, T.BLUE)
        lines = wrap_runs(runs, fd, inner - 24)
        bh = 32 + max(1, len(lines)) * lh + 10
        row_specs.append([(t, lines, inner, bh)])

    rows_total = sum(r[0][3] for r in row_specs) + 10 * max(0, len(row_specs) - 1)
    total_h = min(_MAX_SUBCARD_H, max(60, CARD_PAD + 36 + rows_total + CARD_PAD))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "特勤精通", accent, f"共 {n} 项模式专属分支强化")

    for row in row_specs:
        rh = row[0][3]
        for ci, (t, lines, bw, _) in enumerate(row):
            bx = CARD_PAD + ci * (col_w + col_gap)
            d.rounded_rectangle((bx, y, bx + bw, y + rh), radius=10, fill=SUB_BG, outline=T.DIVIDER, width=1)
            cond = " · ".join(x for x in (t.group, t.condition) if x)
            cond_w = (fc.getlength(cond) + 24) if cond else 0
            d.text((bx + 12, y + 8), ellipsize(t.name, fn, max(80, bw - int(cond_w) - 20)), font=fn, fill=T.TEXT_STRONG, anchor="la")
            if cond:
                _draw_pill_right(d, bx + bw - 10, y + 7, cond, (232, 236, 245), T.TEXT_DIM, fc, px=8, h=20)
            draw_lines(d, bx + 12, y + 33, lines, fd, lh)
        y += rh + 10
    return img


def _render_base_skill_card(op, width: int, assets: Assets, *, extra_h: int = 0) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    fn = T.fonts().bold(14)
    fc = T.fonts().regular(11)
    fd = T.fonts().regular(13)
    lh = 20

    blocks = []
    base_h = CARD_PAD + 36
    for bs in op.base_skills:
        runs = highlight_numbers(clean_desc(bs.desc), T.TEXT, T.BLUE)
        lines = wrap_runs(runs, fd, inner - 48)
        bh = max(38, 22 + len(lines) * lh)
        blocks.append([bs, lines, bh])
        base_h += bh + 12
    if not blocks:
        base_h += 28
    base_h += CARD_PAD - 4

    add_total = max(0, extra_h)
    if blocks and add_total > 0:
        q, r = divmod(add_total, len(blocks))
        for idx, blk in enumerate(blocks):
            blk[2] += q + (1 if idx < r else 0)
    total_h = min(_MAX_SUBCARD_H, max(60, base_h + add_total))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "后勤技能", accent)

    if not blocks:
        d.text((CARD_PAD, y), "暂无后勤技能", font=fd, fill=T.TEXT_FAINT, anchor="la")
        return img

    for idx, (bs, lines, bh) in enumerate(blocks):
        if idx > 0:
            d.line((CARD_PAD, y - 6, width - CARD_PAD, y - 6), fill=T.DIVIDER, width=1)
        content_h = max(38, 22 + len(lines) * lh)
        oy = y + max(0, (bh - content_h) // 2)
        icon = assets.icon("build_skill", bs.icon_id)
        if icon is not None:
            img.alpha_composite(_roundify(_fit(icon.convert("RGBA"), 36, 36), 8), (CARD_PAD, oy + 2))
        else:
            d.rounded_rectangle((CARD_PAD, oy + 2, CARD_PAD + 36, oy + 38), radius=8, fill=SUB_BG)
        tx = CARD_PAD + 46
        d.text((tx, oy), ellipsize(bs.name, fn, inner - 150), font=fn, fill=T.TEXT_STRONG, anchor="la")
        badge = " · ".join(x for x in (bs.room, bs.stage) if x)
        if badge:
            _draw_pill_right(d, width - CARD_PAD, oy - 1, badge, SUB_BG, T.TEXT_DIM, fc, px=8, h=20)
        draw_lines(d, tx, oy + 22, lines, fd, lh)
        y += bh + 12
    return img


def _render_base_skill_card_wide(op, width: int, assets: Assets) -> Image.Image:
    """全宽双列后勤技能卡：用于 5★/4★ 双技能等场景，将后勤技能横向并排以彻底消除双栏高度差与右侧留白。"""
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    col_gap = 14
    col_w = (inner - col_gap) // 2
    fn = T.fonts().bold(14)
    fc = T.fonts().regular(11)
    fd = T.fonts().regular(13)
    lh = 20

    skills = list(op.base_skills or [])
    if not skills:
        total_h = CARD_PAD + 36 + 26 + CARD_PAD
        img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        y = CARD_PAD + _card_header(d, CARD_PAD, CARD_PAD, "后勤技能", accent)
        d.text((CARD_PAD, y), "暂无后勤技能", font=fd, fill=T.TEXT_FAINT, anchor="la")
        return img

    def _measure(bs, box_w: int) -> Tuple[object, List, int, int]:
        runs = highlight_numbers(clean_desc(bs.desc), T.TEXT, T.BLUE)
        lines = wrap_runs(runs, fd, box_w - 70)
        ch = max(38, 22 + len(lines) * lh)
        bh = ch + 20
        return (bs, lines, box_w, bh)

    n = len(skills)
    pair_end = (n // 2) * 2
    row_specs: List[List[Tuple[object, List, int, int]]] = []
    for i in range(0, pair_end, 2):
        items = [_measure(bs, col_w) for bs in skills[i : i + 2]]
        rh = max(it[3] for it in items)
        row_specs.append([(it[0], it[1], it[2], rh) for it in items])
    if n % 2 == 1:
        it = _measure(skills[-1], inner)
        row_specs.append([it])

    rows_total = sum(r[0][3] for r in row_specs) + 10 * max(0, len(row_specs) - 1)
    total_h = min(_MAX_SUBCARD_H, max(60, CARD_PAD + 36 + rows_total + CARD_PAD))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "后勤技能", accent, f"共 {n} 项基建技能")

    for row in row_specs:
        rh = row[0][3]
        for ci, (bs, lines, bw, _) in enumerate(row):
            bx = CARD_PAD + ci * (col_w + col_gap)
            d.rounded_rectangle((bx, y, bx + bw, y + rh), radius=10, fill=SUB_BG, outline=T.DIVIDER, width=1)
            content_h = max(38, 22 + len(lines) * lh)
            oy = y + max(10, (rh - content_h) // 2)
            icon = assets.icon("build_skill", bs.icon_id)
            if icon is not None:
                img.alpha_composite(_roundify(_fit(icon.convert("RGBA"), 36, 36), 8), (bx + 12, oy + 1))
            else:
                d.rounded_rectangle((bx + 12, oy + 1, bx + 48, oy + 37), radius=8, fill=(232, 236, 245))
            tx = bx + 58
            badge = " · ".join(x for x in (bs.room, bs.stage) if x)
            badge_w = (fc.getlength(badge) + 24) if badge else 0
            d.text((tx, oy), ellipsize(bs.name, fn, max(80, bw - 72 - int(badge_w))), font=fn, fill=T.TEXT_STRONG, anchor="la")
            if badge:
                _draw_pill_right(d, bx + bw - 10, oy - 1, badge, (232, 236, 245), T.TEXT_DIM, fc, px=8, h=20)
            draw_lines(d, tx, oy + 22, lines, fd, lh)
        y += rh + 10
    return img


# ------------------------------------------------------------------ 3. 右栏技能组


def _render_skills_card(op, width: int, assets: Assets, *, extra_h: int = 0) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    fn = T.fonts().title(20)
    fd = T.fonts().regular(14)
    fp = T.fonts().medium(12)
    f_lv = T.fonts().bold(12)
    f_sp = T.fonts().regular(12)
    lh = 22

    skill_blocks = []
    base_h = CARD_PAD + 36
    for sk in op.skills:
        top = sk.levels.get("M3") or sk.levels.get("7") or (list(sk.levels.values())[-1] if sk.levels else None)
        runs: List[Tuple[str, Color]] = []
        if top and top.desc:
            for seg, note in split_note_lines(top.desc):
                if note:
                    runs.extend(highlight_numbers(seg, T.TEAL, T.TEAL))
                else:
                    runs.extend(highlight_numbers(seg, T.TEXT, T.BLUE))
                runs.append(("\n", T.TEXT))
            if runs and runs[-1][0] == "\n":
                runs.pop()
        lines = wrap_runs(runs, fd, inner - 24) if runs else []
        prog = _skill_progression(sk)
        prog_lines = (
            wrap_plain("数值成长（7→专三）：" + "  |  ".join(prog), T.fonts().medium(12), inner - 48)
            if prog
            else []
        )
        has_mastery = any(k in sk.levels and (sk.levels[k].desc or sk.levels[k].sp_cost) for k in ("M1", "M2", "M3"))
        bh = (
            12
            + 54
            + 10
            + 46
            + 10
            + max(24, len(lines) * lh)
            + (10 + len(prog_lines) * 18 + 10 if prog_lines else 0)
            + 12
        )
        skill_blocks.append([sk, lines, prog_lines, has_mastery, bh, 0])
        base_h += bh + 12
    if not skill_blocks:
        base_h += 30
    base_h += CARD_PAD - 6

    add_total = max(0, extra_h)
    if skill_blocks and add_total > 0:
        q, r = divmod(add_total, len(skill_blocks))
        for idx, blk in enumerate(skill_blocks):
            inc = q + (1 if idx < r else 0)
            blk[4] += inc
            blk[5] = inc
    total_h = min(_MAX_SUBCARD_H, max(60, base_h + add_total))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = CARD_PAD
    y += _card_header(
        d,
        CARD_PAD,
        y,
        "技能组",
        accent,
        "展示满级效果与 Lv.7~专三参数对比" if skill_blocks else "",
    )

    if not skill_blocks:
        d.text((CARD_PAD, y), "暂无技能数据", font=fd, fill=T.TEXT_FAINT, anchor="la")
        return img

    for idx, (sk, lines, prog_lines, has_mastery, bh, inc) in enumerate(skill_blocks):
        bx = CARD_PAD
        by = y
        d.rounded_rectangle((bx, by, width - CARD_PAD, by + bh), radius=12, fill=SUB_BG, outline=T.DIVIDER, width=1)

        ix, iy = bx + 12, by + 12
        icon = assets.icon("skill", sk.name)
        if icon is not None:
            img.alpha_composite(_roundify(_fit(icon.convert("RGBA"), 50, 50), 10), (ix, iy))
        else:
            d.rounded_rectangle((ix, iy, ix + 50, iy + 50), radius=10, fill=(230, 234, 242))
            d.text((ix + 25, iy + 25), sk.name[:1], font=fn, fill=T.TEXT_DIM, anchor="mm")

        nx = ix + 62
        d.text((nx, iy + 4), ellipsize(sk.name, fn, inner - 230), font=fn, fill=T.TITLE, anchor="la")
        sub_txt = f"技能 {idx + 1}" + (f" · 精英{sk.level}开放" if sk.level else " · 初始开放")
        d.text((nx, iy + 32), sub_txt, font=T.fonts().regular(12), fill=T.TEXT_FAINT, anchor="la")

        rx = width - CARD_PAD - 12
        if sk.trigger_type:
            w = _draw_pill_right(d, rx, iy + 6, sk.trigger_type, T.GRAY_BG, T.GRAY_TX, fp, px=9, h=22)
            rx -= w + 6
        if sk.sp_type:
            _draw_pill_right(d, rx, iy + 6, sk.sp_type, T.TEAL_BG, T.TEAL_TX, fp, px=9, h=22)

        # 技力参数矩阵条（有专精展示 4 格，低星无专精展示单格 Lv.7）
        my = iy + 60
        mw = inner - 24
        lv_specs = (
            (("7", "Lv.7"), ("M1", "专精 I"), ("M2", "专精 II"), ("M3", "专精 III"))
            if has_mastery
            else (("7", "Lv.7"),)
        )
        cw = mw / float(len(lv_specs))
        for ci, (k, lab) in enumerate(lv_specs):
            lv = sk.levels.get(k)
            cx = bx + 12 + ci * cw
            is_hi = k == ("M3" if has_mastery else "7")
            d.rounded_rectangle(
                (cx + 2, my, cx + cw - 2, my + 44),
                radius=8,
                fill=HI_ROW_BG if is_hi else CARD_BG,
                outline=(176, 204, 245) if is_hi else T.DIVIDER,
                width=1,
            )
            d.text((cx + cw / 2, my + 12), lab, font=f_lv, fill=T.BLUE if is_hi else T.TEXT_DIM, anchor="mm")
            if lv and (lv.sp_init or lv.sp_cost or lv.duration):
                sp_txt = f"初{lv.sp_init or 0} / 耗{lv.sp_cost or 0}"
                if lv.duration:
                    dur_s = str(lv.duration)
                    sp_txt += f" / {dur_s}s" if dur_s.isdigit() else f" / {dur_s}"
            else:
                sp_txt = "—"
            d.text(
                (cx + cw / 2, my + 31),
                ellipsize(sp_txt, f_sp, cw - 10),
                font=f_sp,
                fill=T.TEXT_STRONG if is_hi else T.TEXT,
                anchor="mm",
            )

        dy = my + 54 + ((inc // 2 if not prog_lines else inc // 3) if inc >= 8 else 0)
        if lines:
            draw_lines(d, bx + 12, dy, lines, fd, lh)
        dy += max(24, len(lines) * lh)

        if prog_lines:
            dy += 8 + (inc // 4 if inc >= 12 else 0)
            ph = len(prog_lines) * 18 + 10
            d.rounded_rectangle((bx + 12, dy, width - CARD_PAD - 12, dy + ph), radius=7, fill=(236, 243, 253))
            draw_lines(d, bx + 20, dy + 5, [[(ln, T.BLUE)] for ln in prog_lines], T.fonts().medium(12), 18)

        y += bh + 12

    return img


# ------------------------------------------------------------------ 4. 底部全宽


def _draw_mat_icons(
    base: Image.Image,
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    items: Sequence[Tuple[str, str]],
    assets: Assets,
    size: int = 44,
    gap: int = 7,
    per_row: int = 7,
) -> int:
    """绘制材料图标行：保留原图透明通道（无黑边），右下角加数量角标。"""
    fq = T.fonts().bold(11)
    for i, (name, qty) in enumerate(items):
        r, c = divmod(i, per_row)
        ix = x + c * (size + gap)
        iy = y + r * (size + gap + 4)
        ic = assets.icon("item", name)
        if ic is not None:
            fitted = _fit(ic.convert("RGBA"), size, size)
            ox = ix + (size - fitted.width) // 2
            oy = iy + (size - fitted.height) // 2
            base.alpha_composite(fitted, (ox, oy))
        else:
            d.rounded_rectangle((ix, iy, ix + size, iy + size), radius=8, fill=(238, 240, 246))
            d.text((ix + size / 2, iy + size / 2), name[:2], font=T.fonts().medium(10), fill=T.TEXT_FAINT, anchor="mm")
        qt = str(qty)
        tw = fq.getlength(qt) + 8
        d.rounded_rectangle(
            (ix + size - tw + 1, iy + size - 14, ix + size + 1, iy + size + 1),
            radius=4,
            fill=(32, 36, 46),
        )
        d.text((ix + size - tw / 2 + 1, iy + size - 7), qt, font=fq, fill=(255, 255, 255), anchor="mm")
    rows = (len(items) + per_row - 1) // per_row if items else 1
    return rows * (size + gap + 4)


def _format_mod_stat_str(m) -> str:
    parts = []
    for field_name, label in (("hp", "生命"), ("atk", "攻击"), ("def", "防御"), ("res", "法抗")):
        vals = [s.get(field_name) for s in m.stage_stats if s.get(field_name)]
        if vals:
            parts.append(f"{label} +" + "/+".join(vals))
    return "  ·  ".join(parts)


def _wrap_mod_texts(m, fd, wrap_w: int) -> Tuple[List, List[List]]:
    trait_head = "特性追加：" if getattr(m, "trait_added", False) else "特性更新："
    trait_lines = (
        wrap_runs([(trait_head, T.ACCENT)] + highlight_numbers(clean_desc(m.trait), T.TEXT_DIM, T.BLUE), fd, wrap_w)
        if m.trait
        else []
    )
    t_lines_list = []
    multi = len(m.talent_updates) >= 2
    for ti, t in enumerate(m.talent_updates):
        prefix = [(f"Lv.{ti + 2} · ", T.BLUE)] if multi else []
        runs = prefix + highlight_numbers(clean_desc(t).replace("\n", " "), T.TEXT, T.BLUE)
        t_lines_list.append(wrap_runs(runs, fd, wrap_w))
    return trait_lines, t_lines_list


def _render_modules_card(op, width: int, assets: Assets) -> Optional[Image.Image]:
    mods = [m for m in op.modules if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)]
    if not mods:
        return None
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    col_gap = 14
    col_w = (inner - col_gap) // 2

    fd = T.fonts().regular(13)
    lh = 20

    n = len(mods)
    pair_end = (n // 2) * 2
    pair_rows: List[Tuple[int, List[Tuple]]] = []
    for i in range(0, pair_end, 2):
        row_items = []
        for m in mods[i : i + 2]:
            stat_str = _format_mod_stat_str(m)
            trait_lines, t_lines_list = _wrap_mod_texts(m, fd, col_w - 24)
            mat_rows = [g for g in m.materials if g]
            h = 14 + 56 + (len(trait_lines) * lh + 6 if trait_lines else 0)
            for tl in t_lines_list:
                h += len(tl) * lh + 6
            if mat_rows:
                h += 12 + len(mat_rows) * 46
            h += 10
            row_items.append((m, stat_str, trait_lines, t_lines_list, mat_rows, h))
        rh = max(it[-1] for it in row_items)
        pair_rows.append((rh, row_items))

    odd_spec: Optional[Tuple] = None
    if n % 2 == 1:
        m = mods[-1]
        stat_str = _format_mod_stat_str(m)
        mat_rows = [g for g in m.materials if g]
        if mat_rows:
            left_pane_w = 616
            trait_lines, t_lines_list = _wrap_mod_texts(m, fd, left_pane_w - 24)
            left_h = 14 + 56 + (len(trait_lines) * lh + 6 if trait_lines else 0)
            for tl in t_lines_list:
                left_h += len(tl) * lh + 6
            right_h = 14 + 24 + len(mat_rows) * 46 + 6
            single_h = max(left_h + 10, right_h)
            odd_spec = (m, stat_str, trait_lines, t_lines_list, mat_rows, single_h, left_pane_w)
        else:
            trait_lines, t_lines_list = _wrap_mod_texts(m, fd, inner - 24)
            single_h = 14 + 56 + (len(trait_lines) * lh + 6 if trait_lines else 0)
            for tl in t_lines_list:
                single_h += len(tl) * lh + 6
            single_h += 10
            odd_spec = (m, stat_str, trait_lines, t_lines_list, mat_rows, single_h, inner)

    all_row_heights = [rh for rh, _ in pair_rows] + ([odd_spec[5]] if odd_spec is not None else [])
    total_h = min(_MAX_SUBCARD_H, max(60, CARD_PAD + 36 + sum(all_row_heights) + col_gap * max(0, len(all_row_heights) - 1) + CARD_PAD))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "模组", accent, f"共 {len(mods)} 套可升级模组")

    fn = T.fonts().bold(16)
    fm = T.fonts().medium(12)
    row_y = y

    for rh, row_items in pair_rows:
        for ci, (m, stat_str, trait_lines, t_lines_list, mat_rows, _) in enumerate(row_items):
            bx = CARD_PAD + ci * (col_w + col_gap)
            d.rounded_rectangle((bx, row_y, bx + col_w, row_y + rh), radius=12, fill=SUB_BG, outline=T.DIVIDER, width=1)
            yy = row_y + 12
            has_img = _draw_module_thumb(
                img, d, bx + 12, yy, m.name, assets, size=50, radius=10, icon_id=getattr(m, "icon", "")
            )
            tx = bx + (72 if has_img else 12)
            d.text((tx, yy + 2), ellipsize(m.name, fn, bx + col_w - tx - 92), font=fn, fill=T.TITLE, anchor="la")
            if m.type_label:
                _draw_pill_right(d, bx + col_w - 12, yy + 1, m.type_label, T.ACCENT_SOFT, T.ACCENT, fm, px=9, h=22)
            if stat_str:
                sy = yy + 28
                d.rounded_rectangle((tx, sy, bx + col_w - 12, sy + 22), radius=6, fill=HI_ROW_BG)
                d.text((tx + 8, sy + 11), ellipsize(stat_str, fm, bx + col_w - tx - 28), font=fm, fill=T.BLUE, anchor="lm")
            yy += 58
            if trait_lines:
                draw_lines(d, bx + 12, yy, trait_lines, fd, lh)
                yy += len(trait_lines) * lh + 6
            for tl in t_lines_list:
                draw_lines(d, bx + 12, yy, tl, fd, lh)
                yy += len(tl) * lh + 6
            if mat_rows:
                mat_total_h = len(mat_rows) * 46
                my = max(yy + 8, row_y + rh - mat_total_h - 10)
                d.line((bx + 12, my - 5, bx + col_w - 12, my - 5), fill=T.DIVIDER, width=1)
                for gi, grp in enumerate(mat_rows):
                    d.text((bx + 12, my + 20), f"Lv.{gi + 1}", font=fm, fill=T.TEXT_FAINT, anchor="lm")
                    _draw_mat_icons(img, d, bx + 52, my, [(x.name, x.qty) for x in grp], assets, size=40, gap=6, per_row=8)
                    my += 46
        row_y += rh + col_gap

    if odd_spec is not None:
        m, stat_str, trait_lines, t_lines_list, mat_rows, single_h, left_pane_w = odd_spec
        bx = CARD_PAD
        d.rounded_rectangle((bx, row_y, bx + inner, row_y + single_h), radius=12, fill=SUB_BG, outline=T.DIVIDER, width=1)
        yy = row_y + 12
        has_img = _draw_module_thumb(
            img, d, bx + 12, yy, m.name, assets, size=50, radius=10, icon_id=getattr(m, "icon", "")
        )
        tx = bx + (72 if has_img else 12)
        head_right = bx + left_pane_w - 12
        d.text((tx, yy + 2), ellipsize(m.name, fn, head_right - tx - 92), font=fn, fill=T.TITLE, anchor="la")
        if m.type_label:
            _draw_pill_right(d, head_right, yy + 1, m.type_label, T.ACCENT_SOFT, T.ACCENT, fm, px=9, h=22)
        if stat_str:
            sy = yy + 28
            d.rounded_rectangle((tx, sy, head_right, sy + 22), radius=6, fill=HI_ROW_BG)
            d.text((tx + 8, sy + 11), ellipsize(stat_str, fm, head_right - tx - 16), font=fm, fill=T.BLUE, anchor="lm")
        yy += 58
        if trait_lines:
            draw_lines(d, bx + 12, yy, trait_lines, fd, lh)
            yy += len(trait_lines) * lh + 6
        for tl in t_lines_list:
            draw_lines(d, bx + 12, yy, tl, fd, lh)
            yy += len(tl) * lh + 6

        if mat_rows:
            div_x = bx + left_pane_w + 10
            d.line((div_x, row_y + 14, div_x, row_y + single_h - 14), fill=T.DIVIDER, width=1)
            rx = div_x + 18
            mat_block_h = 22 + len(mat_rows) * 46
            ry = row_y + max(12, (single_h - mat_block_h) // 2)
            d.text((rx, ry), "模组升级消耗", font=T.fonts().bold(12), fill=T.TEXT_DIM, anchor="la")
            ry += 22
            for gi, grp in enumerate(mat_rows):
                d.text((rx, ry + 20), f"Lv.{gi + 1}", font=fm, fill=T.TEXT_FAINT, anchor="lm")
                _draw_mat_icons(img, d, rx + 40, ry, [(x.name, x.qty) for x in grp], assets, size=40, gap=6, per_row=6)
                ry += 46

    return img


def _class_change_unlock_items(op) -> List[Tuple[str, str]]:
    """构造阿米娅升变形态的极简解锁条件列表：[(标签, 条件文本), ...]。"""
    stage_text = (
        getattr(op, "obtain_detail", "")
        or getattr(op, "obtain", "")
        or "推进对应主线关卡"
    ).strip()
    return [
        ("前置", "术师阿米娅达到精英阶段 2"),
        ("关卡", stage_text),
    ]


def _render_materials_card(op, width: int, assets: Assets) -> Optional[Image.Image]:
    elite_rows = [
        (lab, op.elite_materials.get(k) or [])
        for k, lab in (("精1", "精一"), ("精2", "精二"))
        if op.elite_materials.get(k)
    ]
    skill_cols = [s for s in op.skills if s.mastery_materials]
    is_class_change = bool(not elite_rows and getattr(op, "is_class_change", False))
    if not elite_rows and not skill_cols and not is_class_change:
        return None

    accent = _accent_for(op)
    inner = width - CARD_PAD * 2

    # 极端情况：仅升变态且无技能专精消耗，单栏紧凑展示升变解锁条件
    if not skill_cols and is_class_change:
        items = _class_change_unlock_items(op)
        ft_val = T.fonts().medium(13)
        fb = T.fonts().bold(11)
        half = (inner - 16) // 2
        row_lines = [wrap_plain(val, ft_val, half - 76) or [val] for _tag, val in items]
        box_h = max(46, max(len(ls) for ls in row_lines) * 20 + 24)
        total_h = CARD_PAD + 36 + box_h + CARD_PAD
        img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        y = CARD_PAD
        y += _card_header(d, CARD_PAD, y, "养成材料", accent, "升变解锁条件")
        badge_colors = (accent, T.BLUE)
        for idx, ((tag, _val), lines) in enumerate(zip(items, row_lines, strict=True)):
            bx = CARD_PAD + idx * (half + 16)
            d.rounded_rectangle((bx, y, bx + half, y + box_h), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
            badge_y = y + (box_h - 22) // 2
            d.rounded_rectangle((bx + 12, badge_y, bx + 54, badge_y + 22), radius=6, fill=badge_colors[idx % len(badge_colors)])
            d.text((bx + 33, badge_y + 11), tag, font=fb, fill=(255, 255, 255), anchor="mm")
            text_h = len(lines) * 20
            ty = y + (box_h - text_h) // 2
            for li, line in enumerate(lines):
                d.text((bx + 64, ty + li * 20 + 10), line, font=ft_val, fill=T.TEXT_STRONG, anchor="lm")
        return img

    # 无技能专精消耗（如 3★ 干员仅精一，或仅精一+精二）：横向排布消除右侧大片留白
    if not skill_cols:
        body_h = 54
        total_h = CARD_PAD + 36 + body_h + CARD_PAD
        img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        y = CARD_PAD
        y += _card_header(d, CARD_PAD, y, "养成材料", accent, "精英化晋升消耗")
        if len(elite_rows) == 1:
            lab, mats = elite_rows[0]
            d.text((CARD_PAD + 4, y + 24), f"精英化 · {lab}", font=T.fonts().bold(13), fill=T.TEXT_DIM, anchor="lm")
            _draw_mat_icons(img, d, CARD_PAD + 98, y + 2, [(m.name, m.qty) for m in mats], assets, size=46, gap=8, per_row=8)
            note_txt = (
                "该稀有度上限为精英1满级 · 无精英2与专精消耗"
                if _rarity_stars(op) <= 3
                else "暂无技能专精材料记录"
            )
            _draw_pill_right(d, width - CARD_PAD, y + 12, note_txt, SUB_BG, T.TEXT_FAINT, T.fonts().regular(12), px=12, h=26)
        else:
            half = (inner - 24) // 2
            for idx, (lab, mats) in enumerate(elite_rows[:2]):
                ex = CARD_PAD + idx * (half + 24)
                if idx > 0:
                    d.line((ex - 12, y + 4, ex - 12, y + body_h - 4), fill=T.DIVIDER, width=1)
                d.text((ex + 2, y + 24), f"精英化 · {lab}", font=T.fonts().bold(13), fill=T.TEXT_DIM, anchor="lm")
                _draw_mat_icons(img, d, ex + 92, y + 2, [(m.name, m.qty) for m in mats], assets, size=46, gap=7, per_row=6)
        return img

    left_w = 340
    right_x = CARD_PAD + left_w + 20
    right_w = inner - left_w - 20

    def _skill_col_h(sk) -> int:
        h_sum = 28
        for st in sk.mastery_materials:
            if not st:
                continue
            rows = (len(st) + 3) // 4
            h_sum += max(48, rows * 50 + 2)
        return h_sum

    cc_items: List[Tuple[str, List[str]]] = []
    cc_lh = 20
    cc_box_h = 0
    if is_class_change:
        f_cc_val = T.fonts().medium(13)
        cc_text_w = left_w - 28 - 42 - 12
        for tag, val in _class_change_unlock_items(op):
            lines = wrap_plain(val, f_cc_val, cc_text_w) or [val]
            cc_items.append((tag, lines))
        rows_h = sum(max(24, len(ls) * cc_lh + 4) for _tag, ls in cc_items)
        cc_box_h = 28 + rows_h + max(0, len(cc_items) - 1) * 18

    has_left_panel = bool(elite_rows or is_class_change)
    left_h = (
        len(elite_rows) * 58 + 26
        if elite_rows
        else (26 + cc_box_h if is_class_change else 0)
    )
    skill_h = max((_skill_col_h(s) for s in skill_cols), default=60)
    body_h = max(left_h, skill_h, 60)
    total_h = min(_MAX_SUBCARD_H, max(60, CARD_PAD + 36 + body_h + CARD_PAD))

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = CARD_PAD
    header_sub = "升变解锁条件与技能专精消耗" if is_class_change else "精英化与技能专精消耗"
    y += _card_header(d, CARD_PAD, y, "养成材料", accent, header_sub)

    if elite_rows:
        ey = y + max(0, (body_h - left_h) // 2)
        d.text((CARD_PAD, ey), "精英化", font=T.fonts().bold(14), fill=T.TEXT_DIM, anchor="la")
        ey += 24
        for lab, mats in elite_rows:
            d.text((CARD_PAD, ey + 22), lab, font=T.fonts().medium(13), fill=T.TEXT_FAINT, anchor="lm")
            _draw_mat_icons(img, d, CARD_PAD + 44, ey, [(m.name, m.qty) for m in mats], assets, size=46, gap=7, per_row=6)
            ey += 58
    elif is_class_change:
        ey = y + max(0, (body_h - left_h) // 2)
        d.text((CARD_PAD, ey), "升变解锁条件", font=T.fonts().bold(14), fill=T.TEXT_DIM, anchor="la")
        ey += 26
        d.rounded_rectangle(
            (CARD_PAD, ey, CARD_PAD + left_w, ey + cc_box_h),
            radius=10,
            fill=SUB_BG,
            outline=CARD_BORDER,
            width=1,
        )
        f_cc_tag = T.fonts().bold(11)
        f_cc_val = T.fonts().medium(13)
        badge_colors = (accent, T.BLUE)
        cy = ey + 14
        for idx, (tag, lines) in enumerate(cc_items):
            row_h = max(24, len(lines) * cc_lh + 4)
            badge_y = cy + (row_h - 22) // 2
            d.rounded_rectangle(
                (CARD_PAD + 14, badge_y, CARD_PAD + 56, badge_y + 22),
                radius=6,
                fill=badge_colors[idx % len(badge_colors)],
            )
            d.text((CARD_PAD + 35, badge_y + 11), tag, font=f_cc_tag, fill=(255, 255, 255), anchor="mm")
            text_h = len(lines) * cc_lh
            ty = cy + (row_h - text_h) // 2
            for li, line in enumerate(lines):
                d.text((CARD_PAD + 68, ty + li * cc_lh + cc_lh / 2), line, font=f_cc_val, fill=T.TEXT_STRONG, anchor="lm")
            cy += row_h
            if idx < len(cc_items) - 1:
                div_y = cy + 9
                d.line((CARD_PAD + 14, div_y, CARD_PAD + left_w - 14, div_y), fill=T.DIVIDER, width=1)
                cy += 18

    if has_left_panel:
        d.line((right_x - 10, y + 4, right_x - 10, total_h - CARD_PAD), fill=T.DIVIDER, width=1)
    else:
        right_x = CARD_PAD
        right_w = inner
    n = len(skill_cols)
    col_w = right_w // n
    fs = T.fonts().bold(14)
    fl = T.fonts().medium(11)
    for ci, sk in enumerate(skill_cols):
        sx = right_x + ci * col_w
        max_icons = max((min(4, len(st)) for st in sk.mastery_materials if st), default=3)
        content_w = 28 + max_icons * 40 + max(0, max_icons - 1) * 6
        base_x = sx + max(4, (col_w - content_w) // 2)
        d.text((sx + col_w / 2, y + 8), ellipsize(sk.name, fs, col_w - 14), font=fs, fill=T.TEXT_STRONG, anchor="mm")
        sy = y + 26
        for si, st in enumerate(sk.mastery_materials):
            if not st:
                continue
            d.text((base_x, sy + 20), f"专{si + 1}", font=fl, fill=T.TEXT_FAINT, anchor="lm")
            used_h = _draw_mat_icons(img, d, base_x + 28, sy, [(m.name, m.qty) for m in st], assets, size=40, gap=6, per_row=4)
            sy += max(48, used_h + 2)
        if ci < n - 1:
            d.line((sx + col_w - 6, y + 6, sx + col_w - 6, total_h - CARD_PAD), fill=T.DIVIDER, width=1)
    return img


# ------------------------------------------------------------------ 主入口


def _col_height(cards: Sequence[Image.Image]) -> int:
    return sum(c.height for c in cards) + CARD_GAP * max(0, len(cards) - 1) if cards else 0


def _close_images(imgs: Sequence[Optional[Image.Image]]) -> None:
    seen: set[int] = set()
    for im in imgs:
        if im is None or id(im) in seen:
            continue
        seen.add(id(im))
        try:
            im.close()
        except Exception:
            pass


def render_operator(op, assets: Optional[Assets] = None, note: str = "") -> Image.Image:
    """把干员渲染成完整卡片图（PIL Image，RGB）。"""
    assets = assets or Assets()
    created: List[Image.Image] = []

    def _track(im: Image.Image) -> Image.Image:
        created.append(im)
        return im

    try:
        hero = _track(_render_hero(op, assets))
        core_talents, special_talents = _split_talents(op.talents)

        base_wide_card: Optional[Image.Image] = None
        if not op.skills:
            # 1★~2★ 无主动技能干员：双等宽栏（左基础面板 / 右天赋+后勤），彻底避免右侧出现空技能占位大留白
            left_col_w = (INNER_W - COL_GAP) // 2
            right_col_w = INNER_W - left_col_w - COL_GAP
            left_cards = [_track(_render_stat_card(op, left_col_w))]
            right_cards = [
                _track(_render_talent_card(op, right_col_w, talents=core_talents)),
                _track(_render_base_skill_card(op, right_col_w, assets)),
            ]
            diff = _col_height(right_cards) - _col_height(left_cards)
            if diff > 0:
                left_cards = [_track(_render_stat_card(op, left_col_w, extra_h=min(diff, 72)))]
            elif diff < 0:
                inc = min(-diff, 96)
                right_cards = [
                    _track(_render_talent_card(op, right_col_w, talents=core_talents, extra_h=inc // 2)),
                    _track(_render_base_skill_card(op, right_col_w, assets, extra_h=inc - inc // 2)),
                ]
        else:
            left_col_w = LEFT_W
            right_col_w = RIGHT_W
            stat_c = _track(_render_stat_card(op, left_col_w))
            tal_c = _track(_render_talent_card(op, left_col_w, talents=core_talents))
            base_l = _track(_render_base_skill_card(op, left_col_w, assets))
            sk_c = _track(_render_skills_card(op, right_col_w, assets))

            # 比较三种「后勤技能」排布：
            #   left   —— 留在左栏（经典 6★ 三技能，左右天然齐平）
            #   bottom —— 抽为中部下方的全宽双列横卡（5★/4★ 双技能黄金解：[基础面板+天赋] 与 [双技能] 高度近乎一致）
            #   right  —— 移入右栏（3★ 单技能，左栏远高于单技能右栏时补齐右栏）
            lh_left = _col_height([stat_c, tal_c, base_l])
            rh_left = _col_height([sk_c])
            gap_left = abs(lh_left - rh_left)

            lh_no_base = _col_height([stat_c, tal_c])
            gap_bottom = abs(lh_no_base - rh_left)

            base_pos = "left"
            best_gap = gap_left
            base_r: Optional[Image.Image] = None

            if gap_left > 80:
                candidates: List[Tuple[int, int, str]] = [(gap_left, 0, "left")]
                # bottom 比 right 更少压缩正文宽，同等差值优先 bottom
                if gap_bottom + 20 < gap_left:
                    candidates.append((gap_bottom, 1, "bottom"))
                if lh_left - rh_left > 140:
                    base_r = _track(_render_base_skill_card(op, right_col_w, assets))
                    gap_right = abs(lh_no_base - _col_height([sk_c, base_r]))
                    if gap_right + 20 < gap_left:
                        candidates.append((gap_right, 2, "right"))
                candidates.sort(key=lambda item: (item[0], item[1]))
                best_gap, _pri, base_pos = candidates[0]

            # 若三技能文本极长导致右栏仍大幅高于左栏，稍微加宽右栏（396 / 624）减少技能折行、同时拉高左栏
            if base_pos == "left" and (rh_left - lh_left) > 140:
                alt_lw = 396
                alt_rw = INNER_W - alt_lw - COL_GAP
                alt_stat = _track(_render_stat_card(op, alt_lw))
                alt_tal = _track(_render_talent_card(op, alt_lw, talents=core_talents))
                alt_base = _track(_render_base_skill_card(op, alt_lw, assets))
                alt_sk = _track(_render_skills_card(op, alt_rw, assets))
                alt_gap = abs(_col_height([alt_stat, alt_tal, alt_base]) - _col_height([alt_sk]))
                if alt_gap + 24 < best_gap:
                    left_col_w, right_col_w = alt_lw, alt_rw
                    stat_c, tal_c, base_l, sk_c = alt_stat, alt_tal, alt_base, alt_sk

            if base_pos == "left":
                left_cards = [stat_c, tal_c, base_l]
                right_cards = [sk_c]
            elif base_pos == "right":
                if base_r is None:
                    base_r = _track(_render_base_skill_card(op, right_col_w, assets))
                left_cards = [stat_c, tal_c]
                right_cards = [sk_c, base_r]
            else:
                left_cards = [stat_c, tal_c]
                right_cards = [sk_c]
                base_wide_card = _track(_render_base_skill_card_wide(op, INNER_W, assets))

            # 微差底边齐平（Bento 网格对齐：将 <= 52px/卡 的余量均匀融入较短栏的内部子块间距中）
            cur_lh = _col_height(left_cards)
            cur_rh = _col_height(right_cards)
            delta = cur_rh - cur_lh
            if delta > 0:
                inc = min(delta, 48 * len(left_cards))
                if base_pos != "left":
                    i_stat = inc // 3
                    i_tal = inc - i_stat
                    left_cards = [
                        _track(_render_stat_card(op, left_col_w, extra_h=i_stat)),
                        _track(_render_talent_card(op, left_col_w, talents=core_talents, extra_h=i_tal)),
                    ]
                else:
                    i_stat = inc // 4
                    i_tal = (inc - i_stat) // 2
                    i_base = inc - i_stat - i_tal
                    left_cards = [
                        _track(_render_stat_card(op, left_col_w, extra_h=i_stat)),
                        _track(_render_talent_card(op, left_col_w, talents=core_talents, extra_h=i_tal)),
                        _track(_render_base_skill_card(op, left_col_w, assets, extra_h=i_base)),
                    ]
            elif delta < 0:
                max_r_inc = 52 * max(len(op.skills), len(right_cards))
                inc = min(-delta, max_r_inc)
                if base_pos == "right":
                    i_sk = (inc * 2) // 3
                    i_base = inc - i_sk
                    right_cards = [
                        _track(_render_skills_card(op, right_col_w, assets, extra_h=i_sk)),
                        _track(_render_base_skill_card(op, right_col_w, assets, extra_h=i_base)),
                    ]
                else:
                    right_cards = [_track(_render_skills_card(op, right_col_w, assets, extra_h=inc))]

        mid_left_h = _col_height(left_cards)
        mid_right_h = _col_height(right_cards)
        mid_h = max(mid_left_h, mid_right_h)

        bottom_cards: List[Image.Image] = []
        if base_wide_card is not None:
            bottom_cards.append(base_wide_card)
        spec_card = _render_special_talents_card(op, special_talents, INNER_W)
        if spec_card is not None:
            bottom_cards.append(_track(spec_card))
        mod_card = _render_modules_card(op, INNER_W, assets)
        if mod_card is not None:
            bottom_cards.append(_track(mod_card))
        mat_card = _render_materials_card(op, INNER_W, assets)
        if mat_card is not None:
            bottom_cards.append(_track(mat_card))
        bot_h = (
            sum(c.height for c in bottom_cards) + CARD_GAP * max(0, len(bottom_cards) - 1)
            if bottom_cards
            else 0
        )

        footer_h = 40
        total_h = min(
            _MAX_CANVAS_H,
            MARGIN
            + hero.height
            + CARD_GAP
            + mid_h
            + (CARD_GAP + bot_h if bot_h else 0)
            + CARD_GAP
            + footer_h
            + MARGIN,
        )
        content_bottom = total_h - MARGIN - footer_h - CARD_GAP

        canvas = _track(Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,)))
        d = ImageDraw.Draw(canvas)

        y = MARGIN
        canvas.alpha_composite(hero, (MARGIN, y))
        y += hero.height + CARD_GAP

        ly = y
        for c in left_cards:
            if ly < content_bottom:
                piece = c.crop((0, 0, c.width, min(c.height, content_bottom - ly)))
                canvas.alpha_composite(piece, (MARGIN, ly))
                piece.close()
            ly += c.height + CARD_GAP
        ry = y
        rx_col = MARGIN + left_col_w + COL_GAP
        for c in right_cards:
            if ry < content_bottom:
                piece = c.crop((0, 0, c.width, min(c.height, content_bottom - ry)))
                canvas.alpha_composite(piece, (rx_col, ry))
                piece.close()
            ry += c.height + CARD_GAP
        y += mid_h + CARD_GAP

        for c in bottom_cards:
            if y < content_bottom:
                piece = c.crop((0, 0, c.width, min(c.height, content_bottom - y)))
                canvas.alpha_composite(piece, (MARGIN, y))
                piece.close()
            y += c.height + CARD_GAP

        # 页脚条
        fy = total_h - MARGIN - footer_h
        d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(228, 232, 240))
        ff = T.fonts().regular(12)
        left_note = note or "数据来源：PRTS 明日方舟 Wiki（prts.wiki） · 数值以游戏内为准"
        d.text((MARGIN + 16, fy + footer_h / 2), ellipsize(left_note, ff, 560), font=ff, fill=T.TEXT_DIM, anchor="lm")
        if op.obtain:
            obt = f"获得方式：{op.obtain}" + (f"（{op.obtain_time}）" if op.obtain_time else "")
            d.text((WIDTH - MARGIN - 16, fy + footer_h / 2), ellipsize(obt, ff, 440), font=ff, fill=T.TEXT_DIM, anchor="rm")

        return canvas.convert("RGB")
    finally:
        _close_images(created)


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    """统一 PNG 导出接口：支持按 max_width 等比缩放，使用快压缩等级加速导出。"""
    out = img
    mw = int(max_width or 0)
    if mw > 0 and out.width > mw:
        ratio = mw / float(out.width)
        out = out.resize((mw, max(1, int(out.height * ratio))), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


# ------------------------------------------------------------------ 细分卡片：技能卡 & 模组卡


def _render_compact_hero(
    op,
    assets: Assets,
    *,
    watermark: str,
    title: str,
    subtitle: str,
    pills: Sequence[Tuple[str, Color, Color]],
    icon: Optional[Image.Image] = None,
) -> Image.Image:
    """技能卡 / 模组卡共用的紧凑型 Hero 顶栏（右侧精二立绘渐隐融合）。"""
    h = 204
    accent = _accent_for(op)
    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)
    d.rectangle((0, 0, INNER_W, 4), fill=accent + (255,))

    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    for offset in range(-h, 620, 26):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 10), width=1)
    dd.text((24, h - 8), watermark, font=T.fonts().title(68), fill=(255, 255, 255, 14), anchor="ld")
    hero.alpha_composite(deco, (0, 0))

    # 右侧立绘（自动适配精二大图与 1~3★ 无精二全身立绘）
    art_w = 420
    has_e2 = "e2" in (getattr(op, "elite", None) or {})
    portrait = _fetch_portrait_compat(assets, op.char_id, op.name, has_e2=has_e2)
    if portrait is not None:
        cropped = _prepare_hero_portrait(portrait, op, art_w, h, assets=assets, compact=True)
        hero.alpha_composite(cropped, (INNER_W - art_w, 0))

    # 左侧信息
    lx = 28
    y = 22
    stars_str = "★" * _rarity_stars(op)
    f_star = T.fonts().bold(16)
    d.text((lx, y), stars_str, font=f_star, fill=accent, anchor="la")
    sx = lx + f_star.getlength(stars_str) + 10
    f_pill = T.fonts().medium(12)
    op_meta = " · ".join(x for x in (op.name, op.profession, op.branch) if x)
    if op_meta:
        bw = _draw_pill(d, sx, y - 2, op_meta, HERO_PANEL, HERO_TEXT, f_pill, px=10, h=22, outline=HERO_BORDER)
        sx += bw + 6
    y += 34

    # 图标（如有） + 主标题 + 副标题
    tx = lx
    if icon is not None:
        box = 68
        fitted = _roundify(_fit(icon.convert("RGBA"), box, box), 12)
        hero.alpha_composite(fitted, (lx, y))
        tx = lx + box + 16

    f_title = T.fonts().title(34)
    d.text((tx, y + 2), ellipsize(title, f_title, 540 - (tx - lx)), font=f_title, fill=HERO_TEXT, anchor="la")
    if subtitle:
        d.text((tx, y + 48), ellipsize(subtitle, T.fonts().regular(14), 560 - (tx - lx)), font=T.fonts().regular(14), fill=HERO_SUB, anchor="la")

    # 底部标签胶囊行
    py = y + (78 if icon is not None else 76)
    px = lx
    for text, bg, fg in pills:
        if not text:
            continue
        bw = _draw_pill(d, px, py, text, bg, fg, f_pill, px=11, h=24)
        px += bw + 8

    return _roundify(hero, CARD_RADIUS)


def render_skill_card(
    op,
    skill_index: Optional[int] = None,
    assets: Optional[Assets] = None,
    note: str = "",
) -> Image.Image:
    """渲染技能专卡：指定 ``skill_index`` 展示单技能，``None`` 展示该干员全部技能。"""
    assets = assets or Assets()
    accent = _accent_for(op)
    if not op.skills:
        return render_operator(op, assets=assets, note=note)

    if skill_index is not None and 0 <= int(skill_index) < len(op.skills):
        selected = [(int(skill_index), op.skills[int(skill_index)])]
    else:
        selected = list(enumerate(op.skills))

    single = len(selected) == 1
    idx0, sk0 = selected[0]
    icon0 = assets.icon("skill", sk0.name) if single else None
    hero_pills: List[Tuple[str, Color, Color]] = []
    if single:
        if sk0.sp_type:
            hero_pills.append((sk0.sp_type, (24, 62, 58), (112, 232, 214)))
        if sk0.trigger_type:
            hero_pills.append((sk0.trigger_type, HERO_PANEL, HERO_TEXT))
    else:
        for i_s, sk_s in selected:
            hero_pills.append((f"技能{i_s + 1} · {sk_s.name}", HERO_PANEL, HERO_TEXT))
    if op.atk_interval:
        hero_pills.append((f"攻击间隔 {op.atk_interval}", HERO_PANEL, HERO_SUB))

    open_txt = f"技能 {idx0 + 1} · 精英{sk0.level}开放" if sk0.level else f"技能 {idx0 + 1} · 初始开放"
    hero_title = sk0.name if single else f"{op.name} · 技能档案"
    hero_sub = (
        (f"{op.name}（{op.name_en.upper()}） · {open_txt}" if op.name_en else f"{op.name} · {open_txt}")
        if single
        else (f"{op.name}（{op.name_en.upper()}） · 共 {len(selected)} 个技能完整数值" if op.name_en else f"{op.name} · 共 {len(selected)} 个技能完整数值")
    )

    hero = _render_compact_hero(
        op,
        assets,
        watermark="SKILL FILE",
        title=hero_title,
        subtitle=hero_sub,
        pills=hero_pills[:4],
        icon=icon0,
    )

    inner = INNER_W - CARD_PAD * 2
    fd = T.fonts().regular(15)
    lh = 23
    badge_w = 82
    sp_w = 136
    desc_w = inner - badge_w - sp_w - 36
    f_lv = T.fonts().bold(15)
    f_sp_k = T.fonts().regular(12)
    f_sp_v = T.fonts().bold(14)

    body_cards: List[Image.Image] = []
    for sk_idx, sk in selected:
        lv_specs = [
            (k, title_s)
            for k, title_s in (("7", "Lv.7"), ("M1", "专精 I"), ("M2", "专精 II"), ("M3", "专精 III"))
            if k in sk.levels and (sk.levels[k].desc or sk.levels[k].sp_cost or sk.levels[k].sp_init)
        ]
        rows_data = []
        for k, title_s in lv_specs:
            lv = sk.levels[k]
            runs: List[Tuple[str, Color]] = []
            for seg, is_note in split_note_lines(lv.desc or ""):
                if is_note:
                    runs.extend(highlight_numbers(seg, T.TEAL, T.TEAL))
                else:
                    runs.extend(highlight_numbers(seg, T.TEXT, T.BLUE))
                runs.append(("\n", T.TEXT))
            if runs and runs[-1][0] == "\n":
                runs.pop()
            lines = wrap_runs(runs, fd, desc_w) if runs else [[("—", T.TEXT_FAINT)]]
            rh = max(64, len(lines) * lh + 20)
            rows_data.append((k, title_s, lv, lines, rh))

        prog = _skill_progression(sk)
        prog_lines = (
            wrap_plain("数值成长（Lv.7 → 专三）：" + "  |  ".join(prog), T.fonts().medium(13), inner - 32)
            if prog
            else []
        )
        prog_h = (len(prog_lines) * 20 + 16) if prog_lines else 0
        stages = [st for st in (sk.mastery_materials or []) if st]

        head_block_h = 36 if single else 56
        detail_h = min(
            _MAX_SUBCARD_H,
            max(
                60,
                CARD_PAD
                + head_block_h
                + sum(r[-1] + 10 for r in rows_data)
                + (prog_h + 6 if prog_h else 0)
                + (24 + 94 + 6 if (not single and stages) else 0)
                + CARD_PAD
                - 6,
            ),
        )

        detail_card = Image.new("RGBA", (INNER_W, detail_h), (0, 0, 0, 0))
        dd = ImageDraw.Draw(detail_card)
        dd.rounded_rectangle((0, 0, INNER_W - 1, detail_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        dy = CARD_PAD
        if single:
            dy += _card_header(dd, CARD_PAD, dy, "各等级详细数值", accent, "完整展示 Lv.7 与专精一至专精三参数")
        else:
            sk_ic = assets.icon("skill", sk.name)
            if sk_ic is not None:
                detail_card.alpha_composite(_roundify(_fit(sk_ic.convert("RGBA"), 46, 46), 10), (CARD_PAD, dy))
            tx = CARD_PAD + (58 if sk_ic is not None else 0)
            rx = INNER_W - CARD_PAD
            fp = T.fonts().medium(12)
            if sk.trigger_type:
                w = _draw_pill_right(dd, rx, dy + 8, sk.trigger_type, T.GRAY_BG, T.GRAY_TX, fp, px=9, h=22)
                rx -= w + 6
            if sk.sp_type:
                w = _draw_pill_right(dd, rx, dy + 8, sk.sp_type, T.TEAL_BG, T.TEAL_TX, fp, px=9, h=22)
                rx -= w + 6
            sk_title_max = max(120, rx - tx - 12)
            dd.text((tx, dy + 2), ellipsize(sk.name, T.fonts().title(21), sk_title_max), font=T.fonts().title(21), fill=T.TITLE, anchor="la")
            s_open = f"技能 {sk_idx + 1} · 精英{sk.level}开放" if sk.level else f"技能 {sk_idx + 1} · 初始开放"
            dd.text((tx, dy + 29), ellipsize(s_open, T.fonts().regular(12), sk_title_max), font=T.fonts().regular(12), fill=T.TEXT_FAINT, anchor="la")
            dy += 56

        for k, title_s, lv, lines, rh in rows_data:
            is_m3 = k == "M3"
            bx = CARD_PAD
            dd.rounded_rectangle(
                (bx, dy, INNER_W - CARD_PAD, dy + rh),
                radius=11,
                fill=HI_ROW_BG if is_m3 else SUB_BG,
                outline=(176, 204, 245) if is_m3 else T.DIVIDER,
                width=1,
            )
            pill_bg = T.BLUE if is_m3 else (228, 233, 242)
            pill_fg = (255, 255, 255) if is_m3 else T.TEXT_STRONG
            dd.rounded_rectangle((bx + 12, dy + (rh - 32) // 2, bx + 12 + badge_w - 10, dy + (rh + 32) // 2), radius=8, fill=pill_bg)
            dd.text((bx + 12 + (badge_w - 10) / 2, dy + rh / 2), title_s, font=f_lv, fill=pill_fg, anchor="mm")

            sx = bx + badge_w + 12
            sp_rows = [("初始", lv.sp_init or "0"), ("消耗", lv.sp_cost or "0")]
            if lv.duration:
                dur = f"{lv.duration}s" if str(lv.duration).isdigit() else str(lv.duration)
                sp_rows.append(("持续", dur))
            sy = dy + (rh - len(sp_rows) * 19) // 2 + 2
            for lab, val in sp_rows:
                dd.text((sx, sy + 7), lab, font=f_sp_k, fill=T.TEXT_FAINT, anchor="lm")
                dd.text((sx + 34, sy + 7), str(val), font=f_sp_v, fill=T.BLUE if is_m3 else T.TEXT_STRONG, anchor="lm")
                sy += 19

            dx = sx + sp_w
            text_h = len(lines) * lh
            draw_lines(dd, dx, dy + max(10, (rh - text_h) // 2), lines, fd, lh)
            dy += rh + 10

        if prog_lines:
            dy += 2
            dd.rounded_rectangle((CARD_PAD, dy, INNER_W - CARD_PAD, dy + prog_h), radius=9, fill=(236, 243, 253))
            draw_lines(dd, CARD_PAD + 14, dy + 8, [[(ln, T.BLUE)] for ln in prog_lines], T.fonts().medium(13), 20)
            dy += prog_h + 6

        if not single and stages:
            dd.text((CARD_PAD, dy + 2), "专精材料消耗", font=T.fonts().bold(13), fill=T.TEXT_DIM, anchor="la")
            dy += 24
            col_gap = 12
            col_w = (inner - col_gap * (len(stages) - 1)) // len(stages)
            for ci, st in enumerate(stages):
                cx = CARD_PAD + ci * (col_w + col_gap)
                dd.rounded_rectangle((cx, dy, cx + col_w, dy + 90), radius=10, fill=SUB_BG, outline=T.DIVIDER, width=1)
                dd.text((cx + 12, dy + 10), f"专精 {['I', 'II', 'III'][ci] if ci < 3 else ci + 1}", font=T.fonts().bold(13), fill=T.TEXT_STRONG, anchor="la")
                _draw_mat_icons(detail_card, dd, cx + 12, dy + 36, [(m.name, m.qty) for m in st], assets, size=42, gap=7, per_row=6)

        body_cards.append(detail_card)

        # 单技能模式：专精材料单独成卡，更舒展
        if single and stages:
            mat_h = CARD_PAD + 36 + 96 + CARD_PAD
            mat_card = Image.new("RGBA", (INNER_W, mat_h), (0, 0, 0, 0))
            md = ImageDraw.Draw(mat_card)
            md.rounded_rectangle((0, 0, INNER_W - 1, mat_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
            my = CARD_PAD
            my += _card_header(md, CARD_PAD, my, "专精材料消耗", accent, f"{sk.name} · 专精 I / II / III")
            col_gap = 14
            col_w = (inner - col_gap * (len(stages) - 1)) // len(stages)
            for ci, st in enumerate(stages):
                cx = CARD_PAD + ci * (col_w + col_gap)
                md.rounded_rectangle((cx, my, cx + col_w, my + 92), radius=11, fill=SUB_BG, outline=T.DIVIDER, width=1)
                md.text((cx + 14, my + 12), f"专精 {['I', 'II', 'III'][ci] if ci < 3 else ci + 1}", font=T.fonts().bold(14), fill=T.TEXT_STRONG, anchor="la")
                _draw_mat_icons(mat_card, md, cx + 14, my + 38, [(m.name, m.qty) for m in st], assets, size=44, gap=8, per_row=6)
            body_cards.append(mat_card)

    footer_h = 40
    body_h = sum(c.height for c in body_cards) + CARD_GAP * max(0, len(body_cards) - 1)
    total_h = min(_MAX_CANVAS_H, MARGIN + hero.height + CARD_GAP + body_h + CARD_GAP + footer_h + MARGIN)
    content_bottom = total_h - MARGIN - footer_h - CARD_GAP
    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    try:
        d = ImageDraw.Draw(canvas)
        y = MARGIN
        canvas.alpha_composite(hero, (MARGIN, y))
        y += hero.height + CARD_GAP
        for c in body_cards:
            if y < content_bottom:
                crop_h = min(c.height, content_bottom - y)
                if crop_h < c.height:
                    cropped = c.crop((0, 0, c.width, crop_h))
                    try:
                        canvas.alpha_composite(cropped, (MARGIN, y))
                    finally:
                        cropped.close()
                else:
                    canvas.alpha_composite(c, (MARGIN, y))
            y += c.height + CARD_GAP

        fy = total_h - MARGIN - footer_h
        d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(228, 232, 240))
        ff = T.fonts().regular(12)
        d.text((MARGIN + 16, fy + footer_h / 2), ellipsize(note or "数据来源：PRTS 明日方舟 Wiki（prts.wiki） · 技能专卡", ff, 560), font=ff, fill=T.TEXT_DIM, anchor="lm")
        d.text((WIDTH - MARGIN - 16, fy + footer_h / 2), ellipsize(f"{op.name} · {sk0.name if single else f'全部 {len(selected)} 个技能'}", ff, 420), font=ff, fill=T.TEXT_DIM, anchor="rm")
        return canvas.convert("RGB")
    finally:
        _close_images([hero, canvas, *body_cards])


def render_module_card(
    op,
    module_index: Optional[int] = None,
    assets: Optional[Assets] = None,
    note: str = "",
) -> Image.Image:
    """渲染干员模组专卡（支持指定单个模组或展示全部可升级模组）。"""
    assets = assets or Assets()
    accent = _accent_for(op)
    valid_mods = [
        m for m in (op.modules or [])
        if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
    ]
    if not valid_mods:
        return render_operator(op, assets=assets, note=note)

    if module_index is not None and 0 <= module_index < len(valid_mods):
        selected = [valid_mods[module_index]]
    else:
        selected = valid_mods

    single = len(selected) == 1
    m0 = selected[0]
    hero_pills: List[Tuple[str, Color, Color]] = []
    if single:
        if m0.type_label:
            hero_pills.append((m0.type_label, (56, 48, 96), (206, 198, 255)))
        if m0.unlock_level:
            hero_pills.append((f"解锁条件：精英2 {m0.unlock_level}级", HERO_PANEL, HERO_SUB))
    else:
        for m in selected:
            if m.type_label:
                hero_pills.append((m.type_label, (56, 48, 96), (206, 198, 255)))

    mod_hero_icon = _fetch_module_icon(assets, m0.name, getattr(m0, "icon", "")) if single else None
    hero = _render_compact_hero(
        op,
        assets,
        watermark="MODULE FILE",
        title=m0.name if single else f"{op.name} · 模组档案",
        subtitle=(f"{op.name}（{op.name_en.upper()}） · 干员模组详情" if op.name_en else f"{op.name} · 干员模组详情"),
        pills=hero_pills,
        icon=mod_hero_icon,
    )

    inner = INNER_W - CARD_PAD * 2
    fd = T.fonts().regular(14)
    lh = 22
    mod_cards: List[Image.Image] = []

    for m in selected:
        # 1) 三级白值加成
        stage_texts: List[str] = []
        for s in m.stage_stats[:3]:
            items = []
            for k, lab in (("hp", "生命"), ("atk", "攻击"), ("def", "防御"), ("res", "法抗")):
                if s.get(k):
                    items.append(f"{lab} +{s[k]}")
            stage_texts.append("  ·  ".join(items) if items else "—")
        while len(stage_texts) < 3:
            stage_texts.append("—")

        # 2) 特性追加
        trait_lines = (
            wrap_runs(highlight_numbers(clean_desc(m.trait), T.TEXT, T.BLUE), fd, inner - 32)
            if m.trait
            else []
        )
        # 3) 2/3 级天赋强化
        talent_blocks = []
        for ti, t in enumerate(m.talent_updates):
            lines = wrap_runs(highlight_numbers(clean_desc(t).replace("\n", " "), T.TEXT, T.BLUE), fd, inner - 32)
            talent_blocks.append((f"Stage {ti + 2} 天赋强化", lines))
        # 4) 解锁任务
        task_lines = [wrap_plain(f"{i + 1}. {clean_desc(t)}", T.fonts().regular(13), inner - 32) for i, t in enumerate(m.tasks or [])]
        # 5) 升级材料
        mat_stages = [g for g in (m.materials or []) if g]

        # 计算总高
        ch = CARD_PAD + 56 + 64 + 12
        if trait_lines:
            ch += 30 + len(trait_lines) * lh + 14
        for _, lines in talent_blocks:
            ch += 30 + len(lines) * lh + 14
        if task_lines:
            ch += 28 + sum(len(tl) * 20 for tl in task_lines) + 14
        if mat_stages:
            ch += 28 + 94 + 8
        ch = min(_MAX_SUBCARD_H, max(60, ch + CARD_PAD))

        card = Image.new("RGBA", (INNER_W, ch), (0, 0, 0, 0))
        cd = ImageDraw.Draw(card)
        cd.rounded_rectangle((0, 0, INNER_W - 1, ch - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        cy = CARD_PAD
        sub_label = m.type_label or ""
        if m.unlock_level:
            sub_label = f"{sub_label} · 精英2 {m.unlock_level}级解锁" if sub_label else f"精英2 {m.unlock_level}级解锁"
        has_mimg = _draw_module_thumb(
            card, cd, CARD_PAD, cy, m.name, assets, size=46, radius=10, icon_id=getattr(m, "icon", "")
        )
        if has_mimg:
            m_max_w = INNER_W - CARD_PAD * 2 - 64
            cd.text((CARD_PAD + 58, cy + 4), ellipsize(m.name, T.fonts().title(21), m_max_w), font=T.fonts().title(21), fill=T.TITLE, anchor="la")
            if sub_label:
                cd.text((CARD_PAD + 58, cy + 31), ellipsize(sub_label, T.fonts().regular(12), m_max_w), font=T.fonts().regular(12), fill=T.TEXT_FAINT, anchor="la")
            cy += 56
        else:
            cy += _card_header(cd, CARD_PAD, cy, ellipsize(m.name, T.fonts().title(20), 460), accent, ellipsize(sub_label, T.fonts().regular(12), 420)) + 16

        # 三级白值对比条
        col_gap = 12
        cw = (inner - col_gap * 2) // 3
        for si in range(3):
            cx = CARD_PAD + si * (cw + col_gap)
            is_s3 = si == 2
            cd.rounded_rectangle(
                (cx, cy, cx + cw, cy + 56),
                radius=10,
                fill=HI_ROW_BG if is_s3 else SUB_BG,
                outline=(176, 204, 245) if is_s3 else T.DIVIDER,
                width=1,
            )
            cd.text((cx + cw / 2, cy + 16), f"Stage {si + 1}", font=T.fonts().bold(12), fill=T.BLUE if is_s3 else T.TEXT_FAINT, anchor="mm")
            cd.text(
                (cx + cw / 2, cy + 39),
                ellipsize(stage_texts[si], T.fonts().bold(14), cw - 16),
                font=T.fonts().bold(14),
                fill=T.TEXT_STRONG if is_s3 else T.TEXT,
                anchor="mm",
            )
        cy += 68

        # 特性追加
        if trait_lines:
            bh = 26 + len(trait_lines) * lh + 10
            cd.rounded_rectangle((CARD_PAD, cy, INNER_W - CARD_PAD, cy + bh), radius=10, fill=SUB_BG)
            cd.text((CARD_PAD + 14, cy + 9), "特性追加 / 更新", font=T.fonts().bold(13), fill=T.ACCENT, anchor="la")
            draw_lines(cd, CARD_PAD + 14, cy + 30, trait_lines, fd, lh)
            cy += bh + 10

        # 天赋强化
        for label, lines in talent_blocks:
            bh = 26 + len(lines) * lh + 10
            cd.rounded_rectangle((CARD_PAD, cy, INNER_W - CARD_PAD, cy + bh), radius=10, fill=SUB_BG)
            cd.text((CARD_PAD + 14, cy + 9), label, font=T.fonts().bold(13), fill=T.BLUE, anchor="la")
            draw_lines(cd, CARD_PAD + 14, cy + 30, lines, fd, lh)
            cy += bh + 10

        # 模组解锁任务
        if task_lines:
            bh = 24 + sum(len(tl) * 20 for tl in task_lines) + 10
            cd.rounded_rectangle((CARD_PAD, cy, INNER_W - CARD_PAD, cy + bh), radius=10, fill=SUB_BG)
            cd.text((CARD_PAD + 14, cy + 8), "解锁任务", font=T.fonts().bold(13), fill=T.TEXT_DIM, anchor="la")
            ty = cy + 28
            for tl in task_lines:
                draw_lines(cd, CARD_PAD + 14, ty, [[(ln, T.TEXT_DIM)] for ln in tl], T.fonts().regular(13), 20)
                ty += len(tl) * 20
            cy += bh + 10

        # 升级材料（横向三栏）
        if mat_stages:
            cd.text((CARD_PAD, cy + 4), "升级材料", font=T.fonts().bold(13), fill=T.TEXT_DIM, anchor="la")
            cy += 24
            m_gap = 12
            mw = (inner - m_gap * (len(mat_stages) - 1)) // len(mat_stages)
            for gi, grp in enumerate(mat_stages):
                mx = CARD_PAD + gi * (mw + m_gap)
                cd.rounded_rectangle((mx, cy, mx + mw, cy + 90), radius=10, fill=SUB_BG, outline=T.DIVIDER, width=1)
                cd.text((mx + 12, cy + 10), f"Stage {gi + 1}", font=T.fonts().bold(13), fill=T.TEXT_STRONG, anchor="la")
                _draw_mat_icons(card, cd, mx + 12, cy + 36, [(x.name, x.qty) for x in grp], assets, size=42, gap=7, per_row=6)

        mod_cards.append(card)

    footer_h = 40
    body_h = sum(c.height for c in mod_cards) + CARD_GAP * max(0, len(mod_cards) - 1)
    total_h = min(_MAX_CANVAS_H, MARGIN + hero.height + CARD_GAP + body_h + CARD_GAP + footer_h + MARGIN)
    content_bottom = total_h - MARGIN - footer_h - CARD_GAP
    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    try:
        d = ImageDraw.Draw(canvas)
        y = MARGIN
        canvas.alpha_composite(hero, (MARGIN, y))
        y += hero.height + CARD_GAP
        for c in mod_cards:
            if y < content_bottom:
                crop_h = min(c.height, content_bottom - y)
                if crop_h < c.height:
                    cropped = c.crop((0, 0, c.width, crop_h))
                    try:
                        canvas.alpha_composite(cropped, (MARGIN, y))
                    finally:
                        cropped.close()
                else:
                    canvas.alpha_composite(c, (MARGIN, y))
            y += c.height + CARD_GAP

        fy = total_h - MARGIN - footer_h
        d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(228, 232, 240))
        ff = T.fonts().regular(12)
        d.text((MARGIN + 16, fy + footer_h / 2), ellipsize(note or "数据来源：PRTS 明日方舟 Wiki（prts.wiki） · 模组专卡", ff, 560), font=ff, fill=T.TEXT_DIM, anchor="lm")
        d.text((WIDTH - MARGIN - 16, fy + footer_h / 2), ellipsize(f"{op.name} · {m0.name if single else f'共 {len(selected)} 套模组'}", ff, 420), font=ff, fill=T.TEXT_DIM, anchor="rm")
        return canvas.convert("RGB")
    finally:
        _close_images([hero, canvas, *mod_cards])
