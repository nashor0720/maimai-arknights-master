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
import os
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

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
        self._mem: Dict[str, Any] = {}
        self._mem_ts: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._chars: Optional[List[Dict[str, Any]]] = None
        self._chars_ts: float = 0.0
        self._enemies: Optional[List[str]] = None
        self._enemies_ts: float = 0.0
        self._stale_hits: int = 0
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    def clear_memory(self) -> None:
        """清空进程内 PRTS 缓存（用于配置重建或插件卸载时回收内存）。"""
        with self._lock:
            self._mem.clear()
            self._mem_ts.clear()
            self._chars = None
            self._chars_ts = 0.0
            self._enemies = None
            self._enemies_ts = 0.0

    # ------------------------------------------------------------ 底层
    def _cache_path(self, key: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, "prts", h[:2], h + ".json")

    def _effective_ttl(self, max_age: Optional[float] = None) -> float:
        if max_age is None:
            return self.ttl
        return min(self.ttl, max(0.0, float(max_age)))

    @staticmethod
    def _is_error_payload(data: Any) -> bool:
        return isinstance(data, dict) and "error" in data

    def _cache_read(
        self,
        key: str,
        allow_stale: bool = False,
        max_age: Optional[float] = None,
    ) -> Any:
        """读缓存。``allow_stale=True`` 时连过期项也返回（仅用于网络失败或禁网兜底）。

        ``max_age`` 允许上层（如 30 分钟刷新的版本日历）按更短的新鲜度要求校验缓存，
        避免被 PRTS 默认 7 天 TTL 架空。
        """
        eff_ttl = self._effective_ttl(max_age)
        now = time.time()
        with self._lock:
            ts = self._mem_ts.get(key)
            if ts is not None and (allow_stale or now - ts <= eff_ttl):
                cached = self._mem[key]
                if not self._is_error_payload(cached):
                    return cached
        path = self._cache_path(key)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    blob = json.load(fh)
                blob_ts = float(blob.get("ts", 0) or 0.0)
                data = blob.get("data")
                if self._is_error_payload(data):
                    return None
                if allow_stale or now - blob_ts <= eff_ttl:
                    try:
                        st = os.stat(path)
                        if now - st.st_mtime >= 86400.0:
                            os.utime(path, None)
                    except OSError:
                        pass
                    with self._lock:
                        self._mem[key] = data
                        self._mem_ts[key] = blob_ts
                    return data
            except Exception:
                pass
        return None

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
                        if isinstance(blob, dict) and self._is_error_payload(blob.get("data")):
                            is_corrupt_err = True
                    except Exception:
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
            self._mem[key] = data
            self._mem_ts[key] = now
        path = self._cache_path(key)
        if not path:
            return
        try:
            net.atomic_write_text(path, json.dumps({"ts": now, "data": data}, ensure_ascii=False))
        except Exception:
            pass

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
                self._stale_hits += 1
                _LOG.warning("PRTS API 请求失败（key=%s），降级使用旧缓存：%s", key[:60], exc)
                return stale
            if isinstance(exc, PrtsError):
                raise
            raise PrtsError(f"PRTS 请求失败：{exc}") from exc
        action = str(params.get("action") or "").lower()
        empty_query = (
            (action == "ask" and not ((data.get("query") or {}).get("results")))
            or (action == "cargoquery" and not (data.get("cargoquery") or []))
        )
        if not empty_query:
            self._cache_write(key, data)
        return data

    # ------------------------------------------------------------ 搜索
    def search(self, query: str, limit: int = 10) -> List[str]:
        data = self.api({
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": limit,
            "srnamespace": 0,
        })
        return [h.get("title", "") for h in (data.get("query", {}) or {}).get("search", []) or []]

    def resolve(self, query: str) -> Optional[str]:
        """把用户输入解析成 PRTS 页面标题（先重定向，再搜索）。"""
        query = (query or "").strip()
        if not query:
            return None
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
            if title and not page.get("missing") and not _SKIP_TITLE_RE.match(title):
                return title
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
                    return_missing = info or page
                    raise _MissingTitleError(return_missing)
                raise PrtsError(f"PRTS 页面解析失败（{code or 'error'}）：{info or 'unknown'}")
        except _MissingTitleError as exc:
            raise PrtsError(f"PRTS 页面不存在：{exc}") from None
        except Exception as exc:
            stale = self._cache_read(key, allow_stale=True)
            if isinstance(stale, str) and stale:
                self._stale_hits += 1
                _LOG.warning("PRTS 页面 %s 拉取失败，降级使用旧缓存：%s", page, exc)
                return stale
            if isinstance(exc, PrtsError):
                raise
            raise PrtsError(f"PRTS 请求失败：{exc}") from exc
        text = (data.get("parse") or {}).get("wikitext") or ""
        if not text:
            raise PrtsError(f"PRTS 页面没有 wikitext：{page}")
        self._cache_write(key, text)
        return text

    # ------------------------------------------------------------ Cargo
    def cargo(self, tables: str, fields: str, where: str = "", limit: int = 50,
              order_by: str = "", group_by: str = "", refresh: bool = False,
              max_age: Optional[float] = None) -> List[Dict[str, Any]]:
        params = {
            "action": "cargoquery",
            "tables": tables,
            "fields": fields,
            "limit": limit,
        }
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

    # ------------------------------------------------------------ 干员
    def all_chars(self, refresh: bool = False) -> List[Dict[str, Any]]:
        """全部干员索引（Cargo chara 表），用于绰号/模糊匹配。"""
        now = time.time()
        if not refresh:
            with self._lock:
                if self._chars is not None and now - self._chars_ts <= self.ttl:
                    return self._chars
        try:
            rows = self.cargo(
                "chara",
                "charId,cn,jp,en,rarity,profession,subProfession,position,tag,nation,org",
                limit=1000,
                refresh=refresh,
            )
        except Exception:
            rows = []
        with self._lock:
            if rows:
                self._chars = rows
                self._chars_ts = time.time()
            return self._chars or []

    def find_char(self, query: str, threshold: float = 0.62) -> Optional[str]:
        """在全部干员里做名字模糊匹配（含中/日/英文名），返回干员中文名。"""
        query = (query or "").strip()
        if not query:
            return None
        chars = self.all_chars()
        if not chars:
            return None
        best: Tuple[float, Optional[str]] = (0.0, None)
        q = query.lower()
        for row in chars:
            cn = (row.get("cn") or "").strip()
            if not cn:
                continue
            for cand in {cn, (row.get("en") or "").strip(), (row.get("jp") or "").strip()}:
                if not cand:
                    continue
                c = cand.lower()
                if c == q:
                    return cn
                score = _similarity(q, c)
                if score > best[0]:
                    best = (score, cn)
            if q and q in cn:
                score = 0.9 + 0.1 * (len(q) / len(cn))
                if score > best[0]:
                    best = (score, cn)
        return best[1] if best[0] >= threshold else None

    def operator(self, query: str) -> Operator:
        """按名字（支持绰号）取干员完整数据。"""
        tried: List[str] = []
        for title in self._iter_candidate_titles(query):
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
        """给「找不到干员」兜个相似名字，方便用户重试。"""
        query = (query or "").strip()
        chars = self.all_chars() or []
        names = [(row.get("cn") or "").strip() for row in chars]
        names = [n for n in names if n]
        scored: List[Tuple[float, str]] = []
        for name in names:
            score = _similarity(query, name) if query else 0.0
            if query and query in name:
                score = max(score, 0.9)
            if score >= 0.34:
                scored.append((score, name))
        scored.sort(reverse=True)
        return [name for _score, name in scored[:limit]]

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
                if self._enemies is not None and (not allow_network or now - self._enemies_ts <= self.ttl):
                    return self._enemies
        key = "prts:all_enemies:v1"
        if not refresh and allow_disk:
            hit = self._cache_read(key, allow_stale=not allow_network)
            if isinstance(hit, list) and hit:
                with self._lock:
                    self._enemies = hit
                    if allow_network:
                        self._enemies_ts = now
                    # 仅从过期缓存兜底加载时不刷新 _enemies_ts，下次在后台工作线程访问仍会按期更新
                return hit
        if not allow_network:
            with self._lock:
                return list(self._enemies) if self._enemies else []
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
                self._stale_hits += 1
                _LOG.warning("PRTS 敌人列表拉取失败，降级使用旧缓存：%s", exc)
                with self._lock:
                    self._enemies = stale
                    self._enemies_ts = time.time()
                return stale
        if complete and titles:
            self._cache_write(key, titles)
            with self._lock:
                self._enemies = titles
                self._enemies_ts = time.time()
            return titles
        if titles:
            # 半截分页结果只做当次内存兜底，绝不写入 7 天磁盘缓存
            return titles
        return self._enemies or []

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
            elif abs(len(ncl) - q_len) <= max(4, q_len):
                score = max(_similarity(ql, ncl), difflib.SequenceMatcher(None, ql, ncl).ratio() * 0.88)
            score -= penalty
            if score > best[0]:
                best = (score, n)
        return best[1] if best[0] >= threshold else None

    def recruit_pool_names(self, refresh: bool = False) -> set[str]:
        """从 PRTS ``char_obtain`` Cargo 表读取官方公开招募干员集合（1★~6★ 全量精确池）。"""
        rows = self.cargo(
            "char_obtain",
            "_pageName=cn,obtainMethod",
            where='obtainMethod LIKE "%公开招募%"',
            limit=500,
            refresh=refresh,
        )
        return {str((r or {}).get("cn") or "").strip() for r in (rows or []) if (r or {}).get("cn")}

    def enemy(self, query: str) -> Enemy:
        """按名称取敌人完整数据。"""
        q = (query or "").strip()
        if not q:
            raise PrtsError("未指定敌人名称。")
        cands: List[str] = []
        hit = self.find_enemy(q)
        if hit:
            cands.append(hit)
        resolved = self.resolve(q)
        if resolved and resolved not in cands:
            cands.append(resolved)
        if q not in cands:
            cands.append(q)
        tried: List[str] = []
        for title in cands:
            if title in tried:
                continue
            tried.append(title)
            try:
                text = self.wikitext(title)
            except PrtsError:
                continue
            em = parse_enemy(text, title)
            if em.name and (em.levels or em.ability):
                return em
        raise PrtsError(f"没找到敌人「{q}」的数据。")

    # ------------------------------------------------------------ 材料索引
    def item_index(self, refresh: bool = False) -> List[Dict[str, Any]]:
        try:
            return self.cargo("item", "itemId,name,rarity,iconId,itemType", limit=2000, refresh=refresh)
        except Exception:
            return []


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
