"""干员卡渲染器：把 :class:`arkmaster.model.Operator` 画成罗德岛战术档案风格的信息卡。

通用版式（自动适配 1~6★、0~3 技能、0~2+ 模组）：

* 顶栏 Hero（全宽）：深炭黑底板 + 稀有度色带 + 精二立绘渐隐融合 + 职业/阵营/四维/特性
* 中部双栏：
  - 左栏：基础面板（满级白值 + 信赖 + 潜能）/ 精简天赋（去重模组词条）/ 后勤技能
  - 右栏：技能组（每技能单图标 + Lv.7~专三四格技力矩阵 + 专三详述 + 数值成长阶梯）
* 底部全宽：模组（双列并排） / 养成材料（左精英化 + 右技能专精按阶分行） / 页脚
"""

from __future__ import annotations

import io
import re
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .textutil import (
    clean_desc,
    draw_lines,
    ellipsize,
    highlight_numbers,
    split_note_lines,
    wrap_plain,
    wrap_runs,
)

# ------------------------------------------------------------------ 常量

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
COL_GAP = 16
LEFT_W = 432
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

    def portrait(self, char_id: str, name: str = "") -> Optional[Image.Image]:
        return None

    def icon(self, kind: str, name: str) -> Optional[Image.Image]:
        return None


# ------------------------------------------------------------------ 图形原语


def _rarity_stars(op) -> int:
    return (op.rarity + 1) if op.rarity is not None else 6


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
) -> bool:
    """绘制模组实物图（透明底直接合成，无黑边），返回是否命中图片。"""
    ic = assets.icon("module", mod_name) if (assets is not None and mod_name) else None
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


def _dedup_talents(talents: Sequence) -> List:
    """过滤模组升级条目（模组区会单独展示），同一天赋组优先保留最高阶段基础效果。"""
    base_rows = [t for t in talents if "模组" not in (t.condition or "")]
    if not base_rows:
        return list(talents)
    by_group: Dict[str, object] = {}
    order: List[str] = []
    for t in base_rows:
        key = t.group or t.name
        if key not in by_group:
            order.append(key)
        by_group[key] = t
    return [by_group[k] for k in order]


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


def _prepare_hero_portrait(
    portrait: Image.Image,
    op,
    art_w: int,
    h: int,
    *,
    compact: bool = False,
) -> Image.Image:
    """裁切并渐隐 Hero 右侧立绘。

    - 有精二立绘（4★~6★）：原图含大面积背景特效，沿用半身居中偏上取景；
    - 无精二立绘（1★~3★ 等）：原图为紧贴头顶裁切的角色全身立绘/小车图，镜头上移留出头顶呼吸空间，
      避免切掉头顶、兔耳或帽檐。
    """
    src = portrait.convert("RGBA")
    has_e2 = "e2" in (getattr(op, "elite", None) or {})

    if has_e2:
        scale = max(art_w / max(1, src.width), (h * (1.45 if compact else 1.18)) / max(1, src.height))
        nw, nh = max(1, int(src.width * scale)), max(1, int(src.height * scale))
        resized = src.resize((nw, nh), Image.LANCZOS)
        cx = max(0, (nw - art_w) // 2)
        cy = max(0, int((nh - h) * (0.14 if compact else 0.16)))
        layer = resized.crop((cx, cy, cx + art_w, cy + h))
    else:
        top_pad = 10 if compact else 14
        layer = Image.new("RGBA", (art_w, h), (0, 0, 0, 0))
        if src.height >= src.width * 1.15:
            # 人形站姿全身立绘：按上半身比例缩放，头顶从 top_pad 起完整露出
            target_h = int((h - top_pad) * (1.85 if compact else 1.65))
            scale = min(target_h / max(1, src.height), (art_w - 24) / max(1, src.width))
            nw, nh = max(1, int(src.width * scale)), max(1, int(src.height * scale))
            resized = src.resize((nw, nh), Image.LANCZOS)
            ox = min(art_w - nw, max(0, (art_w - nw) // 2 + 18))
            vis_h = min(nh, h - top_pad)
            layer.alpha_composite(resized.crop((0, 0, nw, vis_h)), (ox, top_pad))
        else:
            # 近方形立绘（如 1★ 支援机械小车）：完整居中放入右侧取景框
            scale = min((art_w - 36) / max(1, src.width), (h - top_pad - 10) / max(1, src.height))
            nw, nh = max(1, int(src.width * scale)), max(1, int(src.height * scale))
            resized = src.resize((nw, nh), Image.LANCZOS)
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
        for yy in range(h - 28, h):
            v = int(255 * (1.0 - (yy - (h - 28)) / 36.0))
            fd.line((0, yy, art_w, yy), fill=min(255, max(0, v)))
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
    portrait = assets.portrait(op.char_id, op.name)
    if portrait is not None:
        cropped = _prepare_hero_portrait(portrait, op, art_w, h, compact=False)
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

    # 特性
    if op.trait:
        f_tr = T.fonts().regular(13)
        runs = [("特性  ", accent)] + highlight_numbers(op.trait, HERO_SUB, (130, 188, 255))
        lines = wrap_runs(runs, f_tr, bar_w)
        draw_lines(d, lx, y, lines[:2], f_tr, 20)

    return _roundify(hero, CARD_RADIUS)


# ------------------------------------------------------------------ 2. 左栏卡片


def _render_stat_card(op, width: int) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    elite_keys = [k for k in ("e0", "e1", "e2") if op.elite.get(k)]
    top_key = elite_keys[-1] if elite_keys else ""
    has_trust = any(op.trust.values())
    pot_rows = (len(op.potentials) + 1) // 2 if op.potentials else 0
    total_h = (
        CARD_PAD
        + 36
        + 24
        + len(elite_keys) * 34
        + (32 if has_trust else 0)
        + (18 + pot_rows * 30 if pot_rows else 0)
        + CARD_PAD
    )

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
    y += 24

    for key, label in (("e0", "精英0满级"), ("e1", "精英1满级"), ("e2", "精英2满级")):
        blk = op.elite.get(key)
        if blk is None:
            continue
        is_top = key == top_key
        if is_top:
            d.rounded_rectangle((CARD_PAD - 6, y - 2, width - CARD_PAD + 6, y + 30), radius=8, fill=HI_ROW_BG)
        d.text(
            (CARD_PAD + 2, y + 14),
            label,
            font=T.fonts().bold(13) if is_top else fl,
            fill=T.TEXT_STRONG if is_top else T.TEXT_DIM,
            anchor="lm",
        )
        for i, val in enumerate((blk.hp, blk.atk, blk.defense, blk.res)):
            cx = CARD_PAD + label_w + col_w * i + col_w / 2
            d.text(
                (cx, y + 14),
                str(val),
                font=T.fonts().bold(16) if is_top else fn,
                fill=T.TEXT_STRONG if is_top else T.TEXT,
                anchor="mm",
            )
        y += 34

    if has_trust:
        d.text((CARD_PAD + 2, y + 13), "信赖加成", font=fl, fill=T.BLUE, anchor="lm")
        for i, val in enumerate((op.trust.get("hp", 0), op.trust.get("atk", 0), op.trust.get("def", 0), 0)):
            cx = CARD_PAD + label_w + col_w * i + col_w / 2
            txt = f"+{val}" if val else "—"
            d.text((cx, y + 13), txt, font=fn, fill=T.BLUE if val else T.TEXT_FAINT, anchor="mm")
        y += 32

    if op.potentials:
        y += 6
        d.line((CARD_PAD, y, width - CARD_PAD, y), fill=T.DIVIDER, width=1)
        y += 12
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


def _render_talent_card(op, width: int) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    talents = _dedup_talents(op.talents)
    has_mods = any(
        m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
        for m in (op.modules or [])
    )
    fn = T.fonts().bold(15)
    fc = T.fonts().regular(11)
    fd = T.fonts().regular(13)
    lh = 21

    blocks = []
    total_h = CARD_PAD + 36
    for t in talents:
        runs = highlight_numbers(clean_desc(t.desc).replace("\n", " "), T.TEXT, T.BLUE)
        lines = wrap_runs(runs, fd, inner - 20)
        bh = 30 + len(lines) * lh + 10
        blocks.append((t, lines, bh))
        total_h += bh + 10
    if not blocks:
        total_h += 30
    total_h += CARD_PAD - 6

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
        d.text((CARD_PAD + 10, y + 8), ellipsize(t.name, fn, inner - 140), font=fn, fill=T.TEXT_STRONG, anchor="la")
        cond = " · ".join(x for x in (t.group, t.condition) if x)
        if cond:
            _draw_pill_right(d, width - CARD_PAD - 8, y + 7, cond, (232, 236, 245), T.TEXT_DIM, fc, px=8, h=20)
        draw_lines(d, CARD_PAD + 10, y + 32, lines, fd, lh)
        y += bh + 10
    return img


def _render_base_skill_card(op, width: int, assets: Assets) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    fn = T.fonts().bold(14)
    fc = T.fonts().regular(11)
    fd = T.fonts().regular(13)
    lh = 20

    blocks = []
    total_h = CARD_PAD + 36
    for bs in op.base_skills:
        runs = highlight_numbers(clean_desc(bs.desc), T.TEXT, T.BLUE)
        lines = wrap_runs(runs, fd, inner - 48)
        bh = max(38, 22 + len(lines) * lh)
        blocks.append((bs, lines, bh))
        total_h += bh + 12
    if not blocks:
        total_h += 28
    total_h += CARD_PAD - 4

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
        icon = assets.icon("build_skill", bs.icon_id)
        if icon is not None:
            img.alpha_composite(_roundify(_fit(icon.convert("RGBA"), 36, 36), 8), (CARD_PAD, y + 2))
        else:
            d.rounded_rectangle((CARD_PAD, y + 2, CARD_PAD + 36, y + 38), radius=8, fill=SUB_BG)
        tx = CARD_PAD + 46
        d.text((tx, y), ellipsize(bs.name, fn, inner - 150), font=fn, fill=T.TEXT_STRONG, anchor="la")
        badge = " · ".join(x for x in (bs.room, bs.stage) if x)
        if badge:
            _draw_pill_right(d, width - CARD_PAD, y - 1, badge, SUB_BG, T.TEXT_DIM, fc, px=8, h=20)
        draw_lines(d, tx, y + 22, lines, fd, lh)
        y += bh + 12
    return img


# ------------------------------------------------------------------ 3. 右栏技能组


def _render_skills_card(op, width: int, assets: Assets) -> Image.Image:
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    fn = T.fonts().title(20)
    fd = T.fonts().regular(14)
    fp = T.fonts().medium(12)
    f_lv = T.fonts().bold(12)
    f_sp = T.fonts().regular(12)
    lh = 22

    skill_blocks = []
    total_h = CARD_PAD + 36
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
        skill_blocks.append((sk, lines, prog_lines, has_mastery, bh))
        total_h += bh + 12
    if not skill_blocks:
        total_h += 30
    total_h += CARD_PAD - 6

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

    for idx, (sk, lines, prog_lines, has_mastery, bh) in enumerate(skill_blocks):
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
                    sp_txt += f" / {lv.duration}s" if lv.duration.isdigit() else f" / {lv.duration}"
            else:
                sp_txt = "—"
            d.text(
                (cx + cw / 2, my + 31),
                ellipsize(sp_txt, f_sp, cw - 10),
                font=f_sp,
                fill=T.TEXT_STRONG if is_hi else T.TEXT,
                anchor="mm",
            )

        dy = my + 54
        if lines:
            draw_lines(d, bx + 12, dy, lines, fd, lh)
        dy += max(24, len(lines) * lh)

        if prog_lines:
            dy += 8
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


def _render_modules_card(op, width: int, assets: Assets) -> Optional[Image.Image]:
    mods = [m for m in op.modules if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)]
    if not mods:
        return None
    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    cols = 2 if len(mods) >= 2 else 1
    col_gap = 14
    col_w = (inner - col_gap * (cols - 1)) // cols

    fd = T.fonts().regular(13)
    lh = 20

    prepared = []
    for m in mods:
        parts = []
        for field_name, label in (("hp", "生命"), ("atk", "攻击"), ("def", "防御"), ("res", "法抗")):
            vals = [s.get(field_name) for s in m.stage_stats if s.get(field_name)]
            if vals:
                parts.append(f"{label} +" + "/+".join(vals))
        stat_str = "  ·  ".join(parts)
        trait_lines = (
            wrap_runs(highlight_numbers("特性追加：" + clean_desc(m.trait), T.TEXT_DIM, T.BLUE), fd, col_w - 24)
            if m.trait
            else []
        )
        t_lines_list = [
            wrap_runs(highlight_numbers(clean_desc(t).replace("\n", " "), T.TEXT, T.BLUE), fd, col_w - 24)
            for t in m.talent_updates
        ]
        mat_rows = [g for g in m.materials if g]
        h = 14 + 56 + (len(trait_lines) * lh + 6 if trait_lines else 0)
        for tl in t_lines_list:
            h += len(tl) * lh + 6
        if mat_rows:
            h += 8 + len(mat_rows) * 48
        h += 10
        prepared.append((m, stat_str, trait_lines, t_lines_list, mat_rows, h))

    rows_h = [max(item[-1] for item in prepared[i : i + cols]) for i in range(0, len(prepared), cols)]
    total_h = CARD_PAD + 36 + sum(rows_h) + col_gap * max(0, len(rows_h) - 1) + CARD_PAD

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "模组", accent, f"共 {len(mods)} 套可升级模组")

    fn = T.fonts().bold(16)
    fm = T.fonts().medium(12)
    row_y = y
    for ri in range(0, len(prepared), cols):
        rh = rows_h[ri // cols]
        for ci, item in enumerate(prepared[ri : ri + cols]):
            m, stat_str, trait_lines, t_lines_list, mat_rows, _ = item
            bx = CARD_PAD + ci * (col_w + col_gap)
            d.rounded_rectangle((bx, row_y, bx + col_w, row_y + rh), radius=12, fill=SUB_BG, outline=T.DIVIDER, width=1)
            yy = row_y + 12
            has_img = _draw_module_thumb(img, d, bx + 12, yy, m.name, assets, size=50, radius=10)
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
                yy += 6
                for gi, grp in enumerate(mat_rows):
                    d.text((bx + 12, yy + 20), f"Lv.{gi + 1}", font=fm, fill=T.TEXT_FAINT, anchor="lm")
                    _draw_mat_icons(img, d, bx + 52, yy, [(x.name, x.qty) for x in grp], assets, size=40, gap=6, per_row=8)
                    yy += 48
        row_y += rh + col_gap
    return img


def _render_materials_card(op, width: int, assets: Assets) -> Optional[Image.Image]:
    elite_rows = [
        (lab, op.elite_materials.get(k) or [])
        for k, lab in (("精1", "精一"), ("精2", "精二"))
        if op.elite_materials.get(k)
    ]
    skill_cols = [s for s in op.skills if s.mastery_materials]
    if not elite_rows and not skill_cols:
        return None

    accent = _accent_for(op)
    inner = width - CARD_PAD * 2
    left_w = 340 if skill_cols else inner
    right_x = CARD_PAD + left_w + 20
    right_w = inner - left_w - 20

    elite_h = len(elite_rows) * 58 + 26 if elite_rows else 0
    skill_h = 0
    if skill_cols:
        max_stages = max(len([st for st in s.mastery_materials if st]) for s in skill_cols)
        skill_h = 28 + max_stages * 48
    body_h = max(elite_h, skill_h, 60)
    total_h = CARD_PAD + 36 + body_h + CARD_PAD

    img = Image.new("RGBA", (width, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, width - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = CARD_PAD
    y += _card_header(d, CARD_PAD, y, "养成材料", accent, "精英化与技能专精消耗")

    if elite_rows:
        ey = y
        d.text((CARD_PAD, ey), "精英化", font=T.fonts().bold(14), fill=T.TEXT_DIM, anchor="la")
        ey += 24
        for lab, mats in elite_rows:
            d.text((CARD_PAD, ey + 22), lab, font=T.fonts().medium(13), fill=T.TEXT_FAINT, anchor="lm")
            _draw_mat_icons(img, d, CARD_PAD + 44, ey, [(m.name, m.qty) for m in mats], assets, size=46, gap=7, per_row=6)
            ey += 58

    if skill_cols:
        if elite_rows:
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
            d.text((sx + col_w / 2 - 4, y + 8), ellipsize(sk.name, fs, col_w - 14), font=fs, fill=T.TEXT_STRONG, anchor="mm")
            sy = y + 26
            for si, st in enumerate(sk.mastery_materials):
                if not st:
                    continue
                d.text((sx + 2, sy + 20), f"专{si + 1}", font=fl, fill=T.TEXT_FAINT, anchor="lm")
                _draw_mat_icons(img, d, sx + 28, sy, [(m.name, m.qty) for m in st], assets, size=40, gap=6, per_row=4)
                sy += 48
            if ci < n - 1:
                d.line((sx + col_w - 6, y + 6, sx + col_w - 6, total_h - CARD_PAD), fill=T.DIVIDER, width=1)
    return img


# ------------------------------------------------------------------ 主入口


def render_operator(op, assets: Optional[Assets] = None, note: str = "") -> Image.Image:
    """把干员渲染成完整卡片图（PIL Image，RGB）。"""
    assets = assets or Assets()

    hero = _render_hero(op, assets)
    left_cards = [
        _render_stat_card(op, LEFT_W),
        _render_talent_card(op, LEFT_W),
        _render_base_skill_card(op, LEFT_W, assets),
    ]
    right_cards = [
        _render_skills_card(op, RIGHT_W, assets),
    ]
    mid_left_h = sum(c.height for c in left_cards) + CARD_GAP * (len(left_cards) - 1)
    mid_right_h = sum(c.height for c in right_cards) + CARD_GAP * (len(right_cards) - 1)
    mid_h = max(mid_left_h, mid_right_h)

    bottom_cards: List[Image.Image] = []
    mod_card = _render_modules_card(op, INNER_W, assets)
    if mod_card is not None:
        bottom_cards.append(mod_card)
    mat_card = _render_materials_card(op, INNER_W, assets)
    if mat_card is not None:
        bottom_cards.append(mat_card)
    bot_h = (
        sum(c.height for c in bottom_cards) + CARD_GAP * max(0, len(bottom_cards) - 1)
        if bottom_cards
        else 0
    )

    footer_h = 40
    total_h = (
        MARGIN
        + hero.height
        + CARD_GAP
        + mid_h
        + (CARD_GAP + bot_h if bot_h else 0)
        + CARD_GAP
        + footer_h
        + MARGIN
    )

    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)

    y = MARGIN
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    ly = y
    for c in left_cards:
        canvas.alpha_composite(c, (MARGIN, ly))
        ly += c.height + CARD_GAP
    ry = y
    for c in right_cards:
        canvas.alpha_composite(c, (MARGIN + LEFT_W + COL_GAP, ry))
        ry += c.height + CARD_GAP
    y += mid_h + CARD_GAP

    for c in bottom_cards:
        canvas.alpha_composite(c, (MARGIN, y))
        y += c.height + CARD_GAP

    # 页脚条
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + footer_h), radius=10, fill=(228, 232, 240))
    ff = T.fonts().regular(12)
    left_note = note or "数据来源：PRTS 明日方舟 Wiki（prts.wiki） · 数值以游戏内为准"
    d.text((MARGIN + 16, y + footer_h / 2), ellipsize(left_note, ff, 560), font=ff, fill=T.TEXT_DIM, anchor="lm")
    if op.obtain:
        obt = f"获得方式：{op.obtain}" + (f"（{op.obtain_time}）" if op.obtain_time else "")
        d.text((WIDTH - MARGIN - 16, y + footer_h / 2), ellipsize(obt, ff, 440), font=ff, fill=T.TEXT_DIM, anchor="rm")

    return canvas.convert("RGB")


def to_png_bytes(img: Image.Image, quality: int = 92) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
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
    portrait = assets.portrait(op.char_id, op.name)
    if portrait is not None:
        cropped = _prepare_hero_portrait(portrait, op, art_w, h, compact=True)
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
        detail_h = (
            CARD_PAD
            + head_block_h
            + sum(r[-1] + 10 for r in rows_data)
            + (prog_h + 6 if prog_h else 0)
            + (24 + 94 + 6 if (not single and stages) else 0)
            + CARD_PAD
            - 6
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
            dd.text((tx, dy + 2), sk.name, font=T.fonts().title(21), fill=T.TITLE, anchor="la")
            s_open = f"技能 {sk_idx + 1} · 精英{sk.level}开放" if sk.level else f"技能 {sk_idx + 1} · 初始开放"
            dd.text((tx, dy + 29), s_open, font=T.fonts().regular(12), fill=T.TEXT_FAINT, anchor="la")
            rx = INNER_W - CARD_PAD
            fp = T.fonts().medium(12)
            if sk.trigger_type:
                w = _draw_pill_right(dd, rx, dy + 8, sk.trigger_type, T.GRAY_BG, T.GRAY_TX, fp, px=9, h=22)
                rx -= w + 6
            if sk.sp_type:
                _draw_pill_right(dd, rx, dy + 8, sk.sp_type, T.TEAL_BG, T.TEAL_TX, fp, px=9, h=22)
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
    total_h = MARGIN + hero.height + CARD_GAP + body_h + CARD_GAP + footer_h + MARGIN
    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)
    y = MARGIN
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP
    for c in body_cards:
        canvas.alpha_composite(c, (MARGIN, y))
        y += c.height + CARD_GAP

    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + footer_h), radius=10, fill=(228, 232, 240))
    ff = T.fonts().regular(12)
    d.text((MARGIN + 16, y + footer_h / 2), note or "数据来源：PRTS 明日方舟 Wiki（prts.wiki） · 技能专卡", font=ff, fill=T.TEXT_DIM, anchor="lm")
    d.text((WIDTH - MARGIN - 16, y + footer_h / 2), f"{op.name} · {sk0.name if single else f'全部 {len(selected)} 个技能'}", font=ff, fill=T.TEXT_DIM, anchor="rm")
    return canvas.convert("RGB")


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

    mod_hero_icon = assets.icon("module", m0.name) if single else None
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
        ch += CARD_PAD

        card = Image.new("RGBA", (INNER_W, ch), (0, 0, 0, 0))
        cd = ImageDraw.Draw(card)
        cd.rounded_rectangle((0, 0, INNER_W - 1, ch - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        cy = CARD_PAD
        sub_label = m.type_label or ""
        if m.unlock_level:
            sub_label = f"{sub_label} · 精英2 {m.unlock_level}级解锁" if sub_label else f"精英2 {m.unlock_level}级解锁"
        has_mimg = _draw_module_thumb(card, cd, CARD_PAD, cy, m.name, assets, size=46, radius=10)
        if has_mimg:
            cd.text((CARD_PAD + 58, cy + 4), m.name, font=T.fonts().title(21), fill=T.TITLE, anchor="la")
            if sub_label:
                cd.text((CARD_PAD + 58, cy + 31), sub_label, font=T.fonts().regular(12), fill=T.TEXT_FAINT, anchor="la")
            cy += 56
        else:
            cy += _card_header(cd, CARD_PAD, cy, m.name, accent, sub_label) + 16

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
    total_h = MARGIN + hero.height + CARD_GAP + body_h + CARD_GAP + footer_h + MARGIN
    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)
    y = MARGIN
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP
    for c in mod_cards:
        canvas.alpha_composite(c, (MARGIN, y))
        y += c.height + CARD_GAP

    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + footer_h), radius=10, fill=(228, 232, 240))
    ff = T.fonts().regular(12)
    d.text((MARGIN + 16, y + footer_h / 2), note or "数据来源：PRTS 明日方舟 Wiki（prts.wiki） · 模组专卡", font=ff, fill=T.TEXT_DIM, anchor="lm")
    d.text((WIDTH - MARGIN - 16, y + footer_h / 2), f"{op.name} · {m0.name if single else f'共 {len(selected)} 套模组'}", font=ff, fill=T.TEXT_DIM, anchor="rm")
    return canvas.convert("RGB")
