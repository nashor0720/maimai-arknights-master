"""图片资源抓取与本地缓存。

PRTS 的 ``media.prts.wiki`` 用标准 MediaWiki MD5 分片路径：

    https://media.prts.wiki/{md5[0]}/{md5[0:2]}/{文件名}
    https://media.prts.wiki/thumb/{md5[0]}/{md5[0:2]}/{文件名}/{宽}px-{文件名}

文件名里的空格要换成下划线。缩略图接口可以按需指定宽度，避免下载 8MB 的原图。
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from typing import Any, Dict, Iterable, Optional, Tuple

from PIL import Image

from . import net
from .render import Assets

_LOG = logging.getLogger(__name__)
# 单张远端/磁盘素材解码像素上限（32MP 足够覆盖 4096×4096 高清精二立绘，拦住 144MP+ 异常大图）
_MAX_ASSET_PIXELS = 32_000_000
_MAX_ASSET_DIM = 10_000
# 限制同时进入 PIL 像素解码的线程数，避免 14 路预取同时展开多张大图造成内存尖峰
_DECODE_SEM = threading.BoundedSemaphore(3)
_CANON_ASSET_NAME_RE = re.compile(r"^[0-9a-f]{40}\.(?:png|webp|jpg)$")
_CANON_ASSET_TMP_RE = re.compile(r"^[0-9a-f]{40}\.(?:png|webp|jpg)\.tmp\.")


def _safe_utf8(text: str) -> bytes:
    """孤立 UTF-16 代理字符安全转 UTF-8，避免 hashlib/URL 编码抛 UnicodeEncodeError。"""
    return str(text).encode("utf-8", errors="replace")


def _safe_norm_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _decode_image_bounded(src, mode: str) -> Image.Image:
    """解码前先校验像素与尺寸上限，并通过全局信号量抑制并发解码内存尖峰。"""
    with _DECODE_SEM:
        with Image.open(src) as loaded:
            w, h = loaded.size
            if w <= 0 or h <= 0 or w * h > _MAX_ASSET_PIXELS or max(w, h) > _MAX_ASSET_DIM:
                raise ValueError(f"素材尺寸超限：{w}x{h}")
            loaded.load()
            return loaded.convert(mode)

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
MODULE_DIRECT = TORAPPU + "/uniequip_img/{icon}.png"
MASTERY_TEMPLATE = "专精_{name}.png"
AVATAR_TEMPLATE = "头像_{name}.png"
ENEMY_AVATAR_TEMPLATE = "头像_敌人_{name}.png"
BUILD_SKILL_DIRECT = TORAPPU + "/build_skill_icon/{icon}.png"


def media_path(filename: str, width: Optional[int] = None) -> str:
    n = filename.replace(" ", "_")
    digest = hashlib.md5(_safe_utf8(n), usedforsecurity=False).hexdigest()
    quoted = urllib.parse.quote(_safe_utf8(n), safe="")
    if width is not None and not isinstance(width, bool) and int(width) > 0:
        return f"{MEDIA}/thumb/{digest[0]}/{digest[:2]}/{quoted}/{int(width)}px-{quoted}"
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
        self._missing: "OrderedDict[str, float]" = OrderedDict()
        self._touched_at: Dict[str, float] = {}
        self._inflight: Dict[str, threading.Event] = {}
        self._closed: bool = False
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ark-assets")
        self._disk_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ark-disk")

    _MISSING_MAX = 2048

    def _mark_missing_locked(self, key: str, now: float) -> None:
        self._missing[key] = now
        self._missing.move_to_end(key)
        while len(self._missing) > self._MISSING_MAX:
            self._missing.popitem(last=False)

    def submit(self, fn, *args, **kwargs):
        """线程安全地向内部图片预取池提交任务；store 已关闭或线程池已停机时返回 None 而不抛 RuntimeError。"""
        with self._lock:
            if self._closed:
                return None
            try:
                return self._pool.submit(fn, *args, **kwargs)
            except RuntimeError:
                return None

    _TOUCHED_MAX = 2048

    def _claim_disk_touch(self, key: str, min_interval: float = 86400.0) -> bool:
        """在持 ``_lock`` 时做节流登记并限制记录表体积；返回 True 时由调用方在锁外执行磁盘续命。"""
        now = time.time()
        last = self._touched_at.get(key, 0.0)
        if now - last < min_interval:
            return False
        self._touched_at[key] = now
        if len(self._touched_at) > self._TOUCHED_MAX:
            # 按最旧时间戳裁剪至一半，避免长驻进程字典无限增长
            keep = sorted(self._touched_at.items(), key=lambda kv: kv[1], reverse=True)[: self._TOUCHED_MAX // 2]
            self._touched_at = dict(keep)
        return True

    def _touch_disk_if_exists(self, path: Optional[str], min_interval: float = 86400.0) -> None:
        """锁外刷新磁盘缓存 mtime（内存命中时同样续命，避免热门海报/图片因长期内存命中而被磁盘清理淘汰）。"""
        if not path or self._closed:
            return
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
        safe = hashlib.sha1(_safe_utf8(key), usedforsecurity=False).hexdigest()
        return os.path.join(self.cache_dir, safe[:2], safe + ".png")

    def _poster_file(self, filename: str) -> Optional[str]:
        if not self.cache_dir or not filename:
            return None
        safe = hashlib.sha1(_safe_utf8(f"poster:{filename}"), usedforsecurity=False).hexdigest()
        ext = ".webp" if self._has_webp() else ".jpg"
        return os.path.join(self.cache_dir, "posters", safe + ext)

    def _remove_corrupt_disk(self, path: str) -> None:
        with self._io_lock:
            if self._closed:
                return
            try:
                if not os.path.islink(path):
                    os.remove(path)
            except OSError:
                pass

    def _load_disk(self, key: str) -> Optional[Image.Image]:
        path = self._cache_file(key)
        if path and os.path.exists(path):
            try:
                out = _decode_image_bounded(path, "RGBA")
                self._touch_mtime(path)
                return out
            except (PermissionError, FileNotFoundError):
                return None
            except Exception:
                self._remove_corrupt_disk(path)
        return None

    def _save_disk(self, key: str, img: Image.Image) -> None:
        if self._closed:
            return
        path = self._cache_file(key)
        if not path:
            return
        img_copy: Optional[Image.Image] = None
        try:
            img_copy = img.copy()
            buf = io.BytesIO()
            img_copy.save(buf, format="PNG", compress_level=1)
            payload = buf.getvalue()
        except Exception:
            return
        finally:
            if img_copy is not None:
                try:
                    img_copy.close()
                except Exception:
                    pass
        self._write_bytes_atomic(path, payload)

    def _save_disk_async(self, key: str, raw: bytes, img: Image.Image) -> None:
        """在后台磁盘池异步落盘，拷贝独立 Image 副本避免与渲染/卸载线程竞争。"""
        if self._closed:
            return
        path = self._cache_file(key)
        if not path:
            return
        is_png = raw[:8] == b"\x89PNG\r\n\x1a\n"
        img_copy: Optional[Image.Image] = None
        if not is_png:
            try:
                img_copy = img.copy()
            except Exception:
                return

        def _write() -> None:
            try:
                if self._closed:
                    return
                if is_png:
                    self._write_bytes_atomic(path, raw)
                    return
                if img_copy is None:
                    return
                try:
                    buf = io.BytesIO()
                    img_copy.save(buf, format="PNG", compress_level=1)
                    payload = buf.getvalue()
                except Exception:
                    return
                self._write_bytes_atomic(path, payload)
            finally:
                if img_copy is not None:
                    try:
                        img_copy.close()
                    except Exception:
                        pass

        with self._lock:
            if self._closed:
                if img_copy is not None:
                    try:
                        img_copy.close()
                    except Exception:
                        pass
                return
            try:
                self._disk_pool.submit(_write)
            except RuntimeError:
                if img_copy is not None:
                    try:
                        img_copy.close()
                    except Exception:
                        pass

    def _save_poster_disk(self, path: str, img: Image.Image, *, close_img: bool = False) -> None:
        try:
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
        finally:
            if close_img:
                try:
                    img.close()
                except Exception:
                    pass

    def _save_poster_disk_async(self, path: str, img: Image.Image) -> None:
        """后台异步编码并落盘高画质海报（持有独立副本），不阻塞首屏返回且零数据竞争。"""
        if self._closed or not path:
            return
        try:
            img_copy = img.copy()
        except Exception:
            return
        with self._lock:
            if self._closed:
                try:
                    img_copy.close()
                except Exception:
                    pass
                return
            try:
                self._disk_pool.submit(self._save_poster_disk, path, img_copy, close_img=True)
            except RuntimeError:
                try:
                    img_copy.close()
                except Exception:
                    pass

    def _write_bytes_atomic(self, path: str, payload: bytes) -> None:
        with self._io_lock:
            if self._closed:
                return
            nonce = f"{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.{os.urandom(3).hex()}"
            tmp = f"{path}.tmp.{nonce}"
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(tmp, "wb") as fh:
                    fh.write(payload)
                net.atomic_replace(tmp, path)
            except Exception as exc:
                _LOG.warning("素材缓存写入失败（%s）：%s", os.path.basename(path), exc)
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
        crop_alpha: bool = False,
    ) -> Optional[Image.Image]:
        now = time.time()
        hit: Optional[Image.Image] = None
        touch_path: Optional[str] = None
        wait_ev: Optional[threading.Event] = None
        owner_ev: Optional[threading.Event] = None
        with self._lock:
            if self._closed:
                return None
            hit = self._mem.get(key)
            if hit is not None:
                self._mem.move_to_end(key)
                if self._claim_disk_touch(key):
                    touch_path = self._cache_file(key)
            else:
                miss_ts = self._missing.get(key)
                if miss_ts is not None:
                    if now - miss_ts < self._MISSING_TTL:
                        return None
                    self._missing.pop(key, None)
                if allow_network:
                    existing = self._inflight.get(key)
                    if existing is not None:
                        wait_ev = existing
                    else:
                        owner_ev = threading.Event()
                        self._inflight[key] = owner_ev
        if hit is not None:
            if touch_path:
                self._touch_disk_if_exists(touch_path)
            return hit

        if wait_ev is not None:
            wait_ev.wait(timeout=14.0)
            with self._lock:
                if self._closed:
                    return None
                hit2 = self._mem.get(key)
                if hit2 is not None:
                    self._mem.move_to_end(key)
                    return hit2
                miss_ts = self._missing.get(key)
                if miss_ts is not None and time.time() - miss_ts < self._MISSING_TTL:
                    return None
            # 若前序未命中内存（极罕见），兜底读盘一次
            img_disk = self._load_disk(key)
            if img_disk is not None:
                if crop_alpha:
                    img_disk = _crop_alpha(img_disk)
                return img_disk
            return None

        try:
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
                        img = _decode_image_bounded(io.BytesIO(raw), "RGBA")
                        if self._closed:
                            img.close()
                            return None
                        self._save_disk_async(key, raw, img)
                        break
                    except Exception:
                        img = None
                if img is None:
                    with self._lock:
                        if not self._closed:
                            self._mark_missing_locked(key, time.time())
                    return None
            if crop_alpha:
                img = _crop_alpha(img)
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
        finally:
            if owner_ev is not None:
                with self._lock:
                    if self._inflight.get(key) is owner_ev:
                        self._inflight.pop(key, None)
                owner_ev.set()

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
            # 优先拉 900px（对 500×336 立绘槽位清晰度近乎无损，体积减半、下载耗时 1.2s → 0.4s），回退 1280px
            urls.append(media_path(PORTRAIT_TEMPLATE.format(name=n, elite=elite), 900))
            urls.append(media_path(PORTRAIT_TEMPLATE.format(name=n, elite=elite), 1280))
        if char_id and has_e2 is not False:
            cid_q = urllib.parse.quote(_safe_utf8(char_id), safe="")
            urls.append(f"{TORAPPU}/char_portrait/{cid_q}_2.png")
        elif char_id:
            cid_q = urllib.parse.quote(_safe_utf8(char_id), safe="")
            urls.append(f"{TORAPPU}/char_portrait/{cid_q}_1.png")
        return self._get(key, urls, 900, crop_alpha=True)

    def bust_e2(self, char_id: str, name: str = "") -> Optional[Image.Image]:
        """精二官方半身像（``半身像_<名>_2.png``，180×360），用于定位大尺寸精二立绘中的角色主体坐标。"""
        n = name or char_id
        if not n:
            return None
        key = f"bust_e2:{n}"
        urls = [media_path(BUST_E2_TEMPLATE.format(name=n))]
        if char_id:
            cid_q = urllib.parse.quote(_safe_utf8(char_id), safe="")
            urls.append(f"{TORAPPU}/char_portrait/{cid_q}_2.png")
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
        """敌人头像（``头像_敌人_<名>.png``，原图本身约 100px，优先直接取原图避免缩略图超宽 400）。"""
        if not name:
            return None
        return self._get(
            f"enemy_avatar:{name}",
            [
                media_path(ENEMY_AVATAR_TEMPLATE.format(name=name)),
                media_path(ENEMY_AVATAR_TEMPLATE.format(name=name), 120),
            ],
            None,
        )

    def prefetch_enemy(self, enemy) -> None:
        """并发预取敌人头像与可选剧情立绘（共享总超时，超时主动取消未完成任务）。"""
        if self._closed:
            return
        futs = []
        if getattr(enemy, "name", ""):
            fut = self.submit(self.enemy_avatar, enemy.name)
            if fut is not None:
                futs.append(fut)
        if getattr(enemy, "portrait_file", ""):
            fut = self.submit(self.thumb, enemy.portrait_file, 640)
            if fut is not None:
                futs.append(fut)
        if futs:
            _done, not_done = _futures_wait(futs, timeout=14.0)
            for f in not_done:
                f.cancel()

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
            urls = [BUILD_SKILL_DIRECT.format(icon=urllib.parse.quote(_safe_utf8(name.strip()), safe=""))]
        elif kind == "branch":
            urls = [media_path(BRANCH_TEMPLATE.format(name=name), 110)]
        elif kind == "module_id":
            clean_id = name.strip()
            if clean_id.lower().endswith(".png"):
                clean_id = clean_id[:-4]
            if not clean_id:
                return None
            key = f"module_id:{clean_id}"
            urls = [MODULE_DIRECT.format(icon=urllib.parse.quote(_safe_utf8(clean_id), safe=""))]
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
        name = self._normalize_filename(filename)
        if not name:
            return None
        try:
            w = 360 if isinstance(width, bool) else int(width)
        except (TypeError, ValueError):
            w = 360
        if w <= 0:
            w = 360
        w = min(4096, w)
        key = f"thumb:{w}:{name}"
        urls = [media_path(name, w), media_path(name), media_path(name, 240)]
        return self._get(key, urls, None, allow_network=allow_network)

    @staticmethod
    def _normalize_filename(filename: str) -> str:
        name = (filename or "").strip()
        low = name.lower()
        if low.startswith("文件:"):
            name = name[3:].strip()
        elif low.startswith("file:"):
            name = name[5:].strip()
        if (
            not name
            or len(name) > 200
            or "/" in name
            or "\\" in name
            or ".." in name
            or any(ord(ch) < 32 for ch in name)
        ):
            return ""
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
        hit: Optional[Image.Image] = None
        touch_path: Optional[str] = None
        wait_ev: Optional[threading.Event] = None
        owner_ev: Optional[threading.Event] = None
        with self._lock:
            if self._closed:
                return None
            hit = self._mem.get(key)
            if hit is not None:
                self._mem.move_to_end(key)
                if self._claim_disk_touch(key):
                    touch_path = self._poster_file(name)
            else:
                miss_ts = self._missing.get(key)
                if miss_ts is not None:
                    if now - miss_ts < self._MISSING_TTL:
                        return None
                    self._missing.pop(key, None)
                if allow_network:
                    existing = self._inflight.get(key)
                    if existing is not None:
                        wait_ev = existing
                    else:
                        owner_ev = threading.Event()
                        self._inflight[key] = owner_ev
        if hit is not None:
            if touch_path:
                self._touch_disk_if_exists(touch_path)
            return hit

        path = self._poster_file(name)
        if wait_ev is not None:
            wait_ev.wait(timeout=14.0)
            with self._lock:
                if self._closed:
                    return None
                hit2 = self._mem.get(key)
                if hit2 is not None:
                    self._mem.move_to_end(key)
                    return hit2
                miss_ts = self._missing.get(key)
                if miss_ts is not None and time.time() - miss_ts < self._MISSING_TTL:
                    return None
            if path and os.path.exists(path):
                try:
                    return _decode_image_bounded(path, "RGB")
                except Exception:
                    return None
            return None

        try:
            img: Optional[Image.Image] = None
            if path and os.path.exists(path):
                try:
                    img = _decode_image_bounded(path, "RGB")
                    self._touch_mtime(path)
                except (PermissionError, FileNotFoundError):
                    img = None
                except Exception:
                    img = None
                    self._remove_corrupt_disk(path)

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
                        img = _decode_image_bounded(io.BytesIO(raw), "RGB")
                        if self._closed:
                            img.close()
                            return None
                        if path:
                            self._save_poster_disk_async(path, img)
                        break
                    except Exception:
                        img = None
                if img is None:
                    with self._lock:
                        if not self._closed:
                            self._mark_missing_locked(key, time.time())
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
        finally:
            if owner_ev is not None:
                with self._lock:
                    if self._inflight.get(key) is owner_ev:
                        self._inflight.pop(key, None)
                owner_ev.set()

    def prune_disk(
        self,
        active_posters: Optional[Iterable[str]] = None,
        *,
        poster_ttl_days: int = 30,
        asset_ttl_days: int = 90,
        max_assets_mb: int = 300,
    ) -> Dict[str, int]:
        """清理过期海报、长期未访问图片与遗留临时文件，并按图片资源总容量上限（``max_assets_mb``，仅计 ``posters/`` 与 ``00~ff`` 图片分桶；JSON 数据缓存由 ``prts.prune_cache`` / ``calendar.prune_cache`` 独立管理）做 LRU 兜底。"""
        if not self.cache_dir or os.path.islink(self.cache_dir) or not os.path.isdir(self.cache_dir):
            return {"removed_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}

        try:
            real_root = _safe_norm_path(self.cache_dir)
        except OSError:
            return {"removed_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}

        def _inside_root(target: str) -> bool:
            try:
                real_t = _safe_norm_path(target)
                return os.path.commonpath([real_root, real_t]) == real_root
            except (OSError, ValueError):
                return False

        def _safe_unlink(target: str) -> bool:
            if not _inside_root(target):
                return False
            with self._io_lock:
                if self._closed:
                    return False
                try:
                    if os.path.islink(target):
                        return False
                    os.remove(target)
                    return True
                except OSError:
                    return False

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
                protected_paths.add(_safe_norm_path(p))

        removed_files = 0
        freed_bytes = 0
        # (mtime, size, abs_path, is_protected)
        survivors: list[Tuple[float, int, str, bool]] = []

        def _scan_dir(folder: str, cutoff: float) -> None:
            nonlocal removed_files, freed_bytes
            if os.path.islink(folder) or not os.path.isdir(folder) or not _inside_root(folder):
                return
            try:
                entries = list(os.scandir(folder))
            except OSError:
                return
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                abs_p = os.path.abspath(entry.path)
                if not _inside_root(abs_p):
                    continue
                low_name = entry.name.lower()
                # 仅操作规范 SHA-1 缓存文件或对应的 .tmp. 临时文件，绝不越界删除用户文件
                if _CANON_ASSET_TMP_RE.match(low_name):
                    if st.st_mtime < tmp_cutoff and _safe_unlink(abs_p):
                        removed_files += 1
                        freed_bytes += st.st_size
                    continue
                if not _CANON_ASSET_NAME_RE.match(low_name):
                    continue
                is_prot = _safe_norm_path(abs_p) in protected_paths
                if not is_prot and st.st_mtime < cutoff:
                    if _safe_unlink(abs_p):
                        removed_files += 1
                        freed_bytes += st.st_size
                        continue
                survivors.append((st.st_mtime, st.st_size, abs_p, is_prot))

        # 1) 独立海报目录：按 poster_ttl_days（默认 30 天）自动淘汰已过季的活动/卡池海报
        _scan_dir(os.path.join(self.cache_dir, "posters"), poster_cutoff)

        # 2) 常规图片分桶目录（严格仅扫描非符号链接的两位十六进制目录 00~ff，绝不碰 prts/calendar 等数据目录）
        try:
            top_entries = list(os.scandir(self.cache_dir))
        except OSError:
            top_entries = []
        for entry in top_entries:
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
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
                if _safe_unlink(abs_p):
                    removed_files += 1
                    freed_bytes += size
                    total_bytes -= size
                    remaining_files -= 1

        return {
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "remaining_files": remaining_files,
            "remaining_bytes": max(0, total_bytes),
        }

    # ------------------------------------------------------------ 预热
    def _run_prefetch_jobs(
        self,
        jobs: list[Tuple],
        *,
        e2_focus_op: Any = None,
        timeout: float = 18.0,
    ) -> None:
        """并发执行一批素材预取；若指定 ``e2_focus_op``，在立绘与半身像到位瞬间顺手并发计算焦点坐标。"""
        if self._closed or not jobs:
            return
        seen = set()
        futs = []
        fut_portrait = None
        fut_bust = None
        for meth, args in jobs:
            key = (meth, args)
            if key in seen:
                continue
            seen.add(key)
            fn = getattr(self, meth, self.icon)
            fut = self.submit(fn, *args)
            if fut is not None:
                futs.append(fut)
                if meth == "portrait" and fut_portrait is None:
                    fut_portrait = fut
                elif meth == "bust_e2" and fut_bust is None:
                    fut_bust = fut

        focus_futs: list = []
        if e2_focus_op is not None and fut_portrait is not None and fut_bust is not None:
            pair_lock = threading.Lock()
            pair_state: Dict[str, Any] = {"portrait": None, "bust": None, "count": 0}
            cache_key = getattr(e2_focus_op, "char_id", "") or getattr(e2_focus_op, "name", "")

            def _compute_focus(p_img: Image.Image, b_img: Image.Image) -> None:
                try:
                    from .render import _locate_e2_focus

                    _locate_e2_focus(p_img, b_img, cache_key=cache_key, cache_dir=self.cache_dir)
                except Exception:
                    pass

            def _on_pair(slot: str, done_fut) -> None:
                if self._closed or done_fut.cancelled():
                    return
                try:
                    res = done_fut.result()
                except Exception:
                    return
                with pair_lock:
                    pair_state[slot] = res
                    pair_state["count"] += 1
                    if (
                        pair_state["count"] == 2
                        and pair_state["portrait"] is not None
                        and pair_state["bust"] is not None
                    ):
                        ff = self.submit(_compute_focus, pair_state["portrait"], pair_state["bust"])
                        if ff is not None:
                            focus_futs.append(ff)

            fut_portrait.add_done_callback(lambda f: _on_pair("portrait", f))
            fut_bust.add_done_callback(lambda f: _on_pair("bust", f))

        if futs:
            t0 = time.monotonic()
            _done, not_done = _futures_wait(futs, timeout=timeout)
            for f in not_done:
                f.cancel()
            if e2_focus_op is not None and fut_portrait is not None and fut_bust is not None:
                with pair_lock:
                    pending_focus = list(focus_futs)
                if pending_focus:
                    rem = max(0.2, min(2.0, timeout - (time.monotonic() - t0)))
                    _futures_wait(pending_focus, timeout=rem)

    @staticmethod
    def _module_icon_job(mod) -> Optional[Tuple]:
        """优先使用 PRTS 模板提供的 Torappu 模组图标 ID（uniequip_xxx），缺省时回落中文文件名。"""
        icon_id = str(getattr(mod, "icon", "") or "").strip()
        if icon_id:
            return ("icon", ("module_id", icon_id))
        mod_name = str(getattr(mod, "name", "") or "").strip()
        if mod_name:
            return ("icon", ("module", mod_name))
        return None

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
        # 仅预取带升级数值的有效模组（跳过卡片不渲染的原始「XX证章」）
        valid_mods = [
            m for m in (op.modules or [])
            if getattr(m, "stage_stats", None) and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        for mod in valid_mods:
            mjob = self._module_icon_job(mod)
            if mjob is not None:
                jobs.append(mjob)
            for group in mod.materials:
                for m in group:
                    jobs.append(("icon", ("item", m.name)))
        for lv in ("1", "2", "3"):
            jobs.append(("icon", ("mastery", lv)))
        self._run_prefetch_jobs(jobs, e2_focus_op=op if has_e2 else None, timeout=18.0)

    def prefetch_skill(self, op, skill_index: Optional[int] = None) -> None:
        """按需预取技能专卡素材（跳过未选中的技能、基建技能、精英化与模组图标）。"""
        if self._closed:
            return
        has_e2 = "e2" in (getattr(op, "elite", None) or {})
        jobs: list[Tuple] = [("portrait", (op.char_id, op.name, has_e2))]
        if has_e2:
            jobs.append(("bust_e2", (op.char_id, op.name)))
        skills = getattr(op, "skills", None) or []
        if skill_index is not None and 0 <= skill_index < len(skills):
            selected = [skills[skill_index]]
        else:
            selected = list(skills)
        for sk in selected:
            jobs.append(("icon", ("skill", sk.name)))
            for stage in getattr(sk, "mastery_materials", []) or []:
                for m in stage:
                    jobs.append(("icon", ("item", m.name)))
        self._run_prefetch_jobs(jobs, e2_focus_op=op if has_e2 else None, timeout=14.0)

    def prefetch_module(self, op, module_index: Optional[int] = None) -> None:
        """按需预取模组专卡素材（跳过技能、基建与精英化图标）。"""
        if self._closed:
            return
        has_e2 = "e2" in (getattr(op, "elite", None) or {})
        jobs: list[Tuple] = [("portrait", (op.char_id, op.name, has_e2))]
        if has_e2:
            jobs.append(("bust_e2", (op.char_id, op.name)))
        valid_mods = [
            m for m in (getattr(op, "modules", None) or [])
            if getattr(m, "stage_stats", None) and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        if module_index is not None and 0 <= module_index < len(valid_mods):
            selected = [valid_mods[module_index]]
        else:
            selected = valid_mods
        for mod in selected:
            mjob = self._module_icon_job(mod)
            if mjob is not None:
                jobs.append(mjob)
            for group in getattr(mod, "materials", None) or []:
                for m in group:
                    jobs.append(("icon", ("item", m.name)))
        self._run_prefetch_jobs(jobs, e2_focus_op=op if has_e2 else None, timeout=14.0)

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
                self._touched_at.clear()
                inflight = list(self._inflight.values())
                self._inflight.clear()
        for ev in inflight:
            ev.set()
        for pool in (self._pool, self._disk_pool):
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=False)


_ASSET_CACHE: Dict[str, AssetStore] = {}
_STORE_LOCK = threading.Lock()
_STORES_CLOSED = False


def _store_key(cache_dir: str | os.PathLike | None = None) -> str:
    if not cache_dir:
        return "__default__"
    return _safe_norm_path(os.fspath(cache_dir))


def peek_store(cache_dir: str | None = None) -> Optional[AssetStore]:
    """只读查看已注册的 AssetStore，绝不按需新建或复活已关闭实例。"""
    key = _store_key(cache_dir)
    with _STORE_LOCK:
        return _ASSET_CACHE.get(key)


def reopen_stores() -> None:
    """允许在插件加载/重载后重新按需创建 AssetStore。"""
    global _STORES_CLOSED
    with _STORE_LOCK:
        _STORES_CLOSED = False


def get_store(cache_dir: str | None = None) -> AssetStore:
    key = _store_key(cache_dir)
    with _STORE_LOCK:
        if _STORES_CLOSED:
            raise RuntimeError("AssetStore 资源池已关闭，拒绝在卸载阶段重建")
        store = _ASSET_CACHE.get(key)
        if store is None or store._closed:
            store = AssetStore(cache_dir)
            _ASSET_CACHE[key] = store
        return store


_STORE_USERS: Dict[str, int] = {}


def retain_directory(cache_dir):
    key = _store_key(cache_dir)
    with _STORE_LOCK:
        _STORE_USERS[key] = _STORE_USERS.get(key, 0) + 1
    return key


def release_directory(key, *, retire=False):
    with _STORE_LOCK:
        users = _STORE_USERS.get(key, 0)
        if users > 1:
            _STORE_USERS[key] = users - 1
            return
        _STORE_USERS.pop(key, None)
        store = _ASSET_CACHE.pop(key, None) if retire else None
    if store is not None:
        store.close()


def close_all_stores() -> None:
    """释放全部已缓存的 AssetStore 线程池与内存位图，并置关闭哨兵防止卸载竞态复活。"""
    global _STORES_CLOSED
    with _STORE_LOCK:
        _STORES_CLOSED = True
        stores = list(_ASSET_CACHE.values())
        _ASSET_CACHE.clear()
    for store in stores:
        try:
            store.close()
        except Exception:
            pass
