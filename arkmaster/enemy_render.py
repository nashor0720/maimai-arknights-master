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

    # 右侧可选剧情立绘渐隐融合
    if portrait is not None:
        art_w = 430
        src = _crop_alpha(portrait)
        scale = max(art_w / max(1, src.width), (h * 1.12) / max(1, src.height))
        nw, nh = max(1, int(src.width * scale)), max(1, int(src.height * scale))
        resized = src.resize((nw, nh), Image.LANCZOS)
        crop_x = max(0, (nw - art_w) // 2)
        crop_y = 0
        cropped = resized.crop((crop_x, crop_y, crop_x + art_w, crop_y + h))
        # 左侧与底部柔和渐隐
        fade = Image.new("L", (art_w, h), 255)
        fd = ImageDraw.Draw(fade)
        fade_left = 150
        for px in range(fade_left):
            a = int(255 * (px / fade_left) ** 1.35)
            fd.line((px, 0, px, h), fill=a)
        alpha = ImageChops.multiply(cropped.split()[3], fade)
        cropped.putalpha(alpha)
        hero.alpha_composite(cropped, (INNER_W - art_w, 0))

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
    while name_size > 20 and f_name.getlength(enemy.name) > name_max_w:
        name_size -= 2
        f_name = T.fonts().title(name_size)
    d.text((tx, ty + 34), ellipsize(enemy.name, f_name, name_max_w), font=f_name, fill=HERO_TEXT + (255,), anchor="la")

    # 种族 / 伤害类型 / 攻击方式 / 行动方式 胶囊
    pills = [p for p in (enemy.race, enemy.damage_type, enemy.attack_type, enemy.motion) if p]
    px_cur = float(tx)
    py_cur = ty + 34 + name_size + 12
    for p in pills:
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


def _render_stats_card(enemy: Enemy, accent: Color) -> Image.Image:
    w = LEFT_W
    pad = CARD_PAD
    inner = w - pad * 2
    lv0 = enemy.levels[0] if enemy.levels else EnemyLevel(index=0)
    stat_levels = _distinct_stat_levels(enemy.levels)
    multi = len(stat_levels) > 1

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

    # 计算总高度
    header_h = 36
    if multi:
        row_h = 30
        core_h = 28 + len(stat_levels) * row_h + 10
    else:
        core_h = 2 * 58 + 10 + 8

    param_rows = (len(params) + 1) // 2
    params_h = (12 + param_rows * 34) if params else 0
    total_h = pad + header_h + core_h + params_h + pad

    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    sub = f"Lv.0 ~ Lv.{enemy.levels[-1].index}" if len(enemy.levels) > 1 else "Lv.0"
    y += _card_header(d, pad, y, "基础属性", accent, sub=sub)

    f_lbl = T.fonts().regular(12)
    f_val = T.fonts().bold(20)
    f_th = T.fonts().bold(12)
    f_td = T.fonts().bold(14)

    if multi:
        # 多级别四维表
        cols = [
            ("级别", 52),
            ("生命", 98),
            ("攻击", 84),
            ("防御", 76),
            ("法抗", inner - 52 - 98 - 84 - 76),
        ]
        d.rounded_rectangle((pad, y, pad + inner, y + 26), radius=6, fill=SUB_BG)
        cx = pad
        for title, cw in cols:
            d.text((cx + cw / 2, y + 13), title, font=f_th, fill=T.TEXT_DIM, anchor="mm")
            cx += cw
        y += 28
        for idx, lv in enumerate(stat_levels):
            bg = HI_ROW_BG if idx == 0 else (SUB_BG if idx % 2 == 0 else CARD_BG)
            d.rounded_rectangle((pad, y, pad + inner, y + 28), radius=6, fill=bg)
            vals = [f"Lv.{lv.index}", lv.hp or "-", lv.atk or "-", lv.defense or "-", lv.res or "-"]
            cx = pad
            for ci, ((_t, cw), v) in enumerate(zip(cols, vals)):
                fg = accent if ci == 0 else T.TITLE
                d.text((cx + cw / 2, y + 14), v, font=f_td, fill=fg, anchor="mm")
                cx += cw
            y += 30
        y += 8
    else:
        # 单级别 2x2 大数值格
        tiles = [
            ("最大生命值", lv0.hp or "-"),
            ("攻击力", lv0.atk or "-"),
            ("防御力", lv0.defense or "-"),
            ("法术抗性", lv0.res or "-"),
        ]
        gap = 10
        tw = (inner - gap) // 2
        th = 58
        for i, (lbl, val) in enumerate(tiles):
            col = i % 2
            row = i // 2
            tx = pad + col * (tw + gap)
            ty = y + row * (th + gap)
            d.rounded_rectangle((tx, ty, tx + tw, ty + th), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
            d.text((tx + 12, ty + 10), lbl, font=f_lbl, fill=T.TEXT_DIM, anchor="la")
            d.text((tx + 12, ty + 28), val, font=f_val, fill=T.TITLE, anchor="la")
        y += 2 * th + gap + 8

    # 次级战术参数 2 列
    if params:
        d.line((pad, y, pad + inner, y), fill=CARD_BORDER, width=1)
        y += 12
        gap = 10
        pw = (inner - gap) // 2
        f_pk = T.fonts().regular(13)
        f_pv = T.fonts().bold(13)
        for i, (k, v) in enumerate(params):
            col = i % 2
            row = i // 2
            px = pad + col * (pw + gap)
            py = y + row * 34
            d.rounded_rectangle((px, py, px + pw, py + 28), radius=7, fill=SUB_BG)
            d.text((px + 10, py + 14), k, font=f_pk, fill=T.TEXT_DIM, anchor="lm")
            d.text((px + pw - 10, py + 14), ellipsize(v, f_pv, pw - 74), font=f_pv, fill=T.TITLE, anchor="rm")

    return card


# ------------------------------------------------------------------ 3. 左栏：异常状态抗性卡


def _layout_pills(items: Sequence[str], font, max_w: int, px: int = 10, gap_x: int = 8) -> List[List[Tuple[str, float]]]:
    rows: List[List[Tuple[str, float]]] = []
    cur: List[Tuple[str, float]] = []
    cur_w = 0.0
    for item in items:
        pw = font.getlength(item) + px * 2
        if cur and cur_w + gap_x + pw > max_w:
            rows.append(cur)
            cur = [(item, pw)]
            cur_w = pw
        else:
            cur_w = (cur_w + gap_x + pw) if cur else pw
            cur.append((item, pw))
    if cur:
        rows.append(cur)
    return rows


def _render_resist_card(enemy: Enemy, accent: Color) -> Image.Image:
    w = LEFT_W
    pad = CARD_PAD
    inner = w - pad * 2
    lv0 = enemy.levels[0] if enemy.levels else EnemyLevel(index=0)
    imm = lv0.immunities
    vul = lv0.vulnerabilities

    f_sub = T.fonts().bold(13)
    f_pill = T.fonts().regular(13)

    imm_rows = _layout_pills(imm, f_pill, inner, px=10, gap_x=7) if imm else []
    vul_rows = _layout_pills(vul, f_pill, inner, px=10, gap_x=7) if vul else []

    body_h = 0
    if imm_rows:
        body_h += 22 + len(imm_rows) * 30 + 8
    if vul_rows:
        body_h += 22 + len(vul_rows) * 30
    if not imm_rows and not vul_rows:
        body_h = 26

    total_h = pad + 36 + body_h + pad
    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    y += _card_header(d, pad, y, "异常状态抗性", accent, sub="RESISTANCE")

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
            y += 30
        y += 8

    if vul_rows:
        d.text((pad, y), f"可生效（{len(vul)}项）", font=f_sub, fill=VULN_FG, anchor="la")
        y += 22
        for row in vul_rows:
            cx = float(pad)
            for label, _pw in row:
                cx += _draw_pill(d, cx, y, label, VULN_BG, VULN_FG, f_pill, px=10, h=24, outline=VULN_BORDER) + 7
            y += 30

    return card


# ------------------------------------------------------------------ 4. 右栏：核心机制与特性卡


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


def _render_mechanics_card(enemy: Enemy, accent: Color) -> Image.Image:
    w = RIGHT_W
    pad = CARD_PAD
    inner = w - pad * 2
    lv0 = enemy.levels[0] if enemy.levels else EnemyLevel(index=0)

    mech_text = (lv0.talent or "").strip() or (enemy.ability or "").strip()
    blocks = _split_mechanic_blocks(mech_text)

    f_hdr = T.fonts().bold(15)
    f_body = T.fonts().regular(14)
    line_h = 22

    # 预排版
    rendered: List[Tuple[bool, object]] = []
    body_h = 0
    if not blocks:
        body_h = 26
    else:
        for idx, (is_hdr, txt) in enumerate(blocks):
            if is_hdr:
                if idx > 0:
                    body_h += 8
                rendered.append((True, txt))
                body_h += 26
            else:
                runs = highlight_numbers(txt, T.TEXT, T.BLUE)
                lines = wrap_runs(runs, f_body, inner - 14)
                rendered.append((False, lines))
                body_h += len(lines) * line_h + 6

    total_h = pad + 36 + body_h + pad
    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    y += _card_header(d, pad, y, "核心机制与特性", accent, sub="MECHANICS")

    if not rendered:
        d.text((pad, y + 2), "该敌人无特殊机制描述（按基础属性接敌即可）。", font=f_body, fill=T.TEXT_DIM, anchor="la")
        return card

    for idx, (is_hdr, payload) in enumerate(rendered):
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


# ------------------------------------------------------------------ 5. 右栏：敌方技能卡


def _render_skills_card(skills: Sequence[EnemySkill], accent: Color) -> Image.Image:
    w = RIGHT_W
    pad = CARD_PAD
    inner = w - pad * 2

    f_name = T.fonts().bold(16)
    f_sp = T.fonts().bold(12)
    f_desc = T.fonts().regular(14)
    line_h = 22

    prepared = []
    body_h = 0
    for sk in skills:
        sp_parts = []
        if sk.sp_init:
            sp_parts.append(f"初始 {sk.sp_init}")
        if sk.sp_cost:
            sp_parts.append(f"消耗 {sk.sp_cost}")
        sp_label = " / ".join(sp_parts)
        desc_text = clean_desc(sk.desc)
        runs = highlight_numbers(desc_text, T.TEXT, T.BLUE) if desc_text else []
        lines = wrap_runs(runs, f_desc, inner - 30) if runs else []
        box_h = 12 + 24 + (len(lines) * line_h + 6 if lines else 0) + 10
        prepared.append((sk.name, sp_label, lines, box_h))
        body_h += box_h + 10
    if prepared:
        body_h -= 10

    total_h = pad + 36 + body_h + pad
    card = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, w - 1, total_h - 1), radius=CARD_RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

    y = pad
    y += _card_header(d, pad, y, "敌方技能", accent, sub=f"SKILLS · {len(skills)}")

    for sname, sp_label, lines, box_h in prepared:
        d.rounded_rectangle((pad, y, pad + inner, y + box_h), radius=10, fill=SUB_BG, outline=CARD_BORDER, width=1)
        d.rounded_rectangle((pad, y + 10, pad + 4, y + box_h - 10), radius=2, fill=accent)
        sp_w = (f_sp.getlength(sp_label) + 22) if sp_label else 0
        title_max_w = inner - 26 - sp_w
        d.text((pad + 14, y + 12), ellipsize(sname, f_name, title_max_w), font=f_name, fill=T.TITLE, anchor="la")
        if sp_label:
            _draw_pill_right(d, pad + inner - 12, y + 10, sp_label, HI_ROW_BG, T.BLUE, f_sp, px=9, h=22)
        if lines:
            draw_lines(d, pad + 14, y + 40, lines, f_desc, line_height=line_h)
        y += box_h + 10

    return card


# ------------------------------------------------------------------ 6. 总装配


def render_enemy(enemy: Enemy, assets=None, note: str = "") -> Image.Image:
    """渲染完整的敌人战术档案卡。"""
    accent = _accent_for(enemy)
    hero = _render_hero(enemy, assets)

    left_cards: List[Image.Image] = [
        _render_stats_card(enemy, accent),
        _render_resist_card(enemy, accent),
    ]
    right_cards: List[Image.Image] = [
        _render_mechanics_card(enemy, accent),
    ]
    lv0 = enemy.levels[0] if enemy.levels else None
    if lv0 and lv0.skills:
        right_cards.append(_render_skills_card(lv0.skills, accent))

    left_h = sum(c.height for c in left_cards) + CARD_GAP * (len(left_cards) - 1)
    right_h = sum(c.height for c in right_cards) + CARD_GAP * (len(right_cards) - 1)
    mid_h = max(left_h, right_h)

    footer_h = 38
    total_h = MARGIN + hero.height + CARD_GAP + mid_h + CARD_GAP + footer_h

    canvas = Image.new("RGBA", (WIDTH, total_h), PAGE_BG + (255,))
    canvas.alpha_composite(hero, (MARGIN, MARGIN))

    mid_y = MARGIN + hero.height + CARD_GAP
    ly = mid_y
    for c in left_cards:
        canvas.alpha_composite(c, (MARGIN, ly))
        ly += c.height + CARD_GAP

    ry = mid_y
    rx = MARGIN + LEFT_W + COL_GAP
    for c in right_cards:
        canvas.alpha_composite(c, (rx, ry))
        ry += c.height + CARD_GAP

    # 统一页脚
    fy = total_h - footer_h
    d = ImageDraw.Draw(canvas)
    d.rectangle((0, fy, WIDTH, total_h), fill=FOOTER_BG + (255,))
    f_foot = T.fonts().regular(12)
    left_note = note or "数据来源：PRTS Wiki · 敌方单位战术档案"
    d.text((MARGIN, fy + footer_h // 2), left_note, font=f_foot, fill=T.TEXT_DIM, anchor="lm")
    d.text((WIDTH - MARGIN, fy + footer_h // 2), "arknights-master", font=f_foot, fill=T.TEXT_FAINT, anchor="rm")

    return canvas.convert("RGB")


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    out = img
    if max_width and out.width > int(max_width):
        ratio = int(max_width) / float(out.width)
        out = out.resize((int(max_width), max(1, int(out.height * ratio))), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
