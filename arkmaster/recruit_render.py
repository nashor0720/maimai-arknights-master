"""把公开招募标签渲染成「可能性」卡片（参考 PRTS 公招计算页的呈现方式）。

输入是 ``recruit_scan.read_tags`` 识别出的标签；
输出是一张按「保底星级」排序的组合表，标出必出 4★ 的组合与各组合的候选干员。
"""

from __future__ import annotations

import io
import itertools
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

from . import theme as T
from .recruit import Recruit, RecruitOp

WIDTH = 1080
MARGIN = 22
PAD = 26
RADIUS = 14
CHIP_BG = (44, 44, 50)
CHIP_TX = (238, 238, 244)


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
    def must(self) -> bool:
        """所有结果同稀有度且 ≥4★ 才算「必出」。"""
        return self.guarantee >= 4 and self.guarantee == self.best

    @property
    def has_high(self) -> bool:
        return self.best >= 4


def build_combos(recruit: Recruit, tags: Sequence[str], limit: int = 12) -> List[Combo]:
    """枚举 1~3 个标签的所有组合，按「保底高、候选少」排序。"""
    combos: List[Combo] = []
    uniq = [t for t in dict.fromkeys(tags) if t]
    for size in (3, 2, 1):
        for picked in itertools.combinations(uniq, size):
            matches = recruit.match(list(picked))
            if not matches:
                continue
            matches.sort(key=lambda o: (-o.rarity, o.name))
            combos.append(Combo(tuple(picked), matches))
    combos.sort(key=lambda c: (-c.guarantee, -int(c.has_high), len(c.matches), -len(c.tags)))
    return combos[:limit]


# --------------------------------------------------------------------- 绘制
def _rarity_color(rarity: int) -> Tuple[int, int, int]:
    return T.RARITY_COLORS.get(rarity, T.TEXT)


def _chips(draw: ImageDraw.ImageDraw, tags: Sequence[str], font, x: int, y: int,
           max_w: int, h: int = 42, gap: int = 8, pad: int = 14) -> int:
    """画一排标签块，返回占用高度。"""
    cx, cy = x, y
    for tag in tags:
        w = draw.textlength(tag, font=font) + pad * 2
        if cx + w > x + max_w:
            cx = x
            cy += h + gap
        draw.rounded_rectangle((cx, cy, cx + w, cy + h), radius=8, fill=CHIP_BG)
        tw = draw.textlength(tag, font=font)
        draw.text((cx + (w - tw) / 2, cy + h / 2), tag, font=font, fill=CHIP_TX, anchor="lm")
        cx += w + gap
    return cy + h - y


def _stars(n: int) -> str:
    return "★" * n


def render_recruit(tags: Sequence[str], combos: Sequence[Combo],
                   assets=None, note: str = "") -> Image.Image:
    """画出公开招募可能性卡片。"""
    lib = T.fonts()
    f_title = lib.get(30, 700)
    f_sub = lib.get(17, 400)
    f_chip = lib.get(22, 600)
    f_chip_s = lib.get(18, 600)
    f_head = lib.get(19, 700)
    f_body = lib.get(18, 400)
    f_name = lib.get(17, 500)
    f_big = lib.get(46, 700)
    f_note = lib.get(15, 400)

    inner_w = WIDTH - MARGIN * 2 - PAD * 2
    gauge_w = 92
    chip_col_w = 296
    ops_col_w = inner_w - chip_col_w - gauge_w

    # ---- 先量高度（用一张临时画布）
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))

    def ops_layout(matches: Sequence[RecruitOp]) -> List[List[RecruitOp]]:
        rows: List[List[RecruitOp]] = []
        cur: List[RecruitOp] = []
        used = 0.0
        for op in matches:
            w = 34 + 6 + probe.textlength(op.name, font=f_name) + 18
            if cur and used + w > ops_col_w:
                rows.append(cur)
                cur, used = [], 0.0
            cur.append(op)
            used += w
        if cur:
            rows.append(cur)
        return rows

    # 标签块的实际绘制参数：测量与绘制必须用同一组，否则高度算不准
    CHIP_H, CHIP_GAP, CHIP_PAD = 34, 6, 10

    def row_height(combo: Combo) -> int:
        chip_h = _chips(probe, combo.tags, f_chip_s, 0, 0, chip_col_w,
                        h=CHIP_H, gap=CHIP_GAP, pad=CHIP_PAD)
        ops = ops_layout(combo.matches)
        ops_h = max(1, len(ops)) * 44
        return max(chip_h, ops_h, 44) + 10

    table_head = 52
    rows_h = sum(row_height(c) for c in combos)
    chips_h = _chips(probe, tags, f_chip, 0, 0, inner_w)

    head_h = 104
    verdict_h = 128
    total = (MARGIN + head_h + 18 + chips_h + 18 + 26 + verdict_h + 18 + 26
             + table_head + rows_h + 20 + 54 + 16 + MARGIN)

    img = Image.new("RGB", (WIDTH, total), T.PAGE_BG)
    d = ImageDraw.Draw(img)

    y = MARGIN

    # ---- 顶部横幅
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + head_h), radius=RADIUS, fill=T.BANNER_BG)
    d.text((MARGIN + PAD, y + 24), "公开招募 · 可能性分析", font=f_title, fill=T.BANNER_TX)
    d.text((MARGIN + PAD, y + 66), "识别到的标签与全部 ≤3 标签组合可达干员", font=f_sub, fill=(176, 176, 190))
    cnt = f"{len(tags)} 个标签"
    cw = d.textlength(cnt, font=f_sub)
    d.text((WIDTH - MARGIN - PAD - cw, y + 28), cnt, font=f_sub, fill=T.ACCENT)
    y += head_h + 18

    # ---- 标签 chips
    d.rounded_rectangle((MARGIN, y - 14, WIDTH - MARGIN, y + chips_h + 14), radius=RADIUS,
                        fill=T.CARD_BG, outline=T.CARD_BORDER)
    _chips(d, tags, f_chip, MARGIN + PAD, y, inner_w, h=52, gap=10, pad=18)
    y += chips_h + 32

    # ---- 结论
    top = combos[0] if combos else None
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + verdict_h), radius=RADIUS,
                        fill=T.CARD_BG, outline=T.CARD_BORDER)
    if top is None:
        d.text((MARGIN + PAD, y + 34), "没有可用结果", font=f_big, fill=T.TEXT_DIM)
        d.text((MARGIN + PAD, y + 88), "所选标签在公招池里匹配不到任何干员。", font=f_body, fill=T.TEXT_DIM)
    else:
        must = [c for c in combos if c.must]
        best = max(c.guarantee for c in combos)
        label = f"必出 {best}★" if must else f"保底 {best}★"
        color = _rarity_color(best)
        d.text((MARGIN + PAD, y + 28), label, font=f_big, fill=color)
        lw = d.textlength(label, font=f_big)
        d.text((MARGIN + PAD + lw + 16, y + 46), _stars(best), font=lib.get(28, 700), fill=color)
        line1 = ("存在必出组合：" + "、".join("+".join(c.tags) for c in must[:3])) if must \
            else "没有必出 4★ 及以上的组合，下列组合仍有 4★ 候选"
        d.text((MARGIN + PAD, y + 84), line1, font=f_body, fill=T.TEXT_DIM)
        hi = [c for c in combos if c.has_high]
        line2 = ("建议时长 9:00:00" if must or hi else "建议时长 7:40:00") + \
            "　·　标签之间是「且」的关系，选得越多越难出货"
        d.text((MARGIN + PAD, y + 108), line2, font=f_note, fill=T.TEXT_FAINT)
    y += verdict_h + 18

    # ---- 组合表
    d.text((MARGIN + 2, y), "标签组合", font=f_head, fill=T.TEXT_STRONG)
    hint = "按保底星级排序"
    hw = d.textlength(hint, font=f_note)
    d.text((WIDTH - MARGIN - hw - 2, y + 4), hint, font=f_note, fill=T.TEXT_FAINT)
    y += 26

    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + table_head + rows_h + 10),
                        radius=RADIUS, fill=T.CARD_BG, outline=T.CARD_BORDER)
    table_bottom = y + table_head + rows_h + 10
    y += 10
    hx = MARGIN + PAD
    d.text((hx, y + 14), "组合", font=f_note, fill=T.TEXT_FAINT)
    d.text((hx + chip_col_w, y + 14), "保底", font=f_note, fill=T.TEXT_FAINT)
    d.text((hx + chip_col_w + gauge_w, y + 14), "可达干员", font=f_note, fill=T.TEXT_FAINT)
    y += table_head
    d.line((hx, y - 12, WIDTH - MARGIN - PAD, y - 12), fill=T.DIVIDER)

    for combo in combos:
        row_top = y
        # 组合标签
        chip_h = _chips(d, combo.tags, f_chip_s, hx, y + 4, chip_col_w,
                        h=CHIP_H, gap=CHIP_GAP, pad=CHIP_PAD)
        # 保底
        gc = _rarity_color(combo.guarantee)
        gx = hx + chip_col_w
        d.text((gx, y + 2), f"{combo.guarantee}★", font=lib.get(22, 700), fill=gc)
        if combo.must or combo.has_high:
            badge = "必出" if combo.must else "有4★"
            bw = d.textlength(badge, font=lib.get(13, 700)) + 12
            fill = T.ACCENT if combo.must else (232, 231, 255)
            tx = (255, 255, 255) if combo.must else T.ACCENT
            d.rounded_rectangle((gx + 40, y + 6, gx + 40 + bw, y + 26), radius=6, fill=fill)
            d.text((gx + 46, y + 9), badge, font=lib.get(13, 700), fill=tx)
        # 干员（用独立光标绘制，最后按本行实际占用高度对齐主 y）
        ox = hx + chip_col_w + gauge_w
        op_y = y
        ops_lines = ops_layout(combo.matches)
        for line in ops_lines:
            cx = ox
            for op in line:
                col = _rarity_color(op.rarity)
                av = assets.avatar(op.name) if assets is not None else None
                if av is not None:
                    thumb = av.convert("RGB").resize((34, 34), Image.LANCZOS)
                    mask = Image.new("L", (34, 34), 0)
                    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 33, 33), radius=8, fill=255)
                    img.paste(thumb, (int(cx), int(op_y + 2)), mask)
                    d.rounded_rectangle((cx, op_y + 2, cx + 33, op_y + 35), radius=8, outline=col)
                else:
                    d.rounded_rectangle((cx, op_y + 2, cx + 34, op_y + 36), radius=8, fill=col)
                d.text((cx + 41, op_y + 19), op.name, font=f_name, fill=col, anchor="lm")
                cx += 34 + 6 + d.textlength(op.name, font=f_name) + 18
            op_y += 44
        ops_h = max(1, len(ops_lines)) * 44
        y = row_top + max(chip_h, ops_h, 44) + 10
        d.line((hx, y - 4, WIDTH - MARGIN - PAD, y - 4), fill=T.DIVIDER)

    y = table_bottom + 16
    tail = note or "本图由插件自动生成，识别自聊天中的公招截图，数据取自 PRTS 明日方舟 Wiki（prts.wiki）。"
    d.text((MARGIN + 2, y), tail, font=f_note, fill=T.TEXT_FAINT)
    y += 24

    return img.crop((0, 0, WIDTH, min(total, y + MARGIN)))


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    out = img
    if max_width and img.width > max_width:
        h = int(img.height * max_width / img.width)
        out = img.resize((max_width, h), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
