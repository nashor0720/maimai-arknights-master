"""版本日历图片渲染（罗德岛战术档案风 v2）。

按玩家关注度从上到下编排：
深色战术顶栏 → 进行中活动 → 今日开放资源 → 当前卡池 → 即将开启的活动与卡池 → 常驻玩法更新（仅近期有更新时显示）。
"""

from __future__ import annotations

import io
import math
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .textutil import ellipsize

_INLINE_WS_RE = re.compile(r"[\r\n\t]+")
_SHOP_DEADLINE_RE = re.compile(r"商店兑换截止[：:]\s*(\d{2}-\d{2}\s+\d{2}:\d{2})")
_FULL_DT_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})")
_SHORT_DT_RE = re.compile(r"(\d{2})-(\d{2})\s+(\d{2}):(\d{2})")

WIDTH = 1080
MARGIN = 24
INNER_W = WIDTH - MARGIN * 2  # 1032
CARD_PAD = 24
CARD_GAP = 16
RADIUS = 16
CONTENT_W = INNER_W - CARD_PAD * 2  # 984
_MAX_CANVAS_H = 12000

Color = Tuple[int, int, int]

PAGE_BG: Color = (237, 241, 247)
SHADOW_OUTER: Color = (229, 234, 243)
SHADOW_INNER: Color = (219, 226, 238)

HERO_BG: Color = (20, 24, 33)
HERO_PANEL: Color = (30, 36, 48)
HERO_PANEL_HI: Color = (35, 42, 56)
HERO_BORDER: Color = (54, 64, 82)
HERO_TEXT: Color = (245, 247, 252)
HERO_SUB: Color = (174, 184, 200)
HERO_DIM: Color = (122, 134, 152)

CARD_BG: Color = (255, 255, 255)
CARD_BORDER: Color = (221, 227, 237)
SUB_BG: Color = (245, 248, 252)
SUB_BORDER: Color = (231, 236, 245)
ROW_DIVIDER: Color = (234, 238, 245)

GOOD: Color = (16, 158, 118)
GOOD_LIGHT: Color = (34, 182, 138)
GOOD_TEXT: Color = (18, 126, 94)
GOOD_BG: Color = (233, 248, 242)
GOOD_BD: Color = (178, 229, 210)

WARN: Color = (224, 110, 32)
WARN_LIGHT: Color = (242, 146, 64)
WARN_TEXT: Color = (184, 82, 18)
WARN_BG: Color = (255, 243, 232)
WARN_BD: Color = (247, 206, 170)

UPCOMING: Color = (50, 120, 222)
UPCOMING_LIGHT: Color = (84, 148, 238)
UPCOMING_BG: Color = (236, 243, 255)
UPCOMING_BD: Color = (204, 221, 248)

GOLD: Color = (214, 144, 24)
GOLD_LIGHT: Color = (240, 178, 56)
GOLD_TEXT: Color = (146, 92, 12)
GOLD_BG: Color = (254, 247, 232)
GOLD_BD: Color = (244, 222, 172)
GOLD_CHIP_BG: Color = (254, 249, 238)

SHOP: Color = (214, 68, 100)
SHOP_BG: Color = (254, 238, 242)
SHOP_BD: Color = (246, 198, 210)

LIMITED: Color = (148, 66, 218)
LIMITED_BG: Color = (246, 237, 255)
LIMITED_BD: Color = (218, 192, 246)

PURPLE: Color = (122, 92, 214)
PURPLE_BG: Color = (242, 238, 254)
PURPLE_BD: Color = (214, 204, 246)

WEAK: Color = (126, 138, 156)
WEAK_BG: Color = (241, 244, 249)
WEAK_BD: Color = (224, 230, 240)

_STATUS_COLOR = {
    "current": GOOD,
    "upcoming": UPCOMING,
    "ended": WEAK,
}

# 活动分类的简称，避免把行挤爆
_KIND_SHORT = {
    "支线故事": "支线",
    "故事集": "故事集",
    "登录活动": "签到",
    "限时掉落提升": "掉落提升",
    "物资筹备": "物资",
    "网页活动": "网页",
    "愚人节活动": "愚人节",
    "合作活动": "合作",
    "整合战略": "肉鸽",
    "集成战略": "肉鸽",
    "危机合约": "合约",
    "保全派驻": "保全",
    "生息演算": "生息",
    "卫戍协议": "卫戍",
    "其他活动": "活动",
    "视相博物馆": "视相",
    "矢量突破": "矢量",
}

_SUPPLY_SHORT = {
    "LS": "经验",
    "CE": "龙门币",
    "AP": "红票",
    "CA": "技巧",
    "SK": "碳素",
}

_CHIP_SHORT = {
    "PR-A": "重医",
    "PR-B": "狙术",
    "PR-C": "先辅",
    "PR-D": "近特",
}


def _clean_inline(val: Any) -> str:
    return _INLINE_WS_RE.sub(" ", str(val or "")).strip()


def _kind_text(kind: str) -> str:
    return _KIND_SHORT.get(kind, kind or "活动")


def _mix_color(a: Color, b: Color, t: float) -> Color:
    k = max(0.0, min(1.0, float(t)))
    return (
        int(round(a[0] + (b[0] - a[0]) * k)),
        int(round(a[1] + (b[1] - a[1]) * k)),
        int(round(a[2] + (b[2] - a[2]) * k)),
    )


def _round_mask(size: Tuple[int, int], radius: int, *, aa: int = 1) -> Image.Image:
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    scale = max(1, int(aa))
    if scale == 1:
        m = Image.new("L", (w, h), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
        return m
    sw, sh = w * scale, h * scale
    big = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, sw - 1, sh - 1), radius=radius * scale, fill=255)
    out = big.resize((w, h), Image.LANCZOS)
    big.close()
    return out


def _roundify(img: Image.Image, radius: int, *, aa: int = 2) -> Image.Image:
    out = img.convert("RGBA")
    mask = _round_mask(out.size, radius, aa=aa)
    out.putalpha(ImageChops.multiply(out.split()[3], mask))
    mask.close()
    return out


def _draw_card(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    radius: int = RADIUS,
    fill: Color = CARD_BG,
    outline: Color = CARD_BORDER,
) -> None:
    d.rounded_rectangle((x - 1, y + 4, x + w + 1, y + h + 4), radius=radius + 1, fill=SHADOW_OUTER + (255,))
    d.rounded_rectangle((x, y + 2, x + w, y + h + 2), radius=radius, fill=SHADOW_INNER + (255,))
    d.rounded_rectangle((x, y, x + w, y + h), radius=radius, fill=fill + (255,), outline=outline + (255,), width=1)


def _draw_top_wash(
    canvas: Image.Image,
    x: int,
    y: int,
    w: int,
    h: int,
    color: Color,
    *,
    max_alpha: int = 195,
    radius: int = RADIUS - 1,
) -> None:
    if w <= 2 or h <= 2:
        return
    wash = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    wd = ImageDraw.Draw(wash)
    denom = max(1, h - 1)
    for row_i in range(h):
        a = int(round(max_alpha * (1.0 - row_i / denom)))
        wd.line((0, row_i, w - 1, row_i), fill=color + (a,))
    wmask = _round_mask((w, h), radius, aa=2)
    wmd = ImageDraw.Draw(wmask)
    wmd.rectangle((0, min(h - 1, max(radius * 2, h // 2)), w - 1, h - 1), fill=255)
    wash.putalpha(ImageChops.multiply(wash.split()[3], wmask))
    wmask.close()
    canvas.alpha_composite(wash, (x, y))
    wash.close()


def _pill(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    fill: Color,
    fg: Color,
    height: int = 24,
    pad: int = 10,
    outline: Optional[Color] = None,
    radius: Optional[int] = None,
) -> int:
    clean = _clean_inline(text)
    if not clean:
        return 0
    width = int(math.ceil(font.getlength(clean))) + pad * 2
    r = height // 2 if radius is None else radius
    d.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=r,
        fill=fill + (255,),
        outline=(outline + (255,)) if outline is not None else None,
        width=1 if outline is not None else 0,
    )
    d.text((x + width / 2, y + height / 2), clean, font=font, fill=fg + (255,), anchor="mm")
    return width


def _gradient_bar(
    canvas: Image.Image,
    x: int,
    y: int,
    w: int,
    h: int,
    ratio: float,
    c_left: Color,
    c_right: Color,
    *,
    track: Color = (231, 236, 245),
) -> None:
    if w <= 0 or h <= 0:
        return
    rad = max(1, h // 2)
    track_im = Image.new("RGBA", (w, h), track + (255,))
    tmask = _round_mask((w, h), rad, aa=4)
    track_im.putalpha(tmask)
    tmask.close()
    canvas.alpha_composite(track_im, (x, y))
    track_im.close()

    r_val = (
        float(ratio)
        if (not isinstance(ratio, bool) and isinstance(ratio, (int, float)) and math.isfinite(ratio))
        else 0.0
    )
    r_clamped = max(0.0, min(1.0, r_val))
    if r_clamped <= 0.0:
        return
    fill_w = max(h, min(w, int(round(w * r_clamped))))
    bar = Image.new("RGBA", (fill_w, h), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bar)
    denom = max(1, fill_w - 1)
    for col in range(fill_w):
        c = _mix_color(c_left, c_right, col / denom)
        bd.line((col, 0, col, h - 1), fill=c + (255,))
    bmask = _round_mask((fill_w, h), rad, aa=4)
    bar.putalpha(bmask)
    bmask.close()
    canvas.alpha_composite(bar, (x, y))
    bar.close()


def _card_header(d: ImageDraw.ImageDraw, x: int, y: int, title: str, accent: Color, sub: str = "") -> int:
    ft = T.fonts().title(20)
    t_clean = _clean_inline(title)
    s_clean = _clean_inline(sub)
    d.rounded_rectangle((x, y + 3, x + 5, y + 23), radius=2, fill=accent + (255,))
    d.text((x + 14, y + 1), t_clean, font=ft, fill=T.TITLE + (255,), anchor="la")
    if s_clean:
        fs = T.fonts().medium(12)
        px = int(x + 14 + ft.getlength(t_clean) + 12)
        _pill(d, px, y + 2, s_clean, fs, fill=SUB_BG, fg=T.TEXT_DIM, height=22, pad=9, outline=SUB_BORDER)
    return 38


def _cover(img: Image.Image, w: int, h: int) -> Image.Image:
    """先在原图坐标系按目标宽高比居中裁剪，再转 RGBA 并缩放，防止极端宽高比 OOM。"""
    sw, sh = img.size
    if sw <= 0 or sh <= 0 or w <= 0 or h <= 0:
        return Image.new("RGBA", (max(1, w), max(1, h)), (0, 0, 0, 0))
    target_ar = w / float(h)
    src_ar = sw / float(sh)
    if src_ar > target_ar:
        crop_w = max(1, min(sw, int(round(sh * target_ar))))
        left = max(0, (sw - crop_w) // 2)
        roi = img.crop((left, 0, left + crop_w, sh))
    else:
        crop_h = max(1, min(sh, int(round(sw / target_ar))))
        top = max(0, (sh - crop_h) // 2)
        roi = img.crop((0, top, sw, top + crop_h))
    try:
        rgba = roi.convert("RGBA")
    finally:
        if roi is not img:
            try:
                roi.close()
            except Exception:
                pass
    try:
        out = rgba.resize((w, h), Image.LANCZOS)
    finally:
        try:
            rgba.close()
        except Exception:
            pass
    return out


def _thumb(assets: Any, name: str, w: int, h: int, radius: int) -> Optional[Image.Image]:
    if not assets or not name:
        return None
    raw = None
    for req_w in (480, 320):
        try:
            raw = assets.thumb(name, req_w)
        except Exception:
            raw = None
        if raw is not None:
            break
    if raw is None:
        return None
    try:
        cov = _cover(raw, w, h)
        try:
            return _roundify(cov, radius, aa=2)
        finally:
            cov.close()
    except Exception:
        return None


def _top_rounded_cover(raw: Image.Image, w: int, h: int, radius: int) -> Image.Image:
    cov = _cover(raw, w, h)
    mask = _round_mask((w, h), radius, aa=2)
    md = ImageDraw.Draw(mask)
    md.rectangle((0, max(0, h - radius - 2), w - 1, h - 1), fill=255)
    cov.putalpha(ImageChops.multiply(cov.split()[3], mask))
    mask.close()
    return cov


def _circle(img: Image.Image, size: int) -> Image.Image:
    """2× 超采样抗锯齿圆形裁剪头像。"""
    big_s = max(2, int(size) * 2)
    src = _cover(img, big_s, big_s)
    mask = Image.new("L", (big_s, big_s), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big_s - 1, big_s - 1), fill=255)
    src.putalpha(ImageChops.multiply(src.split()[3], mask))
    mask.close()
    out = src.resize((size, size), Image.LANCZOS)
    src.close()
    return out


def _avatar(assets: Any, name: str, size: int) -> Optional[Image.Image]:
    if not assets or not name:
        return None
    try:
        raw = assets.avatar(name)
        if raw is None:
            return None
        return _circle(raw, size)
    except Exception:
        return None


def _draw_poster_placeholder(
    canvas: Image.Image,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int,
    eyebrow: str,
    label: str,
    accent: Color,
    *,
    top_only: bool = False,
) -> None:
    ph = Image.new("RGBA", (w, h), HERO_BG + (255,))
    pd = ImageDraw.Draw(ph)
    for offset in range(-h, w + h, 26):
        pd.line((offset, h, offset + h, 0), fill=(30, 36, 48, 255), width=1)
    bar_l = _mix_color(accent, (255, 255, 255), 0.2)
    for col in range(w):
        pd.line((col, 0, col, 2), fill=_mix_color(bar_l, HERO_BG, col / max(1, w - 1)) + (255,))
    f_eye = T.fonts().bold(10)
    f_lbl = T.fonts().medium(12)
    if h >= 64:
        pd.text((w / 2, h / 2 - 9), eyebrow, font=f_eye, fill=_mix_color(HERO_BG, accent, 0.85) + (255,), anchor="mm")
        pd.text((w / 2, h / 2 + 10), ellipsize(_clean_inline(label) or "—", f_lbl, max(40.0, w - 20)), font=f_lbl, fill=HERO_SUB + (255,), anchor="mm")
    else:
        pd.text((w / 2, h / 2), ellipsize(_clean_inline(label) or eyebrow, f_eye, max(40.0, w - 14)), font=f_eye, fill=HERO_SUB + (255,), anchor="mm")
    if top_only:
        mask = _round_mask((w, h), radius, aa=2)
        ImageDraw.Draw(mask).rectangle((0, max(0, h - radius - 2), w - 1, h - 1), fill=255)
        ph.putalpha(mask)
        mask.close()
    else:
        rounded = _roundify(ph, radius, aa=2)
        ph.close()
        ph = rounded
    canvas.alpha_composite(ph, (x, y))
    ph.close()


def _clip(text: str, font, max_w: float) -> str:
    if max_w <= 0:
        return ""
    return ellipsize(_clean_inline(text), font, max_w)


def _is_urgent(left_text: str) -> bool:
    return ("小时" in left_text or "分钟" in left_text) and left_text.startswith("剩")


def _parse_full_dt(raw: Any) -> Optional[datetime]:
    m = _FULL_DT_RE.search(str(raw or ""))
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))
    except ValueError:
        return None


def _extract_shop_deadline(item: Dict[str, Any], updated_str: str = "") -> Tuple[str, bool]:
    """从 ``item['desc']`` 提取商店兑换截止时间，返回 ``(MM-DD HH:MM, 是否仍晚于当前时间)``。"""
    desc = str(item.get("desc") or "")
    m = _SHOP_DEADLINE_RE.search(desc)
    if not m:
        return "", False
    shop_str = _clean_inline(m.group(1))
    ms = _SHORT_DT_RE.fullmatch(shop_str)
    if not ms:
        return "", False
    s_mon, s_day, s_hr, s_min = (int(ms.group(i)) for i in range(1, 5))

    end_dt = _parse_full_dt(item.get("end"))
    now_dt = _parse_full_dt(updated_str)
    base_year = (end_dt.year if end_dt else (now_dt.year if now_dt else datetime.now().year))
    try:
        shop_dt = datetime(base_year, s_mon, s_day, s_hr, s_min)
    except ValueError:
        return "", False

    # 跨年修正（例如活动 12-28 结束，商店 01-04 截止）
    if end_dt is not None and shop_dt < end_dt - timedelta(days=1):
        try:
            shop_dt = datetime(base_year + 1, s_mon, s_day, s_hr, s_min)
        except ValueError:
            pass
    elif end_dt is None and now_dt is not None and shop_dt < now_dt - timedelta(days=180):
        try:
            shop_dt = datetime(base_year + 1, s_mon, s_day, s_hr, s_min)
        except ValueError:
            pass

    if end_dt is not None and (item.get("status") or "") != "ended":
        # 对进行中/即将开启的活动，仅当商店截止晚于活动关卡结束时才提示
        if shop_dt <= end_dt:
            return "", False

    is_open = (shop_dt > now_dt) if now_dt is not None else False
    return shop_str, is_open


def _finite_progress(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    return max(0.0, min(100.0, f))


def _banner_row_h(item: Dict[str, Any]) -> int:
    has_six = bool(item.get("six_list"))
    has_five = bool(item.get("five_list"))
    has_note = bool(_clean_inline(item.get("note") or ""))
    if has_six and (has_five or has_note):
        return 134
    if has_six:
        return 116
    return 126 if has_note else 116


def _perm_section_h(count: int) -> int:
    if count <= 1:
        return 100
    if count == 2:
        return 224
    if count == 3:
        return 194
    return 216 * 2 + 14  # 2×2 网格


# --------------------------------------------------------------------- Hero


def _render_hero(
    updated: str,
    n_cur: int,
    n_ban: int,
    n_upcoming: int,
    n_perm_recent: int,
    daily_res: Optional[Dict[str, Any]],
) -> Image.Image:
    h = 152
    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero, "RGBA")

    # 顶栏平滑蓝青渐变色条
    for col in range(INNER_W):
        c = _mix_color(UPCOMING_LIGHT, GOOD_LIGHT, col / max(1, INNER_W - 1))
        d.line((col, 0, col, 3), fill=c + (255,))

    # 装饰层（斜纹底 + 左侧环境光晕 + 右侧几何斜角带 + 安全位置水印）
    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco, "RGBA")
    for offset in range(-h, INNER_W, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 8), width=1)
    for rad, alpha in ((140, 10), (98, 13), (62, 16)):
        dd.ellipse((96 - rad, 74 - rad, 96 + rad, 74 + rad), fill=UPCOMING_LIGHT + (alpha,))
    dd.polygon([(INNER_W - 372, 4), (INNER_W, 4), (INNER_W, h), (INNER_W - 418, h)], fill=(255, 255, 255, 5))
    dd.line((INNER_W - 372, 4, INNER_W - 418, h), fill=UPCOMING_LIGHT + (38,), width=1)
    dd.text((INNER_W - 396, 62), "OPERATION CALENDAR", font=T.fonts().title(30), fill=(255, 255, 255, 11), anchor="rm")
    hero.alpha_composite(deco, (0, 0))
    deco.close()

    lib = T.fonts()
    # 左侧主信息
    d.ellipse((28, 31, 34, 37), fill=UPCOMING_LIGHT + (255,))
    d.text((41, 27), "RHODES ISLAND  ·  版本行动日程", font=lib.medium(12), fill=HERO_DIM + (255,), anchor="la")
    d.text((28, 48), "版本日历", font=lib.title(34), fill=HERO_TEXT + (255,), anchor="la")

    # 底部状态胶囊
    f_pill = lib.medium(12)
    upd_clean = _clean_inline(updated) or "—"
    upd_short = upd_clean[5:] if len(upd_clean) > 5 and upd_clean[4] == "-" else upd_clean
    px = 28
    py = 100
    px += _pill(
        d,
        px,
        py,
        f"更新于 {upd_short}",
        f_pill,
        fill=HERO_PANEL_HI,
        fg=HERO_SUB,
        height=25,
        pad=11,
        outline=HERO_BORDER,
    ) + 8
    rot_txt = "PRTS Wiki 活动与卡池总览"
    if isinstance(daily_res, dict):
        wk = _clean_inline(daily_res.get("weekday_cn") or "")
        if daily_res.get("all_open"):
            rot_txt = f"{wk} · 资源全天开放" if wk else "今日资源全天开放"
        else:
            rl = _clean_inline(daily_res.get("reset_left") or "")
            if wk and rl:
                rot_txt = f"{wk} · {rl}"
            elif wk or rl:
                rot_txt = wk or rl
    max_rot_w = max(120.0, float(INNER_W - 24 - (112 * 3 + 20) - 20 - px))
    _pill(
        d,
        px,
        py,
        ellipsize(rot_txt, f_pill, max(80.0, max_rot_w - 22)),
        f_pill,
        fill=(24, 38, 46),
        fg=(138, 224, 200) if isinstance(daily_res, dict) else HERO_SUB,
        height=25,
        pad=11,
        outline=(54, 92, 92) if isinstance(daily_res, dict) else HERO_BORDER,
    )

    # 右侧 3 张不透明深色玻璃统计卡
    if n_upcoming > 0:
        third_stat = ("即将开启", str(n_upcoming), UPCOMING_LIGHT)
    elif n_perm_recent > 0:
        third_stat = ("常驻更新", str(n_perm_recent), PURPLE)
    elif isinstance(daily_res, dict):
        all_res = [
            r
            for r in list(daily_res.get("supply") or []) + list(daily_res.get("chip") or [])
            if isinstance(r, dict)
        ]
        if all_res:
            open_cnt = sum(1 for r in all_res if r.get("open"))
            third_stat = ("今日开放", f"{open_cnt}/{len(all_res)}", GOOD_LIGHT)
        else:
            third_stat = ("即将开启", "0", UPCOMING_LIGHT)
    else:
        third_stat = ("即将开启", "0", UPCOMING_LIGHT)
    stats = [
        ("进行中活动", str(n_cur), GOOD_LIGHT),
        ("当前卡池", str(n_ban), GOLD_LIGHT),
        third_stat,
    ]
    box_w, box_h, gap = 112, 92, 10
    start_x = INNER_W - 24 - (box_w * len(stats) + gap * (len(stats) - 1))
    by = 30
    f_num = lib.title(30)
    f_lab = lib.medium(11)
    for i, (lab, val, col) in enumerate(stats):
        bx = start_x + i * (box_w + gap)
        d.rounded_rectangle(
            (bx, by, bx + box_w, by + box_h),
            radius=12,
            fill=(28, 34, 46, 255),
            outline=HERO_BORDER + (255,),
            width=1,
        )
        d.rounded_rectangle((bx + 1, by + 20, bx + 4, by + box_h - 20), radius=1, fill=col + (255,))
        d.text((bx + box_w / 2 + 2, by + 35), val, font=f_num, fill=col + (255,), anchor="mm")
        d.text((bx + box_w / 2 + 2, by + 68), lab, font=f_lab, fill=HERO_SUB + (255,), anchor="mm")

    return _roundify(hero, RADIUS, aa=2)


# --------------------------------------------------------------------- 各区渲染


def _draw_active_rows(
    canvas: Image.Image,
    d: ImageDraw.ImageDraw,
    top: int,
    items: Sequence[Dict[str, Any]],
    assets: Any,
    fonts: Dict[str, Any],
    updated_str: str,
) -> None:
    featured = len(items) == 1
    tw, th, tr = (336, 108, 12) if featured else (236, 76, 10)
    row_h = 136 if featured else 100
    f_title = fonts["name_lg"] if featured else fonts["name_md"]

    for idx, item in enumerate(items):
        ry = top + idx * row_h
        if idx:
            d.line((MARGIN + CARD_PAD, ry, WIDTH - MARGIN - CARD_PAD, ry), fill=ROW_DIVIDER + (255,), width=1)

        tx = MARGIN + CARD_PAD
        ty = ry + (row_h - th) // 2
        thumb = _thumb(assets, str(item.get("image") or ""), tw, th, tr)
        if thumb is not None:
            canvas.alpha_composite(thumb, (tx, ty))
            thumb.close()
            d.rounded_rectangle((tx, ty, tx + tw - 1, ty + th - 1), radius=tr, outline=CARD_BORDER + (255,), width=1)
        else:
            _draw_poster_placeholder(
                canvas, tx, ty, tw, th, tr, "ACTIVE EVENT", str(item.get("name") or ""), GOOD
            )

        left_txt = _clean_inline(item.get("left") or "")
        urgent = _is_urgent(left_txt)
        l_fg = WARN_TEXT if urgent else GOOD_TEXT
        l_bg = WARN_BG if urgent else GOOD_BG
        l_bd = WARN_BD if urgent else GOOD_BD
        lw = int(math.ceil(fonts["left"].getlength(left_txt))) + 22 if left_txt else 0
        if left_txt:
            rx = WIDTH - MARGIN - CARD_PAD - lw
            ly = ry + (16 if featured else 12)
            _pill(d, rx, ly, left_txt, fonts["left"], fill=l_bg, fg=l_fg, height=28, pad=11, outline=l_bd, radius=9)

        x0 = tx + tw + (20 if featured else 16)
        cx = x0
        line1_cy = ry + (29 if featured else 25)
        kind = _clean_inline(item.get("kind") or "")
        if kind:
            kw = _pill(
                d,
                cx,
                line1_cy - 11,
                _kind_text(kind),
                fonts["pill"],
                fill=GOOD_BG if not urgent else WARN_BG,
                fg=GOOD_TEXT if not urgent else WARN_TEXT,
                height=22,
                pad=9,
                outline=GOOD_BD if not urgent else WARN_BD,
            )
            cx += kw + 10

        name_max = WIDTH - MARGIN - CARD_PAD - lw - 16 - cx
        d.text(
            (cx, line1_cy),
            _clip(str(item.get("name") or "—"), f_title, name_max),
            font=f_title,
            fill=T.TEXT_STRONG + (255,),
            anchor="lm",
        )

        # 第二行：时间区间 + 商店兑换截止提示（若晚于活动结束）
        span_cy = ry + (69 if featured else 53)
        span_txt = _clean_inline(item.get("span") or "")
        shop_txt, _shop_open = _extract_shop_deadline(item, updated_str)
        max_line2 = WIDTH - MARGIN - CARD_PAD - x0
        if shop_txt:
            s_badge = f"商店至 {shop_txt}"
            sw = int(math.ceil(fonts["badge"].getlength(s_badge))) + 18
            span_disp = _clip(span_txt, fonts["span"], max(80.0, max_line2 - sw - 12))
            d.text((x0, span_cy), span_disp, font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="lm")
            sx = int(x0 + fonts["span"].getlength(span_disp) + 10)
            if sx + sw <= WIDTH - MARGIN - CARD_PAD:
                _pill(d, sx, span_cy - 10, s_badge, fonts["badge"], fill=WARN_BG, fg=WARN_TEXT, height=20, pad=9, outline=WARN_BD)
        else:
            d.text((x0, span_cy), _clip(span_txt, fonts["span"], max_line2), font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="lm")

        # 第三行：4× AA 渐变进度条
        pct_val = _finite_progress(item.get("progress"))
        if pct_val is not None:
            pct_txt = f"{pct_val:.0f}%"
            pf = fonts["pct_lg"] if featured else fonts["pct"]
            pw = int(math.ceil(pf.getlength(pct_txt)))
            bar_y = ry + (100 if featured else 74)
            bar_h = 8 if featured else 7
            bar_w = max(48, WIDTH - MARGIN - CARD_PAD - x0 - pw - 14)
            c_l, c_r = (WARN_LIGHT, WARN) if urgent else (GOOD_LIGHT, GOOD)
            _gradient_bar(canvas, x0, bar_y, bar_w, bar_h, pct_val / 100.0, c_l, c_r)
            d.text((WIDTH - MARGIN - CARD_PAD, bar_y + bar_h / 2), pct_txt, font=pf, fill=(WARN_TEXT if urgent else GOOD_TEXT) + (255,), anchor="rm")


def _draw_upcoming_rows(
    canvas: Image.Image,
    d: ImageDraw.ImageDraw,
    top: int,
    items: Sequence[Dict[str, Any]],
    assets: Any,
    fonts: Dict[str, Any],
    updated_str: str,
) -> None:
    tw, th, tr = 236, 76, 10
    row_h = 100
    for idx, item in enumerate(items):
        ry = top + idx * row_h
        if idx:
            d.line((MARGIN + CARD_PAD, ry, WIDTH - MARGIN - CARD_PAD, ry), fill=ROW_DIVIDER + (255,), width=1)

        tx = MARGIN + CARD_PAD
        ty = ry + (row_h - th) // 2
        thumb = _thumb(assets, str(item.get("image") or ""), tw, th, tr)
        if thumb is not None:
            canvas.alpha_composite(thumb, (tx, ty))
            thumb.close()
            d.rounded_rectangle((tx, ty, tx + tw - 1, ty + th - 1), radius=tr, outline=UPCOMING_BD + (255,), width=1)
        else:
            _draw_poster_placeholder(
                canvas, tx, ty, tw, th, tr, "UPCOMING", str(item.get("name") or ""), UPCOMING
            )

        left_txt = _clean_inline(item.get("left") or "")
        lw = int(math.ceil(fonts["left"].getlength(left_txt))) + 22 if left_txt else 0
        if left_txt:
            rx = WIDTH - MARGIN - CARD_PAD - lw
            _pill(d, rx, ry + 18, left_txt, fonts["left"], fill=UPCOMING_BG, fg=UPCOMING, height=28, pad=11, outline=UPCOMING_BD, radius=9)

        x0 = tx + tw + 16
        cx = x0
        line1_cy = ry + 32
        kind = _clean_inline(item.get("kind") or "")
        if kind:
            kw = _pill(
                d, cx, line1_cy - 11, _kind_text(kind), fonts["pill"],
                fill=UPCOMING_BG, fg=UPCOMING, height=22, pad=9, outline=UPCOMING_BD,
            )
            cx += kw + 10
        d.text(
            (cx, line1_cy),
            _clip(str(item.get("name") or "—"), fonts["name_md"], WIDTH - MARGIN - CARD_PAD - lw - 16 - cx),
            font=fonts["name_md"],
            fill=T.TEXT_STRONG + (255,),
            anchor="lm",
        )

        span_cy = ry + 63
        span_txt = _clean_inline(item.get("span") or "")
        shop_txt, _shop_open = _extract_shop_deadline(item, updated_str)
        max_line2 = WIDTH - MARGIN - CARD_PAD - x0
        if shop_txt:
            s_badge = f"商店至 {shop_txt}"
            sw = int(math.ceil(fonts["badge"].getlength(s_badge))) + 18
            span_disp = _clip(span_txt, fonts["span"], max(80.0, max_line2 - sw - 12))
            d.text((x0, span_cy), span_disp, font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="lm")
            sx = int(x0 + fonts["span"].getlength(span_disp) + 10)
            if sx + sw <= WIDTH - MARGIN - CARD_PAD:
                _pill(d, sx, span_cy - 10, s_badge, fonts["badge"], fill=WARN_BG, fg=WARN_TEXT, height=20, pad=9, outline=WARN_BD)
        else:
            d.text((x0, span_cy), _clip(span_txt, fonts["span"], max_line2), font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="lm")


def _draw_banner_rows(
    canvas: Image.Image,
    d: ImageDraw.ImageDraw,
    top: int,
    items: Sequence[Dict[str, Any]],
    assets: Any,
    fonts: Dict[str, Any],
) -> None:
    pw, ph, pr = 184, 100, 10
    ry = top

    for idx, item in enumerate(items):
        rh = _banner_row_h(item)
        if idx:
            d.line((MARGIN + CARD_PAD, ry, WIDTH - MARGIN - CARD_PAD, ry), fill=ROW_DIVIDER + (255,), width=1)

        status = item.get("status") or "current"
        is_up = status == "upcoming"
        accent = UPCOMING if is_up else GOLD
        border_col = UPCOMING_BD if is_up else GOLD_BD

        px_img = MARGIN + CARD_PAD
        py_img = ry + (rh - ph) // 2
        poster = _thumb(assets, str(item.get("image") or ""), pw, ph, pr)
        if poster is not None:
            canvas.alpha_composite(poster, (px_img, py_img))
            poster.close()
            d.rounded_rectangle((px_img, py_img, px_img + pw - 1, py_img + ph - 1), radius=pr, outline=border_col + (255,), width=1)
        else:
            fallback_lbl = _clean_inline(item.get("series") or item.get("name") or "寻访海报")
            _draw_poster_placeholder(
                canvas, px_img, py_img, pw, ph, pr, "HEADHUNTING", fallback_lbl, accent
            )

        x0 = px_img + pw + 18
        right_edge = WIDTH - MARGIN - CARD_PAD

        # 右侧倒计时胶囊
        left_txt = _clean_inline(item.get("left") or "")
        urgent = (not is_up) and _is_urgent(left_txt)
        if urgent:
            l_fg, l_bg, l_bd = WARN_TEXT, WARN_BG, WARN_BD
        elif is_up:
            l_fg, l_bg, l_bd = UPCOMING, UPCOMING_BG, UPCOMING_BD
        elif status == "current":
            l_fg, l_bg, l_bd = GOOD_TEXT, GOOD_BG, GOOD_BD
        else:
            l_fg, l_bg, l_bd = WEAK, WEAK_BG, WEAK_BD
        lw = int(math.ceil(fonts["left"].getlength(left_txt))) + 22 if left_txt else 0
        if left_txt:
            _pill(d, right_edge - lw, ry + 10, left_txt, fonts["left"], fill=l_bg, fg=l_fg, height=26, pad=11, outline=l_bd, radius=8)

        # 第一行：系列徽章 + 卡池名称
        lim_set = {_clean_inline(n) for n in (item.get("limited_ops") or []) if _clean_inline(n)}
        shop_set = {_clean_inline(n) for n in (item.get("shop_ops") or []) if _clean_inline(n)}
        series = _clean_inline(item.get("series") or "")
        if not series:
            series = "限定寻访" if lim_set else "活动寻访"
        if "限定" in series:
            s_bg, s_fg, s_bd = LIMITED_BG, LIMITED, LIMITED_BD
        elif "中坚" in series:
            s_bg, s_fg, s_bd = PURPLE_BG, PURPLE, PURPLE_BD
        else:
            s_bg, s_fg, s_bd = GOLD_BG, GOLD_TEXT, GOLD_BD

        cx = x0
        line1_cy = ry + 23
        sw = _pill(d, cx, line1_cy - 11, series, fonts["pill"], fill=s_bg, fg=s_fg, height=22, pad=9, outline=s_bd)
        cx += sw + 10
        title_txt = str(item.get("calendar_name") or item.get("name") or "—")
        d.text(
            (cx, line1_cy),
            _clip(title_txt, fonts["name_md"], right_edge - lw - 14 - cx),
            font=fonts["name_md"],
            fill=T.TEXT_STRONG + (255,),
            anchor="lm",
        )

        # 第二行：时间区间 + 紧凑内联进度条
        span_txt = _clean_inline(item.get("span") or "")
        span_y = ry + 40
        pct_val = _finite_progress(item.get("progress")) if status == "current" else None
        if pct_val is not None:
            pct_txt = f"{pct_val:.0f}%"
            pw_pct = int(math.ceil(fonts["span_sm"].getlength(pct_txt)))
            bar_w = 132
            bar_x = right_edge - pw_pct - 8 - bar_w
            span_max = max(80.0, float(bar_x - 14 - x0))
            d.text((x0, span_y), _clip(span_txt, fonts["span"], span_max), font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="la")
            c_l, c_r = (WARN_LIGHT, WARN) if urgent else (GOLD_LIGHT, GOLD)
            _gradient_bar(canvas, bar_x, span_y + 5, bar_w, 6, pct_val / 100.0, c_l, c_r)
            d.text((right_edge, span_y + 8), pct_txt, font=fonts["span_sm"], fill=(WARN_TEXT if urgent else GOLD_TEXT) + (255,), anchor="rm")
        else:
            d.text((x0, span_y), _clip(span_txt, fonts["span"], right_edge - x0), font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="la")

        # 第三行：6★ UP 干员芯片（圆形头像 + 完整干员名 + 限定/进店 角标）
        six_names = [_clean_inline(n) for n in (item.get("six_list") or []) if _clean_inline(n)]
        five_names = [_clean_inline(n) for n in (item.get("five_list") or []) if _clean_inline(n)]
        note_txt = _clean_inline(item.get("note") or "")

        if six_names:
            chip_y = ry + (63 if (five_names or note_txt) else 64)
            chip_h = 38
            ax = x0
            shown = 0
            f_ava = fonts["ava"]
            f_tag = fonts["micro"]
            for op_name in six_names[:6]:
                name_disp = _clip(op_name, f_ava, 168.0)
                name_w = int(math.ceil(f_ava.getlength(name_disp)))
                badges: List[Tuple[str, Color, Color, Color]] = []
                if op_name in lim_set:
                    badges.append(("限定", LIMITED_BG, LIMITED, LIMITED_BD))
                if op_name in shop_set:
                    badges.append(("进店", SHOP_BG, SHOP, SHOP_BD))
                b_total = 0
                b_widths: List[int] = []
                for bt, _bf, _bg, _bd in badges:
                    bw = int(math.ceil(f_tag.getlength(bt))) + 10
                    b_widths.append(bw)
                    b_total += 6 + bw
                chip_w = 4 + 32 + 8 + name_w + b_total + 12

                reserve_more = 46 if shown < len(six_names) - 1 else 0
                if shown > 0 and ax + chip_w > right_edge - reserve_more:
                    break

                # 若单个芯片极端超宽，截断 name_disp
                avail_single = right_edge - ax
                if chip_w > avail_single:
                    name_disp = _clip(op_name, f_ava, max(36.0, float(avail_single - 56 - b_total)))
                    name_w = int(math.ceil(f_ava.getlength(name_disp)))
                    chip_w = min(avail_single, 4 + 32 + 8 + name_w + b_total + 12)

                d.rounded_rectangle(
                    (ax, chip_y, ax + chip_w, chip_y + chip_h),
                    radius=10,
                    fill=GOLD_CHIP_BG + (255,),
                    outline=GOLD_BD + (255,),
                    width=1,
                )
                pic = _avatar(assets, op_name, 32)
                if pic is not None:
                    canvas.alpha_composite(pic, (ax + 4, chip_y + 3))
                    pic.close()
                    d.ellipse((ax + 3, chip_y + 2, ax + 36, chip_y + 35), outline=GOLD + (255,), width=2)
                else:
                    d.ellipse((ax + 4, chip_y + 3, ax + 35, chip_y + 34), fill=GOLD_BG + (255,), outline=GOLD + (255,), width=2)
                    d.text((ax + 19, chip_y + 19), op_name[:1], font=f_tag, fill=GOLD_TEXT + (255,), anchor="mm")

                tx = ax + 44
                d.text((tx, chip_y + chip_h / 2), name_disp, font=f_ava, fill=GOLD_TEXT + (255,), anchor="lm")
                tx += name_w
                for (bt, bf, bfg, bbd), bw in zip(badges, b_widths, strict=True):
                    tx += 6
                    _pill(d, tx, chip_y + (chip_h - 18) // 2, bt, f_tag, fill=bf, fg=bfg, height=18, pad=5, outline=bbd, radius=6)
                    tx += bw

                ax += chip_w + 8
                shown += 1

            rest = len(six_names) - shown
            if rest > 0:
                more_txt = f"+{rest}"
                mw = int(math.ceil(f_ava.getlength(more_txt))) + 18
                bx = min(ax, right_edge - mw)
                _pill(d, bx, chip_y + 7, more_txt, f_ava, fill=GOLD_BG, fg=GOLD_TEXT, height=24, pad=9, outline=GOLD_BD)

            # 第四行：5★ UP 干员（若无 5★ 但有 note 则展示 note）
            if five_names:
                parts = [f"{n}(进店)" if n in shop_set else n for n in five_names[:8]]
                if len(five_names) > 8:
                    parts.append(f"等 {len(five_names)} 名")
                five_line = "5★ UP：" + " · ".join(parts)
                d.text((x0, ry + 109), _clip(five_line, fonts["span_sm"], right_edge - x0), font=fonts["span_sm"], fill=T.TEXT_FAINT + (255,), anchor="la")
            elif note_txt:
                d.text((x0, ry + 109), _clip(note_txt, fonts["span_sm"], right_edge - x0), font=fonts["span_sm"], fill=T.TEXT_FAINT + (255,), anchor="la")
        elif note_txt:
            d.text((x0, ry + 72), _clip(note_txt, fonts["note"], right_edge - x0), font=fonts["note"], fill=T.TEXT_DIM + (255,), anchor="la")
        elif five_names:
            parts = [f"{n}(进店)" if n in shop_set else n for n in five_names[:8]]
            d.text((x0, ry + 72), _clip("5★ UP：" + " · ".join(parts), fonts["note"], right_edge - x0), font=fonts["note"], fill=T.TEXT_DIM + (255,), anchor="la")

        ry += rh


def _perm_age_badge(item: Dict[str, Any]) -> Tuple[str, Color, Color, Color]:
    if item.get("new_season"):
        return "新开放", GOOD_BG, GOOD_TEXT, GOOD_BD
    days = item.get("days_ago")
    is_recent = bool(item.get("is_recent_update"))
    if type(days) is int:
        txt = "今天更新" if days == 0 else (f"{days} 天前更新" if is_recent else f"{days} 天前")
    else:
        txt = _clean_inline(item.get("left") or "进行中") or "进行中"
    if is_recent:
        return txt, GOOD_BG, GOOD_TEXT, GOOD_BD
    return txt, WEAK_BG, T.TEXT_DIM, WEAK_BD


def _draw_perm_section(
    canvas: Image.Image,
    d: ImageDraw.ImageDraw,
    top: int,
    items: Sequence[Dict[str, Any]],
    assets: Any,
    fonts: Dict[str, Any],
) -> None:
    count = len(items)
    if count <= 0:
        return
    if count == 1:
        item = items[0]
        tw, th, tr = 236, 76, 10
        row_h = 100
        tx = MARGIN + CARD_PAD
        ty = top + (row_h - th) // 2
        thumb = _thumb(assets, str(item.get("image") or ""), tw, th, tr)
        if thumb is not None:
            canvas.alpha_composite(thumb, (tx, ty))
            thumb.close()
            d.rounded_rectangle((tx, ty, tx + tw - 1, ty + th - 1), radius=tr, outline=PURPLE_BD + (255,), width=1)
        else:
            _draw_poster_placeholder(canvas, tx, ty, tw, th, tr, "PERMANENT", str(item.get("name") or ""), PURPLE)

        b_txt, b_bg, b_fg, b_bd = _perm_age_badge(item)
        bw = int(math.ceil(fonts["badge_md"].getlength(b_txt))) + 20
        _pill(d, WIDTH - MARGIN - CARD_PAD - bw, top + 18, b_txt, fonts["badge_md"], fill=b_bg, fg=b_fg, height=26, pad=10, outline=b_bd, radius=8)

        x0 = tx + tw + 16
        cx = x0
        line1_cy = top + 30
        kind = _clean_inline(item.get("kind") or "")
        if kind:
            cx += _pill(d, cx, line1_cy - 11, _kind_text(kind), fonts["pill"], fill=PURPLE_BG, fg=PURPLE, height=22, pad=9, outline=PURPLE_BD) + 10
        d.text(
            (cx, line1_cy),
            _clip(str(item.get("name") or "—"), fonts["name_md"], WIDTH - MARGIN - CARD_PAD - bw - 16 - cx),
            font=fonts["name_md"],
            fill=T.TEXT_STRONG + (255,),
            anchor="lm",
        )
        upd_title = _clean_inline(item.get("update_title") or "")
        stamp = _clean_inline(item.get("updated") or "")
        stamp_short = stamp[5:10] if len(stamp) >= 10 and stamp[4] == "-" else stamp
        sub_line = f"{stamp_short} · {upd_title}" if (stamp_short and upd_title) else (upd_title or (f"更新于 {stamp_short}" if stamp_short else ""))
        d.text((x0, top + 56), _clip(sub_line, fonts["span"], WIDTH - MARGIN - CARD_PAD - x0), font=fonts["span"], fill=T.TEXT_DIM + (255,), anchor="la")
        return

    if count == 2:
        cols, gap, art_h, card_h = 2, 16, 132, 224
    elif count == 3:
        cols, gap, art_h, card_h = 3, 15, 102, 194
    else:
        cols, gap, art_h, card_h = 2, 16, 124, 216

    row_gap = 14
    card_w = (CONTENT_W - gap * (cols - 1)) // cols
    rem = CONTENT_W - card_w * cols - gap * (cols - 1)

    for idx, item in enumerate(items[:4]):
        r_idx = idx // cols
        c_idx = idx % cols
        cw = card_w + (rem if c_idx == cols - 1 else 0)
        cx0 = MARGIN + CARD_PAD + c_idx * (card_w + gap)
        cy0 = top + r_idx * (card_h + row_gap)

        d.rounded_rectangle(
            (cx0, cy0, cx0 + cw, cy0 + card_h),
            radius=12,
            fill=SUB_BG + (255,),
            outline=SUB_BORDER + (255,),
            width=1,
        )

        # 顶部满宽圆角海报
        art_raw = None
        img_name = str(item.get("image") or "")
        if assets and img_name:
            for req_w in (480, 320):
                try:
                    art_raw = assets.thumb(img_name, req_w)
                except Exception:
                    art_raw = None
                if art_raw is not None:
                    break
        if art_raw is not None:
            try:
                art = _top_rounded_cover(art_raw, cw - 2, art_h, 11)
                canvas.alpha_composite(art, (cx0 + 1, cy0 + 1))
                art.close()
            except Exception:
                _draw_poster_placeholder(canvas, cx0 + 1, cy0 + 1, cw - 2, art_h, 11, "PERMANENT", str(item.get("name") or ""), PURPLE, top_only=True)
        else:
            _draw_poster_placeholder(canvas, cx0 + 1, cy0 + 1, cw - 2, art_h, 11, "PERMANENT", str(item.get("name") or ""), PURPLE, top_only=True)

        d.line((cx0 + 1, cy0 + art_h + 1, cx0 + cw - 2, cy0 + art_h + 1), fill=SUB_BORDER + (255,), width=1)

        # 正文区
        pad = 12
        by = cy0 + art_h + 1
        bx = cx0 + pad
        inner_cw = cw - pad * 2

        # 第一行：模式徽章 + 标题
        tx = bx
        line1_cy = by + 21
        kind = _clean_inline(item.get("kind") or "")
        if kind:
            kw = _pill(d, tx, line1_cy - 10, _kind_text(kind), fonts["micro"], fill=PURPLE_BG, fg=PURPLE, height=20, pad=7, outline=PURPLE_BD)
            tx += kw + 8
        d.text(
            (tx, line1_cy),
            _clip(str(item.get("name") or "—"), fonts["perm_title"], cx0 + cw - pad - tx),
            font=fonts["perm_title"],
            fill=T.TEXT_STRONG + (255,),
            anchor="lm",
        )

        # 第二行：最近更新标题
        stamp = _clean_inline(item.get("updated") or "")
        stamp_short = stamp[5:10] if len(stamp) >= 10 and stamp[4] == "-" else stamp
        upd_title = _clean_inline(item.get("update_title") or "") or (f"更新于 {stamp_short}" if stamp_short else "常规开放中")
        d.text(
            (bx, by + 37),
            _clip(upd_title, fonts["span_sm"], inner_cw),
            font=fonts["span_sm"],
            fill=T.TEXT_DIM + (255,),
            anchor="la",
        )

        # 第三行：日期（左） + 语义化更新年龄胶囊（右）
        b_txt, b_bg, b_fg, b_bd = _perm_age_badge(item)
        bw = int(math.ceil(fonts["micro"].getlength(b_txt))) + 14
        _pill(d, cx0 + cw - pad - bw, by + 60, b_txt, fonts["micro"], fill=b_bg, fg=b_fg, height=20, pad=7, outline=b_bd)
        if stamp_short:
            d.text((bx, by + 70), f"更新 {stamp_short}", font=fonts["micro_reg"], fill=T.TEXT_FAINT + (255,), anchor="lm")


def _draw_daily_resources(
    d: ImageDraw.ImageDraw,
    top: int,
    dr: Dict[str, Any],
    fonts: Dict[str, Any],
) -> None:
    supply = [r for r in (dr.get("supply") or []) if isinstance(r, dict)]
    chip = [r for r in (dr.get("chip") or []) if isinstance(r, dict)]
    panel_h = 74
    gap = 16
    sup_w = 512 if (supply and chip) else CONTENT_W
    chip_w = (CONTENT_W - gap - sup_w) if (supply and chip) else CONTENT_W

    def _draw_panel(px: int, pw: int, title: str, rows: List[Dict[str, Any]], short_map: Dict[str, str]) -> None:
        d.rounded_rectangle((px, top, px + pw, top + panel_h), radius=12, fill=SUB_BG + (255,), outline=SUB_BORDER + (255,), width=1)
        d.text((px + 12, top + 9), title, font=fonts["micro"], fill=T.TEXT_DIM + (255,), anchor="la")
        if not rows:
            return
        c_gap = 6
        inner = pw - 24
        n = len(rows)
        cw = (inner - c_gap * (n - 1)) // n
        rem = inner - cw * n - c_gap * (n - 1)
        cx = px + 12
        cy = top + 28
        ch = 36
        for i, row in enumerate(rows):
            w_i = cw + (rem if i == n - 1 else 0)
            is_open = bool(row.get("open"))
            code = _clean_inline(row.get("code") or "")
            raw_reward = _clean_inline(row.get("reward") or "")
            short_lbl = short_map.get(code, raw_reward.replace("芯片", "").replace(" ", "")[:4])
            if is_open:
                c_fill, c_bd, code_fg, lbl_fg = CARD_BG, GOOD_BD, T.TEXT_STRONG, GOOD_TEXT
            else:
                c_fill, c_bd, code_fg, lbl_fg = (236, 240, 246), (223, 229, 238), T.TEXT_FAINT, T.TEXT_FAINT
            d.rounded_rectangle((cx, cy, cx + w_i, cy + ch), radius=8, fill=c_fill + (255,), outline=c_bd + (255,), width=1)
            if is_open:
                d.ellipse((cx + w_i - 9, cy + 5, cx + w_i - 4, cy + 10), fill=GOOD + (255,))
            d.text((cx + w_i / 2, cy + 12), _clip(code, fonts["res_code"], w_i - 12), font=fonts["res_code"], fill=code_fg + (255,), anchor="mm")
            d.text((cx + w_i / 2, cy + 26), _clip(short_lbl, fonts["res_lbl"], w_i - 8), font=fonts["res_lbl"], fill=lbl_fg + (255,), anchor="mm")
            cx += w_i + c_gap

    x = MARGIN + CARD_PAD
    if supply:
        _draw_panel(x, sup_w, "物资筹备", supply, _SUPPLY_SHORT)
        x += sup_w + gap
    if chip:
        _draw_panel(x, chip_w, "芯片搜索", chip, _CHIP_SHORT)


# --------------------------------------------------------------------- 主入口


def render_calendar(
    snapshot: Dict[str, Any],
    *,
    note: str = "",
    max_events: int = 6,
    max_banners: int = 8,
    assets: Any = None,
) -> Image.Image:
    """把 ``Calendar.snapshot()`` 的结果画成一张版本日历图（罗德岛战术档案风 v2）。"""
    lib = T.fonts()
    fonts: Dict[str, Any] = {
        "name_lg": lib.get(22, 700),
        "name_md": lib.get(19, 700),
        "perm_title": lib.get(15, 700),
        "span": lib.get(13, 400),
        "span_sm": lib.get(12, 400),
        "left": lib.get(13, 700),
        "note": lib.get(13, 400),
        "pill": lib.get(11, 700),
        "badge": lib.get(11, 700),
        "badge_md": lib.get(12, 700),
        "micro": lib.get(11, 700),
        "micro_reg": lib.get(11, 400),
        "ava": lib.get(13, 600),
        "pct": lib.get(12, 700),
        "pct_lg": lib.get(13, 700),
        "res_code": lib.get(11, 700),
        "res_lbl": lib.get(10, 500),
    }

    max_ev = max(0, int(max_events))
    max_bn = max(0, int(max_banners))
    acts = snapshot.get("activities") or {}
    bans = snapshot.get("banners") or {}
    cur_acts: List[Dict[str, Any]] = list(acts.get("current") or [])[:max_ev]
    up_acts: List[Dict[str, Any]] = list(acts.get("upcoming") or [])[:max_ev]
    if "permanent_recent" in snapshot:
        perm_recent: List[Dict[str, Any]] = [
            r for r in (snapshot.get("permanent_recent") or []) if isinstance(r, dict)
        ]
    else:
        perm_recent = [
            r
            for r in (snapshot.get("permanent") or [])
            if isinstance(r, dict) and (r.get("is_recent_update") or r.get("new_season"))
        ]
    perm_acts: List[Dict[str, Any]] = perm_recent[:4]
    cur_bans: List[Dict[str, Any]] = list(bans.get("current") or [])[:max_bn]
    up_bans: List[Dict[str, Any]] = list(bans.get("upcoming") or [])[:max_bn]
    raw_dr = snapshot.get("daily_resources")
    daily_res: Optional[Dict[str, Any]] = (
        raw_dr if (isinstance(raw_dr, dict) and (raw_dr.get("supply") or raw_dr.get("chip"))) else None
    )

    retention = snapshot.get("retention") or {}

    def _safe_ret_int(val: Any, default: int, lo: int = 0) -> int:
        if val is None or isinstance(val, bool):
            return default
        try:
            return max(lo, int(val))
        except (TypeError, ValueError):
            return default

    perm_recent_days = _safe_ret_int(retention.get("permanent_recent_days"), 0, 0)

    updated = str(snapshot.get("updated") or "—")
    n_upcoming = len(acts.get("upcoming") or []) + len(bans.get("upcoming") or [])
    hero = _render_hero(
        updated,
        len(acts.get("current") or []),
        len(bans.get("current") or []),
        n_upcoming,
        len(perm_recent),
        daily_res,
    )

    def _count_sub(shown: int, total_cnt: int) -> str:
        return f"显示 {shown}/{total_cnt} 个" if shown < total_cnt else f"{total_cnt} 个"

    perm_sub = _count_sub(len(perm_acts), len(perm_recent))
    if perm_recent_days > 0:
        perm_sub += f" · 近 {perm_recent_days} 天更新"

    # (标题, 副标题胶囊, 主题色, 渲染类型, 行数据)
    blocks: List[Tuple[str, str, Color, str, List[Dict[str, Any]]]] = []
    if cur_acts:
        blocks.append(("进行中活动", _count_sub(len(cur_acts), len(acts.get("current") or [])), GOOD, "active", cur_acts))
    if daily_res is not None:
        wk = _clean_inline(daily_res.get("weekday_cn") or "")
        dr_sub = (
            f"{wk} · 全天开放" if (wk and daily_res.get("all_open"))
            else (f"{wk} · {_clean_inline(daily_res.get('reset_left') or '')}".strip(" ·") if (wk or daily_res.get("reset_left")) else "今日轮换")
        )
        blocks.append(("今日开放资源", dr_sub, GOOD, "daily", [daily_res]))
    if cur_bans:
        blocks.append(("当前卡池", _count_sub(len(cur_bans), len(bans.get("current") or [])), GOLD, "banner", cur_bans))
    if up_acts:
        blocks.append(("即将开启", _count_sub(len(up_acts), len(acts.get("upcoming") or [])), UPCOMING, "upcoming", up_acts))
    if up_bans:
        blocks.append(("即将开启的卡池", _count_sub(len(up_bans), len(bans.get("upcoming") or [])), UPCOMING, "banner", up_bans))
    if perm_acts:
        blocks.append(("常驻玩法更新", perm_sub, PURPLE, "perm", perm_acts))

    chrome_h = CARD_PAD + 38 + CARD_PAD - 6

    def _rows_height(kind: str, items: List[Dict[str, Any]]) -> int:
        if kind == "active":
            return (136 if len(items) == 1 else 100 * len(items))
        if kind == "upcoming":
            return 100 * len(items)
        if kind == "banner":
            return sum(_banner_row_h(it) for it in items)
        if kind == "perm":
            return _perm_section_h(len(items))
        if kind == "daily":
            return 74
        return 0

    def _item_height(kind: str, item: Dict[str, Any], total_n: int) -> int:
        if kind == "active":
            return 136 if total_n == 1 else 100
        if kind == "upcoming":
            return 100
        if kind == "banner":
            return _banner_row_h(item)
        return 0

    card_heights = [chrome_h + _rows_height(kind, items) for _, _, _, kind, items in blocks]

    footer_h = 38
    max_body_h = max(300, _MAX_CANVAS_H - (MARGIN * 2 + hero.height + footer_h + CARD_GAP * 2))
    fitted_blocks: List[Tuple[str, str, Color, str, List[Dict[str, Any]]]] = []
    fitted_heights: List[int] = []
    used_h = 0
    for blk, ch in zip(blocks, card_heights, strict=True):
        add = ch + (CARD_GAP if fitted_heights else 0)
        if fitted_heights and used_h + add > max_body_h:
            break
        cur_blk, cur_ch = blk, ch
        if cur_ch > max_body_h:
            title, sub_note, accent, kind, items = cur_blk
            avail_rows_h = max(0, max_body_h - chrome_h)
            clipped_items: List[Dict[str, Any]] = []
            acc_h = 0
            for it in items:
                ih = _item_height(kind, it, len(items))
                if clipped_items and acc_h + ih > avail_rows_h:
                    break
                clipped_items.append(it)
                acc_h += ih
            cur_blk = (title, sub_note, accent, kind, clipped_items)
            cur_ch = min(max_body_h, chrome_h + _rows_height(kind, clipped_items))
            add = cur_ch + (CARD_GAP if fitted_heights else 0)
        fitted_blocks.append(cur_blk)
        fitted_heights.append(cur_ch)
        used_h += add
    blocks, card_heights = fitted_blocks, fitted_heights

    body_h = (sum(card_heights) + CARD_GAP * (len(card_heights) - 1)) if card_heights else 112
    total = min(_MAX_CANVAS_H, MARGIN + hero.height + CARD_GAP + body_h + CARD_GAP + footer_h + MARGIN)

    canvas = Image.new("RGBA", (WIDTH, total), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas, "RGBA")

    y = MARGIN
    d.rounded_rectangle((MARGIN - 1, y + 4, MARGIN + INNER_W + 1, y + hero.height + 4), radius=RADIUS + 1, fill=SHADOW_OUTER + (255,))
    d.rounded_rectangle((MARGIN, y + 2, MARGIN + INNER_W, y + hero.height + 2), radius=RADIUS, fill=SHADOW_INNER + (255,))
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    if not blocks:
        _draw_card(d, MARGIN, y, INNER_W, 112)
        d.rounded_rectangle((MARGIN, y + 20, MARGIN + 5, y + 92), radius=2, fill=WEAK + (255,))
        d.text((MARGIN + CARD_PAD + 8, y + 30), "暂时没有可展示的版本内容", font=fonts["name_md"], fill=T.TEXT_DIM + (255,), anchor="la")
        d.text((MARGIN + CARD_PAD + 8, y + 66), "稍后再试，或使用 /ark 日历 刷新 重新拉取。", font=fonts["note"], fill=T.TEXT_FAINT + (255,), anchor="la")
        y += 112 + CARD_GAP
    else:
        for (title, sub_note, accent, kind, items), ch in zip(blocks, card_heights, strict=True):
            _draw_card(d, MARGIN, y, INNER_W, ch)
            if kind == "active":
                _draw_top_wash(canvas, MARGIN + 1, y + 1, INNER_W - 2, min(96, ch - 2), (240, 251, 246), max_alpha=185)
            top = y + CARD_PAD
            top += _card_header(d, MARGIN + CARD_PAD, top, title, accent, sub_note)
            if kind == "active":
                _draw_active_rows(canvas, d, top, items, assets, fonts, updated)
            elif kind == "upcoming":
                _draw_upcoming_rows(canvas, d, top, items, assets, fonts, updated)
            elif kind == "banner":
                _draw_banner_rows(canvas, d, top, items, assets, fonts)
            elif kind == "perm":
                _draw_perm_section(canvas, d, top, items, assets, fonts)
            elif kind == "daily":
                _draw_daily_resources(d, top, items[0], fonts)
            y += ch + CARD_GAP

    # ---- 统一页脚条
    fy = total - MARGIN - footer_h
    d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(226, 231, 240, 255))
    ff = lib.regular(12)
    footer = _clean_inline(note) or "数据来源：PRTS Wiki 活动一览 / 卡池一览（含常驻标准与中坚）"
    stamp_txt = f"快照时间 {updated}"
    stamp_w = ff.getlength(stamp_txt)
    d.text((MARGIN + 16, fy + footer_h / 2), ellipsize(footer, ff, max(160.0, INNER_W - stamp_w - 48)), font=ff, fill=T.TEXT_DIM + (255,), anchor="lm")
    d.text((WIDTH - MARGIN - 16, fy + footer_h / 2), stamp_txt, font=ff, fill=T.TEXT_DIM + (255,), anchor="rm")

    hero.close()
    out_rgb = canvas.convert("RGB")
    canvas.close()
    return out_rgb


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    out = img
    mw = int(max_width or 0)
    if mw > 0 and img.width > mw:
        h = max(1, int(img.height * mw / float(img.width)))
        out = img.resize((mw, h), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()
