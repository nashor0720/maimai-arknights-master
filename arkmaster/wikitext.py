"""MediaWiki wikitext 轻量解析工具。

PRTS 的干员页面由一组模板构成（``{{CharinfoV2}}``、``{{属性}}``、``{{技能}}``……），
本模块提供不依赖 ``mwparserfromhell`` 的极简实现：花括号配平扫描 + 参数拆分 + 展示文本清洗。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(r"</?(?:color|span|div|center|big|small|b|i|u|s|font|sup|sub|p|ruby|rt|rp)\b[^>]*>", re.I)

# 这些模板的“展示文本”是最后一个位置参数
_DISPLAY_LAST = {
    "color", "colour", "术语", "变动数值lite", "变动数值", "+", "-", "异常效果",
    "特殊机制", "技能释义", "干员技能", "链接", "popup-text", "划掉", "高亮",
}
# 这些模板整体丢弃（不产生可见文本）
_DROP = {"材料消耗", "popup", "ads/normal", "ads/mobile", "pathnav2", "干员页面名", "板块", "图标", "icon", "fa", "fas", "far", "fab"}


def strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text)


def find_templates(
    text: str, names: Optional[set] = None
) -> List[Tuple[str, str, int, int]]:
    """扫描顶层模板调用。

    返回 ``(模板名, 模板体(不含外层花括号), 起始下标, 结束下标)``。
    ``names`` 非空时只保留这些模板名（含嵌套层级内的同名模板）。
    """
    out: List[Tuple[str, str, int, int]] = []
    i, n = 0, len(text)
    while True:
        start = text.find("{{", i)
        if start < 0:
            break
        depth = 0
        j = start
        while j < n:
            if text.startswith("{{", j):
                depth += 1
                j += 2
                continue
            if text.startswith("}}", j):
                depth -= 1
                j += 2
                if depth == 0:
                    break
                continue
            j += 1
        if depth != 0:
            break
        body = text[start + 2 : j - 2]
        name = _template_name(body)
        if names is None or name in names:
            out.append((name, body, start, j))
        i = j
    return out


def _template_name(body: str) -> str:
    head = body.split("|", 1)[0]
    head = head.split("\n", 1)[0]
    return head.strip()


def split_top_level(body: str, sep: str = "|") -> List[str]:
    """按分隔符拆分，忽略 ``{{...}}`` / ``[[...]]`` 内部的分隔符。"""
    parts: List[str] = []
    buf: List[str] = []
    db = dl = 0
    i, n = 0, len(body)
    while i < n:
        if body.startswith("{{", i):
            db += 1
            buf.append("{{")
            i += 2
            continue
        if body.startswith("}}", i) and db > 0:
            db -= 1
            buf.append("}}")
            i += 2
            continue
        if body.startswith("[[", i):
            dl += 1
            buf.append("[[")
            i += 2
            continue
        if body.startswith("]]", i) and dl > 0:
            dl -= 1
            buf.append("]]")
            i += 2
            continue
        ch = body[i]
        if ch == sep and db == 0 and dl == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


_KV_RE = re.compile(r"^\s*([^=\n{}\[\]|]+?)\s*=(.*)$", re.S)


def parse_template(body: str) -> Tuple[str, Dict[str, str], List[str]]:
    """把模板体拆成 ``(名称, 具名参数字典, 位置参数列表)``。"""
    parts = split_top_level(body)
    name = parts[0].strip() if parts else ""
    params: Dict[str, str] = {}
    positional: List[str] = []
    for raw in parts[1:]:
        m = _KV_RE.match(raw)
        if m:
            params[m.group(1).strip()] = m.group(2).strip()
        else:
            text = raw.strip()
            if text:
                positional.append(text)
    return name, params, positional


def clean_links(text: str) -> str:
    """消解 ``[[目标|显示文本]]``。

    PRTS 的链接目标里可能出现方括号（如 ``[[术语斗[ba]d.aptopsis|凋亡损伤]]``），
    所以不能用一个简单正则，需要按 ``[[`` / ``]]`` 配平来扫描。
    """
    out: List[str] = []
    i = 0
    n = len(text)
    while True:
        j = text.find("[[", i)
        if j < 0:
            out.append(text[i:])
            break
        out.append(text[i:j])
        depth = 0
        pipe = -1
        k = j
        closed = False
        while k < n:
            if text.startswith("[[", k):
                depth += 1
                k += 2
                continue
            if text.startswith("]]", k):
                depth -= 1
                if depth == 0:
                    closed = True
                    break
                k += 2
                continue
            if text[k] == "|" and depth == 1 and pipe < 0:
                pipe = k
            k += 1
        if not closed:
            out.append(text[j:])
            break
        inner = text[j + 2 : k]
        if pipe >= 0:
            label = text[pipe + 1 : k]
        else:
            label = inner
        # 文件/分类链接不显示文字
        target = inner.split("|", 1)[0].strip()
        if target.lower().startswith(("file:", "image:", "文件:", "分类:", "category:")):
            label = ""
        out.append(label)
        i = k + 2
    return "".join(out)


def _render_template(name: str, body: str) -> str:
    """把一个模板渲染成可见文本（递归处理嵌套模板）。"""
    if name in _DROP:
        return ""
    if name in ("br", "换行"):
        return "\n"
    _n, params, positional = parse_template(body)
    if name.lower() == "mdi":
        return "◆" if positional and "diamond" in positional[0].lower() else ""
    if name == "异常效果" and len(positional) >= 2:
        return "".join(_render_wikitext(p) for p in positional[:2])
    if name == "修正lite" and positional:
        return _render_wikitext(positional[0])
    if positional:
        return _render_wikitext(positional[-1])
    for key in ("内容", "文本", "text", "1"):
        if key in params:
            return _render_wikitext(params[key])
    return ""


def _render_wikitext(text: str) -> str:
    """就地消解所有顶层模板；嵌套模板交由 :func:`_render_template` 递归处理。"""
    out: List[str] = []
    cursor = 0
    for name, body, start, end in find_templates(text):
        out.append(text[cursor:start])
        out.append(_render_template(name, body))
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


def strip_markup(text: str) -> str:
    """把 wikitext 清洗成可直接显示的纯文本。"""
    if not text:
        return ""
    s = _render_wikitext(strip_comments(text))
    s = _BR_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = clean_links(s)
    s = s.replace("'''", "").replace("''", "")
    s = re.sub(r"\[https?://\S+\s+([^\]]+)\]", r"\1", s)
    s = re.sub(r"([，。！？；：、])[ \t]+", r"\1", s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def parse_materials(text: str) -> List[Tuple[str, str]]:
    """从 ``{{材料消耗|名字|数量}}`` 序列中提取 ``[(名字, 数量文本)]``。"""
    out: List[Tuple[str, str]] = []
    for _name, body, _s, _e in find_templates(text, {"材料消耗"}):
        _n, _params, positional = parse_template(body)
        if len(positional) >= 2:
            out.append((positional[0], positional[1]))
        elif len(positional) == 1:
            out.append((positional[0], "1"))
    return out


def parse_int(value: str, default: int = 0) -> int:
    if not value:
        return default
    m = re.search(r"-?\d+", value.replace(",", ""))
    return int(m.group(0)) if m else default


def parse_float(value: str, default: float = 0.0) -> float:
    if not value:
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
    return float(m.group(0)) if m else default


def section(wikitext: str, title: str, level: int = 2) -> str:
    """取出 ``==title==`` 到下一个同级（或更高级）标题之间的内容。"""
    marker = "=" * level + title + "=" * level
    idx = wikitext.find(marker)
    if idx < 0:
        return ""
    start = idx + len(marker)
    pattern = re.compile(r"^={2,%d}[^=\n]+={2,%d}\s*$" % (level, level), re.M)
    m = pattern.search(wikitext, start)
    return wikitext[start : m.start()] if m else wikitext[start:]


def subsections(wikitext: str, level: int = 3) -> List[Tuple[str, str]]:
    """按指定层级切分小节，返回 ``[(标题, 内容)]``。"""
    pattern = re.compile(r"^={%d}([^=\n]+)={%d}\s*$" % (level, level), re.M)
    marks = list(pattern.finditer(wikitext))
    out: List[Tuple[str, str]] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(wikitext)
        out.append((m.group(1).strip(), wikitext[m.end() : end]))
    return out
