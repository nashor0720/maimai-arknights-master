"""把公开招募标签渲染成「可能性」卡片（罗德岛战术档案风）。

输入是 ``recruit_scan.read_tags`` 识别出的标签；
输出是一张按「保底星级」排序的组合表，标出必出 4~6★ 的组合与各组合的候选干员。
"""

from __future__ import annotations

import io
import itertools
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .recruit import ROBOT, SENIOR, TOP_SENIOR, Recruit, RecruitOp
from .textutil import ellipsize

_INLINE_WS_RE = re.compile(r"[\r\n\t]+")


def _clean_inline(val: object) -> str:
    return _INLINE_WS_RE.sub(" ", str(val or "")).strip()

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
CARD_PAD = 22
CARD_GAP = 14
RADIUS = 14
_MAX_CANVAS_H = 12000

Color = Tuple[int, int, int]

PAGE_BG: Color = (238, 241, 246)
HERO_BG: Color = (22, 26, 34)
HERO_PANEL: Color = (32, 38, 49)
HERO_BORDER: Color = (58, 66, 82)
HERO_TEXT: Color = (244, 246, 250)
HERO_SUB: Color = (168, 178, 194)

CARD_BG: Color = (255, 255, 255)
CARD_BORDER: Color = (224, 229, 238)
SUB_BG: Color = (246, 248, 252)
HI_ROW_BG: Color = (238, 244, 255)
GOLD_ROW_BG: Color = (254, 248, 236)

CHIP_BG: Color = (40, 46, 58)
CHIP_TX: Color = (240, 243, 249)

RARITY_ACCENT: Dict[int, Color] = {
    6: (245, 152, 48),
    5: (224, 168, 44),
    4: (146, 102, 212),
    3: (64, 134, 212),
    2: (76, 158, 104),
    1: (136, 144, 158),
}


@dataclass
class Combo:
    """一个标签组合的结果。"""

    tags: Tuple[str, ...]
    matches: List[RecruitOp] = field(default_factory=list)

    @property
    def guarantee(self) -> int:
        return min((op.rarity for op in self.matches), default=0)

    @property
    def best(self) -> int:
        return max((op.rarity for op in self.matches), default=0)

    @property
    def is_robot(self) -> bool:
        """是否为「支援机械」1★ 小车锁定组合（需设 3:50:00）。"""
        return self.guarantee == 1 and self.best == 1

    @property
    def must(self) -> bool:
        """保底 ≥4★ 或 1★ 小车锁定均视为高价值特殊组合。"""
        return self.guarantee >= 4 or self.is_robot

    @property
    def has_high(self) -> bool:
        return self.best >= 4


def _combo_tier(c: Combo) -> int:
    """价值排序优先级：6★ > 5★ > 4★ > 1★小车(支援机械) > 3★常规 > 2★新手。"""
    g = c.guarantee
    if g >= 4:
        return g * 10
    if c.is_robot:
        return 35
    if g == 3:
        return 30
    return g * 10


def build_combos(recruit: Recruit, tags: Sequence[str], limit: int = 12) -> List[Combo]:
    """枚举 1~3 个标签的所有组合，按「保底高星 / 锁小车优先、最高星高、候选少」排序。"""
    combos: List[Combo] = []
    uniq = [t for t in dict.fromkeys(tags) if t]
    for size in (3, 2, 1):
        for picked in itertools.combinations(uniq, size):
            matches = recruit.match(list(picked))
            if not matches:
                continue
            matches.sort(key=lambda o: (-o.rarity, o.name))
            combos.append(Combo(tuple(picked), matches))
    combos.sort(key=lambda c: (-_combo_tier(c), -c.best, len(c.matches), -len(c.tags)))
    return select_combos(combos, limit)


def select_combos(combos: Sequence[Combo], limit: int) -> List[Combo]:
    lim = max(0, int(limit))
    selected = list(combos[:lim])
    if lim >= 2 and not any(c.is_robot for c in selected):
        robot = next((c for c in combos[lim:] if c.is_robot), None)
        if robot:
            selected[-1] = robot
    return selected


# --------------------------------------------------------------------- 辅助


def _rarity_color(rarity: int) -> Color:
    return RARITY_ACCENT.get(rarity, T.TEXT)


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    out = img.convert("RGBA")
    out.putalpha(ImageChops.multiply(out.split()[3], _round_mask(out.size, radius)))
    return out


def _chips(
    draw: ImageDraw.ImageDraw,
    tags: Sequence[str],
    font,
    x: int,
    y: int,
    max_w: int,
    *,
    h: int = 34,
    gap: int = 7,
    pad: int = 11,
    dark_surface: bool = False,
) -> int:
    """画一排标签块，返回占用高度。"""
    cx, cy = x, y
    for raw_tag in tags:
        tag = _clean_inline(raw_tag)
        if not tag:
            continue
        disp = ellipsize(tag, font, max(24.0, max_w - pad * 2))
        w = min(float(max_w), font.getlength(disp) + pad * 2)
        if cx + w > x + max_w and cx > x:
            cx = x
            cy += h + gap
        is_gold = tag in (TOP_SENIOR, SENIOR)
        is_robot_tag = tag == ROBOT
        if is_gold:
            bg = (74, 54, 24) if dark_surface else (253, 243, 222)
            fg = (255, 206, 98) if dark_surface else (178, 110, 20)
            outline = (245, 168, 56)
        elif is_robot_tag:
            bg = (24, 62, 68) if dark_surface else (226, 246, 248)
            fg = (116, 234, 244) if dark_surface else (18, 122, 136)
            outline = (56, 178, 192)
        else:
            bg = HERO_PANEL if dark_surface else CHIP_BG
            fg = HERO_TEXT if dark_surface else CHIP_TX
            outline = HERO_BORDER if dark_surface else None
        draw.rounded_rectangle(
            (cx, cy, cx + w, cy + h),
            radius=8,
            fill=bg,
            outline=outline,
            width=1 if outline else 0,
        )
        draw.text((cx + w / 2, cy + h / 2), disp, font=font, fill=fg, anchor="mm")
        cx += w + gap
    return cy + h - y


def _card_header(d: ImageDraw.ImageDraw, x: int, y: int, title: str, accent: Color, sub: str = "") -> int:
    ft = T.fonts().title(20)
    d.rounded_rectangle((x, y + 3, x + 5, y + 22), radius=2, fill=accent)
    d.text((x + 13, y), title, font=ft, fill=T.TITLE, anchor="la")
    if sub:
        fs = T.fonts().regular(12)
        d.text((x + 13 + ft.getlength(title) + 10, y + 7), sub, font=fs, fill=T.TEXT_FAINT, anchor="la")
    return 34


# --------------------------------------------------------------------- 绘制


def _render_hero(tags: Sequence[str], accent: Color) -> Image.Image:
    # 限制顶栏标签渲染上限，防止异常超长标签列表把顶栏撑爆画布
    tags_shown = [_clean_inline(t) for t in tags if _clean_inline(t)][:24]
    probe_img = Image.new("RGB", (8, 8))
    probe = ImageDraw.Draw(probe_img)
    f_chip = T.fonts().bold(16)
    chips_h = _chips(probe, tags_shown, f_chip, 0, 0, INNER_W - 56, h=38, gap=10, pad=16, dark_surface=True) if tags_shown else 38
    probe_img.close()
    h = min(420, 98 + chips_h + 22)

    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)
    d.rectangle((0, 0, INNER_W, 4), fill=accent + (255,))

    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    for offset in range(-h, INNER_W, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 9), width=1)
    dd.text((INNER_W - 24, 16), "RECRUITMENT", font=T.fonts().title(64), fill=(255, 255, 255, 14), anchor="ra")
    hero.alpha_composite(deco, (0, 0))
    deco.close()

    d.text((28, 22), "公开招募 · 标签组合分析", font=T.fonts().title(30), fill=HERO_TEXT, anchor="la")
    d.text((28, 62), "以下为截图识别出的已选标签及全部 ≤3 标签组合可达干员", font=T.fonts().regular(13), fill=HERO_SUB, anchor="la")

    cnt = f"已识别 {len(tags)} 个标签"
    f_badge = T.fonts().medium(12)
    cw = f_badge.getlength(cnt) + 20
    d.rounded_rectangle((INNER_W - 24 - cw, 24, INNER_W - 24, 50), radius=13, fill=HERO_PANEL, outline=HERO_BORDER, width=1)
    d.text((INNER_W - 24 - cw / 2, 37), cnt, font=f_badge, fill=accent, anchor="mm")

    if tags_shown:
        _chips(d, tags_shown, f_chip, 28, 94, INNER_W - 56, h=38, gap=10, pad=16, dark_surface=True)

    out = _roundify(hero, RADIUS)
    hero.close()
    return out


def render_recruit(tags: Sequence[str], combos: Sequence[Combo],
                   assets=None, note: str = "", total_combos: int = 0) -> Image.Image:
    """画出公开招募可能性卡片（统一罗德岛战术档案风）。"""
    lib = T.fonts()
    f_chip_s = lib.get(15, 600)
    f_body = lib.get(15, 400)
    f_name = lib.get(15, 500)
    f_big = lib.get(36, 700)
    f_note = lib.get(13, 400)
    f_badge = lib.get(12, 700)

    top = combos[0] if combos else None
    best_g = max((c.guarantee for c in combos), default=3)
    accent = _rarity_color(best_g)
    hero = _render_hero(tags, accent)

    inner_w = INNER_W - CARD_PAD * 2
    chip_col_w = 290
    gauge_w = 104
    ops_col_w = inner_w - chip_col_w - gauge_w

    probe_img = Image.new("RGB", (8, 8))
    probe = ImageDraw.Draw(probe_img)

    def ops_layout(matches: Sequence[RecruitOp]) -> List[List[RecruitOp]]:
        rows: List[List[RecruitOp]] = []
        cur: List[RecruitOp] = []
        used = 0.0
        for op in matches:
            op_name = _clean_inline(op.name)
            w = 34 + 6 + f_name.getlength(op_name) + 16
            if cur and used + w > ops_col_w:
                rows.append(cur)
                cur, used = [], 0.0
            cur.append(op)
            used += w
        if cur:
            rows.append(cur)
        return rows

    CHIP_H, CHIP_GAP, CHIP_PAD = 30, 6, 10

    def row_height(combo: Combo) -> int:
        chip_h = _chips(probe, combo.tags, f_chip_s, 0, 0, chip_col_w - 14,
                        h=CHIP_H, gap=CHIP_GAP, pad=CHIP_PAD)
        ops_h = max(1, len(ops_layout(combo.matches))) * 42
        return max(chip_h, ops_h, 42) + 14

    # 先计算结论卡文字是否需折行，动态确定结论卡高度防超宽溢出
    verdict_max_w = INNER_W - CARD_PAD * 2 - 12
    verdict_lines: List[str] = []
    if top is not None:
        must_high = [c for c in combos if c.guarantee >= 4]
        must_robot = [c for c in combos if c.is_robot]
        if must_high:
            best_g = max(c.guarantee for c in must_high)
            label = f"必出 {best_g}★"
            stars_disp = "★" * best_g
            dur = "建议时长 9:00:00"
            line1 = "保留标签时：" + "  、  ".join(["+".join(c.tags) for c in must_high if c.guarantee == best_g][:3])
            if must_robot:
                line1 += f"（另有小车 3:50：{'+'.join(must_robot[0].tags)}）"
        elif must_robot:
            label = "可锁 1★ 小车"
            stars_disp = "★"
            dur = "建议时长 3:50:00"
            line1 = "支援机械组合：" + "  、  ".join("+".join(c.tags) for c in must_robot[:3]) + "（切勿拉满 9 小时）"
        else:
            best_g = max((c.guarantee for c in combos), default=3)
            label = f"保底 {best_g}★"
            stars_disp = "★" * best_g
            dur = "建议时长 7:30:00" if best_g == 2 else "建议时长 9:00:00"
            line1 = "暂无必出 4★+ 组合，以下组合仍有高星候选"
        from .textutil import ellipsize as _ell, wrap_plain as _wrap_p

        wrapped = _wrap_p(line1, f_body, verdict_max_w)
        if len(wrapped) > 2:
            verdict_lines = [wrapped[0], _ell(wrapped[1] + "…", f_body, verdict_max_w)]
        else:
            verdict_lines = wrapped or [line1]
    verdict_h = 112 + max(0, len(verdict_lines) - 1) * 22
    table_head = 40
    footer_h = 40
    max_rows_budget = max(
        120,
        _MAX_CANVAS_H - (MARGIN * 2 + hero.height + verdict_h + footer_h + CARD_GAP * 3 + CARD_PAD * 2 + 34 + table_head),
    )
    combos_vis: List[Tuple[Combo, int, int]] = []  # (combo, rh, max_op_lines)
    rows_h = 0
    for c in combos:
        rh_c = row_height(c)
        if combos_vis and rows_h + rh_c > max_rows_budget:
            break
        if rh_c > max_rows_budget:
            # 单个组合候选极多时裁剪可见干员行数，防止溢出覆盖页脚或把页脚挤出画布
            max_lines_fit = max(1, (max_rows_budget - 14) // 42)
            rh_c = min(rh_c, max_rows_budget)
            combos_vis.append((c, rh_c, max_lines_fit))
            rows_h += rh_c
            break
        combos_vis.append((c, rh_c, 0))
        rows_h += rh_c
    probe_img.close()
    rows_h = rows_h if combos_vis else 48
    table_card_h = CARD_PAD + 34 + table_head + rows_h + CARD_PAD
    total = min(_MAX_CANVAS_H, MARGIN + hero.height + CARD_GAP + verdict_h + CARD_GAP + table_card_h + CARD_GAP + footer_h + MARGIN)
    table_card_h = min(table_card_h, max(120, total - MARGIN * 2 - hero.height - verdict_h - footer_h - CARD_GAP * 3))

    canvas = Image.new("RGBA", (WIDTH, total), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)
    y = MARGIN

    # ---- Hero 顶栏
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    # ---- 结论卡
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + verdict_h), radius=RADIUS,
                        fill=CARD_BG, outline=CARD_BORDER, width=1)
    d.rounded_rectangle((MARGIN, y + 18, MARGIN + 5, y + verdict_h - 18), radius=2, fill=accent)
    if top is None:
        d.text((MARGIN + CARD_PAD + 6, y + 26), "没有可用组合", font=f_big, fill=T.TEXT_DIM, anchor="la")
        d.text((MARGIN + CARD_PAD + 6, y + 74), "所选标签在公招池里匹配不到任何干员。", font=f_body, fill=T.TEXT_FAINT, anchor="la")
    else:
        d.text((MARGIN + CARD_PAD + 6, y + 16), label, font=f_big, fill=accent, anchor="la")
        lw = f_big.getlength(label)
        d.text((MARGIN + CARD_PAD + 6 + lw + 14, y + 28), stars_disp, font=lib.get(22, 700), fill=accent, anchor="la")

        dw = lib.get(18, 700).getlength(dur) + 26
        d.rounded_rectangle(
            (WIDTH - MARGIN - CARD_PAD - dw, y + 18, WIDTH - MARGIN - CARD_PAD, y + 54),
            radius=10,
            fill=HI_ROW_BG,
            outline=(180, 206, 246),
            width=1,
        )
        d.text((WIDTH - MARGIN - CARD_PAD - dw / 2, y + 36), dur, font=lib.get(18, 700), fill=T.BLUE, anchor="mm")

        vy = y + 64
        for vl in verdict_lines:
            d.text((MARGIN + CARD_PAD + 6, vy), vl, font=f_body, fill=T.TEXT, anchor="la")
            vy += 22
        d.text((MARGIN + CARD_PAD + 6, vy + 2), "提示：常规高星拉满 9:00:00；支援机械锁小车设 3:50:00；无高级资深最高可出 5★",
               font=lib.get(12, 400), fill=T.TEXT_FAINT, anchor="la")
    y += verdict_h + CARD_GAP

    # ---- 组合明细卡
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + table_card_h), radius=RADIUS,
                        fill=CARD_BG, outline=CARD_BORDER, width=1)
    ty = y + CARD_PAD
    ty += _card_header(d, MARGIN + CARD_PAD, ty, f"标签组合 · {len(combos_vis)}/{total_combos or len(combos)} 组", accent, "按保底星级与最高可出星级排序")

    hx = MARGIN + CARD_PAD
    d.rounded_rectangle((hx - 6, ty, WIDTH - MARGIN - CARD_PAD + 6, ty + 30), radius=8, fill=SUB_BG)
    d.text((hx, ty + 15), "标签组合", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((hx + chip_col_w, ty + 15), "保底", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((hx + chip_col_w + gauge_w, ty + 15), "可达干员", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    ty += table_head

    av_memo: Dict[str, Optional[Image.Image]] = {}
    table_bottom_limit = y + table_card_h - CARD_PAD
    for idx, (combo, rh, max_op_lines) in enumerate(combos_vis):
        if ty >= table_bottom_limit:
            break
        rh_draw = min(rh, max(42, table_bottom_limit - ty))
        if combo.must:
            row_bg = GOLD_ROW_BG if combo.guarantee >= 5 else HI_ROW_BG
            d.rounded_rectangle((hx - 6, ty - 2, WIDTH - MARGIN - CARD_PAD + 6, ty + rh_draw - 6), radius=10, fill=row_bg)

        _chips(d, combo.tags, f_chip_s, hx, ty + 6, chip_col_w - 14,
               h=CHIP_H, gap=CHIP_GAP, pad=CHIP_PAD)

        gc = _rarity_color(combo.guarantee)
        gx = hx + chip_col_w
        d.text((gx, ty + 20), f"{combo.guarantee}★", font=lib.get(20, 700), fill=gc, anchor="lm")
        if combo.is_robot:
            badge = "3:50"
            bw = f_badge.getlength(badge) + 12
            d.rounded_rectangle((gx + 38, ty + 10, gx + 38 + bw, ty + 30), radius=6, fill=(24, 136, 152))
            d.text((gx + 38 + bw / 2, ty + 20), badge, font=f_badge, fill=(255, 255, 255), anchor="mm")
        elif combo.guarantee >= 4 or combo.has_high:
            badge = "必出" if combo.guarantee >= 4 else f"有{combo.best}★"
            bw = f_badge.getlength(badge) + 12
            if combo.guarantee >= 4:
                fill = gc
                tx = (255, 255, 255)
            else:
                fill = (232, 238, 252)
                tx = _rarity_color(combo.best)
            d.rounded_rectangle((gx + 38, ty + 10, gx + 38 + bw, ty + 30), radius=6, fill=fill)
            d.text((gx + 38 + bw / 2, ty + 20), badge, font=f_badge, fill=tx, anchor="mm")

        ox = hx + chip_col_w + gauge_w
        op_y = ty + 3
        op_rows = ops_layout(combo.matches)
        if max_op_lines > 0:
            op_rows = op_rows[:max_op_lines]
        for line in op_rows:
            if op_y + 34 > table_bottom_limit:
                break
            cx = ox
            for op in line:
                col = _rarity_color(op.rarity)
                op_name = _clean_inline(op.name)
                if op_name not in av_memo:
                    av = None
                    if assets is not None and hasattr(assets, "avatar"):
                        try:
                            av = assets.avatar(op_name)
                        except Exception:
                            av = None
                    if av is not None:
                        try:
                            av_rgba = av.convert("RGBA")
                            try:
                                av_res = av_rgba.resize((34, 34), Image.LANCZOS)
                            finally:
                                av_rgba.close()
                            try:
                                av_memo[op_name] = _roundify(av_res, 8)
                            finally:
                                av_res.close()
                        except Exception:
                            av_memo[op_name] = None
                    else:
                        av_memo[op_name] = None
                thumb = av_memo[op_name]
                if thumb is not None:
                    canvas.alpha_composite(thumb, (int(cx), int(op_y)))
                    d.rounded_rectangle((cx, op_y, cx + 33, op_y + 33), radius=8, outline=col, width=1)
                else:
                    d.rounded_rectangle((cx, op_y, cx + 34, op_y + 34), radius=8, fill=col)
                d.text((cx + 40, op_y + 17), op_name, font=f_name, fill=col, anchor="lm")
                cx += 34 + 6 + f_name.getlength(op_name) + 16
            op_y += 42

        ty += rh_draw
        if idx < len(combos_vis) - 1 and ty < table_bottom_limit:
            d.line((hx, ty - 4, WIDTH - MARGIN - CARD_PAD, ty - 4), fill=T.DIVIDER, width=1)

    for th in av_memo.values():
        if th is not None:
            try:
                th.close()
            except Exception:
                pass

    # ---- 统一页脚条（固定锚定画布底部，绝不越界）
    fy = total - MARGIN - footer_h
    d.rounded_rectangle((MARGIN, fy, WIDTH - MARGIN, fy + footer_h), radius=10, fill=(228, 232, 240))
    ff = lib.get(12, 400)
    left_txt = _clean_inline(note) or "识别自聊天中的公开招募截图  ·  数据来源：PRTS 明日方舟 Wiki（prts.wiki）"
    d.text((MARGIN + 16, fy + footer_h / 2), ellipsize(left_txt, ff, INNER_W - 32), font=ff, fill=T.TEXT_DIM, anchor="lm")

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
