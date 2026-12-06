"""一图流（yituliu）数据：材料理智价值 / 关卡信息。

一图流前端是 SPA，功能都在 ``backend.yituliu.cn`` 的接口上：

* ``GET  /stage/info``      —— 全部关卡（含 ``apCost`` 与章节名）
* ``POST /item/v7/value``   —— 材料理智价值表（性价比计算的核心）
* ``GET  /item/v5/store/pack`` —— 礼包性价比原始字段

注意：一图流**没有**关卡效率接口，关卡性价比要在本地用
``Σ(掉率 × 材料价值) / 理智消耗`` 自己算——见 :meth:`Yituliu.stage_efficiency`。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import net

BASE = "https://backend.yituliu.cn"
_LOG = logging.getLogger(__name__)


class Yituliu:
    def __init__(self, cache_dir: Optional[str] = None, ttl: float = 86400) -> None:
        self.cache_dir = cache_dir
        self.ttl = ttl
        self._lock = threading.Lock()
        self._stages: Optional[List[Dict[str, Any]]] = None
        self._stages_ts: float = 0.0
        self._values: Optional[Dict[str, Dict[str, Any]]] = None
        self._values_ts: float = 0.0
        self._values_sample: Optional[int] = None  # _values 对应的 sample_size
        self._inflight: Dict[str, threading.Event] = {}
        self._stale_hits: int = 0
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    def _single_flight_fetch(self, name: str, fetcher, refresh: bool = False) -> Any:
        """同 key 并发去重：启动同步与首查材料卡撞车时共享单次一图流请求。"""
        if not refresh:
            hit = self._read(name)
            if hit is not None:
                return hit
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
            wait_ev.wait(timeout=30.0)
            hit = self._read(name, allow_stale=True)
            if hit is not None:
                return hit
            return fetcher()
        try:
            if not refresh:
                hit = self._read(name)
                if hit is not None:
                    return hit
            return fetcher()
        finally:
            with self._lock:
                if self._inflight.get(name) is owner_ev:
                    self._inflight.pop(name, None)
            if owner_ev is not None:
                owner_ev.set()

    # ------------------------------------------------------------ 缓存
    def _path(self, name: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, f"yituliu_{name}.json")

    def _read(self, name: str, allow_stale: bool = False) -> Optional[Any]:
        path = self._path(name)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    blob = json.load(fh)
                if allow_stale or time.time() - blob.get("ts", 0) <= self.ttl:
                    data = blob.get("data")
                    # 兼容早期版本把整个响应体缓存下来的情况
                    if isinstance(data, dict) and "data" in data:
                        data = data.get("data")
                    return data
            except Exception:
                pass
        return None

    def _write(self, name: str, data: Any) -> None:
        path = self._path(name)
        if not path:
            return
        try:
            net.atomic_write_text(path, json.dumps({"ts": time.time(), "data": data}, ensure_ascii=False))
        except Exception:
            pass

    # ------------------------------------------------------------ 关卡
    def stages(self, refresh: bool = False) -> List[Dict[str, Any]]:
        now = time.time()
        if not refresh:
            with self._lock:
                if self._stages is not None and now - self._stages_ts <= self.ttl:
                    return self._stages
        def _fetch_stages() -> Any:
            try:
                payload = net.fetch_json(f"{BASE}/stage/info", timeout=25)
                if isinstance(payload, dict):
                    res = payload.get("data") or []
                else:
                    res = payload
                self._write("stages", res)
                return res
            except Exception as exc:
                stale = self._read("stages", allow_stale=True)
                if stale is None:
                    raise
                self._stale_hits += 1
                _LOG.warning("一图流关卡表拉取失败，降级使用旧缓存：%s", exc)
                return stale

        data = self._single_flight_fetch("stages", _fetch_stages, refresh=refresh)
        with self._lock:
            self._stages = data if isinstance(data, list) else []
            self._stages_ts = time.time()
            return self._stages

    def zone_names(self) -> Dict[str, str]:
        """``zoneId -> zoneName``（企鹅的关卡表里没有章节名，用一图流补）。"""
        out: Dict[str, str] = {}
        for s in self.stages():
            zid = str(s.get("zoneId") or "")
            name = s.get("zoneName") or ""
            if zid and name and zid not in out:
                out[zid] = name
        return out

    # ------------------------------------------------------------ 材料价值
    def item_values(self, sample_size: int = 300, refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """``itemName -> {itemValue, itemValueAp, rarity, itemId}``。

        内存缓存会记下对应的 ``sample_size``：拉取过 300 后，无参调用（内部方法
        都用默认值）能直接复用；只有请求了不同的取样量才重拉，避免两套数据互相覆盖。
        """
        sample_size = max(50, int(sample_size))
        now = time.time()
        if not refresh:
            with self._lock:
                if (
                    self._values is not None
                    and self._values_sample == sample_size
                    and now - self._values_ts <= self.ttl
                ):
                    return self._values
        name = f"values_{sample_size}"

        def _fetch_values() -> Any:
            try:
                payload = net.fetch_json(
                    f"{BASE}/item/v7/value", data={"sampleSize": sample_size}, timeout=25
                )
                if isinstance(payload, dict) and payload.get("code") == 200:
                    res = payload.get("data") or []
                else:
                    raise RuntimeError(f"一图流材料价值接口返回异常：{str(payload)[:200]}")
                self._write(name, res)
                return res
            except Exception as exc:
                stale = self._read(name, allow_stale=True)
                if stale is None:
                    raise
                self._stale_hits += 1
                _LOG.warning("一图流材料估值拉取失败，降级使用旧缓存：%s", exc)
                return stale

        data = self._single_flight_fetch(name, _fetch_values, refresh=refresh)
        idx: Dict[str, Dict[str, Any]] = {}
        for row in data or []:
            item_name = row.get("itemName") or ""
            if not item_name:
                continue
            idx[item_name] = {
                "itemValue": float(row.get("itemValue") or 0.0),
                "itemValueAp": float(row.get("itemValueAp") or 0.0),
                "rarity": row.get("rarity"),
                "itemId": row.get("itemId"),
            }
        with self._lock:
            self._values = idx
            self._values_ts = time.time()
            self._values_sample = sample_size
        return idx

    def item_value(self, item_name: str, sample_size: Optional[int] = None) -> Optional[Dict[str, Any]]:
        vals = self.item_values(sample_size if sample_size is not None else (self._values_sample or 300))
        if item_name in vals:
            return vals[item_name]
        if not item_name or len(item_name) < 2:
            return None
        # 兜底子串匹配（仅对 ≥2 字名称启用）：候选按名称长度升序，取最短的那个（「源岩」命中「固源岩」
        # 而非「固源岩组」），避免单字查询词或单字材料名引发错配。
        cands = [(name, v) for name, v in vals.items() if len(name) >= 2 and item_name in name]
        if cands:
            cands.sort(key=lambda pair: len(pair[0]))
            return cands[0][1]
        return None

    @staticmethod
    def _ap_val(v: Dict[str, Any]) -> float:
        # 严格使用等效理智价值 itemValueAp，缺项返回 0.0，绝不静默混用另一口径的 itemValue
        ap = float(v.get("itemValueAp") or 0.0)
        return ap if ap > 0 else 0.0

    # ------------------------------------------------------------ 关卡性价比
    def stage_efficiency(
        self,
        drops: Sequence[Tuple[str, Optional[int], float]],
        ap_cost: int,
        sample_size: Optional[int] = None,
    ) -> float:
        """``Σ(单次掉率 × 材料理智价值) / 理智``（龙门币未计入）。

        :param drops: ``[(材料名, 企鹅 itemId, 单次掉率)]``；itemId 为预留字段，
            当前按材料名查估值（名称来自企鹅物品表，可靠）。
        """
        vals = self.item_values(sample_size if sample_size is not None else (self._values_sample or 300))
        total = 0.0
        for name, _iid, rate in drops:
            v = vals.get(name)
            if not v or rate <= 0:
                continue
            total += self._ap_val(v) * rate
        if ap_cost <= 0:
            return 0.0
        return total / ap_cost

    def efficiency_rank(
        self,
        stage_drops: Sequence[Tuple[str, int, Sequence[Tuple[str, float]]]],
        limit: int = 10,
        sample_size: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """批量算关卡性价比（统一按等效理智价值 ``itemValueAp`` 计算）。

        :param stage_drops: ``[(stageId, apCost, [(材料名, 掉率)])]``
        """
        vals = self.item_values(sample_size if sample_size is not None else (self._values_sample or 300))
        out: List[Dict[str, Any]] = []
        for stage_id, ap, drops in stage_drops:
            total = 0.0
            for name, rate in drops:
                v = vals.get(name)
                if not v:
                    continue
                total += self._ap_val(v) * rate
            if ap <= 0 or total <= 0:
                continue
            out.append({
                "stage_id": stage_id,
                "ap_cost": ap,
                "value": total,
                "efficiency": total / ap,
            })
        out.sort(key=lambda r: -r["efficiency"])
        return out[:limit]
