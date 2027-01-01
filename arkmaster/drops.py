"""企鹅物流（penguin-stats）掉落数据。

四个端点：

* ``/PenguinStats/api/v2/stages?server=CN``          —— 关卡表（含理智消耗、掉落上限）
* ``/PenguinStats/api/v2/zones``                     —— 章节/活动表（含权威中文活动名与复刻名）
* ``/PenguinStats/api/v2/result/matrix?server=CN``   —— 掉落矩阵（``quantity/times`` 即掉率）
* ``/PenguinStats/api/v2/items``                     —— 物品表（含中文别名，便于口语匹配）

注意：服务端的 ``itemIds=`` / ``stageIds=`` 过滤参数会被静默忽略，
所以必须整份拉回来后本地过滤。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import net
from .data import item_alias

BASE = "https://penguin-stats.cn/PenguinStats/api/v2"
_LOG = logging.getLogger(__name__)
_STALE_RETRY_BACKOFF = 300.0
_FAIL_COOLDOWN = 20.0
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
        self._zones: Optional[List[Dict[str, Any]]] = None
        self._zones_ts: float = 0.0
        self._by_key: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}
        self._by_key_ts: Dict[str, float] = {}
        self._inflight: Dict[str, Dict[str, Any]] = {}
        self._fail_cache: Dict[str, Tuple[float, Exception]] = {}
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

    def _read_with_ts(self, name: str, allow_stale: bool = False) -> Tuple[Optional[Any], Optional[float]]:
        path = self._path(name)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    blob = json.load(fh)
                if not isinstance(blob, dict):
                    return None, None
                raw_ts = blob.get("ts")
                if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                    return None, None
                ts = float(raw_ts)
                if not math.isfinite(ts):
                    return None, None
                now = time.time()
                if allow_stale or (ts <= now + 300.0 and now - ts <= self.ttl):
                    return blob.get("data"), ts
            except Exception:
                pass
        return None, None

    def _read(self, name: str, allow_stale: bool = False) -> Optional[Any]:
        data, _ts = self._read_with_ts(name, allow_stale=allow_stale)
        return data

    def _write(self, name: str, data: Any) -> float:
        ts = time.time()
        path = self._path(name)
        if not path:
            return ts
        try:
            net.atomic_write_text(path, json.dumps({"ts": ts, "data": data}, ensure_ascii=False))
        except Exception as exc:
            _LOG.warning("企鹅物流缓存写入失败（%s）：%s", name, exc)
        return ts

    def _get(
        self,
        name: str,
        url: str,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> Tuple[List[Dict[str, Any]], bool, float]:
        if not refresh:
            raw_hit, hit_ts = self._read_with_ts(name)
            hit = self._valid_payload(name, raw_hit)
            if hit is not None and hit_ts is not None:
                return hit, False, hit_ts
            with self._lock:
                fail = self._fail_cache.get(name)
            if fail is not None:
                if time.monotonic() - fail[0] < _FAIL_COOLDOWN:
                    raise fail[1]
                with self._lock:
                    if self._fail_cache.get(name) is fail:
                        self._fail_cache.pop(name, None)
        # Single-flight：传递 (val, stale, ts, err)，避免失败惊群并支持 cache_dir=None 内存复用
        wait_slot: Optional[Dict[str, Any]] = None
        owner_slot: Optional[Dict[str, Any]] = None
        with self._lock:
            existing = self._inflight.get(name)
            if existing is not None:
                wait_slot = existing
            else:
                owner_slot = {"ev": threading.Event(), "val": None, "stale": False, "ts": None, "err": None}
                self._inflight[name] = owner_slot
        if wait_slot is not None:
            wait_s = 35.0
            if deadline is not None:
                wait_s = max(0.2, min(wait_s, deadline - time.monotonic()))
            signaled = wait_slot["ev"].wait(timeout=wait_s)
            if signaled:
                if wait_slot["val"] is not None:
                    if wait_slot["stale"]:
                        self._mark_stale()
                    return wait_slot["val"], bool(wait_slot["stale"]), float(wait_slot["ts"] or time.time())
                if wait_slot["err"] is not None:
                    raise wait_slot["err"]
            raw_hit, hit_ts = self._read_with_ts(name)
            hit = self._valid_payload(name, raw_hit)
            if hit is not None and hit_ts is not None:
                return hit, False, hit_ts
            raw_stale, stale_ts = self._read_with_ts(name, allow_stale=True)
            stale = self._valid_payload(name, raw_stale)
            if stale is not None:
                self._mark_stale()
                return stale, True, float(stale_ts or self._stale_mem_ts())
            if deadline is not None and time.monotonic() >= deadline - 0.5:
                raise TimeoutError(f"企鹅物流 {name} 等待单飞超时")
            return self._get_direct(name, url, deadline=deadline, retries=retries)
        try:
            if not refresh:
                raw_hit, hit_ts = self._read_with_ts(name)
                hit = self._valid_payload(name, raw_hit)
                if hit is not None and hit_ts is not None:
                    owner_slot["val"] = hit
                    owner_slot["stale"] = False
                    owner_slot["ts"] = hit_ts
                    return hit, False, hit_ts
            rows, used_stale, ts = self._get_direct(name, url, deadline=deadline, retries=retries)
            owner_slot["val"] = rows
            owner_slot["stale"] = used_stale
            owner_slot["ts"] = ts
            return rows, used_stale, ts
        except Exception as exc:
            if owner_slot is not None:
                owner_slot["err"] = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(name) is owner_slot:
                    self._inflight.pop(name, None)
            if owner_slot is not None:
                owner_slot["ev"].set()

    def _get_direct(
        self,
        name: str,
        url: str,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> Tuple[List[Dict[str, Any]], bool, float]:
        eff_deadline = deadline if deadline is not None else (time.monotonic() + 30.0)
        try:
            if deadline is not None and time.monotonic() >= deadline - 0.1:
                raise TimeoutError(f"企鹅物流 {name} 已超过请求预算")
            data = net.fetch_json(url, timeout=30, retries=retries, deadline=eff_deadline)
            rows = self._valid_payload(name, data)
            if rows is None:
                raise RuntimeError(f"企鹅物流 {name} 返回空或异常结构")
        except Exception as exc:
            raw_stale, _stale_ts = self._read_with_ts(name, allow_stale=True)
            stale = self._valid_payload(name, raw_stale)
            if stale is not None:
                self._mark_stale()
                with self._lock:
                    self._fail_cache.pop(name, None)
                _LOG.warning("企鹅物流 %s 拉取失败，降级使用旧缓存：%s", name, exc)
                return stale, True, self._stale_mem_ts()
            with self._lock:
                self._fail_cache[name] = (time.monotonic(), exc)
            raise
        with self._lock:
            self._fail_cache.pop(name, None)
        ts = self._write(name, data)
        return rows, False, ts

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
                ts = self._stages_ts.get(server, 0.0)
                if cached is not None and ts <= now + 300.0 and now - ts <= self.ttl:
                    return cached
        rows, used_stale, ts = self._get(
            f"stages_{server}",
            f"{BASE}/stages?server={server}",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._stages[server] = rows
            self._stages_ts[server] = self._stale_mem_ts() if used_stale else ts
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
                ts = self._matrix_ts.get(server, 0.0)
                if cached is not None and ts <= now + 300.0 and now - ts <= self.ttl:
                    return cached
        rows, used_stale, ts = self._get(
            f"matrix_{server}",
            f"{BASE}/result/matrix?server={server}&show_closed_zones=false",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._matrix[server] = rows
            self._matrix_ts[server] = self._stale_mem_ts() if used_stale else ts
            self._by_key.pop(server, None)
            self._by_key_ts.pop(server, None)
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
                if self._items is not None and self._items_ts <= now + 300.0 and now - self._items_ts <= self.ttl:
                    return self._items
        rows, used_stale, ts = self._get(
            "items",
            f"{BASE}/items",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._items = rows
            self._items_ts = self._stale_mem_ts() if used_stale else ts
            return self._items

    def zones(
        self,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> List[Dict[str, Any]]:
        now = time.time()
        if not refresh:
            with self._lock:
                if self._zones is not None and self._zones_ts <= now + 300.0 and now - self._zones_ts <= self.ttl:
                    return self._zones
        rows, used_stale, ts = self._get(
            "zones",
            f"{BASE}/zones",
            refresh,
            deadline=deadline,
            retries=retries,
        )
        with self._lock:
            self._zones = rows
            self._zones_ts = self._stale_mem_ts() if used_stale else ts
            return self._zones

    # ------------------------------------------------------------ 索引
    def stage_map(self, server: str = "CN", *, deadline: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        rows = self.stages(server, deadline=deadline) if deadline is not None else self.stages(server)
        return {s.get("stageId", ""): s for s in rows if s.get("stageId")}

    def zone_names(self, *, deadline: Optional[float] = None) -> Dict[str, str]:
        """``zoneId -> 中文活动/章节名``（直接对齐企鹅关卡表的 ``zoneId``）。"""
        rows = self.zones(deadline=deadline) if deadline is not None else self.zones()
        out: Dict[str, str] = {}
        for z in rows:
            if not isinstance(z, dict):
                continue
            zid = str(z.get("zoneId") or "").strip()
            if not zid:
                continue
            i18n = z.get("zoneName_i18n")
            raw_name = ""
            if isinstance(i18n, dict):
                raw_name = str(i18n.get("zh") or "").strip()
            if not raw_name:
                raw_name = str(z.get("zoneName") or "").strip()
            if raw_name:
                out[zid] = raw_name.replace("・", "·")
        return out

    def item_map(self, *, deadline: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        rows = self.items(deadline=deadline) if deadline is not None else self.items()
        return {str(i.get("itemId")): i for i in rows if i.get("itemId") is not None}

    def item_names(self, *, deadline: Optional[float] = None) -> Dict[str, str]:
        imap = self.item_map(deadline=deadline) if deadline is not None else self.item_map()
        return {k: (v.get("name") or "") for k, v in imap.items()}

    def find_item(self, query: str, *, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """按名称/别名找物品（企鹅的 items 带 ``alias.zh`` 列表）。"""
        q = (query or "").strip()
        if not q:
            return None
        q = self._apply_local_alias(q)
        items = self.items(deadline=deadline) if deadline is not None else self.items()
        # 1) 精确
        for it in items:
            if it.get("name") == q:
                return it
        # 2) 官方别名（alias 是 {"ja": [...], "zh": [...]} 的列表结构）
        for it in items:
            alias = it.get("alias") or {}
            for vals in alias.values():
                val_list = [vals] if isinstance(vals, str) else (vals or [])
                if q in val_list:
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
        now = time.time()
        with self._lock:
            existing = self._by_key.get(server)
            idx_ts = self._by_key_ts.get(server, 0.0)
            mat_ts = self._matrix_ts.get(server, 0.0)
            if existing is not None and now < getattr(self, "_index_expiry", {}).get(server, float("inf")) and idx_ts == mat_ts and mat_ts <= now + 300.0 and now - mat_ts <= self.ttl:
                return existing
        rows = self.matrix(server)
        with self._lock:
            mat_ts = self._matrix_ts.get(server, 0.0)
        idx: Dict[Tuple[str, str], Dict[str, Any]] = {}
        now_s = time.time()
        next_change = float("inf")
        for row in rows:
            for field in ("start", "end"):
                try:
                    boundary = float(row.get(field) or 0) / 1000
                    if now_s < boundary < next_change:
                        next_change = boundary
                except (TypeError, ValueError):
                    continue
            if not self.matrix_row_active(row, now=now_s):
                continue
            key = (row.get("stageId", ""), str(row.get("itemId", "")))
            prev = idx.get(key)
            if prev is None or (row.get("times") or 0) >= (prev.get("times") or 0):
                idx[key] = row
        with self._lock:
            if self._matrix_ts.get(server, 0.0) == mat_ts:
                self._by_key[server] = idx
                self._index_expiry = getattr(self, "_index_expiry", {})
                self._index_expiry[server] = next_change
                self._by_key_ts[server] = mat_ts
        return idx

    @staticmethod
    def matrix_row_active(row: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
        """掉落矩阵条目是否仍处于生效期。

        企鹅物流 ``/result/matrix?show_closed_zones=false`` 仍会返回已结束的限时附加掉落
        （例如主线第十四章首发限时掉落、历届「罗德岛物资补给」「应急理智小样」等），
        这类条目带已过期的 ``end`` 毫秒时间戳；常驻与当期生效条目 ``end`` 为 ``None`` 或晚于当前时间。
        """
        if not isinstance(row, dict):
            return False
        try:
            if float(row.get("start") or 0) > (time.time() if now is None else now) * 1000:
                return False
        except (TypeError, ValueError):
            return False
        end_ms = row.get("end")
        if end_ms is None:
            return True
        if isinstance(end_ms, bool):
            return True
        try:
            end_f = float(end_ms)
        except (TypeError, ValueError):
            return True
        if not math.isfinite(end_f) or end_f <= 0:
            return True
        now_ms = (now if now is not None else time.time()) * 1000.0
        return end_f > now_ms

    @staticmethod
    def _rate(row: Optional[Dict[str, Any]]) -> float:
        if not row:
            return 0.0
        try:
            times = float(row.get("times") or 0)
            qty = float(row.get("quantity") or 0)
        except (TypeError, ValueError):
            return 0.0
        if not (math.isfinite(times) and math.isfinite(qty)) or times <= 0 or qty <= 0:
            return 0.0
        rate = qty / times
        return rate if math.isfinite(rate) and rate > 0 else 0.0

    def drop_rate(self, stage_id: str, item_id: Any, server: str = "CN") -> Optional[Dict[str, Any]]:
        row = self._matrix_index(server).get((stage_id, str(item_id)))
        if row is None or not self.matrix_row_active(row):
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
        now_ms = (now if now is not None else time.time()) * 1000
        open_ms = entry.get("openTime") or 0
        return open_ms <= now_ms and (not close_ms or now_ms < close_ms)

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
        return open_ms <= now_ms < close_ms

    def usable_stages(self, server: str = "CN", *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        """过滤掉不能刷的关卡（活动已关闭、伪关卡等）。"""
        out = []
        stage_list = self.stages(server, deadline=deadline) if deadline is not None else self.stages(server)
        for s in stage_list:
            sid = s.get("stageId") or ""
            code = s.get("code") or ""
            if not sid or _PSEUDO_STAGE_RE.match(sid) or _PSEUDO_STAGE_RE.match(code):
                continue
            stype = (s.get("stageType") or "").upper()
            if stype in _EXCLUDE_STAGE_TYPES:
                continue
            # 过滤已结束的活动关与常驻插曲/别传混合样本，非活动关同样走 stage_open 校验
            if stype == "ACTIVITY":
                if not self.current_event(s, server):
                    continue
            elif not self.stage_open(s, server):
                continue
            try:
                ap_f = float(s.get("apCost") or 0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(ap_f) or ap_f <= 0:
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
        *,
        deadline: Optional[float] = None,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """找出掉率最高的关卡。

        返回 ``(item, [{stage, rate, times, ap_cost, expected_ap}...])``，
        其中 ``expected_ap = apCost / rate`` 即"平均理智一件"。
        """
        item = self.find_item(item_query, deadline=deadline) if deadline is not None else self.find_item(item_query)
        if item is None:
            return None, []
        item_id = str(item.get("itemId"))
        stages = self.stage_map(server, deadline=deadline) if deadline is not None else self.stage_map(server)
        rows: List[Dict[str, Any]] = []
        mat = self.matrix(server, deadline=deadline) if deadline is not None else self.matrix(server)
        now_s = time.time()
        for row in mat:
            if str(row.get("itemId")) != item_id:
                continue
            if not self.matrix_row_active(row, now=now_s):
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
            # 活动关卡只留「当期活动」；非活动关校验 stage_open 拦截外服未开或已关关卡
            if stype == "ACTIVITY":
                if not self.current_event(st, server):
                    continue
            elif not self.stage_open(st, server):
                continue
            try:
                ap = float(st.get("apCost") or 0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(ap) or ap <= 0:
                continue
            per_run = self._rate(row)
            if not math.isfinite(per_run) or per_run <= 0:
                continue
            expected_ap = ap / per_run
            if not math.isfinite(expected_ap) or expected_ap <= 0:
                continue
            rows.append({
                "stage": st,
                "stage_id": sid,
                "code": code,
                "zone_id": st.get("zoneId"),
                "stage_type": stype,
                "ap_cost": st.get("apCost") or ap,
                "per_run": per_run,
                "rate": per_run,
                "times": times,
                "ap_per_unit": expected_ap,
                "expected_ap": expected_ap,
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
        # 按单件期望理智升序排序，确保 1-7 等低理智高性价比关卡不被高理智单次掉落略高关截断
        rows.sort(key=lambda r: (r["expected_ap"], -r["times"]))
        return item, rows[: max(0, int(limit))]
