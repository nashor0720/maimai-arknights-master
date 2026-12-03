"""从明日方舟「公开招募」界面截图里读出已选的标签。

宿主环境里没有可用的 OCR 引擎（cv2 / paddleocr / rapidocr / tesseract 全都没有），
所以这里不做文字识别，而是做**字形模板匹配**：

1. 用亮度阈值找出界面里那些深色按钮（职业需求那一排，深灰底白字）；
2. 抠出按钮里的白色文字，按高度归一化成二值图；
3. 把候选标签用 Noto Sans SC 渲染成同样高度的二值图，和抠出来的字逐一比对；
4. 取归一化互相关最高、且与次优有明显差距的那个标签。

明日方舟的中文用的是 Source Han Sans，与 Noto Sans SC 同源，字形几乎一致，
所以这条路子在 720p / 1080p / 手机截图缩放下都稳。
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover - 缺包保护：避免顶层硬导入拖垮整个插件加载
    np = None  # type: ignore[assignment]
from PIL import Image, ImageFilter

from . import theme as T
from .recruit import TAGS

_LOG = logging.getLogger(__name__)
_WARNED_NO_NUMPY = False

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
_WIDTH_TOL = 0.24     # 已废弃：改为按字数拉伸比对

_SCAN_LOCK = threading.Lock()
_TEMPLATES: Dict[str, Any] = {}
# 同一条消息会连着问两次「这是公招图吗」「读出了哪些标签」，缓存一下省一半时间
_CACHE: "OrderedDict[str, List[str]]" = OrderedDict()
_CACHE_MAX = 4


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
    """取（并缓存）某个标签的归一化模板。"""
    with _SCAN_LOCK:
        hit = _TEMPLATES.get(text)
        if hit is not None:
            return hit
    mask = _mask_from_text(text)
    norm = _normalize(mask)
    with _SCAN_LOCK:
        _TEMPLATES[text] = norm
    return norm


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


def _components(mask: np.ndarray) -> List[Tuple[int, int, int, int]]:
    """行游程 + 并查集做连通域，返回 (x0, y0, x1, y1) 列表。

    纯 numpy + 标准库实现，不依赖 cv2/scipy。只要相邻两行的游程有横向重叠就并到一起，
    所以字形残缺、上下不等宽也不会被拆散。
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
        for s, e in zip(np.flatnonzero(diff == 1), np.flatnonzero(diff == -1)):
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
            boxes[root] = [s, y, e, y + 1]
        else:
            box[0] = min(box[0], s)
            box[1] = min(box[1], y)
            box[2] = max(box[2], e)
            box[3] = max(box[3], y + 1)
    return [(b[0], b[1], b[2], b[3]) for b in boxes.values()]


def _box_sum(mask: np.ndarray, k: int) -> np.ndarray:
    """(2k+1)×(2k+1) 窗口内的布尔和，用积分图实现。"""
    h, w = mask.shape
    src = mask.astype(np.int32)
    integral = np.zeros((h + 1, w + 1), dtype=np.int32)
    integral[1:, 1:] = src.cumsum(axis=0).cumsum(axis=1)
    y0 = np.clip(np.arange(h) - k, 0, h)
    y1 = np.clip(np.arange(h) + k + 1, 0, h)
    x0 = np.clip(np.arange(w) - k, 0, w)
    x1 = np.clip(np.arange(w) + k + 1, 0, w)
    total = (
        integral[np.ix_(y1, x1)]
        - integral[np.ix_(y0, x1)]
        - integral[np.ix_(y1, x0)]
        + integral[np.ix_(y0, x0)]
    )
    area = ((y1 - y0)[:, None] * (x1 - x0)[None, :]).astype(np.int32)
    return total / np.maximum(area, 1)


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


def _text_mask(crop: np.ndarray, inset: int) -> Optional[np.ndarray]:
    """裁剪按钮内的白字（`crop` 已经是「深底上的亮字」布尔图）。"""
    if crop.size == 0:
        return None
    inset = max(0, min(inset, min(crop.shape) // 6))
    inner = crop[inset : crop.shape[0] - inset, inset : crop.shape[1] - inset]
    if inner.size == 0 or inner.sum() < 24:
        return None
    ys, xs = np.nonzero(inner)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    if y1 - y0 < 6:
        return None
    return inner[y0:y1, x0:x1]


def _cache_key(source: bytes | str | Image.Image) -> Optional[str]:
    """同一条消息里 has_recruit_ui + recruit_scan_card 会各调一次，用这个做去重键。"""
    if isinstance(source, bytes):
        return "b:" + hashlib.sha1(source).hexdigest()
    if isinstance(source, str):
        try:
            stat = os.stat(source)
        except OSError:
            return None
        return f"p:{source}:{stat.st_mtime_ns}:{stat.st_size}"
    return None


_DETAIL_CACHE: "OrderedDict[str, Tuple[List[str], List[str], bool]]" = OrderedDict()


def read_tags_detail(
    source: bytes | str | Image.Image, debug: bool = False
) -> Tuple[List[str], List[str], bool]:
    """返回 ``(已确认标签列表, 低置信度疑似标签列表, 是否符合公招按钮版式)``。"""
    global _WARNED_NO_NUMPY
    if np is None:
        if not _WARNED_NO_NUMPY:
            _WARNED_NO_NUMPY = True
            _LOG.warning("公招截图识别不可用：当前 Python 环境未安装 numpy（请执行 pip install numpy）。")
        raise ScanUnavailable("当前 Python 环境未安装 numpy，无法进行公开招募截图识别。")
    key = None if debug else _cache_key(source)
    if key is not None:
        with _SCAN_LOCK:
            if key in _DETAIL_CACHE:
                _DETAIL_CACHE.move_to_end(key)
                tags, uncertain, ui_ok = _DETAIL_CACHE[key]
                return list(tags), list(uncertain), ui_ok
    tags, uncertain, ui_ok = _read_tags_uncached(source, debug)
    if key is not None:
        with _SCAN_LOCK:
            _DETAIL_CACHE[key] = (list(tags), list(uncertain), ui_ok)
            _DETAIL_CACHE.move_to_end(key)
            while len(_DETAIL_CACHE) > _CACHE_MAX:
                _DETAIL_CACHE.popitem(last=False)
            _CACHE[key] = list(tags)
            _CACHE.move_to_end(key)
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)
    return tags, uncertain, ui_ok


def read_tags(source: bytes | str | Image.Image, debug: bool = False) -> List[str]:
    """从公招界面截图里读出已选标签（规范化后的 TAGS 名称）。"""
    tags, _uncertain, _ui_ok = read_tags_detail(source, debug=debug)
    return tags


def _read_tags_uncached(
    source: bytes | str | Image.Image, debug: bool = False
) -> Tuple[List[str], List[str], bool]:
    try:
        if isinstance(source, Image.Image):
            im = source
        elif isinstance(source, bytes):
            im = Image.open(io.BytesIO(source))
        else:
            im = Image.open(source)
        im = im.convert("RGB")
        # 手机原图动辄 4K，先缩到长边 1600 再识别：匹配本身对缩放不敏感
        # （960/1280/1920/2560 宽都实测过），这样钩子里的耗时稳定在 0.3s 以内。
        if max(im.size) > 1600:
            ratio = 1600 / float(max(im.size))
            im = im.resize((max(1, int(im.width * ratio)), max(1, int(im.height * ratio))),
                           Image.LANCZOS)
    except Exception as exc:  # noqa: BLE001 - 交给调用方统一提示
        raise ScanError(f"图片读不出来：{exc}") from exc

    gray_img = im.convert("L")
    raw = np.asarray(gray_img, dtype=np.float64)
    height, width = raw.shape
    names = list(UI_LABELS)
    found: Dict[str, float] = {}
    found_boxes: Dict[str, Tuple[int, int, int, int]] = {}
    uncertain: Dict[str, float] = {}

    # 版式初筛特征：插件自己渲染的浅色结果卡片（白/灰白底）高亮度像素占比 > 50%，
    # 而明日方舟游戏内公开招募界面整体偏深灰（按钮为深灰/深蓝/黑金），据此可避免把自家卡片误当截图。
    bright_ratio = float((raw > 225).mean())

    # 局部对比度二值化：比周围亮一截的像素算「字」，这样深底白字和
    # 深底灰字的按钮都能抠出来，也不受整体亮度影响。
    radius = max(8, int(min(height, width) * 0.011))
    local_mean = _box_mean(raw, radius)
    plain = (raw - local_mean > 32) & (raw > 120)

    # 被选中的标签按钮是「金色描边 + 网格纹理 + 金字」，纹理会把 plain 打满噪点，
    # 所以再来一份先中值滤波（抹掉小圆点纹理）再二值化的掩码。
    smooth_src = np.asarray(gray_img.filter(ImageFilter.MedianFilter(5)), dtype=np.float64)
    smooth_mean = _box_mean(smooth_src, radius)
    smooth = (smooth_src - smooth_mean > 26) & (smooth_src > 150)

    # 被选中的标签按钮还有第三种样子：金黄色文字。白字在 RGB 三通道都亮，
    # 金字是「红绿高、蓝低」，用色差单独抠一份，专治描边框把整行连成一片。
    rgb = np.asarray(im, dtype=np.int16)
    red, green, blue = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    gold = (red > 150) & (green > 110) & (blue < 120) & (red - blue > 60)

    if not plain.any() and not smooth.any() and not gold.any():
        return [], [], False
    detect = plain | smooth
    # 同一行的字粘成一个整体，按钮之间的空隙保持分离
    blobs = _dilate(detect, rx=max(4, int(width * 0.006)), ry=max(2, int(height * 0.004)))

    for box in _components(blobs):
        x0, y0, x1, y1 = box
        bw, bh = x1 - x0, y1 - y0
        if bh < height * 0.015 or bh > height * 0.105:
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
        # 被选中而高亮的标签：按钮整体是一圈金色描边 + 网格纹理，
        # 连通域会连同边框一起给出（宽高比偏矮，怎么匹配都不像字），
        # 所以额外用「金黄色像素」再箍一个只含文字的分段。
        gold_seg = _gold_segment(gold, box)
        if gold_seg is not None and gold_seg not in segs:
            segs.append(gold_seg)
        for seg in segs:
            sx0, sy0, sx1, sy1 = seg
            sw, sh = sx1 - sx0, sy1 - sy0
            if sw < width * 0.02 or sw > width * 0.24:
                continue
            if sw / max(1, sh) < 1.2 or sw / max(1, sh) > 9.0:
                continue

            # 四种掩码各试一遍，取分更高者：
            # plain  → 普通深底白字按钮
            # smooth → 被选中标签的金色按钮（先抹掉网格纹理）
            # 另外两种直接按绝对亮度取亮字（只在裁剪块内算，不影响前景检测）
            crop_raw = raw[sy0:sy1, sx0:sx1]
            crop_smooth = smooth_src[sy0:sy1, sx0:sx1]
            variants = (
                plain[sy0:sy1, sx0:sx1],
                smooth[sy0:sy1, sx0:sx1],
                crop_raw > 165,
                crop_smooth > 170,
                gold[sy0:sy1, sx0:sx1],
            )
            best_score, best_name, second = -1.0, "", 0.0
            best_probe_ratio = 0.0
            for variant in variants:
                mask = _text_mask(variant, inset=int(sh * 0.14))
                if mask is None:
                    continue
                probe = _normalize(mask)
                if probe.shape[1] < 12:
                    continue
                # 把探测图拉伸到「候选标签的字数宽度」再比对：
                # 字数对得上的那个候选几乎不需要形变，得分会明显高于其它候选。
                probe_ratio = probe.shape[1] / max(1, probe.shape[0])
                scored: List[Tuple[float, str]] = []
                for name in names:
                    cells = len(name)
                    if abs(probe_ratio - cells * 1.12) > cells * 0.42:
                        continue
                    stretch = max(8, int(round(_NORM_H * cells * 1.06)))
                    scored.append((_correlate(_stretch(probe, stretch), _stretch(template(name), stretch)), name))
                if not scored:
                    continue
                scored.sort(reverse=True)
                score, name = scored[0]
                runner_up = scored[1][0] if len(scored) > 1 else 0.0
                if score > best_score:
                    best_score, best_name, second = score, name, runner_up
                    best_probe_ratio = probe_ratio

            if best_score < _MIN_SCORE or best_score - second < _MIN_MARGIN:
                if best_name and best_score >= 0.36 and best_score - second >= 0.04:
                    cand_tag = UI_LABELS[best_name]
                    uncertain[cand_tag] = max(uncertain.get(cand_tag, 0.0), best_score)
                if debug:
                    print(f"  [skip] {seg} r={best_probe_ratio:.2f} best={best_name}:{best_score:.3f} second={second:.3f}")
                continue
            tag = UI_LABELS[best_name]
            if best_score >= found.get(tag, -1.0):
                found[tag] = best_score
                found_boxes[tag] = seg
            if debug:
                print(f"  [hit ] {best_name} -> {tag}  score={best_score:.3f} margin={best_score - second:.3f} box={seg}")

    order = {t: i for i, t in enumerate(TAGS)}
    tags_out = sorted(found, key=lambda t: order.get(t, 99))
    uncertain_out = [
        t for t in sorted(uncertain, key=lambda k: -uncertain[k]) if t not in found
    ][:3]

    # 版式校验：
    # 1) 浅色背景卡片（如插件自己渲染的白底公招结果卡，bright_ratio > 0.48）绝不当作游戏内公招截图；
    # 2) 至少命中 2 个标签，且若只有 2 个标签时它们必须处在相近高度与同一水平行（模拟真实按钮排列）且按钮底色偏暗。
    ui_ok = False
    if len(tags_out) >= 2 and bright_ratio <= 0.48:
        boxes = [found_boxes[t] for t in tags_out if t in found_boxes]
        if len(tags_out) >= 3:
            ui_ok = True
        elif len(boxes) == 2:
            b1, b2 = boxes
            h1, h2 = max(1, b1[3] - b1[1]), max(1, b2[3] - b2[1])
            cy1, cy2 = (b1[1] + b1[3]) * 0.5, (b2[1] + b2[3]) * 0.5
            same_row = abs(cy1 - cy2) <= max(h1, h2) * 0.8 and min(h1, h2) / max(h1, h2) >= 0.65
            # 抽查按钮局部背景是否偏暗（排除白底文字误认）
            bg_med = float(np.median(raw[b1[1]:b1[3], b1[0]:b1[2]]))
            ui_ok = same_row and bg_med < 175.0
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
