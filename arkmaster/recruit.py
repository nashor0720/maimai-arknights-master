"""公开招募：数据解析 + 保底推算。

数据来源（全部来自 PRTS「公开招募」页面与 `chara` 表）：

1. 页面末尾的两张「干员 / 锁定TAG组合 / 该干员所有TAG」矩阵表 —— 只收录 5★ 与 6★ 干员，
   提供「必出」锁定组合与官方 TAG 集；
2. 页面中部的「单TAG / 双TAG / 三TAG 必出结果」表 —— 提供 4★ 池；
3. 「公开招募限定干员」表 —— 提供 1★~5★ 的限定干员；
4. `chara` Cargo 表 —— 提供稀有度、职业与干员标签（TAG 集 = 职业 + tag 字段）。

公招池判定：1★~3★ 全部在池内；4★ 及以上取「页面上出现过的干员」，
再用 `chara` 的稀有度/职业/tag 重建完整 TAG 集。
"""

from __future__ import annotations

import itertools
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .prts import Prts, PrtsError

_LOG = logging.getLogger(__name__)
_ATTR_RE = re.compile(
    r"^[ \t]*[a-zA-Z-]+[ \t]*=[ \t]*(?:\"[^\"]*\"|'[^']*'|[^\s|=]+)"
    r"(?:[ \t]+[a-zA-Z-]+[ \t]*=[ \t]*(?:\"[^\"]*\"|'[^']*'|[^\s|=]+))*[ \t]*\|"
)
_HEADING_RE = re.compile(r"(?m)^=+[ \t]*([^\r\n=]+?)[ \t]*=+[ \t]*$")

# 公开招募的全部标签（用于校验用户输入 / 生成组合）
TAGS: Tuple[str, ...] = (
    "先锋", "近卫", "重装", "狙击", "术师", "医疗", "辅助", "特种",
    "近战位", "远程位",
    "输出", "生存", "防护", "治疗", "支援", "群攻", "减速", "控场",
    "爆发", "削弱", "位移", "召唤", "快速复活", "费用回复", "支援机械", "元素",
    "新手", "资深干员", "高级资深干员",
)

SENIOR = "资深干员"
TOP_SENIOR = "高级资深干员"
ROOKIE = "新手"
ROBOT = "支援机械"

# 互斥的特殊资质/小车标签 -> 对应锁定的唯一星级
RARITY_GATE: Dict[str, Tuple[int, ...]] = {
    TOP_SENIOR: (6,),
    SENIOR: (5,),
    ROOKIE: (2,),
    ROBOT: (1,),
}

AVATAR_RE = re.compile(r"\{\{干员头像\|([^}|]+)")

TAG_ALIASES: Dict[str, str] = {
    "近战": "近战位", "远程": "远程位",
    "高资": TOP_SENIOR, "高级资深": TOP_SENIOR,
    "资深": SENIOR,
    "复活": "快速复活", "回费": "费用回复", "费用": "费用回复",
    "支援机械": "支援机械", "机械": "支援机械", "机器人": "支援机械",
    "群伤": "群攻", "aoe": "群攻", "AOE": "群攻",
    "近卫干员": "近卫", "狙击干员": "狙击", "术师干员": "术师",
}


_TAGS_BY_LEN_DESC: Tuple[str, ...] = tuple(sorted(TAGS, key=len, reverse=True))


def normalize_tag(raw: str) -> Optional[str]:
    t = (raw or "").strip()
    if not t:
        return None
    if t in TAGS:
        return t
    if t in TAG_ALIASES:
        return TAG_ALIASES[t]
    # 1) 输入包含完整标准标签（如 "高级资深干员标签" / "支援机械干员"）：按长度降序，杜绝短标签抢先降级长标签
    for tag in _TAGS_BY_LEN_DESC:
        if tag in t:
            return tag
    # 2) 标准标签包含输入（简写兜底）：要求 ≥2 字且仅在唯一命中时返回，多候选视为歧义拒绝
    if len(t) >= 2:
        hits = [tag for tag in TAGS if t in tag]
        if len(hits) == 1:
            return hits[0]
    return None


@dataclass
class RecruitOp:
    name: str
    tags: List[str] = field(default_factory=list)
    locked: List[str] = field(default_factory=list)
    rarity: int = 0          # 1..6
    profession: str = ""
    position: str = ""
    char_id: str = ""

    @property
    def stars(self) -> str:
        return "★" * self.rarity if self.rarity else "？"


@dataclass
class Evaluation:
    tags: List[str] = field(default_factory=list)
    matches: List[RecruitOp] = field(default_factory=list)
    guaranteed_rarity: int = 0
    duration: str = ""

    @property
    def by_rarity(self) -> Dict[int, List[RecruitOp]]:
        out: Dict[int, List[RecruitOp]] = {}
        for op in self.matches:
            out.setdefault(op.rarity, []).append(op)
        return dict(sorted(out.items(), reverse=True))

    def summary(self) -> str:
        if not self.matches:
            return f"标签「{'、'.join(self.tags)}」招募不到任何干员。"
        parts: List[str] = []
        for rarity, ops in self.by_rarity.items():
            names = "、".join(op.name for op in ops)
            parts.append(f"{'★' * rarity}（{len(ops)}）：{names}")
        head = "标签 " + "、".join(self.tags)
        if self.guaranteed_rarity:
            tail = f"保底 {self.guaranteed_rarity}★ 及以上，建议招募时长 {self.duration}"
        else:
            tail = f"无保底，建议招募时长 {self.duration}"
        return head + "\n" + "\n".join(parts) + "\n" + tail


class Recruit:
    """公开招募数据与计算。"""

    def __init__(self, prts: Prts) -> None:
        self.prts = prts
        self._pool: Optional[Dict[str, RecruitOp]] = None
        self._pool_ts: float = 0.0
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()

    # ---------- 解析 ----------
    @staticmethod
    def _split_tables(text: str) -> List[str]:
        parts = re.split(r"\n\{\|", text)
        return [p.split("\n|}")[0] for p in parts[1:]]

    @staticmethod
    def _rows(table: str) -> List[List[str]]:
        """按行拆出表格单元格，单行 colspan/表头差异不会导致后续整张表错位。"""
        rows: List[List[str]] = []
        for chunk in re.split(r"\n\|-+[^\n]*\n", table):
            row_cells: List[str] = []
            for line in chunk.splitlines():
                s = line.strip()
                if not s.startswith("|") or s.startswith("|}") or s.startswith("|+"):
                    continue
                for part in s[1:].split("||"):
                    cleaned = _ATTR_RE.sub("", part.strip()).strip()
                    row_cells.append(cleaned)
            if row_cells:
                rows.append(row_cells)
        return rows

    @classmethod
    def _cells(cls, table: str) -> List[str]:
        out: List[str] = []
        for row in cls._rows(table):
            out.extend(row)
        return out

    @staticmethod
    def _infer_table_rarity(table: str, prefix: str) -> int:
        """从表前最近小节标题或表内星级标记推断该矩阵表对应的干员稀有度。"""
        # 截断上一张表的结尾，避免前表末尾的「高级资深干员」等字样跨表污染当前表
        chunk = (prefix or "").rsplit("|}", 1)[-1]
        headings = list(_HEADING_RE.finditer(chunk))
        search_area = chunk[headings[-1].start() :] if headings else chunk[-260:]
        star_pats = (
            (6, ("6★", "六星", "6星", "高级资深干员")),
            (5, ("5★", "五星", "5星", "资深干员")),
            (4, ("4★", "四星", "4星")),
            (3, ("3★", "三星", "3星")),
            (2, ("2★", "二星", "2星")),
            (1, ("1★", "一星", "1星", "支援机械")),
        )
        # 优先看最近一个标题本身（精确），再按表前正文最后一次出现位置判定（防长注记误抢）
        if headings:
            title_txt = headings[-1].group(1)
            for star, pats in star_pats:
                if any(p in title_txt for p in pats):
                    return star
        best_pos = -1
        best_star = 0
        for star, pats in star_pats:
            for p in pats:
                pos = search_area.rfind(p)
                if pos > best_pos:
                    best_pos = pos
                    best_star = star
        if best_star:
            return best_star
        if "高级资深干员" in table:
            return 6
        if "资深干员" in table:
            return 5
        return 0

    def _parse_page(self, text: str) -> Tuple[Dict[str, RecruitOp], set]:
        """返回 (矩阵表里的干员, 页面上出现过的所有干员名)。"""
        matrix: Dict[str, RecruitOp] = {}
        page_names = set(AVATAR_RE.findall(text))
        parts = re.split(r"\n\{\|", text)
        for idx in range(1, len(parts)):
            table = parts[idx].split("\n|}")[0]
            if "该干员所有TAG" not in table:
                continue
            table_rarity = self._infer_table_rarity(table, parts[idx - 1])
            for row in self._rows(table):
                data_cells = [c for c in row if not c.startswith("!")]
                if len(data_cells) < 3:
                    continue
                name_m = AVATAR_RE.search(data_cells[0])
                locked_raw, tags_raw = data_cells[1], data_cells[2]
                if not name_m:
                    continue
                tags = [t.strip() for t in re.split(r"[，,、/]", tags_raw) if t.strip()]
                locked = [
                    "".join(part.split())
                    for part in re.split(r"<br\s*/?>", locked_raw)
                    if part.strip() and part.strip() != "/"
                ]
                op_rarity = table_rarity
                if not op_rarity:
                    if TOP_SENIOR in tags:
                        op_rarity = 6
                    elif SENIOR in tags:
                        op_rarity = 5
                    elif ROBOT in tags:
                        op_rarity = 1
                    elif ROOKIE in tags:
                        op_rarity = 2
                matrix[name_m.group(1).strip()] = RecruitOp(
                    name=name_m.group(1).strip(),
                    tags=tags,
                    rarity=op_rarity,
                    locked=locked,
                )
        return matrix, page_names

    def pool(self, refresh: bool = False) -> Dict[str, RecruitOp]:
        ttl = float(getattr(self.prts, "ttl", 7 * 86400) or 7 * 86400)
        now = time.time()
        if not refresh:
            with self._lock:
                if (
                    self._pool is not None
                    and math.isfinite(self._pool_ts)
                    and self._pool_ts <= now + 300.0
                    and now - self._pool_ts <= ttl
                ):
                    return self._pool
        with self._build_lock:
            now = time.time()
            if not refresh:
                with self._lock:
                    if (
                        self._pool is not None
                        and math.isfinite(self._pool_ts)
                        and self._pool_ts <= now + 300.0
                        and now - self._pool_ts <= ttl
                    ):
                        return self._pool
            text = self.prts.wikitext("公开招募", refresh=refresh)
            matrix, page_names = self._parse_page(text)

            # 优先从 PRTS char_obtain 表读取官方精确公招池（覆盖全部 1★~6★ 公招干员，剔除联动/赠送/仅寻访干员）
            obtain_names: set = set()
            obtain_failed = False
            if hasattr(self.prts, "recruit_pool_names"):
                try:
                    obtain_names = set(self.prts.recruit_pool_names(refresh=refresh) or ())
                except Exception as exc:
                    obtain_failed = True
                    _LOG.warning("公招 char_obtain 池拉取失败，优先沿用旧池并在 5 分钟后重试：%s", exc)
                    obtain_names = set()
                if not obtain_names:
                    obtain_failed = True
            else:
                obtain_failed = True

            if obtain_failed:
                # 若内存中已有之前完整构建的公招池，绝不用残缺兜底池覆写污染（缩短 5 分钟后自动重试刷新）
                with self._lock:
                    if self._pool is not None:
                        self._pool_ts = time.time() - max(0.0, ttl - 300.0)
                        return self._pool

            # 仅冷启动且无 char_obtain 缓存时才走离线兜底：使用官方 16 名 3★ 公招白名单，排除未进公招的卡缇与 5 名预备干员
            _FALLBACK_3STAR_RECRUIT = frozenset({
                "克洛丝", "史都华德", "安德切尔", "安赛尔", "斑点", "月见夜", "梓兰", "泡普卡",
                "炎熔", "玫兰莎", "空爆", "米格鲁", "翎羽", "芙蓉", "芬", "香草",
            })

            pool: Dict[str, RecruitOp] = {}
            rows: List[Dict[str, str]] = []
            chars_err: Optional[Exception] = None
            try:
                rows = list(self.prts.all_chars() or [])
            except Exception as exc:
                chars_err = exc
                rows = []

            if not rows:
                # 绝不能把只有 5★/6★ 矩阵的残缺池按满 TTL 缓存（否则所有普通标签都误报必出 5★）
                with self._lock:
                    if self._pool is not None:
                        _LOG.warning("公招重建时 all_chars 失败或为空，沿用旧公招池：%s", chars_err)
                        self._pool_ts = time.time() - max(0.0, ttl - 300.0)
                        return self._pool
                if chars_err is not None:
                    raise PrtsError(f"无法获取干员名表以构建公开招募池：{chars_err}") from chars_err
                raise PrtsError("干员名表为空，拒绝缓存残缺公开招募池")

            for row in rows:
                cn = (row.get("cn") or "").strip()
                if not cn:
                    continue
                raw_r = row.get("rarity")
                if raw_r is None or str(raw_r).strip() == "":
                    rarity = 0
                else:
                    try:
                        rarity = int(raw_r) + 1
                    except (TypeError, ValueError):
                        rarity = 0
                if obtain_names:
                    if cn not in obtain_names and cn not in page_names:
                        continue
                    # 1★~3★ 严格以 char_obtain 公招池为准，防止混入联动小车（U-Official/虎狼丸等）或仅寻访三星（卡缇等）
                    if rarity <= 3 and cn not in obtain_names:
                        continue
                else:
                    # 离线兜底：1★ 与 4★+ 必须在「公开招募」页面出现过；3★ 严格限定官方 16 名白名单
                    if rarity == 3 and cn not in _FALLBACK_3STAR_RECRUIT:
                        continue
                    if (rarity == 1 or rarity >= 4) and cn not in page_names:
                        continue

                # 完整拼接 TAG：职业 + 站位（近战位/远程位） + 词缀标签
                tags: List[str] = []
                raw_tags = [row.get("profession", ""), row.get("position", "")] + (row.get("tag") or "").split()
                if cn in matrix and matrix[cn].tags:
                    raw_tags.extend(matrix[cn].tags)
                for raw_tag in raw_tags:
                    clean_tag = raw_tag.strip()
                    if clean_tag and clean_tag not in tags:
                        tags.append(clean_tag)

                op = RecruitOp(
                    name=cn,
                    tags=tags,
                    rarity=rarity,
                    profession=row.get("profession", ""),
                    position=row.get("position", ""),
                    char_id=row.get("charId", ""),
                )
                if cn in matrix:
                    op.locked = matrix[cn].locked
                pool[cn] = op

            # 页面提到但 chara 里没有的（极少数），用页面数据补齐
            for name, op in matrix.items():
                pool.setdefault(name, op)

            ts_store = time.time() - max(0.0, ttl - 300.0) if obtain_failed else time.time()
            with self._lock:
                self._pool = pool
                self._pool_ts = ts_store
            return pool

    def known_tags(self, query: str) -> List[str]:
        found = set()
        for op in self.pool().values():
            for tag in op.tags:
                if query in tag or tag in query:
                    found.add(tag)
        return sorted(found)

    # ---------- 计算 ----------
    def _gate(self, tags: Sequence[str]) -> Optional[Tuple[int, ...]]:
        """检查特殊星级标签（高资=6★、资深=5★、新手=2★、支援机械=1★）。

        游戏内单个干员不可能同时属于两个不同星级，因此若同时勾选了两个互斥星级标签
        （如「高级资深干员 + 资深干员」或「新手 + 支援机械」），必有一项被划掉，作为不划签组合返回空。
        """
        hit_gates = [RARITY_GATE[tag] for tag in dict.fromkeys(tags) if tag in RARITY_GATE]
        if not hit_gates:
            return None
        if len(hit_gates) > 1:
            return ()
        return hit_gates[0]

    @staticmethod
    def _max_rarity(tags: Sequence[str]) -> int:
        """没有「高级资深干员」标签时，公开招募最高可出 5★（6★ 必须带高资）。"""
        if TOP_SENIOR in tags:
            return 6
        return 5

    def match(self, tags: Sequence[str]) -> List[RecruitOp]:
        sel = [t for t in dict.fromkeys(tags) if t in TAGS]
        if not sel:
            return []
        gate = self._gate(sel)
        if gate == ():
            return []
        # 新手与支援机械本身也写在干员的 op.tags 里，高资/资深则由星级决定
        base = [t for t in sel if t not in (TOP_SENIOR, SENIOR)]
        cap = self._max_rarity(sel)
        out: List[RecruitOp] = []
        for op in self.pool().values():
            if not all(t in op.tags for t in base):
                continue
            if gate is not None:
                if op.rarity not in gate:
                    continue
            else:
                # 常规 9:00:00 招募（未选高资/资深/新手/支援机械）：
                # 仅可能出现 3★~5★（1★ 小车仅在选「支援机械」时展示，2★ 仅在选「新手」时展示）
                if op.rarity < 3 or op.rarity > cap:
                    continue
            if op.rarity and op.rarity > cap:
                continue
            out.append(op)
        out.sort(key=lambda o: (-o.rarity, o.name))
        return out

    def evaluate(self, tags: Sequence[str]) -> Evaluation:
        sel = [t for t in dict.fromkeys(tags) if t in TAGS]
        matches = self.match(sel)
        ev = Evaluation(tags=list(sel), matches=matches)
        if matches:
            ev.guaranteed_rarity = min((op.rarity for op in matches if op.rarity), default=0)
            if ev.guaranteed_rarity == 1:
                ev.duration = "3:50:00"
            elif ev.guaranteed_rarity == 2:
                ev.duration = "7:30:00"
            else:
                ev.duration = "9:00:00"
        return ev

    def guaranteed(
        self, min_rarity: int = 4, max_tags: int = 2
    ) -> List[Tuple[Tuple[str, ...], List[RecruitOp]]]:
        """枚举所有「必出 min_rarity★ 及以上」的标签组合。"""
        found: List[Tuple[Tuple[str, ...], List[RecruitOp]]] = []
        simple = [t for t in TAGS if t not in RARITY_GATE]
        for size in range(1, max_tags + 1):
            for combo in itertools.combinations(simple, size):
                matches = self.match(combo)
                if not matches:
                    continue
                low = min((op.rarity for op in matches if op.rarity), default=0)
                if low and low >= min_rarity:
                    found.append((combo, matches))
        found.sort(key=lambda item: (-min(o.rarity for o in item[1]), item[0]))
        return found

    def best_for(
        self, tags: Sequence[str], top: int = 3
    ) -> List[Tuple[Tuple[str, ...], List[RecruitOp]]]:
        """补全标签：给定不足 3 个标签时，枚举 1~3 标签组合推荐能保住最高稀有度且最简洁的组合。"""
        sel = {t for t in tags if t in TAGS}
        simple = [t for t in TAGS if t not in RARITY_GATE and t not in sel]
        scored: List[Tuple[int, int, Tuple[str, ...], List[RecruitOp]]] = []
        min_extra = 0 if sel else 1
        max_extra = max(0, 3 - len(sel))
        for k in range(min_extra, max_extra + 1):
            for extra in itertools.combinations(simple, k):
                combo = tuple(sorted(sel) + list(extra))
                if not combo:
                    continue
                matches = self.match(combo)
                if not matches:
                    continue
                low = min((op.rarity for op in matches if op.rarity), default=0)
                scored.append((low, len(combo), combo, matches))
        scored.sort(key=lambda item: (-item[0], item[1], item[2]))
        return [(combo, matches) for _, _, combo, matches in scored[: max(0, int(top))]]
