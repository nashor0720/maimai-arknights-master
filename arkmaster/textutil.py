"""文字排版工具：把带颜色的文本片段按像素宽度折行，并在此之上做数值高亮。"""

from __future__ import annotations

import math
import re
from typing import List, Sequence, Tuple

from PIL import ImageDraw, ImageFont

Run = Tuple[str, Tuple[int, int, int]]
Line = List[Run]

# 不可再拆的词：连续字母/数字/百分号/小数点/正负号/斜杠
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9%.\+\-/]*|\n|.", re.S)
_NUM_RE = re.compile(r"(\d+(?:\.\d+)?%?|[+\-]\d+(?:\.\d+)?%?)")

NOTE_MARKERS = (
    "受到攻击后触发",
    "该技能可随时主动关闭",
    "该技能可手动关闭",
    "可充能",
    "无法回复技力",
    "持续时间无限",
    "该技能为瞬发",
)


def to_runs(text: str, color: Tuple[int, int, int]) -> List[Run]:
    return [(text, color)] if text else []


def highlight_numbers(
    text: str,
    base: Tuple[int, int, int],
    num_color: Tuple[int, int, int],
) -> List[Run]:
    """把文本里的数字/百分比片段着色，生成 runs。"""
    runs: List[Run] = []
    pos = 0
    for m in _NUM_RE.finditer(text):
        if m.start() > pos:
            runs.append((text[pos:m.start()], base))
        runs.append((m.group(0), num_color))
        pos = m.end()
    if pos < len(text):
        runs.append((text[pos:], base))
    return runs


def _units(runs: Sequence[Run]) -> List[Run]:
    out: List[Run] = []
    for text, color in runs:
        for m in _TOKEN_RE.finditer(text):
            out.append((m.group(0), color))
    return out


def wrap_runs(
    runs: Sequence[Run],
    font: ImageFont.FreeTypeFont,
    max_width: float,
    measure: bool = True,
) -> List[Line]:
    """按像素宽度贪心折行，返回若干行 runs。"""
    if measure and (not math.isfinite(max_width) or max_width <= 0):
        try:
            max_width = max(16.0, float(font.getlength("中")))
        except Exception:
            max_width = 16.0
    units = _units(runs)
    lines: List[Line] = []
    cur: Line = []
    cur_w = 0.0
    for tok, color in units:
        if tok == "\n":
            lines.append(cur)
            cur, cur_w = [], 0.0
            continue
        w = font.getlength(tok) if measure else 0.0
        # 单个超宽 token（如长 URL 或无空格数值串）按字符拆分，避免撑破窄列边界
        if measure and len(tok) > 1 and w > max_width:
            for ch in tok:
                cw = font.getlength(ch)
                if cur and cur_w + cw > max_width:
                    lines.append(cur)
                    cur, cur_w = [], 0.0
                if cur and cur[-1][1] == color:
                    cur[-1] = (cur[-1][0] + ch, color)
                else:
                    cur.append((ch, color))
                cur_w += cw
            continue
        if cur and cur_w + w > max_width:
            lines.append(cur)
            cur, cur_w = [], 0.0
            if tok.strip() == "":
                continue
        if cur and cur[-1][1] == color:
            cur[-1] = (cur[-1][0] + tok, color)
        else:
            cur.append((tok, color))
        cur_w += w
    if cur:
        lines.append(cur)
    if not lines:
        lines = [[]]
    return lines


def runs_width(runs: Sequence[Run], font: ImageFont.FreeTypeFont) -> float:
    return sum(font.getlength(t) for t, _ in runs)


def draw_lines(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    lines: Sequence[Line],
    font: ImageFont.FreeTypeFont,
    line_height: float,
) -> None:
    for i, line in enumerate(lines):
        cx = x
        ly = y + i * line_height
        for text, color in line:
            if not text:
                continue
            draw.text((cx, ly), text, font=font, fill=color, anchor="la")
            adv = font.getlength(text)
            if text[-1].isascii() and text[-1].isalnum():
                adv = max(adv, float(font.getbbox(text, anchor="la")[2]) + 0.5)
            cx += adv


def wrap_plain(
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> List[str]:
    """无颜色折行，返回纯文本行。"""
    lines = wrap_runs([(text, (0, 0, 0))], font, max_width)
    return ["".join(t for t, _ in ln) for ln in lines]


def ellipsize(text: str, font: ImageFont.FreeTypeFont, max_width: float) -> str:
    if not text:
        return ""
    if not math.isfinite(max_width) or max_width <= 0:
        return "…"
    if font.getlength(text) <= max_width:
        return text
    ell = "…"
    ell_w = font.getlength(ell)
    if ell_w > max_width:
        return ell
    # 二分查找最长前缀，将长串截断从 O(n^2) 降至 O(log n)
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getlength(text[:mid] + ell) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


def is_note_line(text: str) -> bool:
    t = text.strip()
    if not t:
        return False
    if any(marker in t for marker in NOTE_MARKERS):
        # 备注行一般很短
        return len(t) <= 40
    return False


def split_note_lines(text: str) -> List[Tuple[str, bool]]:
    """把描述按行拆开，标出哪些是"备注行"（要显示成青绿色小字）。"""
    out: List[Tuple[str, bool]] = []
    for raw in text.split("\n"):
        t = raw.strip()
        if not t:
            continue
        out.append((t, is_note_line(t)))
    return out


def clean_desc(text: str) -> str:
    """统一空白，去掉零宽字符，并多层兜底清理残留的 wiki 换行/链接/模板标记。"""
    text = (text or "").replace("\u200b", "").replace("\xa0", " ")
    if "<br" in text.lower():
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    for _ in range(4):
        prev = text
        if "[[" in text:
            text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
        if "{{" in text:
            text = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if text == prev:
            break
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
