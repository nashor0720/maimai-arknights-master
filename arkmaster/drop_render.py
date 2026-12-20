"""把材料掉率渲染成「综合效率推荐」卡片（罗德岛战术档案风 v2）。

把「企鹅物流掉率」和「一图流材料理智价值」结合起来：

* **材料效率** = 每次期望产出 × 材料理智价值 ÷ 关卡理智
* **关卡综合** = 该关卡全部掉落物的理智价值 ÷ 关卡理智

卡片上统一换算成相对值：材料效率以最优关卡为 100%，关卡综合以当前所列最高关卡为 100%。
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageChops, ImageDraw

from . import theme as T
from .textutil import ellipsize

WIDTH = 1080
MARGIN = 24
INNER_W = WIDTH - MARGIN * 2  # 1032
CARD_PAD = 24
CARD_GAP = 16
RADIUS = 16
ROW_H = 68
TABLE_HEAD = 40
_MAX_CANVAS_H = 12000

Color = Tuple[int, int, int]
RGBA = Tuple[int, int, int, int]

PAGE_BG: Color = (237, 241, 247)
SHADOW_OUTER: Color = (229, 234, 243)
SHADOW_INNER: Color = (219, 226, 238)

HERO_BG: Color = (20, 24, 33)
HERO_PANEL: Color = (30, 36, 48)
HERO_PANEL_HI: Color = (35, 42, 56)
HERO_BORDER: Color = (54, 64, 82)
HERO_TEXT: Color = (245, 247, 252)
HERO_SUB: Color = (174, 184, 200)
HERO_DIM: Color = (122, 134, 152)

CARD_BG: Color = (255, 255, 255)
CARD_BORDER: Color = (221, 227, 237)
SUB_BG: Color = (245, 248, 252)
SUB_BORDER: Color = (231, 236, 245)
ROW_DIVIDER: Color = (234, 238, 245)

GOOD: Color = (16, 158, 118)
GOOD_LIGHT: Color = (34, 182, 138)
GOOD_TEXT: Color = (18, 126, 94)
GOOD_BG: Color = (233, 248, 242)
GOOD_BD: Color = (178, 229, 210)
HI_ROW_BG: Color = (237, 249, 244)
HI_ROW_BD: Color = (190, 233, 216)

MID: Color = (50, 120, 222)
MID_LIGHT: Color = (84, 148, 238)
MID_BG: Color = (236, 243, 255)
MID_BD: Color = (204, 221, 248)

LOW: Color = (118, 134, 158)
LOW_LIGHT: Color = (146, 162, 184)
WEAK: Color = (146, 154, 168)

EVENT: Color = (222, 112, 32)
EVENT_TEXT: Color = (184, 86, 18)
EVENT_BG: Color = (255, 243, 232)
EVENT_BD: Color = (247, 206, 170)

BONUS: Color = (76, 102, 216)
BONUS_LIGHT: Color = (106, 130, 234)
BONUS_BG: Color = (237, 241, 255)
BONUS_BD: Color = (196, 209, 248)

RARITY_ACCENT: Dict[int, Color] = {
    5: (242, 156, 46),
    4: (154, 110, 224),
    3: (64, 150, 232),
    2: (66, 176, 120),
    1: (132, 144, 162),
}

_INLINE_WS_RE = re.compile(r"[\r\n\t]+")


def _clean_inline(val: Any) -> str:
    return _INLINE_WS_RE.sub(" ", str(val or "")).strip()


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


_MAX_SAFE_INT = 1_000_000_000_000_000_000  # 1e18
_MAX_SAFE_FLOAT = 1e18


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return max(-_MAX_SAFE_INT, min(_MAX_SAFE_INT, val))
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    if num >= float(_MAX_SAFE_INT):
        return _MAX_SAFE_INT
    if num <= -float(_MAX_SAFE_INT):
        return -_MAX_SAFE_INT
    return int(num)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return max(-_MAX_SAFE_FLOAT, min(_MAX_SAFE_FLOAT, num))


def build_rows(rows: Sequence[Dict[str, Any]], stage_table: Sequence[Dict[str, Any]],
               value_ap: float, limit: int = 8) -> List[DropRow]:
    """把 ``Penguin.best_stages`` 的原始行换算成综合效率行并按综合效率排序。"""
    value_ap = _safe_float(value_ap, 0.0)
    eff_map = {str(r.get("stage_id") or ""): r.get("efficiency") for r in stage_table if isinstance(r, dict)}
    out: List[DropRow] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        ap = _safe_int(raw.get("ap_cost"), 0)
        per_run = _safe_float(raw.get("per_run"), 0.0)
        if ap <= 0 or per_run <= 0:
            continue
        sid = str(raw.get("stage_id") or "")
        raw_seff = eff_map.get(sid)
        stage_eff_val: Optional[float] = None
        if raw_seff is not None:
            cand_eff = _safe_float(raw_seff, -1.0)
            if cand_eff >= 0.0:
                stage_eff_val = cand_eff
        target_eff = per_run * value_ap / ap if value_ap > 0 else 0.0
        ap_per_unit = _safe_float(raw.get("ap_per_unit"), ap / per_run)
        if ap_per_unit <= 0:
            ap_per_unit = ap / per_run
        out.append(
            DropRow(
                code=str(raw.get("code") or sid),
                zone=str(raw.get("zone_name") or ""),
                stage_type=str(raw.get("stage_type") or ""),
                ap_cost=ap,
                per_run=per_run,
                ap_per_unit=ap_per_unit,
                times=_safe_int(raw.get("times"), 0),
                target_eff=target_eff,
                stage_eff=stage_eff_val,
            )
        )
    out.sort(key=lambda r: (-(r.target_eff if value_ap else r.per_run), -r.per_run, -r.times))
    # 先截断到本次实际展示的行数，再做相对归一化，确保展示列表中最高材料效率与最高关卡综合均为 100%
    lim = max(0, _safe_int(limit, 8))
    out = out[:lim]
    base = max((r.target_eff for r in out), default=0.0)
    stage_base = max((r.stage_eff or 0.0 for r in out), default=0.0)
    for r in out:
        r.target_rel = (r.target_eff / base) if base > 0 else 0.0
        r.stage_rel = (r.stage_eff / stage_base) if (r.stage_eff and stage_base > 0) else None
    return out


# --------------------------------------------------------------------- 辅助


def _eff_color(eff: float) -> Color:
    if eff >= 0.85:
        return GOOD
    if eff >= 0.6:
        return MID
    return LOW


def _eff_grad(eff: float) -> Tuple[Color, Color]:
    if eff >= 0.85:
        return GOOD_LIGHT, GOOD
    if eff >= 0.6:
        return MID_LIGHT, MID
    return LOW_LIGHT, LOW


def _mix_color(a: Color, b: Color, t: float) -> Color:
    k = max(0.0, min(1.0, float(t)))
    return (
        int(round(a[0] + (b[0] - a[0]) * k)),
        int(round(a[1] + (b[1] - a[1]) * k)),
        int(round(a[2] + (b[2] - a[2]) * k)),
    )


def fmt_times(times: int) -> str:
    """样本量按中文习惯缩写，避免 2209838634 这种长串。"""
    n = max(0.0, _safe_float(times, 0.0))
    if n >= 1e8:
        return f"{n / 1e8:.1f} 亿"
    if n >= 1e4:
        return f"{n / 1e4:.1f} 万"
    return str(int(n))


def _round_mask(size: Tuple[int, int], radius: int, *, aa: int = 1) -> Image.Image:
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    scale = max(1, int(aa))
    if scale == 1:
        m = Image.new("L", (w, h), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
        return m
    sw, sh = w * scale, h * scale
    big = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, sw - 1, sh - 1), radius=radius * scale, fill=255)
    out = big.resize((w, h), Image.LANCZOS)
    big.close()
    return out


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    out = img.convert("RGBA")
    mask = _round_mask(out.size, radius, aa=2)
    out.putalpha(ImageChops.multiply(out.split()[3], mask))
    mask.close()
    return out


def _draw_card(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    radius: int = RADIUS,
    fill: Color = CARD_BG,
    outline: Color = CARD_BORDER,
) -> None:
    # 双层柔和浅灰阴影（预混色，避免 RGBA 转 RGB 时产生黑边伪影）
    d.rounded_rectangle((x - 1, y + 4, x + w + 1, y + h + 4), radius=radius + 1, fill=SHADOW_OUTER + (255,))
    d.rounded_rectangle((x, y + 2, x + w, y + h + 2), radius=radius, fill=SHADOW_INNER + (255,))
    d.rounded_rectangle((x, y, x + w, y + h), radius=radius, fill=fill + (255,), outline=outline + (255,), width=1)


def _pill(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    *,
    fill: Tuple[int, ...],
    fg: Color,
    height: int = 24,
    pad: int = 10,
    outline: Optional[Tuple[int, ...]] = None,
    radius: Optional[int] = None,
) -> int:
    clean = _clean_inline(text)
    width = int(math.ceil(font.getlength(clean))) + pad * 2
    r = height // 2 if radius is None else radius
    fill_rgba = fill if len(fill) == 4 else fill + (255,)
    out_rgba = (outline if len(outline) == 4 else outline + (255,)) if outline is not None else None
    d.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=r,
        fill=fill_rgba,
        outline=out_rgba,
        width=1 if out_rgba is not None else 0,
    )
    d.text((x + width / 2, y + height / 2), clean, font=font, fill=fg + (255,), anchor="mm")
    return width


def _gradient_bar(
    canvas: Image.Image,
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    ratio: float,
    c_left: Color,
    c_right: Color,
    *,
    track: Color = (231, 236, 245),
) -> None:
    rad = max(1, h // 2)
    # 抗锯齿底轨
    track_im = Image.new("RGBA", (w, h), track + (255,))
    tmask = _round_mask((w, h), rad, aa=4)
    track_im.putalpha(tmask)
    tmask.close()
    canvas.alpha_composite(track_im, (x, y))
    track_im.close()

    r_val = (
        float(ratio)
        if (not isinstance(ratio, bool) and isinstance(ratio, (int, float)) and math.isfinite(ratio))
        else 0.0
    )
    r_clamped = max(0.0, min(1.0, r_val))
    if r_clamped <= 0.0:
        return
    fill_w = max(h, int(round(w * r_clamped)))
    bar = Image.new("RGBA", (fill_w, h), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bar)
    denom = max(1, fill_w - 1)
    for col in range(fill_w):
        c = _mix_color(c_left, c_right, col / denom)
        bd.line((col, 0, col, h - 1), fill=c + (255,))
    bmask = _round_mask((fill_w, h), rad, aa=4)
    bar.putalpha(bmask)
    bmask.close()
    canvas.alpha_composite(bar, (x, y))
    bar.close()


def _card_header(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    title: str,
    accent: Color,
    sub: str = "",
) -> int:
    ft = T.fonts().title(20)
    d.rounded_rectangle((x, y + 3, x + 5, y + 23), radius=2, fill=accent + (255,))
    d.text((x + 14, y + 1), title, font=ft, fill=T.TITLE + (255,), anchor="la")
    if sub:
        fs = T.fonts().medium(12)
        px = int(x + 14 + ft.getlength(title) + 12)
        _pill(d, px, y + 2, sub, fs, fill=SUB_BG, fg=T.TEXT_DIM, height=22, pad=9, outline=SUB_BORDER)
    return 36


# --------------------------------------------------------------------- 绘制


def _render_hero(
    item_name: str,
    rarity: int,
    value_ap: float,
    accent: Color,
    include_event: bool,
    assets,
) -> Image.Image:
    h = 152
    hero = Image.new("RGBA", (INNER_W, h), HERO_BG + (255,))
    d = ImageDraw.Draw(hero, "RGBA")

    # 顶栏平滑渐变稀有度色条
    bar_l = _mix_color(accent, (255, 255, 255), 0.28)
    bar_r = _mix_color(accent, HERO_BG, 0.25)
    for col in range(INNER_W):
        c = _mix_color(bar_l, bar_r, col / max(1, INNER_W - 1))
        d.line((col, 0, col, 3), fill=c + (255,))

    # 战术背景斜纹、左侧稀有度光晕、右侧几何斜角与柔和水印
    deco = Image.new("RGBA", (INNER_W, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco, "RGBA")
    for offset in range(-h, INNER_W, 28):
        dd.line((offset, h, offset + h, 0), fill=(255, 255, 255, 8), width=1)
    # 左侧材料底座柔和稀有度光晕
    cx, cy = 73, 77
    for rad, alpha in ((116, 10), (86, 14), (58, 20)):
        dd.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=accent + (alpha,))
    # 右侧战术几何斜角装饰带
    dd.polygon([(INNER_W - 310, 4), (INNER_W, 4), (INNER_W, h), (INNER_W - 360, h)], fill=(255, 255, 255, 5))
    dd.line((INNER_W - 310, 4, INNER_W - 360, h), fill=accent + (42,), width=1)
    fwm = T.fonts().title(44)
    dd.text((INNER_W - 294, h - 12), "DROP EFFICIENCY", font=fwm, fill=(255, 255, 255, 10), anchor="rd")
    hero.alpha_composite(deco, (0, 0))
    deco.close()

    # 左侧材料图标底座（94×94 磨砂战术框 + 稀有度描边）
    ped_x, ped_y, ped_s = 26, 30, 94
    ped_bd = _mix_color(HERO_BORDER, accent, 0.45)
    d.rounded_rectangle(
        (ped_x, ped_y, ped_x + ped_s, ped_y + ped_s),
        radius=16,
        fill=HERO_PANEL + (255,),
        outline=ped_bd + (255,),
        width=2,
    )
    # 底座内底微光细色条（置于内框内，避免压住圆角描边）
    d.rounded_rectangle(
        (ped_x + 26, ped_y + ped_s - 8, ped_x + ped_s - 26, ped_y + ped_s - 5),
        radius=1,
        fill=_mix_color(HERO_PANEL, accent, 0.88) + (255,),
    )

    icon = None
    if assets is not None and item_name:
        try:
            icon = assets.icon("item", item_name)
        except Exception:
            icon = None
    if icon is not None:
        box = 74
        src = icon.convert("RGBA")
        try:
            scale = min(box / max(1, src.width), box / max(1, src.height))
            fitted = src.resize(
                (max(1, int(src.width * scale)), max(1, int(src.height * scale))),
                Image.LANCZOS,
            )
        finally:
            src.close()
        ix = ped_x + (ped_s - fitted.width) // 2
        iy = ped_y + (ped_s - fitted.height) // 2 - 1
        hero.alpha_composite(fitted, (ix, iy))
        fitted.close()
    else:
        # 无图标时的简洁战术菱形徽记（不透明预混色，避免在 RGBA 顶栏上打孔透底）
        mx, my = ped_x + ped_s // 2, ped_y + ped_s // 2 - 2
        d.polygon(
            [(mx, my - 22), (mx + 20, my), (mx, my + 22), (mx - 20, my)],
            outline=_mix_color(HERO_PANEL, accent, 0.72) + (255,),
            fill=_mix_color(HERO_PANEL, accent, 0.22) + (255,),
        )
        d.text((mx, my), (item_name[:1] if item_name else "材"), font=T.fonts().title(24), fill=HERO_TEXT + (255,), anchor="mm")

    # 右侧一图流等效估值 KPI 玻璃卡
    kpi_w, kpi_h = 248, 94
    kpi_x = INNER_W - 26 - kpi_w
    kpi_y = 30
    d.rounded_rectangle(
        (kpi_x, kpi_y, kpi_x + kpi_w, kpi_y + kpi_h),
        radius=14,
        fill=(28, 34, 46, 255),
        outline=HERO_BORDER + (255,),
        width=1,
    )
    d.rounded_rectangle(
        (kpi_x + 1, kpi_y + 18, kpi_x + 5, kpi_y + kpi_h - 18),
        radius=2,
        fill=accent + (255,),
    )
    lib = T.fonts()
    d.text((kpi_x + 20, kpi_y + 16), "一图流等效估值", font=lib.medium(12), fill=HERO_SUB + (255,), anchor="la")
    if value_ap > 0:
        val_str = f"{value_ap:.2f}"
        f_kv = lib.title(32)
        f_ku = lib.regular(13)
        d.text((kpi_x + 20, kpi_y + 74), val_str, font=f_kv, fill=HERO_TEXT + (255,), anchor="ls")
        vw = f_kv.getlength(val_str)
        d.text((kpi_x + 20 + vw + 8, kpi_y + 73), "理智 / 个", font=f_ku, fill=HERO_SUB + (255,), anchor="ls")
    else:
        d.text((kpi_x + 20, kpi_y + 42), "暂无估值", font=lib.title(22), fill=HERO_SUB + (255,), anchor="la")
        d.text((kpi_x + 20, kpi_y + 72), "按单次掉率排序", font=lib.regular(12), fill=HERO_DIM + (255,), anchor="la")

    # 中部主信息区
    text_x = ped_x + ped_s + 22
    max_center_w = max(200.0, float(kpi_x - 24 - text_x))

    # 顶部战术眉标
    d.ellipse((text_x, 31, text_x + 6, 37), fill=accent + (255,))
    d.text(
        (text_x + 13, 27),
        "RHODES LOGISTICS  ·  材料刷取效率档案",
        font=lib.medium(12),
        fill=HERO_DIM + (255,),
        anchor="la",
    )

    # 主标题 + 星级
    f_title = lib.title(34)
    f_stars = lib.bold(17)
    safe_rarity = max(0, min(6, _safe_int(rarity, 0)))
    stars = "★" * safe_rarity if safe_rarity else ""
    stars_w = (f_stars.getlength(stars) + 12) if stars else 0.0
    title_disp = ellipsize(_clean_inline(item_name) or "材料刷取推荐", f_title, max(120.0, max_center_w - stars_w))
    d.text((text_x, 48), title_disp, font=f_title, fill=HERO_TEXT + (255,), anchor="la")
    if stars:
        nw = f_title.getlength(title_disp)
        d.text((text_x + nw + 12, 60), stars, font=f_stars, fill=accent + (255,), anchor="la")

    # 底部状态胶囊行
    f_pill = lib.medium(12)
    px = text_x
    py = 99
    px += _pill(
        d,
        px,
        py,
        "企鹅物流 × 一图流",
        f_pill,
        fill=HERO_PANEL_HI,
        fg=HERO_SUB,
        height=25,
        pad=11,
        outline=HERO_BORDER,
    ) + 8
    if include_event:
        _pill(
            d,
            px,
            py,
            "含当期活动关",
            f_pill,
            fill=(52, 37, 25),
            fg=(248, 178, 108),
            height=25,
            pad=11,
            outline=(128, 78, 38),
        )
    else:
        _pill(
            d,
            px,
            py,
            "仅常驻关卡",
            f_pill,
            fill=HERO_PANEL_HI,
            fg=HERO_DIM,
            height=25,
            pad=11,
            outline=HERO_BORDER,
        )

    return _roundify(hero, RADIUS)


def _draw_spotlight(
    canvas: Image.Image,
    d: ImageDraw.ImageDraw,
    y: int,
    rows: Sequence[DropRow],
    min_times: int,
) -> int:
    lib = T.fonts()
    if not rows:
        h = 108
        _draw_card(d, MARGIN, y, INNER_W, h)
        d.rounded_rectangle((MARGIN, y + 18, MARGIN + 5, y + h - 18), radius=2, fill=WEAK + (255,))
        d.text((MARGIN + CARD_PAD + 6, y + 24), "没有可用关卡数据", font=lib.title(24), fill=T.TEXT_DIM + (255,), anchor="la")
        d.text(
            (MARGIN + CARD_PAD + 6, y + 64),
            f"企鹅物流里样本 ≥{min_times} 的关卡暂未记录该材料掉落。",
            font=lib.regular(15),
            fill=T.TEXT_FAINT + (255,),
            anchor="la",
        )
        return h

    best = rows[0]
    is_act = (best.stage_type or "").upper() == "ACTIVITY"
    h = 196
    _draw_card(d, MARGIN, y, INNER_W, h)

    # 卡片右上极淡语义色调微光（活动关淡暖橙，常驻关淡翡翠，增强主推卡片层次）
    wash_col = (255, 248, 241) if is_act else (244, 252, 248)
    wash = Image.new("RGBA", (INNER_W - 2, 108), (0, 0, 0, 0))
    wd = ImageDraw.Draw(wash)
    for row_i in range(108):
        a = int(round(190 * (1.0 - row_i / 107.0)))
        wd.line((0, row_i, INNER_W - 3, row_i), fill=wash_col + (a,))
    wmask = _round_mask((INNER_W - 2, 108), RADIUS - 1, aa=2)
    # 底部保留平直渐变，仅裁顶角圆角
    wmd = ImageDraw.Draw(wmask)
    wmd.rectangle((0, 40, INNER_W - 3, 107), fill=255)
    wash.putalpha(ImageChops.multiply(wash.split()[3], wmask))
    wmask.close()
    canvas.alpha_composite(wash, (MARGIN + 1, y + 1))
    wash.close()

    # 左侧状态色条（活动关暖橙，常驻关翠绿）
    stripe_color = EVENT if is_act else GOOD
    d.rounded_rectangle((MARGIN, y + 18, MARGIN + 5, y + h - 18), radius=2, fill=stripe_color + (255,))

    left_x = MARGIN + CARD_PAD + 6

    # 右侧期望理智高亮 KPI 盒（先布局，便于左侧活动名精确截断防重叠）
    box_w, box_h = 248, 84
    box_x = WIDTH - MARGIN - CARD_PAD - box_w
    box_y = y + 18
    d.rounded_rectangle(
        (box_x, box_y, box_x + box_w, box_y + box_h),
        radius=12,
        fill=GOOD_BG + (255,),
        outline=GOOD_BD + (255,),
        width=1,
    )
    d.text((box_x + box_w / 2, box_y + 21), "单件期望理智", font=lib.bold(12), fill=GOOD_TEXT + (255,), anchor="mm")
    ap_str = f"{best.ap_per_unit:.1f}"
    unit_str = "理智 / 个"
    f_ap = lib.title(32)
    f_unit = lib.bold(13)
    ap_w = f_ap.getlength(ap_str)
    u_w = f_unit.getlength(unit_str)
    total_w = ap_w + 7 + u_w
    sx = box_x + (box_w - total_w) / 2
    d.text((sx, box_y + 68), ap_str, font=f_ap, fill=GOOD + (255,), anchor="ls")
    d.text((sx + ap_w + 7, box_y + 67), unit_str, font=f_unit, fill=GOOD_TEXT + (255,), anchor="ls")

    # 左侧顶部徽章行
    f_tag = lib.bold(12)
    px = left_x
    py = y + 20
    px += _pill(d, px, py, "最优推荐", f_tag, fill=GOOD, fg=(255, 255, 255), height=24, pad=11) + 8
    if is_act:
        px += _pill(d, px, py, "当期活动关", f_tag, fill=EVENT_BG, fg=EVENT, height=24, pad=11, outline=EVENT_BD) + 8
    else:
        px += _pill(d, px, py, "常驻关卡", lib.medium(12), fill=MID_BG, fg=MID, height=24, pad=11, outline=MID_BD) + 8
    if best.bonus >= 0.15:
        _pill(d, px, py, "副产物优", f_tag, fill=BONUS_BG, fg=BONUS, height=24, pad=10, outline=BONUS_BD)

    # 左侧主推关卡代号 + 真实活动/章节名
    max_title_w = max(180.0, float(box_x - 22 - left_x))
    f_code = lib.title(38)
    f_zone = lib.bold(21)
    code_clean = _clean_inline(best.code)
    zone_clean = _clean_inline(best.zone)
    code_disp = ellipsize(code_clean, f_code, min(max_title_w, 260.0) if zone_clean else max_title_w)
    d.text((left_x, y + 54), code_disp, font=f_code, fill=T.TEXT_STRONG + (255,), anchor="la")
    cw = f_code.getlength(code_disp)
    if zone_clean and (max_title_w - cw - 30) >= 64:
        sep_x = int(left_x + cw + 14)
        d.rounded_rectangle((sep_x, y + 64, sep_x + 2, y + 88), radius=1, fill=CARD_BORDER + (255,))
        zx = sep_x + 14
        z_max = max(60.0, float(box_x - 20 - zx))
        z_color = EVENT_TEXT if is_act else T.TEXT_DIM
        d.text((zx, y + 64), ellipsize(zone_clean, f_zone, z_max), font=f_zone, fill=z_color + (255,), anchor="la")

    # 下半区：4 格结构化战术指标卡片
    tile_y = y + 116
    tile_h = 62
    tile_gap = 12
    grid_w = WIDTH - MARGIN - CARD_PAD - left_x
    tile_w = (grid_w - tile_gap * 3) // 4
    rem = grid_w - tile_w * 4 - tile_gap * 3

    stage_rel_val = f"{best.stage_rel * 100:.0f}%" if best.stage_rel is not None else "—"
    stage_rel_col = _eff_color(best.stage_rel) if best.stage_rel is not None else T.TEXT_FAINT
    stage_rel_sub = "副产物优" if best.bonus >= 0.15 else ("含副产物" if best.stage_rel is not None else "暂缺")

    tiles = [
        ("单次消耗", str(best.ap_cost), "理智", T.TEXT_STRONG),
        ("单次期望掉率", f"{best.per_run * 100:.1f}%", "/ 次", GOOD),
        ("关卡综合效率", stage_rel_val, stage_rel_sub, stage_rel_col),
        ("企鹅统计样本", fmt_times(best.times), "次", T.TEXT_STRONG),
    ]
    f_tl = lib.regular(12)
    f_tv = lib.title(21)
    f_ts = lib.regular(12)

    tx = left_x
    for idx, (label, val, unit, col) in enumerate(tiles):
        tw = tile_w + (rem if idx == 3 else 0)
        d.rounded_rectangle(
            (tx, tile_y, tx + tw, tile_y + tile_h),
            radius=10,
            fill=SUB_BG + (255,),
            outline=SUB_BORDER + (255,),
            width=1,
        )
        d.text((tx + 14, tile_y + 11), label, font=f_tl, fill=T.TEXT_FAINT + (255,), anchor="la")
        d.text((tx + 14, tile_y + 52), val, font=f_tv, fill=col + (255,), anchor="ls")
        vw = f_tv.getlength(val)
        if unit:
            unit_col = BONUS if (idx == 2 and best.bonus >= 0.15) else T.TEXT_FAINT
            d.text((tx + 14 + vw + 6, tile_y + 51), unit, font=f_ts, fill=unit_col + (255,), anchor="ls")
        tx += tw + tile_gap

    return h


def render_drop(item_name: str, rows: Sequence[DropRow], *, rarity: int = 0,
                value_ap: float = 0.0, item_value: float = 0.0,
                min_times: int = 30, include_event: bool = False,
                assets=None, note: str = "") -> Image.Image:
    """画出材料刷取推荐卡片（统一罗德岛战术档案风 v2）。"""
    del item_value  # 保留参数签名兼容
    lib = T.fonts()
    f_code = lib.get(19, 700)
    f_zone = lib.get(12, 500)
    f_zone_dim = lib.get(12, 400)
    f_num = lib.get(16, 600)
    f_num_b = lib.get(17, 700)
    f_head = lib.get(12, 600)
    f_badge = lib.get(11, 700)
    f_badge_sm = lib.get(10, 700)
    f_rank = lib.get(15, 700)
    f_legend = lib.get(12, 400)

    safe_rarity = max(0, min(6, _safe_int(rarity, 0)))
    value_ap = _safe_float(value_ap, 0.0)
    accent = RARITY_ACCENT.get(safe_rarity, GOOD)
    hero = _render_hero(item_name, safe_rarity, value_ap, accent, include_event, assets)

    spotlight_h = 196 if rows else 108
    table_note_h = 36
    footer_h = 38
    max_rows = max(
        1,
        (
            _MAX_CANVAS_H
            - MARGIN * 2
            - hero.height
            - spotlight_h
            - footer_h
            - CARD_GAP * 3
            - CARD_PAD * 2
            - 36
            - TABLE_HEAD
            - table_note_h
        )
        // ROW_H,
    )
    rows = list(rows[:max_rows])
    rows_h = ROW_H * len(rows) if rows else 68
    table_card_h = CARD_PAD + 36 + TABLE_HEAD + rows_h + table_note_h + CARD_PAD - 6
    total = min(
        _MAX_CANVAS_H,
        MARGIN + hero.height + CARD_GAP + spotlight_h + CARD_GAP + table_card_h + CARD_GAP + footer_h + MARGIN,
    )

    canvas = Image.new("RGBA", (WIDTH, total), PAGE_BG + (255,))
    d = ImageDraw.Draw(canvas, "RGBA")
    y = MARGIN

    # ---- 1. Hero 顶栏
    d.rounded_rectangle((MARGIN - 1, y + 4, MARGIN + INNER_W + 1, y + hero.height + 4), radius=RADIUS + 1, fill=SHADOW_OUTER + (255,))
    d.rounded_rectangle((MARGIN, y + 2, MARGIN + INNER_W, y + hero.height + 2), radius=RADIUS, fill=SHADOW_INNER + (255,))
    canvas.alpha_composite(hero, (MARGIN, y))
    y += hero.height + CARD_GAP

    # ---- 2. #1 最优推荐聚光灯卡
    y += _draw_spotlight(canvas, d, y, rows, min_times) + CARD_GAP

    # ---- 3. 候选关卡对比卡
    _draw_card(d, MARGIN, y, INNER_W, table_card_h)
    ty = y + CARD_PAD
    hint = (f"共 {len(rows)} 关 · " if rows else "") + ("按材料效率降序" if value_ap > 0 else "按掉率降序（缺估值）")
    _card_header(d, MARGIN + CARD_PAD, ty, "候选关卡明细", accent, hint)

    # 卡片右上简洁图例
    if value_ap > 0:
        leg_items = (
            (GOOD, "≥85% 推荐"),
            (MID, "60–84% 可选"),
            (LOW, "<60% 偏低"),
        )
        rx = WIDTH - MARGIN - CARD_PAD
        for col, txt in reversed(leg_items):
            tw = f_legend.getlength(txt)
            rx -= int(math.ceil(tw))
            d.text((rx, ty + 13), txt, font=f_legend, fill=T.TEXT_FAINT + (255,), anchor="lm")
            rx -= 12
            d.ellipse((rx, ty + 9, rx + 7, ty + 16), fill=col + (255,))
            rx -= 16
    ty += 36

    inner_w = INNER_W - CARD_PAD * 2  # 984
    c_rank = 50
    c_stage = 266
    c_ap = 66
    c_drop = 92
    c_exp = 108
    c_eff = 256
    c_total = inner_w - c_rank - c_stage - c_ap - c_drop - c_exp - c_eff  # 146

    hx = MARGIN + CARD_PAD
    x_stage = hx + c_rank
    x_ap = x_stage + c_stage
    x_drop = x_ap + c_ap
    x_exp = x_drop + c_drop
    x_eff = x_exp + c_exp
    x_total = x_eff + c_eff

    # 表头条
    d.rounded_rectangle((hx - 6, ty, WIDTH - MARGIN - CARD_PAD + 6, ty + 32), radius=8, fill=SUB_BG + (255,))
    d.text((hx + 21, ty + 16), "#", font=f_head, fill=T.TEXT_FAINT + (255,), anchor="mm")
    d.text((x_stage, ty + 16), "关卡 / 章节", font=f_head, fill=T.TEXT_DIM + (255,), anchor="lm")
    d.text((x_ap + c_ap // 2, ty + 16), "理智", font=f_head, fill=T.TEXT_DIM + (255,), anchor="mm")
    d.text((x_drop + c_drop - 18, ty + 16), "掉率", font=f_head, fill=T.TEXT_DIM + (255,), anchor="rm")
    d.text((x_exp + c_exp - 18, ty + 16), "期望理智/个", font=f_head, fill=T.TEXT_DIM + (255,), anchor="rm")
    d.text((x_eff + 8, ty + 16), "材料效率", font=f_head, fill=T.TEXT_DIM + (255,), anchor="lm")
    d.text((x_total + 12, ty + 16), "关卡综合", font=f_head, fill=T.TEXT_DIM + (255,), anchor="lm")
    ty += TABLE_HEAD

    if not rows:
        d.text(
            (WIDTH // 2, ty + 32),
            "暂无满足样本门槛的候选关卡",
            font=lib.regular(14),
            fill=T.TEXT_FAINT + (255,),
            anchor="mm",
        )
        ty += 68
    else:
        for i, row in enumerate(rows, 1):
            row_mid_y = ty + ROW_H // 2 - 1
            is_act = (row.stage_type or "").upper() == "ACTIVITY"
            if i == 1:
                d.rounded_rectangle(
                    (hx - 6, ty + 2, WIDTH - MARGIN - CARD_PAD + 6, ty + ROW_H - 4),
                    radius=11,
                    fill=HI_ROW_BG + (255,),
                    outline=HI_ROW_BD + (255,),
                    width=1,
                )

            # 排名徽章（30×30 圆角方块）
            bx = hx + 6
            by = row_mid_y - 15
            if i == 1:
                d.rounded_rectangle((bx, by, bx + 30, by + 30), radius=8, fill=GOOD + (255,))
                d.text((bx + 15, by + 15), "1", font=f_rank, fill=(255, 255, 255, 255), anchor="mm")
            elif i <= 3:
                d.rounded_rectangle(
                    (bx, by, bx + 30, by + 30),
                    radius=8,
                    fill=MID_BG + (255,),
                    outline=MID_BD + (255,),
                    width=1,
                )
                d.text((bx + 15, by + 15), str(i), font=f_rank, fill=MID + (255,), anchor="mm")
            else:
                d.rounded_rectangle((bx, by, bx + 30, by + 30), radius=8, fill=(242, 245, 250, 255))
                d.text((bx + 15, by + 15), str(i), font=lib.medium(14), fill=T.TEXT_DIM + (255,), anchor="mm")

            # 关卡代号 + 活动角标 + 真实活动/章节名与样本量
            stage_max_w = float(c_stage - 14)
            code_clean = _clean_inline(row.code)
            badge_reserve = 48.0 if is_act else 0.0
            code_disp = ellipsize(code_clean, f_code, max(64.0, stage_max_w - badge_reserve))
            d.text((x_stage, ty + 13), code_disp, font=f_code, fill=T.TEXT_STRONG + (255,), anchor="la")
            if is_act:
                code_w = int(math.ceil(f_code.getlength(code_disp)))
                _pill(
                    d,
                    x_stage + code_w + 8,
                    ty + 14,
                    "活动",
                    f_badge,
                    fill=EVENT_BG,
                    fg=EVENT,
                    height=20,
                    pad=7,
                    outline=EVENT_BD,
                )

            zone_clean = _clean_inline(row.zone)
            sample_txt = f"样本 {fmt_times(row.times)}"
            if zone_clean:
                sep_txt = " · "
                tail_txt = sep_txt + sample_txt
                tail_w = f_zone_dim.getlength(tail_txt)
                z_max = max(56.0, stage_max_w - tail_w)
                z_disp = ellipsize(zone_clean, f_zone, z_max)
                z_col = EVENT_TEXT if is_act else T.TEXT_DIM
                d.text((x_stage, ty + 41), z_disp, font=f_zone, fill=z_col + (255,), anchor="la")
                zw = f_zone.getlength(z_disp)
                d.text((x_stage + zw, ty + 41), tail_txt, font=f_zone_dim, fill=T.TEXT_FAINT + (255,), anchor="la")
            else:
                d.text((x_stage, ty + 41), sample_txt, font=f_zone_dim, fill=T.TEXT_FAINT + (255,), anchor="la")

            # 理智 / 掉率 / 期望理智
            d.text((x_ap + c_ap // 2, row_mid_y), str(row.ap_cost), font=f_num, fill=T.TEXT + (255,), anchor="mm")
            d.text(
                (x_drop + c_drop - 18, row_mid_y),
                f"{row.per_run * 100:.1f}%",
                font=f_num,
                fill=T.TEXT + (255,),
                anchor="rm",
            )
            exp_col = GOOD if i == 1 else (T.TEXT_STRONG if i <= 3 else T.TEXT)
            d.text(
                (x_exp + c_exp - 18, row_mid_y),
                f"{row.ap_per_unit:.1f}",
                font=f_num_b if i <= 3 else f_num,
                fill=exp_col + (255,),
                anchor="rm",
            )

            # 材料效率渐变进度条 + 百分比
            rel = row.target_rel
            bar_x = x_eff + 8
            bar_w = max(60, c_eff - 80)
            if value_ap > 0:
                c_l, c_r = _eff_grad(rel)
                _gradient_bar(canvas, d, bar_x, row_mid_y - 5, bar_w, 10, rel, c_l, c_r)
                d.text(
                    (x_eff + c_eff - 12, row_mid_y),
                    f"{rel * 100:.0f}%",
                    font=f_num_b,
                    fill=_eff_color(rel) + (255,),
                    anchor="rm",
                )
            else:
                d.text((bar_x, row_mid_y), "—", font=f_num, fill=T.TEXT_FAINT + (255,), anchor="lm")

            # 关卡综合百分比 + 副产物优角标 + 精巧副进度条
            tx_tot = x_total + 12
            mini_w = max(60, c_total - 20)
            if row.stage_rel is not None:
                srel = row.stage_rel
                tcol = _eff_color(srel)
                pct_str = f"{srel * 100:.0f}%"
                d.text((tx_tot, ty + 22), pct_str, font=f_num, fill=tcol + (255,), anchor="lm")
                if row.bonus >= 0.15:
                    pw = int(math.ceil(f_num.getlength(pct_str)))
                    _pill(
                        d,
                        tx_tot + pw + 7,
                        ty + 13,
                        "副产物优",
                        f_badge_sm,
                        fill=BONUS_BG,
                        fg=BONUS,
                        height=19,
                        pad=6,
                        outline=BONUS_BD,
                    )
                    _gradient_bar(canvas, d, tx_tot, ty + 43, mini_w, 5, srel, BONUS_LIGHT, BONUS)
                else:
                    c_l, c_r = _eff_grad(srel)
                    _gradient_bar(canvas, d, tx_tot, ty + 43, mini_w, 5, srel, c_l, c_r)
            else:
                d.text((tx_tot, row_mid_y), "—", font=f_num, fill=T.TEXT_FAINT + (255,), anchor="lm")

            ty += ROW_H
            if i < len(rows) and i > 1:
                d.line((x_stage, ty - 2, WIDTH - MARGIN - CARD_PAD, ty - 2), fill=ROW_DIVIDER + (255,), width=1)

    # 表底说明条（置于表格下方，清晰解释相对值与「副产物优」含义）
    note_y = ty + 8
    d.line((hx, note_y, WIDTH - MARGIN - CARD_PAD, note_y), fill=ROW_DIVIDER + (255,), width=1)
    caption = (
        "注：材料效率以最优关卡为 100%，关卡综合（含副产物）以当前所列最高关卡为 100%；「副产物优」表示该关综合收益显著高于单材料效率。"
        if value_ap > 0
        else "注：一图流暂无该材料理智估值，按单次掉率降序排列；关卡综合（含副产物）以当前所列最高关卡为 100%。"
    )
    d.text(
        (hx, note_y + 18),
        ellipsize(caption, f_legend, float(inner_w)),
        font=f_legend,
        fill=T.TEXT_FAINT + (255,),
        anchor="lm",
    )

    y += table_card_h + CARD_GAP

    # ---- 4. 统一页脚条
    d.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + footer_h), radius=10, fill=(226, 231, 240, 255))
    ff = lib.regular(12)
    left_txt = _clean_inline(note) or "数据来源：企鹅物流（penguin-stats.cn）× 一图流（ark.yituliu.cn）"
    right_txt = f"样本阈值 ≥{min_times}  ·  " + ("含当期活动关" if include_event else "不含活动关")
    d.text((MARGIN + 16, y + footer_h / 2), left_txt, font=ff, fill=T.TEXT_DIM + (255,), anchor="lm")
    d.text((WIDTH - MARGIN - 16, y + footer_h / 2), right_txt, font=ff, fill=T.TEXT_DIM + (255,), anchor="rm")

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
