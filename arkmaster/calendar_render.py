"""版本日历图片渲染。

版式与 PRTS 首页的活动总览同构：一张图从上到下依次是「进行中 / 即将开启 /
刚结束 / 常驻玩法 / 卡池」，活动行带官方活动图缩略图，卡池行带干员头像。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

from . import theme as T
from .calendar import CN_TZ, RECENT_END_DAYS

WIDTH = 1080
MARGIN = 22
PAD = 26
RADIUS = 14

EVENT_ROW_H = 86
PERM_ROW_H = 86
BANNER_ROW_H = 100
PHASE_ROW_H = 60

THUMB_W = 124
THUMB_H = 70
THUMB_R = 10

GOOD = (46, 160, 120)
WARN = (222, 122, 62)
WEAK = (150, 150, 160)
UPCOMING = (58, 130, 210)
GOLD = (222, 176, 86)
PURPLE = (150, 128, 214)

_STATUS_COLOR = {
    "current": GOOD,
    "upcoming": UPCOMING,
    "ended": WEAK,
}

# 活动分类的简称，太长会把行挤爆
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


def _pill(d: ImageDraw.ImageDraw, x: int, y: int, text: str, font, *,
          fill: Tuple[int, int, int], fg: Tuple[int, int, int],
          height: int = 24, pad: int = 10) -> int:
    """画一个圆角标签，返回宽度。"""
    width = int(d.textlength(text, font=font)) + pad * 2
    d.rounded_rectangle((x, y, x + width, y + height), radius=height // 2, fill=fill)
    d.text((x + pad, y + (height - font.size) // 2 - 1), text, font=font, fill=fg)
    return width


def _section(d: ImageDraw.ImageDraw, y: int, title: str, note: str,
             f_head, f_note, width: int, height: int) -> int:
    d.text((MARGIN, y), title, font=f_head, fill=T.TEXT_STRONG)
    if note:
        nw = d.textlength(note, font=f_note)
        d.text((width - MARGIN - nw, y + 5), note, font=f_note, fill=T.TEXT_FAINT)
    return y + height


def _cover(img: Image.Image, w: int, h: int) -> Image.Image:
    """等比缩放后居中裁切，铺满目标框。"""
    src = img.convert("RGBA")
    scale = max(w / max(1, src.width), h / max(1, src.height))
    size = (max(1, int(round(src.width * scale))), max(1, int(round(src.height * scale))))
    resized = src.resize(size, Image.LANCZOS)
    left = max(0, (resized.width - w) // 2)
    top = max(0, (resized.height - h) // 2)
    return resized.crop((left, top, left + w, top + h))


def _rounded(img: Image.Image, radius: int) -> Image.Image:
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _thumb(assets, name: str) -> Optional[Image.Image]:
    """活动缩略图：拿不到就返回 None，调用方画占位方块。"""
    if not assets or not name:
        return None
    try:
        raw = assets.thumb(name, 320)
    except Exception:
        return None
    if raw is None:
        return None
    return _rounded(_cover(raw, THUMB_W, THUMB_H), THUMB_R)


def _circle(img: Image.Image, size: int) -> Image.Image:
    src = _cover(img, size, size)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(src, (0, 0), mask)
    return out


def _avatar(assets, name: str, size: int) -> Optional[Image.Image]:
    if not assets or not name:
        return None
    try:
        raw = assets.avatar(name)
    except Exception:
        return None
    if raw is None:
        return None
    return _circle(raw, size)


def _placeholder_thumb(d: ImageDraw.ImageDraw, x: int, y: int) -> None:
    d.rounded_rectangle((x, y, x + THUMB_W, y + THUMB_H), radius=THUMB_R, fill=T.ACCENT_SOFT)


def _clip(d: ImageDraw.ImageDraw, text: str, font, max_w: float) -> str:
    if max_w <= 0:
        return ""
    if d.textlength(text, font=font) <= max_w:
        return text
    while text and d.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def _draw_event_rows(img: Image.Image, d: ImageDraw.ImageDraw, top: int,
                     items: Sequence[Dict[str, Any]], assets, fonts: Dict[str, Any],
                     *, with_thumb: bool = True, perm: bool = False) -> None:
    f_name = fonts["name"]
    f_span = fonts["span"]
    f_left = fonts["left"]
    f_pill = fonts["pill"]
    f_badge = fonts["badge"]
    row_h = PERM_ROW_H if perm else EVENT_ROW_H

    for index, item in enumerate(items):
        status = item.get("status") or "current"
        color = _STATUS_COLOR.get(status, WEAK)
        dim = T.TEXT_FAINT if status == "ended" else T.TEXT
        ry = top + 4 + index * row_h
        if index:
            d.line((MARGIN + PAD, ry, WIDTH - MARGIN - PAD, ry), fill=T.DIVIDER, width=1)

        x = MARGIN + PAD
        if with_thumb:
            ty = ry + (row_h - THUMB_H) // 2
            thumb = _thumb(assets, item.get("image") or "")
            if thumb is not None:
                img.paste(thumb, (x, ty), thumb)
            else:
                _placeholder_thumb(d, x, ty)
            x += THUMB_W + 16

        left = item.get("left") or ""
        if perm:
            days = item.get("days_ago")
            left = "今天更新" if days == 0 else (f"{days} 天前更新" if isinstance(days, int) else left)
        lw = d.textlength(left, font=f_left)
        d.text((WIDTH - MARGIN - PAD - lw, ry + 16), left, font=f_left,
               fill=color if status != "ended" or perm else WEAK)

        # 第一行：分类标签 + 名称
        cx = x
        kind = item.get("kind") or item.get("series") or ""
        if kind:
            kw = _pill(d, cx, ry + 14, _kind_text(kind), f_pill,
                       fill=T.ACCENT_SOFT, fg=T.ACCENT, height=22, pad=9)
            cx += kw + 10
        name_max = WIDTH - MARGIN - PAD - lw - 22 - cx
        d.text((cx, ry + 14), _clip(d, item.get("name") or "—", f_name, name_max),
               font=f_name, fill=dim)

        # 第二行：时间区间 / 更新时间
        if perm:
            stamp = item.get("updated") or ""
            span = f"更新于 {stamp[5:]}" if stamp else (item.get("span") or "")
            if item.get("new_season"):
                btext = "新开放"
                bw = d.textlength(btext, font=f_badge) + 16
                if d.textlength(span, font=f_span) + bw + 10 > name_max:
                    span = _clip(d, span, f_span, name_max - bw - 10)
                d.text((cx, ry + 48), span, font=f_span, fill=T.TEXT_DIM)
                bx = cx + d.textlength(span, font=f_span) + 10
                d.rounded_rectangle((bx, ry + 46, bx + bw, ry + 68), radius=11, fill=(240, 246, 238))
                d.text((bx + 8, ry + 49), btext, font=f_badge, fill=GOOD)
            else:
                d.text((cx, ry + 48), _clip(d, span, f_span, name_max), font=f_span, fill=T.TEXT_DIM)
        else:
            sub = item.get("span") or ""
            d.text((cx, ry + 46), _clip(d, sub, f_span, name_max), font=f_span,
                   fill=T.TEXT_DIM if status != "ended" else T.TEXT_FAINT)
            # 进行中活动：底部加一条进度条 + 百分比
            prog = item.get("progress")
            if status == "current" and isinstance(prog, (int, float)):
                pct_text = f"{prog:.0f}%"
                pw = d.textlength(pct_text, font=f_span)
                bx, by = cx, ry + 64
                bw = int(max(40, name_max - pw - 14))
                bh = 6
                d.rounded_rectangle((bx, by, bx + bw, by + bh), radius=3, fill=T.DIVIDER)
                fillw = max(bh, int(bw * min(100.0, max(0.0, prog)) / 100))
                d.rounded_rectangle((bx, by, bx + fillw, by + bh), radius=3, fill=T.ACCENT)
                d.text((bx + bw + 12, by - 4), pct_text, font=f_span, fill=T.TEXT_DIM)


def _banner_row_h(item: Dict[str, Any]) -> int:
    """有 up 六星头像的池子留出头像行，只带说明的池子压缩高度。"""
    if item.get("six_list"):
        return BANNER_ROW_H
    return 64 if (item.get("note") or "").strip() else 54


def _draw_banner_rows(img: Image.Image, d: ImageDraw.ImageDraw, top: int,
                      items: Sequence[Dict[str, Any]], assets,
                      fonts: Dict[str, Any]) -> None:
    f_name = fonts["name"]
    f_left = fonts["left"]
    f_pill = fonts["pill"]
    f_ava = fonts["ava"]

    for index, item in enumerate(items):
        status = item.get("status") or "current"
        color = _STATUS_COLOR.get(status, WEAK)
        dim = T.TEXT_FAINT if status == "ended" else T.TEXT
        ry = top + 4 + sum(_banner_row_h(prev) for prev in items[:index])
        if index:
            d.line((MARGIN + PAD, ry, WIDTH - MARGIN - PAD, ry), fill=T.DIVIDER, width=1)

        x = MARGIN + PAD
        left = item.get("left") or ""
        lw = d.textlength(left, font=f_left)
        d.text((WIDTH - MARGIN - PAD - lw, ry + 14), left, font=f_left, fill=color)

        series = item.get("series") or item.get("section") or ""
        if series:
            kw = _pill(d, x, ry + 12, series, f_pill, fill=(248, 238, 226), fg=(178, 118, 44),
                       height=22, pad=9)
            x += kw + 10
        name_max = WIDTH - MARGIN - PAD - lw - 22 - x
        d.text((x, ry + 12), _clip(d, item.get("calendar_name") or item.get("name") or "—",
                                   f_name, name_max), font=f_name, fill=dim)

        # 没有 up 六星的池子（中坚甄选这类）用一行说明代替头像条
        note_text = (item.get("note") or "").strip()
        if note_text and not item.get("six_list"):
            d.text((MARGIN + PAD, ry + 40),
                   _clip(d, note_text, fonts["note"], WIDTH - MARGIN * 2 - PAD * 2),
                   font=fonts["note"], fill=T.TEXT_FAINT)

        # 只画 up 六星头像（金圈 46px）；五星不展示，避免画面拥挤
        ax = MARGIN + PAD
        ay = ry + 48
        six_names = item.get("six_list") or []
        shown = 0
        for op_name in six_names[:6]:
            pic = _avatar(assets, op_name, 46)
            if pic is not None:
                d.ellipse((ax - 2, ay - 2, ax + 47, ay + 47), outline=GOLD, width=2)
                img.paste(pic, (ax, ay), pic)
            else:
                d.ellipse((ax, ay, ax + 46, ay + 46), fill=T.ACCENT_SOFT, outline=GOLD, width=2)
            label = _clip(d, op_name, f_ava, 74)
            d.text((ax + 53, ay + 13), label, font=f_ava, fill=(150, 106, 32))
            ax += 46 + 7 + int(d.textlength(label, font=f_ava)) + 14
            shown += 1
            if ax > WIDTH - MARGIN - PAD - 120:
                break

        # 放不下的干员用 +N 提示，别让人以为池里只有这几个
        rest = len(six_names) - shown
        if rest > 0:
            badge = f"+{rest}"
            bw = int(d.textlength(badge, font=f_ava)) + 22
            bx = min(ax, WIDTH - MARGIN - PAD - bw)
            d.rounded_rectangle((bx, ay + 9, bx + bw, ay + 37), radius=14, fill=T.ACCENT_SOFT)
            d.text((bx + 11, ay + 13), badge, font=f_ava, fill=(150, 106, 32))


def _draw_phase_rows(d: Any, top: int, items: List[Dict[str, Any]],
                     fonts: Dict[str, Any]) -> None:
    """活动内容更新：左 pill = 活动简称，中间 = 阶段名，右侧 = 已开放 / X 后开放。"""
    y = top + 8
    for index, item in enumerate(items):
        if index:
            d.line((MARGIN + PAD, y - 4, WIDTH - MARGIN - PAD, y - 4),
                   fill=T.DIVIDER, width=1)
        pill_w = _pill(d, MARGIN + PAD, y + 4, item.get("activity") or "",
                       fonts["pill"], fill=T.ACCENT_SOFT, fg=T.ACCENT, height=26)
        left = item.get("left") or ""
        status = item.get("status")
        color = {"current": GOOD, "upcoming": UPCOMING}.get(status, T.TEXT_DIM)
        lw = d.textlength(left, font=fonts["left"])
        d.text((WIDTH - MARGIN - PAD - lw, y + 6), left, font=fonts["left"], fill=color)
        title_x = MARGIN + PAD + pill_w + 12
        title = item.get("title") or ""
        title = _clip(d, title, fonts["name"], WIDTH - MARGIN - PAD - lw - 16 - title_x)
        d.text((title_x, y + 2), title, font=fonts["name"], fill=T.TEXT_STRONG)
        span = item.get("span") or ""
        d.text((title_x, y + 28), span, font=fonts["span"], fill=T.TEXT_DIM)
        y += PHASE_ROW_H


def render_calendar(snapshot: Dict[str, Any], *, note: str = "",
                    max_events: int = 6, max_banners: int = 8,
                    assets: Any = None) -> Image.Image:
    """把 ``Calendar.snapshot()`` 的结果画成一张日历图。"""
    lib = T.fonts()
    fonts: Dict[str, Any] = {
        "title": lib.get(30, 700),
        "sub": lib.get(17, 400),
        "head": lib.get(20, 700),
        "name": lib.get(20, 600),
        "span": lib.get(14, 400),
        "left": lib.get(17, 600),
        "note": lib.get(14, 400),
        "pill": lib.get(13, 700),
        "badge": lib.get(13, 700),
        "ava": lib.get(13, 500),
    }

    acts = snapshot.get("activities") or {}
    bans = snapshot.get("banners") or {}
    cur_acts: List[Dict[str, Any]] = (acts.get("current") or [])[:max_events]
    up_acts: List[Dict[str, Any]] = (acts.get("upcoming") or [])[:max_events]
    end_acts: List[Dict[str, Any]] = (acts.get("ended") or [])[:max_events]
    perm_acts: List[Dict[str, Any]] = (snapshot.get("permanent") or [])[:4]
    phases: List[Dict[str, Any]] = (snapshot.get("phases") or [])[:6]
    cur_bans: List[Dict[str, Any]] = (bans.get("current") or [])[:max_banners]
    up_bans: List[Dict[str, Any]] = (bans.get("upcoming") or [])[:max_banners]

    head_h = 104
    # (标题, 备注, 行数据, 行高, 是否含缩略图, 是否常驻, 行渲染器)
    blocks: List[Tuple[str, str, List[Dict[str, Any]], int, bool, bool, str]] = []
    if cur_acts:
        blocks.append(("进行中活动", f"{len(acts.get('current') or [])} 个", cur_acts,
                       EVENT_ROW_H, True, False, "event"))
    if phases:
        blocks.append(("活动内容更新", "最近与未来一个月的节点", phases,
                       PHASE_ROW_H, False, False, "phase"))
    if up_acts:
        blocks.append(("即将开启", f"{len(acts.get('upcoming') or [])} 个", up_acts,
                       EVENT_ROW_H, True, False, "event"))
    if end_acts:
        blocks.append(("刚结束", f"最近 {RECENT_END_DAYS} 天内", end_acts,
                       EVENT_ROW_H, True, False, "event"))
    if perm_acts:
        blocks.append(("常驻玩法更新", f"{len(perm_acts)} 个", perm_acts,
                       PERM_ROW_H, True, True, "event"))
    if cur_bans:
        blocks.append(("当前卡池", f"{len(bans.get('current') or [])} 个", cur_bans,
                       BANNER_ROW_H, False, False, "banner"))
    if up_bans:
        blocks.append(("即将开启的卡池", f"{len(bans.get('upcoming') or [])} 个", up_bans,
                       BANNER_ROW_H, False, False, "banner"))

    body_h = 0
    for _, _, items, row_h, *rest in blocks:
        kind = rest[-1]
        if kind == "banner":
            rows_h = sum(_banner_row_h(item) for item in items)
        else:
            rows_h = row_h * len(items)
        body_h += 30 + 10 + rows_h + 8
    if not blocks:
        body_h = 120

    total = MARGIN + head_h + 18 + body_h + 34 + MARGIN
    img = Image.new("RGB", (WIDTH, total), T.PAGE_BG)
    d = ImageDraw.Draw(img)

    # ---------------------------------------------------------------- 横幅
    y = MARGIN
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + head_h), radius=RADIUS, fill=T.BANNER_BG)
    d.text((MARGIN + PAD, y + 20), "版本日历", font=fonts["title"], fill=T.BANNER_TX)
    updated = snapshot.get("updated") or datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M")
    tag = f"更新于 {updated[5:]}"
    tw = d.textlength(tag, font=fonts["sub"])
    d.text((WIDTH - MARGIN - PAD - tw, y + 24), tag, font=fonts["sub"], fill=(176, 176, 190))
    counts = (f"进行中 {len(acts.get('current') or [])} 个活动 · "
              f"{len(bans.get('current') or [])} 个卡池")
    if perm_acts:
        counts += f" · 常驻更新 {len(perm_acts)}"
    d.text((MARGIN + PAD, y + 64), counts, font=fonts["sub"], fill=(176, 176, 190))
    src = "PRTS Wiki"
    sw = d.textlength(src, font=fonts["sub"])
    d.text((WIDTH - MARGIN - PAD - sw, y + 66), src, font=fonts["sub"], fill=T.ACCENT)
    y += head_h + 18

    if not blocks:
        d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + 96), radius=RADIUS,
                            fill=T.CARD_BG, outline=T.CARD_BORDER)
        d.text((MARGIN + PAD, y + 24), "暂时没有可展示的版本内容", font=fonts["name"], fill=T.TEXT_DIM)
        d.text((MARGIN + PAD, y + 56), "稍后再试，或检查网络后重新刷新。",
               font=fonts["note"], fill=T.TEXT_FAINT)
        y += 96
    else:
        for title, sub_note, items, row_h, with_thumb, perm, kind in blocks:
            y = _section(d, y, title, sub_note, fonts["head"], fonts["note"], WIDTH, 30)
            top = y
            if kind == "banner":
                height = sum(_banner_row_h(item) for item in items) + 8
            else:
                height = row_h * len(items) + 8
            d.rounded_rectangle((MARGIN, top, WIDTH - MARGIN, top + height), radius=RADIUS,
                                fill=T.CARD_BG, outline=T.CARD_BORDER)
            if kind == "banner":
                _draw_banner_rows(img, d, top, items, assets, fonts)
            elif kind == "phase":
                _draw_phase_rows(d, top, items, fonts)
            else:
                _draw_event_rows(img, d, top, items, assets, fonts,
                                 with_thumb=with_thumb, perm=perm)
            y = top + height + 8

    footer = note or "本图由插件自动生成　数据：PRTS Wiki 活动一览 / 卡池一览（含常驻标准与中坚）"
    d.text((MARGIN, total - 26), footer, font=fonts["note"], fill=T.TEXT_FAINT)
    return img


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    """输出 PNG，超过 ``max_width`` 时等比缩放。"""
    import io

    if max_width and img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, max(1, int(img.height * ratio))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
