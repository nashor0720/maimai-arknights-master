"""从明日方舟「公开招募」界面截图里读出当前 5 个候选标签（无论是否被勾选）。

宿主环境里没有可用的 OCR 引擎（cv2 / paddleocr / rapidocr / tesseract 全都没有），
所以这里不做文字识别，而是做**字形模板匹配**：

1. 对未勾选按钮（深灰底白字 / 深灰底金字），用局部亮度对比度与金色掩码抠出亮字；
2. 对已勾选按钮（亮蓝底白字 / 资深与高资的亮黄底深黑字），按按钮饱和底色定位按钮区域，
   分别用红通道差异（蓝底白字）和反色暗字阈值（黄底黑字）抠出文字，避免受面板白底光晕干扰；
3. 把抠出来的字按高度归一化成二值图，与 Noto Sans SC 渲染的候选标签模板逐一做归一化互相关；
4. 取相关系数最高、且与次优有明显差距的那个标签。

明日方舟的中文用的是 Source Han Sans，与 Noto Sans SC 同源，字形几乎一致，
所以这条路子在 720p / 1080p / 平板 / 手机截图缩放与勾选高亮下都稳。
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover - 缺包保护：避免顶层硬导入拖垮整个插件加载
    np = None  # type: ignore[assignment]
from PIL import Image, ImageFilter, PngImagePlugin

from . import theme as T
from .recruit import TAGS

_LOG = logging.getLogger(__name__)
_WARNED_NO_NUMPY = False

try:
    if getattr(PngImagePlugin, "MAX_TEXT_MEMORY", 64 * 1024 * 1024) > 4 * 1024 * 1024:
        PngImagePlugin.MAX_TEXT_MEMORY = 4 * 1024 * 1024
    if getattr(Image, "MAX_IMAGE_PIXELS", None) is None or Image.MAX_IMAGE_PIXELS > 32_000_000:
        Image.MAX_IMAGE_PIXELS = 32_000_000
except Exception:
    pass

# 截图上的文案 -> 规范标签（游戏里职业类标签带「干员」后缀）
UI_LABELS: Dict[str, str] = {
    "先锋干员": "先锋",
    "近卫干员": "近卫",
    "重装干员": "重装",
    "狙击干员": "狙击",
    "术师干员": "术师",
    "医疗干员": "医疗",
    "辅助干员": "辅助",
    "特种干员": "特种",
    "近战位": "近战位",
    "远程位": "远程位",
    "输出": "输出",
    "生存": "生存",
    "防护": "防护",
    "治疗": "治疗",
    "支援": "支援",
    "群攻": "群攻",
    "减速": "减速",
    "控场": "控场",
    "爆发": "爆发",
    "削弱": "削弱",
    "位移": "位移",
    "召唤": "召唤",
    "快速复活": "快速复活",
    "费用回复": "费用回复",
    "支援机械": "支援机械",
    "元素": "元素",
    "新手": "新手",
    "资深干员": "资深干员",
    "高级资深干员": "高级资深干员",
}

# 只保留 recruit.TAGS 里存在的（避免模板里有、算法里没有的孤儿标签）
UI_LABELS = {k: v for k, v in UI_LABELS.items() if v in TAGS}

_NORM_H = 40          # 文字归一化后的高度
_MIN_SCORE = 0.45     # 最佳匹配的最低相关系数
_MIN_MARGIN = 0.10    # 与次优的最小差距（区分标签主要靠这个，不靠绝对分）
_MAX_IMAGE_BYTES = 12 * 1024 * 1024   # 单张待识别原图字节上限（与入口 8MB 构成双重兜底）
_MAX_IMAGE_PIXELS = 16_000_000        # 16MP 像素上限，防止超大 PNG/JPEG 解压炸弹 OOM
_MAX_IMAGE_DIM = 4096                 # 单边像素上限，拦住极端细长图并控制解码峰值内存
_MAX_RUNS = 100_000                   # 连通域行游程上限，防棋盘格/高频噪点 CPU DoS
_MAX_RAW_COMPONENTS = 1500            # 原始连通域上限
_MAX_CANDIDATE_BOXES = 64             # 单图至多评估的候选框总数
_MAX_COLOR_CANDIDATES = 32            # 单色彩通道至多评估的候选框数
_SCAN_TIME_BUDGET_SEC = 4.0           # 单次识图内部 CPU 预算（避免超时后后台线程被永久钉死）
_SCAN_SEM_TIMEOUT_SEC = 2.5           # 识图并发信号量等待上限，防止上游 wait_for 超时后线程长期堆积
_TEMPLATES_MAX = 128
_STRETCH_CACHE_MAX = 256

_SCAN_LOCK = threading.Lock()
_SCAN_SEM = threading.BoundedSemaphore(2)
_TEMPLATES: "OrderedDict[str, Any]" = OrderedDict()
_STRETCH_CACHE: "OrderedDict[Tuple[str, int], Any]" = OrderedDict()
_CACHE_MAX = 16


class ScanError(Exception):
    """图片读不出来 / 完全找不到按钮时抛出。"""


class ScanUnavailable(ScanError):
    """运行环境缺少可选依赖（如 numpy）导致公招识图不可用。"""


def _font(size: int = 64):
    # 游戏 UI 是中等偏粗的思源黑体，600 字重最接近（复用 theme.fonts() 统一字体发现）
    return T.fonts().get(size, 600)


def _mask_from_text(text: str) -> np.ndarray:
    """把一段文字渲染成白字黑底二值图，并裁到文字外框。"""
    font = _font(64)
    canvas = Image.new("L", (64 * (len(text) + 2), 160), 0)
    from PIL import ImageDraw

    ImageDraw.Draw(canvas).text((32, 32), text, fill=255, font=font)
    arr = np.asarray(canvas, dtype=np.uint8)
    ys, xs = np.nonzero(arr > 96)
    if len(ys) == 0:
        return np.zeros((1, 1), dtype=bool)
    return arr[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1] > 96


def template(text: str) -> np.ndarray:
    """取（并缓存）某个标签的归一化模板（有界 LRU，防外部调用无限增长）。"""
    with _SCAN_LOCK:
        hit = _TEMPLATES.get(text)
        if hit is not None:
            _TEMPLATES.move_to_end(text)
            return hit
    mask = _mask_from_text(text)
    norm = _normalize(mask)
    with _SCAN_LOCK:
        _TEMPLATES[text] = norm
        _TEMPLATES.move_to_end(text)
        while len(_TEMPLATES) > _TEMPLATES_MAX:
            _TEMPLATES.popitem(last=False)
    return norm


def _template_stretched(name: str, stretch: int) -> np.ndarray:
    """按 (标签名, 目标宽) 缓存拉伸后的模板，避免候选匹配循环反复做 PIL LANCZOS 缩放。"""
    key = (name, stretch)
    with _SCAN_LOCK:
        hit = _STRETCH_CACHE.get(key)
        if hit is not None:
            _STRETCH_CACHE.move_to_end(key)
            return hit
    stretched = _stretch(template(name), stretch)
    with _SCAN_LOCK:
        _STRETCH_CACHE[key] = stretched
        _STRETCH_CACHE.move_to_end(key)
        while len(_STRETCH_CACHE) > _STRETCH_CACHE_MAX:
            _STRETCH_CACHE.popitem(last=False)
    return stretched


def _normalize(mask: np.ndarray) -> np.ndarray:
    """把文字二值图按高度缩放到 _NORM_H，保持宽高比。"""
    if mask.size == 0:
        return np.zeros((_NORM_H, 1), dtype=bool)
    h, w = mask.shape
    if h == 0 or w == 0:
        return np.zeros((_NORM_H, 1), dtype=bool)
    new_h, new_w = _NORM_H, max(1, int(round(w * _NORM_H / h)))
    img = Image.fromarray((mask.astype(np.uint8)) * 255)
    img = img.resize((new_w, new_h), Image.LANCZOS)
    return np.asarray(img, dtype=np.uint8) > 128


def _correlate(a: np.ndarray, b: np.ndarray) -> float:
    """两张同尺寸二值图的归一化互相关（允许 ±2px 横向平移）。"""
    best = -1.0
    width = a.shape[1] + 4
    A = np.zeros((_NORM_H, width), dtype=np.float32)
    A[:, 2 : 2 + a.shape[1]] = a
    for shift in range(0, 5):
        B = np.zeros((_NORM_H, width), dtype=np.float32)
        B[:, shift : shift + b.shape[1]] = b
        c = A - A.mean()
        d = B - B.mean()
        denom = float(np.sqrt((c * c).sum() * (d * d).sum()))
        if denom <= 0:
            continue
        best = max(best, float((c * d).sum() / denom))
    return best


def _stretch(mask: np.ndarray, width: int) -> np.ndarray:
    """把二值图拉伸到 (width, _NORM_H)。"""
    if mask.size == 0:
        return np.zeros((_NORM_H, width), dtype=bool)
    img = Image.fromarray(mask.astype(np.uint8) * 255)
    img = img.resize((width, _NORM_H), Image.LANCZOS)
    return np.asarray(img, dtype=np.uint8) > 128


def _components(
    mask: np.ndarray,
    *,
    max_runs: int = _MAX_RUNS,
    max_boxes: int = _MAX_RAW_COMPONENTS,
) -> List[Tuple[int, int, int, int]]:
    """行游程 + 并查集做连通域，返回 (x0, y0, x1, y1) 列表。

    纯 numpy + 标准库实现，不依赖 cv2/scipy。只要相邻两行的游程有横向重叠就并到一起，
    所以字形残缺、上下不等宽也不会被拆散。带游程与连通域数量硬上限以防畸形图 CPU DoS。
    """
    h, _w = mask.shape
    runs: List[Tuple[int, int, int]] = []          # (y, start, end)
    row_ranges: List[Tuple[int, int]] = []          # 每行在 runs 里的下标区间
    for y in range(h):
        row = mask[y]
        if not row.any():
            row_ranges.append((len(runs), len(runs)))
            continue
        begin = len(runs)
        diff = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
        starts = np.flatnonzero(diff == 1)
        ends = np.flatnonzero(diff == -1)
        if len(runs) + len(starts) > max_runs:
            return []
        for s, e in zip(starts, ends, strict=True):
            runs.append((y, int(s), int(e)))
        row_ranges.append((begin, len(runs)))

    parent = list(range(len(runs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for y in range(1, h):
        prev_begin, prev_end = row_ranges[y - 1]
        cur_begin, cur_end = row_ranges[y]
        if prev_begin == prev_end or cur_begin == cur_end:
            continue
        j = prev_begin
        for i in range(cur_begin, cur_end):
            _, cs, ce = runs[i]
            while j < prev_end and runs[j][2] <= cs:
                j += 1
            k = j
            while k < prev_end and runs[k][1] < ce:
                union(i, k)
                k += 1

    boxes: Dict[int, List[int]] = {}
    for i, (y, s, e) in enumerate(runs):
        root = find(i)
        box = boxes.get(root)
        if box is None:
            if len(boxes) >= max_boxes:
                return []
            boxes[root] = [s, y, e, y + 1]
        else:
            box[0] = min(box[0], s)
            box[1] = min(box[1], y)
            box[2] = max(box[2], e)
            box[3] = max(box[3], y + 1)
    return [(b[0], b[1], b[2], b[3]) for b in boxes.values()]


def _box_mean(arr: np.ndarray, k: int) -> np.ndarray:
    """(2k+1)² 窗口内的均值，用两个方向的前缀和实现（用于局部对比度二值化）。"""
    a = np.asarray(arr, dtype=np.float64)
    h, w = a.shape
    y0 = np.clip(np.arange(h) - k, 0, h)
    y1 = np.clip(np.arange(h) + k + 1, 0, h)
    x0 = np.clip(np.arange(w) - k, 0, w)
    x1 = np.clip(np.arange(w) + k + 1, 0, w)
    rows = np.zeros((h + 1, w), dtype=np.float64)
    np.cumsum(a, axis=0, out=rows[1:])
    band = rows[y1] - rows[y0]
    cols = np.zeros((h, w + 1), dtype=np.float64)
    np.cumsum(band, axis=1, out=cols[:, 1:])
    total = cols[:, x1] - cols[:, x0]
    area = ((y1 - y0)[:, None] * (x1 - x0)[None, :]).astype(np.float64)
    return total / np.maximum(area, 1)


def _dilate(mask: np.ndarray, rx: int, ry: int) -> np.ndarray:
    """矩形核膨胀（先横后纵），把同一行文字粘成一个整体。"""
    out = mask
    if rx > 0:
        pad = np.pad(out, ((0, 0), (rx, rx)), constant_values=False)
        acc = np.zeros_like(out)
        for k in range(2 * rx + 1):
            acc |= pad[:, k : k + out.shape[1]]
        out = acc
    if ry > 0:
        pad = np.pad(out, ((ry, ry), (0, 0)), constant_values=False)
        acc = np.zeros_like(out)
        for k in range(2 * ry + 1):
            acc |= pad[k : k + out.shape[0], :]
        out = acc
    return out


def _segments(mask: np.ndarray, box: Tuple[int, int, int, int], min_gap: int) -> List[Tuple[int, int, int, int]]:
    """把一个很宽的连通域按「空列」切成若干段（相临标签被连成一片时用）。

    切之前先把「几乎占满整行」的亮行清掉——那种行通常是面板分隔线或按钮描边，
    留着会让所有列都算「有内容」，导致切不开。
    """
    x0, y0, x1, y1 = box
    crop = mask[y0:y1, x0:x1].copy()
    if crop.size == 0:
        return [box]
    h, w = crop.shape
    if h > 6 and w > 6:
        crop[crop.sum(axis=1) > w * 0.8, :] = False
    cols = crop.any(axis=0)
    if not cols.any():
        return [box]
    out: List[Tuple[int, int, int, int]] = []
    start: Optional[int] = None
    gap = 0
    for i, filled in enumerate(cols):
        if filled:
            if start is None:
                start = i
            gap = 0
            end = i + 1
            continue
        if start is None:
            continue
        gap += 1
        if gap >= min_gap:
            out.append((x0 + start, y0, x0 + end, y1))
            start = None
            gap = 0
    if start is not None:
        out.append((x0 + start, y0, x0 + end, y1))
    return out or [box]


def _strip_frame(crop: np.ndarray) -> np.ndarray:
    """去掉按钮的描边框：只清裁剪块**最外圈**几乎全亮的行列。

    注意不能对整幅图清「全亮行/列」——汉字里的长横、长竖本身就是满行满列，
    那样会把「卫」「干」这类字的笔画一起抹掉。
    """
    if crop.size == 0:
        return crop
    h, w = crop.shape
    if h < 6 or w < 6:
        return crop
    out = crop.copy()
    k = max(2, int(min(h, w) * 0.08))
    for i in list(range(k)) + list(range(max(0, h - k), h)):
        if out[i].sum() > w * 0.85:
            out[i, :] = False
    for j in list(range(k)) + list(range(max(0, w - k), w)):
        if out[:, j].sum() > h * 0.85:
            out[:, j] = False
    return out


def _text_mask_box(
    crop: np.ndarray,
    inset_x: int,
    inset_y: int,
    *,
    strip_frame: bool = False,
) -> Optional[Tuple[np.ndarray, Tuple[int, int, int, int]]]:
    """裁剪按钮内的文字二值图并返回 ``(文字掩码, 相对 crop 的紧边界框)``。"""
    if crop.size == 0:
        return None
    src = _strip_frame(crop) if strip_frame else crop
    h, w = src.shape
    ix = max(0, min(inset_x, w // 6))
    iy = max(0, min(inset_y, h // 6))
    inner = src[iy : h - iy, ix : w - ix]
    if inner.size == 0 or inner.sum() < 24:
        return None
    ys, xs = np.nonzero(inner)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    if y1 - y0 < 6:
        return None
    return inner[y0:y1, x0:x1], (ix + x0, iy + y0, ix + x1, iy + y1)


def _text_mask(crop: np.ndarray, inset: int) -> Optional[np.ndarray]:
    """裁剪按钮内的白字（`crop` 已经是「前景文字」布尔图）。"""
    res = _text_mask_box(crop, inset, inset)
    return res[0] if res is not None else None


def _match_variants(
    variants: Sequence[np.ndarray],
    names: Sequence[str],
    *,
    inset_x: int,
    inset_y: int,
    strip_frame: bool = False,
    deadline: Optional[float] = None,
) -> Tuple[float, str, float, float, Optional[Tuple[int, int, int, int]]]:
    """对同一候选区域的多组二值掩码做模板匹配，返回最优命中详情。"""
    best_score, best_name, second = -1.0, "", 0.0
    best_probe_ratio = 0.0
    best_local_box: Optional[Tuple[int, int, int, int]] = None
    for variant in variants:
        if deadline is not None and time.monotonic() > deadline:
            break
        res = _text_mask_box(variant, inset_x, inset_y, strip_frame=strip_frame)
        if res is None:
            continue
        mask, local_box = res
        probe = _normalize(mask)
        if probe.shape[1] < 12:
            continue
        # 把探测图拉伸到「候选标签的字数宽度」再比对：
        # 字数对得上的那个候选几乎不需要形变，得分会明显高于其它候选。
        probe_ratio = probe.shape[1] / max(1, probe.shape[0])
        scored: List[Tuple[float, str]] = []
        probe_stretched_by_w: Dict[int, np.ndarray] = {}
        for name in names:
            cells = len(name)
            if abs(probe_ratio - cells * 1.12) > cells * 0.42:
                continue
            stretch = max(8, int(round(_NORM_H * cells * 1.06)))
            p_st = probe_stretched_by_w.get(stretch)
            if p_st is None:
                p_st = _stretch(probe, stretch)
                probe_stretched_by_w[stretch] = p_st
            scored.append((_correlate(p_st, _template_stretched(name, stretch)), name))
        if not scored:
            continue
        scored.sort(reverse=True)
        score, name = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        if score > best_score:
            best_score, best_name, second = score, name, runner_up
            best_probe_ratio = probe_ratio
            best_local_box = local_box
    return best_score, best_name, second, best_probe_ratio, best_local_box


def _scan_selected_buttons(
    color_mask: np.ndarray,
    *,
    kind: str,
    raw: np.ndarray,
    local_mean: np.ndarray,
    red: np.ndarray,
    names: Sequence[str],
    found: Dict[str, float],
    found_boxes: Dict[str, Tuple[int, int, int, int]],
    found_colored: Dict[str, bool],
    uncertain: Dict[str, float],
    deadline: Optional[float] = None,
    debug: bool = False,
) -> None:
    """识别已被勾选高亮的标签按钮：

    - ``kind == "yellow"``：已勾选的「高级资深干员 / 资深干员」（亮黄底 + 深黑字，极性与常规按钮相反）；
    - ``kind == "blue"``：已勾选的普通标签（亮蓝底 + 白字，借助红通道高对比度避免受外侧白底光晕干扰）。
    """
    if not color_mask.any():
        return
    if deadline is not None and time.monotonic() > deadline:
        return
    height, width = raw.shape
    # 轻微膨胀桥接可能被致密字形切开的底色（约 0.2% 尺寸，远小于相邻按钮 1.7% 的间距）
    dilated = _dilate(
        color_mask,
        rx=max(1, int(width * 0.002)),
        ry=max(1, int(height * 0.002)),
    )
    evaluated = 0
    for comp in _components(dilated):
        if evaluated >= _MAX_COLOR_CANDIDATES:
            break
        if deadline is not None and time.monotonic() > deadline:
            break
        cx0, cy0, cx1, cy1 = comp
        cw, ch = cx1 - cx0, cy1 - cy0
        if ch < height * 0.024 or ch > height * 0.35:
            continue
        if cw < width * 0.04 or cw > width * 0.35:
            continue
        if cw / max(1, ch) < 1.75 or cw / max(1, ch) > 6.2:
            continue

        # 退回原始颜色像素的紧边界，剔除膨胀带来的外部 1~2px 面板边
        sub_mask = color_mask[cy0:cy1, cx0:cx1]
        ys, xs = np.nonzero(sub_mask)
        if xs.size == 0:
            continue
        x0, x1 = cx0 + int(xs.min()), cx0 + int(xs.max()) + 1
        y0, y1 = cy0 + int(ys.min()), cy0 + int(ys.max()) + 1
        bw, bh = x1 - x0, y1 - y0
        if bh < height * 0.024 or bw < width * 0.04:
            continue
        ar = bw / max(1, bh)
        # 真实公招标签按钮宽高比约 3.1~3.2；1.8 下限可自然滤掉上方 3★~6★ 方形角标（~1.7）
        if ar < 1.8 or ar > 6.0:
            continue
        btn_mask = color_mask[y0:y1, x0:x1]
        # 实心底色按钮覆盖率通常 60%~92%；未勾选金字按钮仅 9%~15%，自然区分不误入
        if float(btn_mask.mean()) < 0.45:
            continue
        evaluated += 1

        crop_raw = raw[y0:y1, x0:x1]
        crop_lm = local_mean[y0:y1, x0:x1]
        if kind == "yellow":
            bg_med = float(np.median(crop_raw[btn_mask]))
            variants = (
                crop_raw < bg_med - max(35.0, bg_med * 0.24),
                crop_raw < bg_med - max(55.0, bg_med * 0.36),
                (crop_lm - crop_raw > 26.0) & (crop_raw < bg_med * 0.78),
                (~btn_mask) & (crop_raw < bg_med * 0.72),
            )
        else:
            crop_red = red[y0:y1, x0:x1].astype(np.float64)
            bg_r = float(np.median(crop_red[btn_mask]))
            bg_g = float(np.median(crop_raw[btn_mask]))
            variants = (
                (crop_red - bg_r > max(42.0, (255.0 - bg_r) * 0.22)) & (crop_raw > bg_g + 18.0),
                (crop_red - bg_r > max(68.0, (255.0 - bg_r) * 0.36)) & (crop_raw > bg_g + 28.0),
                (crop_raw - crop_lm > 22.0) & (crop_raw > bg_g + 18.0),
                (~btn_mask) & (crop_raw > bg_g + 35.0),
            )

        # 6 字「高级资深干员」左右留白极窄（平板端仅 ~3% 按钮宽），横向内缩必须克制
        inset_x = max(1, int(bw * 0.025))
        inset_y = max(2, int(bh * 0.10))
        best_score, best_name, second, best_probe_ratio, local_box = _match_variants(
            variants,
            names,
            inset_x=inset_x,
            inset_y=inset_y,
            strip_frame=True,
            deadline=deadline,
        )
        if best_score < _MIN_SCORE or best_score - second < _MIN_MARGIN:
            if best_name and best_score >= 0.36 and best_score - second >= 0.04:
                cand_tag = UI_LABELS[best_name]
                uncertain[cand_tag] = max(uncertain.get(cand_tag, 0.0), best_score)
            if debug:
                print(
                    f"  [skip:{kind}] {(x0, y0, x1, y1)} r={best_probe_ratio:.2f} "
                    f"best={best_name}:{best_score:.3f} second={second:.3f}"
                )
            continue
        tag = UI_LABELS[best_name]
        text_box = (
            (x0 + local_box[0], y0 + local_box[1], x0 + local_box[2], y0 + local_box[3])
            if local_box is not None
            else (x0, y0, x1, y1)
        )
        if best_score >= found.get(tag, -1.0):
            found[tag] = best_score
            found_boxes[tag] = text_box
            found_colored[tag] = True
        if debug:
            print(
                f"  [hit :{kind}] {best_name} -> {tag}  score={best_score:.3f} "
                f"margin={best_score - second:.3f} box={text_box}"
            )


def _check_source_size(source: bytes | bytearray | memoryview | str | os.PathLike | Image.Image) -> None:
    """在哈希与解码前先拦截超体积输入（兼容 bytes 与磁盘文件路径）。"""
    if isinstance(source, (bytes, bytearray, memoryview)):
        if len(source) > _MAX_IMAGE_BYTES:
            raise ScanError(f"图片体积过大（{len(source) // (1024 * 1024)} MB）")
    elif isinstance(source, (str, os.PathLike)):
        try:
            st = os.stat(source)
        except OSError:
            return
        if st.st_size > _MAX_IMAGE_BYTES:
            raise ScanError(f"图片体积过大（{st.st_size // (1024 * 1024)} MB）")


def _apply_exif_orientation(im: Image.Image, orientation: int) -> Image.Image:
    """仅对已缩小的图像按 EXIF Orientation 旋转/翻转，避免全分辨率 3 倍内存拷贝。"""
    t = getattr(Image, "Transpose", Image)
    if orientation == 2:
        return im.transpose(t.FLIP_LEFT_RIGHT)
    if orientation == 3:
        return im.transpose(t.ROTATE_180)
    if orientation == 4:
        return im.transpose(t.FLIP_TOP_BOTTOM)
    if orientation == 5:
        return im.transpose(t.TRANSPOSE)
    if orientation == 6:
        return im.transpose(t.ROTATE_270)
    if orientation == 7:
        return im.transpose(t.TRANSVERSE)
    if orientation == 8:
        return im.transpose(t.ROTATE_90)
    return im


def _cache_key(source: bytes | str | os.PathLike | Image.Image) -> Optional[str]:
    """同一条消息里 has_recruit_ui + recruit_scan_card 会各调一次，用这个做去重键。"""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return "b:" + hashlib.sha1(bytes(source), usedforsecurity=False).hexdigest()
    if isinstance(source, (str, os.PathLike)):
        p = os.fspath(source)
        try:
            stat = os.stat(p)
        except OSError:
            return None
        return f"p:{p}:{stat.st_mtime_ns}:{stat.st_size}"
    return None


_DETAIL_CACHE: "OrderedDict[str, Tuple[List[str], List[str], bool]]" = OrderedDict()


def read_tags_detail(
    source: bytes | str | os.PathLike | Image.Image, debug: bool = False
) -> Tuple[List[str], List[str], bool]:
    """返回 ``(已确认标签列表, 低置信度疑似标签列表, 是否符合公招按钮版式)``。"""
    global _WARNED_NO_NUMPY
    if np is None:
        if not _WARNED_NO_NUMPY:
            _WARNED_NO_NUMPY = True
            _LOG.warning("公招截图识别不可用：当前 Python 环境未安装 numpy（请执行 pip install numpy）。")
        raise ScanUnavailable("当前 Python 环境未安装 numpy，无法进行公开招募截图识别。")
    _check_source_size(source)
    key = None if debug else _cache_key(source)
    if key is not None:
        with _SCAN_LOCK:
            if key in _DETAIL_CACHE:
                _DETAIL_CACHE.move_to_end(key)
                tags, uncertain, ui_ok = _DETAIL_CACHE[key]
                return list(tags), list(uncertain), ui_ok
    acquired = _SCAN_SEM.acquire(timeout=_SCAN_SEM_TIMEOUT_SEC)
    if not acquired:
        _LOG.debug("公招识图并发队列繁忙（等待 >%.1fs），跳过本张截图", _SCAN_SEM_TIMEOUT_SEC)
        return [], [], False
    try:
        tags, uncertain, ui_ok = _read_tags_uncached(source, debug)
    except (ScanError, ScanUnavailable):
        raise
    except RuntimeError as exc:
        raise ScanUnavailable(str(exc)) from exc
    finally:
        _SCAN_SEM.release()
    if key is not None:
        with _SCAN_LOCK:
            _DETAIL_CACHE[key] = (list(tags), list(uncertain), ui_ok)
            _DETAIL_CACHE.move_to_end(key)
            while len(_DETAIL_CACHE) > _CACHE_MAX:
                _DETAIL_CACHE.popitem(last=False)
    return tags, uncertain, ui_ok


def read_tags(source: bytes | str | os.PathLike | Image.Image, debug: bool = False) -> List[str]:
    """从公招界面截图里读出已选标签（规范化后的 TAGS 名称）。"""
    tags, _uncertain, _ui_ok = read_tags_detail(source, debug=debug)
    return tags


def _read_tags_uncached(
    source: bytes | str | os.PathLike | Image.Image, debug: bool = False
) -> Tuple[List[str], List[str], bool]:
    deadline = time.monotonic() + _SCAN_TIME_BUDGET_SEC
    im: Optional[Image.Image] = None
    owned_im = False
    try:
        _check_source_size(source)
        if isinstance(source, Image.Image):
            w, h = source.size
            if w <= 0 or h <= 0 or w * h > _MAX_IMAGE_PIXELS or max(w, h) > _MAX_IMAGE_DIM:
                raise ScanError(f"图片分辨率过大（{w}x{h}）")
            try:
                orientation = int(source.getexif().get(274, 1) or 1)
            except Exception:
                orientation = 1
            # 先缩小至长边 <= 1600 再转 RGB 与 EXIF 旋转，避免全分辨率三倍拷贝峰值
            work = source
            if max(w, h) > 1600:
                ratio = 1600.0 / float(max(w, h))
                work = source.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.LANCZOS)
                owned_im = True
            if orientation != 1:
                rot = _apply_exif_orientation(work, orientation)
                if owned_im and work is not source:
                    work.close()
                work = rot
                owned_im = True
            rgb_img = work.convert("RGB")
            if owned_im and work is not source and rgb_img is not work:
                work.close()
            im = rgb_img
            owned_im = im is not source
        else:
            opened_src = io.BytesIO(bytes(source)) if isinstance(source, (bytes, bytearray, memoryview)) else source
            with Image.open(opened_src) as opened:
                w, h = opened.size
                if w <= 0 or h <= 0 or w * h > _MAX_IMAGE_PIXELS or max(w, h) > _MAX_IMAGE_DIM:
                    raise ScanError(f"图片分辨率过大（{w}x{h}）")
                try:
                    orientation = int(opened.getexif().get(274, 1) or 1)
                except Exception:
                    orientation = 1
                # JPEG 场景先按目标边长草图降采样，避免整张 4K/8K 图全分辨率解码后再缩小
                try:
                    opened.draft("RGB", (1600, 1600))
                except Exception:
                    pass
                cur_w, cur_h = opened.size
                if max(cur_w, cur_h) > 1600:
                    ratio = 1600.0 / float(max(cur_w, cur_h))
                    resized = opened.resize(
                        (max(1, int(cur_w * ratio)), max(1, int(cur_h * ratio))),
                        Image.LANCZOS,
                    )
                    try:
                        if orientation != 1:
                            rot = _apply_exif_orientation(resized, orientation)
                            resized.close()
                            resized = rot
                        im = resized.convert("RGB")
                    finally:
                        if resized is not im:
                            resized.close()
                else:
                    work = _apply_exif_orientation(opened, orientation) if orientation != 1 else opened
                    try:
                        im = work.convert("RGB")
                    finally:
                        if work is not opened and work is not im:
                            work.close()
                owned_im = True
    except ScanError:
        raise
    except Image.DecompressionBombError as exc:
        raise ScanError(f"图片分辨率过大：{exc}") from exc
    except Exception as exc:  # noqa: BLE001 - 交给调用方统一提示
        raise ScanError(f"图片读不出来：{exc}") from exc

    gray_img = im.convert("L")
    try:
        raw = np.asarray(gray_img, dtype=np.float64)
        median_img = gray_img.filter(ImageFilter.MedianFilter(5))
        try:
            smooth_src = np.asarray(median_img, dtype=np.float64)
        finally:
            median_img.close()
        rgb = np.asarray(im, dtype=np.int16)
    finally:
        gray_img.close()
        if owned_im and im is not None:
            im.close()
    height, width = raw.shape
    names = list(UI_LABELS)
    found: Dict[str, float] = {}
    found_boxes: Dict[str, Tuple[int, int, int, int]] = {}
    found_colored: Dict[str, bool] = {}
    uncertain: Dict[str, float] = {}

    # 版式初筛特征：插件自己渲染的浅色结果卡片（白/灰白底）高亮度像素占比 > 70%，
    # 而明日方舟游戏内公开招募界面整体偏深灰（全屏 ~30%，裁剪标签区 ~45%），据此避免把自家卡片误当截图。
    bright_ratio = float((raw > 225).mean())

    # 局部对比度二值化：比周围亮一截的像素算「字」，这样深底白字和
    # 深底灰字的按钮都能抠出来，也不受整体亮度影响。
    radius = max(8, int(min(height, width) * 0.011))
    local_mean = _box_mean(raw, radius)
    plain = (raw - local_mean > 32) & (raw > 120)

    # 未勾选的高星标签（资深干员 / 高级资深干员）是「深灰底 + 金色网点纹理 + 金字」，
    # 纹理会把 plain 打满噪点，所以再来一份先中值滤波（抹掉小圆点纹理）再二值化的掩码。
    smooth_mean = _box_mean(smooth_src, radius)
    smooth = (smooth_src - smooth_mean > 26) & (smooth_src > 150)

    # 颜色通道掩码：
    # - gold：未勾选高星标签的金黄色文字（红绿高、蓝低，比例约束防暖色护眼模式把灰阴影误当金色）；
    # - yellow_btn：已被勾选的高星标签实心亮黄底（此时文字反色为深黑字，必须单独走暗字提取）；
    # - blue_btn：已被勾选的普通标签实心亮蓝底（白字在红通道对比度 >200，且与外侧面板白底完全隔离）。
    red, green, blue = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    gold = (red > 150) & (green > 110) & (blue < 120) & (red - blue > 60) & (blue < red * 0.65)
    yellow_btn = (red > 125) & (green > 100) & (red - blue > 65) & (green - blue > 45) & (blue < red * 0.65)
    blue_btn = (blue > 95) & (green > 65) & (blue - red > 60) & (green - red > 35) & (red < blue * 0.55)

    if not plain.any() and not smooth.any() and not gold.any() and not yellow_btn.any() and not blue_btn.any():
        return [], [], False

    # 先跑已勾选的亮黄底（暗字）与亮蓝底（白字）按钮，避免高星反色漏检或蓝底与面板光晕粘连
    _scan_selected_buttons(
        yellow_btn,
        kind="yellow",
        raw=raw,
        local_mean=local_mean,
        red=red,
        names=names,
        found=found,
        found_boxes=found_boxes,
        found_colored=found_colored,
        uncertain=uncertain,
        deadline=deadline,
        debug=debug,
    )
    _scan_selected_buttons(
        blue_btn,
        kind="blue",
        raw=raw,
        local_mean=local_mean,
        red=red,
        names=names,
        found=found,
        found_boxes=found_boxes,
        found_colored=found_colored,
        uncertain=uncertain,
        deadline=deadline,
        debug=debug,
    )

    detect = plain | smooth
    if time.monotonic() > deadline:
        return [], [], False
    # 同一行的字粘成一个整体，按钮之间的空隙保持分离
    rx = max(4, int(width * 0.006))
    ry = max(2, int(height * 0.004))
    blobs = _dilate(detect, rx=rx, ry=ry)
    if time.monotonic() > deadline:
        return [], [], False

    evaluated = 0
    for box in _components(blobs):
        if evaluated >= _MAX_CANDIDATE_BOXES or time.monotonic() > deadline:
            break
        x0, y0, x1, y1 = box
        bw, bh = x1 - x0, y1 - y0
        if bh < height * 0.015 or bh > height * 0.20:
            continue
        # 放宽到 0.6W：一行里多个按钮被描边框连成一片时先留进来，下面再切开
        if bw < width * 0.02 or bw > width * 0.60:
            continue
        if bw / max(1, bh) < 1.2 or bw / max(1, bh) > 14.0:
            continue

        # 只有「明显过宽」的连通域才切（一行里多个按钮被描边框连成一片）；
        # 正常单个标签保持原样，避免把字与字之间切开。
        if bw > width * 0.24:
            segs = _segments(detect, box, max(10, int(bh * 0.7)))
            if len(segs) < 2:
                segs = []
        else:
            segs = []
        segs.append(box)
        # 未勾选高星标签按钮带金色描边 + 网点纹理，连通域有时连同边框一起给出，
        # 额外用「金黄色像素」再箍一个只含文字的分段。
        gold_seg = _gold_segment(gold, box)
        if gold_seg is not None and gold_seg not in segs:
            segs.append(gold_seg)
        for seg in segs:
            if evaluated >= _MAX_CANDIDATE_BOXES or time.monotonic() > deadline:
                break
            sx0, sy0, sx1, sy1 = seg
            sw, sh = sx1 - sx0, sy1 - sy0
            if sw < width * 0.02 or sw > width * 0.36:
                continue
            if sw / max(1, sh) < 1.2 or sw / max(1, sh) > 9.0:
                continue
            evaluated += 1

            # 多组掩码各试一遍，取分更高者：
            # plain / smooth → 深底亮字与去网点金字
            # 绝对亮度 + 块内自适应中值偏移 → 兼容低亮度/偏暗截图
            crop_raw = raw[sy0:sy1, sx0:sx1]
            crop_smooth = smooth_src[sy0:sy1, sx0:sx1]
            crop_adapt = crop_raw > float(np.median(crop_raw)) + 42.0
            variants = (
                plain[sy0:sy1, sx0:sx1],
                smooth[sy0:sy1, sx0:sx1],
                crop_raw > 165,
                crop_smooth > 170,
                crop_adapt,
                gold[sy0:sy1, sx0:sx1],
            )
            # 仅剥离膨胀引入的外沿（不超过 rx / ry），避免局部裁切或 2x/3x/4K 放大图切掉字形上下笔画
            raw_inset = int(sh * 0.14)
            inset_y = min(raw_inset, ry)
            inset_x = min(raw_inset, rx)
            best_score, best_name, second, best_probe_ratio, local_box = _match_variants(
                variants,
                names,
                inset_x=inset_x,
                inset_y=inset_y,
                deadline=deadline,
            )

            if best_score < _MIN_SCORE or best_score - second < _MIN_MARGIN:
                if best_name and best_score >= 0.36 and best_score - second >= 0.04:
                    cand_tag = UI_LABELS[best_name]
                    uncertain[cand_tag] = max(uncertain.get(cand_tag, 0.0), best_score)
                if debug:
                    print(f"  [skip] {seg} r={best_probe_ratio:.2f} best={best_name}:{best_score:.3f} second={second:.3f}")
                continue
            tag = UI_LABELS[best_name]
            text_box = (
                (sx0 + local_box[0], sy0 + local_box[1], sx0 + local_box[2], sy0 + local_box[3])
                if local_box is not None
                else seg
            )
            if best_score > found.get(tag, -1.0):
                found[tag] = best_score
                found_boxes[tag] = text_box
                found_colored[tag] = False
            if debug:
                print(f"  [hit ] {best_name} -> {tag}  score={best_score:.3f} margin={best_score - second:.3f} box={text_box}")

    # 游戏内公招界面单次至多存在 5 个标签，若噪声导致命中超过 5 个则按置信度仅保留前 5 个
    if len(found) > 5:
        top5 = set(sorted(found, key=lambda t: -found[t])[:5])
        found = {t: s for t, s in found.items() if t in top5}
    order = {t: i for i, t in enumerate(TAGS)}
    tags_out = sorted(found, key=lambda t: order.get(t, 99))
    uncertain_out = [
        t for t in sorted(uncertain, key=lambda k: -uncertain[k]) if t not in found
    ][:3]

    # 版式校验：
    # 1) 浅色背景卡片（如插件自己渲染的白底公招结果卡，bright_ratio >= 0.71）绝不当作游戏内公招截图；
    # 2) 无论命中 2 个还是 ≥3 个标签，均校验字高一致性、紧凑 1~2 行网格排布及暗底/高亮按钮底色，
    #    防止深色聊天记录或单行随机文本误触发公招卡片。
    ui_ok = False
    if len(tags_out) >= 2 and bright_ratio <= 0.56:
        tag_box_pairs = [(t, found_boxes[t]) for t in tags_out if t in found_boxes]
        if len(tag_box_pairs) >= 3:
            hs = [max(1, b[3] - b[1]) for _t, b in tag_box_pairs]
            med_h = float(np.median(hs))
            # 过滤字高差异过大的散落文字，检查紧凑 1~2 行网格内是否至少聚集 3 个（或 ≥2 行且 ≥3 框）有效按钮
            consistent = [
                (t, b, max(1, b[3] - b[1]), (b[1] + b[3]) * 0.5)
                for t, b in tag_box_pairs
                if 0.52 * med_h <= max(1, b[3] - b[1]) <= 1.85 * med_h
            ]
            if len(consistent) >= 3:
                cys = sorted(item[3] for item in consistent)
                # 公招 3+2 网格纵跨度通常为 1~4 倍字高；超过 5.5 倍字高则属于分散聊天文本
                # （若只有少量异常离散点，允许取最紧凑的 3+ 连续纵坐标子集）
                compact_ok = False
                for i_start in range(len(cys) - 2):
                    if cys[i_start + 2] - cys[i_start] <= med_h * 5.5:
                        compact_ok = True
                        break
                # 检查局部背景是否偏暗/高亮按钮，且周围（非纯黑整图单行文本）或含已勾选彩底/明显双行网格
                valid_bg_cnt = 0
                has_colored = False
                for t, b, _h, _cy in consistent:
                    if found_colored.get(t, False):
                        has_colored = True
                        valid_bg_cnt += 1
                    else:
                        bg_med = float(np.median(raw[b[1]:b[3], b[0]:b[2]]))
                        if bg_med < 175.0:
                            valid_bg_cnt += 1
                # 至少 2 个按钮或双行布局 / 亮面板背景（公招面板灰白底与深灰按钮存在明显亮度差）
                two_rows = (max(cys) - min(cys)) > med_h * 1.1 and (max(cys) - min(cys)) <= med_h * 5.5
                panel_contrast = bright_ratio >= 0.08 or float(np.percentile(raw, 92)) >= 145.0
                if (
                    compact_ok
                    and valid_bg_cnt >= max(2, (len(consistent) + 1) // 2)
                    and (has_colored or two_rows or (len(consistent) >= 4) or panel_contrast)
                ):
                    ui_ok = True
        elif len(tag_box_pairs) == 2:
            (t1, b1), (t2, b2) = tag_box_pairs
            h1, h2 = max(1, b1[3] - b1[1]), max(1, b2[3] - b2[1])
            cy1, cy2 = (b1[1] + b1[3]) * 0.5, (b2[1] + b2[3]) * 0.5
            cx1, cx2 = (b1[0] + b1[2]) * 0.5, (b2[0] + b2[2]) * 0.5
            max_h = max(h1, h2)
            same_size = min(h1, h2) / max_h >= 0.65
            same_row = abs(cy1 - cy2) <= max_h * 0.8
            two_row_grid = abs(cy1 - cy2) <= max_h * 4.5 and abs(cx1 - cx2) <= width * 0.65
            # 抽查按钮局部背景是否偏暗，或属于已勾选的亮蓝/亮黄按钮（排除白底文字误认）
            bg_med1 = float(np.median(raw[b1[1]:b1[3], b1[0]:b1[2]]))
            bg_med2 = float(np.median(raw[b2[1]:b2[3], b2[0]:b2[2]]))
            valid_bg1 = bg_med1 < 175.0 or found_colored.get(t1, False)
            valid_bg2 = bg_med2 < 175.0 or found_colored.get(t2, False)
            ui_ok = same_size and (same_row or two_row_grid) and valid_bg1 and valid_bg2
    return tags_out, uncertain_out, ui_ok


def _gold_segment(gold: np.ndarray, box: Tuple[int, int, int, int]) -> Optional[Tuple[int, int, int, int]]:
    """用金黄色像素在连通域里箍出「高亮标签的文字」范围。

    只看内圈（跳过描边框），再往四周留一点余量：字形最外侧的笔画偏暗，
    抠不到会把首尾字截断。
    """
    x0, y0, x1, y1 = box
    band = gold[y0:y1, x0:x1]
    if int(band.sum()) < 60:
        return None
    h, w = band.shape
    inset = max(3, int(h * 0.18))
    if h - 2 * inset < 6 or w - 2 * inset < 6:
        return None
    inner = band[inset:h - inset, inset:w - inset]
    use_inner = int(inner.sum()) >= 40
    src = inner if use_inner else band
    off = inset if use_inner else 0
    ys, xs = np.nonzero(src)
    if xs.size == 0:
        return None
    pad_x = max(6, int(h * 0.12))
    pad_y = max(2, int(h * 0.06))
    gx0 = max(x0, x0 + off + int(xs.min()) - pad_x)
    gx1 = min(x1, x0 + off + int(xs.max()) + 1 + pad_x)
    gy0 = max(y0, y0 + off + int(ys.min()) - pad_y)
    gy1 = min(y1, y0 + off + int(ys.max()) + 1 + pad_y)
    return (gx0, gy0, gx1, gy1)


def has_recruit_ui(source: bytes | str | Image.Image) -> bool:
    """判定这张图是不是游戏内公开招募界面截图（含版式与深色界面校验，防误认自家结果卡）。"""
    global _WARNED_NO_NUMPY
    try:
        tags, _uncertain, ui_ok = read_tags_detail(source)
        return ui_ok and len(tags) >= 2
    except ScanUnavailable as exc:
        if not _WARNED_NO_NUMPY:
            _WARNED_NO_NUMPY = True
            _LOG.warning("公招截图识别不可用：%s", exc)
        return False
    except ScanError:
        return False
