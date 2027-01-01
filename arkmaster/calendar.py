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
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .net import HttpError, atomic_write_text
from .prts import Prts, PrtsError

_LOG = logging.getLogger(__name__)

CN_TZ = timezone(timedelta(hours=8))

ACTIVITY_PAGE = "活动一览"
BANNER_PAGE = "卡池一览/限时寻访"
# 主页面里还有常驻标准寻访 / 常驻中坚寻访&中坚甄选 / 新人特惠寻访
BANNER_PAGE_ALL = "卡池一览"
# PRTS 官方维护的国服基础排期（含资源关卡全开起止 cndlystart / cndlyend）
GAMEINFO_BASE_PAGE = "PRTS:Gameinfo/国服/基础"
_GAMEINFO_LST_RE = re.compile(
    r"""<section\b[^>]*\bbegin\s*=\s*["']?(cndlystart|cndlyend)["']?[^>]*/?>([^<]*)<section\b[^>]*\bend\s*=\s*["']?\1["']?[^>]*/?>""",
    re.S | re.I,
)

# 活动查询窗口：只关心最近结束、进行中与即将开启的活动
ACTIVITY_LOOKBACK_DAYS = 120
ACTIVITY_LIMIT = 60

# 「刚结束没多久」的判定上限（天）
RECENT_END_DAYS = 14

# 超过这个时长的条目是常驻玩法或长期页面，不算「版本活动」
MAX_EVENT_DAYS = 120

# 常驻玩法「近期有更新」的判定窗口（天）：7 天内放「近期更新」板块，满 7 天自动移回「常驻活动」
PERMANENT_UPDATE_WINDOW_DAYS = 7
PERMANENT_RECENT_DAYS = 150
PERMANENT_KINDS = ("集成战略", "整合战略", "生息演算", "卫戍协议")

# 明日方舟国服每日资源本开放表（PRTS「关卡一览/资源收集」核验；国服每日 04:00 刷新）
# weekday: 0=周一, 1=周二, 2=周三, 3=周四, 4=周五, 5=周六, 6=周日
_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_DAILY_SUPPLY_STAGES: Tuple[Tuple[str, str, str, str, Tuple[int, ...]], ...] = (
    ("LS", "战术演习", "作战记录", "每天", (0, 1, 2, 3, 4, 5, 6)),
    ("CE", "货物运送", "龙门币", "二四六日", (1, 3, 5, 6)),
    ("AP", "粉碎防御", "采购凭证", "一四六日", (0, 3, 5, 6)),
    ("CA", "空中威胁", "技巧概要", "二三五日", (1, 2, 4, 6)),
    ("SK", "资源保障", "碳素建材", "一三五六", (0, 2, 4, 5)),
)
_DAILY_CHIP_STAGES: Tuple[Tuple[str, str, str, str, Tuple[int, ...]], ...] = (
    ("PR-A", "固若金汤", "重装 · 医疗芯片", "一四五日", (0, 3, 4, 6)),
    ("PR-B", "摧枯拉朽", "狙击 · 术师芯片", "一二五六", (0, 1, 4, 5)),
    ("PR-C", "势不可挡", "先锋 · 辅助芯片", "三四六日", (2, 3, 5, 6)),
    ("PR-D", "身先士卒", "近卫 · 特种芯片", "二三六日", (1, 2, 5, 6)),
)


def parse_gameinfo_resource_all_open(text: str) -> Optional[Tuple[int, int]]:
    """从 ``PRTS:Gameinfo/国服/基础`` 解析资源关卡限时全开的 ``(start_ts, end_ts)`` 区间。"""
    if not text:
        return None
    fields: Dict[str, str] = {}
    for m in _GAMEINFO_LST_RE.finditer(text):
        key = m.group(1).strip().lower()
        if key in ("cndlystart", "cndlyend"):
            fields[key] = m.group(2).strip()
    start_ts = _to_ts(fields.get("cndlystart", ""))
    end_ts = _to_ts(fields.get("cndlyend", ""))
    if start_ts and end_ts and end_ts > start_ts:
        return (start_ts, end_ts)
    return None


def daily_resources(
    now: Optional[float] = None,
    activities: Optional[Sequence["Activity"]] = None,
    *,
    all_open_window: Optional[Tuple[int, int]] = None,
) -> Dict[str, Any]:
    """计算明日方舟国服当日开放的资源本（物资筹备 + 芯片搜索，严格按 04:00 刷新）。"""
    now = time.time() if now is None else now
    cn_now = datetime.fromtimestamp(now, CN_TZ)
    # 国服 04:00 换日：00:00~03:59 仍属前一天开放周期
    game_dt = cn_now - timedelta(hours=4)
    wd = game_dt.weekday()
    next_reset = (game_dt + timedelta(days=1)).replace(hour=4, minute=0, second=0, microsecond=0)
    reset_sec = max(0.0, (next_reset - cn_now).total_seconds())
    if reset_sec < 3600:
        reset_left = f"{max(1, int(reset_sec // 60))} 分钟后轮换"
    else:
        reset_left = f"{reset_sec / 3600:.1f} 小时后轮换"

    all_open = False
    if all_open_window is not None:
        w_start, w_end = all_open_window
        all_open = bool(w_start and w_end and w_start <= now < w_end)
    else:
        for act in activities or ():
            try:
                if act.status(now) != "current":
                    continue
                blob = f"{act.name} {act.short} {act.kind}"
                if "资源收集" in blob and any(k in blob for k in ("全天", "全开放", "全部开放")):
                    all_open = True
                    break
            except Exception:
                continue

    def _build(rows: Tuple[Tuple[str, str, str, str, Tuple[int, ...]], ...]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for code, name, reward, days_text, weekdays in rows:
            out.append({
                "code": code,
                "name": name,
                "reward": reward,
                "days_text": days_text,
                "open": bool(all_open or (wd in weekdays)),
            })
        return out

    return {
        "weekday": wd,
        "weekday_cn": _WEEKDAY_CN[wd],
        "game_date": game_dt.strftime("%m-%d"),
        "after_midnight": cn_now.hour < 4,
        "reset_left": reset_left,
        "all_open": all_open,
        "supply": _build(_DAILY_SUPPLY_STAGES),
        "chip": _build(_DAILY_CHIP_STAGES),
    }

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
        """常驻玩法：跨度很长（集成战略、生息演算、卫戍协议等）。"""
        if self.span_days > MAX_EVENT_DAYS:
            return True
        if self.kind in ("集成战略", "整合战略", "生息演算") and self.span_days > 60:
            return True
        return False

    def status(self, now: float) -> str:
        if self.start and now < self.start:
            return "upcoming"
        if self.end and now >= self.end:
            return "ended"
        if self.end:
            if not self.start and (self.end - now) > MAX_EVENT_DAYS * 86400:
                return "unknown"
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


_OTHER_BANNER_KEYWORDS = (
    "联合行动",
    "定向甄选",
    "卫戍寻访",
    "前路回响",
    "跨年欢庆",
    "新人特惠",
    "特殊寻访",
    "回溯",
    "自选",
)
_FLAGSHIP_BANNER_KEYWORDS = ("限定", "庆典", "春节", "新春", "夏季", "联动", "精英")


def banner_sort_key(item: Any) -> Tuple[int, int, int, str]:
    """卡池展示排序键：当期活动卡池(0) > 其他类型卡池(1) > 标准寻访(2) > 中坚寻访(3)。"""
    if isinstance(item, dict):
        series = str(item.get("series") or "")
        section = str(item.get("section") or "")
        name = str(item.get("calendar_name") or item.get("name") or "")
        special = bool(item.get("special"))
        start = int(item.get("start_ts") or 0)
    else:
        series = str(getattr(item, "series", "") or "")
        section = str(getattr(item, "section", "") or "")
        name = str(getattr(item, "name", "") or "")
        special = bool(getattr(item, "special", False))
        start = int(getattr(item, "start", 0) or 0)

    joined = f"{series} {section} {name}"
    if "中坚" in series or "中坚" in section:
        tier, sub = 3, 0
    elif "标准" in series or ("常驻" in section and "标准" in section):
        tier, sub = 2, 0
    elif special or any(kw in joined for kw in _OTHER_BANNER_KEYWORDS):
        tier, sub = 1, 0
    else:
        tier = 0
        sub = 0 if any(kw in joined for kw in _FLAGSHIP_BANNER_KEYWORDS) else 1
    return (tier, sub, -start, name)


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
    image: str = ""
    shop_ops: List[str] = field(default_factory=list)
    limited_ops: List[str] = field(default_factory=list)
    source_maintenance: bool = False

    @property
    def is_maintenance(self) -> bool:
        """来自维护/沙盒/模板页的占位卡池，不参与展示与播报。"""
        return bool(
            self.source_maintenance
            or _NON_CONTENT_NS_RE.match(self.page or "")
            or _NON_CONTENT_NS_RE.match(self.name or "")
            or _NON_CONTENT_NS_RE.match(self.section or "")
        )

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
        progress: Optional[float] = None
        if status == "current" and self.start and self.end and self.end > self.start:
            progress = round(max(0.0, min(1.0, (now - self.start) / (self.end - self.start))) * 100.0, 1)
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
            "progress": progress,
            "six": "、".join(self.six) or "—",
            "five": "、".join(self.five) or "—",
            "six_list": list(self.six),
            "five_list": list(self.five),
            "shop_ops": list(self.shop_ops),
            "limited_ops": list(self.limited_ops),
            "image": self.image,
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
    if not isinstance(data, dict):
        return []
    query = data.get("query")
    if not isinstance(query, dict):
        return []
    results = query.get("results")
    if not isinstance(results, dict):
        return []
    out: List[Activity] = []
    for page_title, item in results.items():
        if not isinstance(item, dict):
            continue
        prints = item.get("printouts")
        if not isinstance(prints, dict):
            prints = {}

        def first(key: str, _prints: Dict[str, Any] = prints) -> str:
            values = _prints.get(key)
            if not isinstance(values, list) or not values:
                return ""
            value = values[0]
            if isinstance(value, dict):
                return str(value.get("fulltext") or value.get("timestamp") or "")
            return str(value)

        def ts(key: str, _prints: Dict[str, Any] = prints) -> Optional[int]:
            values = _prints.get(key)
            if not isinstance(values, list) or not values:
                return None
            value = values[0]
            if isinstance(value, dict) and value.get("timestamp"):
                try:
                    return int(value["timestamp"])
                except (TypeError, ValueError):
                    return None
            return _to_ts(str(value))

        cats: List[str] = []
        raw_cats = prints.get("分类")
        for cat in (raw_cats if isinstance(raw_cats, list) else []):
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


def _split_top_double_pipe(text: str) -> List[str]:
    """按顶层 ``||`` 切分单元格，忽略 ``{{...}}`` 与 ``[[...]]`` 内部的 ``||``。"""
    parts: List[str] = []
    buf: List[str] = []
    db = dl = 0
    i, n = 0, len(text)
    while i < n:
        if text.startswith("{{", i):
            db += 1
            buf.append("{{")
            i += 2
            continue
        if text.startswith("}}", i) and db > 0:
            db -= 1
            buf.append("}}")
            i += 2
            continue
        if text.startswith("[[", i):
            dl += 1
            buf.append("[[")
            i += 2
            continue
        if text.startswith("]]", i) and dl > 0:
            dl -= 1
            buf.append("]]")
            i += 2
            continue
        if db == 0 and dl == 0 and text.startswith("||", i):
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(text[i])
        i += 1
    parts.append("".join(buf))
    return parts


def _table_rows(text: str) -> Iterable[List[str]]:
    """按 ``|-`` 切出顶层表格的行，忽略嵌套表格内容并保留单元格续行。"""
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
            row.extend(_strip_attrs(part) for part in _split_top_double_pipe(line[2:]))
        elif line.startswith("|"):
            body_line = line[1:]
            if "||" in body_line:
                row.extend(_strip_attrs(part) for part in _split_top_double_pipe(body_line))
            else:
                row.append(_strip_attrs(body_line))
        elif line and not line.startswith("!") and row:
            row[-1] = row[-1] + "\n" + line
    if row:
        yield row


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


_ATTR_RE = re.compile(
    r"^[ \t]*[a-zA-Z-]+[ \t]*=[ \t]*(?:\"[^\"]*\"|'[^']*'|[^\s|=]+)"
    r"(?:[ \t]+[a-zA-Z-]+[ \t]*=[ \t]*(?:\"[^\"]*\"|'[^']*'|[^\s|=]+))*[ \t]*\|"
)
_SECTION_RE = re.compile(r"^(==+)[ \t]*([^\r\n]+?)[ \t]*\1[ \t]*$", re.M)


def _strip_attrs(cell: str) -> str:
    """去掉 ``|style="..."|`` 这类单元格属性。"""
    text = cell
    for _ in range(3):
        new = _ATTR_RE.sub("", text, count=1)
        if new == text:
            break
        text = new
    return text


def _split_sections(text: str, level: Optional[int] = None) -> List[Tuple[str, str]]:
    """按 ``== 标题 ==``（或指定层级）切出 ``(标题, 正文)``。"""
    if level is not None:
        eq = "=" * max(1, int(level))
        pat = re.compile(rf"^{eq}(?!=)[ \t]*([^\r\n]+?)[ \t]*(?<!=){eq}[ \t]*$", re.M)
        marks = [(m.start(), m.group(1).strip()) for m in pat.finditer(text)]
    else:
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
            cells.extend(_strip_attrs(part) for part in _split_top_double_pipe(text[2:]))
        elif text.startswith("|") and not text.startswith("|+"):
            body_line = text[1:]
            if "||" in body_line:
                cells.extend(_strip_attrs(part) for part in _split_top_double_pipe(body_line))
            else:
                cells.append(_strip_attrs(body_line))
        elif text and not text.startswith("!") and cells:
            cells[-1] = cells[-1] + "\n" + text
    return cells


_FILE_IMAGE_RE = re.compile(r"\[\[(?:文件|File)\s*:\s*([^\]|]+)", re.I)
_OP_TPL_RE = re.compile(r"\{\{干员头像\|([^|}]+)([^}]*)\}\}")


def _extract_file_image(text: str) -> str:
    """从单元格或公告里提取 ``[[文件:xxx.jpg|...]]`` 的官方图片文件名。"""
    m = _FILE_IMAGE_RE.search(text or "")
    if not m:
        return ""
    name = m.group(1).strip()
    if name.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return name
    return ""


def _extract_op_flags(text: str) -> Tuple[List[str], List[str], List[str]]:
    """从 ``{{干员头像|名称|shop=1|limited=1}}`` 提取 (干员列表, 进店列表, 限定列表)。"""
    names: List[str] = []
    shop_ops: List[str] = []
    limited_ops: List[str] = []
    for m in _OP_TPL_RE.finditer(text or ""):
        op_name = m.group(1).strip()
        if not op_name:
            continue
        if op_name not in names:
            names.append(op_name)
        extra = m.group(2) or ""
        if re.search(r"\bshop2?\s*=\s*1\b", extra, re.I) and op_name not in shop_ops:
            shop_ops.append(op_name)
        if re.search(r"\blimited\s*=\s*1\b", extra, re.I) and op_name not in limited_ops:
            limited_ops.append(op_name)
    return names, shop_ops, limited_ops


def parse_rotating_banners(text: str) -> List[Banner]:
    """解析 ``卡池一览`` 主页面里的常驻标准 / 中坚 / 新人特惠寻访。

    这些池子按两周轮换，行里通常没有名字，只有序号和图片，所以名字按系列补。
    """
    out: List[Banner] = []
    for title, body in _split_sections(text, level=2):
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
                raw_matches = [m.group(0) for m in _TIME_RE.finditer(cell)]
                if not raw_matches:
                    continue
                start = _to_ts(raw_matches[0]) or 0
                if len(raw_matches) > 1:
                    end = _to_ts(raw_matches[1]) or 0
                elif "起" in cell:
                    end = 0
                time_idx = idx
                break
            if not start or time_idx < 0:
                continue

            image_name = ""
            for cell in cells[:time_idx]:
                image_name = _extract_file_image(cell)
                if image_name:
                    break
            if not image_name:
                image_name = _extract_file_image(raw)

            link_page = ""
            for cell in cells:
                match = re.search(r"\[\[(?!文件:|File:)([^\]|]+)(?:\|([^\]]+))?\]\]", cell)
                if match:
                    link_page = match.group(1).strip()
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

            six: List[str] = []
            five: List[str] = []
            shop_ops: List[str] = []
            limited_ops: List[str] = []
            rest = [cell for cell in cells[time_idx + 1:]]
            if len(rest) >= 2:
                six, s6, l6 = _extract_op_flags(rest[0])
                five, s5, l5 = _extract_op_flags(rest[1])
                shop_ops = list(dict.fromkeys(s6 + s5))
                limited_ops = list(dict.fromkeys(l6 + l5))
            if not six or not five:
                block6 = re.search(r"可甄选6★(.*?)(?=可甄选5★|\Z)", raw, re.S)
                block5 = re.search(r"可甄选5★(.*)", raw, re.S)
                if not six and block6:
                    six, _, _ = _extract_op_flags(block6.group(1))
                if not five and block5:
                    five, _, _ = _extract_op_flags(block5.group(1))

            if is_kernel and ("甄选" in raw or "甄选" in link_page):
                series = "中坚甄选"
                name = f"甄选 {no}" if no else "中坚甄选"
                note = "自选干员池：可自选 6★/5★，无固定概率提升"
                # 甄选没有固定干员，只留一句说明（独立空列表避免共享可变引用）
                six, five = [], []
                shop_ops, limited_ops = [], []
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
                    image=image_name,
                    shop_ops=shop_ops,
                    limited_ops=limited_ops,
                )
            )
    return out


def parse_banners(text: str) -> List[Banner]:
    """解析 ``卡池一览/限时寻访`` 的表格。"""
    out: List[Banner] = []
    for row in _table_rows(text):
        if len(row) < 2:
            continue
        image_name = _extract_file_image(row[0] or "")
        name, page, series = _clean_link(row[0])
        raw_matches = [m.group(0) for m in _TIME_RE.finditer(row[1] or "")]
        if len(raw_matches) < 2 or not name:
            continue
        starts = _to_ts(raw_matches[0])
        ends = _to_ts(raw_matches[1])
        if not starts or not ends:
            continue
        six, s6, l6 = _extract_op_flags(row[2] if len(row) > 2 else "")
        five, s5, l5 = _extract_op_flags(row[3] if len(row) > 3 else "")
        out.append(
            Banner(
                name=name,
                page=page,
                series=series,
                start=starts,
                end=ends,
                six=[n.strip() for n in six if n.strip()],
                five=[n.strip() for n in five if n.strip()],
                section="",
                image=image_name,
                shop_ops=list(dict.fromkeys(s6 + s5)),
                limited_ops=list(dict.fromkeys(l6 + l5)),
            )
        )
    return out


# ------------------------------------------------- 阶段更新 / 特殊卡池解析
_MONTH_DAY_RE = re.compile(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})")
_TIMELINE_RE = re.compile(r"\|\s*t(\d+)\s*=\s*([^\n]+)")
_CN_TIME_SPAN_RE = re.compile(
    r"(?:(\d{4})年\s*|(次年)\s*)?(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})"
    r"\s*[-~～—–－至]\s*"
    r"(?:(\d{4})年\s*|(次年)\s*)?(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})"
)
_HTML_BR_RE = re.compile(r"<br\s*/?>", re.I)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")


def _parse_cn_span(span: re.Match, anchor_ts: Optional[int]) -> Tuple[Optional[int], Optional[int]]:
    """解析中文起止时间区间，兼容显式年份/次年/波浪号，并以 start 为锚点保证跨年 end > start。"""
    y1_str, next1, m1, d1, h1, mi1, y2_str, next2, m2, d2, h2, mi2 = span.groups()
    m1_i, d1_i, h1_i, mi1_i = int(m1), int(d1), int(h1), int(mi1)
    m2_i, d2_i, h2_i, mi2_i = int(m2), int(d2), int(h2), int(mi2)
    base_year = datetime.fromtimestamp(anchor_ts, CN_TZ).year if anchor_ts else datetime.now(CN_TZ).year
    if y1_str:
        year1 = int(y1_str)
    elif next1:
        year1 = base_year + 1
    else:
        year1 = _year_for(m1_i, anchor_ts)
    start = _month_day_ts(m1_i, d1_i, h1_i, mi1_i, year1)
    if not start:
        return None, None
    if y2_str:
        year2 = int(y2_str)
    elif next2:
        year2 = year1 + 1
    else:
        year2 = _year_for(m2_i, start)
    end = _month_day_ts(m2_i, d2_i, h2_i, mi2_i, year2)
    if end is not None and end <= start and not y2_str:
        end_next = _month_day_ts(m2_i, d2_i, h2_i, mi2_i, year2 + 1)
        if end_next and end_next > start:
            end = end_next
    return start, end


# 阶段时间窗口：已开放节点默认保留 3 天，未来预告默认 30 天（均可在插件配置里自定义）
PHASE_LOOKBACK_DAYS = 3
PHASE_HORIZON_DAYS = 30


def _plain(text: str) -> str:
    """去掉颜色模板、HTML 标签、链接、粗体等 wikitext 修饰，只留文字。"""
    out = text or ""
    for _ in range(4):
        new = re.sub(r"\{\{(?:color|cbox2|mdi|术语)[^{}]*?\|([^{}|]*)\}\}", r"\1", out)
        if new == out:
            break
        out = new
    out = re.sub(r"\{\{[^{}]*\}\}", "", out)
    out = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", out)
    out = re.sub(r"'''?", "", out)
    out = _HTML_BR_RE.sub("\n", out)
    out = _HTML_TAG_RE.sub("", out)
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
            "end_ts": self.end,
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


def parse_permanent_updates(
    text: str,
    activity: Activity,
    now: float,
) -> Optional[Tuple[int, str, str]]:
    """从常驻玩法页面解析最近一次官方内容更新 ``(ts, title, detail)``（排除未来计划项）。

    依次支持：
    1. PRTS 集成战略 / 生息演算的 ``==主题更新记录==`` 表格；
    2. 卫戍协议等的 ``{{活动时间轴}}`` 节点；
    3. 玩法本体上线时间 ``activity.start``。
    """
    candidates: List[Tuple[int, str, str]] = []

    # 1) ==主题更新记录== 表格（集成战略「沉沦者的黑流树海」、生息演算「重启锚点」等）
    sec = re.search(r"==+\s*主题更新记录\s*==+(.+?)(?:\n==[^=]|\Z)", text, re.S)
    if sec:
        table = sec.group(1)
        for row_blk in re.split(r"\n\|-\s*", table):
            m_date = re.search(r"\|\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s*(?:\|\||\n)", row_blk)
            if not m_date:
                continue
            y, mo, d = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
            try:
                # 明日方舟月度/常规更新一般为当日 04:00 或 16:00，取 04:00 便于当日即时生效
                ts = int(datetime(y, mo, d, 4, 0, tzinfo=CN_TZ).timestamp())
            except ValueError:
                continue
            if ts > now:
                continue
            after = row_blk[m_date.end():]
            lines = [ln.strip() for ln in after.splitlines() if ln.strip() and not ln.strip().startswith("|}")]
            title_raw = ""
            detail_parts: List[str] = []
            if lines:
                first = lines[0]
                if "||" in first:
                    segs = [s.strip() for s in first.split("||")]
                    title_raw = segs[0]
                    detail_parts.extend(segs[1:])
                else:
                    title_raw = first.lstrip("|").strip()
                for ln in lines[1:]:
                    if ln.startswith("|"):
                        detail_parts.append(ln.lstrip("|").strip())
                    else:
                        detail_parts.append(ln)
            clean_title = _plain(title_raw).strip("—–- ")
            clean_detail = _plain("；".join(p for p in detail_parts if p)).replace("<br>", "；")
            clean_detail = re.sub(r"\s*；\s*；+", "；", clean_detail).strip(" ；")
            if not clean_title:
                clean_title = f"{mo}月内容更新"
            candidates.append((ts, clean_title[:48], clean_detail[:180]))

    # 2) {{活动时间轴}}（卫戍协议·规程等）
    for ph in parse_timeline(text, activity):
        if ph.start and ph.start <= now:
            note = re.sub(r"<br\s*/?>", " ", ph.note or "").strip()
            candidates.append((ph.start, ph.title[:48], note[:180]))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0]
    return None


_SIDE_PHASE_LINE_RE = re.compile(
    r"◆[ \t]*[「【《]?(?P<title>[^」】》\r\n：:]{1,28})[」】》]?[ \t]*(?:开启|开放)时间[ \t]*[：:][ \t]*(?P<rest>[^\r\n]*)"
)
_NON_STAGE_PHASE_HINTS = (
    "商店", "兑换", "寻访", "签到", "礼包", "售卖", "家具", "时装",
    "修订", "调整", "已实装", "实装", "维护", "结束", "结算", "平衡",
)
_NON_STAGE_ACTIVITY_KINDS = frozenset({
    "登录活动",
    "签到活动",
    "网页活动",
    "限时掉落提升",
    "物资筹备",
    "采购中心",
    "礼包",
    "寻访",
})
_STAGE_ACTIVITY_KINDS = frozenset({
    "支线故事",
    "故事集",
    "微型故事集",
    "插曲",
    "别传",
    "主题曲",
    "主线",
    "危机合约",
    "引航者试炼",
    "矢量突破",
    "促融共竞",
    "多维合作",
    "保全派驻",
    "视相博物馆",
    "合作活动",
})
_LIGHT_ACTIVITY_HINTS = (
    "签到",
    "登录活动",
    "网页活动",
    "资源收集",
    "掉落提升",
    "礼包",
    "寻访",
    "补给签到",
    "前瞻签到",
    "累计登录",
    "物资筹备",
    "采购中心",
)


def is_login_or_light_activity(kind: str = "", title: str = "", full_name: str = "") -> bool:
    """判定活动是否属于签到、登录、网页、掉落提升、礼包等轻量/非关卡福利活动。"""
    k = str(kind or "").strip()
    if k in _NON_STAGE_ACTIVITY_KINDS:
        return True
    if k in _STAGE_ACTIVITY_KINDS:
        return False
    blob = f"{k} {title or ''} {full_name or ''}"
    return any(hint in blob for hint in _LIGHT_ACTIVITY_HINTS)


def is_rerun_activity(title: str = "", full_name: str = "", kind: str = "") -> bool:
    """判定活动（或其父活动）是否属于复刻活动。"""
    blob = f"{title or ''} {full_name or ''} {kind or ''}"
    return "复刻" in blob


def is_stage_activity(act: Activity) -> bool:
    """判定活动是否属于会开放玩法关卡的限时主体活动（供攻略监测与播报联动共用）。"""
    if act.permanent or act.is_maintenance or not act.start:
        return False
    return not is_login_or_light_activity(act.kind, act.title, act.name)


def parse_announce_phases(text: str, activity: Activity) -> List[Phase]:
    """解析活动公告里的「活动关卡将进行分段式开启」（兼容 <第X段> 与 SideStory 常规分段行）。"""
    out: List[Phase] = []
    name = activity.title
    full_name = activity.name
    body_text = text.replace("&lt;", "<").replace("&gt;", ">")
    name_candidates = [
        cand for cand in {
            name,
            name.replace("「", "").replace("」", ""),
            full_name,
            full_name.replace("「", "").replace("」", ""),
        }
        if cand
    ]
    for section_title, body in _top_sections(body_text):
        plain_title = _plain(section_title)
        if name_candidates and not any(cand in plain_title for cand in name_candidates):
            continue
        if "分段式开启" not in body:
            continue
        blocks = re.split(r"◆\s*<第[一二三四五六七八九十]+段>", body)
        matched_in_sec = 0
        for chunk in blocks[1:]:
            span = _CN_TIME_SPAN_RE.search(chunk)
            if not span:
                continue
            start, end = _parse_cn_span(span, activity.start)
            if not start:
                continue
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
            matched_in_sec += 1
        if matched_in_sec > 0:
            continue
        # 常规 SideStory / 故事集公告格式（兼容同行 <br> 分隔，遇子标题或离开 ◆ 分段块即停防误抓商店）：
        tail = _HTML_BR_RE.sub("\n", body.split("分段式开启", 1)[1])
        tail_lines = tail.splitlines()
        seen_phase = False
        idx_line = 0
        while idx_line < len(tail_lines):
            raw_line = tail_lines[idx_line]
            idx_line += 1
            stripped_raw = raw_line.strip()
            if stripped_raw.startswith("==="):
                break
            plain_line = _plain(raw_line).strip()
            if not plain_line:
                continue
            if seen_phase and not plain_line.startswith("◆"):
                # 离开连续 ◆ 分段开启块后立即终止，防止后续剧情风商店/任务开放时间被误抓
                break
            m_line = _SIDE_PHASE_LINE_RE.search(plain_line)
            if not m_line:
                if seen_phase:
                    break
                continue
            rest_text = m_line.group("rest")
            span = _CN_TIME_SPAN_RE.search(rest_text)
            if not span and idx_line < len(tail_lines):
                # 兼容「◆「标题」开启时间：<br>12月28日 16:00 - 01月18日 03:59」两行排版
                nxt_plain = _plain(tail_lines[idx_line]).strip()
                if nxt_plain and not nxt_plain.startswith(("◆", "===")):
                    span = _CN_TIME_SPAN_RE.search(nxt_plain)
                    if span:
                        idx_line += 1
            if not span:
                continue
            phase_title = re.sub(r"[「」【】《》]", "", m_line.group("title") or "").strip(" 　")
            if not phase_title or any(bad in phase_title for bad in _NON_STAGE_PHASE_HINTS):
                continue
            start, end = _parse_cn_span(span, activity.start)
            if not start:
                continue
            seen_phase = True
            out.append(
                Phase(
                    activity=name,
                    title=phase_title,
                    start=start,
                    end=end or activity.end,
                    note="",
                    source="公告",
                )
            )
    return out


def _top_sections(text: str) -> List[Tuple[str, str]]:
    """公告页的顶级小节：优先按 ``== 标题 ==``（level=2）切分。

    公告页里常见 ``=== 第一阶段 ===`` 这类子标题，通用切分会把它当成同级节，
    导致父节正文被截断（卡池的六星列表、分段开放时间点都会丢）。整页没有 level-2
    标题的少数页面回退到通用切分，保持兼容。
    """
    sections = _split_sections(text, level=2)
    if any(title for title, _body in sections):
        return sections
    return _split_sections(text)


def _announce_sections(text: str) -> List[Tuple[str, str]]:
    """公告页里带 ``寻访`` 且确实是卡池的小节（排除赠送、概率记录之类）。"""
    skip = ("赠送", "概率", "记录", "复刻", "更新说明", "限定寻访", "标准寻访", "中坚寻访")
    out: List[Tuple[str, str]] = []
    for title, body in _top_sections(text):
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
        start, end = _parse_cn_span(span, year_hint)
        if not start or not end:
            continue
        bracket = re.search(r"【([^】]+)】", plain_title)
        name = bracket.group(1) if bracket else plain_title
        if "寻访" not in name:
            name = f"{name}寻访"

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
                six=list(dict.fromkeys(six)),
                five=list(dict.fromkeys(five)),
                section=plain_title,
                note="公告里的专属寻访，干员以卡池内说明为准",
                special=True,
                image=_extract_file_image(body),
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
        *,
        recent_ended_days: int = RECENT_END_DAYS,
        permanent_recent_days: int = PERMANENT_UPDATE_WINDOW_DAYS,
        phase_opened_days: int = PHASE_LOOKBACK_DAYS,
        phase_upcoming_days: int = PHASE_HORIZON_DAYS,
    ) -> None:
        self.prts = prts
        self.root = root
        self.ttl = ttl
        self.lookback_days = lookback_days
        self.recent_ended_days = max(0, int(recent_ended_days))
        self.permanent_recent_days = max(0, int(permanent_recent_days))
        self.phase_opened_days = max(0, int(phase_opened_days))
        self.phase_upcoming_days = max(1, int(phase_upcoming_days))
        self._lock = threading.Lock()
        self._inflight: Dict[str, Dict[str, Any]] = {}
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_ts: float = 0.0
        self._last_act_stale: bool = False
        self._last_act_partial: bool = False
        self._last_act_ts: Optional[float] = None
        self._last_ban_stale: bool = False
        self._last_ban_partial: bool = False
        self._last_ban_ts: Optional[float] = None
        self._inflight_gen: Dict[str, int] = {}
        if root:
            os.makedirs(root, exist_ok=True)

    def _current_flight_gen(self, key: str) -> int:
        with self._lock:
            return int(self._inflight_gen.get(key, 0))

    def _is_flight_current(self, key: str, gen: int) -> bool:
        with self._lock:
            return int(self._inflight_gen.get(key, 0)) == gen

    def _single_flight(self, key: str, loader: Callable[[], Any], timeout: float = 40.0) -> Any:
        """锁外执行网络抓取的 single-flight 合并器：同 key 并发请求共享一次抓取，超时仅单线程原子接管并递增世代号防旧 owner 后写覆盖。"""
        for _attempt in range(2):
            with self._lock:
                existing = self._inflight.get(key)
                if existing is None:
                    self._inflight_gen[key] = int(self._inflight_gen.get(key, 0)) + 1
                    entry: Dict[str, Any] = {
                        "ev": threading.Event(),
                        "val": None,
                        "err": None,
                        "gen": self._inflight_gen[key],
                    }
                    self._inflight[key] = entry
                    is_owner = True
                else:
                    entry = existing
                    is_owner = False
            if is_owner:
                break
            if entry["ev"].wait(timeout=timeout):
                if entry["err"] is not None:
                    raise entry["err"]
                return entry["val"]
            # 原 owner 超时未返回：仅由第一个醒来的等待者原子接管槽位并递增世代号，防止惊群与旧 owner 覆盖写盘
            with self._lock:
                if self._inflight.get(key) is entry:
                    self._inflight_gen[key] = int(self._inflight_gen.get(key, 0)) + 1
                    new_entry: Dict[str, Any] = {
                        "ev": threading.Event(),
                        "val": None,
                        "err": None,
                        "gen": self._inflight_gen[key],
                    }
                    self._inflight[key] = new_entry
                    entry = new_entry
                    is_owner = True
                    break
        else:
            return loader()
        try:
            val = loader()
            entry["val"] = val
            return val
        except BaseException as exc:
            entry["err"] = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is entry:
                    self._inflight.pop(key, None)
                if len(self._inflight_gen) > 256:
                    active_keys = set(self._inflight.keys())
                    for gk in list(self._inflight_gen.keys()):
                        if gk not in active_keys:
                            self._inflight_gen.pop(gk, None)
                            if len(self._inflight_gen) <= 128:
                                break
            entry["ev"].set()

    # ---------------------------------------------------------- 原始抓取
    def _ask_query(self, now: float, refresh: bool = False) -> Dict[str, Any]:
        since = (
            datetime(1970, 1, 1, tzinfo=timezone.utc)
            + timedelta(seconds=float(now) - self.lookback_days * 86400)
        ).astimezone(CN_TZ).strftime("%Y-%m-%d")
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

    def _ask_permanent_query(self, refresh: bool = False) -> Dict[str, Any]:
        """补充抓取常驻大玩法（集成战略、生息演算、卫戍协议），避免开启超 120 天后被常规窗口截断。"""
        query = (
            "[[分类:有活动信息的页面]]"
            "[[活动类型::集成战略||生息演算||卫戍协议]]"
            "|?名称|?名称缩短|?活动开始时间#ISO|?活动结束时间#ISO|?兑换结束时间#ISO"
            "|?分类|?标题图文件名|?活动类型|?公告"
            "|sort=活动开始时间|order=desc"
            "|limit=15"
        )
        return self.prts.api(
            {"action": "ask", "query": query},
            cache_key="calendar:ask:permanent:v1",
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
        cache_name = "activities_v2"
        if not refresh:
            raw_cached, cached_ts = self._read_disk_with_ts(cache_name, self.ttl)
            cached = self._hydrate_activities(raw_cached)
            if cached is not None:
                with self._lock:
                    self._last_act_stale = False
                    self._last_act_partial = False
                    self._last_act_ts = cached_ts
                return cached

        since = (
            datetime(1970, 1, 1, tzinfo=timezone.utc)
            + timedelta(seconds=float(now) - self.lookback_days * 86400)
        ).astimezone(CN_TZ).strftime("%Y-%m-%d")
        sf_key = f"activities:{int(bool(refresh))}:{since}"

        def _load() -> List[Activity]:
            my_gen = self._current_flight_gen(sf_key)
            if not refresh:
                raw_cached, cached_ts = self._read_disk_with_ts(cache_name, self.ttl)
                cached_inner = self._hydrate_activities(raw_cached)
                if cached_inner is not None:
                    with self._lock:
                        self._last_act_stale = False
                        self._last_act_partial = False
                        self._last_act_ts = cached_ts
                    return cached_inner
            stale_cache: Optional[List[Activity]] = None
            stale_cache_ts: Optional[float] = None
            stale_loaded = False

            def _get_stale() -> Tuple[Optional[List[Activity]], Optional[float]]:
                nonlocal stale_cache, stale_cache_ts, stale_loaded
                if not stale_loaded:
                    raw_s, ts_s = self._read_disk_with_ts(cache_name, None)
                    stale_cache = self._hydrate_activities(raw_s)
                    stale_cache_ts = ts_s
                    stale_loaded = True
                return stale_cache, stale_cache_ts

            pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ark-cal-act")
            try:
                fut_main = pool.submit(self._ask_query, now, refresh)
                fut_perm = pool.submit(self._ask_permanent_query, refresh)
                data = fut_main.result()
                try:
                    perm_data = fut_perm.result()
                except (PrtsError, HttpError):
                    perm_data = None
            except (PrtsError, HttpError):
                fut_perm.cancel()
                stale, stale_ts = _get_stale()
                if stale is not None:
                    if self._is_flight_current(sf_key, my_gen):
                        with self._lock:
                            self._last_act_stale = True
                            self._last_act_partial = False
                            self._last_act_ts = stale_ts
                    return stale
                raise
            finally:
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)
            main_items = parse_activity_ask(data)
            used_stale_main = False
            if not main_items:
                stale, _ = _get_stale()
                if stale:
                    items = list(stale)
                    used_stale_main = True
                else:
                    items = []
            else:
                items = list(main_items)
            perm_items = parse_activity_ask(perm_data) if perm_data else []
            perm_failed = (perm_data is None) or (not perm_items)
            restored_perm_from_stale = False
            if perm_items:
                idx_by_page = {item.page: i for i, item in enumerate(items) if item.page}
                for p_item in perm_items:
                    if p_item.page and p_item.page in idx_by_page:
                        if used_stale_main:
                            # 旧主活动回退时，用本次拉到的新鲜常驻条目覆盖同页旧项
                            items[idx_by_page[p_item.page]] = p_item
                        continue
                    items.append(p_item)
                    if p_item.page:
                        idx_by_page[p_item.page] = len(items) - 1
                items.sort(key=lambda item: (item.start or 0), reverse=True)
            elif perm_failed and not used_stale_main:
                stale, _ = _get_stale()
                if stale:
                    seen_pages = {item.page for item in items if item.page}
                    for s_item in stale:
                        if s_item.permanent:
                            restored_perm_from_stale = True
                            if not s_item.page or s_item.page not in seen_pages:
                                items.append(s_item)
                                if s_item.page:
                                    seen_pages.add(s_item.page)
                    items.sort(key=lambda item: (item.start or 0), reverse=True)
            if not items:
                stale, stale_ts = _get_stale()
                if stale:
                    if self._is_flight_current(sf_key, my_gen):
                        with self._lock:
                            self._last_act_stale = True
                            self._last_act_partial = False
                            self._last_act_ts = stale_ts
                    return stale
            self._attach_revisions(items, refresh=refresh)
            # 落盘策略：
            # 1. 主查询为空降级用旧快照时不覆写磁盘；
            # 2. 常驻查询异常或返回 HTTP 200 空结果（perm_failed）时，仅在已从旧磁盘缓存补齐常驻项
            #    （restored_perm_from_stale）的前提下允许落盘，防止冷缓存下把缺老常驻的残缺列表缓存 30 分钟；
            # 3. 若本趟单飞已被超时接管取代，则跳过写盘与状态改写防止旧结果覆盖新缓存。
            wrote_ts: Optional[float] = None
            if self._is_flight_current(sf_key, my_gen):
                if items and not used_stale_main and (not perm_failed or restored_perm_from_stale):
                    wrote_ts = self._write_disk(cache_name, [item.__dict__ for item in items])
                with self._lock:
                    self._last_act_stale = bool(used_stale_main)
                    self._last_act_partial = bool(perm_failed)
                    self._last_act_ts = stale_cache_ts if used_stale_main else (wrote_ts or time.time())
            return items

        return self._single_flight(sf_key, _load)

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
                for k, v in cached.items():
                    if not v or isinstance(v, bool):
                        continue
                    try:
                        stamps[str(k)] = int(v)
                    except (TypeError, ValueError):
                        continue
        missing = [page for page in pages if page not in stamps]
        fetched: Dict[str, int] = {}
        use_batch_rev = (
            len(missing) > 1
            and type(self).revisions is Calendar.revisions
            and "revisions" not in self.__dict__
            and hasattr(self.prts, "revisions_batch")
            and type(self.prts).api is Prts.api
            and "api" not in getattr(self.prts, "__dict__", {})
        )
        if use_batch_rev:
            try:
                fetched.update(self.prts.revisions_batch(missing, refresh=refresh, max_age=self.ttl))
            except (PrtsError, HttpError):
                pass
        elif len(missing) <= 1:
            for page in missing:
                try:
                    fetched.update(self.revisions([page], refresh=refresh))
                except (PrtsError, HttpError):
                    continue
        else:
            def _fetch_rev(p: str) -> Dict[str, int]:
                try:
                    return self.revisions([p], refresh=refresh)
                except (PrtsError, HttpError):
                    return {}

            with ThreadPoolExecutor(max_workers=min(4, len(missing))) as pool:
                for res in pool.map(_fetch_rev, missing):
                    fetched.update(res)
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
            if not isinstance(data, dict):
                continue
            qobj = data.get("query")
            if not isinstance(qobj, dict):
                continue
            pages_obj = qobj.get("pages")
            rows_iter = (
                pages_obj.values()
                if isinstance(pages_obj, dict)
                else (pages_obj if isinstance(pages_obj, list) else [])
            )
            for row in rows_iter:
                if not isinstance(row, dict):
                    continue
                title = str(row.get("title") or page)
                revs = row.get("revisions")
                if not isinstance(revs, list) or not revs or not isinstance(revs[0], dict):
                    continue
                raw = str(revs[0].get("timestamp") or "")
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
        now: Optional[float] = None,
        _page_cache: Optional[Dict[str, str]] = None,
    ) -> List[Banner]:
        cache_name = "banners_v2"
        # 未传入 activities 且不强刷时沿用快速路径；若调用方（如 snapshot）传入了活动集，先算指纹再校验磁盘缓存防活动切换漏池
        if not refresh and activities is None:
            raw_cached, cached_ts = self._read_disk_with_ts(cache_name, self.ttl)
            cached = self._hydrate_banners(raw_cached)
            if cached is not None:
                with self._lock:
                    self._last_ban_stale = False
                    self._last_ban_partial = False
                    self._last_ban_ts = cached_ts
                return cached

        now = time.time() if now is None else now
        act_fetch_failed = False
        if activities is None:
            try:
                activities = self.activities(now)
            except PrtsError:
                activities = []
                act_fetch_failed = True

        # 预先筛出需要扫描公告的活动列表，用于生成单飞与磁盘缓存一致的隔离指纹，避免残缺/不同活动集串台
        recent_acts: List[Activity] = []
        end_keep = max(self.recent_ended_days, RECENT_END_DAYS)
        for activity in activities:
            if not activity.page or activity.is_maintenance:
                continue
            status = activity.status(now)
            if status == "ended" and now - (activity.end or 0) > end_keep * 86400:
                continue
            if status == "unknown":
                recent = activity.recent_ts() or 0
                if not recent or now - recent > PERMANENT_RECENT_DAYS * 86400:
                    continue
            recent_acts.append(activity)

        act_sig = "|".join(sorted(a.page for a in recent_acts if a.page))
        act_fp = "err" if act_fetch_failed else hashlib.md5(act_sig.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
        sf_key = f"banners:{int(bool(refresh))}:{act_fp}"

        if not refresh:
            raw_cached, cached_ts, cached_meta = self._read_disk_meta(cache_name, self.ttl)
            saved_fp = str((cached_meta or {}).get("act_fp") or "")
            if (not saved_fp or saved_fp == act_fp):
                cached = self._hydrate_banners(raw_cached)
                if cached is not None:
                    with self._lock:
                        self._last_ban_stale = False
                        self._last_ban_partial = False
                        self._last_ban_ts = cached_ts
                    return cached

        def _load_banners() -> Tuple[List[Banner], Dict[str, str]]:
            my_gen = self._current_flight_gen(sf_key)
            local_pages: Dict[str, str] = dict(_page_cache) if _page_cache else {}
            if not refresh:
                raw_in, ts_in, meta_in = self._read_disk_meta(cache_name, self.ttl)
                saved_in_fp = str((meta_in or {}).get("act_fp") or "")
                if not saved_in_fp or saved_in_fp == act_fp:
                    cached_inner = self._hydrate_banners(raw_in)
                    if cached_inner is not None:
                        if self._is_flight_current(sf_key, my_gen):
                            with self._lock:
                                self._last_ban_stale = False
                                self._last_ban_partial = False
                                self._last_ban_ts = ts_in
                        return cached_inner, local_pages

            items: List[Banner] = []
            partial_fail = act_fetch_failed

            # 1) 优先复用 snapshot 并发预取的「卡池一览/限时寻访」与「卡池一览」，缺页时再并发补拉
            def _fetch_banner_source(page_title: str) -> Optional[str]:
                cached_txt = local_pages.get(page_title)
                if cached_txt is not None:
                    return cached_txt
                try:
                    txt = self.prts.wikitext(page_title, refresh=refresh, max_age=self.ttl)
                    local_pages[page_title] = txt
                    return txt
                except PrtsError:
                    return None

            if BANNER_PAGE in local_pages and BANNER_PAGE_ALL in local_pages:
                txt_main: Optional[str] = local_pages.get(BANNER_PAGE)
                txt_all: Optional[str] = local_pages.get(BANNER_PAGE_ALL)
            else:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_main = pool.submit(_fetch_banner_source, BANNER_PAGE)
                    fut_all = pool.submit(_fetch_banner_source, BANNER_PAGE_ALL)
                    txt_main = fut_main.result()
                    txt_all = fut_all.result()

            if txt_main is not None:
                items.extend(parse_banners(txt_main))
            else:
                partial_fail = True
            if txt_all is not None:
                items.extend(parse_rotating_banners(txt_all))
            else:
                partial_fail = True

            # 2) 公告里的专属寻访（卫戍寻访这类不进卡池一览的池子）
            failed_pages: List[str] = []
            act_pages = [a.page for a in recent_acts if a.page]
            self._prefetch_pages(act_pages, refresh=refresh, prefetched=local_pages, failed=failed_pages)

            announce_jobs: List[Tuple[Activity, str]] = []
            for activity in recent_acts:
                page_text = local_pages.get(activity.page)
                if page_text is None:
                    continue
                announce = activity.announce or _announce_of(page_text)
                if not announce:
                    continue
                ann_page = announce.split("#")[0].strip()
                if ann_page:
                    announce_jobs.append((activity, ann_page))

            self._prefetch_pages(
                [p for _, p in announce_jobs],
                refresh=refresh,
                prefetched=local_pages,
                failed=failed_pages,
            )
            if failed_pages:
                partial_fail = True

            seen_ann: set = set()
            for activity, ann_page in announce_jobs:
                if ann_page in seen_ann:
                    continue
                seen_ann.add(ann_page)
                text = local_pages.get(ann_page)
                if not text:
                    continue
                for banner in parse_announce_banners(text, activity.start):
                    banner.section = activity.title
                    banner.source_maintenance = activity.is_maintenance
                    items.append(banner)

            if partial_fail:
                raw_stale, stale_ts = self._read_disk_with_ts(cache_name, None)
                stale = self._hydrate_banners(raw_stale)
                if stale is not None:
                    if self._is_flight_current(sf_key, my_gen):
                        with self._lock:
                            self._last_ban_stale = True
                            self._last_ban_partial = True
                            self._last_ban_ts = stale_ts
                    return stale, local_pages
                if not items:
                    raise PrtsError("卡池一览暂时读不出来")

            # 同一池子可能被卡池一览/活动公告两处各收一次（如公告版「卫戍寻访」vs 正式「卫戍寻访01」、
            # 或公告「惊奇幻想夜寻访」起止差几小时 vs 正式「惊奇幻想夜」）。
            # 同期并存的不同正式池（含不同编号的同类池如「联合行动24」vs「联合行动25」、限定池 + 联合行动）
            # 绝不互相覆盖。
            def _norm_bname(raw_name: str) -> str:
                s = (raw_name or "").strip()
                s = re.sub(r"寻访$", "", s).strip()
                return s or (raw_name or "").strip()

            def _split_bname(raw_name: str) -> Tuple[str, str]:
                s = (raw_name or "").strip()
                m = re.search(r"[\s·・#]*([0-9]+)$", s)
                digits = (m.group(1).lstrip("0") or "0") if m else ""
                base = s[: m.start()] if m else s
                base = re.sub(r"寻访$", "", base).strip(" ·・#")
                return base or (raw_name or "").strip(), digits

            def _special_names_match(name_a: str, name_b: str) -> bool:
                """公告特殊寻访与正式池名称归并：基名须严格相等，且双方均带尾号时尾号必须一致。"""
                base_a, dig_a = _split_bname(name_a)
                base_b, dig_b = _split_bname(name_b)
                if not base_a or base_a != base_b:
                    return False
                if dig_a and dig_b and dig_a != dig_b:
                    return False
                return True

            def _same_banner(a: Banner, b: Banner) -> bool:
                if a.is_rotating != b.is_rotating:
                    return False
                if a.is_rotating and b.is_rotating and (a.section or "") != (b.section or ""):
                    return False
                same_span = (a.start, a.end) == (b.start, b.end)
                if not same_span:
                    # 仅当一方来自公告特殊寻访且时间差在 1 天以内时，允许按基名严格相等去重（不跨名盲并）
                    if not (a.special or b.special):
                        return False
                    if abs(a.start - b.start) > 86400 or abs(a.end - b.end) > 86400:
                        return False
                    return _special_names_match(a.name, b.name)
                exact_a, exact_b = _norm_bname(a.name), _norm_bname(b.name)
                if exact_a and exact_b and exact_a == exact_b:
                    return True
                # 仅当至少一方来自公告特殊寻访时，才放宽单边无尾号归并（如「卫戍寻访」与「卫戍寻访01」）；
                # 六星集合全等通道同样以基名严格相等且编号不冲突为前置条件，避免同阵容不同期/不同名池互吞
                if a.special or b.special:
                    return _special_names_match(a.name, b.name)
                if (
                    (a.series or "") == (b.series or "")
                    and _special_names_match(a.name, b.name)
                    and a.six
                    and b.six
                    and set(a.six) == set(b.six)
                ):
                    return True
                return False

            def _prefer_banner(new: Banner, old: Banner) -> Banner:
                if old.series == "特殊寻访" and new.series != "特殊寻访":
                    win, lose = new, old
                elif new.series == "特殊寻访" and old.series != "特殊寻访":
                    win, lose = old, new
                elif len(new.six) != len(old.six):
                    win, lose = (new, old) if len(new.six) > len(old.six) else (old, new)
                elif bool(new.image) != bool(old.image):
                    win, lose = (new, old) if new.image else (old, new)
                else:
                    win, lose = (new, old) if len(new.name or "") > len(old.name or "") else (old, new)
                # 补齐胜出项可能缺失的海报/六星/五星/进店/限定字段
                if (
                    (not win.image and lose.image)
                    or (not win.six and lose.six)
                    or (not win.shop_ops and lose.shop_ops)
                    or (not win.limited_ops and lose.limited_ops)
                    or (not win.five and lose.five)
                ):
                    return Banner(
                        name=win.name,
                        page=win.page or lose.page,
                        series=win.series or lose.series,
                        start=win.start,
                        end=win.end,
                        six=list(win.six or lose.six),
                        five=list(win.five or lose.five),
                        section=win.section or lose.section,
                        note=win.note or lose.note,
                        special=win.special,
                        image=win.image or lose.image,
                        shop_ops=list(win.shop_ops or lose.shop_ops),
                        limited_ops=list(win.limited_ops or lose.limited_ops),
                        source_maintenance=bool(win.source_maintenance),
                    )
                return win

            unique: List[Banner] = []
            for item in items:
                merged_idx = next((i for i, old in enumerate(unique) if _same_banner(item, old)), None)
                if merged_idx is None:
                    unique.append(item)
                else:
                    unique[merged_idx] = _prefer_banner(item, unique[merged_idx])
            unique.sort(key=lambda item: (-item.start, item.name or ""))
            # 部分页面抓取失败或本趟已被超时接管取代时不覆盖磁盘缓存，避免污染后续 30 分钟
            wrote_ts: Optional[float] = None
            if self._is_flight_current(sf_key, my_gen):
                if not partial_fail:
                    wrote_ts = self._write_disk(
                        cache_name,
                        [item.__dict__ for item in unique],
                        meta={"act_fp": act_fp},
                    )
                with self._lock:
                    self._last_ban_stale = False
                    self._last_ban_partial = bool(partial_fail)
                    self._last_ban_ts = wrote_ts or time.time()
            return unique, local_pages

        result_banners, fetched_pages = self._single_flight(sf_key, _load_banners)
        if _page_cache is not None and fetched_pages:
            _page_cache.update(fetched_pages)
        return list(result_banners)

    # ------------------------------------------------------------ 磁盘缓存
    def _page_text(self, page: str, refresh: bool = False) -> str:
        """取页面 wikitext，带磁盘缓存与按页 single-flight（阶段/公告解析要读好几个页面）。"""
        key = "page-" + hashlib.md5(page.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
        if not refresh:
            cached = self._read_disk(key, self.ttl)
            if isinstance(cached, str):
                return cached

        def _load_page() -> str:
            if not refresh:
                cached_inner = self._read_disk(key, self.ttl)
                if isinstance(cached_inner, str):
                    return cached_inner
            text = self.prts.wikitext(page, refresh=refresh, max_age=self.ttl)
            self._write_disk(key, text)
            return text

        return self._single_flight(f"page:{int(bool(refresh))}:{page}", _load_page)

    def _prefetch_pages(
        self,
        pages: Sequence[str],
        refresh: bool = False,
        prefetched: Optional[Dict[str, str]] = None,
        failed: Optional[List[str]] = None,
    ) -> Dict[str, str]:
        """批量/并发预取一批 wikitext 页面（优先走 PRTS 批量 revisions 接口，单次拉取最多 25 页）。"""
        out = prefetched if prefetched is not None else {}
        todo = [p for p in dict.fromkeys(pages) if p and p not in out]
        if not todo:
            return out

        # 先读日历自身磁盘页缓存，避免无谓网络请求
        net_todo: List[str] = []
        if not refresh:
            for title in todo:
                key = "page-" + hashlib.md5(title.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
                cached = self._read_disk(key, self.ttl)
                if isinstance(cached, str):
                    out[title] = cached
                else:
                    net_todo.append(title)
        else:
            net_todo = list(todo)

        if not net_todo:
            return out

        transient_fails: List[str] = []
        use_batch = (
            hasattr(self.prts, "_wikitext_uses_default")
            and self.prts._wikitext_uses_default()
            and hasattr(self.prts, "wikitexts")
            and "_page_text" not in self.__dict__
            and type(self)._page_text is Calendar._page_text
        )

        if use_batch:
            batch_texts, _batch_revs, batch_fails = self.prts.wikitexts(
                net_todo, refresh=refresh, max_age=self.ttl, redirects=True
            )
            for title, text in batch_texts.items():
                out[title] = text
                key = "page-" + hashlib.md5(title.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
                self._write_disk(key, text)
            transient_fails.extend(batch_fails)
        else:
            def _load(title: str) -> Tuple[str, Optional[str], Optional[str]]:
                try:
                    return title, self._page_text(title, refresh=refresh), None
                except PrtsError as exc:
                    return title, None, str(exc)

            if len(net_todo) == 1:
                title, text, err = _load(net_todo[0])
                if text is not None:
                    out[title] = text
                elif err and "页面不存在" not in err:
                    transient_fails.append(title)
            else:
                with ThreadPoolExecutor(max_workers=min(6, len(net_todo))) as pool:
                    for title, text, err in pool.map(_load, net_todo):
                        if text is not None:
                            out[title] = text
                        elif err and "页面不存在" not in err:
                            transient_fails.append(title)

        if transient_fails:
            if failed is not None:
                failed.extend(transient_fails)
            _LOG.warning(
                "PRTS 活动/公告页面预取失败（%d/%d 页）：%s",
                len(transient_fails),
                len(net_todo),
                "、".join(transient_fails[:5]),
            )
        return out

    def phases(
        self,
        activities: Optional[Sequence[Activity]] = None,
        now: Optional[float] = None,
        refresh: bool = False,
        _page_cache: Optional[Dict[str, str]] = None,
        *,
        failed: Optional[List[str]] = None,
        opened_sec: Optional[float] = None,
        upcoming_sec: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """活动里的内容更新节点（EX 关卡开放、赛季序列更新等）。

        ``opened_sec`` / ``upcoming_sec`` 允许上层（如攻略监测窗口）传入独立时间边界，
        不受日历展示参数 ``phase_opened_days = 0`` 或 ``phase_upcoming_days`` 干扰。
        """
        now = time.time() if now is None else now
        eff_opened_sec = (
            float(opened_sec)
            if opened_sec is not None
            else (self.phase_opened_days * 86400.0 if self.phase_opened_days > 0 else 0.0)
        )
        eff_upcoming_sec = (
            float(upcoming_sec)
            if upcoming_sec is not None
            else self.phase_upcoming_days * 86400.0
        )
        if activities is None:
            activities = self.activities(now)
        pages: List[Tuple[Activity, str]] = []
        end_keep_sec = max(self.recent_ended_days * 86400.0, eff_opened_sec)
        for activity in activities:
            if not activity.page or activity.is_maintenance:
                continue
            status = activity.status(now)
            recent = activity.recent_ts() or 0
            if status == "ended" and now - (activity.end or 0) > end_keep_sec:
                continue
            if status == "unknown" and (not recent or now - recent > PERMANENT_RECENT_DAYS * 86400):
                continue
            pages.append((activity, activity.page))

        page_cache = _page_cache if _page_cache is not None else {}
        self._prefetch_pages(
            [p for _, p in pages], refresh=refresh, prefetched=page_cache, failed=failed
        )

        announce_targets: List[Tuple[Activity, str]] = []
        rows: List[Phase] = []
        for activity, page in pages:
            text = page_cache.get(page)
            if not text:
                continue
            rows.extend(parse_timeline(text, activity))
            announce = activity.announce or _announce_of(text)
            if announce:
                announce_page = announce.split("#")[0].strip()
                if announce_page:
                    announce_targets.append((activity, announce_page))

        self._prefetch_pages(
            [p for _, p in announce_targets],
            refresh=refresh,
            prefetched=page_cache,
            failed=failed,
        )
        for activity, announce_page in announce_targets:
            announce_text = page_cache.get(announce_page)
            if announce_text:
                rows.extend(parse_announce_phases(announce_text, activity))

        # 去重 + 按自定义窗口过滤已开放/即将开放节点
        seen = set()
        out: List[Dict[str, Any]] = []
        for phase in rows:
            if not phase.start:
                continue
            key = (phase.activity, phase.title, phase.start)
            if key in seen:
                continue
            seen.add(key)
            if phase.end and now >= phase.end:
                continue
            if eff_opened_sec <= 0.0:
                if phase.start <= now:
                    continue
            elif phase.start < now - eff_opened_sec:
                continue
            if phase.start > now + eff_upcoming_sec:
                continue
            out.append(phase.to_dict(now))
        out.sort(key=lambda row: (row["start_ts"] or 0))
        return out

    def _path(self, name: str) -> Optional[str]:
        if not self.root:
            return None
        clean = str(name or "").strip()
        if (
            not clean
            or os.path.basename(clean) != clean
            or clean in (".", "..")
            or "/" in clean
            or "\\" in clean
            or ".." in clean
        ):
            raise ValueError(f"非法日历缓存文件名：{name!r}")
        return os.path.join(self.root, f"{clean}.json")

    def _read_disk_meta(
        self, name: str, ttl: Optional[float]
    ) -> Tuple[Optional[Any], Optional[float], Optional[Dict[str, Any]]]:
        path = self._path(name)
        if not path or not os.path.exists(path):
            return None, None, None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                blob = json.load(fh)
        except Exception:
            return None, None, None
        if not isinstance(blob, dict):
            return None, None, None
        raw_ts = blob.get("ts", 0)
        if isinstance(raw_ts, bool):
            return None, None, None
        try:
            ts = float(raw_ts or 0.0)
        except (TypeError, ValueError):
            return None, None, None
        if not math.isfinite(ts) or ts < 0.0:
            return None, None, None
        now = time.time()
        # 未来时钟偏移守卫：系统时钟回拨导致 ts 显著超前当前时间时，非 stale 读取视为过期
        if ttl is not None and (now - ts > ttl or ts > now + 300.0):
            return None, None, None
        meta = blob.get("meta")
        return blob.get("data"), (ts if ts > 0 else None), (meta if isinstance(meta, dict) else None)

    def _read_disk_with_ts(self, name: str, ttl: Optional[float]) -> Tuple[Optional[Any], Optional[float]]:
        data, ts, _meta = self._read_disk_meta(name, ttl)
        return data, ts

    def _read_disk(self, name: str, ttl: Optional[float]) -> Optional[Any]:
        return self._read_disk_with_ts(name, ttl)[0]

    def _write_disk(self, name: str, data: Any, meta: Optional[Dict[str, Any]] = None) -> Optional[float]:
        path = self._path(name)
        if not path:
            return None
        ts = time.time()
        payload: Dict[str, Any] = {"ts": ts, "data": data}
        if meta:
            payload["meta"] = meta
        try:
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
            return ts
        except Exception as exc:
            _LOG.warning("日历缓存写入失败（%s）：%s", name, exc)
            return None

    def prune_cache(self, max_age_days: int = 21, max_mb: int = 50) -> Dict[str, int]:
        """清理过期的活动/公告页面缓存（page-*.json）、旧版 banners.json 及残留临时文件，并按容量上限做 LRU 兜底。"""
        if not self.root or not os.path.isdir(self.root):
            return {"removed_files": 0, "freed_bytes": 0}
        now = time.time()
        cutoff = now - max(1, int(max_age_days)) * 86400
        tmp_cutoff = now - 3600
        max_bytes = max(8, int(max_mb)) * 1024 * 1024
        removed = 0
        freed = 0
        survivors: List[Tuple[float, int, str]] = []
        try:
            entries = list(os.scandir(self.root))
        except OSError:
            return {"removed_files": 0, "freed_bytes": 0}
        for entry in entries:
            if not entry.is_file():
                continue
            name = entry.name
            try:
                st = entry.stat()
            except OSError:
                continue
            should_remove = False
            if ".tmp." in name and st.st_mtime < tmp_cutoff:
                should_remove = True
            elif name in ("banners.json", "activities.json"):
                # 已被 v2 替代的旧版缓存
                should_remove = True
            elif name.startswith("page-") and name.endswith(".json") and st.st_mtime < cutoff:
                should_remove = True
            if should_remove:
                try:
                    os.remove(entry.path)
                    removed += 1
                    freed += st.st_size
                    continue
                except OSError:
                    pass
            if name.startswith("page-") and name.endswith(".json"):
                survivors.append((st.st_mtime, st.st_size, entry.path))
        total_bytes = sum(row[1] for row in survivors)
        if total_bytes > max_bytes:
            target_bytes = int(max_bytes * 0.85)
            survivors.sort(key=lambda row: row[0])
            for _mt, size, fpath in survivors:
                if total_bytes <= target_bytes:
                    break
                try:
                    os.remove(fpath)
                    removed += 1
                    freed += size
                    total_bytes -= size
                except OSError:
                    pass
        return {"removed_files": removed, "freed_bytes": freed}

    # -------------------------------------------------------------- 快照
    def snapshot(self, now: Optional[float] = None, refresh: bool = False) -> Dict[str, Any]:
        """当前版本全景：进行中 / 即将开启 / 刚结束的活动与卡池。"""
        now_explicit = now is not None
        now = time.time() if now is None else now
        page_cache: Dict[str, str] = {}
        failed_pages: List[str] = []

        # Wave 1：把不依赖活动列表的「卡池一览 / 限时寻访 / 基础资源全开页」与活动查询并发起跑
        need_banner_pages = refresh or (self._read_disk("banners_v2", self.ttl) is None)
        base_pages = [GAMEINFO_BASE_PAGE]
        if need_banner_pages:
            base_pages.extend([BANNER_PAGE, BANNER_PAGE_ALL])

        def _preload_base() -> Tuple[Dict[str, str], List[str]]:
            local: Dict[str, str] = {}
            local_failed: List[str] = []
            try:
                self._prefetch_pages(base_pages, refresh=refresh, prefetched=local, failed=local_failed)
            except Exception:
                pass
            return local, local_failed

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_acts = pool.submit(self.activities, now, refresh)
            fut_base = pool.submit(_preload_base)
            activities = fut_acts.result()
            base_texts, base_failed = fut_base.result()
            page_cache.update(base_texts)
            failed_pages.extend(base_failed)

        # Wave 2：一次性合并预取「卡池公告扫描 + 常驻玩法更新 + 活动内容节点」所需全部活动页（单次批量请求）
        end_keep = max(self.recent_ended_days, RECENT_END_DAYS, self.phase_opened_days)
        wave2_pages: List[str] = []
        for activity in activities:
            if not activity.page:
                continue
            status = activity.status(now)
            if activity.permanent and (not activity.start or activity.start <= now):
                wave2_pages.append(activity.page)
                continue
            if status == "ended" and now - (activity.end or 0) > end_keep * 86400:
                continue
            if status == "unknown":
                recent = activity.recent_ts() or 0
                if not recent or now - recent > PERMANENT_RECENT_DAYS * 86400:
                    continue
            wave2_pages.append(activity.page)
        if wave2_pages:
            self._prefetch_pages(wave2_pages, refresh=refresh, prefetched=page_cache, failed=failed_pages)

        all_open_win = self._resource_all_open_window(refresh=refresh, page_cache=page_cache)
        banners = self.banners(
            refresh=refresh,
            activities=activities,
            now=now,
            _page_cache=page_cache,
        )

        def bucket(items: Sequence[Any], *, sort_banners: bool = False) -> Dict[str, List[Any]]:
            out: Dict[str, List[Any]] = {"current": [], "upcoming": [], "ended": []}
            grouped: Dict[str, List[Any]] = {"current": [], "upcoming": [], "ended": []}
            for item in items:
                if isinstance(item, Activity) and not item.keep(now):
                    continue
                if isinstance(item, Banner) and item.is_maintenance:
                    continue
                status = item.status(now)
                if status == "ended":
                    end = item.end or 0
                    if self.recent_ended_days <= 0 or now - end > self.recent_ended_days * 86400:
                        continue
                if status in grouped:
                    grouped[status].append(item)
            if sort_banners:
                grouped["current"].sort(key=banner_sort_key)
                grouped["upcoming"].sort(key=banner_sort_key)
                grouped["ended"].sort(key=lambda b: (-(getattr(b, "end", 0) or 0), banner_sort_key(b)))
            else:
                # 「即将开启」按开始时间升序（最近开启的排最前），与 phases 保持一致
                grouped["upcoming"].sort(key=lambda a: (getattr(a, "start", 0) or 0, getattr(a, "name", "") or ""))
            for st_key, rows in grouped.items():
                out[st_key] = [item.to_dict(now) for item in rows]
            return out

        perm_rows = self._permanent_rows(
            activities, now, page_cache=page_cache, refresh=refresh, failed=failed_pages
        )
        perm_recent = [r for r in perm_rows if r.get("is_recent_update")]
        perm_regular = [r for r in perm_rows if not r.get("is_recent_update")]
        phases_rows = self.phases(
            activities, now, refresh=refresh, _page_cache=page_cache, failed=failed_pages
        )

        with self._lock:
            act_stale = self._last_act_stale
            act_partial = self._last_act_partial
            act_ts = self._last_act_ts
            ban_stale = self._last_ban_stale
            ban_partial = self._last_ban_partial
            ban_ts = self._last_ban_ts

        uniq_failed = list(dict.fromkeys(failed_pages))
        stale_reasons: List[str] = []
        if act_stale:
            stale_reasons.append("活动列表沿用旧缓存")
        if ban_stale:
            stale_reasons.append("卡池列表沿用旧缓存")
        if act_partial:
            stale_reasons.append("常驻玩法查询不完整")
        if ban_partial and not ban_stale:
            stale_reasons.append("部分卡池公告页抓取失败")
        if uniq_failed:
            stale_reasons.append(f"{len(uniq_failed)} 个详情/更新节点页抓取失败")

        is_stale = bool(act_stale or ban_stale)
        is_partial = bool(act_partial or ban_partial or uniq_failed)

        # updated 优先反映真实磁盘缓存时间（避免每分钟随墙钟跳动击穿 PNG 缓存与前端重试退避）；
        # 若单测传入了显式固定时钟 now（与当前墙钟相差 >1h）或无磁盘目录，则保持使用 now。
        updated_ts = now
        if self.root and not (now_explicit and abs(time.time() - now) > 3600.0):
            cache_ts_list = [t for t in (act_ts, ban_ts) if t is not None and t > 0]
            if cache_ts_list:
                updated_ts = min(cache_ts_list) if is_stale else max(cache_ts_list)

        return {
            "updated": datetime.fromtimestamp(updated_ts, CN_TZ).strftime("%Y-%m-%d %H:%M"),
            "now": now,
            "stale": is_stale,
            "partial": is_partial,
            "stale_reasons": stale_reasons,
            "activities": bucket(activities),
            "banners": bucket(banners, sort_banners=True),
            "permanent": perm_rows,
            "permanent_recent": perm_recent,
            "permanent_regular": perm_regular,
            "daily_resources": daily_resources(now, activities, all_open_window=all_open_win),
            "phases": phases_rows,
            "retention": {
                "phase_opened_days": self.phase_opened_days,
                "phase_upcoming_days": self.phase_upcoming_days,
                "permanent_recent_days": self.permanent_recent_days,
                "recent_ended_days": self.recent_ended_days,
            },
        }

    def _resource_all_open_window(
        self,
        *,
        refresh: bool = False,
        page_cache: Optional[Dict[str, str]] = None,
    ) -> Optional[Tuple[int, int]]:
        """从 ``PRTS:Gameinfo/国服/基础`` 读取资源收集限时全开排期区间（离线/异常时静默降级为 None）。"""
        text = page_cache.get(GAMEINFO_BASE_PAGE) if page_cache is not None else None
        if text is None:
            try:
                text = self._page_text(GAMEINFO_BASE_PAGE, refresh=refresh)
                if page_cache is not None:
                    page_cache[GAMEINFO_BASE_PAGE] = text
            except Exception:
                return None
        return parse_gameinfo_resource_all_open(text)

    def _permanent_rows(
        self,
        activities: Sequence[Activity],
        now: float,
        page_cache: Optional[Dict[str, str]] = None,
        refresh: bool = False,
        *,
        failed: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """常驻玩法（集成战略、生息演算、卫戍协议等），按 7 天更新窗口标注近期更新与常规常驻。"""
        # 1) 选出当前生效的常驻玩法（进行中或无结束时间）；同时为集成战略与生息演算保底保留最新主题
        active_perms: List[Activity] = []
        latest_by_kind: Dict[str, Activity] = {}
        for item in activities:
            if not item.permanent:
                continue
            if item.start and item.start > now:
                continue  # 排除尚未开放的未来常驻玩法
            kind_key = "集成战略" if item.kind in ("集成战略", "整合战略") else item.kind
            if kind_key in ("集成战略", "生息演算"):
                prev = latest_by_kind.get(kind_key)
                if prev is None or (item.start or 0) > (prev.start or 0):
                    latest_by_kind[kind_key] = item
            if not item.end or item.end > now:
                active_perms.append(item)

        seen_pages = {item.page or item.name for item in active_perms}
        for kind_key in ("集成战略", "生息演算"):
            fallback = latest_by_kind.get(kind_key)
            if fallback is not None and (fallback.page or fallback.name) not in seen_pages:
                active_perms.append(fallback)
                seen_pages.add(fallback.page or fallback.name)

        if not active_perms:
            return []

        # 2) 仅在传入 page_cache 时并发预取常驻页面 wikitext，解析官方「主题更新记录」与「活动时间轴」
        if page_cache is not None:
            self._prefetch_pages(
                [item.page for item in active_perms if item.page],
                refresh=refresh,
                prefetched=page_cache,
                failed=failed,
            )

        rows: List[Dict[str, Any]] = []
        for item in active_perms:
            upd_ts: Optional[int] = None
            upd_title = ""
            upd_detail = ""
            if page_cache is not None and item.page and page_cache.get(item.page):
                parsed = parse_permanent_updates(page_cache[item.page], item, now)
                if parsed is not None:
                    upd_ts, upd_title, upd_detail = parsed

            # 若页面本身没有官方更新记录表/时间轴，则回退到开始时间/修订时间
            if not upd_ts:
                recent = item.recent_ts() or 0
                if not recent or recent > now:
                    continue
                upd_ts = recent

            if upd_ts > now:
                continue

            age_sec = max(0.0, now - upd_ts)
            days_ago = int(age_sec // 86400)
            is_recent = bool(
                self.permanent_recent_days > 0
                and age_sec <= self.permanent_recent_days * 86400
            )
            days_left = max(1, int(self.permanent_recent_days - days_ago)) if is_recent else 0

            row = item.to_dict(now)
            row["start_ts"] = item.start or 0
            row["updated"] = fmt_ts(upd_ts, True)
            row["update_ts"] = upd_ts
            row["days_ago"] = days_ago
            row["is_recent_update"] = is_recent
            row["update_days_left"] = days_left
            row["update_title"] = upd_title
            row["update_detail"] = upd_detail
            row["new_season"] = bool(item.start and item.start <= now and now - item.start <= 14 * 86400)
            if upd_title or upd_detail:
                extra_lines = [f"最近更新：{fmt_ts(upd_ts, True)[:10]}" + (f" · {upd_title}" if upd_title else "")]
                if upd_detail:
                    extra_lines.append(upd_detail)
                row["desc"] = (row.get("desc") or "") + "\n\n" + "\n".join(extra_lines)
            rows.append(row)

        # 近期更新排前面（按最新更新时间降序），其余常驻按开启时间降序
        rows.sort(
            key=lambda r: (
                0 if r.get("is_recent_update") else 1,
                -(r.get("update_ts") or 0) if r.get("is_recent_update") else -(r.get("start_ts") or 0),
                r.get("days_ago", 999),
            )
        )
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
            if (item.start and item.start > now) or item.permanent or item.is_maintenance or not wanted(item.end):
                continue
            row = item.to_dict(now)
            row["type"] = "activity"
            row["end_ts"] = item.end
            row["is_login_light"] = is_login_or_light_activity(item.kind, item.title, item.name)
            row["is_rerun"] = is_rerun_activity(item.title, item.name, item.kind)
            row["is_stage_activity"] = is_stage_activity(item)
            out.append(row)
        try:
            bans = self.banners(activities=acts, now=now)
        except Exception:
            bans = []
        for banner in bans:
            if (banner.start and banner.start > now) or banner.permanent or banner.is_maintenance or not wanted(banner.end):
                continue
            row = banner.to_dict(now)
            row["type"] = "banner"
            row["end_ts"] = banner.end
            out.append(row)
        out.sort(key=lambda row: row.get("end") or "")
        return out

    def starting_soon(self, now: Optional[float] = None, grace_hours: float = 12.0) -> List[Dict[str, Any]]:
        """已经开始、且开始时间在 grace 窗口内、尚未结束的活动/卡池（供开播提醒用）。

        窗口的存在让机器人开播时若刚好不在线，恢复后也能补一句「已开启」，
        而不是整条提醒消失。常驻玩法与已结束的短活动不算「开播」。
        """
        now = time.time() if now is None else now
        floor = now - grace_hours * 3600

        def wanted(start: Optional[float], end: Optional[float]) -> bool:
            if not start or not (floor <= start <= now):
                return False
            if end and end <= now:
                return False
            return True

        out: List[Dict[str, Any]] = []
        acts = self.activities(now)
        for item in acts:
            if item.permanent or item.is_maintenance or not wanted(item.start, item.end):
                continue
            row = item.to_dict(now)
            row["type"] = "activity"
            row["start_ts"] = item.start
            row["end_ts"] = item.end
            row["is_login_light"] = is_login_or_light_activity(item.kind, item.title, item.name)
            row["is_rerun"] = is_rerun_activity(item.title, item.name, item.kind)
            row["is_stage_activity"] = is_stage_activity(item)
            if item.start:
                row["window_key"] = f"act:{item.title}:{int(item.start)}"
            out.append(row)
        try:
            bans = self.banners(activities=acts, now=now)
        except Exception:
            bans = []
        for banner in bans:
            if banner.permanent or banner.is_maintenance or not wanted(banner.start, banner.end):
                continue
            row = banner.to_dict(now)
            row["type"] = "banner"
            row["start_ts"] = banner.start
            row["end_ts"] = banner.end
            out.append(row)
        out.sort(key=lambda row: row.get("start_ts") or 0, reverse=True)
        return out

    def starting_phases(self, now: Optional[float] = None, grace_hours: float = 12.0) -> List[Dict[str, Any]]:
        """已经开放、且开放时间在 grace 窗口内、尚未结束的后续新关卡阶段（EX/S/MO/赛季节点等）。

        使用独立 ``opened_sec`` 查询阶段，不受日历展示参数 ``phase_opened_days`` 干扰；
        自动剔除商店/寻访等非关卡阶段，并与同名主活动开服时间（±120s）去重，避免开服日重复播报。
        """
        now = time.time() if now is None else float(now)
        gh = float(grace_hours) if isinstance(grace_hours, (int, float)) and math.isfinite(float(grace_hours)) else 12.0
        grace_sec = max(600.0, min(168.0, gh) * 3600.0)
        floor = now - grace_sec

        acts = self.activities(now)
        act_starts: List[Tuple[str, int]] = []
        act_by_title: Dict[str, Activity] = {}
        phase_acts: List[Activity] = []
        for act in acts:
            if act.is_maintenance:
                continue
            if act.title and act.title not in act_by_title:
                act_by_title[act.title] = act
            if act.permanent and act.kind in PERMANENT_KINDS:
                phase_acts.append(act)
                continue
            if not is_stage_activity(act) or not act.start:
                continue
            phase_acts.append(act)
            act_starts.append((act.title, int(act.start)))

        if not phase_acts:
            return []
        try:
            phase_rows = self.phases(
                phase_acts,
                now,
                opened_sec=grace_sec,
                upcoming_sec=0.0,
            )
        except TypeError:
            try:
                phase_rows = self.phases(phase_acts, now)
            except Exception:
                phase_rows = []
        except Exception:
            phase_rows = []

        seen: set[Tuple[str, str, int]] = set()
        out: List[Dict[str, Any]] = []
        for p in phase_rows:
            p_start = int(p.get("start_ts") or 0)
            if not p_start or not (floor <= p_start <= now):
                continue
            p_end = int(p.get("end_ts") or 0) or None
            if p_end and p_end <= now:
                continue
            p_act = str(p.get("activity") or "").strip()
            p_title = str(p.get("title") or "").strip()
            if not p_act or any(bad in p_title for bad in _NON_STAGE_PHASE_HINTS):
                continue
            # 首日第一阶段与主活动开服时间重合（±120s 内）时不重复播报
            if any(a_name == p_act and abs(a_ts - p_start) <= 120 for a_name, a_ts in act_starts):
                continue
            dedup_key = (p_act, p_title, p_start)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            parent = act_by_title.get(p_act)
            if parent is not None and not parent.permanent and parent.end and parent.end <= now:
                continue
            label = f"{p_act} · {p_title}" if p_title and p_title != p_act else p_act
            raw_end = str(p.get("end") or "").strip()
            clean_end = "" if not p_end else (raw_end if raw_end and raw_end != "—" else fmt_ts(p_end, True))
            out.append({
                "type": "phase",
                "activity": p_act,
                "phase_title": p_title,
                "name": label,
                "display_name": label,
                "kind": (parent.kind or "关卡追加") if parent is not None else "关卡追加",
                "status": "current",
                "start_ts": p_start,
                "end_ts": p_end,
                "start": str(p.get("start") or fmt_ts(p_start, True)),
                "end": clean_end,
                "span": str(p.get("span") or (fmt_ts(p_start, False) if not p_end else fmt_span(p_start, p_end))),
                "note": str(p.get("note") or ""),
                "source": str(p.get("source") or ""),
                "is_login_light": False,
                "is_rerun": (
                    is_rerun_activity(parent.title, parent.name, parent.kind)
                    if parent is not None
                    else is_rerun_activity(p_act)
                ),
                "is_stage_activity": True,
                "window_key": f"phase:{p_act}:{p_title}:{p_start}",
            })
        out.sort(key=lambda row: (int(row.get("start_ts") or 0), str(row.get("name") or "")), reverse=True)
        return out

    def guide_windows(
        self,
        now: Optional[float] = None,
        *,
        window_hours: float = 2.0,
        lookahead_hours: float = 168.0,
        include_phases: bool = True,
    ) -> List[Dict[str, Any]]:
        """返回适合触发「摆完挂机攻略监测」的活跃/即将开启窗口列表。

        使用独立 ``opened_sec`` / ``upcoming_sec`` 边界查询阶段节点，完全解耦日历展示参数
        ``phase_opened_days``；自动剔除维护页与纯签到/网页/掉落提升/物资筹备/寻访，并对首日一阶段去重。
        """
        now = time.time() if now is None else float(now)
        wh = float(window_hours) if isinstance(window_hours, (int, float)) and math.isfinite(float(window_hours)) else 2.0
        lh = float(lookahead_hours) if isinstance(lookahead_hours, (int, float)) and math.isfinite(float(lookahead_hours)) else 168.0
        win_sec = max(1800, int(round(max(0.5, min(168.0, wh)) * 3600)))
        lookahead_sec = max(3600.0, min(720.0, lh) * 3600.0)
        horizon = now + lookahead_sec

        acts = self.activities(now)
        windows: List[Dict[str, Any]] = []
        act_starts: List[Tuple[str, int]] = []
        phase_acts: List[Activity] = []

        for act in acts:
            if act.is_maintenance:
                continue
            if act.permanent and act.kind in PERMANENT_KINDS:
                phase_acts.append(act)
                continue
            if not is_stage_activity(act) or not act.start:
                continue
            phase_acts.append(act)
            start_ts = int(act.start)
            # 先记录所有合法关卡活动的起始时间，避免主活动窗口过期后 Phase 1（晚 1~120s）作为新窗口重发
            act_starts.append((act.title, start_ts))
            end_ts = start_ts + win_sec
            if act.end and act.end <= now:
                continue
            if end_ts <= now or start_ts > horizon:
                continue
            status = "active" if start_ts <= now < end_ts else "upcoming"
            windows.append({
                "key": f"act:{act.title}:{start_ts}",
                "kind": "activity",
                "activity": act.title,
                "phase_title": "",
                "label": act.title,
                "start_ts": start_ts,
                "end_ts": end_ts,
                "start": fmt_ts(start_ts, True),
                "end": fmt_ts(end_ts, True),
                "status": status,
            })

        if include_phases and phase_acts:
            try:
                phase_rows = self.phases(
                    phase_acts,
                    now,
                    opened_sec=float(win_sec),
                    upcoming_sec=lookahead_sec,
                )
            except TypeError:
                # 兼容单测中用无新参 lambda 桩替换 self.phases 的情况
                try:
                    phase_rows = self.phases(phase_acts, now)
                except Exception:
                    phase_rows = []
            except Exception:
                phase_rows = []
            for p in phase_rows:
                p_start = int(p.get("start_ts") or 0)
                if not p_start:
                    continue
                p_end = p_start + win_sec
                if p_end <= now or p_start > horizon:
                    continue
                p_act = str(p.get("activity") or "").strip()
                p_title = str(p.get("title") or "").strip()
                if not p_act or any(bad in p_title for bad in _NON_STAGE_PHASE_HINTS):
                    continue
                # 首日第一阶段与主活动开服时间重合（±120s 内）时不重复建窗
                if any(a_name == p_act and abs(a_ts - p_start) <= 120 for a_name, a_ts in act_starts):
                    continue
                status = "active" if p_start <= now < p_end else "upcoming"
                label = f"{p_act} · {p_title}" if p_title and p_title != p_act else p_act
                windows.append({
                    "key": f"phase:{p_act}:{p_title}:{p_start}",
                    "kind": "phase",
                    "activity": p_act,
                    "phase_title": p_title,
                    "label": label,
                    "start_ts": p_start,
                    "end_ts": p_end,
                    "start": fmt_ts(p_start, True),
                    "end": fmt_ts(p_end, True),
                    "status": status,
                })

        # 去重同一 (activity, phase_title, start_ts) 并按开始时间升序排列（保留同刻开启的不同阶段，与 starting_phases 严格对齐）
        dedup: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        for w in windows:
            dk = (w["activity"], str(w.get("phase_title") or ""), int(w["start_ts"]))
            prev = dedup.get(dk)
            if prev is None or (prev["kind"] == "phase" and w["kind"] == "activity"):
                dedup[dk] = w
        out_win = list(dedup.values())
        out_win.sort(key=lambda w: (0 if w["status"] == "active" else 1, int(w["start_ts"]), w["label"]))
        return out_win

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        snap = self.snapshot(now)
        return {
            "activities": len(self.activities(now)),
            "banners": len(self.banners()),
            "current": len(snap["activities"]["current"]),
            "upcoming": len(snap["activities"]["upcoming"]),
        }
