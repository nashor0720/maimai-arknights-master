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
from concurrent.futures import ThreadPoolExecutor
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
        workers: int = 8,
        max_mem: int = 128,
    ) -> None:
        self.cache_dir = os.fspath(cache_dir) if cache_dir else None
        if self.cache_dir:
            os.makedirs(self.cache_dir, exist_ok=True)
        self._max_mem = max(16, int(max_mem))
        self._mem: "OrderedDict[str, Image.Image]" = OrderedDict()
        self._lock = threading.Lock()
        self._missing: Dict[str, float] = {}
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ark-assets")

    # ------------------------------------------------------------ 磁盘缓存
    def _cache_file(self, key: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        safe = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, safe[:2], safe + ".png")

    def _load_disk(self, key: str) -> Optional[Image.Image]:
        path = self._cache_file(key)
        if path and os.path.exists(path):
            try:
                with Image.open(path) as im:
                    return im.convert("RGBA")
            except Exception:
                try:
                    os.remove(path)
                except OSError:
                    pass
        return None

    def _save_disk(self, key: str, img: Image.Image) -> None:
        path = self._cache_file(key)
        if not path:
            return
        tmp = f"{path}.tmp.{os.getpid()}.{time.time_ns()}"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            img.save(tmp, format="PNG")
            os.replace(tmp, path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    def _get(self, key: str, urls: Iterable[str], width: Optional[int]) -> Optional[Image.Image]:
        now = time.time()
        with self._lock:
            hit = self._mem.get(key)
            if hit is not None:
                self._mem.move_to_end(key)
                return hit
            miss_ts = self._missing.get(key)
            if miss_ts is not None:
                if now - miss_ts < self._MISSING_TTL:
                    return None
                self._missing.pop(key, None)
        img = self._load_disk(key)
        if img is None:
            for url in urls:
                try:
                    raw = net.fetch(url, timeout=40)
                    img = Image.open(io.BytesIO(raw))
                    img.load()
                    img = img.convert("RGBA")
                    self._save_disk(key, img)
                    break
                except Exception:
                    img = None
            if img is None:
                with self._lock:
                    self._missing[key] = time.time()
                return None
        with self._lock:
            self._mem[key] = img
            self._mem.move_to_end(key)
            while len(self._mem) > self._max_mem:
                self._mem.popitem(last=False)
        return img

    # ------------------------------------------------------------ 公共接口
    def portrait(self, char_id: str, name: str = "") -> Optional[Image.Image]:
        n = name or char_id
        key = f"portrait:hd:{n}"
        urls = []
        for elite in ("2", "1"):
            urls.append(media_path(PORTRAIT_TEMPLATE.format(name=n, elite=elite), 1280))
            urls.append(media_path(PORTRAIT_TEMPLATE.format(name=n, elite=elite), 900))
        if char_id:
            urls.append(f"{TORAPPU}/char_portrait/{char_id}_2.png")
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

    def avatar(self, name: str) -> Optional[Image.Image]:
        """公招结果用的方头像（``头像_<名>.png``）。"""
        if not name:
            return None
        return self._get(f"avatar:{name}", [media_path(AVATAR_TEMPLATE.format(name=name), 96)], None)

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
        """并发预取敌人头像与可选剧情立绘。"""
        futs = []
        if getattr(enemy, "name", ""):
            futs.append(self._pool.submit(self.enemy_avatar, enemy.name))
        if getattr(enemy, "portrait_file", ""):
            futs.append(self._pool.submit(self.thumb, enemy.portrait_file, 640))
        for f in futs:
            try:
                f.result(timeout=30)
            except Exception:
                pass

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

    def thumb(self, filename: str, width: int = 360) -> Optional[Image.Image]:
        """按 wiki 文件名取图（自动走缩略图，原图过大时也能拿到）。"""
        if not filename:
            return None
        name = filename.strip()
        if name.lower().startswith("文件:"):
            name = name[3:].strip()
        key = f"thumb:{width}:{name}"
        urls = [media_path(name, width), media_path(name, 240), media_path(name)]
        return self._get(key, urls, None)

    # ------------------------------------------------------------ 预热
    def prefetch_operator(self, op) -> None:
        """并发预取渲染一张干员卡要用到的全部图片。"""
        jobs: list[Tuple] = [("portrait", (op.char_id, op.name))]
        if "e2" in (getattr(op, "elite", None) or {}):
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
        for mod in op.modules:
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
            futs.append(self._pool.submit(fn, *args))
        for f in futs:
            try:
                f.result(timeout=60)
            except Exception:
                pass

    def prefetch_avatars(self, names: Iterable[str]) -> None:
        """并发预取公招结果里的干员头像。"""
        futs = [self._pool.submit(self.avatar, n) for n in dict.fromkeys(names) if n]
        for f in futs:
            try:
                f.result(timeout=30)
            except Exception:
                pass

    def close(self) -> None:
        self._pool.shutdown(wait=False)
        # 立绘是 RGBA 大图，长驻进程不清会持续占内存
        with self._lock:
            for img in self._mem.values():
                if img is not None:
                    try:
                        img.close()
                    except Exception:
                        pass
            self._mem.clear()
            self._missing.clear()


_ASSET_CACHE: Dict[str, AssetStore] = {}
_STORE_LOCK = threading.Lock()


def get_store(cache_dir: str | None = None) -> AssetStore:
    key = os.path.abspath(cache_dir) if cache_dir else "__default__"
    with _STORE_LOCK:
        store = _ASSET_CACHE.get(key)
        if store is None:
            store = AssetStore(cache_dir)
            _ASSET_CACHE[key] = store
        return store
