"""图片资源抓取与本地缓存。

PRTS 的 ``media.prts.wiki`` 用标准 MediaWiki MD5 分片路径：

    https://media.prts.wiki/{md5[0]}/{md5[0:2]}/{文件名}
    https://media.prts.wiki/thumb/{md5[0]}/{md5[0:2]}/{文件名}/{宽}px-{文件名}

文件名里的空格要换成下划线。缩略图接口可以按需指定宽度，避免下载 8MB 的原图。
"""

from __future__ import annotations

import hashlib
import io
import os
import threading
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from typing import Dict, Iterable, Optional, Tuple

from PIL import Image

from . import net
from .render import Assets

MEDIA = "https://media.prts.wiki"
TORAPPU = "https://torappu.prts.wiki/assets"

# 文件名模板（PRTS 上的实际文件名）
ITEM_TEMPLATE = "道具_带框_{name}.png"
ITEM_RAW_TEMPLATE = "道具_{name}.png"
SKILL_TEMPLATE = "技能_{name}.png"
PORTRAIT_TEMPLATE = "立绘_{name}_{elite}.png"
BUST_E2_TEMPLATE = "半身像_{name}_2.png"
BRANCH_TEMPLATE = "职业分支图标_{name}.png"
MODULE_TEMPLATE = "模组_{name}.png"
MODULE_FALLBACK_TEMPLATE = "模组图标_{name}.png"
MASTERY_TEMPLATE = "专精_{name}.png"
AVATAR_TEMPLATE = "头像_{name}.png"
ENEMY_AVATAR_TEMPLATE = "头像_敌人_{name}.png"
BUILD_SKILL_DIRECT = TORAPPU + "/build_skill_icon/{icon}.png"


def media_path(filename: str, width: Optional[int] = None) -> str:
    n = filename.replace(" ", "_")
    digest = hashlib.md5(n.encode("utf-8")).hexdigest()
    quoted = urllib.parse.quote(n)
    if width:
        return f"{MEDIA}/thumb/{digest[0]}/{digest[:2]}/{quoted}/{width}px-{quoted}"
    return f"{MEDIA}/{digest[0]}/{digest[:2]}/{quoted}"


def _crop_alpha(img: Image.Image) -> Image.Image:
    """裁掉透明边，让立绘能真正填满卡片。"""
    img = img.convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    return img


class AssetStore(Assets):
    """带磁盘缓存 + 内存 LRU 缓存的资源库。

    ``cache_dir`` 建议指向插件的数据目录；取不到的图片会返回 ``None``，
    渲染器会自动画占位图形，不会因为某张图 404 就整张卡失败。
    """

    _MISSING_TTL = 600.0  # 失败负缓存 10 分钟后重试，避免一次网络抖动永久失效

    def __init__(
        self,
        cache_dir: str | os.PathLike | None = None,
        workers: int = 14,
        max_mem: int = 128,
        max_pixels: int = 120_000_000,
    ) -> None:
        self.cache_dir = os.fspath(cache_dir) if cache_dir else None
        if self.cache_dir:
            os.makedirs(self.cache_dir, exist_ok=True)
        self._max_mem = max(16, int(max_mem))
        self._max_pixels = max(20_000_000, int(max_pixels))
        self._mem_pixels: int = 0
        self._mem: "OrderedDict[str, Image.Image]" = OrderedDict()
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._missing: Dict[str, float] = {}
        self._touched_at: Dict[str, float] = {}
        self._closed: bool = False
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ark-assets")

    def submit(self, fn, *args, **kwargs):
        """线程安全地向内部图片预取池提交任务；store 已关闭或线程池已停机时返回 None 而不抛 RuntimeError。"""
        with self._lock:
            if self._closed:
                return None
            try:
                return self._pool.submit(fn, *args, **kwargs)
            except RuntimeError:
                return None

    def _maybe_touch_disk(self, key: str, path: Optional[str], min_interval: float = 86400.0) -> None:
        """节流刷新磁盘缓存 mtime（内存命中时同样续命，避免热门海报/图片因长期内存命中而被磁盘清理淘汰）。"""
        if not path:
            return
        now = time.time()
        last = self._touched_at.get(key, 0.0)
        if now - last < min_interval:
            return
        self._touched_at[key] = now
        if os.path.exists(path):
            self._touch_mtime(path, min_interval=min_interval)

    # ------------------------------------------------------------ 磁盘缓存
    @staticmethod
    def _touch_mtime(path: str, min_interval: float = 86400.0) -> None:
        """节流更新缓存文件修改时间，为按最近使用时间清理过期资源提供依据。"""
        try:
            st = os.stat(path)
            if time.time() - st.st_mtime >= min_interval:
                os.utime(path, None)
        except OSError:
            pass

    @staticmethod
    def _has_webp() -> bool:
        try:
            from PIL import features as _pil_features

            return bool(_pil_features.check("webp"))
        except Exception:
            return False

    def _cache_file(self, key: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        safe = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, safe[:2], safe + ".png")

    def _poster_file(self, filename: str) -> Optional[str]:
        if not self.cache_dir or not filename:
            return None
        safe = hashlib.sha1(f"poster:{filename}".encode("utf-8")).hexdigest()
        ext = ".webp" if self._has_webp() else ".jpg"
        return os.path.join(self.cache_dir, "posters", safe + ext)

    def _load_disk(self, key: str) -> Optional[Image.Image]:
        path = self._cache_file(key)
        if path and os.path.exists(path):
            try:
                with Image.open(path) as im:
                    out = im.convert("RGBA")
                self._touch_mtime(path)
                return out
            except Exception:
                try:
                    os.remove(path)
                except OSError:
                    pass
        return None

    def _save_disk(self, key: str, img: Image.Image) -> None:
        if self._closed:
            return
        path = self._cache_file(key)
        if not path:
            return
        try:
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            payload = buf.getvalue()
        except Exception:
            return
        self._write_bytes_atomic(path, payload)

    def _save_poster_disk(self, path: str, img: Image.Image) -> None:
        if self._closed or not path:
            return
        try:
            buf = io.BytesIO()
            if path.endswith(".webp"):
                img.save(buf, format="WEBP", quality=92, method=4)
            else:
                img.save(buf, format="JPEG", quality=92, optimize=True)
            payload = buf.getvalue()
        except Exception:
            return
        self._write_bytes_atomic(path, payload)

    def _write_bytes_atomic(self, path: str, payload: bytes) -> None:
        with self._io_lock:
            if self._closed:
                return
            tmp = f"{path}.tmp.{os.getpid()}.{time.time_ns()}"
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(tmp, "wb") as fh:
                    fh.write(payload)
                os.replace(tmp, path)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass

    def _get(
        self,
        key: str,
        urls: Iterable[str],
        width: Optional[int],
        *,
        allow_network: bool = True,
    ) -> Optional[Image.Image]:
        now = time.time()
        with self._lock:
            if self._closed:
                return None
            hit = self._mem.get(key)
            if hit is not None:
                self._mem.move_to_end(key)
                self._maybe_touch_disk(key, self._cache_file(key))
                return hit
            miss_ts = self._missing.get(key)
            if miss_ts is not None:
                if now - miss_ts < self._MISSING_TTL:
                    return None
                self._missing.pop(key, None)
        img = self._load_disk(key)
        if img is None:
            if not allow_network:
                return None
            url_list = list(urls)
            # 单个资源总超时预算 14s，避免多候选 URL 累加卡死几十秒
            deadline = time.monotonic() + 14.0
            per_retries = 1 if len(url_list) > 1 else 2
            for url in url_list:
                if self._closed:
                    return None
                rem = deadline - time.monotonic()
                if rem <= 1.0:
                    break
                try:
                    raw = net.fetch(
                        url,
                        timeout=max(3, int(min(10.0, rem))),
                        retries=per_retries,
                        deadline=deadline,
                    )
                    if self._closed:
                        return None
                    img = Image.open(io.BytesIO(raw))
                    img.load()
                    img = img.convert("RGBA")
                    if self._closed:
                        img.close()
                        return None
                    self._save_disk(key, img)
                    break
                except Exception:
                    img = None
            if img is None:
                with self._lock:
                    if not self._closed:
                        self._missing[key] = time.time()
                return None
        px = img.width * img.height
        with self._lock:
            if self._closed:
                try:
                    img.close()
                except Exception:
                    pass
                return None
            old = self._mem.pop(key, None)
            if old is not None:
                self._mem_pixels = max(0, self._mem_pixels - old.width * old.height)
            self._mem[key] = img
            self._mem_pixels += px
            self._mem.move_to_end(key)
            while len(self._mem) > 1 and (
                len(self._mem) > self._max_mem or self._mem_pixels > self._max_pixels
            ):
                _ek, evicted = self._mem.popitem(last=False)
                self._mem_pixels = max(0, self._mem_pixels - evicted.width * evicted.height)
        return img

    # ------------------------------------------------------------ 公共接口
    def portrait(
        self,
        char_id: str,
        name: str = "",
        has_e2: Optional[bool] = None,
    ) -> Optional[Image.Image]:
        n = name or char_id
        key = f"portrait:hd:{n}"
        elites = ("1",) if has_e2 is False else ("2", "1")
        urls = []
        for elite in elites:
            urls.append(media_path(PORTRAIT_TEMPLATE.format(name=n, elite=elite), 1280))
            urls.append(media_path(PORTRAIT_TEMPLATE.format(name=n, elite=elite), 900))
        if char_id and has_e2 is not False:
            urls.append(f"{TORAPPU}/char_portrait/{char_id}_2.png")
        elif char_id:
            urls.append(f"{TORAPPU}/char_portrait/{char_id}_1.png")
        img = self._get(key, urls, 1280)
        return _crop_alpha(img) if img is not None else None

    def bust_e2(self, char_id: str, name: str = "") -> Optional[Image.Image]:
        """精二官方半身像（``半身像_<名>_2.png``，180×360），用于定位大尺寸精二立绘中的角色主体坐标。"""
        n = name or char_id
        if not n:
            return None
        key = f"bust_e2:{n}"
        urls = [media_path(BUST_E2_TEMPLATE.format(name=n))]
        if char_id:
            urls.append(f"{TORAPPU}/char_portrait/{char_id}_2.png")
        return self._get(key, urls, None)

    def avatar(self, name: str, *, allow_network: bool = True) -> Optional[Image.Image]:
        """公招结果用的方头像（``头像_<名>.png``）。"""
        if not name:
            return None
        return self._get(
            f"avatar:{name}",
            [media_path(AVATAR_TEMPLATE.format(name=name), 96)],
            None,
            allow_network=allow_network,
        )

    def enemy_avatar(self, name: str) -> Optional[Image.Image]:
        """敌人头像（``头像_敌人_<名>.png``）。"""
        if not name:
            return None
        return self._get(
            f"enemy_avatar:{name}",
            [
                media_path(ENEMY_AVATAR_TEMPLATE.format(name=name), 160),
                media_path(ENEMY_AVATAR_TEMPLATE.format(name=name)),
            ],
            None,
        )

    def prefetch_enemy(self, enemy) -> None:
        """并发预取敌人头像与可选剧情立绘（共享总超时，绝不串行累加）。"""
        if self._closed:
            return
        futs = []
        if getattr(enemy, "name", ""):
            futs.append(self._pool.submit(self.enemy_avatar, enemy.name))
        if getattr(enemy, "portrait_file", ""):
            futs.append(self._pool.submit(self.thumb, enemy.portrait_file, 640))
        if futs:
            _futures_wait(futs, timeout=14.0)

    def icon(self, kind: str, name: str) -> Optional[Image.Image]:
        if not name:
            return None
        key = f"{kind}:{name}"
        if kind == "item":
            urls = [
                media_path(ITEM_TEMPLATE.format(name=name), 110),
                media_path(ITEM_RAW_TEMPLATE.format(name=name), 110),
            ]
        elif kind == "skill":
            urls = [media_path(SKILL_TEMPLATE.format(name=name), 110)]
        elif kind == "build_skill":
            urls = [BUILD_SKILL_DIRECT.format(icon=name)]
        elif kind == "branch":
            urls = [media_path(BRANCH_TEMPLATE.format(name=name), 110)]
        elif kind == "module":
            urls = [
                media_path(MODULE_TEMPLATE.format(name=name), 120),
                media_path(MODULE_TEMPLATE.format(name=name)),
                media_path(MODULE_FALLBACK_TEMPLATE.format(name=name), 120),
            ]
        elif kind == "mastery":
            urls = [media_path(MASTERY_TEMPLATE.format(name=name))]
        elif kind == "file":
            # 任意 wiki 文件（活动标题图等）：name 就是完整文件名，如「活动预告 感谢庆典2026 02.JPG」
            urls = [media_path(name, 360), media_path(name, 240), media_path(name)]
        else:
            return None
        return self._get(key, urls, None)

    def thumb(
        self,
        filename: str,
        width: int = 360,
        *,
        allow_network: bool = True,
    ) -> Optional[Image.Image]:
        """按 wiki 文件名取图（优先指定宽度缩略图，回退原图再回退 240px）。"""
        if not filename:
            return None
        name = filename.strip()
        low = name.lower()
        if low.startswith("文件:"):
            name = name[3:].strip()
        elif low.startswith("file:"):
            name = name[5:].strip()
        key = f"thumb:{width}:{name}"
        urls = [media_path(name, width), media_path(name), media_path(name, 240)]
        return self._get(key, urls, None, allow_network=allow_network)

    @staticmethod
    def _normalize_filename(filename: str) -> str:
        name = (filename or "").strip()
        low = name.lower()
        if low.startswith("文件:"):
            name = name[3:].strip()
        elif low.startswith("file:"):
            name = name[5:].strip()
        return name

    def poster(
        self,
        filename: str,
        *,
        allow_network: bool = True,
    ) -> Optional[Image.Image]:
        """拉取 PRTS 官方原图海报（活动预告/寻访卡池），以高画质 WebP 独立缓存在 ``posters/`` 目录。

        与常规 ``thumb()`` 分目录存储，既能保持原图分辨率（1650×900 / 1560×500）且磁盘体积小 10 倍，
        也便于定期按活动生命周期单独清理过期海报而不影响干员立绘缓存。
        """
        name = self._normalize_filename(filename)
        if not name:
            return None
        key = f"poster:{name}"
        now = time.time()
        with self._lock:
            if self._closed:
                return None
            hit = self._mem.get(key)
            if hit is not None:
                self._mem.move_to_end(key)
                self._maybe_touch_disk(key, self._poster_file(name))
                return hit
            miss_ts = self._missing.get(key)
            if miss_ts is not None:
                if now - miss_ts < self._MISSING_TTL:
                    return None
                self._missing.pop(key, None)

        path = self._poster_file(name)
        img: Optional[Image.Image] = None
        if path and os.path.exists(path):
            try:
                with Image.open(path) as im:
                    img = im.convert("RGB")
                self._touch_mtime(path)
            except Exception:
                img = None
                try:
                    os.remove(path)
                except OSError:
                    pass

        if img is None:
            if not allow_network:
                return None
            urls = [media_path(name), media_path(name, 1200), media_path(name, 640)]
            deadline = time.monotonic() + 14.0
            for url in urls:
                if self._closed:
                    return None
                rem = deadline - time.monotonic()
                if rem <= 1.0:
                    break
                try:
                    raw = net.fetch(
                        url,
                        timeout=max(3, int(min(10.0, rem))),
                        retries=1,
                        deadline=deadline,
                    )
                    if self._closed:
                        return None
                    loaded = Image.open(io.BytesIO(raw))
                    loaded.load()
                    img = loaded.convert("RGB")
                    if self._closed:
                        img.close()
                        return None
                    if path:
                        self._save_poster_disk(path, img)
                    break
                except Exception:
                    img = None
            if img is None:
                with self._lock:
                    if not self._closed:
                        self._missing[key] = time.time()
                return None

        px = img.width * img.height
        with self._lock:
            if self._closed:
                try:
                    img.close()
                except Exception:
                    pass
                return None
            old = self._mem.pop(key, None)
            if old is not None:
                self._mem_pixels = max(0, self._mem_pixels - old.width * old.height)
            self._mem[key] = img
            self._mem_pixels += px
            self._mem.move_to_end(key)
            while len(self._mem) > 1 and (
                len(self._mem) > self._max_mem or self._mem_pixels > self._max_pixels
            ):
                _ek, evicted = self._mem.popitem(last=False)
                self._mem_pixels = max(0, self._mem_pixels - evicted.width * evicted.height)
        return img

    def prune_disk(
        self,
        active_posters: Optional[Iterable[str]] = None,
        *,
        poster_ttl_days: int = 30,
        asset_ttl_days: int = 90,
        max_assets_mb: int = 300,
    ) -> Dict[str, int]:
        """清理过期海报、长期未访问图片与遗留临时文件，并按图片资源总容量上限（``max_assets_mb``，仅计 ``posters/`` 与 ``00~ff`` 图片分桶；JSON 数据缓存由 ``prts.prune_cache`` / ``calendar.prune_cache`` 独立管理）做 LRU 兜底。"""
        if not self.cache_dir or not os.path.isdir(self.cache_dir):
            return {"removed_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}

        now = time.time()
        poster_cutoff = now - max(1, int(poster_ttl_days)) * 86400
        asset_cutoff = now - max(1, int(asset_ttl_days)) * 86400
        tmp_cutoff = now - 3600
        max_bytes = max(32, int(max_assets_mb)) * 1024 * 1024

        protected_paths: set = set()
        for raw_name in active_posters or ():
            norm = self._normalize_filename(str(raw_name or ""))
            p = self._poster_file(norm) if norm else None
            if p:
                protected_paths.add(os.path.abspath(p))

        removed_files = 0
        freed_bytes = 0
        # (mtime, size, abs_path, is_protected)
        survivors: list[Tuple[float, int, str, bool]] = []

        def _scan_dir(folder: str, cutoff: float) -> None:
            nonlocal removed_files, freed_bytes
            if not os.path.isdir(folder):
                return
            try:
                entries = list(os.scandir(folder))
            except OSError:
                return
            for entry in entries:
                if not entry.is_file():
                    continue
                abs_p = os.path.abspath(entry.path)
                try:
                    st = entry.stat()
                except OSError:
                    continue
                # 清理残留临时文件
                if ".tmp." in entry.name:
                    if st.st_mtime < tmp_cutoff:
                        try:
                            os.remove(abs_p)
                            removed_files += 1
                            freed_bytes += st.st_size
                        except OSError:
                            pass
                    continue
                is_prot = abs_p in protected_paths
                if not is_prot and st.st_mtime < cutoff:
                    try:
                        os.remove(abs_p)
                        removed_files += 1
                        freed_bytes += st.st_size
                        continue
                    except OSError:
                        pass
                survivors.append((st.st_mtime, st.st_size, abs_p, is_prot))

        # 1) 独立海报目录：按 poster_ttl_days（默认 30 天）自动淘汰已过季的活动/卡池海报
        _scan_dir(os.path.join(self.cache_dir, "posters"), poster_cutoff)

        # 2) 常规图片分桶目录（严格仅扫描两位十六进制目录 00~ff，绝不碰 prts/calendar 等数据目录）
        try:
            top_entries = list(os.scandir(self.cache_dir))
        except OSError:
            top_entries = []
        for entry in top_entries:
            if not entry.is_dir():
                continue
            name = entry.name
            if len(name) == 2 and all(ch in "0123456789abcdefABCDEF" for ch in name):
                _scan_dir(entry.path, asset_cutoff)

        # 3) 总容量上限 LRU 保护：若仍超出 max_assets_mb，按最久未访问顺序清理至 85% 水位
        total_bytes = sum(row[1] for row in survivors)
        remaining_files = len(survivors)
        if total_bytes > max_bytes:
            target_bytes = int(max_bytes * 0.85)
            evictable = [row for row in survivors if not row[3]]
            evictable.sort(key=lambda row: row[0])
            for _mt, size, abs_p, _prot in evictable:
                if total_bytes <= target_bytes:
                    break
                try:
                    os.remove(abs_p)
                    removed_files += 1
                    freed_bytes += size
                    total_bytes -= size
                    remaining_files -= 1
                except OSError:
                    pass

        return {
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "remaining_files": remaining_files,
            "remaining_bytes": max(0, total_bytes),
        }

    # ------------------------------------------------------------ 预热
    def prefetch_operator(self, op) -> None:
        """并发预取渲染一张干员卡要用到的全部图片（共享总超时预算）。"""
        if self._closed:
            return
        has_e2 = "e2" in (getattr(op, "elite", None) or {})
        jobs: list[Tuple] = [("portrait", (op.char_id, op.name, has_e2))]
        if has_e2:
            jobs.append(("bust_e2", (op.char_id, op.name)))
        for sk in op.skills:
            jobs.append(("icon", ("skill", sk.name)))
        for bs in op.base_skills:
            jobs.append(("icon", ("build_skill", bs.icon_id)))
        for mats in op.elite_materials.values():
            for m in mats:
                jobs.append(("icon", ("item", m.name)))
        for sk in op.skills:
            for stage in getattr(sk, "mastery_materials", []) or []:
                for m in stage:
                    jobs.append(("icon", ("item", m.name)))
        # 仅预取带升级数值的有效模组（跳过卡片不渲染的原始「XX证章」，避免每次白撞 3 次 404 耗时 4~7s）
        valid_mods = [
            m for m in (op.modules or [])
            if getattr(m, "stage_stats", None) and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        for mod in valid_mods:
            if getattr(mod, "name", ""):
                jobs.append(("icon", ("module", mod.name)))
            for group in mod.materials:
                for m in group:
                    jobs.append(("icon", ("item", m.name)))
        for lv in ("1", "2", "3"):
            jobs.append(("icon", ("mastery", lv)))

        seen = set()
        futs = []
        for meth, args in jobs:
            key = (meth, args)
            if key in seen:
                continue
            seen.add(key)
            fn = getattr(self, meth, self.icon)
            fut = self.submit(fn, *args)
            if fut is not None:
                futs.append(fut)
        if futs:
            _done, not_done = _futures_wait(futs, timeout=18.0)
            for f in not_done:
                f.cancel()

    def prefetch_avatars(self, names: Iterable[str]) -> None:
        """并发预取公招结果里的干员头像（共享总超时预算）。"""
        if self._closed:
            return
        futs = []
        for n in dict.fromkeys(names):
            if not n:
                continue
            fut = self.submit(self.avatar, n)
            if fut is not None:
                futs.append(fut)
        if futs:
            _done, not_done = _futures_wait(futs, timeout=12.0)
            for f in not_done:
                f.cancel()

    def close(self) -> None:
        with self._io_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                self._mem.clear()
                self._mem_pixels = 0
                self._missing.clear()
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self._pool.shutdown(wait=False)


_ASSET_CACHE: Dict[str, AssetStore] = {}
_STORE_LOCK = threading.Lock()


def get_store(cache_dir: str | None = None) -> AssetStore:
    key = os.path.abspath(cache_dir) if cache_dir else "__default__"
    with _STORE_LOCK:
        store = _ASSET_CACHE.get(key)
        if store is None or store._closed:
            store = AssetStore(cache_dir)
            _ASSET_CACHE[key] = store
        return store


def close_all_stores() -> None:
    """释放全部已缓存的 AssetStore 线程池与内存位图（供插件卸载或热重载前调用）。"""
    with _STORE_LOCK:
        stores = list(_ASSET_CACHE.values())
        _ASSET_CACHE.clear()
    for store in stores:
        try:
            store.close()
        except Exception:
            pass
