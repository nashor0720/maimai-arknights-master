"""敌人卡渲染器：把 :class:`arkmaster.model.Enemy` 画成罗德岛战术档案风格的信息卡。

版式与干员卡 / 技能卡 / 模组卡 / 日历卡统一：
* 顶栏 Hero（全宽）：深炭黑底板 + 地位级别色带 + 可选剧情立绘渐隐融合 + 敌人头像 / 代号 / 种族 / 攻击方式 / 简述
* 中部双栏：
  - 左栏：基础属性（多级别四维表 + 移速/攻速/重量/目标价值等战术参数）/ 异常状态抗性（免疫 / 可生效标签）
  - 右栏：核心机制与特性（自动识别形态/阶段标题与数值高亮）/ 敌方技能（含初始/消耗技力与完整效果）
* 底部：统一战术页脚条
"""

from __future__ import annotations

import io
import math
import re
from typing import List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .model import Enemy, EnemyLevel, EnemySkill
from .textutil import clean_desc, draw_lines, ellipsize, highlight_numbers, wrap_plain, wrap_runs

# ------------------------------------------------------------------ 常量

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
COL_GAP = 16
LEFT_W = 420
RIGHT_W = INNER_W - LEFT_W - COL_GAP  # 600
CARD_GAP = 14
CARD_PAD = 20
CARD_RADIUS = 14
_MAX_SUBCARD_H = 10000

Color = Tuple[int, int, int]

PAGE_BG: Color = (238, 241, 246)
HERO_BG: Color = (22, 26, 34)
HERO_PANEL: Color = (32, 38, 49)
HERO_BORDER: Color = (54, 63, 78)
HERO_TEXT: Color = (244, 246, 250)
HERO_SUB: Color = (176, 186, 202)
HERO_DIM: Color = (122, 132, 150)

CARD_BG: Color = (255, 255, 255)
CARD_BORDER: Color = (224, 229, 238)
SUB_BG: Color = (246, 248, 252)
HI_ROW_BG: Color = (238, 244, 255)
FOOTER_BG: Color = (228, 232, 240)

IMMUNE_BG: Color = (254, 236, 236)
IMMUNE_FG: Color = (194, 48, 48)
IMMUNE_BORDER: Color = (244, 198, 198)

VULN_BG: Color = (242, 245, 250)
VULN_FG: Color = (94, 106, 126)
VULN_BORDER: Color = (222, 228, 238)

RANK_ACCENT = {
    "领袖": (217, 70, 70),   # 绯红
    "精英": (229, 142, 38),  # 琥珀橙
    "普通": (92, 112, 136),  # 战术灰蓝
}

_PHASE_HEADER_RE = re.compile(
    r"^(?:【[^】]{1,20}】|＜[^＞]{1,20}＞|<[^>]{1,20}>|"
    r"[^\s，。；：,.!:]{1,8}(?:阶段|形态|姿态|状态)(?:<[^>]{1,12}>|＜[^＞]{1,12}＞|\([^)]{1,12}\)|（[^）]{1,12}）)?|"
    r"(?:重生后|常态|狂暴)[^\n]{0,6})$"
)


# ------------------------------------------------------------------ 图形原语


def _accent_for(enemy: Enemy) -> Color:
    rank = (enemy.rank or "").strip()
    for key, col in RANK_ACCENT.items():
        if key in rank:
            return col
    return RANK_ACCENT["普通"]


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    out = img.convert("RGBA")
    mask = _round_mask(out.size, radius)
    alpha = ImageChops.multiply(out.split()[3], mask)
    out.putalpha(alpha)
    return out


def _fit(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    w, h = img.size
    scale = min(box_w / max(1, w), box_h / max(1, h))
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)


def _crop_alpha(img: Image.Image) -> Image.Image:
    out = img.convert("RGBA")
    bbox = out.getbbox()
    return out.crop(bbox) if bbox else out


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
    text = " ".join(text.splitlines())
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
    text = " ".join(text.splitlines())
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
    ft = T.fonts().title(20)
    draw.rounded_rectangle((x, y + 3, x + 5, y + 23), radius=2, fill=accent)
    draw.text((x + 13, y), title, font=ft, fill=T.TITLE, anchor="la")
    if sub:
        fs = T.fonts().regular(12)
        tw = ft.getlength(title)
        draw.text((x + 13 + tw + 10, y + 8), sub, font=fs, fill=T.TEXT_FAINT, anchor="la")
    return 36


# ------------------------------------------------------------------ 1. Hero 顶栏


def _render_hero(enemy: Enemy, assets) -> Image.Image:
    accent = _accent_for(enemy)

    portrait = None
    if assets is not None and getattr(enemy, "portrait_file", ""):
        try:
            portrait = assets.thumb(enemy.portrait_file, 640)
        except Exception:
            portrait = None

    avatar = None
    if assets is not None and getattr(enemy, "name", ""):
        try:
            avatar = assets.enemy_avatar(enemy.name)
        except Exception:
            avatar = None

    has_portrait = portrait is not None
    content_max_w = 576 if has_portrait else (INNER_W - 56)

    f_desc = T.fonts().regular(14)
    f_appear = T.fonts().regular(12)
    desc_text = clean_desc(enemy.desc) if enemy.desc else ""
    desc_lines = wrap_plain(desc_text, f_desc, content_max_w)[:3] if desc_text else []
    appear_text = f"登场活动：{enemy.appear}" if enemy.appear else ""
    appear_lines = wrap_plain(appear_text, f_appear, content_max_w)[:2] if appear_text else []

    h = 166 + (len(desc_lines) * 21 + 12 if desc_lines else 0) + (len(appear_lines) * 18 + 8 if appear_lines else 0)
    h = max(238, h)

    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)

    # 顶部地位色带
    d.rectangle((0, 0, INNER_W, 4), fill=accent + (255,))

    # 战术斜线底纹 + ENEMY DOSSIER 水印
    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    for offset in range(-h, INNER_W, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 9), width=1)
    fwm = T.fonts().title(72)
    dd.text((22, 10), "ENEMY DOSSIER", font=fwm, fill=(255, 255, 255, 13), anchor="la")
    hero.alpha_composite(deco, (0, 0))

    # 右侧可选剧情立绘渐隐融合（先在原图坐标系裁剪视窗再缩放，杜绝极端宽高比整图放大 OOM）
    if portrait is not None:
        try:
            art_w = 430
            src = _crop_alpha(portrait)
            try:
                sw, sh = src.size
                if sw > 0 and sh > 0:
                    scale = max(art_w / float(sw), (h * 1.12) / float(sh))
                    nw = max(art_w, int(round(sw * scale)))
                    nh = max(h, int(round(sh * scale)))
                    crop_x = max(0, (nw - art_w) // 2)
                    sx0 = max(0, int(math.floor(crop_x * sw / float(nw))))
                    sx1 = min(sw, max(sx0 + 1, int(math.ceil((crop_x + art_w) * sw / float(nw)))))
                    sy1 = min(sh, max(1, int(math.ceil(h * sh / float(nh)))))
                    roi = src.crop((sx0, 0, sx1, sy1))
                    try:
                        cropped = roi.resize((art_w, h), Image.LANCZOS)
                    finally:
                        roi.close()
                    fade = Image.new("L", (art_w, h), 255)
                    fd = ImageDraw.Draw(fade)
                    fade_left = 150
                    for px in range(fade_left):
                        a = int(255 * (px / fade_left) ** 1.35)
                        fd.line((px, 0, px, h), fill=a)
                    alpha = ImageChops.multiply(cropped.split()[3], fade)
                    fade.close()
                    cropped.putalpha(alpha)
                    hero.alpha_composite(cropped, (INNER_W - art_w, 0))
                    cropped.close()
            finally:
                src.close()
        except Exception:
            pass

    # 左侧敌人头像
    ax, ay, av_size = 26, 26, 112
    d.rounded_rectangle(
        (ax, ay, ax + av_size, ay + av_size),
        radius=14,
        fill=HERO_PANEL + (255,),
        outline=accent + (255,),
        width=2,
    )
    if avatar is not None:
        fitted = _fit(avatar.convert("RGBA"), av_size - 8, av_size - 8)
        fitted = _roundify(fitted, 10)
        ox = ax + (av_size - fitted.width) // 2
        oy = ay + (av_size - fitted.height) // 2
        hero.alpha_composite(fitted, (ox, oy))
    else:
        f_ph = T.fonts().title(28)
        ch = (enemy.code_index or enemy.name[:2] or "EN")[:3]
        d.text((ax + av_size // 2, ay + av_size // 2), ch, font=f_ph, fill=HERO_DIM + (255,), anchor="mm")

    # 头像右侧：地位标签 / 代号 / 名称 / 元信息胶囊
    tx = ax + av_size + 18
    ty = ay + 2
    f_badge = T.fonts().bold(13)
    f_meta = T.fonts().regular(13)

    cx = float(tx)
    rank_label = enemy.rank or "敌方单位"
    cx += _draw_pill(d, cx, ty, rank_label, accent, (255, 255, 255), f_badge, px=11, h=24) + 8
    if enemy.code_index:
        cx += _draw_pill(
            d, cx, ty, f"代号 {enemy.code_index}", HERO_PANEL, HERO_TEXT, f_meta, px=10, h=24, outline=HERO_BORDER
        ) + 8
    if enemy.enemy_id:
        d.text((cx + 2, ty + 12), enemy.enemy_id, font=T.fonts().regular(12), fill=HERO_DIM + (255,), anchor="lm")

    # 名称（长名自动缩字号）
    name_max_w = max(220, content_max_w - (av_size + 18))
    name_size = 34
    f_name = T.fonts().title(name_size)
    name = " ".join(enemy.name.splitlines())
    while name_size > 20 and f_name.getlength(name) > name_max_w:
        name_size -= 2
        f_name = T.fonts().title(name_size)
    d.text((tx, ty + 34), ellipsize(name, f_name, name_max_w), font=f_name, fill=HERO_TEXT + (255,), anchor="la")

    # 种族 / 伤害类型 / 攻击方式 / 行动方式 胶囊
    pills = [p for p in (enemy.race, enemy.damage_type, enemy.attack_type, enemy.motion) if p]
    px_cur = float(tx)
    py_cur = ty + 34 + name_size + 12
    for p in pills:
        p = " ".join(p.splitlines())
        pw = f_meta.getlength(p) + 20
        if px_cur + pw > tx + name_max_w + 10:
            break
        px_cur += _draw_pill(
            d, px_cur, py_cur, p, HERO_PANEL, HERO_SUB, f_meta, px=10, h=24, outline=HERO_BORDER
        ) + 7

    # 描述与登场活动
    cur_y = ay + av_size + 16
    if desc_lines:
        for ln in desc_lines:
            d.text((ax, cur_y), ln, font=f_desc, fill=HERO_SUB + (255,), anchor="la")
            cur_y += 21
        cur_y += 6
    if appear_lines:
        for ln in appear_lines:
            d.text((ax, cur_y), ln, font=f_appear, fill=HERO_DIM + (255,), anchor="la")
            cur_y += 18

    return _roundify(hero, CARD_RADIUS)


# ------------------------------------------------------------------ 2. 左栏：基础属性卡


def _distinct_stat_levels(levels: Sequence[EnemyLevel]) -> List[EnemyLevel]:
    if not levels:
        return []
    out: List[EnemyLevel] = [levels[0]]
    seen = {(levels[0].hp, levels[0].atk, levels[0].defense, levels[0].res)}
    for lv in levels[1:]:
        sig = (lv.hp, lv.atk, lv.defense, lv.res)
        if sig not in seen:
            seen.add(sig)
            out.append(lv)
    return out


def _render_stats_card(
    enemy: Enemy, accent: Color, width: int = LEFT_W, *, extra_h: int = 0
) -> Image.Image:
    w = width
    pad = CARD_PAD
    inner = w - pad * 2
    lv0 = enemy.levels[0] if enemy.levels else EnemyLevel(index=0)
    stat_levels = _distinct_stat_levels(enemy.levels)
    multi = len(stat_levels) > 1
    single_row_tiles = (not multi) and (w >= 500)

    # 次级战术参数
    params: List[Tuple[str, str]] = []
    if lv0.move_speed:
        params.append(("移动速度", lv0.move_speed))
    if lv0.atk_interval:
        val = lv0.atk_interval
        if lv0.atk_speed and lv0.atk_speed not in ("100", "100.0"):
            val += f" (攻速 {lv0.atk_speed})"
        params.append(("攻击间隔", val))
    elif lv0.atk_speed:
        params.append(("攻击速度", lv0.atk_speed))
    if lv0.weight:
        params.append(("重量等级", lv0.weight))
    if lv0.life_point:
        params.append(("目标价值", lv0.life_point))
    if lv0.range_radius and lv0.range_radius not in ("0", "0.0", "无"):
        params.append(("攻击半径", lv0.range_radius))
    if lv0.hp_regen and lv0.hp_regen not in ("0", "0.0"):
        params.append(("生命恢复", f"{lv0.hp_regen}/s"))
    if lv0.elemental_res and lv0.elemental_res not in ("0", "0.0"):
        params.append(("元素抗性", lv0.elemental_res))
    if lv0.damage_res and lv0.damage_res not in ("0", "0.0"):
        params.append(("损伤抵抗", lv0.damage_res))

    # 计算总高度（并把 extra_h 均匀融入行距与分隔留白，避免底部死空白）
    header_h = 36
    param_rows = (len(params) + 1) // 2
    add = max(0, extra_h)
    row_h = 30
    tile_h = 58
    param_step = 34
    div_gap = 12

    if multi:
        row_inc = min(6, add // max(2, len(stat_levels) + param_rows + 1)) if add else 0
        row_h = 30 + row_inc
        core_h = 28 + len(stat_levels) * row_h + 10
    elif single_row_tiles:
        tile_h = 58 + (min(14, add // 2) if add else 0)
        core_h = tile_h + 12
    else:
        tile_h = 58 + (min(8, add // 3) if add else 0)
        core_h = 2 * tile_h + 10 + 8

    base_params_h = (div_gap + param_rows * param_step) if params else 0
    raw_h = pad + header_h + core_h + base_params_h + pad
    base_no_extra = (
        pad
        + header_h
        + (28 + len(stat_levels) * 30 + 10 if multi else (58 + 12 if single_row_tiles else 2 * 58 + 18))
        + ((12 + param_rows * 34) if params else 0)
        + pad
    )
    rem = max(0, (base_no_extra + add) - raw_h)
    if params and rem > 0:
        p_inc = min(6, rem // max(1, param_rows))
        param_step += p_inc
        rem = max(0, rem - p_inc * param_rows)
        div_inc = min(14, rem)
        div_gap += div_inc
        rem = max(0, rem - div_inc)
    total_h = min(_MAX_SUBCARD_H, max(60, pad + header_h + core_h + ((div_gap + param_rows * param_step) if params else 0) + pad + rem))
    top_pad_shift = rem // 2

    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    sub = f"Lv.0 ~ Lv.{enemy.levels[-1].index}" if len(enemy.levels) > 1 else "Lv.0"
    y += _card_header(d, pad, y, "基础属性", accent, sub=sub)
    y += top_pad_shift

    f_lbl = T.fonts().regular(12)
    f_val = T.fonts().bold(20 if not single_row_tiles else 19)
    f_th = T.fonts().bold(12)
    f_td = T.fonts().bold(14)

    if multi:
        # 多级别四维表（按宽度比例自适应列宽）
        w0 = max(48, int(inner * 0.14))
        w1 = max(84, int(inner * 0.26))
        w2 = max(74, int(inner * 0.22))
        w3 = max(68, int(inner * 0.20))
        w4 = max(56, inner - w0 - w1 - w2 - w3)
        cols = [("级别", w0), ("生命", w1), ("攻击", w2), ("防御", w3), ("法抗", w4)]
        d.rounded_rectangle((pad, y, pad + inner, y + 26), radius=6, fill=SUB_BG)
        cx = pad
        for title, cw in cols:
            d.text((cx + cw / 2, y + 13), title, font=f_th, fill=T.TEXT_DIM, anchor="mm")
            cx += cw
        y += 28
        bar_h = min(row_h - 2, 32)
        for idx, lv in enumerate(stat_levels):
            bg = HI_ROW_BG if idx == 0 else (SUB_BG if idx % 2 == 0 else CARD_BG)
            d.rounded_rectangle((pad, y, pad + inner, y + bar_h), radius=6, fill=bg)
            vals = [f"Lv.{lv.index}", lv.hp or "-", lv.atk or "-", lv.defense or "-", lv.res or "-"]
            cx = pad
            for ci, ((_t, cw), v) in enumerate(zip(cols, vals, strict=True)):
                fg = accent if ci == 0 else T.TITLE
                d.text((cx + cw / 2, y + bar_h / 2), v, font=f_td, fill=fg, anchor="mm")
                cx += cw
            y += row_h
        y += 8
    elif single_row_tiles:
        # 宽卡片单级别：四格并排单行，紧凑且视觉舒展
        tiles = [
            ("最大生命值", lv0.hp or "-"),
            ("攻击力", lv0.atk or "-"),
            ("防御力", lv0.defense or "-"),
            ("法术抗性", lv0.res or "-"),
        ]
        gap = 10
        tw = (inner - gap * 3) // 4
        for i, (lbl, val) in enumerate(tiles):
            tx = pad + i * (tw + gap)
            d.rounded_rectangle((tx, y, tx + tw, y + tile_h), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
            d.text((tx + 12, y + 10 + (tile_h - 58) // 3), lbl, font=f_lbl, fill=T.TEXT_DIM, anchor="la")
            d.text(
                (tx + 12, y + 29 + (tile_h - 58) // 2),
                ellipsize(val, f_val, tw - 20),
                font=f_val,
                fill=T.TITLE,
                anchor="la",
            )
        y += tile_h + 12
    else:
        # 常规宽度单级别 2x2 大数值格
        tiles = [
            ("最大生命值", lv0.hp or "-"),
            ("攻击力", lv0.atk or "-"),
            ("防御力", lv0.defense or "-"),
            ("法术抗性", lv0.res or "-"),
        ]
        gap = 10
        tw = (inner - gap) // 2
        for i, (lbl, val) in enumerate(tiles):
            col = i % 2
            row = i // 2
            tx = pad + col * (tw + gap)
            ty = y + row * (tile_h + gap)
            d.rounded_rectangle((tx, ty, tx + tw, ty + tile_h), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
            d.text((tx + 12, ty + 10 + (tile_h - 58) // 3), lbl, font=f_lbl, fill=T.TEXT_DIM, anchor="la")
            d.text((tx + 12, ty + 28 + (tile_h - 58) // 2), val, font=f_val, fill=T.TITLE, anchor="la")
        y += 2 * tile_h + gap + 8

    # 次级战术参数 2 列
    if params:
        d.line((pad, y, pad + inner, y), fill=CARD_BORDER, width=1)
        y += div_gap
        gap = 10
        pw = (inner - gap) // 2
        f_pk = T.fonts().regular(13)
        f_pv = T.fonts().bold(13)
        bar_h = min(30, param_step - 6)
        for i, (k, v) in enumerate(params):
            col = i % 2
            row = i // 2
            px = pad + col * (pw + gap)
            py = y + row * param_step
            d.rounded_rectangle((px, py, px + pw, py + bar_h), radius=7, fill=SUB_BG)
            d.text((px + 10, py + bar_h / 2), k, font=f_pk, fill=T.TEXT_DIM, anchor="lm")
            d.text((px + pw - 10, py + bar_h / 2), ellipsize(v, f_pv, pw - 74), font=f_pv, fill=T.TITLE, anchor="rm")

    return card


# ------------------------------------------------------------------ 3. 异常状态抗性卡


def _layout_pills(items: Sequence[str], font, max_w: int, px: int = 10, gap_x: int = 8) -> List[List[Tuple[str, float]]]:
    rows: List[List[Tuple[str, float]]] = []
    cur: List[Tuple[str, float]] = []
    cur_w = 0.0
    max_lbl_w = max(40, max_w - px * 2)
    for item in items:
        label = ellipsize(item, font, max_lbl_w)
        pw = font.getlength(label) + px * 2
        if cur and cur_w + gap_x + pw > max_w:
            rows.append(cur)
            cur = [(label, pw)]
            cur_w = pw
        else:
            cur_w = (cur_w + gap_x + pw) if cur else pw
            cur.append((label, pw))
    if cur:
        rows.append(cur)
    return rows


def _render_resist_card(
    enemy: Enemy, accent: Color, width: int = LEFT_W, *, extra_h: int = 0
) -> Image.Image:
    w = width
    pad = CARD_PAD
    inner = w - pad * 2
    lv0 = enemy.levels[0] if enemy.levels else EnemyLevel(index=0)
    imm = lv0.immunities
    vul = lv0.vulnerabilities

    f_sub = T.fonts().bold(13)
    f_pill = T.fonts().regular(13)

    imm_rows = _layout_pills(imm, f_pill, inner, px=10, gap_x=7) if imm else []
    vul_rows = _layout_pills(vul, f_pill, inner, px=10, gap_x=7) if vul else []

    base_body_h = 0
    if imm_rows:
        base_body_h += 22 + len(imm_rows) * 30 + (8 if vul_rows else 0)
    if vul_rows:
        base_body_h += 22 + len(vul_rows) * 30
    if not imm_rows and not vul_rows:
        base_body_h = 26

    add = max(0, extra_h)
    total_rows = len(imm_rows) + len(vul_rows)
    row_step = 30 + (min(6, add // max(1, total_rows + 1)) if (total_rows and add) else 0)
    mid_gap = 8 + (min(16, max(0, add - (row_step - 30) * total_rows) // 2) if (imm_rows and vul_rows and add) else 0)

    used_body_h = 0
    if imm_rows:
        used_body_h += 22 + len(imm_rows) * row_step + (mid_gap if vul_rows else 0)
    if vul_rows:
        used_body_h += 22 + len(vul_rows) * row_step
    if not imm_rows and not vul_rows:
        used_body_h = 26

    total_h = min(_MAX_SUBCARD_H, max(60, pad + 36 + max(base_body_h + add, used_body_h) + pad))
    top_shift = max(0, (total_h - (pad + 36 + used_body_h + pad)) // 2)

    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    y += _card_header(d, pad, y, "异常状态抗性", accent, sub="RESISTANCE")
    y += top_shift

    if not imm_rows and not vul_rows:
        d.text((pad, y + 2), "无特殊异常抗性记录", font=f_pill, fill=T.TEXT_DIM, anchor="la")
        return card

    if imm_rows:
        d.text((pad, y), f"免疫（{len(imm)}项）", font=f_sub, fill=IMMUNE_FG, anchor="la")
        y += 22
        for row in imm_rows:
            cx = float(pad)
            for label, _pw in row:
                cx += _draw_pill(d, cx, y, label, IMMUNE_BG, IMMUNE_FG, f_pill, px=10, h=24, outline=IMMUNE_BORDER) + 7
            y += row_step
        if vul_rows:
            y += mid_gap

    if vul_rows:
        d.text((pad, y), f"可生效（{len(vul)}项）", font=f_sub, fill=VULN_FG, anchor="la")
        y += 22
        for row in vul_rows:
            cx = float(pad)
            for label, _pw in row:
                cx += _draw_pill(d, cx, y, label, VULN_BG, VULN_FG, f_pill, px=10, h=24, outline=VULN_BORDER) + 7
            y += row_step

    return card


# ------------------------------------------------------------------ 4. 核心机制与特性卡


def _split_mechanic_blocks(text: str) -> List[Tuple[bool, str]]:
    """把机制文本拆成 (是否形态/阶段小标题, 正文) 列表。"""
    cleaned = clean_desc(text)
    if not cleaned:
        return []
    blocks: List[Tuple[bool, str]] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 去掉前导项目符号
        line_clean = re.sub(r"^[·•\-*]\s*", "", line)
        is_hdr = bool(_PHASE_HEADER_RE.match(line_clean)) or (
            len(line_clean) <= 14 and line_clean.endswith(("：", ":"))
        )
        blocks.append((is_hdr, line_clean))
    return blocks


def _render_mechanics_card(
    enemy: Enemy, accent: Color, width: int = RIGHT_W, *, extra_h: int = 0
) -> Image.Image:
    w = width
    pad = CARD_PAD
    inner = w - pad * 2
    lv0 = enemy.levels[0] if enemy.levels else EnemyLevel(index=0)

    mech_text = (lv0.talent or "").strip() or (enemy.ability or "").strip()
    blocks = _split_mechanic_blocks(mech_text)

    f_hdr = T.fonts().bold(15)
    f_body = T.fonts().regular(14)
    line_h = 22

    # 全宽模式且含多阶段标题时，把每个阶段分组装进柔和底框，层次清晰且阅读更省力
    has_phases = sum(1 for is_hdr, _ in blocks if is_hdr) >= 2
    if w >= 900 and has_phases:
        intro_lines_list: List[List] = []
        phases: List[Tuple[str, List[List]]] = []
        cur_title: Optional[str] = None
        cur_items: List[List] = []
        for is_hdr, txt in blocks:
            if is_hdr:
                if cur_title is not None:
                    phases.append((cur_title, cur_items))
                cur_title = txt
                cur_items = []
            else:
                runs = highlight_numbers(txt, T.TEXT, T.BLUE)
                if cur_title is None:
                    intro_lines_list.append(wrap_runs(runs, f_body, inner - 16))
                else:
                    cur_items.append(wrap_runs(runs, f_body, inner - 42))
        if cur_title is not None:
            phases.append((cur_title, cur_items))

        body_h = 0
        if intro_lines_list:
            for lns in intro_lines_list:
                body_h += len(lns) * line_h + 6
            body_h += 8
        phase_specs = []
        for ptitle, pitems in phases:
            ph = 12 + 24 + sum(len(lns) * line_h + 6 for lns in pitems) + 8
            phase_specs.append((ptitle, pitems, ph))
            body_h += ph + 10
        if phase_specs:
            body_h -= 10

        total_h = min(_MAX_SUBCARD_H, max(60, pad + 36 + body_h + pad))
        card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(card)
        d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        y = pad + _card_header(d, pad, pad, "核心机制与特性", accent, sub="MECHANICS")

        if intro_lines_list:
            for lns in intro_lines_list:
                d.ellipse((pad + 2, y + 7, pad + 7, y + 12), fill=T.TEXT_FAINT)
                draw_lines(d, pad + 14, y, lns, f_body, line_height=line_h)
                y += len(lns) * line_h + 6
            y += 8

        for ptitle, pitems, ph in phase_specs:
            d.rounded_rectangle((pad, y, pad + inner, y + ph), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
            d.rounded_rectangle((pad + 12, y + 14, pad + 17, y + 28), radius=2, fill=accent)
            d.text((pad + 25, y + 11), ptitle, font=f_hdr, fill=T.TITLE, anchor="la")
            py = y + 38
            for lns in pitems:
                d.ellipse((pad + 16, py + 7, pad + 21, py + 12), fill=T.TEXT_FAINT)
                draw_lines(d, pad + 28, py, lns, f_body, line_height=line_h)
                py += len(lns) * line_h + 6
            y += ph + 10
        return card

    # 常规栏宽排版
    rendered: List[Tuple[bool, object]] = []
    base_body_h = 0
    if not blocks:
        base_body_h = 26
    else:
        for idx, (is_hdr, txt) in enumerate(blocks):
            if is_hdr:
                if idx > 0:
                    base_body_h += 8
                rendered.append((True, txt))
                base_body_h += 26
            else:
                runs = highlight_numbers(txt, T.TEXT, T.BLUE)
                lines = wrap_runs(runs, f_body, inner - 14)
                rendered.append((False, lines))
                base_body_h += len(lines) * line_h + 6

    add = max(0, extra_h)
    item_gap_extra = 0
    if rendered and add > 0:
        item_gap_extra = min(6, add // max(1, len(rendered)))
    used_extra = item_gap_extra * max(0, len(rendered) - 1) if rendered else 0
    total_h = min(_MAX_SUBCARD_H, max(60, pad + 36 + base_body_h + max(add, used_extra) + pad))
    top_shift = max(0, (add - used_extra) // 2) if (not rendered or len(rendered) <= 4) else 0

    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    y += _card_header(d, pad, y, "核心机制与特性", accent, sub="MECHANICS")
    y += top_shift

    if not rendered:
        d.text((pad, y + 2), "该敌人无特殊机制描述（按基础属性接敌即可）。", font=f_body, fill=T.TEXT_DIM, anchor="la")
        return card

    for idx, (is_hdr, payload) in enumerate(rendered):
        if idx > 0:
            y += item_gap_extra
        if is_hdr:
            if idx > 0:
                y += 8
            d.rounded_rectangle((pad, y + 4, pad + 6, y + 18), radius=3, fill=accent)
            d.text((pad + 13, y + 1), str(payload), font=f_hdr, fill=T.TITLE, anchor="la")
            y += 26
        else:
            d.ellipse((pad + 2, y + 7, pad + 7, y + 12), fill=T.TEXT_FAINT)
            draw_lines(d, pad + 14, y, payload, f_body, line_height=line_h)
            y += len(payload) * line_h + 6

    return card


# ------------------------------------------------------------------ 5. 敌方技能卡


def _render_skills_card(
    skills: Sequence[EnemySkill],
    accent: Color,
    width: int = RIGHT_W,
    *,
    extra_h: int = 0,
    two_col: bool = False,
) -> Image.Image:
    w = width
    pad = CARD_PAD
    inner = w - pad * 2

    f_name = T.fonts().bold(16)
    f_sp = T.fonts().bold(12)
    f_desc = T.fonts().regular(14)
    line_h = 22

    def _prep(sk: EnemySkill, box_w: int) -> Tuple[str, str, List, int, int]:
        sp_parts = []
        if sk.sp_init:
            sp_parts.append(f"初始 {sk.sp_init}")
        if sk.sp_cost:
            sp_parts.append(f"消耗 {sk.sp_cost}")
        sp_label = " / ".join(sp_parts)
        desc_text = clean_desc(sk.desc)
        runs = highlight_numbers(desc_text, T.TEXT, T.BLUE) if desc_text else []
        lines = wrap_runs(runs, f_desc, box_w - 30) if runs else []
        box_h = 12 + 24 + (len(lines) * line_h + 6 if lines else 0) + 10
        return (sk.name, sp_label, lines, box_w, box_h)

    if two_col and len(skills) >= 2:
        col_gap = 12
        col_w = (inner - col_gap) // 2
        n = len(skills)
        pair_end = (n // 2) * 2
        row_specs: List[List[Tuple[str, str, List, int, int]]] = []
        for i in range(0, pair_end, 2):
            pair = [_prep(sk, col_w) for sk in skills[i : i + 2]]
            rh = max(it[4] for it in pair)
            row_specs.append([(it[0], it[1], it[2], it[3], rh) for it in pair])
        if n % 2 == 1:
            row_specs.append([_prep(skills[-1], inner)])

        body_h = sum(r[0][4] for r in row_specs) + 10 * max(0, len(row_specs) - 1)
        total_h = min(_MAX_SUBCARD_H, max(60, pad + 36 + body_h + pad))
        card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(card)
        d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)
        y = pad + _card_header(d, pad, pad, "敌方技能", accent, sub=f"SKILLS · {len(skills)}")

        for row in row_specs:
            rh = row[0][4]
            for ci, (sname, sp_label, lines, bw, _) in enumerate(row):
                bx = pad + ci * (col_w + col_gap)
                d.rounded_rectangle((bx, y, bx + bw, y + rh), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
                d.rounded_rectangle((bx, y + 10, bx + 4, y + rh - 10), radius=2, fill=accent)
                sp_w = (f_sp.getlength(sp_label) + 22) if sp_label else 0
                title_max_w = bw - 26 - sp_w
                d.text((bx + 14, y + 12), ellipsize(sname, f_name, title_max_w), font=f_name, fill=T.TITLE, anchor="la")
                if sp_label:
                    _draw_pill_right(d, bx + bw - 12, y + 10, sp_label, HI_ROW_BG, T.BLUE, f_sp, px=9, h=22)
                if lines:
                    draw_lines(d, bx + 14, y + 40, lines, f_desc, line_height=line_h)
            y += rh + 10
        return card

    # 单列技能卡（支持 extra_h 均匀吸收微差）
    prepared = [list(_prep(sk, inner)) for sk in skills]
    body_h = sum(it[4] for it in prepared) + 10 * max(0, len(prepared) - 1)
    add = max(0, extra_h)
    if prepared and add > 0:
        q, r = divmod(add, len(prepared))
        for idx, it in enumerate(prepared):
            it[4] += q + (1 if idx < r else 0)
        body_h += add

    total_h = min(_MAX_SUBCARD_H, max(60, pad + 36 + body_h + pad))
    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    y += _card_header(d, pad, y, "敌方技能", accent, sub=f"SKILLS · {len(skills)}")

    for sname, sp_label, lines, bw, box_h in prepared:
        d.rounded_rectangle((pad, y, pad + bw, y + box_h), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
        d.rounded_rectangle((pad, y + 10, pad + 4, y + box_h - 10), radius=2, fill=accent)
        sp_w = (f_sp.getlength(sp_label) + 22) if sp_label else 0
        title_max_w = bw - 26 - sp_w
        content_h = 24 + (len(lines) * line_h + 6 if lines else 0)
        ty = y + max(12, (box_h - content_h) // 2)
        d.text((pad + 14, ty), ellipsize(sname, f_name, title_max_w), font=f_name, fill=T.TITLE, anchor="la")
        if sp_label:
            _draw_pill_right(d, pad + bw - 12, ty - 2, sp_label, HI_ROW_BG, T.BLUE, f_sp, px=9, h=22)
        if lines:
            draw_lines(d, pad + 14, ty + 28, lines, f_desc, line_height=line_h)
        y += box_h + 10

    return card


# ------------------------------------------------------------------ 6. 总装配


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


def render_enemy(enemy: Enemy, assets=None, note: str = "") -> Image.Image:
    """渲染完整的敌人战术档案卡（参照干员卡 Bento 自适应排布，消除左右大留白）。"""
    accent = _accent_for(enemy)
    created: List[Image.Image] = []

    def _track(im: Image.Image) -> Image.Image:
        created.append(im)
        return im

    try:
        hero = _track(_render_hero(enemy, assets))
        lv0 = enemy.levels[0] if enemy.levels else None
        skills = list(lv0.skills) if (lv0 and lv0.skills) else []
        has_skills = bool(skills)

        # 基准双栏方案（std）：左 [属性, 抗性] / 右 [机制, 技能?]
        st_std = _track(_render_stats_card(enemy, accent, LEFT_W))
        re_std = _track(_render_resist_card(enemy, accent, LEFT_W))
        me_std = _track(_render_mechanics_card(enemy, accent, RIGHT_W))
        sk_std = _track(_render_skills_card(skills, accent, RIGHT_W)) if has_skills else None

        l_std = _col_height([st_std, re_std])
        r_std = _col_height([me_std] + ([sk_std] if sk_std is not None else []))
        gap_std = abs(l_std - r_std)

        # 候选布局：(不平衡度, 优先级, 模式名, lw, rw, left_spec, right_spec, bottom_cards)
        # 优先级越小越偏向标准紧凑布局；仅当能显著缩小不平衡度时切换流式布局
        chosen_mode = "std"
        left_w, right_w = LEFT_W, RIGHT_W
        left_cards: List[Image.Image] = [st_std, re_std]
        right_cards: List[Image.Image] = [me_std] + ([sk_std] if sk_std is not None else [])
        bottom_cards: List[Image.Image] = []

        if gap_std > 90:
            best_score = (gap_std, 0)

            # 方案 2（无技能短机制，如源石虫/普通/精英怪）：双等宽栏，左 [属性] / 右 [机制, 抗性]
            if not has_skills and (l_std - r_std) > 120:
                eq_lw = (INNER_W - COL_GAP) // 2
                eq_rw = INNER_W - eq_lw - COL_GAP
                st_eq = _track(_render_stats_card(enemy, accent, eq_lw))
                me_eq = _track(_render_mechanics_card(enemy, accent, eq_rw))
                re_eq = _track(_render_resist_card(enemy, accent, eq_rw))
                g_eq = abs(_col_height([st_eq]) - _col_height([me_eq, re_eq]))
                if g_eq + 30 < best_score[0]:
                    best_score = (g_eq, 1)
                    chosen_mode = "move_resist"
                    left_w, right_w = eq_lw, eq_rw
                    left_cards = [st_eq]
                    right_cards = [me_eq, re_eq]
                    bottom_cards = []

            # 方案 3（多技能领袖，如爱国者/蒸汽骑士）：左 [属性, 抗性] / 右 [机制]，底部全宽双列 [敌方技能]
            if has_skills and (r_std - l_std) > 120:
                g_sb = abs(l_std - me_std.height)
                cand_lw, cand_rw = LEFT_W, RIGHT_W
                cand_l = [st_std, re_std]
                cand_r = [me_std]
                # 若单靠机制仍明显高于左栏，尝试小幅加宽右栏（386 / 634）减少折行
                if me_std.height - l_std > 110:
                    alt_lw, alt_rw = 386, INNER_W - 386 - COL_GAP
                    st_a = _track(_render_stats_card(enemy, accent, alt_lw))
                    re_a = _track(_render_resist_card(enemy, accent, alt_lw))
                    me_a = _track(_render_mechanics_card(enemy, accent, alt_rw))
                    g_a = abs(_col_height([st_a, re_a]) - me_a.height)
                    if g_a + 16 < g_sb:
                        g_sb = g_a
                        cand_lw, cand_rw = alt_lw, alt_rw
                        cand_l, cand_r = [st_a, re_a], [me_a]
                if g_sb + 30 < best_score[0]:
                    best_score = (g_sb, 2)
                    chosen_mode = "skills_bottom"
                    left_w, right_w = cand_lw, cand_rw
                    left_cards = cand_l
                    right_cards = cand_r
                    bottom_cards = [_track(_render_skills_card(skills, accent, INNER_W, two_col=True))]

            # 方案 4（超长机制巨型领袖，如奎隆/黑蛇）：上排双栏 [属性] | [抗性]，下方全宽 [机制] + [双列技能]
            if best_score[0] > 130 and (me_std.height - l_std) > 110:
                fs_lw = 540
                fs_rw = INNER_W - fs_lw - COL_GAP
                st_fs = _track(_render_stats_card(enemy, accent, fs_lw))
                re_fs = _track(_render_resist_card(enemy, accent, fs_rw))
                g_fs = abs(st_fs.height - re_fs.height)
                if g_fs + 30 < best_score[0]:
                    best_score = (g_fs, 3)
                    chosen_mode = "full_stack"
                    left_w, right_w = fs_lw, fs_rw
                    left_cards = [st_fs]
                    right_cards = [re_fs]
                    bottom_cards = [_track(_render_mechanics_card(enemy, accent, INNER_W))]
                    if has_skills:
                        bottom_cards.append(_track(_render_skills_card(skills, accent, INNER_W, two_col=True)))

        # 微差底边齐平（Bento 对齐：把 <= 68px/卡 的差值均匀吸收到较短栏内）
        cur_lh = _col_height(left_cards)
        cur_rh = _col_height(right_cards)
        delta = cur_rh - cur_lh
        if delta > 0:
            inc = min(delta, 68 * len(left_cards))
            if chosen_mode in ("std", "skills_bottom"):
                i_st = inc // 2
                i_re = inc - i_st
                left_cards = [
                    _track(_render_stats_card(enemy, accent, left_w, extra_h=i_st)),
                    _track(_render_resist_card(enemy, accent, left_w, extra_h=i_re)),
                ]
            else:
                left_cards = [_track(_render_stats_card(enemy, accent, left_w, extra_h=inc))]
        elif delta < 0:
            inc = min(-delta, 68 * len(right_cards))
            if chosen_mode == "move_resist":
                i_me = inc // 3
                i_re = inc - i_me
                right_cards = [
                    _track(_render_mechanics_card(enemy, accent, right_w, extra_h=i_me)),
                    _track(_render_resist_card(enemy, accent, right_w, extra_h=i_re)),
                ]
            elif chosen_mode == "full_stack":
                right_cards = [_track(_render_resist_card(enemy, accent, right_w, extra_h=inc))]
            elif chosen_mode == "std" and has_skills:
                i_me = inc // 2
                i_sk = inc - i_me
                right_cards = [
                    _track(_render_mechanics_card(enemy, accent, right_w, extra_h=i_me)),
                    _track(_render_skills_card(skills, accent, right_w, extra_h=i_sk)),
                ]
            else:
                right_cards = [_track(_render_mechanics_card(enemy, accent, right_w, extra_h=inc))]

        mid_h = max(_col_height(left_cards), _col_height(right_cards))
        bot_h = _col_height(bottom_cards)

        footer_h = 40
        _max_canvas_h = 12000
        total_h = min(
            _max_canvas_h,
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
        canvas.alpha_composite(hero, (MARGIN, MARGIN))

        mid_y = MARGIN + hero.height + CARD_GAP
        ly = mid_y
        for c in left_cards:
            if ly < content_bottom:
                piece = c.crop((0, 0, c.width, min(c.height, content_bottom - ly)))
                canvas.alpha_composite(piece, (MARGIN, ly))
                piece.close()
            ly += c.height + CARD_GAP

        ry = mid_y
        rx = MARGIN + left_w + COL_GAP
        for c in right_cards:
            if ry < content_bottom:
                piece = c.crop((0, 0, c.width, min(c.height, content_bottom - ry)))
                canvas.alpha_composite(piece, (rx, ry))
                piece.close()
            ry += c.height + CARD_GAP

        by = mid_y + mid_h + CARD_GAP
        for c in bottom_cards:
            if by < content_bottom:
                piece = c.crop((0, 0, c.width, min(c.height, content_bottom - by)))
                canvas.alpha_composite(piece, (MARGIN, by))
                piece.close()
            by += c.height + CARD_GAP

        # 统一页脚条（与干员/掉落/公招/日历卡保持一致的上下边距与圆角底条）
        fy = total_h - MARGIN - footer_h
        d = ImageDraw.Draw(canvas)
        d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=FOOTER_BG + (255,))
        f_foot = T.fonts().regular(12)
        left_note = note or "数据来源：PRTS Wiki · 敌方单位战术档案"
        d.text((MARGIN + 16, fy + footer_h // 2), ellipsize(left_note, f_foot, INNER_W - 180), font=f_foot, fill=T.TEXT_DIM, anchor="lm")
        d.text((WIDTH - MARGIN - 16, fy + footer_h // 2), "arknights-master", font=f_foot, fill=T.TEXT_FAINT, anchor="rm")

        return canvas.convert("RGB")
    finally:
        _close_images(created)


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    out = img
    mw = int(max_width or 0)
    if mw > 0 and out.width > mw:
        ratio = mw / float(out.width)
        out = out.resize((mw, max(1, int(out.height * ratio))), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()
