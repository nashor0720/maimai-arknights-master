"""PRTS 明日方舟 Wiki 数据访问层。

三件套：

* ``action=query&list=search``        —— 关键词模糊搜索
* ``action=query&redirects=1``        —— 解析社区维护的绰号重定向（如 小羊 → 艾雅法拉）
* ``action=parse&prop=wikitext``      —— 取结构化 wikitext（干员数值的唯一数据源）
* ``action=cargoquery``               —— 结构化表格查询（干员索引、材料索引）

所有网络结果都落磁盘缓存，插件重启后可直接离线出图。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import net
from .model import Enemy, Operator, parse_enemy, parse_operator

API = "https://prts.wiki/api.php"
_LOG = logging.getLogger(__name__)

# 不是干员页面的常见命名空间/特殊页，解析时直接跳过
_SKIP_TITLE_RE = re.compile(r"^(分类|模板|文件|帮助|Widget|模块|MediaWiki|特殊)[:：]")
_ENEMY_ROLE_SUFFIX_RE = re.compile(r"[（(](?:敌方|敌人)[)）]$")
_ENEMY_VARIANT_RE = re.compile(r"(?:S$|[（(](?:第二形态|虚像|我方)[)）])")
_ENEMY_ADJ_PREFIX_RE = re.compile(r"^(?:最后的|不死的|伤心的|愤怒的|腐败的|失控的|觉醒的|堕落的|狂暴的|永恒的|被遗忘的)")

# 玩家常用的首领/精英怪简称与外号映射
ENEMY_NICKNAMES: Dict[str, str] = {
    "蒸汽骑士": "“最后的蒸汽骑士”",
    "黑蛇": "“不死的黑蛇”",
    "科西切": "“不死的黑蛇”",
    "大锁": "伤心的大锁",
    "白兔": "霜星，“冬痕”",
    "冬痕": "霜星，“冬痕”",
    "利刃": "“皇帝的利刃”",
    "皇帝的利刃": "“皇帝的利刃”",
    "内卫": "“皇帝的利刃”",
    "国度哥": "“皇帝的利刃”",
    "血骑士": "血骑士狄开俄波利斯",
    "狄开俄波利斯": "血骑士狄开俄波利斯",
    "烛骑士": "烛骑士薇薇安娜",
    "奎隆": "奎隆，摩诃萨埵权化",
    "摩诃萨埵": "奎隆，摩诃萨埵权化",
    "剧作家": "“剧作家”",
    "克雷松": "克雷松，时光之沙",
    "伊莎玛拉": "伊莎玛拉，腐化之心",
    "大爹": "爱国者",
    "红刀哥": "复仇者",
    "黄刀哥": "仇恨者",
    "杰斯顿": "杰斯顿·威廉姆斯",
    "威廉姆斯": "杰斯顿·威廉姆斯",
    "安多恩": "“殉道者”，安多恩",
    "殉道者": "“殉道者”，安多恩",
    "变形者": "“变形者集群”",
    "阿米娅boss": "“阿米娅”，炉芯终曲",
    "炉芯终曲": "“阿米娅”，炉芯终曲",
}


class PrtsError(RuntimeError):
    pass


class _MissingTitleError(PrtsError):
    pass


class Prts:
    """PRTS 访问器。

    :param cache_dir: 磁盘缓存目录，``None`` 表示只做内存缓存
    :param ttl: 缓存有效期（秒），默认 7 天
    """

    def __init__(self, cache_dir: Optional[str] = None, ttl: float = 7 * 86400) -> None:
        self.cache_dir = cache_dir
        self.ttl = ttl
        self._mem: "OrderedDict[str, Any]" = OrderedDict()
        self._mem_ts: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._chars: Optional[List[Dict[str, Any]]] = None
        self._chars_ts: float = 0.0
        self._enemies: Optional[List[str]] = None
        self._enemies_ts: float = 0.0
        self._stale_hits: int = 0
        self._tls = threading.local()
        self._inflight: Dict[str, Dict[str, Any]] = {}
        self._missing_ts: Dict[str, float] = {}
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    _SF_WAIT_TIMEOUT: float = 45.0
    _MISSING_TTL: float = 300.0
    _MAX_MEM_ITEMS: int = 256

    def _mark_stale(self) -> None:
        with self._lock:
            self._stale_hits += 1
        self._tls.stale_hits = int(getattr(self._tls, "stale_hits", 0)) + 1

    def thread_stale_hits(self) -> int:
        return int(getattr(self._tls, "stale_hits", 0))

    def _stale_mem_ts(self) -> float:
        return time.time() - max(0.0, float(self.ttl) - 300.0)

    def _is_missing_cached(self, title: str) -> bool:
        now = time.time()
        with self._lock:
            ts = self._missing_ts.get(title)
            if ts is None:
                return False
            if now - ts <= self._MISSING_TTL:
                return True
            self._missing_ts.pop(title, None)
            return False

    def _mark_missing(self, title: str) -> None:
        if not title:
            return
        now = time.time()
        with self._lock:
            if len(self._missing_ts) >= 512:
                # 清理过期项并限制容量，防恶意探测撑大内存
                self._missing_ts = {k: v for k, v in self._missing_ts.items() if now - v <= self._MISSING_TTL}
                if len(self._missing_ts) >= 512:
                    self._missing_ts.clear()
            self._missing_ts[title] = now

    def _clear_missing(self, title: str) -> None:
        if not title:
            return
        with self._lock:
            self._missing_ts.pop(title, None)

    def _single_flight(self, key: str, loader: Callable[[], Any]) -> Any:
        """同 key 并发去重：每次请求独享独立结果/异常容器，失败直接透传防惊群，超时仅单个等待者原子接管。"""
        for _attempt in range(2):
            wait_slot: Optional[Dict[str, Any]] = None
            owner_slot: Optional[Dict[str, Any]] = None
            with self._lock:
                existing = self._inflight.get(key)
                if existing is not None:
                    wait_slot = existing
                else:
                    owner_slot = {"ev": threading.Event(), "ok": False, "res": None, "err": None}
                    self._inflight[key] = owner_slot
            if wait_slot is not None:
                signaled = wait_slot["ev"].wait(timeout=self._SF_WAIT_TIMEOUT)
                if signaled:
                    if wait_slot["ok"]:
                        return wait_slot["res"]
                    if wait_slot["err"] is not None:
                        raise wait_slot["err"]
                with self._lock:
                    if self._inflight.get(key) is wait_slot:
                        owner_slot = {"ev": threading.Event(), "ok": False, "res": None, "err": None}
                        self._inflight[key] = owner_slot
                    else:
                        continue
            try:
                res = loader()
                if owner_slot is None:
                    raise RuntimeError("single-flight owner_slot 未初始化")
                owner_slot["res"] = res
                owner_slot["ok"] = True
                return res
            except BaseException as exc:
                if owner_slot is not None:
                    owner_slot["err"] = exc
                raise
            finally:
                with self._lock:
                    if self._inflight.get(key) is owner_slot:
                        self._inflight.pop(key, None)
                if owner_slot is not None:
                    owner_slot["ev"].set()
        return loader()

    def _wikitext_uses_default(self) -> bool:
        """判断实例或子类是否未覆写 ``wikitext``（保障单测 monkeypatch 兼容）。"""
        return type(self).wikitext is Prts.wikitext and "wikitext" not in self.__dict__

    @staticmethod
    def _parse_iso_ts(raw: str) -> Optional[int]:
        if not raw:
            return None
        try:
            dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None

    def clear_memory(self) -> None:
        """清空进程内 PRTS 缓存（用于配置重建或插件卸载时回收内存）。"""
        with self._lock:
            self._mem.clear()
            self._mem_ts.clear()
            self._chars = None
            self._chars_ts = 0.0
            self._enemies = None
            self._enemies_ts = 0.0
            self._missing_ts.clear()

    # ------------------------------------------------------------ 底层
    def _cache_path(self, key: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        h = hashlib.sha1(key.encode("utf-8"), usedforsecurity=False).hexdigest()
        return os.path.join(self.cache_dir, "prts", h[:2], h + ".json")

    def _effective_ttl(self, max_age: Optional[float] = None) -> float:
        if max_age is None:
            return self.ttl
        return min(self.ttl, max(0.0, float(max_age)))

    @staticmethod
    def _is_error_payload(data: Any) -> bool:
        return isinstance(data, dict) and "error" in data

    def _mem_put(self, key: str, data: Any, ts: float) -> None:
        self._mem[key] = data
        self._mem.move_to_end(key)
        self._mem_ts[key] = ts
        while len(self._mem) > self._MAX_MEM_ITEMS:
            old_k, _ = self._mem.popitem(last=False)
            self._mem_ts.pop(old_k, None)

    def _cache_read_with_ts(
        self,
        key: str,
        allow_stale: bool = False,
        max_age: Optional[float] = None,
    ) -> Tuple[Any, Optional[float]]:
        """读缓存并返回 ``(data, ts)``，带未来时钟偏移与 NaN 守卫。"""
        eff_ttl = self._effective_ttl(max_age)
        now = time.time()
        with self._lock:
            ts = self._mem_ts.get(key)
            if ts is not None and math.isfinite(ts) and (allow_stale or (ts <= now + 300.0 and now - ts <= eff_ttl)):
                cached = self._mem.get(key)
                if cached is not None and not self._is_error_payload(cached):
                    self._mem.move_to_end(key)
                    return cached, ts
        path = self._cache_path(key)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    blob = json.load(fh)
                if not isinstance(blob, dict):
                    return None, None
                raw_ts = blob.get("ts")
                if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                    return None, None
                blob_ts = float(raw_ts)
                if not math.isfinite(blob_ts):
                    return None, None
                data = blob.get("data")
                if self._is_error_payload(data):
                    return None, None
                if allow_stale or (blob_ts <= now + 300.0 and now - blob_ts <= eff_ttl):
                    try:
                        st = os.stat(path)
                        if now - st.st_mtime >= 86400.0:
                            os.utime(path, None)
                    except OSError:
                        pass
                    with self._lock:
                        self._mem_put(key, data, blob_ts)
                    return data, blob_ts
            except Exception:
                pass
        return None, None

    def _cache_read(
        self,
        key: str,
        allow_stale: bool = False,
        max_age: Optional[float] = None,
    ) -> Any:
        data, _ts = self._cache_read_with_ts(key, allow_stale=allow_stale, max_age=max_age)
        return data

    def prune_cache(self, max_age_days: int = 30, max_mb: int = 100) -> Dict[str, int]:
        """清理长期未命中或历史残留错误响应的 PRTS 磁盘缓存，并按容量上限做 LRU 兜底。"""
        if not self.cache_dir:
            return {"removed_files": 0, "freed_bytes": 0}
        prts_root = os.path.join(self.cache_dir, "prts")
        if not os.path.isdir(prts_root):
            return {"removed_files": 0, "freed_bytes": 0}
        now = time.time()
        cutoff = now - max(max(1, int(max_age_days)) * 86400.0, float(self.ttl or 0) * 2.0)
        tmp_cutoff = now - 3600.0
        max_bytes = max(16, int(max_mb)) * 1024 * 1024
        removed = 0
        freed = 0
        survivors: List[Tuple[float, int, str]] = []
        for root_dir, _dirs, files in os.walk(prts_root):
            for fname in files:
                fpath = os.path.join(root_dir, fname)
                try:
                    st = os.stat(fpath)
                except OSError:
                    continue
                if ".tmp." in fname:
                    if st.st_mtime < tmp_cutoff:
                        try:
                            os.remove(fpath)
                            removed += 1
                            freed += st.st_size
                        except OSError:
                            pass
                    continue
                if not fname.endswith(".json"):
                    continue
                is_corrupt_err = False
                if st.st_size <= 65536:
                    try:
                        with open(fpath, "r", encoding="utf-8") as fh:
                            blob = json.load(fh)
                        if not isinstance(blob, dict) or self._is_error_payload(blob.get("data")):
                            is_corrupt_err = True
                    except (json.JSONDecodeError, ValueError):
                        is_corrupt_err = True
                    except OSError:
                        pass
                if is_corrupt_err or st.st_mtime < cutoff:
                    try:
                        os.remove(fpath)
                        removed += 1
                        freed += st.st_size
                        continue
                    except OSError:
                        pass
                survivors.append((st.st_mtime, st.st_size, fpath))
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

    def _cache_write(self, key: str, data: Any) -> None:
        now = time.time()
        with self._lock:
            self._mem_put(key, data, now)
        path = self._cache_path(key)
        if not path:
            return
        try:
            net.atomic_write_text(path, json.dumps({"ts": now, "data": data}, ensure_ascii=False))
        except Exception as exc:
            _LOG.warning("PRTS 缓存写入失败（key=%s）：%s", key[:60], exc)

    def api(
        self,
        params: Dict[str, Any],
        cache_key: Optional[str] = None,
        refresh: bool = False,
        max_age: Optional[float] = None,
    ) -> Dict[str, Any]:
        params = dict(params)
        params.setdefault("format", "json")
        key = cache_key or (API + "?" + json.dumps(params, sort_keys=True, ensure_ascii=False))
        if not refresh:
            hit = self._cache_read(key, max_age=max_age)
            if hit is not None:
                return hit
        try:
            data = net.fetch_json(API, params=params)
            if self._is_error_payload(data):
                err = data.get("error")
                code = err.get("code") if isinstance(err, dict) else ""
                info = err.get("info") if isinstance(err, dict) else str(err)
                raise PrtsError(f"PRTS API 错误（{code or 'error'}）：{info or 'unknown'}")
        except Exception as exc:
            stale = self._cache_read(key, allow_stale=True)
            if stale is not None:
                self._mark_stale()
                _LOG.warning("PRTS API 请求失败（key=%s），降级使用旧缓存：%s", key[:60], exc)
                return stale
            if isinstance(exc, PrtsError):
                raise
            raise PrtsError(f"PRTS 请求失败：{exc}") from exc
        action = str(params.get("action") or "").lower()
        q_obj = data.get("query") if isinstance(data.get("query"), dict) else {}
        is_empty_search = action == "query" and str(params.get("list") or "").lower() == "search" and not (q_obj.get("search") or [])
        is_all_missing = False
        if action == "query" and params.get("titles") and not params.get("prop"):
            pages_obj = q_obj.get("pages")
            p_vals = list(pages_obj.values()) if isinstance(pages_obj, dict) else (pages_obj if isinstance(pages_obj, list) else [])
            if p_vals and all(isinstance(r, dict) and (r.get("missing") is not None or r.get("invalid") is not None) for r in p_vals):
                is_all_missing = True
        empty_query = (
            (action == "ask" and not (q_obj.get("results")))
            or (action == "cargoquery" and not (data.get("cargoquery") or []))
            or is_empty_search
            or is_all_missing
        )
        if not empty_query:
            self._cache_write(key, data)
        return data

    # ------------------------------------------------------------ 搜索
    def search(self, query: str, limit: int = 10) -> List[str]:
        q = (query or "").strip()
        if not q:
            return []
        neg_key = f"search:{q}"
        if self._is_missing_cached(neg_key):
            return []
        data = self.api({
            "action": "query",
            "list": "search",
            "srsearch": q,
            "srlimit": limit,
            "srnamespace": 0,
        })
        hits = [h.get("title", "") for h in (data.get("query", {}) or {}).get("search", []) or []]
        if not hits:
            self._mark_missing(neg_key)
        return hits

    def resolve(self, query: str) -> Optional[str]:
        """把用户输入解析成 PRTS 页面标题（先重定向，再搜索）；拦截含管道符 `|` 的多标题注入。"""
        query = (query or "").strip()
        if not query or "|" in query:
            return None
        if not self._is_missing_cached(f"resolve:{query}"):
            data = self.api({
                "action": "query",
                "titles": query,
                "redirects": 1,
                "converttitles": 1,
            })
            q = data.get("query") or {}
            pages = q.get("pages") or {}
            for _pid, page in pages.items():
                title = page.get("title") or ""
                if title and page.get("missing") is None and page.get("invalid") is None and not _SKIP_TITLE_RE.match(title):
                    return title
            self._mark_missing(f"resolve:{query}")
        for title in self.search(query, limit=1):
            if not _SKIP_TITLE_RE.match(title):
                return title
        return None

    # ------------------------------------------------------------ wikitext
    def wikitext(
        self,
        page: str,
        refresh: bool = False,
        max_age: Optional[float] = None,
    ) -> str:
        key = f"wikitext:{page}"
        if not refresh:
            hit = self._cache_read(key, max_age=max_age)
            if isinstance(hit, str) and hit:
                return hit
            if self._is_missing_cached(page):
                raise PrtsError(f"PRTS 页面不存在：{page}")
        params = {
            "action": "parse",
            "page": page,
            "prop": "wikitext",
            "formatversion": 2,
            "format": "json",
        }
        try:
            data = net.fetch_json(API, params=params)
            if self._is_error_payload(data):
                err = data.get("error")
                code = str(err.get("code") or "") if isinstance(err, dict) else ""
                info = str(err.get("info") or "") if isinstance(err, dict) else str(err)
                if code == "missingtitle":
                    self._mark_missing(page)
                    return_missing = info or page
                    raise _MissingTitleError(return_missing)
                raise PrtsError(f"PRTS 页面解析失败（{code or 'error'}）：{info or 'unknown'}")
        except _MissingTitleError as exc:
            raise PrtsError(f"PRTS 页面不存在：{exc}") from None
        except Exception as exc:
            stale = self._cache_read(key, allow_stale=True)
            if isinstance(stale, str) and stale:
                self._mark_stale()
                _LOG.warning("PRTS 页面 %s 拉取失败，降级使用旧缓存：%s", page, exc)
                return stale
            if isinstance(exc, PrtsError):
                raise
            raise PrtsError(f"PRTS 请求失败：{exc}") from exc
        text = (data.get("parse") or {}).get("wikitext") or ""
        if not text:
            raise PrtsError(f"PRTS 页面没有 wikitext：{page}")
        self._clear_missing(page)
        self._cache_write(key, text)
        return text

    def wikitext_resolved(
        self,
        page: str,
        refresh: bool = False,
        max_age: Optional[float] = None,
    ) -> Tuple[str, str]:
        """单次请求解析重定向并返回 ``(规范页面标题, wikitext)``（外号查询 2 RTT → 1 RTT）。"""
        q = (page or "").strip()
        if not q:
            raise PrtsError("页面标题为空")
        if "|" in q:
            raise PrtsError(f"无效页面标题：{q}")
        alias_key = f"wikitext_alias:{q}"
        if not refresh:
            canon_hit = self._cache_read(alias_key, max_age=max_age)
            if isinstance(canon_hit, str) and canon_hit:
                wt_hit = self._cache_read(f"wikitext:{canon_hit}", max_age=max_age)
                if isinstance(wt_hit, str) and wt_hit:
                    return canon_hit, wt_hit
            direct_hit = self._cache_read(f"wikitext:{q}", max_age=max_age)
            if isinstance(direct_hit, str) and direct_hit:
                return q, direct_hit
            if self._is_missing_cached(q):
                raise PrtsError(f"PRTS 页面不存在：{q}")

        params = {
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "redirects": 1,
            "converttitles": 1,
            "formatversion": 2,
            "format": "json",
            "titles": q,
        }
        try:
            data = net.fetch_json(API, params=params)
            if self._is_error_payload(data):
                err = data.get("error")
                code = str(err.get("code") or "") if isinstance(err, dict) else ""
                info = str(err.get("info") or "") if isinstance(err, dict) else str(err)
                raise PrtsError(f"PRTS 页面查询失败（{code or 'error'}）：{info or 'unknown'}")
        except Exception as exc:
            canon_stale = self._cache_read(alias_key, allow_stale=True)
            if isinstance(canon_stale, str) and canon_stale:
                wt_stale = self._cache_read(f"wikitext:{canon_stale}", allow_stale=True)
                if isinstance(wt_stale, str) and wt_stale:
                    self._mark_stale()
                    return canon_stale, wt_stale
            wt_stale = self._cache_read(f"wikitext:{q}", allow_stale=True)
            if isinstance(wt_stale, str) and wt_stale:
                self._mark_stale()
                return q, wt_stale
            if isinstance(exc, PrtsError):
                raise
            raise PrtsError(f"PRTS 请求失败：{exc}") from exc

        pages = (data.get("query") or {}).get("pages") or []
        if not pages:
            self._mark_missing(q)
            raise PrtsError(f"PRTS 页面不存在：{q}")
        row = pages[0]
        if row.get("missing") or row.get("invalid"):
            self._mark_missing(q)
            raise PrtsError(f"PRTS 页面不存在：{q}")
        title = str(row.get("title") or q).strip()
        if not title or _SKIP_TITLE_RE.match(title):
            raise PrtsError(f"PRTS 非目标页面：{title or q}")
        revs = row.get("revisions") or []
        content = ""
        if revs:
            slots = revs[0].get("slots") or {}
            content = str((slots.get("main") or {}).get("content") or revs[0].get("content") or "")
        if not content:
            raise PrtsError(f"PRTS 页面没有 wikitext：{title}")
        self._clear_missing(q)
        self._clear_missing(title)
        self._cache_write(f"wikitext:{title}", content)
        if title != q:
            self._cache_write(alias_key, title)
        return title, content

    def wikitexts(
        self,
        pages: Sequence[str],
        refresh: bool = False,
        max_age: Optional[float] = None,
        redirects: bool = False,
        chunk_size: int = 25,
    ) -> Tuple[Dict[str, str], Dict[str, int], List[str]]:
        """批量拉取多个页面的原始 wikitext 与最新修订时间戳（单次 HTTP 最多 25 页，绕开 parse 开销）。

        返回 ``(按原请求标题索引的 wikitext, 按原请求标题索引的修订时间戳, 瞬态失败页列表)``。
        """
        unique = [str(p).strip() for p in dict.fromkeys(pages) if str(p or "").strip()]
        texts: Dict[str, str] = {}
        revs_out: Dict[str, int] = {}
        transient_fails: List[str] = []
        todo: List[str] = []

        for title in unique:
            if not refresh:
                canon_hit = self._cache_read(f"wikitext_alias:{title}", max_age=max_age)
                if isinstance(canon_hit, str) and canon_hit:
                    wt_alias = self._cache_read(f"wikitext:{canon_hit}", max_age=max_age)
                    if isinstance(wt_alias, str) and wt_alias:
                        texts[title] = wt_alias
                        continue
                hit = self._cache_read(f"wikitext:{title}", max_age=max_age)
                if isinstance(hit, str) and hit:
                    texts[title] = hit
                    continue
                if self._is_missing_cached(title):
                    continue
            todo.append(title)

        if not todo:
            return texts, revs_out, transient_fails

        # 含管道符 `|` 的标题不能直接拼进 MediaWiki 批量 titles 参数，单独走单页拉取
        pipe_titles = [t for t in todo if "|" in t]
        todo = [t for t in todo if "|" not in t]
        for pt in pipe_titles:
            try:
                content = self.wikitext(pt, refresh=refresh, max_age=max_age)
                if content:
                    texts[pt] = content
            except Exception:
                transient_fails.append(pt)

        step = max(1, min(50, int(chunk_size)))
        for i in range(0, len(todo), step):
            chunk = todo[i : i + step]
            base_params: Dict[str, Any] = {
                "action": "query",
                "prop": "revisions",
                "rvprop": "content|timestamp",
                "rvslots": "main",
                "formatversion": 2,
                "format": "json",
                "titles": "|".join(chunk),
            }
            if redirects:
                base_params["redirects"] = 1

            # 跟进 MediaWiki 批量返回的 continue 翻页（防大页面触发 wgAPIMaxResultSize 静默漏页）
            norm_map: Dict[str, str] = {}
            redir_map: Dict[str, str] = {}
            chunk_pages: List[Dict[str, Any]] = []
            cont_params: Dict[str, Any] = {}
            chunk_failed = False
            for _page_hop in range(8):
                req_params = {**base_params, **cont_params}
                try:
                    data = net.fetch_json(API, params=req_params)
                    if self._is_error_payload(data):
                        err = data.get("error")
                        info = str(err.get("info") if isinstance(err, dict) else err or "error")
                        raise PrtsError(f"PRTS 批量查询失败：{info}")
                except Exception as exc:
                    _LOG.warning("PRTS 批量拉取 %d 页失败，尝试旧缓存兜底：%s", len(chunk), exc)
                    chunk_failed = True
                    break
                qobj = data.get("query") or {}
                for item in qobj.get("normalized") or []:
                    f_t = str(item.get("from") or "")
                    t_t = str(item.get("to") or "")
                    if f_t and t_t:
                        norm_map[f_t] = t_t
                for item in qobj.get("redirects") or []:
                    f_t = str(item.get("from") or "")
                    t_t = str(item.get("to") or "")
                    if f_t and t_t:
                        redir_map[f_t] = t_t
                chunk_pages.extend(qobj.get("pages") or [])
                nxt_cont = data.get("continue")
                if isinstance(nxt_cont, dict) and nxt_cont:
                    cont_params = dict(nxt_cont)
                else:
                    break

            # 建立 最终页面标题 -> 所有原始请求标题 的反向映射
            rev_lookup: Dict[str, List[str]] = {}
            for orig in chunk:
                cur = norm_map.get(orig, orig)
                seen_hop = {cur}
                while cur in redir_map:
                    nxt = redir_map[cur]
                    if nxt in seen_hop:
                        break
                    seen_hop.add(nxt)
                    cur = nxt
                rev_lookup.setdefault(cur, []).append(orig)

            confirmed_missing: set[str] = set()
            for row in chunk_pages:
                if not isinstance(row, dict):
                    continue
                final_title = str(row.get("title") or "").strip()
                if not final_title or row.get("missing") or row.get("invalid"):
                    for miss_orig in rev_lookup.get(final_title, [final_title]):
                        if miss_orig:
                            self._mark_missing(miss_orig)
                            confirmed_missing.add(miss_orig)
                    continue
                revs = row.get("revisions") or []
                if not revs:
                    continue
                slots = revs[0].get("slots") or {}
                content = str((slots.get("main") or {}).get("content") or revs[0].get("content") or "")
                ts = self._parse_iso_ts(str(revs[0].get("timestamp") or ""))
                if not content:
                    continue
                self._cache_write(f"wikitext:{final_title}", content)
                targets = rev_lookup.get(final_title) or [final_title]
                for orig in targets:
                    texts[orig] = content
                    if orig != final_title:
                        # 仅写别名指针，避免同一正文多份冗余落盘或与重定向目标不同步
                        self._cache_write(f"wikitext_alias:{orig}", final_title)
                    if ts is not None:
                        revs_out[orig] = ts
                if ts is not None:
                    revs_out[final_title] = ts

            # 对本次未拿到正文且非明确 missing 的标题：尝试旧缓存兜底，否则记入 transient_fails 绝不静默丢页
            for orig in chunk:
                if orig in texts or orig in confirmed_missing:
                    continue
                canon_stale = self._cache_read(f"wikitext_alias:{orig}", allow_stale=True)
                stale = (
                    self._cache_read(f"wikitext:{canon_stale}", allow_stale=True)
                    if isinstance(canon_stale, str) and canon_stale
                    else self._cache_read(f"wikitext:{orig}", allow_stale=True)
                )
                if isinstance(stale, str) and stale:
                    self._mark_stale()
                    texts[orig] = stale
                elif chunk_failed or orig not in confirmed_missing:
                    transient_fails.append(orig)

        return texts, revs_out, transient_fails

    def revisions_batch(
        self,
        pages: Sequence[str],
        refresh: bool = False,
        max_age: Optional[float] = None,
    ) -> Dict[str, int]:
        """批量查询多页最新修订时间戳（单次请求最多 40 页，兼容含 `|` 标题与旧缓存兜底）。"""
        unique = [str(p).strip() for p in dict.fromkeys(pages) if str(p or "").strip()]
        out: Dict[str, int] = {}
        todo: List[str] = []
        for title in unique:
            if not refresh:
                hit = self._cache_read(f"calendar:revision_ts:{title}", max_age=max_age)
                if isinstance(hit, (int, float)) and hit > 0:
                    out[title] = int(hit)
                    continue
            todo.append(title)
        if not todo:
            return out

        pipe_titles = [t for t in todo if "|" in t]
        todo = [t for t in todo if "|" not in t]
        for pt in pipe_titles:
            try:
                data_pt = net.fetch_json(
                    API,
                    params={
                        "action": "query",
                        "prop": "revisions",
                        "rvprop": "timestamp",
                        "rvlimit": 1,
                        "formatversion": 2,
                        "format": "json",
                        "titles": pt,
                    },
                )
                if not self._is_error_payload(data_pt):
                    rows_pt = (data_pt.get("query") or {}).get("pages") or []
                    if rows_pt and rows_pt[0].get("revisions"):
                        ts_pt = self._parse_iso_ts(str(rows_pt[0]["revisions"][0].get("timestamp") or ""))
                        if ts_pt is not None:
                            out[pt] = ts_pt
                            self._cache_write(f"calendar:revision_ts:{pt}", ts_pt)
                            continue
            except Exception:
                pass
            stale_pt = self._cache_read(f"calendar:revision_ts:{pt}", allow_stale=True)
            if isinstance(stale_pt, (int, float)) and stale_pt > 0:
                out[pt] = int(stale_pt)

        for i in range(0, len(todo), 40):
            chunk = todo[i : i + 40]
            try:
                data = net.fetch_json(
                    API,
                    params={
                        "action": "query",
                        "prop": "revisions",
                        "rvprop": "timestamp",
                        "redirects": 1,
                        "formatversion": 2,
                        "format": "json",
                        "titles": "|".join(chunk),
                    },
                )
                if self._is_error_payload(data):
                    raise PrtsError("revisions_batch error")
            except Exception:
                for orig in chunk:
                    stale_ts = self._cache_read(f"calendar:revision_ts:{orig}", allow_stale=True)
                    if isinstance(stale_ts, (int, float)) and stale_ts > 0:
                        self._mark_stale()
                        out[orig] = int(stale_ts)
                continue
            qobj = data.get("query") or {}
            norm_map = {
                str(item.get("from") or ""): str(item.get("to") or "")
                for item in (qobj.get("normalized") or [])
                if item.get("from") and item.get("to")
            }
            redir_map = {
                str(item.get("from") or ""): str(item.get("to") or "")
                for item in (qobj.get("redirects") or [])
                if item.get("from") and item.get("to")
            }
            rev_lookup: Dict[str, List[str]] = {}
            for orig in chunk:
                cur = norm_map.get(orig, orig)
                seen_hop = {cur}
                while cur in redir_map:
                    nxt = redir_map[cur]
                    if nxt in seen_hop:
                        break
                    seen_hop.add(nxt)
                    cur = nxt
                rev_lookup.setdefault(cur, []).append(orig)
            for row in qobj.get("pages") or []:
                final_title = str(row.get("title") or "").strip()
                revs = row.get("revisions") or []
                if not final_title or not revs:
                    continue
                ts = self._parse_iso_ts(str(revs[0].get("timestamp") or ""))
                if ts is None:
                    continue
                for orig in rev_lookup.get(final_title) or [final_title]:
                    out[orig] = ts
                    self._cache_write(f"calendar:revision_ts:{orig}", ts)
                out[final_title] = ts
        return out

    # ------------------------------------------------------------ Cargo
    def cargo(self, tables: str, fields: str, where: str = "", limit: int = 50,
              order_by: str = "", group_by: str = "", refresh: bool = False,
              max_age: Optional[float] = None, offset: int = 0) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "action": "cargoquery",
            "tables": tables,
            "fields": fields,
            "limit": min(500, max(1, int(limit))),
        }
        if offset > 0:
            params["offset"] = int(offset)
        if where:
            params["where"] = where
        if order_by:
            params["order_by"] = order_by
        if group_by:
            params["group_by"] = group_by
        data = self.api(params, refresh=refresh, max_age=max_age)
        if "error" in data:
            raise PrtsError(f"PRTS Cargo 查询失败：{data['error'].get('info')}")
        return [row.get("title", {}) for row in data.get("cargoquery", []) or []]

    def _cargo_paginated(
        self,
        tables: str,
        fields: str,
        *,
        where: str = "",
        order_by: str = "",
        dedupe_field: str = "",
        page_size: int = 500,
        max_pages: int = 10,
        refresh: bool = False,
        max_age: Optional[float] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """按 500 条分页拉全 Cargo 表，带确定性排序、去重与整表同源刷新防跨时刻撕裂读。"""
        step = min(500, max(1, int(page_size)))
        all_rows: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()
        complete = False
        # 翻页整表重建时对第 2 页起或 refresh 态统一强刷，杜绝不同缓存时刻的分页拼接撕裂
        for page_idx in range(max_pages):
            batch = self.cargo(
                tables,
                fields,
                where=where,
                order_by=order_by,
                limit=step,
                offset=page_idx * step,
                refresh=True if (refresh or page_idx > 0) else False,
                max_age=max_age,
            )
            if not batch:
                complete = True
                break
            for row in batch:
                if dedupe_field and isinstance(row, dict):
                    dk = str(row.get(dedupe_field) or "").strip()
                    if dk:
                        if dk in seen_keys:
                            continue
                        seen_keys.add(dk)
                all_rows.append(row)
            if len(batch) < step:
                complete = True
                break
        if not complete:
            _LOG.warning(
                "PRTS Cargo 表 %s 分页达到上限（%d 页 × %d = %d 条），可能仍存在后续记录",
                tables,
                max_pages,
                step,
                len(all_rows),
            )
        return all_rows, complete

    # ------------------------------------------------------------ 干员
    def all_chars(self, refresh: bool = False, *, allow_network: bool = True) -> List[Dict[str, Any]]:
        """全部干员索引（Cargo chara 表，自动 500 条分页防截断），用于绰号/模糊匹配。"""
        now = time.time()
        if not refresh:
            with self._lock:
                if self._chars is not None and (not allow_network or (self._chars_ts <= now + 300.0 and now - self._chars_ts <= self.ttl)):
                    return self._chars

        fields = "charId,cn,jp,en,rarity,profession,subProfession,position,tag,nation,org"
        paged_key = f"cargo_all:chara:v2:{fields}"
        legacy_params = {
            "action": "cargoquery",
            "tables": "chara",
            "fields": fields,
            "limit": 1000,
            "format": "json",
        }
        legacy_key = API + "?" + json.dumps(legacy_params, sort_keys=True, ensure_ascii=False)
        if not refresh:
            cached_rows, cached_ts = self._cache_read_with_ts(paged_key, allow_stale=not allow_network)
            if isinstance(cached_rows, list) and cached_rows:
                with self._lock:
                    self._chars = cached_rows
                    if allow_network and cached_ts is not None:
                        self._chars_ts = cached_ts
                return cached_rows
            if not allow_network:
                legacy = self._cache_read(legacy_key, allow_stale=True)
                if isinstance(legacy, dict):
                    rows = [row.get("title", {}) for row in legacy.get("cargoquery", []) or []]
                    if rows:
                        with self._lock:
                            self._chars = rows
                        return rows
        if not allow_network:
            with self._lock:
                return list(self._chars) if self._chars else []

        def _load() -> List[Dict[str, Any]]:
            if not refresh:
                hit, hit_ts = self._cache_read_with_ts(paged_key)
                if isinstance(hit, list) and hit:
                    with self._lock:
                        self._chars = hit
                        self._chars_ts = hit_ts if hit_ts is not None else time.time()
                    return hit
            rows: List[Dict[str, Any]] = []
            complete = False
            stale_before = self.thread_stale_hits()
            try:
                rows, complete = self._cargo_paginated(
                    "chara",
                    fields,
                    order_by="charId",
                    dedupe_field="charId",
                    page_size=500,
                    max_pages=10,
                    refresh=True,
                )
                if (self.thread_stale_hits() != stale_before or not complete or not rows
                        or not all(isinstance(r, dict) and r.get("charId") and r.get("cn") for r in rows)):
                    raise RuntimeError("干员分页不完整或已过期")
            except Exception as exc:
                rows, complete = [], False
                stale = self._cache_read(paged_key, allow_stale=True)
                if isinstance(stale, list) and stale:
                    self._mark_stale()
                    _LOG.warning("PRTS 干员总表分页拉取失败，降级使用旧缓存：%s", exc)
                    rows = stale
                else:
                    legacy = self._cache_read(legacy_key, allow_stale=True)
                    if isinstance(legacy, dict):
                        legacy_rows = [r.get("title", {}) for r in legacy.get("cargoquery", []) or []]
                        if legacy_rows:
                            self._mark_stale()
                            rows = legacy_rows
                if not rows:
                    self._mark_stale()
            if complete and rows:
                self._cache_write(paged_key, rows)
            with self._lock:
                if rows:
                    self._chars = rows
                    self._chars_ts = time.time() if complete else self._stale_mem_ts()
                return self._chars or []

        return self._single_flight(f"all_chars:{int(bool(refresh))}", _load)

    def find_char(self, query: str, threshold: float = 0.62) -> Optional[str]:
        """在全部干员里做名字模糊匹配（含中/日/英文名），返回干员中文名。"""
        query = (query or "").strip()
        if not query:
            return None
        chars = self.all_chars()
        if not chars:
            return None
        q = query.lower()
        # 1) 精确匹配优先：保障全部 24 名真实单字干员（W/芬/黍/令/年/夕/山/红/黑/陈/阿等）零回归
        for row in chars:
            cn = (row.get("cn") or "").strip()
            if not cn:
                continue
            for cand in (cn, (row.get("en") or "").strip(), (row.get("jp") or "").strip()):
                if cand and cand.lower() == q:
                    return cn
        # 2) 模糊与子串匹配按干员名 cn 去重（防 Cargo 双记录如「暮落」自平局），且单字不做子串猜测
        best_by_cn: Dict[str, float] = {}
        for row in chars:
            cn = (row.get("cn") or "").strip()
            if not cn:
                continue
            row_best = best_by_cn.get(cn, 0.0)
            for cand in {cn, (row.get("en") or "").strip(), (row.get("jp") or "").strip()}:
                if not cand:
                    continue
                score = _similarity(q, cand.lower())
                if score > row_best:
                    row_best = score
            if len(q) >= 2 and q in cn.lower():
                score = 0.9 + 0.1 * (len(q) / len(cn))
                if score > row_best:
                    row_best = score
            if row_best > 0.0:
                best_by_cn[cn] = row_best
        if not best_by_cn:
            return None
        ranked = sorted(best_by_cn.items(), key=lambda kv: kv[1], reverse=True)
        top_cn, top_score = ranked[0]
        if top_score < threshold:
            return None
        # 多个不同干员并列最高分（歧义）时不武断任取第一个，交由上层给出候选提示
        if len(ranked) >= 2 and top_score - ranked[1][1] < 1e-6:
            return None
        return top_cn

    def operator(self, query: str) -> Operator:
        """按名字（支持绰号）取干员完整数据。

        冷启动快速路径：
        1. 若本地已有干员索引且精确命中（中/英/日），直接拉取该页面；
        2. 否则先用 ``wikitext_resolved`` 单次请求直查并自动跟随外号重定向（省掉 1s+ 全表拉取与双 RTT）；
        3. 仅在直查未命中时回落到 ``_iter_candidate_titles`` 做全表模糊/搜索兜底。
        """
        q = (query or "").strip()
        if not q:
            raise PrtsError("没找到干员「」，可以试试全名或常用绰号。")

        tried: List[str] = []
        use_fast = self._wikitext_uses_default()
        if use_fast:
            # 1) 零网络查已缓存的干员索引，精确命中直接读页
            cached_chars = self.all_chars(allow_network=False) or []
            ql = q.lower()
            for row in cached_chars:
                cn = (row.get("cn") or "").strip()
                if not cn:
                    continue
                if (
                    cn == q
                    or cn.lower() == ql
                    or (row.get("en") or "").strip().lower() == ql
                    or (row.get("jp") or "").strip().lower() == ql
                ):
                    tried.append(cn)
                    try:
                        text = self.wikitext(cn)
                        op = parse_operator(text, cn)
                        if op.name:
                            return op
                    except PrtsError:
                        pass
                    break

            # 2) 冷缓存直查 + 重定向单 RTT（如「逻各斯」「小羊」一步到位，不卡等 all_chars）
            if len(q) <= 20 and not any(ch in q for ch in "，。！？?!\n\r") and q not in tried:
                try:
                    canon, text = self.wikitext_resolved(q)
                    if canon not in tried:
                        tried.append(canon)
                    op = parse_operator(text, canon)
                    if op.name:
                        return op
                except PrtsError:
                    if q not in tried:
                        tried.append(q)

        for title in self._iter_candidate_titles(q):
            if title in tried:
                continue
            tried.append(title)
            try:
                text = self.wikitext(title)
            except PrtsError:
                # 页面不存在 / 解析失败：换下一个候选，别把 MediaWiki 的英文报错抛给用户
                continue
            op = parse_operator(text, title)
            if op.name:
                return op
        if not tried:
            raise PrtsError(f"没找到干员「{query}」，可以试试全名或常用绰号。")
        raise PrtsError(f"没找到干员「{query}」的数据（试过：{'、'.join(tried[:3])}）。")

    def _iter_candidate_titles(self, query: str):
        """惰性生成候选干员标题。

        若输入已精确命中 ``all_chars()`` 中的官方代号（中/英/日），先直接返回并跳过
        ``resolve()`` 重定向网络请求（冷缓存可省 3~5 秒）；仅当直达失败时才继续走
        ``resolve()`` 与模糊匹配兜底。
        """
        query = (query or "").strip()
        if not query:
            return
        chars = self.all_chars() or []
        ql = query.lower()
        exact_cn: Optional[str] = None
        for row in chars:
            cn = (row.get("cn") or "").strip()
            if not cn:
                continue
            if (
                cn == query
                or cn.lower() == ql
                or (row.get("en") or "").strip().lower() == ql
                or (row.get("jp") or "").strip().lower() == ql
            ):
                exact_cn = cn
                yield cn
                break

        seen = {exact_cn} if exact_cn else set()
        title = self.resolve(query)
        if title and title not in seen:
            seen.add(title)
            yield title
        hit = self.find_char(query)
        if hit and hit not in seen:
            seen.add(hit)
            yield hit
        # 「帮我看看逻各斯的数值」这类整句：按已知干员名做最长子串匹配
        best = ""
        for row in chars:
            cn = (row.get("cn") or "").strip()
            if len(cn) >= 2 and cn in query and len(cn) > len(best):
                best = cn
        if best and best not in seen:
            yield best

    def _candidate_titles(self, query: str) -> List[str]:
        """把用户输入拆成一串「可能就是干员页」的候选标题。"""
        return list(self._iter_candidate_titles(query))

    def suggest(self, query: str, limit: int = 3) -> List[str]:
        """给「找不到干员」兜个相似名字（去重），方便用户重试。"""
        query = (query or "").strip()
        chars = self.all_chars() or []
        names = list(dict.fromkeys((row.get("cn") or "").strip() for row in chars if (row.get("cn") or "").strip()))
        scored: List[Tuple[float, str]] = []
        for name in names:
            score = _similarity(query, name) if query else 0.0
            if query and query in name:
                score = max(score, 0.9)
            if score >= 0.34:
                scored.append((score, name))
        scored.sort(reverse=True)
        return [name for _score, name in scored[: max(0, int(limit))]]

    # ------------------------------------------------------------ 敌人
    def all_enemies(
        self,
        refresh: bool = False,
        *,
        allow_network: bool = True,
        allow_disk: bool = True,
    ) -> List[str]:
        """全部敌人名称索引（分类:敌人），分页拉取并缓存在本地。

        * ``allow_network=False``：绝不发起同步 HTTP 请求，仅读内存或本地磁盘缓存；
        * ``allow_disk=False``：严格只读内存缓存（供主事件循环解析期实现纯内存零 IO）。
        """
        now = time.time()
        if not refresh:
            with self._lock:
                if self._enemies is not None and (not allow_network or (self._enemies_ts <= now + 300.0 and now - self._enemies_ts <= self.ttl)):
                    return self._enemies
        key = "prts:all_enemies:v1"
        if not refresh and allow_disk:
            hit, hit_ts = self._cache_read_with_ts(key, allow_stale=not allow_network)
            if isinstance(hit, list) and hit:
                with self._lock:
                    self._enemies = hit
                    if allow_network and hit_ts is not None:
                        self._enemies_ts = hit_ts
                return hit
        if not allow_network:
            with self._lock:
                return list(self._enemies) if self._enemies else []

        def _load_enemies() -> List[str]:
            if not refresh and allow_disk:
                hit_inner, hit_ts_in = self._cache_read_with_ts(key)
                if isinstance(hit_inner, list) and hit_inner:
                    with self._lock:
                        self._enemies = hit_inner
                        self._enemies_ts = hit_ts_in if hit_ts_in is not None else time.time()
                    return hit_inner
            titles: List[str] = []
            cmcontinue = ""
            complete = False
            try:
                for _ in range(12):  # 至多 6000 条
                    params: Dict[str, Any] = {
                        "action": "query",
                        "list": "categorymembers",
                        "cmtitle": "分类:敌人",
                        "cmnamespace": 0,
                        "cmlimit": 500,
                        "format": "json",
                    }
                    if cmcontinue:
                        params["cmcontinue"] = cmcontinue
                    data = net.fetch_json(API, params=params)
                    if self._is_error_payload(data):
                        err = data.get("error")
                        info = str(err.get("info") if isinstance(err, dict) else err or "error")
                        raise PrtsError(f"PRTS 敌人列表分页接口报错：{info}")
                    for row in (data.get("query") or {}).get("categorymembers") or []:
                        t = str((row or {}).get("title") or "").strip()
                        if t and not _SKIP_TITLE_RE.match(t):
                            titles.append(t)
                    cmcontinue = str((data.get("continue") or {}).get("cmcontinue") or "")
                    if not cmcontinue:
                        complete = True
                        break
            except Exception as exc:
                stale = self._cache_read(key, allow_stale=True)
                if isinstance(stale, list) and stale:
                    self._mark_stale()
                    _LOG.warning("PRTS 敌人列表拉取失败，降级使用旧缓存：%s", exc)
                    with self._lock:
                        self._enemies = stale
                        self._enemies_ts = self._stale_mem_ts()
                    return stale
            if complete and titles:
                titles = list(dict.fromkeys(titles))
                self._cache_write(key, titles)
                with self._lock:
                    self._enemies = titles
                    self._enemies_ts = time.time()
                return titles
            if titles:
                return list(dict.fromkeys(titles))
            return self._enemies or []

        return self._single_flight(f"all_enemies:{int(bool(refresh))}", _load_enemies)

    def find_enemy(
        self,
        query: str,
        threshold: float = 0.65,
        *,
        allow_network: bool = True,
        allow_disk: bool = True,
    ) -> Optional[str]:
        """在全部敌人名中精确/简称/分段/子串/模糊匹配，返回 PRTS 页面标题。"""
        q = (query or "").strip()
        if not q:
            return None
        q_clean = _ENEMY_ROLE_SUFFIX_RE.sub("", q.strip("“”\"'《》「」")).strip()
        if not q_clean:
            return None
        names = self.all_enemies(allow_network=allow_network, allow_disk=allow_disk)
        if not names:
            return None
        name_set = set(names)

        # 1) 常用外号/简称直达
        alias_target = ENEMY_NICKNAMES.get(q_clean) or ENEMY_NICKNAMES.get(q_clean.lower())
        if alias_target and alias_target in name_set:
            return alias_target

        # 2) 完整名 / 去引号名精确命中
        for n in names:
            if n == q or n.strip("“”\"'") == q_clean:
                return n

        # 3) 优先匹配带「(敌方)/(敌人)」后缀的同名首领（如「泥岩」→「泥岩(敌方)」，而非「泥岩巨像」）
        ql = q_clean.lower()
        for n in names:
            base = _ENEMY_ROLE_SUFFIX_RE.sub("", n.strip("“”\"'")).strip()
            if base.lower() == ql:
                return n

        # 4) 分段匹配 / 去定语前缀匹配 / 子串包含 / 模糊相似度打分（廉价预筛后再跑 difflib）
        best: Tuple[float, Optional[str]] = (0.0, None)
        ask_variant = bool(_ENEMY_VARIANT_RE.search(q))
        q_chars = set(ql)
        q_len = len(ql)
        for n in names:
            nc = _ENEMY_ROLE_SUFFIX_RE.sub("", n.strip("“”\"'")).strip()
            if not nc:
                continue
            ncl = nc.lower()
            # 无公共字符时直接跳过（快速过滤 ~90% 无关敌人，避免主循环/检索期全表跑 difflib）
            if not (q_chars & set(ncl)):
                continue
            penalty = 0.08 if (not ask_variant and _ENEMY_VARIANT_RE.search(n)) else 0.0

            # 逗号/中点/引号切出的独立片段（如「奎隆，摩诃萨埵权化」→「奎隆」；「“最后的蒸汽骑士”」去定语 →「蒸汽骑士」）
            segs = [s.strip() for s in re.split(r"[，,·・“”\"'()（）\s]+", nc) if len(s.strip()) >= 2]
            stripped_adj = _ENEMY_ADJ_PREFIX_RE.sub("", nc).strip()
            if len(stripped_adj) >= 2 and stripped_adj != nc:
                segs.append(stripped_adj)

            score = 0.0
            if any(ql == seg.lower() for seg in segs):
                score = 0.96
            elif q_len >= 2 and ql in ncl:
                score = 0.86 + 0.09 * (q_len / max(1, len(ncl)))
            elif q_len <= 64 and abs(len(ncl) - q_len) <= max(4, min(q_len, 16)):
                score = max(_similarity(ql, ncl), difflib.SequenceMatcher(None, ql, ncl).ratio() * 0.88)
            score -= penalty
            if score > best[0]:
                best = (score, n)
        return best[1] if best[0] >= threshold else None

    def recruit_pool_names(self, refresh: bool = False) -> set[str]:
        """从 PRTS ``char_obtain`` Cargo 表分页读取官方公开招募干员集合（1★~6★ 全量精确池）。"""
        key = "cargo_all:char_obtain:recruit:v1"
        if not refresh:
            hit = self._cache_read(key)
            if isinstance(hit, list) and hit:
                return set(hit)

        def _load() -> List[str]:
            if not refresh:
                hit_in = self._cache_read(key)
                if isinstance(hit_in, list) and hit_in:
                    return list(hit_in)
            try:
                rows, complete = self._cargo_paginated(
                    "char_obtain",
                    "_pageName=cn,obtainMethod",
                    where='obtainMethod LIKE "%公开招募%"',
                    order_by="_pageName",
                    dedupe_field="cn",
                    page_size=500,
                    max_pages=6,
                    refresh=True,
                )
            except Exception as exc:
                stale = self._cache_read(key, allow_stale=True)
                if isinstance(stale, list) and stale:
                    _LOG.warning("公招 char_obtain 拉取失败，降级使用旧磁盘缓存（%d 名）：%s", len(stale), exc)
                    return list(stale)
                raise
            names = [str((r or {}).get("cn") or "").strip() for r in (rows or []) if (r or {}).get("cn")]
            names = list(dict.fromkeys(names))
            if complete and names:
                self._cache_write(key, names)
                return names
            stale = self._cache_read(key, allow_stale=True)
            if isinstance(stale, list) and stale:
                return list(stale)
            return names

        return set(self._single_flight(f"recruit_pool:{int(bool(refresh))}", _load))

    def enemy(self, query: str) -> Enemy:
        """按名称取敌人完整数据（惰性候选：本地命中/直查成功时跳过多余的 resolve 与翻页全表拉取）。"""
        q = (query or "").strip()
        if not q:
            raise PrtsError("未指定敌人名称。")
        q_clean = _ENEMY_ROLE_SUFFIX_RE.sub("", q.strip("“”\"'《》「」")).strip()
        tried: List[str] = []

        def _try_title(title: str) -> Optional[Enemy]:
            if not title or title in tried:
                return None
            tried.append(title)
            try:
                text = self.wikitext(title)
            except PrtsError:
                return None
            em = parse_enemy(text, title)
            return em if (em.name and (em.levels or em.ability)) else None

        # 1) 常用外号表直达（零网络）
        alias_target = ENEMY_NICKNAMES.get(q_clean) or ENEMY_NICKNAMES.get(q_clean.lower())
        if alias_target:
            em = _try_title(alias_target)
            if em is not None:
                return em

        # 2) 已缓存敌人索引命中即直查（不再无条件额外调用 resolve()）
        local_hit = self.find_enemy(q, allow_network=False)
        if local_hit:
            em = _try_title(local_hit)
            if em is not None:
                return em

        # 3) 冷缓存单 RTT 直查 + 重定向（如「爱国者」「霜星」直接命中，不卡等 3~4 页全量敌人表）
        if self._wikitext_uses_default() and len(q) <= 24 and q not in tried:
            try:
                canon, text = self.wikitext_resolved(q)
                if canon not in tried:
                    tried.append(canon)
                em = parse_enemy(text, canon)
                if em.name and (em.levels or em.ability):
                    return em
            except PrtsError:
                if q not in tried:
                    tried.append(q)

        # 4) 联网全量敌人表 + resolve 兜底（处理同名词如「泥岩」→「泥岩(敌方)」或错别字）
        net_hit = self.find_enemy(q, allow_network=True)
        if net_hit:
            em = _try_title(net_hit)
            if em is not None:
                return em
        resolved = self.resolve(q)
        if resolved:
            em = _try_title(resolved)
            if em is not None:
                return em
        em = _try_title(q)
        if em is not None:
            return em
        raise PrtsError(f"没找到敌人「{q}」的数据。")

    # ------------------------------------------------------------ 材料索引
    def item_index(self, refresh: bool = False) -> List[Dict[str, Any]]:
        fields = "itemId,name,rarity,iconId,itemType"
        key = f"cargo_all:item:v2:{fields}"
        if not refresh:
            hit = self._cache_read(key)
            if isinstance(hit, list) and hit:
                return hit

        def _load_items() -> List[Dict[str, Any]]:
            if not refresh:
                hit_in = self._cache_read(key)
                if isinstance(hit_in, list) and hit_in:
                    return hit_in
            try:
                rows, complete = self._cargo_paginated(
                    "item",
                    fields,
                    order_by="itemId",
                    dedupe_field="itemId",
                    page_size=500,
                    max_pages=10,
                    refresh=True,
                )
                if complete and rows:
                    self._cache_write(key, rows)
                return rows
            except Exception as exc:
                stale = self._cache_read(key, allow_stale=True)
                if isinstance(stale, list) and stale:
                    self._mark_stale()
                    _LOG.warning("PRTS 材料索引拉取失败，降级使用旧缓存：%s", exc)
                    return stale
                _LOG.warning("PRTS 材料索引拉取失败且无旧缓存：%s", exc)
                return []

        return self._single_flight(f"item_index:{int(bool(refresh))}", _load_items)


def _similarity(a: str, b: str) -> float:
    """归一化编辑距离相似度（0~1），对短中文名够用。"""
    if not a or not b:
        return 0.0
    la, lb = len(a), len(b)
    if abs(la - lb) > 2:
        return 0.0
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ca = a[i - 1]
        for j in range(1, lb + 1):
            cur[j] = min(
                prev[j] + 1,
                cur[j - 1] + 1,
                prev[j - 1] + (0 if ca == b[j - 1] else 1),
            )
        prev = cur
    dist = prev[lb]
    return 1.0 - dist / max(la, lb)
