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
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import net

BASE = "https://backend.yituliu.cn"
_LOG = logging.getLogger(__name__)
_STALE_RETRY_BACKOFF = 300.0
_FAIL_COOLDOWN = 20.0


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val if val is not None and val != "" else default)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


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
        self._inflight: Dict[str, Any] = {}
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
    def _valid_rows(data: Any, *, require_key: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
        if not isinstance(data, list) or not data:
            return None
        rows = [row for row in data if isinstance(row, dict)]
        if not rows:
            return None
        if require_key and not any(row.get(require_key) for row in rows):
            return None
        return rows

    def _single_flight_fetch(
        self,
        name: str,
        fetcher,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        require_key: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], bool, float]:
        """同 key 并发去重：传递 (val, stale, ts, err)，避免失败惊群并支持 cache_dir=None 内存复用。"""
        if not refresh:
            raw_hit, hit_ts = self._read_with_ts(name)
            hit = self._valid_rows(raw_hit, require_key=require_key)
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
            wait_s = 30.0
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
            hit = self._valid_rows(raw_hit, require_key=require_key)
            if hit is not None and hit_ts is not None:
                return hit, False, hit_ts
            raw_stale, stale_ts = self._read_with_ts(name, allow_stale=True)
            stale = self._valid_rows(raw_stale, require_key=require_key)
            if stale is not None:
                self._mark_stale()
                return stale, True, float(stale_ts or self._stale_mem_ts())
            if deadline is not None and time.monotonic() >= deadline - 0.5:
                raise TimeoutError(f"一图流 {name} 等待单飞超时")
            return fetcher()
        try:
            if not refresh:
                raw_hit, hit_ts = self._read_with_ts(name)
                hit = self._valid_rows(raw_hit, require_key=require_key)
                if hit is not None and hit_ts is not None:
                    owner_slot["val"] = hit
                    owner_slot["stale"] = False
                    owner_slot["ts"] = hit_ts
                    return hit, False, hit_ts
            rows, used_stale, ts = fetcher()
            with self._lock:
                self._fail_cache.pop(name, None)
            owner_slot["val"] = rows
            owner_slot["stale"] = used_stale
            owner_slot["ts"] = ts
            return rows, used_stale, ts
        except Exception as exc:
            with self._lock:
                self._fail_cache[name] = (time.monotonic(), exc)
            if owner_slot is not None:
                owner_slot["err"] = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(name) is owner_slot:
                    self._inflight.pop(name, None)
            if owner_slot is not None:
                owner_slot["ev"].set()

    # ------------------------------------------------------------ 缓存
    def _path(self, name: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, f"yituliu_{name}.json")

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
                    data = blob.get("data")
                    # 兼容早期版本把整个响应体缓存下来的情况
                    if isinstance(data, dict) and "data" in data:
                        data = data.get("data")
                    return data, ts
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
            _LOG.warning("一图流缓存写入失败（%s）：%s", name, exc)
        return ts

    # ------------------------------------------------------------ 关卡
    def stages(
        self,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> List[Dict[str, Any]]:
        now = time.time()
        if not refresh:
            with self._lock:
                if self._stages is not None and self._stages_ts <= now + 300.0 and now - self._stages_ts <= self.ttl:
                    return self._stages

        def _fetch_stages() -> Tuple[List[Dict[str, Any]], bool, float]:
            eff_deadline = deadline if deadline is not None else (time.monotonic() + 30.0)
            try:
                if deadline is not None and time.monotonic() >= deadline - 0.1:
                    raise TimeoutError("一图流关卡表已超过请求预算")
                payload = net.fetch_json(
                    f"{BASE}/stage/info",
                    timeout=25,
                    retries=retries,
                    deadline=eff_deadline,
                )
                if isinstance(payload, dict):
                    code = payload.get("code")
                    if code is not None and code != 200:
                        raise RuntimeError(f"一图流关卡接口返回异常 code={code}")
                    res = payload.get("data")
                else:
                    res = payload
                rows = self._valid_rows(res)
                if rows is None:
                    raise RuntimeError("一图流关卡接口返回空或非列表结构")
                ts = self._write("stages", rows)
                return rows, False, ts
            except Exception as exc:
                stale = self._valid_rows(self._read("stages", allow_stale=True))
                if stale is None:
                    raise
                self._mark_stale()
                _LOG.warning("一图流关卡表拉取失败，降级使用旧缓存：%s", exc)
                return stale, True, self._stale_mem_ts()

        rows, used_stale, ts = self._single_flight_fetch(
            "stages", _fetch_stages, refresh=refresh, deadline=deadline
        )
        with self._lock:
            self._stages = rows
            self._stages_ts = self._stale_mem_ts() if used_stale else ts
            return self._stages

    def zone_names(self, *, deadline: Optional[float] = None) -> Dict[str, str]:
        """``zoneId -> zoneName``（企鹅的关卡表里没有章节名，用一图流补）。"""
        out: Dict[str, str] = {}
        stage_rows = self.stages(deadline=deadline) if deadline is not None else self.stages()
        for s in stage_rows:
            if not isinstance(s, dict):
                continue
            zid = str(s.get("zoneId") or "")
            name = s.get("zoneName") or ""
            if zid and name and zid not in out:
                out[zid] = name
        return out

    # ------------------------------------------------------------ 材料价值
    def item_values(
        self,
        sample_size: int = 300,
        refresh: bool = False,
        *,
        deadline: Optional[float] = None,
        retries: int = 2,
    ) -> Dict[str, Dict[str, Any]]:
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
                    and self._values_ts <= now + 300.0
                    and now - self._values_ts <= self.ttl
                ):
                    return self._values
        name = f"values_{sample_size}"

        def _fetch_values() -> Tuple[List[Dict[str, Any]], bool, float]:
            eff_deadline = deadline if deadline is not None else (time.monotonic() + 30.0)
            try:
                if deadline is not None and time.monotonic() >= deadline - 0.1:
                    raise TimeoutError("一图流材料价值表已超过请求预算")
                payload = net.fetch_json(
                    f"{BASE}/item/v7/value",
                    data={"sampleSize": sample_size},
                    timeout=25,
                    retries=retries,
                    deadline=eff_deadline,
                )
                if isinstance(payload, dict) and payload.get("code") == 200:
                    res = payload.get("data")
                else:
                    raise RuntimeError(f"一图流材料价值接口返回异常：{str(payload)[:200]}")
                rows = self._valid_rows(res, require_key="itemName")
                if rows is None:
                    raise RuntimeError("一图流材料价值接口返回空或异常结构")
                ts = self._write(name, rows)
                return rows, False, ts
            except Exception as exc:
                stale = self._valid_rows(self._read(name, allow_stale=True), require_key="itemName")
                if stale is None:
                    raise
                self._mark_stale()
                _LOG.warning("一图流材料估值拉取失败，降级使用旧缓存：%s", exc)
                return stale, True, self._stale_mem_ts()

        data, used_stale, ts = self._single_flight_fetch(
            name, _fetch_values, refresh=refresh, deadline=deadline, require_key="itemName"
        )
        idx: Dict[str, Dict[str, Any]] = {}
        for row in data or []:
            if not isinstance(row, dict):
                continue
            item_name = str(row.get("itemName") or "").strip()
            if not item_name:
                continue
            idx[item_name] = {
                "itemValue": _safe_float(row.get("itemValue"), 0.0),
                "itemValueAp": _safe_float(row.get("itemValueAp"), 0.0),
                "rarity": row.get("rarity"),
                "itemId": row.get("itemId"),
            }
        with self._lock:
            self._values = idx
            self._values_ts = self._stale_mem_ts() if used_stale else ts
            self._values_sample = sample_size
        return idx

    def prune_cache(
        self,
        *,
        keep_sample_size: Optional[int] = None,
        max_age_days: int = 14,
    ) -> Dict[str, int]:
        """清理切换 sample_size 后残留的陈旧 yituliu_values_*.json 与过期临时文件。"""
        if not self.cache_dir or not os.path.isdir(self.cache_dir):
            return {"removed_files": 0, "freed_bytes": 0}
        now = time.time()
        cutoff = now - max(1, int(max_age_days)) * 86400.0
        keep_name = f"yituliu_values_{max(50, int(keep_sample_size))}.json" if keep_sample_size else ""
        removed = 0
        freed = 0
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return {"removed_files": 0, "freed_bytes": 0}
        for fname in names:
            if not fname.startswith("yituliu_"):
                continue
            fpath = os.path.join(self.cache_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            is_tmp = ".tmp." in fname and (now - st.st_mtime) > 3600.0
            is_stale_sample = (
                fname.startswith("yituliu_values_")
                and fname.endswith(".json")
                and fname != keep_name
                and st.st_mtime < cutoff
            )
            if is_tmp or is_stale_sample:
                try:
                    os.unlink(fpath)
                    removed += 1
                    freed += st.st_size
                except OSError:
                    pass
        return {"removed_files": removed, "freed_bytes": freed}

    def item_value(self, item_name: str, sample_size: Optional[int] = None) -> Optional[Dict[str, Any]]:
        vals = self.item_values(sample_size if sample_size is not None else (self._values_sample or 300))
        if item_name in vals:
            return vals[item_name]
        if not item_name or len(item_name) < 2:
            return None
        # 分级匹配：前缀优先 -> 子串兜底，若同长度存在多个歧义候选则返回 None 避免错配
        for matcher in (
            lambda n: len(n) >= 2 and n.startswith(item_name),
            lambda n: len(n) >= 2 and item_name in n,
        ):
            cands = [(name, v) for name, v in vals.items() if matcher(name)]
            if cands:
                cands.sort(key=lambda pair: len(pair[0]))
                if len(cands) >= 2 and len(cands[0][0]) == len(cands[1][0]):
                    return None
                return cands[0][1]
        return None

    @staticmethod
    def _ap_val(v: Dict[str, Any]) -> float:
        # 严格使用等效理智价值 itemValueAp，缺项或非有限值（NaN/Inf）返回 0.0，绝不静默混用 itemValue
        ap = _safe_float(v.get("itemValueAp"), 0.0)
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
            r = _safe_float(rate, 0.0)
            if not v or r <= 0:
                continue
            total += self._ap_val(v) * r
        ap_f = _safe_float(ap_cost, 0.0)
        if ap_f <= 0 or not math.isfinite(total):
            return 0.0
        eff = total / ap_f
        return eff if math.isfinite(eff) else 0.0

    def efficiency_rank(
        self,
        stage_drops: Sequence[Tuple[str, int, Sequence[Tuple[str, float]]]],
        limit: int = 10,
        sample_size: Optional[int] = None,
        *,
        deadline: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """批量算关卡性价比（统一按等效理智价值 ``itemValueAp`` 计算）。

        :param stage_drops: ``[(stageId, apCost, [(材料名, 掉率)])]``
        """
        ss = sample_size if sample_size is not None else (self._values_sample or 300)
        vals = self.item_values(ss, deadline=deadline) if deadline is not None else self.item_values(ss)
        out: List[Dict[str, Any]] = []
        for stage_id, ap, drops in stage_drops:
            ap_f = _safe_float(ap, 0.0)
            if ap_f <= 0:
                continue
            total = 0.0
            for name, rate in drops:
                v = vals.get(name)
                r = _safe_float(rate, 0.0)
                if not v or r <= 0:
                    continue
                total += self._ap_val(v) * r
            if not math.isfinite(total) or total <= 0:
                continue
            eff = total / ap_f
            if not math.isfinite(eff) or eff <= 0:
                continue
            out.append({
                "stage_id": stage_id,
                "ap_cost": ap,
                "value": total,
                "efficiency": eff,
            })
        out.sort(key=lambda r: -r["efficiency"])
        return out[: max(0, int(limit))]
