"""干员卡渲染器：把 :class:`arkmaster.model.Operator` 画成明日方舟风格的信息卡。

版式参考 bilibili 泰拉旅社式干员卡（浅色紫白主题，双栏）：

* 左栏：立绘 / 属性 / 天赋 / 后勤技能 / 精英化材料 / 技能专精材料
* 右栏：技能（等级7 + 专精1/2/3）/ 模组 / 页脚

渲染采用"先排版后绘制"的两段式：每个卡片先 ``layout(w)`` 得到操作列表与高度，
再统一 ``paint``，因此卡片高度可以随内容自适应，双栏也能各自独立累积。
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

from . import theme as T
from .textutil import (
    clean_desc,
    draw_lines,
    ellipsize,
    highlight_numbers,
    runs_width,
    split_note_lines,
    wrap_plain,
    wrap_runs,
)

# ------------------------------------------------------------------ 常量

WIDTH = 1080
MARGIN = 22
COL_GAP = 18
COL_W = (WIDTH - 2 * MARGIN - COL_GAP) // 2   # 500

CARD_PAD = 22
CARD_RADIUS = 14
CARD_GAP = 14

TITLE_SIZE = 26
BODY = 15
SMALL = 13
TINY = 12

Color = Tuple[int, int, int]
Rect = Tuple[int, int, int, int]


class Assets:
    """资源提供者：返回 PIL 图片或 None（此时渲染占位图形）。"""

    def portrait(self, char_id: str, name: str = "") -> Optional[Image.Image]:
        return None

    def icon(self, kind: str, name: str) -> Optional[Image.Image]:
        return None


# ------------------------------------------------------------------ 绘制原语
# 操作元组：(kind, ...) —— 见 _paint 中的分派


def _round_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return m


def _roundify(img: Image.Image, radius: int) -> Image.Image:
    img = img.convert("RGBA")
    img.putalpha(_round_mask(img.size, radius))
    return img


def _fit(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    w, h = img.size
    scale = min(box_w / w, box_h / h)
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)


def _paint(base: Image.Image, draw: ImageDraw.ImageDraw, ops: Sequence[tuple], ox: int, oy: int) -> None:
    for op in ops:
        kind = op[0]
        if kind == "text":
            _, x, y, text, font, color = op
            draw.text((ox + x, oy + y), text, font=font, fill=color, anchor="la")
        elif kind == "ctext":
            _, x, y, text, font, color = op
            draw.text((ox + x, oy + y), text, font=font, fill=color, anchor="ma")
        elif kind == "rtext":
            _, x, y, text, font, color = op
            draw.text((ox + x, oy + y), text, font=font, fill=color, anchor="ra")
        elif kind == "lines":
            _, x, y, lines, font, lh = op
            draw_lines(draw, ox + x, oy + y, lines, font, lh)
        elif kind == "rect":
            _, x, y, w, h, radius, fill, outline, width = op
            draw.rounded_rectangle(
                (ox + x, oy + y, ox + x + w, oy + y + h),
                radius=radius,
                fill=fill,
                outline=outline,
                width=width,
            )
        elif kind == "line":
            _, x1, y1, x2, y2, color, width = op
            draw.line((ox + x1, oy + y1, ox + x2, oy + y2), fill=color, width=width)
        elif kind == "ellipse":
            _, x, y, w, h, fill, outline, width = op
            draw.ellipse((ox + x, oy + y, ox + x + w, oy + y + h), fill=fill, outline=outline, width=width)
        elif kind == "image":
            _, x, y, img = op
            base.alpha_composite(img, (int(ox + x), int(oy + y)))


# ------------------------------------------------------------------ 卡片基类


class Card:
    """一张圆角白卡，内部自上而下排布内容。"""

    def __init__(self, title: str = "", pad: int = CARD_PAD, radius: int = CARD_RADIUS) -> None:
        self.title = title
        self.pad = pad
        self.radius = radius
        self.ops: List[tuple] = []
        self.height = 0

    # ---- 子类实现：在坐标系 (x=pad, y=内容起点) 下追加操作，返回内容高度
    def build(self, width: int, assets: Assets) -> int:
        raise NotImplementedError

    def layout(self, width: int, assets: Assets) -> int:
        self.ops = []
        content = self.build(width, assets)
        self.height = content + self.pad * 2
        # 底板必须最先画，否则会盖住卡片内容
        self.ops.insert(0, ("rect", 0, 0, width, self.height, self.radius, T.CARD_BG, T.CARD_BORDER, 1))
        return self.height

    def paint(self, base: Image.Image, draw: ImageDraw.ImageDraw, x: int, y: int) -> None:
        _paint(base, draw, self.ops, x, y)

    # ---- 内部工具
    def _title_block(self, width: int, text: str, sub: str = "") -> int:
        """绘制小节标题，返回占用的高度。"""
        f = T.fonts().title(TITLE_SIZE)
        self.ops.append(("text", self.pad, 0, text, f, T.TITLE))
        h = int(TITLE_SIZE * 1.5)
        if sub:
            fs = T.fonts().regular(SMALL)
            self.ops.append(
                ("text", self.pad + f.getlength(text) + 10, int(TITLE_SIZE * 0.62), sub, fs, T.TEXT_FAINT)
            )
        return h + 6


def _section_title_ops(card: Card, width: int, text: str, sub: str = "") -> int:
    return card._title_block(width, text, sub)


# ------------------------------------------------------------------ 小部件


def _pill(card: Card, x_right: float, y: float, text: str, bg: Color, fg: Color) -> float:
    """在 x_right（右边界）处向左绘制一个胶囊标签，返回其宽度。"""
    f = T.fonts().medium(SMALL)
    tw = f.getlength(text)
    w = tw + 20
    h = 24
    left = x_right - w
    card.ops.append(("rect", left, y, w, h, h // 2, bg, None, 0))
    card.ops.append(("ctext", left + w / 2, y + (h - SMALL * 1.42) / 2, text, f, fg))
    return w


def _divider(card: Card, y: float, width: int, inset: float = 0, color: Color = T.DIVIDER) -> None:
    card.ops.append(("line", card.pad + inset, y, card.pad + width - inset, y, color, 1))


def _kv_grid(
    card: Card,
    y: int,
    width: int,
    items: Sequence[Tuple[str, str]],
    per_row: int = 4,
    row_h: int = 46,
) -> int:
    """标签在上、数值在下的信息格子。"""
    inner = width - card.pad * 2
    cell = inner / per_row
    fl = T.fonts().regular(TINY)
    fv = T.fonts().bold(15)
    for i, (label, value) in enumerate(items):
        if not value:
            continue
        r, c = divmod(i, per_row)
        x = card.pad + c * cell
        yy = y + r * row_h
        card.ops.append(("text", x, yy, label, fl, T.TEXT_FAINT))
        card.ops.append(("text", x, yy + 17, ellipsize(value, fv, cell - 6), fv, T.TEXT))
    rows = (len(items) + per_row - 1) // per_row
    return rows * row_h


# ------------------------------------------------------------------ 立绘卡


class PortraitCard(Card):
    def __init__(self, op) -> None:
        super().__init__("")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        inner_w = width - self.pad * 2
        box_h = 600
        img = assets.portrait(op.char_id, op.name)
        y = 0
        if img is not None:
            fitted = _fit(img.convert("RGBA"), inner_w, box_h)
            canvas = Image.new("RGBA", (inner_w, box_h), T.CARD_BG + (255,))
            canvas.alpha_composite(fitted, ((inner_w - fitted.width) // 2, box_h - fitted.height))
            canvas = _roundify(canvas, 10)
            self.ops.append(("image", self.pad, y, canvas))
        else:
            self.ops.append(("rect", self.pad, y, inner_w, box_h, 10, (247, 248, 251), None, 0))
            f = T.fonts().title(64)
            self.ops.append(("ctext", self.pad + inner_w / 2, y + box_h / 2 - 50, op.name, f, (225, 228, 234)))
        y += box_h

        # 姓名黑底斜切标签（压在立绘左下角）
        fname = T.fonts().title(38)
        tw = fname.getlength(op.name)
        bw = min(inner_w - 16, tw + 46)
        bh = 58
        bx, by = self.pad + 6, y - bh - 10
        skew = 12
        mask = Image.new("L", (int(bw), bh), 0)
        ImageDraw.Draw(mask).polygon(
            [(0, bh), (bw - skew, bh), (bw, 0), (skew, 0)], fill=255
        )
        plate = Image.new("RGBA", (int(bw), bh), T.BANNER_BG + (255,))
        plate.putalpha(mask)
        self.ops.append(("image", bx, by, plate))
        self.ops.append(("text", bx + 24, by + 12, ellipsize(op.name, fname, bw - 44), fname, T.BANNER_TX))
        y += 12

        # 星级 / 职业 / 分支 / 位置
        stars = "★" * ((op.rarity or 0) + 1) if op.rarity is not None else ""
        f1 = T.fonts().bold(17)
        f2 = T.fonts().regular(14)
        rc = T.RARITY_COLORS.get((op.rarity or 0) + 1, T.TEXT_DIM)
        x = self.pad
        if stars:
            self.ops.append(("text", x, y, stars, f1, rc))
            x += f1.getlength(stars) + 10
        meta = " · ".join(p for p in [op.profession, op.branch] if p)
        if meta:
            self.ops.append(("text", x, y + 1, meta, f2, T.TEXT_DIM))
            x += f2.getlength(meta) + 10
        if op.position:
            self.ops.append(("text", x, y + 1, op.position, f2, T.TEXT_FAINT))
        y += 26
        if op.name_en:
            fe = T.fonts().regular(TINY)
            self.ops.append(("text", self.pad, y, op.name_en.upper(), fe, T.TEXT_FAINT))
            y += 20
        return y


# ------------------------------------------------------------------ 属性卡


class StatCard(Card):
    def __init__(self, op) -> None:
        super().__init__("属性")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = _section_title_ops(self, width, "属性")

        info = [
            ("职业", op.profession),
            ("分支", op.branch),
            ("位置", op.position),
            ("标签", " / ".join(op.tags) if op.tags else ""),
            ("再部署", op.redeploy),
            ("部署费用", op.cost),
            ("阻挡数", op.block),
            ("攻击间隔", op.atk_interval),
        ]
        info = [(k, v) for k, v in info if v]
        y += _kv_grid(self, y, width, info, per_row=4, row_h=44)

        if op.trait:
            f = T.fonts().regular(SMALL)
            lines = wrap_runs(
                highlight_numbers(op.trait, T.TEXT_DIM, T.BLUE),
                f,
                width - self.pad * 2 - 40,
            )
            self.ops.append(("text", self.pad, y + 2, "特性", T.fonts().bold(SMALL), T.TEXT_FAINT))
            self.ops.append(("lines", self.pad + 40, y, lines, f, int(SMALL * 1.6)))
            y += len(lines) * int(SMALL * 1.6) + 8

        y += 4
        _divider(self, y, width)
        y += 12

        # ---- 面板数值表
        fr = T.fonts()
        fh = fr.medium(TINY + 1)
        fnum = fr.bold(16)
        flabel = fr.medium(14)
        inner = width - self.pad * 2
        label_w = 92
        col_w = (inner - label_w) / 4.0
        heads = ["生命上限", "攻击", "防御", "法术抗性"]
        for i, h in enumerate(heads):
            cx = self.pad + label_w + col_w * i + col_w / 2
            self.ops.append(("ctext", cx, y, h, fh, T.TEXT_DIM))
        y += 26
        for key, label in (("e0", "精英0满级"), ("e1", "精英1满级"), ("e2", "精英2满级")):
            blk = op.elite.get(key)
            if blk is None:
                continue
            self.ops.append(("text", self.pad, y, label, flabel, T.TEXT_DIM))
            vals = [blk.hp, blk.atk, blk.defense, blk.res]
            for i, v in enumerate(vals):
                cx = self.pad + label_w + col_w * i + col_w / 2
                self.ops.append(("ctext", cx, y, str(v), fnum, T.TEXT))
            y += 28
        if any(op.trust.values()):
            self.ops.append(("text", self.pad, y, "信赖加成", flabel, T.TEXT_DIM))
            vals = [op.trust.get("hp", 0), op.trust.get("atk", 0), op.trust.get("def", 0)]
            for i, v in enumerate(vals):
                cx = self.pad + label_w + col_w * i + col_w / 2
                txt = f"+{v}" if v else "—"
                self.ops.append(("ctext", cx, y, txt, fnum, T.BLUE if v else T.TEXT_FAINT))
            y += 28

        if op.potentials:
            f = T.fonts().regular(SMALL)
            runs = [("潜能 ", T.TEXT_FAINT)]
            for i, p in enumerate(op.potentials):
                runs.append((str(i + 1) + ".", T.TEXT_FAINT))
                runs.append((p + ("　" if i < len(op.potentials) - 1 else ""), T.TEXT_DIM))
            lines = wrap_runs(runs, f, inner)
            y += 4
            self.ops.append(("lines", self.pad, y, lines, f, int(SMALL * 1.62)))
            y += len(lines) * int(SMALL * 1.62)
        return y


# ------------------------------------------------------------------ 天赋卡


class TalentCard(Card):
    def __init__(self, op) -> None:
        super().__init__("天赋")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = _section_title_ops(self, width, "天赋")
        if not op.talents:
            f = T.fonts().regular(BODY)
            self.ops.append(("text", self.pad, y, "（暂无天赋数据）", f, T.TEXT_FAINT))
            return y + 26

        inner = width - self.pad * 2
        name_w = 118
        desc_w = inner - name_w

        fn = T.fonts().bold(15)
        fc = T.fonts().regular(TINY)
        fd = T.fonts().regular(14)
        lh = int(14 * 1.62)

        rows = op.talents
        prev_group = None
        for idx, t in enumerate(rows):
            first_of_group = t.group != prev_group
            cond = t.condition or ""
            cond_txt = f"{t.group} · {cond}" if first_of_group and t.group else cond
            prev_group = t.group
            runs: List[Tuple[str, Color]] = []
            for seg, note in split_note_lines(t.desc):
                runs.extend(highlight_numbers(seg, T.TEXT, T.BLUE))
                runs.append(("\n", T.TEXT))
            if runs and runs[-1][0] == "\n":
                runs.pop()
            lines = wrap_runs(runs, fd, desc_w)
            h = max(len(lines) * lh, 34)
            if idx > 0:
                _divider(self, y - 6, width)
            self.ops.append(("text", self.pad, y, ellipsize(t.name, fn, name_w - 8), fn, T.ACCENT))
            self.ops.append(("text", self.pad, y + 20, ellipsize(cond_txt, fc, name_w - 4), fc, T.TEXT_FAINT))
            self.ops.append(("lines", self.pad + name_w, y, lines, fd, lh))
            y += h + 14
        return y - 4


# ------------------------------------------------------------------ 后勤技能卡


class BaseSkillCard(Card):
    def __init__(self, op) -> None:
        super().__init__("后勤技能")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = _section_title_ops(self, width, "后勤技能")
        if not op.base_skills:
            self.ops.append(("text", self.pad, y, "（暂无后勤技能）", T.fonts().regular(BODY), T.TEXT_FAINT))
            return y + 26
        inner = width - self.pad * 2
        icon_w = 40
        name_w = 92
        desc_w = inner - icon_w - name_w - 10
        fn = T.fonts().bold(15)
        fs = T.fonts().regular(TINY)
        fd = T.fonts().regular(14)
        lh = int(14 * 1.62)
        for idx, bs in enumerate(op.base_skills):
            if idx > 0:
                _divider(self, y - 6, width)
            icon = assets.icon("build_skill", bs.icon_id)
            if icon is not None:
                self.ops.append(("image", self.pad, y, _roundify(_fit(icon.convert("RGBA"), 32, 32), 6)))
            else:
                self.ops.append(("ellipse", self.pad + 2, y + 2, 28, 28, (238, 241, 245), None, 0))
            x = self.pad + icon_w
            self.ops.append(("text", x, y, ellipsize(bs.name, fn, name_w - 6), fn, T.TEXT_STRONG))
            cond = bs.stage or ""
            self.ops.append(("text", x, y + 20, cond, fs, T.TEXT_FAINT))
            runs = highlight_numbers(bs.desc, T.TEXT, T.BLUE)
            lines = wrap_runs(runs, fd, desc_w)
            self.ops.append(("lines", x + name_w, y, lines, fd, lh))
            y += max(len(lines) * lh, 34) + 14
        return y - 4


# ------------------------------------------------------------------ 材料图标行


def _icon_row(
    card: Card,
    x: int,
    y: int,
    items: Sequence[Tuple[str, str]],
    assets: Assets,
    size: int = 50,
    gap: int = 8,
    per_row: int = 8,
) -> int:
    """画一排材料图标（右下角带数量角标），返回总高度。"""
    fq = T.fonts().bold(TINY)
    n = 0
    for i, (name, qty) in enumerate(items):
        r, c = divmod(i, per_row)
        ix = x + c * (size + gap)
        iy = y + r * (size + 16 + gap)
        img = assets.icon("item", name)
        if img is not None:
            card.ops.append(("image", ix, iy, _roundify(_fit(img.convert("RGBA"), size, size), 8)))
        else:
            card.ops.append(("rect", ix, iy, size, size, 8, (240, 242, 246), None, 0))
            f = T.fonts().medium(11)
            txt = name[:2]
            card.ops.append(("ctext", ix + size / 2, iy + size / 2 - 7, txt, f, (150, 157, 168)))
        qt = str(qty)
        tw = fq.getlength(qt) + 10
        card.ops.append(("rect", ix + size - tw + 2, iy + size - 15, tw, 15, 4, (40, 44, 52), None, 0))
        card.ops.append(("text", ix + size - tw + 7, iy + size - 16, qt, fq, (255, 255, 255)))
        n += 1
    rows = (len(items) + per_row - 1) // per_row if items else 1
    return rows * (size + 16 + gap)


class EliteMaterialCard(Card):
    def __init__(self, op) -> None:
        super().__init__("精英化材料")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = _section_title_ops(self, width, "精英化材料")
        label_w = 52
        for idx, (key, label) in enumerate((("精1", "精一"), ("精2", "精二"), ("精0", "精零"))):
            mats = op.elite_materials.get(key) or []
            if not mats:
                continue
            self.ops.append(("text", self.pad, y + 16, label, T.fonts().medium(SMALL), T.TEXT_FAINT))
            items = [(m.name, m.qty) for m in mats]
            h = _icon_row(self, self.pad + label_w, y, items, assets, size=50, gap=8, per_row=7)
            y += h + 8
        return y


class SkillMaterialCard(Card):
    def __init__(self, op) -> None:
        super().__init__("技能专精材料")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = _section_title_ops(self, width, "技能专精材料")
        inner = width - self.pad * 2
        cols = [s for s in op.skills if s.mastery_materials]
        if not cols:
            self.ops.append(("text", self.pad, y, "（暂无专精材料数据）", T.fonts().regular(BODY), T.TEXT_FAINT))
            return y + 26
        n = len(cols)
        col_w = inner // n
        icon = 42
        gap = 6
        per_row = max(1, (col_w - 8) // (icon + gap))
        fs = T.fonts().bold(14)
        head_y = y
        bottom = y
        for ci, sk in enumerate(cols):
            x0 = self.pad + ci * col_w
            self.ops.append(("ctext", x0 + col_w / 2 - 6, head_y, ellipsize(sk.name, fs, col_w - 20), fs, T.TEXT_STRONG))
            yy = head_y + 26
            items: List[Tuple[str, str]] = []
            for stage in sk.mastery_materials:
                for m in stage:
                    items.append((m.name, m.qty))
            for i, (name, qty) in enumerate(items):
                r, c = divmod(i, per_row)
                ix = x0 + 4 + c * (icon + gap)
                iy = yy + r * (icon + 14 + gap)
                img = assets.icon("item", name)
                if img is not None:
                    self.ops.append(("image", ix, iy, _roundify(_fit(img.convert("RGBA"), icon, icon), 7)))
                else:
                    self.ops.append(("rect", ix, iy, icon, icon, 7, (240, 242, 246), None, 0))
                    self.ops.append(
                        ("ctext", ix + icon / 2, iy + icon / 2 - 6, name[:2], T.fonts().medium(10), (150, 157, 168))
                    )
                fq = T.fonts().bold(11)
                qt = str(qty)
                tw = fq.getlength(qt) + 8
                self.ops.append(("rect", ix + icon - tw + 2, iy + icon - 13, tw, 13, 4, (40, 44, 52), None, 0))
                self.ops.append(("text", ix + icon - tw + 6, iy + icon - 14, qt, fq, (255, 255, 255)))
            rows = (len(items) + per_row - 1) // per_row if items else 1
            ymax = yy + rows * (icon + 14 + gap)
            if ci < n - 1:
                self.ops.append(("line", x0 + col_w - 10, head_y + 2, x0 + col_w - 10, ymax - 6, T.DIVIDER, 1))
            bottom = max(bottom, ymax)
        return bottom


# ------------------------------------------------------------------ 技能卡


class SkillCard(Card):
    def __init__(self, op) -> None:
        super().__init__("技能")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = 0
        if not op.skills:
            y = _section_title_ops(self, width, "技能")
            self.ops.append(("text", self.pad, y, "（暂无技能数据）", T.fonts().regular(BODY), T.TEXT_FAINT))
            return y + 26

        inner = width - self.pad * 2
        fn = T.fonts().title(23)
        for si, sk in enumerate(op.skills):
            if si > 0:
                _divider(self, y - 2, width, color=T.DIVIDER_STRONG)
                y += 16
            # 技能名 + 类型胶囊
            self.ops.append(("text", self.pad, y, sk.name, fn, T.TITLE))
            tx = self.pad + inner
            if sk.trigger_type:
                w = _pill(self, tx, y + 4, sk.trigger_type, T.GRAY_BG, T.GRAY_TX)
                tx -= w + 6
            if sk.sp_type:
                _pill(self, tx, y + 4, sk.sp_type, T.TEAL_BG, T.TEAL_TX)
            y += int(23 * 1.6) + 4
            _divider(self, y, width)
            y += 12

            fnum = T.fonts().bold(14)
            flab = T.fonts().regular(TINY)
            fd = T.fonts().regular(14)
            lh = int(14 * 1.62)
            stat_w = 84
            icon_size = 46
            label_w = 50
            desc_x = self.pad + label_w + icon_size + 10 + stat_w
            desc_w = inner - label_w - icon_size - 10 - stat_w

            for lv_key, (lv_top, lv_bot) in (
                ("7", ("等级", "7")),
                ("M1", ("专精", "1")),
                ("M2", ("专精", "2")),
                ("M3", ("专精", "3")),
            ):
                lv = sk.levels.get(lv_key)
                if lv is None:
                    continue
                x0 = self.pad
                fl = T.fonts().medium(SMALL)
                self.ops.append(("text", x0, y + 8, lv_top, fl, T.TEXT_DIM))
                fb = T.fonts().bold(19)
                self.ops.append(("text", x0, y + 24, lv_bot, fb, T.TEXT_STRONG))

                icon = assets.icon("skill", sk.name)
                ix = x0 + label_w
                if icon is not None:
                    self.ops.append(("image", ix, y + 2, _roundify(_fit(icon.convert("RGBA"), icon_size, icon_size), 8)))
                else:
                    self.ops.append(("rect", ix + 6, y + 8, 34, 34, 8, (238, 240, 245), None, 0))
                    self.ops.append(("ctext", ix + 23, y + 16, sk.name[:1], T.fonts().bold(16), (170, 176, 186)))

                sx = ix + icon_size + 10
                sy = y + 4
                # 用通用中文单字代替 ▶/⚡/◔：后两者多数中文字体缺字形会出豆腐块
                rows = [("初", "初始", lv.sp_init), ("耗", "消耗", lv.sp_cost)]
                if lv.duration:
                    rows.append(("续", "持续", lv.duration))
                for glyph, lab, val in rows:
                    self.ops.append(("text", sx, sy, glyph, T.fonts().regular(11), T.BLUE))
                    self.ops.append(("text", sx + 14, sy + 1, lab, flab, T.TEXT_DIM))
                    if val:
                        self.ops.append(("text", sx + 14 + flab.getlength(lab) + 4, sy, str(val), fnum, T.TEXT))
                    sy += 19

                # 描述（数值蓝色高亮，备注青色）
                runs: List[Tuple[str, Color]] = []
                for seg, note in split_note_lines(lv.desc):
                    if note:
                        runs.extend(highlight_numbers(seg, T.TEAL, T.TEAL))
                    else:
                        runs.extend(highlight_numbers(seg, T.TEXT, T.BLUE))
                    runs.append(("\n", T.TEXT))
                if runs and runs[-1][0] == "\n":
                    runs.pop()
                lines = wrap_runs(runs, fd, desc_w)
                self.ops.append(("lines", desc_x, y, lines, fd, lh))
                h = max(len(lines) * lh, sy - y + 4, 56)
                y += h + 12
        return y + 4


# ------------------------------------------------------------------ 模组卡


class ModuleCard(Card):
    def __init__(self, op) -> None:
        super().__init__("模组")
        self.op = op

    def build(self, width: int, assets: Assets) -> int:
        op = self.op
        y = _section_title_ops(self, width, "模组")
        mods = [m for m in op.modules if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)]
        if not mods:
            self.ops.append(("text", self.pad, y, "（该干员暂无可升级模组）", T.fonts().regular(BODY), T.TEXT_FAINT))
            return y + 26
        inner = width - self.pad * 2
        fn = T.fonts().bold(17)
        fd = T.fonts().regular(13)
        lh = int(13 * 1.6)
        for mi, m in enumerate(mods):
            if mi > 0:
                _divider(self, y - 4, width, color=T.DIVIDER_STRONG)
                y += 14
            self.ops.append(("text", self.pad, y, m.name, fn, T.ACCENT))
            tx = self.pad + inner
            if m.type_label:
                _pill(self, tx, y + 2, m.type_label, T.ACCENT_SOFT, (96, 84, 210))
            y += 26
            # 三级数值
            parts = []
            for field_name, label in (("hp", "生命"), ("atk", "攻击"), ("def", "防御"), ("res", "法抗")):
                vals = [s.get(field_name) for s in m.stage_stats]
                vals = [v for v in vals if v]
                if vals:
                    parts.append(f"{label} +" + " / +".join(vals))
            if parts:
                self.ops.append(("text", self.pad, y, " · ".join(parts), T.fonts().medium(13), T.TEXT))
                y += 22
            if m.unlock_level:
                stage = "精英2" if m.unlock_level > 50 else "精英1"
                lv = m.unlock_level - 50 if m.unlock_level > 50 else m.unlock_level
                self.ops.append(
                    ("text", self.pad, y, f"解锁条件 {stage} {lv} 级",
                     T.fonts().regular(TINY), T.TEXT_FAINT)
                )
                y += 20
            if m.trait:
                runs = highlight_numbers("特性追加：" + clean_desc(m.trait), T.TEXT_DIM, T.BLUE)
                lines = wrap_runs(runs, fd, inner)
                self.ops.append(("lines", self.pad, y, lines, fd, lh))
                y += len(lines) * lh + 4
            for ti, t in enumerate(m.talent_updates):
                runs = highlight_numbers(clean_desc(t).replace("\n", " "), T.TEXT, T.BLUE)
                lines = wrap_runs(runs, fd, inner)
                self.ops.append(("lines", self.pad, y, lines, fd, lh))
                y += len(lines) * lh + 2
            for gi, group in enumerate(m.materials):
                if not group:
                    continue
                self.ops.append(
                    ("text", self.pad, y + 14, f"阶段{gi + 1}", T.fonts().medium(TINY), T.TEXT_FAINT)
                )
                h = _icon_row(self, self.pad + 44, y, [(x.name, x.qty) for x in group], assets, size=42, gap=6, per_row=8)
                y += h + 6
            y += 6
        return y


# ------------------------------------------------------------------ 页脚


class FooterCard(Card):
    def __init__(self, op, note: str = "") -> None:
        super().__init__("")
        self.op = op
        self.note = note

    def build(self, width: int, assets: Assets) -> int:
        f = T.fonts().regular(TINY)
        lines = wrap_plain(
            self.note
            or "本图使用脚本自动生成，数据取自 PRTS 明日方舟 Wiki（https://prts.wiki/），数值仅供参考。"
               "若与游戏内数据不一致，请以游戏内数据为准。",
            f,
            width - self.pad * 2,
        )
        y = 4
        self.ops.append(("lines", self.pad, y, [[(ln, T.TEXT_FAINT)] for ln in lines], f, int(TINY * 1.65)))
        y += len(lines) * int(TINY * 1.65) + 2
        if self.op.obtain:
            f2 = T.fonts().regular(SMALL)
            txt = "获得方式：" + self.op.obtain + (f"（{self.op.obtain_time}）" if self.op.obtain_time else "")
            for i, ln in enumerate(wrap_plain(txt, f2, width - self.pad * 2)):
                self.ops.append(("text", self.pad, y + i * 20, ln, f2, T.TEXT_DIM))
            y += 20 * len(wrap_plain(txt, f2, width - self.pad * 2))
        return y + 2


# ------------------------------------------------------------------ 主入口


def _column_height(cards: Sequence[Card]) -> int:
    return sum(c.height for c in cards) + CARD_GAP * max(0, len(cards) - 1)


def _balance(left: List[Card], right: List[Card], threshold: int = 220) -> None:
    """把较高一栏末尾的「可移动」卡片挪到另一栏，避免出现大片留白。"""
    for _ in range(8):
        hl, hr = _column_height(left), _column_height(right)
        if abs(hl - hr) <= threshold:
            return
        tall, short = (left, right) if hl > hr else (right, left)
        idx = None
        for i in range(len(tall) - 1, 0, -1):
            if getattr(tall[i], "movable", False):
                idx = i
                break
        if idx is None:
            return
        card = tall.pop(idx)
        if short is left:
            left.append(card)
        else:
            short.append(card)


def render_operator(op, assets: Optional[Assets] = None, note: str = "") -> Image.Image:
    """把干员渲染成完整卡片图（PIL Image，RGB）。"""
    assets = assets or Assets()

    left_cards: List[Card] = [
        PortraitCard(op),
        StatCard(op),
        TalentCard(op),
        BaseSkillCard(op),
    ]
    right_cards: List[Card] = [
        SkillCard(op),
    ]
    # 这几个卡片在双栏之间可以自由挪动，用来平衡两栏长度
    flexible: List[Card] = [
        EliteMaterialCard(op),
        ModuleCard(op),
        SkillMaterialCard(op),
    ]
    for i, card in enumerate(flexible):
        card.movable = True
        (left_cards if i % 2 == 0 else right_cards).append(card)
    footer = FooterCard(op, note)

    for c in left_cards + right_cards + [footer]:
        c.layout(COL_W, assets)
    _balance(left_cards, right_cards)
    right_cards.append(footer)

    height = max(_column_height(left_cards), _column_height(right_cards)) + MARGIN * 2
    base = Image.new("RGBA", (WIDTH, height), T.PAGE_BG + (255,))
    draw = ImageDraw.Draw(base)

    y = MARGIN
    for c in left_cards:
        c.paint(base, draw, MARGIN, y)
        y += c.height + CARD_GAP
    y = MARGIN
    for c in right_cards:
        c.paint(base, draw, MARGIN + COL_W + COL_GAP, y)
        y += c.height + CARD_GAP

    return base.convert("RGB")


def to_png_bytes(img: Image.Image, quality: int = 92) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
