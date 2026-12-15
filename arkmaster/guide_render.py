"""B 站「摆完挂机」攻略视频卡片渲染器（罗德岛战术档案风）。

与版本日历 / 材料刷取卡保持一致的视觉体系：
深色战术头栏 → 16:9 圆角高清封面与时长/数据角标 → 粗体视频标题 →
UP 主圆形头像条 → 简介配队摘录与分 P 概览 + 右侧 B 站直达二维码 → 归档页脚。
"""

from __future__ import annotations

import io
import math
import re
from typing import List, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .bilibili import BiliVideo, extract_intro_highlights, format_count
from .textutil import Line, draw_lines, ellipsize, to_runs, wrap_runs

try:
    import qrcode as _qrcode
except ImportError:  # pragma: no cover - 缺少 qrcode 时优雅降级为全宽左栏
    _qrcode = None  # type: ignore[assignment]

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
CARD_PAD = 24
CARD_GAP = 14
RADIUS = 16
_MAX_CANVAS_H = 12000

Color = Tuple[int, int, int]

PAGE_BG: Color = (238, 241, 246)
HERO_BG: Color = (22, 26, 34)
HERO_PANEL: Color = (35, 42, 55)
HERO_BORDER: Color = (58, 68, 86)
HERO_TEXT: Color = (244, 246, 250)
HERO_SUB: Color = (172, 182, 198)

CARD_BG: Color = (255, 255, 255)
CARD_BORDER: Color = (222, 228, 238)
SUB_BG: Color = (245, 247, 252)
SUB_BORDER: Color = (226, 232, 242)

ACCENT_CYAN: Color = (34, 154, 146)
ACCENT_GOLD: Color = (235, 166, 52)
BILI_PINK: Color = (236, 98, 138)
BILI_PINK_SOFT: Color = (253, 238, 243)
BILI_PINK_TEXT: Color = (188, 52, 92)
TAG_BG: Color = (234, 242, 252)
TAG_FG: Color = (46, 98, 174)


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle(
        (0, 0, max(0, size[0] - 1), max(0, size[1] - 1)),
        radius=radius,
        fill=255,
    )
    return m


def _circle_mask(size: int) -> Image.Image:
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).ellipse((0, 0, size - 1, size - 1), fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    out = img.convert("RGBA")
    out.putalpha(ImageChops.multiply(out.split()[3], _round_mask(out.size, radius)))
    return out


_INLINE_WS_RE = re.compile(r"[\r\n\t]+")


def _clean_inline(val: object) -> str:
    return _INLINE_WS_RE.sub(" ", str(val or "")).strip()


_MAX_SAFE_INT = 1_000_000_000_000_000_000  # 1e18


def _safe_int(val: object, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return max(-_MAX_SAFE_INT, min(_MAX_SAFE_INT, val))
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    if num >= float(_MAX_SAFE_INT):
        return _MAX_SAFE_INT
    if num <= -float(_MAX_SAFE_INT):
        return -_MAX_SAFE_INT
    return int(num)


def _cover_fit(img: Image.Image, w: int, h: int) -> Image.Image:
    """先在原图坐标系按目标宽高比居中裁剪，再转 RGBA 并缩放到 (w, h)，防止极端宽高比 OOM。"""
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


def _pill(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    fill: Tuple[int, ...],
    fg: Color,
    height: int = 26,
    pad: int = 11,
    outline: Optional[Tuple[int, ...]] = None,
) -> int:
    clean = _clean_inline(text)
    width = int(round(font.getlength(clean))) + pad * 2
    d.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=height // 2,
        fill=fill,
        outline=outline,
        width=1 if outline else 0,
    )
    d.text((x + width / 2, y + height / 2), clean, font=font, fill=fg, anchor="mm")
    return width


def _make_qr_image(url: str, size: int = 142) -> Optional[Image.Image]:
    if not url or _qrcode is None:
        return None
    try:
        qr = _qrcode.QRCode(
            version=None,
            error_correction=_qrcode.constants.ERROR_CORRECT_M,
            box_size=6,
            border=1,
        )
        qr.add_data(url)
        qr.make(fit=True)
        raw = qr.make_image(fill_color="#181d26", back_color="#ffffff")
        pil = raw.get_image() if hasattr(raw, "get_image") else raw
        pil = pil.convert("RGBA")
        if pil.size != (size, size):
            pil = pil.resize((size, size), Image.NEAREST)
        return pil
    except Exception:
        return None


def _draw_cover_placeholder(w: int, h: int, title: str, fonts) -> Image.Image:
    im = Image.new("RGBA", (w, h), HERO_BG + (255,))
    d = ImageDraw.Draw(im)
    # 战术斜线纹底
    for offset in range(-h, w + h, 36):
        d.line([(offset, h), (offset + h, 0)], fill=(30, 36, 48, 255), width=2)
    d.rounded_rectangle((w // 2 - 140, h // 2 - 46, w // 2 + 140, h // 2 + 46), radius=12, fill=HERO_PANEL, outline=HERO_BORDER, width=1)
    d.text((w // 2, h // 2 - 12), "RHODES ISLAND TACTICAL VIDEO", font=fonts["badge"], fill=ACCENT_GOLD, anchor="mm")
    d.text((w // 2, h // 2 + 16), ellipsize(title or "攻略视频封面暂缺", fonts["meta"], 240), font=fonts["meta"], fill=HERO_SUB, anchor="mm")
    return im


_NO_LINE_START_PUNCT = frozenset("）)】》」』，,。．.！!？?；;：:、”’")


def _fix_dangling_punct(lines: List[Line], font, max_width: float) -> List[Line]:
    """避免中文右括号、句号、逗号等孤立落到下一行行首。"""
    if len(lines) <= 1:
        return lines
    out: List[Line] = [list(lines[0])]
    for line in lines[1:]:
        cur = list(line)
        while cur and cur[0][0] and cur[0][0][0] in _NO_LINE_START_PUNCT:
            ch = cur[0][0][0]
            col = cur[0][1]
            prev = out[-1]
            prev_w = sum(font.getlength(t) for t, _ in prev)
            ch_w = font.getlength(ch)
            # 轻度放宽 +16px 将孤立标点拉回上一行行尾
            if prev and prev_w + ch_w <= max_width + 16:
                if prev[-1][1] == col:
                    prev[-1] = (prev[-1][0] + ch, col)
                else:
                    prev.append((ch, col))
                rest = cur[0][0][1:]
                if rest:
                    cur[0] = (rest, col)
                else:
                    cur.pop(0)
            else:
                break
        if cur:
            out.append(cur)
    return out


def _wrap_clamped(text: str, font, max_width: float, max_lines: int, color: Color) -> List[Line]:
    """把单段文本折行并硬截断至 ``max_lines`` 行，末行溢出时补省略号。"""
    lines = _fix_dangling_punct(wrap_runs(to_runs(text, color), font, max_width), font, max_width)
    if len(lines) <= max_lines:
        return lines
    kept = lines[: max_lines - 1]
    tail_raw = "".join(t for line in lines[max_lines - 1 :] for t, _ in line).strip()
    kept.append([(ellipsize(tail_raw, font, max_width), color)])
    return kept


def _build_hero(
    video: BiliVideo,
    event_label: str,
    mode_tag: str,
    fonts,
) -> Image.Image:
    hero_h = 104
    hero = Image.new("RGBA", (INNER_W, hero_h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)
    # 顶部双色战术装饰条
    d.rectangle((0, 0, int(INNER_W * 0.32), 4), fill=BILI_PINK)
    d.rectangle((int(INNER_W * 0.32), 0, INNER_W, 4), fill=ACCENT_GOLD)

    px = 24
    py = 18
    w1 = _pill(d, px, py, "BILIBILI 攻略情报", fonts["badge"], fill=BILI_PINK, fg=(255, 255, 255), height=26, pad=12)
    px += w1 + 10

    bv_txt = ellipsize(_clean_inline(getattr(video, "bvid", "") or "VIDEO"), fonts["mono"], 180.0)
    bv_w = int(round(fonts["mono"].getlength(bv_txt))) + 24
    right_limit = INNER_W - 24 - bv_w - 14

    ev_clean = _clean_inline(event_label)
    if ev_clean:
        avail = max(80.0, right_limit - px - 22)
        ev_txt = ellipsize(ev_clean, fonts["badge"], avail)
        _pill(
            d, px, py, ev_txt, fonts["badge"],
            fill=HERO_PANEL, fg=ACCENT_GOLD, height=26, pad=11, outline=HERO_BORDER,
        )

    _pill(
        d, INNER_W - 24 - bv_w, py, bv_txt, fonts["mono"],
        fill=HERO_PANEL, fg=(210, 224, 245), height=26, pad=12, outline=HERO_BORDER,
    )

    # 第二行：主标 + 发布时间
    pub_raw = _clean_inline(getattr(video, "pubtime_text", ""))
    pub_txt = ellipsize(f"发布于 {pub_raw}" if _safe_int(getattr(video, "pubtime", 0)) > 0 and pub_raw else "最新发布", fonts["meta"], 260.0)
    pub_w = fonts["meta"].getlength(pub_txt)
    sub_max = max(200.0, INNER_W - 48 - pub_w - 20)
    d.text((24, 68), ellipsize(_clean_inline(mode_tag), fonts["hero_sub"], sub_max), font=fonts["hero_sub"], fill=HERO_TEXT, anchor="lm")
    d.text((INNER_W - 24, 68), pub_txt, font=fonts["meta"], fill=HERO_SUB, anchor="rm")
    return _roundify(hero, RADIUS)


def _distinct_page_titles(video: BiliVideo) -> List[str]:
    pages = _safe_int(getattr(video, "pages", 1), 1)
    ptitles = getattr(video, "page_titles", None) or []
    if pages <= 1 or not ptitles:
        return []
    base = _clean_inline(getattr(video, "title", ""))
    out = [_clean_inline(t) for t in ptitles if _clean_inline(t) and _clean_inline(t) != base]
    return out


def render_guide(
    video: BiliVideo,
    *,
    cover_img: Optional[Image.Image] = None,
    avatar_img: Optional[Image.Image] = None,
    event_label: str = "",
    mode_tag: str = "罗德岛战术情报 · 摆完挂机攻略速递",
) -> Image.Image:
    """渲染单条 B 站摆完挂机攻略视频卡片，返回 RGB :class:`PIL.Image.Image`。"""
    lib = T.fonts()
    fonts = {
        "badge": lib.get(13, 700),
        "mono": lib.get(13, 600),
        "hero_sub": lib.get(20, 700),
        "meta": lib.get(14, 500),
        "title": lib.title(27),
        "author": lib.get(19, 700),
        "uid": lib.get(13, 400),
        "overlay": lib.get(14, 700),
        "sec_label": lib.get(13, 700),
        "body": lib.get(15, 400),
        "chip": lib.get(13, 500),
        "qr_cap": lib.get(12, 600),
        "footer": lib.get(12, 400),
    }

    hero = _build_hero(video, event_label, mode_tag, fonts)

    content_w = INNER_W - CARD_PAD * 2  # 988
    cover_w = content_w
    cover_h = int(round(cover_w * 9 / 16))  # 556

    pages_cnt = _safe_int(getattr(video, "pages", 1), 1)
    like_cnt = _safe_int(getattr(video, "like", 0), 0)
    dur_cnt = _safe_int(getattr(video, "duration", 0), 0)
    coin_cnt = _safe_int(getattr(video, "coin", 0), 0)
    fav_cnt = _safe_int(getattr(video, "fav", 0), 0)
    mid_val = _safe_int(getattr(video, "mid", 0), 0)
    title_str = _clean_inline(getattr(video, "title", "") or getattr(video, "bvid", "") or "攻略视频")
    author_str = _clean_inline(getattr(video, "author", ""))
    bvid_str = _clean_inline(getattr(video, "bvid", ""))
    url_str = _clean_inline(getattr(video, "url", ""))
    intro_str = str(getattr(video, "intro", "") or "")

    # 标题折行（最多 2 行）
    title_lines = _wrap_clamped(title_str, fonts["title"], content_w, max_lines=2, color=T.TITLE)
    title_line_h = 38
    title_block_h = len(title_lines) * title_line_h

    author_row_h = 66

    # 二维码（可选）
    qr_size = 140
    qr_img = _make_qr_image(url_str, size=qr_size)
    qr_box_w = 172 if qr_img is not None else 0
    qr_box_h = 186 if qr_img is not None else 0
    col_gap = 20 if qr_img is not None else 0
    left_w = content_w - qr_box_w - col_gap

    # 分 P 胶囊
    part_titles = _distinct_page_titles(video)
    part_row_h = 0
    part_chips: List[str] = []
    if part_titles:
        shown = part_titles[:6]
        for idx, pt in enumerate(shown, 1):
            part_chips.append(f"P{idx} {ellipsize(pt, fonts['chip'], 150)}")
        if pages_cnt > len(shown):
            part_chips.append(
                ellipsize(f"+{pages_cnt - len(shown)}P", fonts["chip"], max(60.0, left_w - 24))
            )

    # 预计算分 P 胶囊布局行数（用实际放置的最大 y 计算，消除超过 2 行 break 产生的幽灵空行）
    chip_positions: List[Tuple[int, int, str, int]] = []
    if part_chips:
        cx = 0
        cy = 0
        chip_h = 26
        chip_gap = 8
        for txt in part_chips:
            clean_txt = ellipsize(_clean_inline(txt), fonts["chip"], max(60.0, left_w - 20))
            cw = min(left_w, int(round(fonts["chip"].getlength(clean_txt))) + 20)
            if cx > 0 and cx + cw > left_w:
                cx = 0
                cy += chip_h + 6
                if cy > chip_h + 6:
                    break
            chip_positions.append((cx, cy, clean_txt, cw))
            cx += cw + chip_gap
        if chip_positions:
            max_cy = max(p[1] for p in chip_positions)
            part_row_h = 24 + (max_cy + chip_h) + 12

    # 简介配队摘录
    intro_raw_lines = extract_intro_highlights(intro_str, max_lines=8)
    intro_wrapped: List[Line] = []
    intro_inner_w = max(160.0, left_w - 42)
    intro_truncated = False
    if intro_raw_lines:
        all_intro_lines: List[Line] = []
        for raw_ln in intro_raw_lines:
            segs = _fix_dangling_punct(
                wrap_runs(to_runs(raw_ln, T.TEXT), fonts["body"], intro_inner_w),
                fonts["body"],
                intro_inner_w,
            )
            all_intro_lines.extend(segs)
        if len(all_intro_lines) > 5:
            intro_truncated = True
            intro_wrapped = all_intro_lines[:5]
        else:
            intro_wrapped = all_intro_lines
        if intro_wrapped and intro_truncated:
            last_txt = "".join(t for t, _ in intro_wrapped[-1]).rstrip("，,、；;：: ")
            intro_wrapped[-1] = [(ellipsize(last_txt + "…", fonts["body"], intro_inner_w), T.TEXT)]
    else:
        fallback_tip = (
            "点击下方 B 站链接或扫描右侧二维码，查看完整通关演示与置顶配队说明。"
            if qr_img is not None
            else "点击下方 B 站链接，查看完整通关演示与置顶配队说明。"
        )
        intro_wrapped = _fix_dangling_punct(
            wrap_runs(to_runs(fallback_tip, T.TEXT_DIM), fonts["body"], intro_inner_w),
            fonts["body"],
            intro_inner_w,
        )[:3]

    intro_line_h = 24
    intro_box_h = 34 + max(2, len(intro_wrapped)) * intro_line_h + 14
    left_col_h = part_row_h + intro_box_h
    bottom_h = max(left_col_h, qr_box_h)

    card_h = (
        CARD_PAD
        + cover_h
        + 20
        + title_block_h
        + 16
        + author_row_h
        + 18
        + bottom_h
        + CARD_PAD
    )

    footer_h = 38
    total_h = MARGIN + hero.height + CARD_GAP + card_h + CARD_GAP + footer_h + MARGIN
    total_h = min(_MAX_CANVAS_H, max(400, total_h))

    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)

    # ---- 1. 顶部战术头栏
    y = MARGIN
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    # ---- 2. 主卡片底板
    card_top = y
    d.rounded_rectangle(
        (MARGIN, card_top, WIDTH - MARGIN, card_top + card_h),
        radius=RADIUS,
        fill=CARD_BG,
        outline=CARD_BORDER,
        width=1,
    )

    cx0 = MARGIN + CARD_PAD
    cy = card_top + CARD_PAD

    # ---- 2A. 16:9 高清封面 + 底部渐变遮罩 + 角标
    cov = None
    if cover_img is not None:
        try:
            cov = _cover_fit(cover_img, cover_w, cover_h)
        except Exception:
            cov = None
    if cov is None:
        cov = _draw_cover_placeholder(cover_w, cover_h, title_str, fonts)

    # 底部 80px 半透明暗色渐层（确保文字角标高对比度）
    grad_h = 80
    grad = Image.new("RGBA", (cover_w, grad_h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for gy in range(grad_h):
        alpha = int(205 * (gy / max(1, grad_h - 1)) ** 1.35)
        gd.line([(0, gy), (cover_w, gy)], fill=(12, 16, 24, alpha))
    cov.alpha_composite(grad, (0, cover_h - grad_h))
    grad.close()

    cd = ImageDraw.Draw(cov)
    bx = 16
    by = cover_h - 42
    dur_txt = ellipsize(_clean_inline(getattr(video, "duration_text", "")), fonts["overlay"], 160.0) if dur_cnt > 0 else ""
    dur_w = (int(round(fonts["overlay"].getlength(dur_txt))) + 24) if dur_txt else 0
    badge_right_limit = cover_w - 16 - dur_w - (12 if dur_w else 0)
    if pages_cnt > 1:
        p_txt = ellipsize(f"合集 · {pages_cnt}P", fonts["overlay"], 180.0)
        if bx + int(round(fonts["overlay"].getlength(p_txt))) + 24 <= badge_right_limit:
            pw = _pill(cd, bx, by, p_txt, fonts["overlay"], fill=ACCENT_GOLD + (240,), fg=(22, 26, 34), height=28, pad=12)
            bx += pw + 8
    play_text = _clean_inline(getattr(video, "play_text", ""))
    if play_text:
        pl_txt = ellipsize(f"播放 {play_text}", fonts["overlay"], 200.0)
        if bx + int(round(fonts["overlay"].getlength(pl_txt))) + 24 <= badge_right_limit:
            pw = _pill(cd, bx, by, pl_txt, fonts["overlay"], fill=(20, 25, 34, 200), fg=(244, 246, 250), height=28, pad=12)
            bx += pw + 8
    if like_cnt > 0:
        lk_txt = ellipsize(f"点赞 {format_count(like_cnt)}", fonts["overlay"], 200.0)
        if bx + int(round(fonts["overlay"].getlength(lk_txt))) + 24 <= badge_right_limit:
            _pill(cd, bx, by, lk_txt, fonts["overlay"], fill=(20, 25, 34, 200), fg=(244, 246, 250), height=28, pad=12)

    if dur_txt:
        _pill(cd, cover_w - 16 - dur_w, by, dur_txt, fonts["overlay"], fill=(16, 20, 28, 225), fg=(255, 255, 255), height=28, pad=12)

    cov_r = _roundify(cov, 12)
    cov.close()
    canvas.alpha_composite(cov_r, (cx0, cy))
    cov_r.close()
    cy += cover_h + 20

    # ---- 2B. 视频粗体标题
    draw_lines(d, cx0, cy, title_lines, fonts["title"], title_line_h)
    cy += title_block_h + 16

    # ---- 2C. UP 主信息条
    d.rounded_rectangle(
        (cx0, cy, cx0 + content_w, cy + author_row_h),
        radius=12,
        fill=SUB_BG,
        outline=SUB_BORDER,
        width=1,
    )
    av_sz = 46
    av_x = cx0 + 12
    av_y = cy + (author_row_h - av_sz) // 2
    av = None
    if avatar_img is not None:
        try:
            av = _cover_fit(avatar_img, av_sz, av_sz)
            av.putalpha(ImageChops.multiply(av.split()[3], _circle_mask(av_sz)))
        except Exception:
            if av is not None:
                try:
                    av.close()
                except Exception:
                    pass
            av = None
    if av is not None:
        canvas.alpha_composite(av, (av_x, av_y))
        av.close()
        d.ellipse((av_x, av_y, av_x + av_sz - 1, av_y + av_sz - 1), outline=(210, 218, 232), width=2)
    else:
        d.ellipse((av_x, av_y, av_x + av_sz - 1, av_y + av_sz - 1), fill=HERO_PANEL, outline=ACCENT_GOLD, width=2)
        initial = (author_str[:1] or "U").upper()
        d.text((av_x + av_sz / 2, av_y + av_sz / 2), initial, font=fonts["author"], fill=HERO_TEXT, anchor="mm")

    hint_txt = "点击下方链接直达视频"
    hint_w = int(round(fonts["badge"].getlength(hint_txt))) + 24
    author_max_w = max(120.0, content_w - (av_sz + 32) - hint_w - 24)
    author_name = author_str or (f"UP主 {mid_val}" if mid_val else "Bilibili UP")
    d.text((av_x + av_sz + 14, cy + 14), ellipsize(author_name, fonts["author"], author_max_w), font=fonts["author"], fill=T.TITLE, anchor="la")
    uid_sub = f"UID {mid_val}" if mid_val else "Bilibili UP"
    if coin_cnt > 0 or fav_cnt > 0:
        uid_sub += f"  ·  投币 {format_count(coin_cnt)}  ·  收藏 {format_count(fav_cnt)}"
    d.text((av_x + av_sz + 14, cy + 41), ellipsize(uid_sub, fonts["uid"], author_max_w), font=fonts["uid"], fill=T.TEXT_FAINT, anchor="la")

    _pill(
        d, cx0 + content_w - 14 - hint_w, cy + (author_row_h - 28) // 2,
        hint_txt, fonts["badge"], fill=BILI_PINK_SOFT, fg=BILI_PINK_TEXT, height=28, pad=12,
    )
    cy += author_row_h + 18

    # ---- 2D. 下半区：左栏（分P + 简介摘录）+ 右栏（B 站直达二维码）
    left_y = cy
    if chip_positions:
        d.text((cx0, left_y), "分 P 关卡目录", font=fonts["sec_label"], fill=T.TEXT_DIM, anchor="la")
        chip_base_y = left_y + 22
        for dx, dy, txt, _cw in chip_positions:
            _pill(d, cx0 + dx, chip_base_y + dy, txt, fonts["chip"], fill=TAG_BG, fg=TAG_FG, height=26, pad=10)
        left_y += part_row_h

    # 简介/配队摘录盒（若有二维码且左栏比右栏矮，拉伸简介盒高度与二维码底齐平更美观）
    box_h = max(intro_box_h, (cy + bottom_h) - left_y)
    d.rounded_rectangle(
        (cx0, left_y, cx0 + left_w, left_y + box_h),
        radius=12,
        fill=SUB_BG,
        outline=SUB_BORDER,
        width=1,
    )
    d.rounded_rectangle((cx0 + 10, left_y + 12, cx0 + 14, left_y + box_h - 12), radius=2, fill=ACCENT_CYAN)
    d.text((cx0 + 24, left_y + 12), "视频简介 / 配队摘录", font=fonts["sec_label"], fill=T.TEXT_DIM, anchor="la")
    draw_lines(d, cx0 + 24, left_y + 34, intro_wrapped, fonts["body"], intro_line_h)

    if qr_img is not None:
        qx = cx0 + content_w - qr_box_w
        qy = cy
        d.rounded_rectangle(
            (qx, qy, qx + qr_box_w, qy + bottom_h),
            radius=12,
            fill=(255, 255, 255),
            outline=SUB_BORDER,
            width=1,
        )
        qr_inner_x = qx + (qr_box_w - qr_size) // 2
        qr_inner_y = qy + max(10, (bottom_h - qr_size - 24) // 2)
        canvas.alpha_composite(qr_img, (qr_inner_x, qr_inner_y))
        d.text(
            (qx + qr_box_w / 2, qr_inner_y + qr_size + 14),
            "B站扫码直达",
            font=fonts["qr_cap"],
            fill=T.TEXT_DIM,
            anchor="mm",
        )

    # ---- 3. 统一页脚条
    fy = total_h - MARGIN - footer_h
    d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(228, 232, 240))
    foot_l = "憧憬成为明日方舟糕手 · B站摆完挂机攻略速递"
    pub_foot = _clean_inline(getattr(video, "pubtime_text", ""))
    foot_r_raw = f"{bvid_str} · {pub_foot}" if (bvid_str and pub_foot) else (bvid_str or pub_foot)
    foot_r = ellipsize(foot_r_raw, fonts["footer"], 280.0)
    rw = fonts["footer"].getlength(foot_r)
    d.text(
        (MARGIN + 16, fy + footer_h / 2),
        ellipsize(foot_l, fonts["footer"], max(160.0, INNER_W - rw - 48)),
        font=fonts["footer"],
        fill=T.TEXT_DIM,
        anchor="lm",
    )
    d.text((WIDTH - MARGIN - 16, fy + footer_h / 2), foot_r, font=fonts["footer"], fill=T.TEXT_DIM, anchor="rm")

    hero.close()
    if qr_img is not None:
        qr_img.close()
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
