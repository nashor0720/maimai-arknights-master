"""MediaWiki wikitext 轻量解析工具。

PRTS 的干员页面由一组模板构成（``{{CharinfoV2}}``、``{{属性}}``、``{{技能}}``……），
本模块提供不依赖 ``mwparserfromhell`` 的极简实现：花括号配平扫描 + 参数拆分 + 展示文本清洗。
"""

from __future__ import annotations

import html
import logging
import math
import re
from typing import Dict, List, Optional, Tuple

_LOG = logging.getLogger(__name__)
_MAX_TEMPLATE_DEPTH = 16

_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(
    r"</?(?:color|span|div|center|big|small|b|i|u|s|del|ins|font|sup|sub|p|ruby|rt|rp|"
    r"section|code|poem|pre|nowiki|ref|hr|strong|em|mark|abbr|kbd|tt)\b[^>]*>",
    re.I,
)

# 这些模板整体丢弃（不产生可见文本）
_DROP = {"材料消耗", "popup", "ads/normal", "ads/mobile", "pathnav2", "干员页面名", "板块", "图标", "icon", "fa", "fas", "far", "fab"}
_CHANGE_DIRS = {"+", "-", "up", "down", "↑", "↓", "上升", "下降", "增", "减"}


def strip_comments(text: str) -> str:
    """线性 O(n) 移除 HTML 注释，避免未闭合 ``<!--`` 引发正则 O(n²) 回溯。"""
    if "<!--" not in text:
        return text
    out: List[str] = []
    i = 0
    while True:
        j = text.find("<!--", i)
        if j < 0:
            out.append(text[i:])
            break
        k = text.find("-->", j + 4)
        if k < 0:
            # 后续已不存在闭合 '-->'，保留原文剩余片段并立即终止
            out.append(text[i:])
            break
        out.append(text[i:j])
        i = k + 3
    return "".join(out)


def find_templates(
    text: str, names: Optional[set] = None, _depth: int = 0
) -> List[Tuple[str, str, int, int]]:
    """单趟栈式扫描模板调用（O(n)，未闭合的 ``{{`` 不会截断后续有效模板）。

    返回 ``(模板名, 模板体(不含外层花括号), 起始下标, 结束下标)``。
    * ``names is None``：仅返回互不重叠的顶层模板（供 :func:`_render_wikitext` 原地切片替换）。
    * ``names`` 非空：当外层模板不在目标集合中时，自动匹配其内部嵌套目标（不再受未闭合前缀拖累）。
    """
    stack: List[int] = []
    spans: List[Tuple[int, int, str, str]] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("{{", i):
            stack.append(i)
            i += 2
            continue
        if text.startswith("}}", i) and stack:
            start = stack.pop()
            end = i + 2
            body = text[start + 2 : i]
            spans.append((start, end, _template_name(body), body))
            i = end
            continue
        i += 1
    if stack:
        _LOG.debug("wikitext 存在 %d 处未闭合的 '{{'，已跳过并保留其余完整模板", len(stack))
    if not spans:
        return []
    # 按起始位置升序、同起点按跨度降序（外层在前），保证扫描顺序与区间严格单调不重叠
    spans.sort(key=lambda item: (item[0], -item[1]))
    out: List[Tuple[str, str, int, int]] = []
    last_end = -1
    if names is None:
        for start, end, name, body in spans:
            if start < last_end:
                continue
            out.append((name, body, start, end))
            last_end = end
    else:
        for start, end, name, body in spans:
            if start < last_end:
                continue
            if name in names:
                out.append((name, body, start, end))
                last_end = end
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


_KV_FORBIDDEN = frozenset("\n{}[]|")


def _split_kv(raw: str) -> Optional[Tuple[str, str]]:
    """线性 O(n) 拆分模板具名参数 ``key=val``，消除回溯型正则 ReDoS。"""
    eq = raw.find("=")
    if eq < 0:
        return None
    head = raw[:eq]
    if any(ch in _KV_FORBIDDEN for ch in head):
        return None
    key = head.strip()
    if not key:
        return None
    return key, raw[eq + 1 :].strip()


def parse_template(body: str) -> Tuple[str, Dict[str, str], List[str]]:
    """把模板体拆成 ``(名称, 具名参数字典, 位置参数列表)``。"""
    parts = split_top_level(body)
    name = parts[0].strip() if parts else ""
    params: Dict[str, str] = {}
    positional: List[str] = []
    for raw in parts[1:]:
        kv = _split_kv(raw)
        if kv is not None:
            params[kv[0]] = kv[1]
        else:
            text = raw.strip()
            if text:
                positional.append(text)
    return name, params, positional


def clean_links(text: str) -> str:
    """消解 ``[[目标|显示文本]]``（线性 O(n) 栈式扫描，防未闭合 ``[[`` 退化为 O(n²)）。

    PRTS 的链接目标里可能出现方括号（如 ``[[术语斗[ba]d.aptopsis|凋亡损伤]]``），
    因此按 ``[[`` / ``]]`` 配平扫描，同时对未闭合片段一次记栈不重复回扫。
    """
    if "[[" not in text:
        return text
    n = len(text)
    stack: List[Tuple[int, int]] = []  # (start_idx, first_pipe_idx)
    spans: List[Tuple[int, int, str]] = []
    i = 0
    while i < n:
        if text.startswith("[[", i):
            stack.append((i, -1))
            i += 2
            continue
        if text.startswith("]]", i) and stack:
            start, pipe = stack.pop()
            if not stack:
                inner = text[start + 2 : i]
                label = text[pipe + 1 : i] if pipe >= 0 else inner
                target = inner.split("|", 1)[0].strip()
                if target.lower().startswith(("file:", "image:", "文件:", "分类:", "category:")):
                    label = ""
                spans.append((start, i + 2, label))
            i += 2
            continue
        if text[i] == "|" and len(stack) == 1 and stack[0][1] < 0:
            stack[0] = (stack[0][0], i)
        i += 1
    if not spans:
        return text
    out: List[str] = []
    pos = 0
    for start, end, label in spans:
        if start < pos:
            continue
        out.append(text[pos:start])
        out.append(label)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _render_template(name: str, body: str, _depth: int = 0) -> str:
    """把一个模板渲染成可见文本（递归处理嵌套模板，限制最大嵌套深度防栈溢出）。"""
    if _depth >= _MAX_TEMPLATE_DEPTH:
        return ""
    # MediaWiki parser function（#if/#switch/#vardefine/#var/#invoke/#lsth/#widget 等）直接跳过，
    # 避免误把最后位置参数（如 else 分支或变量值）污染进展示文本。
    if name.startswith("#"):
        return ""
    if name in _DROP:
        return ""
    if name in ("br", "换行"):
        return "\n"
    _n, params, positional = parse_template(body)
    if name.lower() == "mdi":
        return "◆" if positional and "diamond" in positional[0].lower() else ""
    if name == "异常效果" and len(positional) >= 2:
        return "".join(_render_wikitext(p, _depth + 1) for p in positional[:2])
    if name == "修正lite" and positional:
        return _render_wikitext(positional[0], _depth + 1)
    if name == "变动数值" and len(positional) >= 2:
        # PRTS 常见写法为 {{变动数值|20001|+}} 或 {{变动数值|5%|-}}（值在前、方向在后）
        if positional[-1].strip().lower() in _CHANGE_DIRS:
            return _render_wikitext(positional[0], _depth + 1)
    for key in ("内容", "文本", "text", "2"):
        if key in params:
            return _render_wikitext(params[key], _depth + 1)
    if positional:
        return _render_wikitext(positional[-1], _depth + 1)
    if "1" in params:
        return _render_wikitext(params["1"], _depth + 1)
    return ""


def _render_wikitext(text: str, _depth: int = 0) -> str:
    """就地消解所有顶层模板；嵌套模板交由 :func:`_render_template` 递归处理。"""
    if _depth >= _MAX_TEMPLATE_DEPTH:
        return text
    out: List[str] = []
    cursor = 0
    for name, body, start, end in find_templates(text):
        out.append(text[cursor:start])
        out.append(_render_template(name, body, _depth + 1))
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
    s = html.unescape(s)
    s = s.replace("'''", "").replace("''", "")
    s = re.sub(r"\[https?://[^\s\]]+[ \t]+([^\]]+)\]", r"\1", s)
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
    clean = value.replace(",", "").strip()
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*(?:([万亿])|([wW])(?![A-Za-z]))?", clean)
    if not m:
        return default
    try:
        num = float(m.group(1))
        if not math.isfinite(num):
            return default
        unit = (m.group(2) or m.group(3) or "").lower()
        if unit in ("万", "w"):
            val = num * 10000
        elif unit == "亿":
            val = num * 100000000
        else:
            val = num
        if not math.isfinite(val):
            return default
        return int(round(val)) if unit else int(val)
    except (ValueError, OverflowError):
        return default


def parse_float(value: str, default: float = 0.0) -> float:
    if not value:
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
    if not m:
        return default
    try:
        val = float(m.group(0))
        return val if math.isfinite(val) else default
    except (ValueError, OverflowError):
        return default


def section(wikitext: str, title: str, level: int = 2) -> str:
    """取出 ``==title==``（兼容两侧空白与 CRLF 换行）到下一个同级或更高级标题之间的内容。"""
    lv = max(1, int(level))
    hdr_re = re.compile(
        r"^={" + str(lv) + r"}[ \t]*" + re.escape(title) + r"[ \t]*={" + str(lv) + r"}[ \t]*\r?$",
        re.M,
    )
    hit = hdr_re.search(wikitext)
    if not hit:
        return ""
    start = hit.end()
    pattern = re.compile(r"^={1,%d}[^=\r\n]+={1,%d}[ \t]*\r?$" % (lv, lv), re.M)
    m = pattern.search(wikitext, start)
    return wikitext[start : m.start()] if m else wikitext[start:]


def subsections(wikitext: str, level: int = 3) -> List[Tuple[str, str]]:
    """按指定层级切分小节（兼容 CRLF），返回 ``[(标题, 内容)]``。"""
    lv = max(1, int(level))
    pattern = re.compile(r"^={%d}([^=\r\n]+)={%d}[ \t]*\r?$" % (lv, lv), re.M)
    marks = list(pattern.finditer(wikitext))
    out: List[Tuple[str, str]] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(wikitext)
        out.append((m.group(1).strip(), wikitext[m.end() : end]))
    return out
