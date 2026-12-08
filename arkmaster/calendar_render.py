"""版本日历图片渲染（罗德岛战术档案风）。

一张图从上到下依次展示「进行中 / 活动内容更新 / 即将开启 / 刚结束 / 常驻玩法 / 卡池」，
活动行带官方缩略图与进度条，卡池行带六星干员头像。
"""

from __future__ import annotations

import io
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .calendar import RECENT_END_DAYS
from .textutil import ellipsize

_INLINE_WS_RE = re.compile(r"[\r\n\t]+")


def _clean_inline(val: Any) -> str:
    return _INLINE_WS_RE.sub(" ", str(val or "")).strip()

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
CARD_PAD = 22
CARD_GAP = 14
RADIUS = 14
_MAX_CANVAS_H = 12000

EVENT_ROW_H = 88
PERM_ROW_H = 86
BANNER_ROW_H = 102
PHASE_ROW_H = 60

THUMB_W = 128
THUMB_H = 72
THUMB_R = 10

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

GOOD: Color = (34, 154, 114)
WARN: Color = (232, 122, 46)
WEAK: Color = (146, 154, 168)
UPCOMING: Color = (58, 122, 214)
GOLD: Color = (235, 166, 52)
PURPLE: Color = (138, 104, 216)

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


def _kind_text(kind: str) -> str:
    return _KIND_SHORT.get(kind, kind or "活动")


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    out = img.convert("RGBA")
    out.putalpha(ImageChops.multiply(out.split()[3], _round_mask(out.size, radius)))
    return out


def _pill(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    fill: Color,
    fg: Color,
    height: int = 22,
    pad: int = 9,
) -> int:
    clean = _clean_inline(text)
    width = int(font.getlength(clean)) + pad * 2
    d.rounded_rectangle((x, y, x + width, y + height), radius=height // 2, fill=fill)
    d.text((x + width / 2, y + height / 2), clean, font=font, fill=fg, anchor="mm")
    return width


def _card_header(d: ImageDraw.ImageDraw, x: int, y: int, title: str, accent: Color, sub: str = "") -> int:
    ft = T.fonts().title(20)
    t_clean = _clean_inline(title)
    s_clean = _clean_inline(sub)
    d.rounded_rectangle((x, y + 3, x + 5, y + 22), radius=2, fill=accent)
    d.text((x + 13, y), t_clean, font=ft, fill=T.TITLE, anchor="la")
    if s_clean:
        fs = T.fonts().regular(12)
        d.text((x + 13 + ft.getlength(t_clean) + 10, y + 7), s_clean, font=fs, fill=T.TEXT_FAINT, anchor="la")
    return 36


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


def _thumb(assets, name: str) -> Optional[Image.Image]:
    if not assets or not name:
        return None
    try:
        raw = assets.thumb(name, 320)
        if raw is None:
            return None
        cov = _cover(raw, THUMB_W, THUMB_H)
        try:
            return _roundify(cov, THUMB_R)
        finally:
            cov.close()
    except Exception:
        return None


def _circle(img: Image.Image, size: int) -> Image.Image:
    src = _cover(img, size, size)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    src.putalpha(ImageChops.multiply(src.split()[3], mask))
    mask.close()
    return src


def _avatar(assets, name: str, size: int) -> Optional[Image.Image]:
    if not assets or not name:
        return None
    try:
        raw = assets.avatar(name)
        if raw is None:
            return None
        return _circle(raw, size)
    except Exception:
        return None


def _clip(d: ImageDraw.ImageDraw, text: str, font, max_w: float) -> str:
    if max_w <= 0:
        return ""
    return ellipsize(_clean_inline(text), font, max_w)


def _is_urgent(left_text: str) -> bool:
    return ("小时" in left_text or "分钟" in left_text) and left_text.startswith("剩")


# --------------------------------------------------------------------- Hero


def _render_hero(updated: str, n_cur: int, n_ban: int, n_perm: int) -> Image.Image:
    h = 132
    accent = UPCOMING
    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)
    d.rectangle((0, 0, INNER_W, 4), fill=accent + (255,))

    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    for offset in range(-h, INNER_W, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 9), width=1)
    dd.text((28, h - 10), "OPERATION CALENDAR", font=T.fonts().title(58), fill=(255, 255, 255, 13), anchor="ld")
    hero.alpha_composite(deco, (0, 0))

    d.text((28, 24), "版本日历", font=T.fonts().title(34), fill=HERO_TEXT, anchor="la")
    d.text(
        (28, 72),
        f"更新于 {updated[5:] if len(updated) > 5 else updated}   ·   PRTS Wiki 活动与卡池总览",
        font=T.fonts().regular(14),
        fill=HERO_SUB,
        anchor="la",
    )

    # 右侧 3 枚战术统计方块
    stats = [
        ("进行中活动", str(n_cur), GOOD),
        ("当前卡池", str(n_ban), GOLD),
        ("常驻更新", str(n_perm), PURPLE),
    ]
    box_w = 108
    box_h = 68
    gap = 10
    start_x = INNER_W - 24 - (box_w * len(stats) + gap * (len(stats) - 1))
    by = (h - box_h) // 2 + 2
    f_num = T.fonts().title(26)
    f_lab = T.fonts().regular(11)
    for i, (lab, val, col) in enumerate(stats):
        bx = start_x + i * (box_w + gap)
        d.rounded_rectangle((bx, by, bx + box_w, by + box_h), radius=10, fill=HERO_PANEL, outline=HERO_BORDER, width=1)
        d.text((bx + box_w / 2, by + 24), val, font=f_num, fill=col, anchor="mm")
        d.text((bx + box_w / 2, by + 51), lab, font=f_lab, fill=HERO_DIM, anchor="mm")

    return _roundify(hero, RADIUS)


# --------------------------------------------------------------------- 各区行绘制


def _draw_event_rows(
    img: Image.Image,
    d: ImageDraw.ImageDraw,
    top: int,
    items: Sequence[Dict[str, Any]],
    assets,
    fonts: Dict[str, Any],
    *,
    with_thumb: bool = True,
    perm: bool = False,
) -> None:
    f_name = fonts["name"]
    f_span = fonts["span"]
    f_left = fonts["left"]
    f_pill = fonts["pill"]
    f_badge = fonts["badge"]
    row_h = PERM_ROW_H if perm else EVENT_ROW_H

    for index, item in enumerate(items):
        status = item.get("status") or "current"
        color = _STATUS_COLOR.get(status, WEAK)
        dim = T.TEXT_FAINT if status == "ended" else T.TEXT_STRONG
        ry = top + index * row_h
        if index:
            d.line((MARGIN + CARD_PAD, ry, WIDTH - MARGIN - CARD_PAD, ry), fill=T.DIVIDER, width=1)

        x = MARGIN + CARD_PAD
        if with_thumb:
            ty = ry + (row_h - THUMB_H) // 2
            thumb = _thumb(assets, item.get("image") or "")
            if thumb is not None:
                img.alpha_composite(thumb, (x, ty))
                thumb.close()
                d.rounded_rectangle((x, ty, x + THUMB_W - 1, ty + THUMB_H - 1), radius=THUMB_R, outline=T.DIVIDER, width=1)
            else:
                d.rounded_rectangle((x, ty, x + THUMB_W, ty + THUMB_H), radius=THUMB_R, fill=SUB_BG, outline=T.DIVIDER, width=1)
            x += THUMB_W + 16

        left = _clean_inline(item.get("left") or "")
        if perm:
            days = item.get("days_ago")
            left = "今天更新" if (type(days) is int and days == 0) else (f"{days} 天前更新" if type(days) is int else left)
        urgent = (not perm) and _is_urgent(left)
        left_fg = WARN if urgent else (color if status != "ended" or perm else WEAK)
        left_bg = (254, 240, 232) if urgent else ((234, 248, 242) if status == "current" and not perm else SUB_BG)
        lw = int(f_left.getlength(left)) + 20 if left else 0
        if left:
            rx = WIDTH - MARGIN - CARD_PAD - lw
            d.rounded_rectangle((rx, ry + 14, WIDTH - MARGIN - CARD_PAD, ry + 42), radius=8, fill=left_bg)
            d.text((rx + lw / 2, ry + 28), left, font=f_left, fill=left_fg, anchor="mm")

        cx = x
        kind = _clean_inline(item.get("kind") or item.get("series") or "")
        if kind:
            kw = _pill(d, cx, ry + 16, _kind_text(kind), f_pill, fill=(236, 242, 253), fg=UPCOMING, height=22, pad=9)
            cx += kw + 10
        name_max = WIDTH - MARGIN - CARD_PAD - lw - 18 - cx
        d.text((cx, ry + 15), _clip(d, item.get("name") or "—", f_name, name_max), font=f_name, fill=dim, anchor="la")

        if perm:
            stamp = _clean_inline(item.get("updated") or "")
            span = f"更新于 {stamp[5:]}" if stamp else _clean_inline(item.get("span") or "")
            if item.get("new_season"):
                btext = "新开放"
                bw = int(f_badge.getlength(btext)) + 16
                if f_span.getlength(span) + bw + 10 > name_max:
                    span = _clip(d, span, f_span, name_max - bw - 10)
                d.text((x, ry + 50), span, font=f_span, fill=T.TEXT_DIM, anchor="la")
                bx = int(x + f_span.getlength(span) + 10)
                d.rounded_rectangle((bx, ry + 48, bx + bw, ry + 68), radius=10, fill=(234, 248, 242))
                d.text((bx + bw / 2, ry + 58), btext, font=f_badge, fill=GOOD, anchor="mm")
            else:
                d.text((x, ry + 50), _clip(d, span, f_span, name_max), font=f_span, fill=T.TEXT_DIM, anchor="la")
        else:
            sub = _clean_inline(item.get("span") or "")
            d.text(
                (x, ry + 46),
                _clip(d, sub, f_span, WIDTH - MARGIN - CARD_PAD - lw - 18 - x),
                font=f_span,
                fill=T.TEXT_DIM if status != "ended" else T.TEXT_FAINT,
                anchor="la",
            )
            prog = item.get("progress")
            if status == "current" and not isinstance(prog, bool) and isinstance(prog, (int, float)) and math.isfinite(prog):
                pct_val = min(100.0, max(0.0, float(prog)))
                pct_text = f"{pct_val:.0f}%"
                pw = f_span.getlength(pct_text)
                bx, by = x, ry + 68
                bw = int(max(40, WIDTH - MARGIN - CARD_PAD - x - pw - 14))
                bh = 6
                d.rounded_rectangle((bx, by, bx + bw, by + bh), radius=3, fill=(230, 234, 242))
                fillw = max(bh, int(bw * pct_val / 100.0))
                d.rounded_rectangle((bx, by, bx + fillw, by + bh), radius=3, fill=WARN if urgent else GOOD)
                d.text((bx + bw + 10, by + 3), pct_text, font=f_span, fill=T.TEXT_DIM, anchor="lm")


def _banner_row_h(item: Dict[str, Any]) -> int:
    if item.get("six_list"):
        return BANNER_ROW_H
    return 66 if (item.get("note") or "").strip() else 54


def _draw_banner_rows(
    img: Image.Image,
    d: ImageDraw.ImageDraw,
    top: int,
    items: Sequence[Dict[str, Any]],
    assets,
    fonts: Dict[str, Any],
) -> None:
    f_name = fonts["name"]
    f_left = fonts["left"]
    f_pill = fonts["pill"]
    f_ava = fonts["ava"]

    ry = top
    for index, item in enumerate(items):
        status = item.get("status") or "current"
        color = _STATUS_COLOR.get(status, WEAK)
        dim = T.TEXT_FAINT if status == "ended" else T.TEXT_STRONG
        if index:
            d.line((MARGIN + CARD_PAD, ry, WIDTH - MARGIN - CARD_PAD, ry), fill=T.DIVIDER, width=1)

        x = MARGIN + CARD_PAD
        left = _clean_inline(item.get("left") or "")
        urgent = _is_urgent(left)
        left_fg = WARN if urgent else color
        left_bg = (254, 240, 232) if urgent else ((234, 248, 242) if status == "current" else SUB_BG)
        lw = int(f_left.getlength(left)) + 20 if left else 0
        if left:
            rx = WIDTH - MARGIN - CARD_PAD - lw
            d.rounded_rectangle((rx, ry + 12, WIDTH - MARGIN - CARD_PAD, ry + 40), radius=8, fill=left_bg)
            d.text((rx + lw / 2, ry + 26), left, font=f_left, fill=left_fg, anchor="mm")

        series = _clean_inline(item.get("series") or item.get("section") or "")
        if series:
            kw = _pill(d, x, ry + 14, series, f_pill, fill=(253, 243, 224), fg=(178, 110, 20), height=22, pad=9)
            x += kw + 10
        name_max = WIDTH - MARGIN - CARD_PAD - lw - 18 - x
        d.text(
            (x, ry + 13),
            _clip(d, item.get("calendar_name") or item.get("name") or "—", f_name, name_max),
            font=f_name,
            fill=dim,
            anchor="la",
        )

        note_text = _clean_inline(item.get("note") or "")
        if note_text and not item.get("six_list"):
            d.text(
                (MARGIN + CARD_PAD, ry + 42),
                _clip(d, note_text, fonts["note"], INNER_W - CARD_PAD * 2),
                font=fonts["note"],
                fill=T.TEXT_FAINT,
                anchor="la",
            )

        ax = MARGIN + CARD_PAD
        ay = ry + 48
        six_names = item.get("six_list") or []
        shown = 0
        for op_name in six_names[:6]:
            op_clean = _clean_inline(op_name)
            pic = _avatar(assets, op_clean, 44)
            if pic is not None:
                img.alpha_composite(pic, (ax, ay))
                pic.close()
                d.ellipse((ax - 1, ay - 1, ax + 44, ay + 44), outline=GOLD, width=2)
            else:
                d.ellipse((ax, ay, ax + 44, ay + 44), fill=SUB_BG, outline=GOLD, width=2)
            label = _clip(d, op_clean, f_ava, 78)
            d.text((ax + 51, ay + 22), label, font=f_ava, fill=(154, 102, 24), anchor="lm")
            ax += 44 + 7 + int(f_ava.getlength(label)) + 16
            shown += 1
            if ax > WIDTH - MARGIN - CARD_PAD - 110:
                break

        rest = len(six_names) - shown
        if rest > 0:
            badge = f"+{rest}"
            bw = int(f_ava.getlength(badge)) + 20
            bx = min(ax, WIDTH - MARGIN - CARD_PAD - bw)
            d.rounded_rectangle((bx, ay + 10, bx + bw, ay + 34), radius=12, fill=(253, 243, 224))
            d.text((bx + bw / 2, ay + 22), badge, font=f_ava, fill=(154, 102, 24), anchor="mm")
        ry += _banner_row_h(item)


def _draw_phase_rows(d: ImageDraw.ImageDraw, top: int, items: List[Dict[str, Any]], fonts: Dict[str, Any]) -> None:
    y = top
    for index, item in enumerate(items):
        if index:
            d.line((MARGIN + CARD_PAD, y, WIDTH - MARGIN - CARD_PAD, y), fill=T.DIVIDER, width=1)
        pill_w = _pill(
            d,
            MARGIN + CARD_PAD,
            y + 10,
            item.get("activity") or "",
            fonts["pill"],
            fill=(236, 242, 253),
            fg=UPCOMING,
            height=24,
            pad=9,
        )
        left = _clean_inline(item.get("left") or "")
        status = item.get("status")
        color = {"current": GOOD, "upcoming": UPCOMING}.get(status, T.TEXT_DIM)
        bg = (234, 248, 242) if status == "current" else SUB_BG
        lw = int(fonts["left"].getlength(left)) + 20 if left else 0
        if left:
            rx = WIDTH - MARGIN - CARD_PAD - lw
            d.rounded_rectangle((rx, y + 10, WIDTH - MARGIN - CARD_PAD, y + 36), radius=8, fill=bg)
            d.text((rx + lw / 2, y + 23), left, font=fonts["left"], fill=color, anchor="mm")

        title_x = MARGIN + CARD_PAD + pill_w + 12
        title = _clip(d, item.get("title") or "", fonts["name"], WIDTH - MARGIN - CARD_PAD - lw - 16 - title_x)
        d.text((title_x, y + 10), title, font=fonts["name"], fill=T.TEXT_STRONG, anchor="la")
        span = _clip(d, item.get("span") or "", fonts["span"], WIDTH - MARGIN - CARD_PAD - lw - 16 - title_x)
        d.text((title_x, y + 36), span, font=fonts["span"], fill=T.TEXT_DIM, anchor="la")
        y += PHASE_ROW_H


# --------------------------------------------------------------------- 主入口


def render_calendar(
    snapshot: Dict[str, Any],
    *,
    note: str = "",
    max_events: int = 6,
    max_banners: int = 8,
    assets: Any = None,
) -> Image.Image:
    """把 ``Calendar.snapshot()`` 的结果画成一张日历图（统一罗德岛战术档案风）。"""
    lib = T.fonts()
    fonts: Dict[str, Any] = {
        "name": lib.get(18, 600),
        "span": lib.get(13, 400),
        "left": lib.get(14, 600),
        "note": lib.get(13, 400),
        "pill": lib.get(12, 700),
        "badge": lib.get(12, 700),
        "ava": lib.get(13, 600),
    }

    max_ev = max(0, int(max_events))
    max_bn = max(0, int(max_banners))
    acts = snapshot.get("activities") or {}
    bans = snapshot.get("banners") or {}
    cur_acts: List[Dict[str, Any]] = (acts.get("current") or [])[:max_ev]
    up_acts: List[Dict[str, Any]] = (acts.get("upcoming") or [])[:max_ev]
    end_acts: List[Dict[str, Any]] = (acts.get("ended") or [])[:max_ev]
    all_perm_recent: List[Dict[str, Any]] = list(snapshot.get("permanent_recent") or [])
    all_perm_regular: List[Dict[str, Any]] = list(snapshot.get("permanent_regular") or [])
    all_perm: List[Dict[str, Any]] = (
        (all_perm_recent + all_perm_regular)
        if (all_perm_recent or all_perm_regular)
        else list(snapshot.get("permanent") or [])
    )
    perm_acts: List[Dict[str, Any]] = all_perm[:4]
    phases: List[Dict[str, Any]] = (snapshot.get("phases") or [])[:6]
    cur_bans: List[Dict[str, Any]] = (bans.get("current") or [])[:max_bn]
    up_bans: List[Dict[str, Any]] = (bans.get("upcoming") or [])[:max_bn]

    retention = snapshot.get("retention") or {}

    def _safe_ret_int(val: Any, default: int, lo: int = 0) -> int:
        if val is None or isinstance(val, bool):
            return default
        try:
            return max(lo, int(val))
        except (TypeError, ValueError):
            return default

    recent_days = _safe_ret_int(retention.get("recent_ended_days"), RECENT_END_DAYS, 0)
    phase_up_days = _safe_ret_int(retention.get("phase_upcoming_days"), 30, 1)
    phase_open_days = _safe_ret_int(retention.get("phase_opened_days"), 3, 0)

    updated = snapshot.get("updated") or "—"
    hero = _render_hero(
        updated,
        len(acts.get("current") or []),
        len(bans.get("current") or []),
        len(all_perm),
    )

    def _count_sub(shown: int, total_cnt: int) -> str:
        return f"显示 {shown}/{total_cnt} 个" if shown < total_cnt else f"{total_cnt} 个"

    phase_sub = (
        f"最近 {phase_open_days} 天已开放 · 未来 {phase_up_days} 天预告"
        if phase_open_days > 0
        else f"未来 {phase_up_days} 天即将开放"
    )
    perm_sub = _count_sub(len(perm_acts), len(all_perm))
    if all_perm_recent:
        perm_sub += f"（近期更新 {len(all_perm_recent)} 项）"

    # (标题, 备注, 主题色, 行数据, 行高, 是否含缩略图, 是否常驻, 渲染器)
    blocks: List[Tuple[str, str, Color, List[Dict[str, Any]], int, bool, bool, str]] = []
    if cur_acts:
        blocks.append(("进行中活动", _count_sub(len(cur_acts), len(acts.get("current") or [])), GOOD, cur_acts, EVENT_ROW_H, True, False, "event"))
    if phases:
        blocks.append(("活动内容更新", phase_sub, UPCOMING, phases, PHASE_ROW_H, False, False, "phase"))
    if up_acts:
        blocks.append(("即将开启", _count_sub(len(up_acts), len(acts.get("upcoming") or [])), UPCOMING, up_acts, EVENT_ROW_H, True, False, "event"))
    if end_acts:
        blocks.append(("刚结束", f"最近 {recent_days} 天内", WEAK, end_acts, EVENT_ROW_H, True, False, "event"))
    if perm_acts:
        blocks.append(("常驻玩法更新", perm_sub, PURPLE, perm_acts, PERM_ROW_H, True, True, "event"))
    if cur_bans:
        blocks.append(("当前卡池", _count_sub(len(cur_bans), len(bans.get("current") or [])), GOLD, cur_bans, BANNER_ROW_H, False, False, "banner"))
    if up_bans:
        blocks.append(("即将开启的卡池", _count_sub(len(up_bans), len(bans.get("upcoming") or [])), GOLD, up_bans, BANNER_ROW_H, False, False, "banner"))

    card_heights: List[int] = []
    for _, _, _, items, row_h, _wt, _pm, kind in blocks:
        rows_h = sum(_banner_row_h(item) for item in items) if kind == "banner" else row_h * len(items)
        card_heights.append(CARD_PAD + 36 + rows_h + CARD_PAD - 6)

    footer_h = 40
    max_body_h = max(300, _MAX_CANVAS_H - (MARGIN * 2 + hero.height + footer_h + CARD_GAP * 2))
    fitted_blocks = []
    fitted_heights: List[int] = []
    used_h = 0
    chrome_h = CARD_PAD + 36 + CARD_PAD - 6
    for blk, ch in zip(blocks, card_heights, strict=True):
        add = ch + (CARD_GAP if fitted_heights else 0)
        if fitted_heights and used_h + add > max_body_h:
            break
        cur_blk, cur_ch = blk, ch
        if cur_ch > max_body_h:
            # 首块自身超限时按可用行高同步裁剪 items，防止行内容溢出覆盖页脚
            title, sub_note, accent, items, row_h, wt, pm, kind = cur_blk
            avail_rows_h = max(0, max_body_h - chrome_h)
            clipped_items: List[Dict[str, Any]] = []
            acc_h = 0
            for it in items:
                ih = _banner_row_h(it) if kind == "banner" else row_h
                if clipped_items and acc_h + ih > avail_rows_h:
                    break
                clipped_items.append(it)
                acc_h += ih
            cur_blk = (title, sub_note, accent, clipped_items, row_h, wt, pm, kind)
            cur_ch = min(max_body_h, chrome_h + acc_h)
            add = cur_ch + (CARD_GAP if fitted_heights else 0)
        fitted_blocks.append(cur_blk)
        fitted_heights.append(cur_ch)
        used_h += add
    blocks, card_heights = fitted_blocks, fitted_heights

    body_h = (sum(card_heights) + CARD_GAP * (len(card_heights) - 1)) if card_heights else 110
    total = min(_MAX_CANVAS_H, MARGIN + hero.height + CARD_GAP + body_h + CARD_GAP + footer_h + MARGIN)

    canvas = Image.new("RGBA", (WIDTH, total), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)

    y = MARGIN
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    if not blocks:
        d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + 110), radius=RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        d.text((MARGIN + CARD_PAD, y + 28), "暂时没有可展示的版本内容", font=fonts["name"], fill=T.TEXT_DIM, anchor="la")
        d.text((MARGIN + CARD_PAD, y + 62), "稍后再试，或使用 /ark 日历 刷新 重新拉取。", font=fonts["note"], fill=T.TEXT_FAINT, anchor="la")
        y += 110 + CARD_GAP
    else:
        for (title, sub_note, accent, items, _row_h, with_thumb, perm, kind), ch in zip(blocks, card_heights, strict=True):
            d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + ch), radius=RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
            top = y + CARD_PAD
            top += _card_header(d, MARGIN + CARD_PAD, top, title, accent, sub_note)
            if kind == "banner":
                _draw_banner_rows(canvas, d, top, items, assets, fonts)
            elif kind == "phase":
                _draw_phase_rows(d, top, items, fonts)
            else:
                _draw_event_rows(canvas, d, top, items, assets, fonts, with_thumb=with_thumb, perm=perm)
            y += ch + CARD_GAP

    # ---- 统一页脚条
    fy = total - MARGIN - footer_h
    d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(228, 232, 240))
    ff = lib.get(12, 400)
    footer = note or "数据来源：PRTS Wiki 活动一览 / 卡池一览（含常驻标准与中坚）"
    stamp_txt = f"快照时间 {updated}"
    stamp_w = ff.getlength(stamp_txt)
    d.text((MARGIN + 16, fy + footer_h / 2), ellipsize(footer, ff, max(160.0, INNER_W - stamp_w - 48)), font=ff, fill=T.TEXT_DIM, anchor="lm")
    d.text((WIDTH - MARGIN - 16, fy + footer_h / 2), stamp_txt, font=ff, fill=T.TEXT_DIM, anchor="rm")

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
