"""把材料掉率渲染成「综合效率推荐」卡片。

和只列掉率的文字版不同，这里把「企鹅物流掉率」和「一图流材料理智价值」结合起来：

* **材料效率** = 每次期望产出 × 材料理智价值 ÷ 关卡理智
  —— 只看这一个材料的产出效率，单位是「每 1 点理智换回多少点材料价值」。
* **关卡综合** = 该关卡全部掉落物的理智价值 ÷ 关卡理智
  —— 含副产物，反映这一管理智整体的收益。

这两个都是**绝对比值**，理论上可以大于 1（一图流的材料估值和关卡理智并不是严格守恒的），
直接显示会出现 104%、194% 这种让人犯迷糊的数字，所以卡片上统一换算成**相对值**：
材料效率以「该材料当前最优关卡 = 100%」为基准，关卡综合以「本次列出的最高关卡 = 100%」为基准。
排序依旧用绝对的 ``target_eff``（和相对值单调等价）。
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

from . import theme as T

WIDTH = 1080
MARGIN = 22
PAD = 26
RADIUS = 14
ROW_H = 56
TABLE_HEAD = 48

GOOD = (46, 160, 120)
MID = (108, 92, 231)
WEAK = (150, 150, 160)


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
    # 一图流没有该材料的理智价值时，退回按掉率排序（否则全是 0，顺序无意义）
    out.sort(key=lambda r: (-(r.target_eff if value_ap else r.per_run), -r.per_run, -r.times))
    # 换算成相对值：两列各自的最优 = 100%，避免出现 >100% 的数字。
    # 基准在**截断之前**用全部候选算，保证同一材料的百分比不会随显示条数漂移。
    base = max((r.target_eff for r in out), default=0.0)
    stage_base = max((r.stage_eff or 0.0 for r in out), default=0.0)
    for r in out:
        r.target_rel = (r.target_eff / base) if base > 0 else 0.0
        r.stage_rel = (r.stage_eff / stage_base) if (r.stage_eff and stage_base > 0) else None
    return out[:limit]


# --------------------------------------------------------------------- 绘制
def _eff_color(eff: float) -> Tuple[int, int, int]:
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


def _bar(d: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, ratio: float,
         color: Tuple[int, int, int]) -> None:
    d.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=(238, 238, 244))
    fill_w = max(2, int(w * max(0.0, min(1.0, ratio))))
    d.rounded_rectangle((x, y, x + fill_w, y + h), radius=h // 2, fill=color)


def render_drop(item_name: str, rows: Sequence[DropRow], *, rarity: int = 0,
                value_ap: float = 0.0, item_value: float = 0.0,
                min_times: int = 30, include_event: bool = False,
                assets=None, note: str = "") -> Image.Image:
    """画出材料刷取推荐卡片。"""
    lib = T.fonts()
    f_title = lib.get(30, 700)
    f_sub = lib.get(17, 400)
    f_big = lib.get(34, 700)
    f_head = lib.get(19, 700)
    f_body = lib.get(18, 400)
    f_code = lib.get(21, 700)
    f_zone = lib.get(14, 400)
    f_num = lib.get(19, 600)
    f_note = lib.get(15, 400)
    f_badge = lib.get(13, 700)

    inner_w = WIDTH - MARGIN * 2 - PAD * 2
    c_rank = 38
    c_stage = 208
    c_ap = 58
    c_drop = 96
    c_exp = 124
    c_total = 104
    c_eff = inner_w - c_rank - c_stage - c_ap - c_drop - c_exp - c_total

    head_h = 104
    verdict_h = 124
    rows_h = ROW_H * max(1, len(rows))
    total = (MARGIN + head_h + 18 + verdict_h + 20 + 26 + TABLE_HEAD + rows_h
             + 22 + 40 + 16 + MARGIN)

    img = Image.new("RGB", (WIDTH, total), T.PAGE_BG)
    d = ImageDraw.Draw(img)
    y = MARGIN

    # ---- 顶部横幅
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + head_h), radius=RADIUS, fill=T.BANNER_BG)
    # 材料缩略图（带稀有度框的道具图标），拿不到就按无图排版
    text_x = MARGIN + PAD
    icon = assets.icon("item", item_name) if assets is not None and item_name else None
    if icon is not None:
        box = 68
        ix = MARGIN + PAD
        iy = y + (head_h - box) // 2
        thumb = icon.convert("RGBA").resize((box, box), Image.LANCZOS)
        img.paste(thumb, (ix, iy), thumb)
        text_x = ix + box + 16
    d.text((text_x, y + 22), "材料刷取 · 综合效率推荐", font=f_title, fill=T.BANNER_TX)
    sub = f"「{item_name}」" + (f"　{'★' * rarity}" if rarity else "")
    if value_ap > 0:
        sub += f"　理智价值 {value_ap:.2f}"
    else:
        sub += "　理智价值未知（按掉率排序）"
    d.text((text_x, y + 66), sub, font=f_sub, fill=(176, 176, 190))
    src = "企鹅物流 × 一图流"
    sw = d.textlength(src, font=f_sub)
    d.text((WIDTH - MARGIN - PAD - sw, y + 26), src, font=f_sub, fill=T.ACCENT)
    y += head_h + 18

    # ---- 结论卡
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + verdict_h), radius=RADIUS,
                        fill=T.CARD_BG, outline=T.CARD_BORDER)
    if not rows:
        d.text((MARGIN + PAD, y + 34), "没有可用数据", font=f_big, fill=T.TEXT_DIM)
        d.text((MARGIN + PAD, y + 84), f"企鹅物流里样本 ≥{min_times} 的关卡都不掉这个材料。",
               font=f_body, fill=T.TEXT_DIM)
    else:
        best = rows[0]
        label = f"推荐 {best.zone + '·' if best.zone else ''}{best.code}"
        d.text((MARGIN + PAD, y + 22), label, font=f_big, fill=T.TEXT_STRONG)
        tag = f"期望 {best.ap_per_unit:.1f} 理智/个"
        tw = d.textlength(tag, font=f_big)
        d.text((WIDTH - MARGIN - PAD - tw, y + 22), tag, font=f_big, fill=GOOD)
        line1 = (f"理智 {best.ap_cost}　掉率 {best.per_run * 100:.0f}%/次"
                 f"　样本 {fmt_times(best.times)}")
        d.text((MARGIN + PAD, y + 70), line1, font=f_body, fill=T.TEXT_DIM)
        if value_ap > 0:
            line2 = ("百分比为相对值：材料效率以该材料最优关卡为 100%；"
                     "关卡综合以本次列出的最高关卡为 100%")
        else:
            line2 = "一图流没有这个材料的理智价值，只能按掉率排序；关卡综合以本次最高关卡为 100%"
        d.text((MARGIN + PAD, y + 96), line2, font=f_note, fill=T.TEXT_FAINT)
    y += verdict_h + 20

    # ---- 表格
    d.text((MARGIN + 2, y), "候选关卡", font=f_head, fill=T.TEXT_STRONG)
    hint = "按材料效率排序" if value_ap > 0 else "按掉率排序（缺材料估值）"
    hw = d.textlength(hint, font=f_note)
    d.text((WIDTH - MARGIN - hw - 2, y + 4), hint, font=f_note, fill=T.TEXT_FAINT)
    y += 26

    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + TABLE_HEAD + rows_h + 8),
                        radius=RADIUS, fill=T.CARD_BG, outline=T.CARD_BORDER)
    table_bottom = y + TABLE_HEAD + rows_h + 8
    y += 10
    hx = MARGIN + PAD
    x_ap = hx + c_rank + c_stage
    x_drop = x_ap + c_ap
    x_exp = x_drop + c_drop
    x_eff = x_exp + c_exp
    x_total = x_eff + c_eff
    d.text((hx + c_rank, y + 12), "关卡", font=f_note, fill=T.TEXT_FAINT)
    d.text((x_ap, y + 12), "理智", font=f_note, fill=T.TEXT_FAINT)
    d.text((x_drop, y + 12), "掉率", font=f_note, fill=T.TEXT_FAINT)
    d.text((x_exp, y + 12), "期望理智/个", font=f_note, fill=T.TEXT_FAINT)
    d.text((x_eff, y + 12), "材料效率", font=f_note, fill=T.TEXT_FAINT)
    d.text((x_total, y + 12), "关卡综合", font=f_note, fill=T.TEXT_FAINT)
    y += TABLE_HEAD
    d.line((hx, y - 10, WIDTH - MARGIN - PAD, y - 10), fill=T.DIVIDER)

    for i, row in enumerate(rows, 1):
        if i == 1:
            d.rounded_rectangle((hx - 8, y - 2, WIDTH - MARGIN - PAD + 8, y + ROW_H - 6),
                                radius=10, fill=T.ACCENT_SOFT)
        # 排名
        d.text((hx + 4, y + ROW_H / 2 - 4), str(i), font=f_num,
               fill=T.ACCENT if i == 1 else T.TEXT_FAINT, anchor="lm")
        # 关卡 + 章节 + 样本
        cx = hx + c_rank
        d.text((cx, y + 10), row.code, font=f_code, fill=T.TEXT_STRONG)
        sub = "　".join(x for x in (row.zone, f"样本 {fmt_times(row.times)}") if x)
        d.text((cx, y + 33), sub, font=f_zone, fill=T.TEXT_FAINT)
        # 理智
        d.text((x_ap, y + 16), str(row.ap_cost), font=f_num, fill=T.TEXT)
        # 掉率
        d.text((x_drop, y + 16), f"{row.per_run * 100:.0f}%", font=f_num, fill=T.TEXT)
        # 期望理智
        d.text((x_exp, y + 16), f"{row.ap_per_unit:.1f}", font=f_num, fill=T.TEXT)
        # 材料效率：条形 + 数字（相对最优，最优 = 100%）；没有理智价值时只显示 —
        rel = row.target_rel
        color = _eff_color(rel)
        bar_w = max(30, c_eff - 78)
        if value_ap > 0:
            _bar(d, x_eff, y + 22, bar_w, 9, rel, color)
            d.text((x_eff + bar_w + 10, y + 14), f"{rel * 100:.0f}%", font=f_num, fill=color)
        else:
            d.text((x_eff, y + 14), "—", font=f_num, fill=T.TEXT_FAINT)
        # 关卡综合（含副产物，相对于本次最高关卡）
        if row.stage_rel is not None:
            tcol = _eff_color(row.stage_rel)
            d.text((x_total, y + 14), f"{row.stage_rel * 100:.0f}%", font=f_num, fill=tcol)
            if row.bonus >= 0.15:
                badge = "副产物好"
                bw = d.textlength(badge, font=f_badge) + 12
                d.rounded_rectangle((x_total, y + 34, x_total + bw, y + 50), radius=6,
                                    fill=T.ACCENT)
                d.text((x_total + 6, y + 36), badge, font=f_badge, fill=(255, 255, 255))
        else:
            d.text((x_total, y + 14), "—", font=f_num, fill=T.TEXT_FAINT)
        y += ROW_H
        if i < len(rows):
            d.line((hx, y - 4, WIDTH - MARGIN - PAD, y - 4), fill=T.DIVIDER)

    y = table_bottom + 14
    tail = note or (
        "本图由插件自动生成　数据：企鹅物流 px.penguin-stats.cn 掉率 × 一图流材料估值"
        f"　样本阈值 ≥{min_times}" + ("　仅含当期活动关卡" if include_event else "　不含活动关卡")
    )
    d.text((MARGIN + 2, y), tail, font=f_note, fill=T.TEXT_FAINT)
    y += 22
    return img.crop((0, 0, WIDTH, min(total, y + MARGIN)))


def to_png_bytes(img: Image.Image, max_width: int = 0) -> bytes:
    out = img
    if max_width and img.width > max_width:
        h = int(img.height * max_width / img.width)
        out = img.resize((max_width, h), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
