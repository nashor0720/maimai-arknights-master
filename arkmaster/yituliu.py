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
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import net

BASE = "https://backend.yituliu.cn"


class Yituliu:
    def __init__(self, cache_dir: Optional[str] = None, ttl: float = 86400) -> None:
        self.cache_dir = cache_dir
        self.ttl = ttl
        self._stages: Optional[List[Dict[str, Any]]] = None
        self._values: Optional[Dict[str, Dict[str, Any]]] = None
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    # ------------------------------------------------------------ 缓存
    def _path(self, name: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, f"yituliu_{name}.json")

    def _read(self, name: str) -> Optional[Any]:
        path = self._path(name)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    blob = json.load(fh)
                if time.time() - blob.get("ts", 0) <= self.ttl:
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
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"ts": time.time(), "data": data}, fh, ensure_ascii=False)
        except Exception:
            pass

    # ------------------------------------------------------------ 关卡
    def stages(self, refresh: bool = False) -> List[Dict[str, Any]]:
        if self._stages is not None and not refresh:
            return self._stages
        data = None if refresh else self._read("stages")
        if data is None:
            payload = net.fetch_json(f"{BASE}/stage/info", timeout=60)
            if isinstance(payload, dict):
                data = payload.get("data") or []
            else:
                data = payload
            self._write("stages", data)
        self._stages = data if isinstance(data, list) else []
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
        """``itemName -> {itemValue, itemValueAp, rarity, itemId}``。"""
        if self._values is not None and not refresh:
            return self._values
        name = f"values_{sample_size}"
        data = None if refresh else self._read(name)
        if data is None:
            payload = net.fetch_json(
                f"{BASE}/item/v7/value", data={"sampleSize": max(50, int(sample_size))}, timeout=60
            )
            if isinstance(payload, dict) and payload.get("code") == 200:
                data = payload.get("data") or []
            else:
                raise RuntimeError(f"一图流材料价值接口返回异常：{str(payload)[:200]}")
            self._write(name, data)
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
        self._values = idx
        return idx

    def item_value(self, item_name: str) -> Optional[Dict[str, Any]]:
        vals = self.item_values()
        if item_name in vals:
            return vals[item_name]
        for name, v in vals.items():
            if item_name and item_name in name:
                return v
        return None

    # ------------------------------------------------------------ 关卡性价比
    def stage_efficiency(
        self,
        drops: Sequence[Tuple[str, Optional[int], float]],
        ap_cost: int,
    ) -> float:
        """``Σ(单个掉率 × 材料价值) + 龙门币价值 / 理智``。

        :param drops: ``[(材料名, 企鹅 itemId, 单次掉率)]``
        """
        vals = self.item_values()
        total = 0.0
        for name, _iid, rate in drops:
            v = vals.get(name)
            if not v or rate <= 0:
                continue
            total += v["itemValue"] * rate
        if ap_cost <= 0:
            return 0.0
        return total / ap_cost

    def efficiency_rank(
        self,
        stage_drops: Sequence[Tuple[str, int, Sequence[Tuple[str, float]]]],
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """批量算关卡性价比。

        :param stage_drops: ``[(stageId, apCost, [(材料名, 掉率)])]``
        """
        vals = self.item_values()
        out: List[Dict[str, Any]] = []
        for stage_id, ap, drops in stage_drops:
            total = 0.0
            for name, rate in drops:
                v = vals.get(name)
                if not v:
                    continue
                total += v["itemValue"] * rate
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
