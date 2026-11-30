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
import re
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .prts import Prts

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

# 稀有度标签 -> 允许出现的稀有度集合
RARITY_GATE: Dict[str, Tuple[int, ...]] = {
    TOP_SENIOR: (6,),
    SENIOR: (5,),
    # 公招「新手」标签会出 1★ 机器人和 2★，与 match() 里「1★ 只走新手」一致
    ROOKIE: (1, 2),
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


def normalize_tag(raw: str) -> Optional[str]:
    t = raw.strip()
    if not t:
        return None
    if t in TAGS:
        return t
    if t in TAG_ALIASES:
        return TAG_ALIASES[t]
    for tag in TAGS:  # 前缀/子串兜底："近战位干员" -> 近战位
        if t in tag or tag in t:
            return tag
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
        self._lock = threading.Lock()

    # ---------- 解析 ----------
    @staticmethod
    def _split_tables(text: str) -> List[str]:
        parts = re.split(r"\n\{\|", text)
        return [p.split("\n|}")[0] for p in parts[1:]]

    @staticmethod
    def _cells(table: str) -> List[str]:
        cells: List[str] = []
        for chunk in re.split(r"\n\|-+[^\n]*\n", table):
            for line in chunk.splitlines():
                if line.startswith("|") and not line.startswith("|}"):
                    cells.append(line[1:].strip())
        return cells

    def _parse_page(self, text: str) -> Tuple[Dict[str, RecruitOp], set]:
        """返回 (矩阵表里的干员, 页面上出现过的所有干员名)。"""
        matrix: Dict[str, RecruitOp] = {}
        page_names = set(AVATAR_RE.findall(text))
        for table in self._split_tables(text):
            if "该干员所有TAG" not in table:
                continue
            group: List[str] = []
            for cell in self._cells(table):
                if cell.startswith("!") or cell.startswith("|+"):
                    continue
                group.append(cell)
                if len(group) < 3:
                    continue
                name_m = AVATAR_RE.search(group[0])
                locked_raw, tags_raw = group[1], group[2]
                group = []
                if not name_m:
                    continue
                tags = [t.strip() for t in re.split(r"[，,、/]", tags_raw) if t.strip()]
                locked = [
                    "".join(part.split())
                    for part in re.split(r"<br\s*/?>", locked_raw)
                    if part.strip() and part.strip() != "/"
                ]
                matrix[name_m.group(1).strip()] = RecruitOp(
                    name=name_m.group(1).strip(), tags=tags, locked=locked
                )
        return matrix, page_names

    def pool(self, refresh: bool = False) -> Dict[str, RecruitOp]:
        if not refresh:
            with self._lock:
                if self._pool is not None:
                    return self._pool
        text = self.prts.wikitext("公开招募", refresh=refresh)
        matrix, page_names = self._parse_page(text)

        pool: Dict[str, RecruitOp] = {}
        try:
            rows = self.prts.all_chars()
        except Exception:
            rows = []

        for row in rows:
            cn = (row.get("cn") or "").strip()
            if not cn:
                continue
            try:
                rarity = int(row.get("rarity") or 0) + 1
            except (TypeError, ValueError):
                rarity = 0
            if rarity >= 4 and cn not in page_names:
                continue  # 4★+ 只有页面收录的才在公招池
            tags: List[str] = []
            for tag in [row.get("profession", "")] + (row.get("tag") or "").split():
                tag = tag.strip()
                if tag and tag not in tags:
                    tags.append(tag)
            op = RecruitOp(
                name=cn,
                tags=tags or (matrix.get(cn).tags if cn in matrix else []),
                rarity=rarity,
                profession=row.get("profession", ""),
                position=row.get("position", ""),
                char_id=row.get("charId", ""),
            )
            if cn in matrix:
                op.locked = matrix[cn].locked
                if matrix[cn].tags:
                    op.tags = matrix[cn].tags  # 官方 TAG 优先
            pool[cn] = op

        # 页面提到但 chara 里没有的（极少数），用页面数据补齐
        for name, op in matrix.items():
            pool.setdefault(name, op)

        with self._lock:
            self._pool = pool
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
        # 可能同时出现多个稀有度标签（如「资深」+「高级资深」）。取并集，
        # 与 _max_rarity 的「有高级资深就到 6★」口径一致，避免只取第一个标签
        # 结果依赖标签顺序、把 6★ 误过滤掉。
        gates = [RARITY_GATE[tag] for tag in tags if tag in RARITY_GATE]
        if not gates:
            return None
        merged: Tuple[int, ...] = tuple(sorted({r for g in gates for r in g}))
        return merged

    @staticmethod
    def _max_rarity(tags: Sequence[str]) -> int:
        """没有「高级资深干员」标签时，公开招募最高可出 5★（6★ 必须带高资）。"""
        if TOP_SENIOR in tags:
            return 6
        return 5

    def match(self, tags: Sequence[str]) -> List[RecruitOp]:
        sel = [t for t in tags if t in TAGS]
        if not sel:
            return []
        gate = self._gate(sel)
        base = [t for t in sel if t not in RARITY_GATE]
        cap = self._max_rarity(sel)
        out: List[RecruitOp] = []
        for op in self.pool().values():
            if not all(t in op.tags for t in base):
                continue
            if gate is not None and op.rarity not in gate:
                continue
            if op.rarity == 1 and ROOKIE not in sel:
                continue  # 1★ 机器人只走「新手」或纯随机，不参与常规标签匹配
            if op.rarity and op.rarity > cap:
                continue
            out.append(op)
        out.sort(key=lambda o: (-o.rarity, o.name))
        return out

    def evaluate(self, tags: Sequence[str]) -> Evaluation:
        sel = [t for t in tags if t in TAGS]
        matches = self.match(sel)
        ev = Evaluation(tags=list(sel), matches=matches)
        if matches:
            ev.guaranteed_rarity = min((op.rarity for op in matches if op.rarity), default=0)
            ev.duration = "9:00:00" if ev.guaranteed_rarity >= 4 else "3:50:00"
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
        """补全标签：给定不足 3 个标签时，推荐还能保住最高稀有度的组合。"""
        sel = {t for t in tags if t in TAGS}
        simple = [t for t in TAGS if t not in RARITY_GATE and t not in sel]
        scored: List[Tuple[int, Tuple[str, ...], List[RecruitOp]]] = []
        for extra in itertools.combinations(simple, max(0, 3 - len(sel))):
            combo = tuple(sorted(sel) + list(extra))
            matches = self.match(combo)
            if not matches:
                continue
            low = min((op.rarity for op in matches if op.rarity), default=0)
            scored.append((low, combo, matches))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(combo, matches) for _, combo, matches in scored[:top]]
