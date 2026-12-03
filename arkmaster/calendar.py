"""版本日历：活动与限时寻访的聚合。

数据全部来自 PRTS 的公开接口（免费、无需密钥、不经任何大模型）：

* 活动：MediaWiki 的 SMW ``action=ask`` 查询，返回名称、分类、起止时间；
* 限时寻访：``卡池一览/限时寻访`` 页面的 wikitext 表格。

两者都是「哪天开、哪天关」这类结构化字段，适合本地缓存后直接做时间判断，
因此活动的「进行中 / 即将开启 / 刚结束」与卡池的上下线都是纯本地计算。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .net import HttpError, atomic_write_text
from .prts import Prts, PrtsError

CN_TZ = timezone(timedelta(hours=8))

ACTIVITY_PAGE = "活动一览"
BANNER_PAGE = "卡池一览/限时寻访"
# 主页面里还有常驻标准寻访 / 常驻中坚寻访&中坚甄选 / 新人特惠寻访
BANNER_PAGE_ALL = "卡池一览"

# 活动查询窗口：只关心最近结束、进行中与即将开启的活动
ACTIVITY_LOOKBACK_DAYS = 120
ACTIVITY_LIMIT = 60

# 「刚结束没多久」的判定上限（天）
RECENT_END_DAYS = 14

# 超过这个时长的条目是常驻玩法或长期页面，不算「版本活动」
MAX_EVENT_DAYS = 120

# 常驻玩法「近期有更新」的判定窗口（天）
PERMANENT_RECENT_DAYS = 150

# 这些分类是维基维护/解析器标记或伞分类，不代表具体活动类型
_MAINTENANCE_CATS = {
    "有活动信息的页面",
    "编辑中的页面",
    "对原文有修正的页面",
    "使用Tabber解析器标签的页面",
    "使用DynamicPageList3解析器函数的页面",
    "含有受损文件链接的页面",
    "需要翻译的页面",
    "需要扩充的页面",
    "需要更新的页面",
    "失效链接的页面",
}

_NON_CONTENT_NS_RE = re.compile(r"^(?:用户|User|模板|Template|模块|Module|帮助|Help|分类|Category|文件|File|沙盒)[:：/]", re.I)

_TIME_RE = re.compile(
    r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?"
    r"(?:\s*(Z|[+-](?:0\d|1[0-4]):?[0-5]\d(?![0-9-])))?",
    re.I,
)


def _to_ts(text: str) -> Optional[int]:
    """解析时间串为 Unix 时间戳（支持空白或 ISO-8601 ``T`` 分隔、秒数及合法时区偏移；无时区默认东八区）。"""
    match = _TIME_RE.search(text or "")
    if not match:
        return None
    year, month, day, hour, minute = (int(part) for part in match.groups()[:5])
    sec = int(match.group(6)) if match.group(6) else 0
    tz_raw = (match.group(7) or "").strip()
    tz: timezone = CN_TZ
    try:
        if tz_raw:
            if tz_raw.upper() == "Z":
                tz = timezone.utc
            else:
                sign = -1 if tz_raw.startswith("-") else 1
                digits = tz_raw[1:].replace(":", "")
                tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
        return int(datetime(year, month, day, hour, minute, sec, tzinfo=tz).timestamp())
    except ValueError:
        return None


def fmt_ts(ts: Optional[int], with_year: bool = False) -> str:
    """时间戳转 ``11-15 03:59``（可选带年份）。"""
    if not ts:
        return "—"
    dt = datetime.fromtimestamp(ts, CN_TZ)
    return dt.strftime("%Y-%m-%d %H:%M" if with_year else "%m-%d %H:%M")


def fmt_span(start: Optional[int], end: Optional[int]) -> str:
    """``11-01 12:00 → 11-15 03:59``，跨年时带上年份；没有结束时间是常驻池。"""
    if not start and not end:
        return "时间未知"
    with_year = False
    if start and end:
        with_year = datetime.fromtimestamp(start, CN_TZ).year != datetime.fromtimestamp(end, CN_TZ).year
    if not end:
        return f"{fmt_ts(start, with_year)} 起"
    return f"{fmt_ts(start, with_year)} → {fmt_ts(end, with_year)}"


@dataclass
class Activity:
    """一个活动（或签到、复刻、网页活动等同类条目）。"""

    name: str
    short: str = ""
    kind: str = ""
    start: Optional[int] = None
    end: Optional[int] = None
    redeem_end: Optional[int] = None
    image: str = ""
    page: str = ""
    categories: List[str] = field(default_factory=list)
    revision: Optional[int] = None
    announce: str = ""

    @property
    def title(self) -> str:
        return self.short or self.name

    @property
    def is_maintenance(self) -> bool:
        """非主命名空间沙盒/模板页，或仅含维护分类且无有效活动类型与时间窗的占位页。

        注意：正常进行中的新活动也常带有「编辑中的页面」「使用Tabber解析器标签的页面」等标记，
        不能只要命中任意一条维护分类就误杀真活动。
        """
        if _NON_CONTENT_NS_RE.match(self.page or "") or _NON_CONTENT_NS_RE.match(self.name or ""):
            return True
        if self.kind and self.kind not in _MAINTENANCE_CATS:
            return False
        if self.start or self.end:
            real_cats = [c for c in self.categories if c not in _MAINTENANCE_CATS]
            if real_cats:
                return False
        return bool(self.categories) and all(cat in _MAINTENANCE_CATS for cat in self.categories)

    @property
    def span_days(self) -> float:
        if not (self.start and self.end):
            return 0.0
        return (self.end - self.start) / 86400

    @property
    def permanent(self) -> bool:
        """常驻玩法：跨度很长（集成战略、卫戍协议、常驻活动等）。"""
        return self.span_days > MAX_EVENT_DAYS

    def status(self, now: float) -> str:
        if self.start and now < self.start:
            return "upcoming"
        if self.end and now >= self.end:
            return "ended"
        if self.end:
            return "current"
        if self.start and now - self.start <= MAX_EVENT_DAYS * 86400:
            return "current"
        return "unknown"

    def left_seconds(self, now: float) -> Optional[float]:
        if not self.end:
            return None
        return self.end - now

    def progress_pct(self, now: float) -> Optional[float]:
        """活动进行进度（0~100）。未开始 0、已结束 100，常驻玩法返回 None。"""
        if not (self.start and self.end) or self.permanent:
            return None
        if now < self.start:
            return 0.0
        if now >= self.end:
            return 100.0
        return round((now - self.start) / (self.end - self.start) * 100, 1)

    def describe(self, now: float) -> str:
        """活动的结构化简述：全名、类型、起止、兑换截止、进度等。

        PRTS 活动页正文结构不统一，没有稳定的简介字段，因此用活动自身的
        元数据拼出一段比「名字 + 时间」更丰富的说明。
        """
        status = self.status(now)
        head = {"current": "进行中", "upcoming": "未开始", "ended": "已结束"}.get(status, "")
        meta = " · ".join(x for x in (self.kind or "活动", head) if x)
        lines = [self.name, meta]
        if self.start and self.end:
            lines.append(f"开放时间：{fmt_span(self.start, self.end)}")
        if self.redeem_end:
            lines.append(f"商店兑换截止：{fmt_ts(self.redeem_end)}")
        prog = self.progress_pct(now)
        if prog is not None:
            lines.append(f"进度：{prog:.0f}%（{fmt_left(self.left_seconds(now))}）")
        return "\n".join(lines)

    def to_dict(self, now: float) -> Dict[str, Any]:
        left = self.left_seconds(now)
        status = self.status(now)
        if status == "upcoming" and self.start:
            left_text = fmt_left(self.start - now).replace("剩 ", "") + "后开启"
        else:
            left_text = fmt_left(left)
        return {
            "name": self.title,
            "full_name": self.name,
            "kind": self.kind or "活动",
            "status": status,
            "span": fmt_span(self.start, self.end),
            "start": fmt_ts(self.start, True),
            "end": fmt_ts(self.end, True),
            "left": left_text,
            "page": self.page,
            "image": self.image,
            "permanent": self.permanent,
            "progress": self.progress_pct(now),
            "desc": self.describe(now),
        }

    def recent_ts(self) -> Optional[int]:
        """「最近一次变动」的时间戳：开新玩法与改内容都算。"""
        stamps = [ts for ts in (self.start, self.revision) if ts]
        return max(stamps) if stamps else None

    def keep(self, now: float) -> bool:
        """是否算「版本活动」：常驻玩法单独成区，维护占位页剔除，其余按时间状态判定。"""
        if self.permanent or self.is_maintenance:
            return False
        return self.status(now) != "unknown"


@dataclass
class Banner:
    """一个寻访卡池（限时寻访 / 常驻标准 / 常驻中坚 / 新人特惠）。"""

    name: str
    page: str
    series: str
    start: int
    end: int
    six: List[str] = field(default_factory=list)
    five: List[str] = field(default_factory=list)
    section: str = ""
    note: str = ""
    special: bool = False

    @property
    def permanent(self) -> bool:
        """没有结束时间的池子（新人特惠之类）算常驻。"""
        return not self.end

    @property
    def is_rotating(self) -> bool:
        """是否常驻轮换寻访（常驻标准 / 常驻中坚&甄选）。

        常驻池来自 ``卡池一览`` 主页面，section 带「常驻」；限时寻访的
        section 为空或来自活动公告，据此区分，无需新增持久化字段。
        """
        return "常驻" in (self.section or "")

    @property
    def display_name(self) -> str:
        """播报用的规范名。

        - 限时寻访：用 PRTS 卡池本名 + up 六星，如「海渊巡游 · 克莱门莎」；
        - 常驻标准/中坚：沿用「标准寻访/中坚寻访 · 干员」；
        - 中坚甄选没有固定 up，保留「中坚甄选」。
        up 太多只取前三位，避免播报文本过长。
        """
        up = "/".join(self.six[:3])
        if self.is_rotating:
            if "中坚" in self.section:
                if "甄选" in self.name or not self.six:
                    return "中坚甄选"
                return f"中坚寻访 · {up}" if up else "中坚寻访"
            return f"标准寻访 · {up}" if up else "标准寻访"
        return f"{self.name} · {up}" if up else self.name

    @property
    def calendar_name(self) -> str:
        """版本日历图里显示的名字。

        限时寻访直接用 PRTS 卡池本名；两类常驻寻访用 PRTS 小节标题，
        不再显示内部轮换编号（如「轮换 #197」）。
        """
        if self.is_rotating:
            return "常驻中坚寻访&中坚甄选" if "中坚" in self.section else "常驻标准寻访"
        return self.name

    def status(self, now: float) -> str:
        if now < self.start:
            return "upcoming"
        if self.end and now >= self.end:
            return "ended"
        return "current"

    def to_dict(self, now: float) -> Dict[str, Any]:
        status = self.status(now)
        if status == "upcoming":
            left_text = fmt_left(self.start - now).replace("剩 ", "") + "后开启"
        elif not self.end:
            left_text = "常驻"
        else:
            left_text = fmt_left(self.end - now)
        return {
            "name": self.name,
            "display_name": self.display_name,
            "calendar_name": self.calendar_name,
            "series": self.series,
            "section": self.section,
            "status": status,
            "span": fmt_span(self.start, self.end),
            "start": fmt_ts(self.start, True),
            "end": fmt_ts(self.end, True),
            "left": left_text,
            "six": "、".join(self.six) or "—",
            "five": "、".join(self.five) or "—",
            "six_list": list(self.six),
            "five_list": list(self.five),
            "page": self.page,
            "note": self.note,
            "special": self.special,
        }


def fmt_left(seconds: Optional[float]) -> str:
    """剩余时间的口语化表述。"""
    if seconds is None:
        return "—"
    if seconds <= 0:
        return "已结束"
    if seconds < 60:
        return "剩不足 1 分钟"
    if seconds < 3600:
        return f"剩 {int(seconds // 60)} 分钟"
    if seconds < 86400:
        return f"剩 {seconds / 3600:.1f} 小时"
    return f"剩 {seconds / 86400:.1f} 天"


# --------------------------------------------------------------------- 解析
def parse_activity_ask(data: Dict[str, Any]) -> List[Activity]:
    """把 ``action=ask`` 的返回解析成活动列表。"""
    results = ((data.get("query") or {}).get("results") or {})
    out: List[Activity] = []
    for page_title, item in results.items():
        prints = item.get("printouts") or {}

        def first(key: str) -> str:
            values = prints.get(key) or []
            if not values:
                return ""
            value = values[0]
            if isinstance(value, dict):
                return str(value.get("fulltext") or value.get("timestamp") or "")
            return str(value)

        def ts(key: str) -> Optional[int]:
            values = prints.get(key) or []
            if not values:
                return None
            value = values[0]
            if isinstance(value, dict) and value.get("timestamp"):
                try:
                    return int(value["timestamp"])
                except (TypeError, ValueError):
                    return None
            return _to_ts(str(value))

        cats: List[str] = []
        for cat in prints.get("分类") or []:
            if isinstance(cat, dict):
                full = str(cat.get("fulltext") or "")
            else:
                full = str(cat)
            full = full.replace("分类:", "").strip()
            if full:
                cats.append(full)

        # 活动类型是干净的分类；分类里混了维护标记，只拿来做维护页判断
        kind = first("活动类型").strip()
        if not kind:
            kind = next((cat for cat in cats if cat not in _MAINTENANCE_CATS), "")

        out.append(
            Activity(
                name=first("名称") or page_title,
                short=first("名称缩短"),
                kind=kind,
                start=ts("活动开始时间"),
                end=ts("活动结束时间"),
                redeem_end=ts("兑换结束时间"),
                image=first("标题图文件名").strip(),
                page=page_title,
                categories=cats,
                announce=first("公告").strip(),
            )
        )
    return out


def _table_rows(text: str) -> Iterable[List[str]]:
    """按 ``|-`` 切出顶层表格的行，忽略嵌套表格内容。"""
    depth = 0
    row: Optional[List[str]] = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("{|"):
            depth += 1
            if depth == 1:
                row = None
            continue
        if line.startswith("|}"):
            depth = max(0, depth - 1)
            if depth == 0:
                if row:
                    yield row
                row = None
            continue
        if depth != 1:
            continue
        if line.startswith("|-"):
            if row:
                yield row
            row = []
            continue
        if line.startswith("|+"):
            continue
        if row is None and line.startswith("|"):
            row = []
        if row is None:
            continue
        if line.startswith("||"):
            row.extend(_strip_attrs(part) for part in line[2:].split("||"))
        elif line.startswith("|"):
            body_line = line[1:]
            if "||" in body_line:
                row.extend(_strip_attrs(part) for part in body_line.split("||"))
            else:
                row.append(_strip_attrs(body_line))
    if row:
        yield row


def _section_of(text: str, position: int) -> str:
    """取某个位置所属的二级标题。"""
    title = ""
    for match in re.finditer(r"^==\s*([^=]+?)\s*==\s*$", text[:position], re.M):
        title = match.group(1).strip()
    return title


def _clean_link(cell: str) -> Tuple[str, str, str]:
    """从单元格里取出 ``(显示名, 页面名, 系列)``。"""
    display = ""
    page = ""
    series = ""
    for match in re.finditer(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", cell):
        target = match.group(1).strip()
        label = (match.group(2) or "").strip()
        if target.startswith("文件:") or target.startswith("File:"):
            continue
        if label:
            display = label
            page = target
        elif not page:
            page = display = target
    display = re.sub(r"<br\s*/?>", " ", display).strip()
    bracket = re.match(r"^【([^】]+)】\s*(.+)$", display)
    if bracket:
        series, display = bracket.group(1), bracket.group(2).strip()
    if not display:
        display = page
    return display, page, series


_ATTR_RE = re.compile(r"^\s*(?:[a-zA-Z-]+\s*=\s*(?:\"[^\"]*\"|[^\s|]*)\s*)+\|")
_SECTION_RE = re.compile(r"^(==+)\s*(.+?)\s*\1\s*$", re.M)


def _strip_attrs(cell: str) -> str:
    """去掉 ``|style="..."|`` 这类单元格属性。"""
    text = cell
    for _ in range(3):
        new = _ATTR_RE.sub("", text, count=1)
        if new == text:
            break
        text = new
    return text


def _split_sections(text: str) -> List[Tuple[str, str]]:
    """按 ``== 标题 ==`` 切出 ``(标题, 正文)``。"""
    marks = [(m.start(), m.group(2).strip()) for m in _SECTION_RE.finditer(text)]
    if not marks:
        return [("", text)]
    out: List[Tuple[str, str]] = []
    for i, (pos, title) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        nl = text.find("\n", pos)
        body = "" if nl < 0 or nl >= end else text[nl + 1 : end]
        out.append((title, body))
    return out


def _rows_raw(text: str) -> Iterable[str]:
    """按 ``|-`` 切出顶层表格的每一行（保留行内嵌套表格原文）。"""
    depth = 0
    row: Optional[List[str]] = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("{|"):
            depth += 1
            if depth == 1:
                row = None
                continue
        elif line.startswith("|}"):
            depth = max(0, depth - 1)
            if depth == 0:
                if row:
                    yield "\n".join(row)
                row = None
                continue
        if depth != 1:
            if row is not None:
                row.append(line)
            continue
        if line.startswith("|-"):
            if row:
                yield "\n".join(row)
            row = []
            continue
        if line.startswith("|+"):
            continue
        if row is None and line.startswith("|"):
            row = []
        if row is not None:
            row.append(line)
    if row:
        yield "\n".join(row)


def _row_cells(row: str) -> List[str]:
    """把一行拆成单元格（忽略嵌套表格内部的行）。"""
    cells: List[str] = []
    depth = 0
    for line in row.splitlines():
        text = line.strip()
        if text.startswith("{|"):
            depth += 1
            continue
        if text.startswith("|}"):
            depth = max(0, depth - 1)
            continue
        if depth != 0:
            continue
        if text.startswith("||"):
            cells.extend(_strip_attrs(part) for part in text[2:].split("||"))
        elif text.startswith("|") and not text.startswith("|+"):
            body_line = text[1:]
            if "||" in body_line:
                cells.extend(_strip_attrs(part) for part in body_line.split("||"))
            else:
                cells.append(_strip_attrs(body_line))
    return cells


def parse_rotating_banners(text: str) -> List[Banner]:
    """解析 ``卡池一览`` 主页面里的常驻标准 / 中坚 / 新人特惠寻访。

    这些池子按两周轮换，行里通常没有名字，只有序号和图片，所以名字按系列补。
    """
    out: List[Banner] = []
    for title, body in _split_sections(text):
        if "寻访" not in title:
            continue
        is_standard = "标准" in title
        is_kernel = "中坚" in title
        # 新人特惠是给新号的常驻池，不计入版本卡池
        if "新人" in title:
            continue
        if not (is_standard or is_kernel):
            continue
        for raw in _rows_raw(body):
            cells = _row_cells(raw)
            if len(cells) < 3:
                continue

            start = end = 0
            time_idx = -1
            for idx, cell in enumerate(cells):
                raw_times = _TIME_RE.findall(cell)
                if not raw_times:
                    continue
                start = _to_ts("{}-{}-{} {}:{}".format(*raw_times[0])) or 0
                if len(raw_times) > 1:
                    end = _to_ts("{}-{}-{} {}:{}".format(*raw_times[1])) or 0
                elif "起" in cell:
                    end = 0
                time_idx = idx
                break
            if not start or time_idx < 0:
                continue

            link_page, link_label = "", ""
            for cell in cells:
                match = re.search(r"\[\[(?!文件:|File:)([^\]|]+)(?:\|([^\]]+))?\]\]", cell)
                if match:
                    link_page = match.group(1).strip()
                    link_label = (match.group(2) or "").strip()
                    break

            no = ""
            for cell in cells[:time_idx]:
                digits = re.search(r"(\d{2,3})\s*$", cell)
                if digits and cell.strip() and len(cell.strip()) <= 20:
                    no = digits.group(1)
                    break
            if not no:
                digits = re.search(r"(\d{2,3})", link_page or "")
                no = digits.group(1) if digits else ""

            six = five = []
            rest = [cell for cell in cells[time_idx + 1:]]
            if len(rest) >= 2:
                six = re.findall(r"\{\{干员头像\|([^|}]+)", rest[0])
                five = re.findall(r"\{\{干员头像\|([^|}]+)", rest[1])
            if not six or not five:
                block6 = re.search(r"可甄选6★(.*?)(?=可甄选5★|\Z)", raw, re.S)
                block5 = re.search(r"可甄选5★(.*)", raw, re.S)
                if not six and block6:
                    six = re.findall(r"\{\{干员头像\|([^|}]+)", block6.group(1))
                if not five and block5:
                    five = re.findall(r"\{\{干员头像\|([^|}]+)", block5.group(1))

            if is_kernel and ("甄选" in raw or "甄选" in link_page):
                series = "中坚甄选"
                name = f"甄选 {no}" if no else "中坚甄选"
                note = "自选干员池：可自选 6★/5★，无固定概率提升"
                # 甄选没有固定干员，只留一句说明
                six = five = []
            elif is_kernel:
                series = "中坚寻访"
                name = f"轮换 #{no}" if no else "中坚寻访"
                note = ""
            else:
                series = "标准寻访"
                name = f"轮换 #{no}" if no else "标准寻访"
                note = ""

            out.append(
                Banner(
                    name=name,
                    page=link_page or name,
                    series=series,
                    start=start,
                    end=end,
                    six=[item.strip() for item in six if item.strip()][:6],
                    five=[item.strip() for item in five if item.strip()][:6],
                    section=title,
                    note=note,
                )
            )
    return out


def parse_banners(text: str) -> List[Banner]:
    """解析 ``卡池一览/限时寻访`` 的表格。"""
    out: List[Banner] = []
    offset = 0
    for row in _table_rows(text):
        if len(row) < 2:
            continue
        name, page, series = _clean_link(row[0])
        raw_times = _TIME_RE.findall(row[1] or "")
        if len(raw_times) < 2 or not name:
            continue
        starts = _to_ts("{}-{}-{} {}:{}".format(*raw_times[0]))
        ends = _to_ts("{}-{}-{} {}:{}".format(*raw_times[1]))
        if not starts or not ends:
            continue
        six = re.findall(r"\{\{干员头像\|([^|}]+)", row[2] if len(row) > 2 else "")
        five = re.findall(r"\{\{干员头像\|([^|}]+)", row[3] if len(row) > 3 else "")
        out.append(
            Banner(
                name=name,
                page=page,
                series=series,
                start=starts,
                end=ends,
                six=[name.strip() for name in six if name.strip()],
                five=[name.strip() for name in five if name.strip()],
                section="",
            )
        )
        offset += 1
    return out


# ------------------------------------------------- 阶段更新 / 特殊卡池解析
_MONTH_DAY_RE = re.compile(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})")
_TIMELINE_RE = re.compile(r"\|\s*t(\d+)\s*=\s*([^\n]+)")
_CN_TIME_SPAN_RE = re.compile(
    r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})\s*[-~—－]\s*(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})"
)

# 阶段时间窗口：只关心最近两周已开放的和一个月内即将开放的
PHASE_LOOKBACK_DAYS = 14
PHASE_HORIZON_DAYS = 30


def _plain(text: str) -> str:
    """去掉颜色模板、链接、粗体等 wikitext 修饰，只留文字。"""
    out = text or ""
    for _ in range(4):
        new = re.sub(r"\{\{(?:color|cbox2|mdi|术语)[^{}]*?\|([^{}|]*)\}\}", r"\1", out)
        if new == out:
            break
        out = new
    out = re.sub(r"\{\{[^{}]*\}\}", "", out)
    out = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", out)
    out = re.sub(r"'''?", "", out)
    out = out.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return out.strip()


def _month_day_ts(month: int, day: int, hour: int, minute: int, year: int) -> Optional[int]:
    try:
        return int(datetime(year, month, day, hour, minute, tzinfo=CN_TZ).timestamp())
    except ValueError:
        return None


def _year_for(month: int, start_ts: Optional[int]) -> int:
    """按活动开启年份补年份，处理跨年（12 月底→1 月）的情况。

    公告里只写「1 月 10 日」不带年份，这里按「阶段月份比开启月份早约半年
    及以上就当次年」来推。边界取等号：7 月开启、阶段写在次年 1 月时月差
    正好 6，必须算次年（旧代码用严格小于，恰差 6 个月会推成同年、时间倒流）。
    这是启发式，极少数活动跨整年时仍可能有偏差。
    """
    if not start_ts:
        return datetime.now(CN_TZ).year
    start = datetime.fromtimestamp(start_ts, CN_TZ)
    year = start.year
    if month + 6 <= start.month:  # 例如活动在 12 月开启、阶段写在 1 月
        year += 1
    elif month > start.month + 6:  # 反过来（活动 1 月开启、阶段写在 12 月）
        year -= 1
    return year


@dataclass
class Phase:
    """活动里的内容更新节点：EX 关卡开放、赛季序列更新等。"""

    activity: str
    title: str
    start: Optional[int] = None
    end: Optional[int] = None
    note: str = ""
    source: str = ""

    def status(self, now: float) -> str:
        if not self.start:
            return "unknown"
        if now < self.start:
            return "upcoming"
        if self.end and now >= self.end:
            return "ended"
        return "current"

    def to_dict(self, now: float) -> Dict[str, Any]:
        status = self.status(now)
        if status == "upcoming":
            left = fmt_left(self.start - now).replace("剩 ", "") + "后开放"
        elif status == "current":
            # 节点一旦开放就是既成事实，右侧统一显示「已开放」，剩余时间看第二行
            left = "已开放"
        else:
            left = "已结束"
        return {
            "activity": self.activity,
            "title": self.title,
            "status": status,
            "start": fmt_ts(self.start, True),
            "end": fmt_ts(self.end, True),
            "note": self.note,
            "source": self.source,
            "span": fmt_ts(self.start, False) if not self.end else fmt_span(self.start, self.end),
            "left": left,
            "start_ts": self.start,
        }


def _announce_of(text: str) -> str:
    """从活动页的 ``{{活动信息}}`` 里取「公告」参数（该参数不是 SMW 属性，只能读正文）。"""
    block = re.search(r"\{\{活动信息(.*?)\n\}\}", text, re.S)
    if not block:
        return ""
    match = re.search(r"\|\s*公告\s*=\s*([^\n|]+)", block.group(1))
    return match.group(1).strip() if match else ""


def parse_timeline(text: str, activity: Activity) -> List[Phase]:
    """解析页面里的 ``{{活动时间轴}}``（卫戍协议这类赛季制玩法用它记节点）。"""
    block = re.search(r"\{\{活动时间轴(.*?)\n\}\}", text, re.S)
    if not block:
        return []
    out: List[Phase] = []
    for match in _TIMELINE_RE.finditer(block.group(1)):
        raw = match.group(2).strip()
        parts = raw.split(";;")
        stamp = _to_ts(parts[0])
        if not stamp:
            continue  # unknown 的时间点跳过
        title = _plain(parts[1]) if len(parts) > 1 else ""
        title = re.sub(r"///\w+", "", title).strip()
        if activity.title and title.startswith(activity.title):
            title = title[len(activity.title):].strip(" ·・,，")
        note = _plain(parts[4]) if len(parts) > 4 else ""
        if not title:
            continue
        out.append(
            Phase(
                activity=activity.title,
                title=title,
                start=stamp,
                end=None,
                note=note[:80],
                source="时间轴",
            )
        )
    return out


def parse_announce_phases(text: str, activity: Activity) -> List[Phase]:
    """解析活动公告里的「活动关卡将进行分段式开启」。"""
    out: List[Phase] = []
    name = activity.title
    body_text = text.replace("&lt;", "<").replace("&gt;", ">")
    for section_title, body in _split_sections(body_text):
        plain_title = _plain(section_title)
        if name and name not in plain_title and name.replace("「", "").replace("」", "") not in plain_title:
            continue
        if "分段式开启" not in body:
            continue
        blocks = re.split(r"◆\s*<第[一二三四五六七八九十]+段>", body)
        for chunk in blocks[1:]:
            span = _CN_TIME_SPAN_RE.search(chunk)
            if not span:
                continue
            year = _year_for(int(span.group(1)), activity.start)
            start = _month_day_ts(int(span.group(1)), int(span.group(2)),
                                  int(span.group(3)), int(span.group(4)), year)
            year2 = _year_for(int(span.group(5)), activity.start)
            end = _month_day_ts(int(span.group(5)), int(span.group(6)),
                                int(span.group(7)), int(span.group(8)), year2)
            areas = re.search(r"开放关卡[：:]\s*(.+)", chunk)
            title = _plain(areas.group(1)) if areas else "新关卡开放"
            title = re.sub(r"[【】]", "", title).strip(" 　")
            out.append(
                Phase(
                    activity=name,
                    title=title or "新关卡开放",
                    start=start,
                    end=end or activity.end,
                    note="",
                    source="公告",
                )
            )
    return out


def _announce_sections(text: str) -> List[Tuple[str, str]]:
    """公告页里带 ``寻访`` 且确实是卡池的小节（排除赠送、概率记录之类）。"""
    skip = ("赠送", "概率", "记录", "复刻", "更新说明", "限定寻访", "标准寻访", "中坚寻访")
    out: List[Tuple[str, str]] = []
    for title, body in _split_sections(text):
        if "寻访" not in title:
            continue
        if "活动时间" not in body and "开启时间" not in body:
            continue
        if any(word in title for word in skip):
            continue
        if not re.search(r"★{4,6}", body):
            continue
        out.append((title, body))
    return out


def parse_announce_banners(text: str, year_hint: Optional[int] = None) -> List[Banner]:
    """从活动公告里解析「特殊寻访」（卫戍寻访这类不进卡池一览的池子）。"""
    out: List[Banner] = []
    for title, body in _announce_sections(text):
        plain_title = _plain(title)
        span = _CN_TIME_SPAN_RE.search(body)
        if not span:
            continue
        year = _year_for(int(span.group(1)), year_hint)
        start = _month_day_ts(int(span.group(1)), int(span.group(2)),
                              int(span.group(3)), int(span.group(4)), year)
        year2 = _year_for(int(span.group(5)), year_hint)
        end = _month_day_ts(int(span.group(5)), int(span.group(6)),
                            int(span.group(7)), int(span.group(8)), year2)
        if not start or not end:
            continue
        bracket = re.search(r"【([^】]+)】", plain_title)
        name = bracket.group(1) if bracket else plain_title
        if name.endswith("寻访"):
            name = name  # 保留「卫戍寻访」这类完整叫法
        else:
            name = f"{name}寻访" if "寻访" not in name else name

        six: List[str] = []
        five: List[str] = []
        for line in body.splitlines():
            plain_line = _plain(line)
            # 兼容「★★★★★★（6★出率：2%）：Mon3tr / 烛煌 / ...」（跳过括号内自带冒号的出率说明）
            mark = re.search(r"(★{4,6})(?:\s*[（(][^）)]*[）)])?\s*[：:]\s*(.+)", plain_line)
            if not mark:
                continue
            names = [part.strip() for part in re.split(r"[\\/、,，]", mark.group(2)) if part.strip()]
            names = [re.sub(r"（.*?）|\(.*?\)|\[.*?\]", "", part).strip() for part in names]
            names = [part for part in names if part and "占" not in part and "出率" not in part]
            if len(mark.group(1)) == 6:
                six.extend(names)
            elif len(mark.group(1)) == 5:
                five.extend(names)

        out.append(
            Banner(
                name=name,
                page="",
                series="特殊寻访",
                start=start,
                end=end,
                six=six[:6],
                five=five[:6],
                section=plain_title,
                note="公告里的专属寻访，干员以卡池内说明为准",
                special=True,
            )
        )
    return out


# --------------------------------------------------------------------- 聚合
class Calendar:
    """活动 + 卡池的聚合器，带磁盘缓存。"""

    def __init__(
        self,
        prts: Prts,
        root: Optional[str] = None,
        ttl: float = 1800.0,
        lookback_days: int = ACTIVITY_LOOKBACK_DAYS,
    ) -> None:
        self.prts = prts
        self.root = root
        self.ttl = ttl
        self.lookback_days = lookback_days
        self._lock = threading.Lock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_ts: float = 0.0
        if root:
            os.makedirs(root, exist_ok=True)

    # ---------------------------------------------------------- 原始抓取
    def _ask_query(self, now: float, refresh: bool = False) -> Dict[str, Any]:
        since = datetime.fromtimestamp(now - self.lookback_days * 86400, CN_TZ).strftime("%Y-%m-%d")
        query = (
            "[[分类:有活动信息的页面]]"
            f"[[活动开始时间cn::>>{since}]]"
            "|?名称|?名称缩短|?活动开始时间#ISO|?活动结束时间#ISO|?兑换结束时间#ISO"
            "|?分类|?标题图文件名|?活动类型|?公告"
            "|sort=活动开始时间|order=desc"
            f"|limit={ACTIVITY_LIMIT}"
        )
        return self.prts.api(
            {"action": "ask", "query": query},
            cache_key=f"calendar:ask:v4:{since}",
            refresh=refresh,
            max_age=self.ttl,
        )

    @staticmethod
    def _hydrate_activities(raw: Any) -> Optional[List[Activity]]:
        if not isinstance(raw, list):
            return None
        out: List[Activity] = []
        for item in raw:
            if not isinstance(item, dict):
                return None
            try:
                out.append(Activity(**item))
            except TypeError:
                return None
        return out

    @staticmethod
    def _hydrate_banners(raw: Any) -> Optional[List[Banner]]:
        if not isinstance(raw, list):
            return None
        out: List[Banner] = []
        for item in raw:
            if not isinstance(item, dict):
                return None
            try:
                out.append(Banner(**item))
            except TypeError:
                return None
        return out

    def activities(self, now: Optional[float] = None, refresh: bool = False) -> List[Activity]:
        now = time.time() if now is None else now
        with self._lock:
            if not refresh:
                cached = self._hydrate_activities(self._read_disk("activities", self.ttl))
                if cached is not None:
                    return cached
            try:
                data = self._ask_query(now, refresh=refresh)
            except (PrtsError, HttpError):
                stale = self._hydrate_activities(self._read_disk("activities", None))
                if stale is not None:
                    return stale
                raise
            items = parse_activity_ask(data)
            self._attach_revisions(items, refresh=refresh)
            self._write_disk("activities", [item.__dict__ for item in items])
            return items

    def _attach_revisions(self, items: Sequence[Activity], refresh: bool = False) -> None:
        """给常驻玩法补上「页面最后一次编辑时间」，用于判断近期是否有更新。

        只查常驻玩法（通常 1~3 个）—— MediaWiki 的 ``rvlimit`` 只能配单个标题，
        逐个查既省请求数量也够快，结果按天缓存。
        """
        pages = [item.page for item in items if item.page and item.permanent]
        if not pages:
            return
        stamps: Dict[str, int] = {}
        if not refresh:
            cached = self._read_disk("revisions", self.ttl)
            if isinstance(cached, dict):
                stamps = {str(k): int(v) for k, v in cached.items() if v}
        missing = [page for page in pages if page not in stamps]
        fetched: Dict[str, int] = {}
        for page in missing:
            try:
                fetched.update(self.revisions([page], refresh=refresh))
            except (PrtsError, HttpError):
                continue
        if fetched:
            stamps.update(fetched)
            self._write_disk("revisions", stamps)
        for item in items:
            item.revision = stamps.get(item.page)

    def revisions(self, pages: Sequence[str], refresh: bool = False) -> Dict[str, int]:
        """取页面最后编辑时间（每个标题一次请求，``rvlimit`` 不能配多标题）。"""
        out: Dict[str, int] = {}
        for page in list(pages)[:8]:
            try:
                data = self.prts.api(
                    {
                        "action": "query",
                        "prop": "revisions",
                        "rvprop": "timestamp",
                        "rvlimit": 1,
                        "titles": page,
                    },
                    cache_key=f"calendar:revision:{page}",
                    refresh=refresh,
                    max_age=self.ttl,
                )
            except (PrtsError, HttpError):
                continue
            for row in ((data.get("query") or {}).get("pages") or {}).values():
                title = str(row.get("title") or page)
                revs = row.get("revisions") or []
                if not revs:
                    continue
                raw = str((revs[0] or {}).get("timestamp") or "")
                try:
                    dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                out[title] = int(dt.timestamp())
        return out

    def banners(
        self,
        refresh: bool = False,
        activities: Optional[Sequence[Activity]] = None,
    ) -> List[Banner]:
        if not refresh:
            cached = self._hydrate_banners(self._read_disk("banners", self.ttl))
            if cached is not None:
                return cached

        if activities is None:
            try:
                activities = self.activities()
            except PrtsError:
                activities = []

        with self._lock:
            if not refresh:
                cached = self._hydrate_banners(self._read_disk("banners", self.ttl))
                if cached is not None:
                    return cached

            items: List[Banner] = []
            partial_fail = False
            try:
                items.extend(parse_banners(self.prts.wikitext(BANNER_PAGE, refresh=refresh, max_age=self.ttl)))
            except PrtsError:
                partial_fail = True
            try:
                items.extend(parse_rotating_banners(self.prts.wikitext(BANNER_PAGE_ALL, refresh=refresh, max_age=self.ttl)))
            except PrtsError:
                partial_fail = True

            # 公告里的专属寻访（卫戍寻访这类不进卡池一览的池子）
            for activity in activities:
                if not activity.page:
                    continue
                try:
                    page_text = self._page_text(activity.page, refresh=refresh)
                except PrtsError:
                    continue
                announce = activity.announce or _announce_of(page_text)
                if not announce:
                    continue
                page = announce.split("#")[0].strip()
                if not page:
                    continue
                try:
                    text = self._page_text(page, refresh=refresh)
                except PrtsError:
                    continue
                for banner in parse_announce_banners(text, activity.start):
                    banner.section = activity.title
                    items.append(banner)

            if partial_fail:
                stale = self._hydrate_banners(self._read_disk("banners", None))
                if stale is not None:
                    return stale
                if not items:
                    raise PrtsError("卡池一览暂时读不出来")

            # 同一池子可能被卡池一览/活动公告两处各收一次（如公告版「卫戍寻访」vs 正式「卫戍寻访01」）。
            # 同期并存的不同正式池（含不同编号的同类池如「联合行动24」vs「联合行动25」、限定池 + 联合行动）
            # 绝不互相覆盖。
            def _norm_bname(raw_name: str, strip_digits: bool = False) -> str:
                s = (raw_name or "").strip()
                if strip_digits:
                    s = re.sub(r"[\s·・#0-9]+$", "", s)
                s = re.sub(r"寻访$", "", s).strip()
                return s or (raw_name or "").strip()

            def _same_banner(a: Banner, b: Banner) -> bool:
                if (a.start, a.end) != (b.start, b.end):
                    return False
                if a.is_rotating != b.is_rotating:
                    return False
                if a.is_rotating and b.is_rotating and (a.section or "") != (b.section or ""):
                    return False
                exact_a, exact_b = _norm_bname(a.name, False), _norm_bname(b.name, False)
                if exact_a and exact_b and exact_a == exact_b:
                    return True
                # 仅当至少一方来自公告特殊寻访时，才放宽去尾号匹配（如「卫戍寻访」与「卫戍寻访01」）
                if a.special or b.special:
                    na, nb = _norm_bname(a.name, True), _norm_bname(b.name, True)
                    if na and nb and (na == nb or na in nb or nb in na):
                        return True
                if a.six and b.six and (set(a.six) & set(b.six)):
                    return True
                return False

            def _prefer_banner(new: Banner, old: Banner) -> Banner:
                if len(new.six) != len(old.six):
                    return new if len(new.six) > len(old.six) else old
                if old.series == "特殊寻访" and new.series != "特殊寻访":
                    return new
                if new.series == "特殊寻访" and old.series != "特殊寻访":
                    return old
                return new if len(new.name or "") > len(old.name or "") else old

            unique: List[Banner] = []
            for item in items:
                merged_idx = next((i for i, old in enumerate(unique) if _same_banner(item, old)), None)
                if merged_idx is None:
                    unique.append(item)
                else:
                    unique[merged_idx] = _prefer_banner(item, unique[merged_idx])
            unique.sort(key=lambda item: (-item.start, item.name or ""))
            # 部分页面抓取失败时不覆盖磁盘缓存，避免用残缺卡池列表污染后续 30 分钟
            if not partial_fail:
                self._write_disk("banners", [item.__dict__ for item in unique])
            return unique

    # ------------------------------------------------------------ 磁盘缓存
    def _page_text(self, page: str, refresh: bool = False) -> str:
        """取页面 wikitext，带磁盘缓存（阶段/公告解析要读好几个页面）。"""
        key = "page-" + hashlib.md5(page.encode("utf-8")).hexdigest()[:12]
        if not refresh:
            cached = self._read_disk(key, self.ttl)
            if isinstance(cached, str):
                return cached
        text = self.prts.wikitext(page, refresh=refresh, max_age=self.ttl)
        self._write_disk(key, text)
        return text

    def phases(
        self,
        activities: Optional[Sequence[Activity]] = None,
        now: Optional[float] = None,
        refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """活动里的内容更新节点（EX 关卡开放、赛季序列更新等）。"""
        now = time.time() if now is None else now
        if activities is None:
            activities = self.activities(now)
        pages: List[Tuple[Activity, str]] = []
        for activity in activities:
            if not activity.page:
                continue
            status = activity.status(now)
            recent = activity.recent_ts() or 0
            if status == "ended" and now - (activity.end or 0) > RECENT_END_DAYS * 86400:
                continue
            if status == "unknown" and (not recent or now - recent > PERMANENT_RECENT_DAYS * 86400):
                continue
            pages.append((activity, activity.page))

        rows: List[Phase] = []
        for activity, page in pages:
            try:
                text = self._page_text(page, refresh=refresh)
            except PrtsError:
                continue
            found = parse_timeline(text, activity)
            announce = activity.announce or _announce_of(text)
            if announce:
                announce_page = announce.split("#")[0].strip()
                if announce_page:
                    try:
                        announce_text = self._page_text(announce_page, refresh=refresh)
                        found.extend(parse_announce_phases(announce_text, activity))
                    except PrtsError:
                        pass
            rows.extend(found)

        # 去重 + 只留最近与一个月内的节点
        seen = set()
        out: List[Dict[str, Any]] = []
        for phase in rows:
            if not phase.start:
                continue
            key = (phase.activity, phase.title, phase.start)
            if key in seen:
                continue
            seen.add(key)
            if phase.start < now - PHASE_LOOKBACK_DAYS * 86400:
                continue
            if phase.start > now + PHASE_HORIZON_DAYS * 86400:
                continue
            out.append(phase.to_dict(now))
        out.sort(key=lambda row: (row["start_ts"] or 0))
        return out

    def _path(self, name: str) -> Optional[str]:
        if not self.root:
            return None
        return os.path.join(self.root, f"{name}.json")

    def _read_disk(self, name: str, ttl: Optional[float]) -> Optional[Any]:
        path = self._path(name)
        if not path or not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                blob = json.load(fh)
        except Exception:
            return None
        if not isinstance(blob, dict):
            return None
        if ttl is not None and time.time() - float(blob.get("ts", 0) or 0) > ttl:
            return None
        return blob.get("data")

    def _write_disk(self, name: str, data: Any) -> None:
        path = self._path(name)
        if not path:
            return
        try:
            atomic_write_text(path, json.dumps({"ts": time.time(), "data": data}, ensure_ascii=False))
        except Exception:
            pass

    # -------------------------------------------------------------- 快照
    def snapshot(self, now: Optional[float] = None, refresh: bool = False) -> Dict[str, Any]:
        """当前版本全景：进行中 / 即将开启 / 刚结束的活动与卡池。"""
        now = time.time() if now is None else now
        activities = self.activities(now, refresh=refresh)
        banners = self.banners(refresh=refresh, activities=activities)

        def bucket(items: Sequence[Any]) -> Dict[str, List[Any]]:
            out = {"current": [], "upcoming": [], "ended": []}
            for item in items:
                if isinstance(item, Activity) and not item.keep(now):
                    continue
                status = item.status(now)
                if status == "ended":
                    end = item.end or 0
                    if now - end > RECENT_END_DAYS * 86400:
                        continue
                if status in out:
                    out[status].append(item.to_dict(now))
            return out

        return {
            "updated": datetime.fromtimestamp(now, CN_TZ).strftime("%Y-%m-%d %H:%M"),
            "now": now,
            "activities": bucket(activities),
            "banners": bucket(banners),
            "permanent": self._permanent_rows(activities, now),
            "phases": self.phases(activities, now, refresh=refresh),
        }

    def _permanent_rows(self, activities: Sequence[Activity], now: float) -> List[Dict[str, Any]]:
        """常驻玩法里近期有动静的那几个（黑流树海 DLC、卫戍协议之类）。"""
        rows: List[Dict[str, Any]] = []
        for item in activities:
            if not item.permanent:
                continue
            recent = item.recent_ts() or 0
            # 排除尚未开放的未来常驻玩法（recent > now），避免被夹成「今天更新 / 新开放」
            if not recent or recent > now or now - recent > PERMANENT_RECENT_DAYS * 86400:
                continue
            row = item.to_dict(now)
            row["updated"] = fmt_ts(recent, True)
            row["days_ago"] = max(0, int((now - recent) // 86400))
            # 「新开放」只给已开启且在最近两周内的玩法
            row["new_season"] = bool(item.start and item.start <= now and now - item.start <= 14 * 86400)
            rows.append(row)
        rows.sort(key=lambda row: row.get("days_ago", 999))
        return rows

    # ---------------------------------------------------- 即将结束（播报）
    def ending_soon(self, now: Optional[float] = None, hours: float = 24.0,
                    missed_grace: float = 0.0) -> List[Dict[str, Any]]:
        """「即将结束」以及刚结束的活动与卡池（供结束提醒用）。

        ``hours``：结束时间距现在不超过这么多小时的才算「即将结束」。
        ``missed_grace``：额外纳入「已结束但不超过这么久」的项，供机器人错过
        窗口后补一句「已经结束」（0 表示不纳入，保持旧行为）。
        """
        now = time.time() if now is None else now
        deadline = now + hours * 3600
        grace_floor = now - missed_grace if missed_grace > 0 else now

        def wanted(end: Optional[float]) -> bool:
            if not end:
                return False
            if end <= now:
                return missed_grace > 0 and end >= grace_floor
            return end <= deadline

        out: List[Dict[str, Any]] = []
        acts = self.activities(now)
        for item in acts:
            if item.permanent or item.is_maintenance or not wanted(item.end):
                continue
            row = item.to_dict(now)
            row["type"] = "activity"
            row["end_ts"] = item.end
            out.append(row)
        try:
            bans = self.banners(activities=acts)
        except Exception:
            bans = []
        for banner in bans:
            if banner.permanent or not wanted(banner.end):
                continue
            row = banner.to_dict(now)
            row["type"] = "banner"
            row["end_ts"] = banner.end
            out.append(row)
        out.sort(key=lambda row: row.get("end") or "")
        return out

    def starting_soon(self, now: Optional[float] = None, grace_hours: float = 12.0) -> List[Dict[str, Any]]:
        """已经开始、且开始时间在 grace 窗口内的活动/卡池（供开播提醒用）。

        窗口的存在让机器人开播时若刚好不在线，恢复后也能补一句「已开启」，
        而不是整条提醒消失。常驻玩法不算「开始」。
        """
        now = time.time() if now is None else now
        floor = now - grace_hours * 3600

        def wanted(start: Optional[float]) -> bool:
            return bool(start) and floor <= start <= now

        out: List[Dict[str, Any]] = []
        acts = self.activities(now)
        for item in acts:
            if item.permanent or item.is_maintenance or not wanted(item.start):
                continue
            row = item.to_dict(now)
            row["type"] = "activity"
            row["start_ts"] = item.start
            out.append(row)
        try:
            bans = self.banners(activities=acts)
        except Exception:
            bans = []
        for banner in bans:
            if banner.permanent or not wanted(banner.start):
                continue
            row = banner.to_dict(now)
            row["type"] = "banner"
            row["start_ts"] = banner.start
            out.append(row)
        out.sort(key=lambda row: row.get("start_ts") or 0, reverse=True)
        return out

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        snap = self.snapshot(now)
        return {
            "activities": len(self.activities(now)),
            "banners": len(self.banners()),
            "current": len(snap["activities"]["current"]),
            "upcoming": len(snap["activities"]["upcoming"]),
        }
