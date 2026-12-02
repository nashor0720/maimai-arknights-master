"""把材料掉率渲染成「综合效率推荐」卡片（罗德岛战术档案风）。

把「企鹅物流掉率」和「一图流材料理智价值」结合起来：

* **材料效率** = 每次期望产出 × 材料理智价值 ÷ 关卡理智
* **关卡综合** = 该关卡全部掉落物的理智价值 ÷ 关卡理智

卡片上统一换算成相对值：材料效率以最优关卡为 100%，关卡综合以本次最高关卡为 100%。
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T

WIDTH = 1080
MARGIN = 22
INNER_W = WIDTH - MARGIN * 2  # 1036
CARD_PAD = 22
CARD_GAP = 14
RADIUS = 14
ROW_H = 58
TABLE_HEAD = 42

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

GOOD: Color = (34, 154, 114)
MID: Color = (58, 122, 214)
WEAK: Color = (146, 154, 168)

RARITY_ACCENT: Dict[int, Color] = {
    5: (245, 152, 48),
    4: (162, 118, 222),
    3: (86, 158, 224),
    2: (106, 182, 128),
    1: (146, 154, 168),
}


@dataclass
class DropRow:
    """一个候选关卡的效率明细。"""

    code: str
    zone: str
    stage_type: str
    ap_cost: int
    per_run: float          # 每次期望产出（可 >1，例如 229%/次）
    ap_per_unit: float      # 期望多少理智换 1 个
    times: int              # 样本量
    target_eff: float       # 只看目标材料的理智效率（绝对值）
    stage_eff: Optional[float] = None   # 该关卡整体的理智效率（含副产物，绝对值）
    target_rel: float = 0.0             # 相对最优关卡的百分比（最优 = 1.0）
    stage_rel: Optional[float] = None   # 关卡综合的相对百分比（本次最高 = 1.0）

    @property
    def score(self) -> float:
        """排序用：目标材料的理智效率（掉率 × 材料价值 ÷ 理智）。"""
        return self.target_eff

    @property
    def bonus(self) -> float:
        """副产物是否值钱：关卡综合排名明显高于材料效率排名（都按相对值比）。"""
        if self.stage_rel is None:
            return 0.0
        return max(0.0, self.stage_rel - self.target_rel)


def build_rows(rows: Sequence[Dict[str, Any]], stage_table: Sequence[Dict[str, Any]],
               value_ap: float, limit: int = 8) -> List[DropRow]:
    """把 ``Penguin.best_stages`` 的原始行换算成综合效率行并按综合效率排序。"""
    eff_map = {str(r.get("stage_id") or ""): r.get("efficiency") for r in stage_table}
    out: List[DropRow] = []
    for raw in rows:
        ap = int(raw.get("ap_cost") or 0)
        per_run = float(raw.get("per_run") or 0.0)
        if ap <= 0 or per_run <= 0:
            continue
        sid = str(raw.get("stage_id") or "")
        stage_eff = eff_map.get(sid)
        target_eff = per_run * value_ap / ap if value_ap else 0.0
        out.append(
            DropRow(
                code=str(raw.get("code") or sid),
                zone=str(raw.get("zone_name") or ""),
                stage_type=str(raw.get("stage_type") or ""),
                ap_cost=ap,
                per_run=per_run,
                ap_per_unit=float(raw.get("ap_per_unit") or (ap / per_run)),
                times=int(raw.get("times") or 0),
                target_eff=target_eff,
                stage_eff=float(stage_eff) if stage_eff is not None else None,
            )
        )
    out.sort(key=lambda r: (-(r.target_eff if value_ap else r.per_run), -r.per_run, -r.times))
    base = max((r.target_eff for r in out), default=0.0)
    stage_base = max((r.stage_eff or 0.0 for r in out), default=0.0)
    for r in out:
        r.target_rel = (r.target_eff / base) if base > 0 else 0.0
        r.stage_rel = (r.stage_eff / stage_base) if (r.stage_eff and stage_base > 0) else None
    return out[:limit]


# --------------------------------------------------------------------- 辅助


def _eff_color(eff: float) -> Color:
    if eff >= 0.85:
        return GOOD
    if eff >= 0.6:
        return MID
    return WEAK


def fmt_times(times: int) -> str:
    """样本量按中文习惯缩写，避免 2209838634 这种长串。"""
    n = float(times or 0)
    if n >= 1e8:
        return f"{n / 1e8:.1f} 亿"
    if n >= 1e4:
        return f"{n / 1e4:.1f} 万"
    return str(int(n))


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    out = img.convert("RGBA")
    out.putalpha(ImageChops.multiply(out.split()[3], _round_mask(out.size, radius)))
    return out


def _bar(d: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, ratio: float, color: Color) -> None:
    d.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=(230, 234, 242))
    fill_w = max(h, int(w * max(0.0, min(1.0, ratio))))
    d.rounded_rectangle((x, y, x + fill_w, y + h), radius=h // 2, fill=color)


def _card_header(d: ImageDraw.ImageDraw, x: int, y: int, title: str, accent: Color, sub: str = "") -> int:
    ft = T.fonts().title(20)
    d.rounded_rectangle((x, y + 3, x + 5, y + 22), radius=2, fill=accent)
    d.text((x + 13, y), title, font=ft, fill=T.TITLE, anchor="la")
    if sub:
        fs = T.fonts().regular(12)
        d.text((x + 13 + ft.getlength(title) + 10, y + 7), sub, font=fs, fill=T.TEXT_FAINT, anchor="la")
    return 34


# --------------------------------------------------------------------- 绘制


def _render_hero(item_name: str, rarity: int, value_ap: float, accent: Color, assets) -> Image.Image:
    h = 132
    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero)
    d.rectangle((0, 0, INNER_W, 4), fill=accent + (255,))

    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    for offset in range(-h, INNER_W, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 9), width=1)
    fwm = T.fonts().title(64)
    dd.text((INNER_W - 24, h - 10), "DROP EFFICIENCY", font=fwm, fill=(255, 255, 255, 14), anchor="rd")
    hero.alpha_composite(deco, (0, 0))

    # 左侧透明材料图标（完整保留 alpha，无黑边）
    text_x = 28
    icon = assets.icon("item", item_name) if assets is not None and item_name else None
    if icon is not None:
        box = 82
        src = icon.convert("RGBA")
        scale = min(box / max(1, src.width), box / max(1, src.height))
        fitted = src.resize((max(1, int(src.width * scale)), max(1, int(src.height * scale))), Image.LANCZOS)
        ix = 26 + (box - fitted.width) // 2
        iy = (h - fitted.height) // 2 + 2
        hero.alpha_composite(fitted, (ix, iy))
        text_x = 26 + box + 18

    f_title = T.fonts().title(32)
    f_sub = T.fonts().regular(14)
    f_badge = T.fonts().medium(12)

    d.text((text_x, 26), item_name or "材料刷取推荐", font=f_title, fill=HERO_TEXT, anchor="la")
    if rarity:
        stars = "★" * rarity
        nw = f_title.getlength(item_name or "材料刷取推荐")
        d.text((text_x + nw + 12, 36), stars, font=T.fonts().bold(16), fill=accent, anchor="la")

    sub = "材料刷取 · 综合效率推荐"
    if value_ap > 0:
        sub += f"   ·   理智估值 {value_ap:.2f} / 个"
    else:
        sub += "   ·   暂无理智估值（按掉率排序）"
    d.text((text_x, 76), sub, font=f_sub, fill=HERO_SUB, anchor="la")

    # 右上数据源胶囊
    src_txt = "企鹅物流 × 一图流"
    sw = f_badge.getlength(src_txt) + 20
    d.rounded_rectangle(
        (INNER_W - 24 - sw, 26, INNER_W - 24, 52),
        radius=13,
        fill=HERO_PANEL,
        outline=HERO_BORDER,
        width=1,
    )
    d.text((INNER_W - 24 - sw / 2, 39), src_txt, font=f_badge, fill=accent, anchor="mm")

    return _roundify(hero, RADIUS)


def render_drop(item_name: str, rows: Sequence[DropRow], *, rarity: int = 0,
                value_ap: float = 0.0, item_value: float = 0.0,
                min_times: int = 30, include_event: bool = False,
                assets=None, note: str = "") -> Image.Image:
    """画出材料刷取推荐卡片（统一罗德岛战术档案风）。"""
    lib = T.fonts()
    f_big = lib.get(30, 700)
    f_body = lib.get(15, 400)
    f_code = lib.get(19, 700)
    f_zone = lib.get(12, 400)
    f_num = lib.get(17, 600)
    f_note = lib.get(13, 400)
    f_badge = lib.get(11, 700)

    accent = RARITY_ACCENT.get(rarity, GOOD)
    hero = _render_hero(item_name, rarity, value_ap, accent, assets)

    verdict_h = 114
    table_card_h = CARD_PAD + 34 + TABLE_HEAD + ROW_H * max(1, len(rows)) + CARD_PAD
    footer_h = 40
    total = MARGIN + hero.height + CARD_GAP + verdict_h + CARD_GAP + table_card_h + CARD_GAP + footer_h + MARGIN

    canvas = Image.new("RGBA", (WIDTH, total), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas)
    y = MARGIN

    # ---- Hero 顶栏
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    # ---- 最优推荐结论卡
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + verdict_h), radius=RADIUS,
                        fill=CARD_BG, outline=CARD_BORDER, width=1)
    d.rounded_rectangle((MARGIN, y + 18, MARGIN + 5, y + verdict_h - 18), radius=2, fill=GOOD if rows else WEAK)
    if not rows:
        d.text((MARGIN + CARD_PAD + 6, y + 28), "没有可用关卡数据", font=f_big, fill=T.TEXT_DIM, anchor="la")
        d.text((MARGIN + CARD_PAD + 6, y + 72), f"企鹅物流里样本 ≥{min_times} 的关卡都不掉这个材料。",
               font=f_body, fill=T.TEXT_FAINT, anchor="la")
    else:
        best = rows[0]
        label = f"最优推荐  {best.zone + ' · ' if best.zone else ''}{best.code}"
        d.text((MARGIN + CARD_PAD + 6, y + 20), label, font=f_big, fill=T.TEXT_STRONG, anchor="la")

        # 右侧期望理智高亮胶囊
        tag = f"期望 {best.ap_per_unit:.1f} 理智 / 个"
        tw = lib.get(22, 700).getlength(tag) + 28
        d.rounded_rectangle(
            (WIDTH - MARGIN - CARD_PAD - tw, y + 18, WIDTH - MARGIN - CARD_PAD, y + 58),
            radius=10,
            fill=(232, 248, 242),
            outline=(184, 232, 214),
            width=1,
        )
        d.text((WIDTH - MARGIN - CARD_PAD - tw / 2, y + 38), tag, font=lib.get(22, 700), fill=GOOD, anchor="mm")

        line1 = f"单次消耗 {best.ap_cost} 理智   ·   掉率 {best.per_run * 100:.0f}% / 次   ·   统计样本 {fmt_times(best.times)}"
        d.text((MARGIN + CARD_PAD + 6, y + 64), line1, font=f_body, fill=T.TEXT, anchor="la")
        line2 = (
            "百分比为相对值：材料效率以最优关卡为 100%，关卡综合（含副产物）以本次最高关卡为 100%"
            if value_ap > 0
            else "一图流暂无该材料理智估值，按掉率排序；关卡综合以本次最高关卡为 100%"
        )
        d.text((MARGIN + CARD_PAD + 6, y + 88), line2, font=lib.get(12, 400), fill=T.TEXT_FAINT, anchor="la")
    y += verdict_h + CARD_GAP

    # ---- 候选关卡表格卡
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + table_card_h), radius=RADIUS,
                        fill=CARD_BG, outline=CARD_BORDER, width=1)
    ty = y + CARD_PAD
    hint = "按材料效率降序" if value_ap > 0 else "按掉率降序（缺估值）"
    ty += _card_header(d, MARGIN + CARD_PAD, ty, "候选关卡明细", accent, hint)

    inner_w = INNER_W - CARD_PAD * 2
    c_rank = 38
    c_stage = 216
    c_ap = 60
    c_drop = 92
    c_exp = 118
    c_total = 104
    c_eff = inner_w - c_rank - c_stage - c_ap - c_drop - c_exp - c_total

    hx = MARGIN + CARD_PAD
    x_ap = hx + c_rank + c_stage
    x_drop = x_ap + c_ap
    x_exp = x_drop + c_drop
    x_eff = x_exp + c_exp
    x_total = x_eff + c_eff

    d.rounded_rectangle((hx - 6, ty, WIDTH - MARGIN - CARD_PAD + 6, ty + 32), radius=8, fill=SUB_BG)
    d.text((hx + c_rank, ty + 16), "关卡", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((x_ap, ty + 16), "理智", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((x_drop, ty + 16), "掉率", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((x_exp, ty + 16), "期望理智/个", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((x_eff, ty + 16), "材料效率", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    d.text((x_total, ty + 16), "关卡综合", font=f_note, fill=T.TEXT_FAINT, anchor="lm")
    ty += TABLE_HEAD

    for i, row in enumerate(rows, 1):
        if i == 1:
            d.rounded_rectangle((hx - 6, ty - 2, WIDTH - MARGIN - CARD_PAD + 6, ty + ROW_H - 6),
                                radius=10, fill=HI_ROW_BG)
        # 排名徽章
        rc = accent if i == 1 else (T.TEXT_DIM if i <= 3 else T.TEXT_FAINT)
        d.text((hx + 10, ty + ROW_H / 2 - 4), str(i), font=lib.get(18, 700), fill=rc, anchor="mm")

        cx = hx + c_rank
        d.text((cx, ty + 10), row.code, font=f_code, fill=T.TEXT_STRONG, anchor="la")
        sub = "  ·  ".join(x for x in (row.zone, f"样本 {fmt_times(row.times)}") if x)
        d.text((cx, ty + 34), sub, font=f_zone, fill=T.TEXT_FAINT, anchor="la")

        d.text((x_ap + 4, ty + 24), str(row.ap_cost), font=f_num, fill=T.TEXT, anchor="lm")
        d.text((x_drop, ty + 24), f"{row.per_run * 100:.0f}%", font=f_num, fill=T.TEXT, anchor="lm")
        d.text((x_exp + 14, ty + 24), f"{row.ap_per_unit:.1f}", font=f_num, fill=T.TEXT_STRONG if i == 1 else T.TEXT, anchor="lm")

        rel = row.target_rel
        color = _eff_color(rel)
        bar_w = max(40, c_eff - 82)
        if value_ap > 0:
            _bar(d, x_eff, ty + 20, bar_w, 9, rel, color)
            d.text((x_eff + bar_w + 10, ty + 24), f"{rel * 100:.0f}%", font=f_num, fill=color, anchor="lm")
        else:
            d.text((x_eff, ty + 24), "—", font=f_num, fill=T.TEXT_FAINT, anchor="lm")

        if row.stage_rel is not None:
            tcol = _eff_color(row.stage_rel)
            if row.bonus >= 0.15:
                d.text((x_total, ty + 16), f"{row.stage_rel * 100:.0f}%", font=f_num, fill=tcol, anchor="lm")
                badge = "副产物好"
                bw = d.textlength(badge, font=f_badge) + 12
                d.rounded_rectangle((x_total, ty + 31, x_total + bw, ty + 47), radius=5, fill=T.BLUE)
                d.text((x_total + bw / 2, ty + 39), badge, font=f_badge, fill=(255, 255, 255), anchor="mm")
            else:
                d.text((x_total, ty + 24), f"{row.stage_rel * 100:.0f}%", font=f_num, fill=tcol, anchor="lm")
        else:
            d.text((x_total, ty + 24), "—", font=f_num, fill=T.TEXT_FAINT, anchor="lm")

        ty += ROW_H
        if i < len(rows):
            d.line((hx, ty - 4, WIDTH - MARGIN - CARD_PAD, ty - 4), fill=T.DIVIDER, width=1)

    y += table_card_h + CARD_GAP

    # ---- 统一页脚条
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + footer_h), radius=10, fill=(228, 232, 240))
    ff = lib.get(12, 400)
    left_txt = note or "数据来源：企鹅物流（penguin-stats.cn）× 一图流（ark.yituliu.cn）"
    right_txt = f"样本阈值 ≥{min_times}  ·  " + ("含当期活动关" if include_event else "不含活动关")
    d.text((MARGIN + 16, y + footer_h / 2), left_txt, font=ff, fill=T.TEXT_DIM, anchor="lm")
    d.text((WIDTH - MARGIN - 16, y + footer_h / 2), right_txt, font=ff, fill=T.TEXT_DIM, anchor="rm")

    return canvas.convert("RGB")


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    out = img
    if max_width and img.width > max_width:
        h = int(img.height * max_width / img.width)
        out = img.resize((max_width, h), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()
