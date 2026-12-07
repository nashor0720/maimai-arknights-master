"""企鹅物流（penguin-stats）掉落数据。

三个端点：

* ``/PenguinStats/api/v2/stages?server=CN``          —— 关卡表（含理智消耗、掉落上限）
* ``/PenguinStats/api/v2/result/matrix?server=CN``   —— 掉落矩阵（``quantity/times`` 即掉率）
* ``/PenguinStats/api/v2/items``                     —— 物品表（含中文别名，便于口语匹配）

注意：服务端的 ``itemIds=`` / ``stageIds=`` 过滤参数会被静默忽略，
所以必须整份拉回来后本地过滤。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import net
from .data import item_alias

BASE = "https://penguin-stats.cn/PenguinStats/api/v2"
_LOG = logging.getLogger(__name__)
_STALE_RETRY_BACKOFF = 300.0
_VALID_SERVERS = frozenset({"CN", "US", "JP", "KR"})


def _norm_server(server: str) -> str:
    sv = str(server or "CN").strip().upper()
    if sv not in _VALID_SERVERS:
        raise ValueError(f"不支持的企鹅物流区服：{server!r}")
    return sv

# 关卡类型里不适合作为"刷材料推荐"的
_EXCLUDE_STAGE_TYPES = {"TOWER", "CAMPAIGN", "CLOSED", "PERMANENT"}

# 伪关卡（不是真实可刷图）
_PSEUDO_STAGE_RE = re.compile(r"^(recruit|randomMaterial|gacha|lucky)", re.I)


class Penguin:
    def __init__(self, cache_dir: Optional[str] = None, ttl: float = 86400) -> None:
        self.cache_dir = cache_dir
        self.ttl = ttl
        self._lock = threading.Lock()
        self._stages: Dict[str, List[Dict[str, Any]]] = {}
        self._stages_ts: Dict[str, float] = {}
        self._matrix: Dict[str, List[Dict[str, Any]]] = {}
        self._matrix_ts: Dict[str, float] = {}
        self._items: Optional[List[Dict[str, Any]]] = None
        self._items_ts: float = 0.0
        self._by_key: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}
        self._inflight: Dict[str, threading.Event] = {}
        self._stale_hits: int = 0
        self._tls = threading.local()
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    def _mark_stale(self) -> None:
        with self._lock:
            self._stale_hits += 1
        self._tls.stale_hits = int(getattr(self._tls, "stale_hits", 0)) + 1

    def thread_stale_hits(self) -> int:
        return int(getattr(self._tls, "stale_hits", 0))

    def _stale_mem_ts(self) -> float:
        return time.time() - max(0.0, float(self.ttl) - _STALE_RETRY_BACKOFF)

    @staticmethod
    def _valid_payload(name: str, data: Any) -> Optional[List[Dict[str, Any]]]:
        """校验企鹅物流响应形状并归一化为非空 dict 列表，防止 HTTP 200 空包/错结构投毒覆盖缓存。"""
        raw = data
        if name.startswith("matrix") and isinstance(raw, dict):
            raw = raw.get("matrix") or raw.get("data")
        if not isinstance(raw, list) or not raw:
            return None
        rows = [row for row in raw if isinstance(row, dict)]
        return rows if rows else None

    # ------------------------------------------------------------ 缓存
    def _path(self, name: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, f"penguin_{name}.json")

    def _read(self, name: str, allow_stale: bool = False) -> Optional[Any]:
        path = self._path(name)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    blob = json.load(fh)
                if allow_stale or time.time() - blob.get("ts", 0) <= self.ttl:
                    return blob.get("data")
            except Exception:
                pass
        return None

    def _write(self, name: str, data: Any) -> None:
        path = self._path(name)
        if not path:
            return
        try:
            net.atomic_write_text(path, json.dumps({"ts": time.time(), "data": data}, ensure_ascii=False))
        except Exception as exc:
            _LOG.warning("企鹅物流缓存写入失败（%s）：%s", name, exc)

    def _get(
        self,
        name: str,
        url: str,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        if not refresh:
            hit = self._valid_payload(name, self._read(name))
            if hit is not None:
                return hit, False
        # Single-flight：缓存过期瞬间并发只放行一个线程去拉大 JSON，其余等待复用结果
        wait_ev: Optional[threading.Event] = None
        owner_ev: Optional[threading.Event] = None
        with self._lock:
            existing = self._inflight.get(name)
            if existing is not None:
                wait_ev = existing
            else:
                owner_ev = threading.Event()
                self._inflight[name] = owner_ev
        if wait_ev is not None:
            wait_s = 35.0
            if deadline is not None:
                wait_s = max(0.2, min(wait_s, deadline - time.monotonic()))
            wait_ev.wait(timeout=wait_s)
            hit = self._valid_payload(name, self._read(name))
            if hit is not None:
                return hit, False
            stale = self._valid_payload(name, self._read(name, allow_stale=True))
            if stale is not None:
                self._mark_stale()
                return stale, True
            if deadline is not None and time.monotonic() >= deadline - 0.5:
                raise TimeoutError(f"企鹅物流 {name} 等待单飞超时")
            # 前一个请求失败且预算仍有余量，兜底自行拉一次
            return self._get_direct(name, url, deadline=deadline, retries=retries)
        try:
            if not refresh:
                hit = self._valid_payload(name, self._read(name))
                if hit is not None:
                    return hit, False
            return self._get_direct(name, url, deadline=deadline, retries=retries)
        finally:
            with self._lock:
                if self._inflight.get(name) is owner_ev:
                    self._inflight.pop(name, None)
            if owner_ev is not None:
                owner_ev.set()

    def _get_direct(
        self,
        name: str,
        url: str,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        eff_deadline = deadline if deadline is not None else (time.monotonic() + 30.0)
        try:
            data = net.fetch_json(url, timeout=30, retries=retries, deadline=eff_deadline)
            rows = self._valid_payload(name, data)
            if rows is None:
                raise RuntimeError(f"企鹅物流 {name} 返回空或异常结构")
        except Exception as exc:
            stale = self._valid_payload(name, self._read(name, allow_stale=True))
            if stale is not None:
                self._mark_stale()
                _LOG.warning("企鹅物流 %s 拉取失败，降级使用旧缓存：%s", name, exc)
                return stale, True
            raise
        self._write(name, data)
        return rows, False

    # ------------------------------------------------------------ 数据
    def stages(
        self,
        server: str = "CN",
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> List[Dict[str, Any]]:
        server = _norm_server(server)
        now = time.time()
        if not refresh:
            with self._lock:
                cached = self._stages.get(server)
                if cached is not None and now - self._stages_ts.get(server, 0.0) <= self.ttl:
                    return cached
        rows, used_stale = self._get(
            f"stages_{server}",
            f"{BASE}/stages?server={server}",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._stages[server] = rows
            self._stages_ts[server] = self._stale_mem_ts() if used_stale else time.time()
            return rows

    def matrix(
        self,
        server: str = "CN",
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> List[Dict[str, Any]]:
        server = _norm_server(server)
        now = time.time()
        if not refresh:
            with self._lock:
                cached = self._matrix.get(server)
                if cached is not None and now - self._matrix_ts.get(server, 0.0) <= self.ttl:
                    return cached
        rows, used_stale = self._get(
            f"matrix_{server}",
            f"{BASE}/result/matrix?server={server}&show_closed_zones=false",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._matrix[server] = rows
            self._matrix_ts[server] = self._stale_mem_ts() if used_stale else time.time()
            # 倒排索引依赖对应 server 的 matrix，重拉后仅失效该 server 索引
            self._by_key.pop(server, None)
            return rows

    def items(
        self,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> List[Dict[str, Any]]:
        now = time.time()
        if not refresh:
            with self._lock:
                if self._items is not None and now - self._items_ts <= self.ttl:
                    return self._items
        rows, used_stale = self._get(
            "items",
            f"{BASE}/items",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._items = rows
            self._items_ts = self._stale_mem_ts() if used_stale else time.time()
            return self._items

    # ------------------------------------------------------------ 索引
    def stage_map(self, server: str = "CN") -> Dict[str, Dict[str, Any]]:
        return {s.get("stageId", ""): s for s in self.stages(server) if s.get("stageId")}

    def item_map(self) -> Dict[str, Dict[str, Any]]:
        return {str(i.get("itemId")): i for i in self.items() if i.get("itemId") is not None}

    def item_names(self) -> Dict[str, str]:
        return {k: (v.get("name") or "") for k, v in self.item_map().items()}

    def find_item(self, query: str) -> Optional[Dict[str, Any]]:
        """按名称/别名找物品（企鹅的 items 带 ``alias.zh`` 列表）。"""
        q = (query or "").strip()
        if not q:
            return None
        q = self._apply_local_alias(q)
        items = self.items()
        # 1) 精确
        for it in items:
            if it.get("name") == q:
                return it
        # 2) 官方别名（alias 是 {"ja": [...], "zh": [...]} 的列表结构）
        for it in items:
            alias = it.get("alias") or {}
            for vals in alias.values():
                if isinstance(vals, str):
                    vals = [vals]
                if q in (vals or []):
                    return it
        # 3) 名称包含（仅对 ≥2 字查询词生效，单字只走精确匹配与别名，防止错配其他材料）
        if len(q) < 2:
            return None
        cands = [it for it in items if q in (it.get("name") or "")]
        if cands:
            cands.sort(key=lambda it: len(it.get("name") or ""))
            return cands[0]
        return None

    def _apply_local_alias(self, q: str) -> str:
        return item_alias(q)

    # ------------------------------------------------------------ 掉率
    def _matrix_index(self, server: str = "CN") -> Dict[Tuple[str, str], Dict[str, Any]]:
        server = _norm_server(server)
        with self._lock:
            existing = self._by_key.get(server)
            if existing:
                return existing
        idx: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for row in self.matrix(server):
            key = (row.get("stageId", ""), str(row.get("itemId", "")))
            idx[key] = row
        with self._lock:
            self._by_key[server] = idx
        return idx

    @staticmethod
    def _rate(row: Optional[Dict[str, Any]]) -> float:
        if not row:
            return 0.0
        times = row.get("times") or 0
        qty = row.get("quantity") or 0
        if not times:
            return 0.0
        return qty / times

    def drop_rate(self, stage_id: str, item_id: Any, server: str = "CN") -> Optional[Dict[str, Any]]:
        row = self._matrix_index(server).get((stage_id, str(item_id)))
        if row is None:
            return None
        return {
            "rate": self._rate(row),
            "times": row.get("times") or 0,
            "quantity": row.get("quantity") or 0,
            "std_dev": row.get("stdDev"),
        }

    @staticmethod
    def stage_open(stage: Dict[str, Any], server: str = "CN",
                   now: Optional[float] = None) -> bool:
        """关卡现在是否真的能刷。

        常驻关卡（MAIN 等）在 ``existence`` 里只有 ``exist``，没有关闭时间，永远可刷；
        活动关卡带 ``openTime``/``closeTime``，**只有当前处于开放窗口内才算当期活动**。
        已经结束的旧活动（别传/插曲的历史期次）虽然 ``exist`` 仍为 true、企鹅也还留着数据，
        但那份数据混了活动期与非活动期两种掉率，不能拿来推荐。
        """
        info = (stage or {}).get("existence") or {}
        entry = info.get(server)
        if not isinstance(entry, dict) or not entry:
            return True
        if not entry.get("exist"):
            return False
        close_ms = entry.get("closeTime")
        if not close_ms:
            return True
        now_ms = (now if now is not None else time.time()) * 1000
        open_ms = entry.get("openTime") or 0
        return open_ms <= now_ms <= close_ms

    @classmethod
    def current_event(cls, stage: Dict[str, Any], server: str = "CN",
                      now: Optional[float] = None) -> bool:
        """活动关卡是否处在**当期**活动窗口内。

        注意别传/插曲的 ``*_perm`` 关卡在企鹅里是永久 ``exist`` 且没有 ``closeTime``，
        它们的样本把「活动期」和「常驻期」的掉落混在一起，掉率口径不可信，
        所以这里只认真的带有 ``closeTime`` 且当前仍在窗口内的当期活动。
        """
        entry = ((stage or {}).get("existence") or {}).get(server)
        if not isinstance(entry, dict) or not entry:
            return False
        close_ms = entry.get("closeTime")
        if not close_ms or not entry.get("exist"):
            return False
        now_ms = (now if now is not None else time.time()) * 1000
        open_ms = entry.get("openTime") or 0
        return open_ms <= now_ms <= close_ms

    def usable_stages(self, server: str = "CN") -> List[Dict[str, Any]]:
        """过滤掉不能刷的关卡（活动已关闭、伪关卡等）。"""
        out = []
        for s in self.stages(server):
            sid = s.get("stageId") or ""
            code = s.get("code") or ""
            if not sid or _PSEUDO_STAGE_RE.match(sid) or _PSEUDO_STAGE_RE.match(code):
                continue
            stype = (s.get("stageType") or "").upper()
            if stype in _EXCLUDE_STAGE_TYPES:
                continue
            # 过滤已结束的活动关与常驻插曲/别传混合样本，与 best_stages 口径保持一致
            if stype == "ACTIVITY" and not self.current_event(s, server):
                continue
            if not s.get("apCost"):
                continue
            out.append(s)
        return out

    def best_stages(
        self,
        item_query: str,
        limit: int = 5,
        min_times: int = 30,
        server: str = "CN",
        include_event: bool = True,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """找出掉率最高的关卡。

        返回 ``(item, [{stage, rate, times, ap_cost, expected_ap}...])``，
        其中 ``expected_ap = apCost / rate`` 即"平均理智一件"。
        """
        item = self.find_item(item_query)
        if item is None:
            return None, []
        item_id = str(item.get("itemId"))
        stages = self.stage_map(server)
        rows: List[Dict[str, Any]] = []
        for row in self.matrix(server):
            if str(row.get("itemId")) != item_id:
                continue
            times = row.get("times") or 0
            if times < min_times:
                continue
            sid = row.get("stageId") or ""
            st = stages.get(sid)
            if not st:
                continue
            code = st.get("code") or ""
            if _PSEUDO_STAGE_RE.match(sid) or _PSEUDO_STAGE_RE.match(code):
                continue
            stype = (st.get("stageType") or "").upper()
            if stype in _EXCLUDE_STAGE_TYPES:
                continue
            if not include_event and stype == "ACTIVITY":
                continue
            # 活动关卡只留「当期活动」：旧活动/别传插曲的掉率混了活动期与非活动期，不可信
            if stype == "ACTIVITY" and not self.current_event(st, server):
                continue
            if not st.get("apCost"):
                continue
            per_run = self._rate(row)
            if per_run <= 0:
                continue
            ap = st.get("apCost") or 0
            rows.append({
                "stage": st,
                "stage_id": sid,
                "code": code,
                "zone_id": st.get("zoneId"),
                "stage_type": stype,
                "ap_cost": ap,
                "per_run": per_run,
                "rate": per_run,
                "times": times,
                "ap_per_unit": ap / per_run if per_run else 0.0,
                "expected_ap": ap / per_run if per_run else 0.0,
            })
        # 同一关卡可能有「普通/磨难」等多个 stageId，按关卡代号去重，
        # 保留样本量最大的那条（最能代表真实掉率）。
        dedup: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            key = r["code"] or r["stage_id"]
            cur = dedup.get(key)
            if cur is None or r["times"] > cur["times"]:
                dedup[key] = r
        rows = list(dedup.values())
        rows.sort(key=lambda r: (-r["per_run"], -r["times"]))
        return item, rows[:limit]
