"""对插件暴露的高层 API。

插件层（``plugin.py``）只负责协议与消息收发，所有「查什么、怎么算、怎么排版」都在这里：

* :meth:`ArkService.operator_card` —— 干员数值卡（PNG bytes）
* :meth:`ArkService.drop`         —— 企鹅物流：材料最佳刷取关卡（综合效率）
* :meth:`ArkService.drop_card`    —— 材料刷取综合效率推荐图（PNG bytes）
* :meth:`ArkService.efficiency`   —— 一图流：关卡性价比排行 / 单关效率
* :meth:`ArkService.recruit`      —— 公开招募保底推算
* :meth:`ArkService.recruit_scan_card` —— 公招截图识图 + 组合可能性图
* :meth:`ArkService.calendar_card` —— 版本日历（活动 + 卡池）
* :meth:`ArkService.sync`         —— 预热/刷新各数据源缓存
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .assets import AssetStore, get_store, peek_store, retain_directory, release_directory

_LOG = logging.getLogger(__name__)
from .bilibili import BilibiliClient, BiliVideo, format_guide_caption, match_guide_video
from .calendar import Calendar
from .calendar_render import render_calendar
from .calendar_render import to_png_bytes as calendar_png_bytes
from .drop_render import DropRow, build_rows, fmt_times, render_drop
from .drop_render import to_png_bytes as drop_png_bytes
from .drops import Penguin
from .enemy_render import render_enemy
from .enemy_render import to_png_bytes as enemy_png_bytes
from .guide_render import render_guide
from .guide_render import to_png_bytes as guide_png_bytes
from .prts import Prts, PrtsError
from .recruit import Recruit
from .render import render_module_card, render_operator, render_skill_card, to_png_bytes
from .yituliu import Yituliu


def _has_webp() -> bool:
    try:
        from PIL import features as _pil_features

        return bool(_pil_features.check("webp"))
    except Exception:
        return False


_WEBP_SUPPORTED = _has_webp()

# 一图流等第三方接口在新活动刚开时常把 zoneName 填成占位文案，需识别并优先采用企鹅物流真实章节/活动名
_PLACEHOLDER_ZONE_EXACT = frozenset({
    "新活动",
    "新活动关卡",
    "活动关卡",
    "新章节",
    "新关卡",
    "未知",
    "未知活动",
    "未知章节",
    "未知关卡",
    "待定",
    "tbd",
    "todo",
    "unknown",
    "new_event",
    "none",
    "null",
})
_PLACEHOLDER_ZONE_RE = re.compile(r"^(?:新|未知|未命名|临时|待定)(?:活动|章节|关卡)", re.I)


def _is_placeholder_zone_name(name: Any, zone_id: str = "") -> bool:
    clean = str(name or "").strip()
    if not clean:
        return True
    low = clean.lower()
    if zone_id and low == str(zone_id).strip().lower():
        return True
    if low in _PLACEHOLDER_ZONE_EXACT:
        return True
    return bool(_PLACEHOLDER_ZONE_RE.match(clean))


def _webui_data_url(
    img: Any,
    attempts: Sequence[Tuple[int, int]] = ((640, 82), (520, 76), (420, 70), (320, 62)),
    max_chars: int = 34000,
) -> str:
    """把图片压成高画质 WebP（不支持时降级 JPEG）data URL，供自定义 WebUI 页面内联展示。"""
    from io import BytesIO
    from PIL import Image as _PILImage

    resamp = getattr(getattr(_PILImage, "Resampling", _PILImage), "LANCZOS", _PILImage.BICUBIC)
    fmt = "WEBP" if _WEBP_SUPPORTED else "JPEG"
    mime = "image/webp" if _WEBP_SUPPORTED else "image/jpeg"
    prefix = f"data:{mime};base64,"
    for width, quality in attempts:
        small = None
        rgb = None
        try:
            if img.width > width:
                h = max(1, int(round(img.height * width / img.width)))
                small = img.resize((width, h), resamp)
            else:
                # 永远持有独立副本再调用 save()，防止与 AssetStore 后台编码或其他线程竞争 encoderinfo
                small = img.copy()
            buf = BytesIO()
            rgb = small if small.mode == "RGB" else small.convert("RGB")
            if fmt == "WEBP":
                rgb.save(buf, "WEBP", quality=quality, method=4)
            else:
                rgb.save(buf, "JPEG", quality=quality, optimize=True)
            data = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            continue
        finally:
            if rgb is not None and rgb is not small:
                try:
                    rgb.close()
                except Exception:
                    pass
            if small is not None:
                try:
                    small.close()
                except Exception:
                    pass
        if len(data) + len(prefix) <= max_chars:
            return prefix + data
    return ""


@dataclass
class ServiceConfig:
    cache_dir: str = "cache"
    prts_ttl: float = 7 * 86400
    drops_ttl: float = 6 * 3600
    yituliu_ttl: float = 12 * 3600
    sample_size: int = 300
    min_samples: int = 30
    include_event_stages: bool = True   # 默认把当期活动关卡也算进推荐
    phase_opened_days: int = 3
    phase_upcoming_days: int = 30
    permanent_recent_days: int = 7
    recent_ended_days: int = 14
    poster_cache_days: int = 30
    asset_cache_days: int = 90
    log_queries: bool = False


class ArkService:
    _STAGE_WAIT_TIMEOUT: float = 8.0
    _STAGE_COLD_WAIT_TIMEOUT: float = 18.0
    _DROP_PREFETCH_BUDGET: float = 18.0
    _SYNC_TOTAL_BUDGET: float = 300.0
    _CARD_CACHE_MAX_ITEMS: int = 24
    _CARD_CACHE_MAX_BYTES: int = 20 * 1024 * 1024
    _CARD_CACHE_TTL: float = 900.0

    def __init__(self, config: ServiceConfig) -> None:
        self.config = config
        self.prts = Prts(config.cache_dir, ttl=config.prts_ttl)
        self._penguin: Optional[Penguin] = None
        self._yituliu: Optional[Yituliu] = None
        self._recruit: Optional[Recruit] = None
        self._calendar: Optional[Calendar] = None
        self._bilibili: Optional[BilibiliClient] = None
        self._stage_cache: Optional[List[Dict[str, Any]]] = None
        self._stage_cache_ts: float = 0.0
        self._stage_inflight: Optional[Dict[str, Any]] = None
        self._stage_gen: int = 0
        self._sk_mod_sig: Optional[Tuple[int, int]] = None
        self._sk_mod_files: Dict[str, Tuple[int, int, str, Tuple[str, ...], Tuple[str, ...]]] = {}
        self._sk_mod_cache: Tuple[Dict[str, str], Dict[str, str]] = ({}, {})
        self._allowed_img_cache: Tuple[float, set[str]] = (0.0, set())
        self._cal_card_cache: Tuple[str, float, bytes] = ("", 0.0, b"")
        self._card_cache: "OrderedDict[str, Tuple[float, bytes, str]]" = OrderedDict()
        self._card_cache_bytes: int = 0
        self._webui_pool: Optional[ThreadPoolExecutor] = None
        self._closed: bool = False
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._directory_key = retain_directory(config.cache_dir)

    @staticmethod
    def _card_fingerprint(obj: Any) -> str:
        """为已解析数据对象计算稳定的短内容指纹（数据变更即自动失效）。"""
        try:
            if is_dataclass(obj) and not isinstance(obj, type):
                payload = json.dumps(asdict(obj), sort_keys=True, ensure_ascii=False, default=str)
            else:
                payload = repr(obj)
        except Exception:
            payload = repr(obj)
        return hashlib.sha1(payload.encode("utf-8", errors="ignore"), usedforsecurity=False).hexdigest()[:16]

    def _card_cache_get(self, key: str) -> Optional[Tuple[bytes, str]]:
        """读取纯内存有界成品卡片缓存；命中刷新 LRU 顺序，过期自动淘汰。"""
        now = time.monotonic()
        with self._lock:
            hit = self._card_cache.get(key)
            if hit is None:
                return None
            ts, png, summary = hit
            if now - ts > self._CARD_CACHE_TTL:
                self._card_cache.pop(key, None)
                self._card_cache_bytes = max(0, self._card_cache_bytes - len(png))
                return None
            self._card_cache.move_to_end(key)
            return png, summary

    def _card_cache_put(self, key: str, png: bytes, summary: str = "") -> None:
        """写入纯内存有界成品卡片缓存（零磁盘写入，超条目或超 20 MiB 自动 LRU 淘汰）。"""
        if not png or len(png) > self._CARD_CACHE_MAX_BYTES // 2:
            return
        now = time.monotonic()
        with self._lock:
            if self._closed:
                return
            old = self._card_cache.pop(key, None)
            if old is not None:
                self._card_cache_bytes = max(0, self._card_cache_bytes - len(old[1]))
            self._card_cache[key] = (now, png, summary)
            self._card_cache.move_to_end(key)
            self._card_cache_bytes += len(png)
            while (
                len(self._card_cache) > self._CARD_CACHE_MAX_ITEMS
                or self._card_cache_bytes > self._CARD_CACHE_MAX_BYTES
            ):
                _k, (_ts, old_png, _sum) = self._card_cache.popitem(last=False)
                self._card_cache_bytes = max(0, self._card_cache_bytes - len(old_png))

    def _card_cache_clear(self) -> None:
        with self._lock:
            self._card_cache.clear()
            self._card_cache_bytes = 0

    def _store_is_closed(self) -> bool:
        """只读检测共享 AssetStore 是否已关闭（绝不触发新建/复活）。"""
        st = peek_store(self.config.cache_dir)
        return bool(st is not None and st._closed)

    def _webui_submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any):
        """使用独立有界 WebUI 预取池提交任务（max_workers=4），避免 WebUI 首开打满聊天侧 AssetStore 共享池。"""
        with self._lock:
            if self._closed or self._store_is_closed():
                return None
            if self._webui_pool is None:
                self._webui_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ark-webui-pre")
            pool = self._webui_pool

        def _guarded() -> Any:
            if self._closed or self._store_is_closed():
                return None
            return fn(*args, **kwargs)

        try:
            return pool.submit(_guarded)
        except RuntimeError:
            return None

    @property
    def store(self) -> AssetStore:
        """惰性获取当前缓存目录对应的共享 AssetStore；当前 ArkService 已关闭时严禁复活新实例。"""
        if self._closed:
            raise RuntimeError("ArkService 已关闭，禁止重新获取共享 AssetStore")
        return get_store(self.config.cache_dir)

    def close(self, *, close_store: bool = False, retire: bool = False) -> None:
        """释放自有内存缓存（PRTS / 掉落计算缓存）。

        默认不关闭全局共享的 ``AssetStore``（避免 ``on_config_update`` 重建 service 时
        把在途渲染或新实例绑定的共享 store 误置为 ``_closed=True``）；共享 store 的释放
        由插件卸载 / 热重载前的 ``close_all_stores()`` 统一负责。
        """
        with self._lock:
            directory, self._directory_key = self._directory_key, None
        if directory is not None:
            release_directory(directory, retire=retire)
        if close_store:
            try:
                st = peek_store(self.config.cache_dir)
                if st is not None:
                    st.close()
            except Exception:
                pass
        try:
            self.prts.clear_memory()
        except Exception:
            pass
        webui_pool: Optional[ThreadPoolExecutor] = None
        inflight_stage: Optional[Dict[str, Any]] = None
        with self._lock:
            self._closed = True
            self._penguin = None
            self._yituliu = None
            self._recruit = None
            self._calendar = None
            self._bilibili = None
            self._stage_gen += 1
            self._stage_cache = None
            self._stage_cache_ts = 0.0
            inflight_stage = self._stage_inflight
            self._stage_inflight = None
            self._allowed_img_cache = (0.0, set())
            self._sk_mod_sig = None
            self._sk_mod_files.clear()
            self._sk_mod_cache = ({}, {})
            self._cal_card_cache = ("", 0.0, b"")
            self._card_cache.clear()
            self._card_cache_bytes = 0
            webui_pool = self._webui_pool
            self._webui_pool = None
        if inflight_stage is not None:
            inflight_stage["ev"].set()
        if webui_pool is not None:
            try:
                webui_pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                webui_pool.shutdown(wait=False)

    # ------------------------------------------------------------ 懒加载
    @property
    def penguin(self) -> Penguin:
        if self._closed:
            raise RuntimeError("ArkService 已关闭，禁止重新初始化企鹅物流客户端")
        if self._penguin is None:
            with self._lock:
                if self._closed:
                    raise RuntimeError("ArkService 已关闭，禁止重新初始化企鹅物流客户端")
                if self._penguin is None:
                    self._penguin = Penguin(self.config.cache_dir, ttl=self.config.drops_ttl)
        return self._penguin

    @property
    def yituliu(self) -> Yituliu:
        if self._closed:
            raise RuntimeError("ArkService 已关闭，禁止重新初始化一图流客户端")
        if self._yituliu is None:
            with self._lock:
                if self._closed:
                    raise RuntimeError("ArkService 已关闭，禁止重新初始化一图流客户端")
                if self._yituliu is None:
                    self._yituliu = Yituliu(self.config.cache_dir, ttl=self.config.yituliu_ttl)
        return self._yituliu

    @property
    def recruit(self) -> Recruit:
        if self._closed:
            raise RuntimeError("ArkService 已关闭，禁止重新初始化公招计算器")
        if self._recruit is None:
            with self._lock:
                if self._closed:
                    raise RuntimeError("ArkService 已关闭，禁止重新初始化公招计算器")
                if self._recruit is None:
                    self._recruit = Recruit(self.prts)
        return self._recruit

    @property
    def calendar(self) -> Calendar:
        if self._closed:
            raise RuntimeError("ArkService 已关闭，禁止重新初始化版本日历")
        if self._calendar is None:
            with self._lock:
                if self._closed:
                    raise RuntimeError("ArkService 已关闭，禁止重新初始化版本日历")
                if self._calendar is None:
                    self._calendar = Calendar(
                        self.prts,
                        os.path.join(self.config.cache_dir, "calendar"),
                        recent_ended_days=self.config.recent_ended_days,
                        permanent_recent_days=self.config.permanent_recent_days,
                        phase_opened_days=self.config.phase_opened_days,
                        phase_upcoming_days=self.config.phase_upcoming_days,
                    )
        return self._calendar

    @property
    def bilibili(self) -> BilibiliClient:
        if self._closed:
            raise RuntimeError("ArkService 已关闭，禁止重新初始化 B 站客户端")
        if self._bilibili is None:
            with self._lock:
                if self._closed:
                    raise RuntimeError("ArkService 已关闭，禁止重新初始化 B 站客户端")
                if self._bilibili is None:
                    self._bilibili = BilibiliClient(os.path.join(self.config.cache_dir, "bili"))
        return self._bilibili

    # ------------------------------------------------------------ B 站攻略视频
    def guide_fetch_up(
        self,
        mid: int,
        *,
        count: int = 15,
        refresh: bool = False,
    ) -> List[BiliVideo]:
        """拉取单个 B 站 UP 主的最新投稿列表。"""
        return self.bilibili.user_videos(mid, count=count, refresh=refresh)

    def guide_latest(
        self,
        mids: Sequence[int],
        *,
        include_keywords: Sequence[str],
        exclude_keywords: Sequence[str],
        count_per_up: int = 15,
        refresh: bool = False,
    ) -> Tuple[List[BiliVideo], List[str]]:
        """跨多位 UP 主检索最新命中的摆完挂机攻略视频（按发布时间降序），同时返回单 UP 报错摘要。"""
        hits: List[BiliVideo] = []
        errors: List[str] = []
        seen_bvid: set[str] = set()
        for mid in mids:
            try:
                videos = self.guide_fetch_up(mid, count=count_per_up, refresh=refresh)
            except Exception as exc:
                _LOG.warning("拉取 B 站 UP 投稿失败（UID %s）：%s", mid, exc)
                errors.append(self._safe_error_summary(exc))
                continue
            for v in videos:
                if v.bvid in seen_bvid:
                    continue
                if match_guide_video(
                    v,
                    include_keywords=include_keywords,
                    exclude_keywords=exclude_keywords,
                ):
                    seen_bvid.add(v.bvid)
                    hits.append(v)
        hits.sort(key=lambda v: v.pubtime, reverse=True)
        return hits, errors

    def guide_card(
        self,
        video: BiliVideo,
        *,
        event_label: str = "",
        mode_tag: str = "罗德岛战术情报 · 摆完挂机攻略速递",
        max_width: int = 1080,
        extra_videos: Sequence[BiliVideo] = (),
    ) -> Tuple[bytes, str]:
        """并发拉取视频封面与 UP 头像，渲染罗德岛战术风攻略视频卡片 PNG 并生成随图文案。"""
        cover_img = None
        avatar_img = None
        urls = [u for u in (video.cover, video.author_face) if u]
        if urls:
            # 共享单次 10s 总预算并发拉取封面与头像，避免串行等待 10+8=18s；复用有界 _webui_pool 或兜底短池
            fut_cov = self._webui_submit(self.bilibili.fetch_image, video.cover, timeout=8.0) if video.cover else None
            fut_av = self._webui_submit(self.bilibili.fetch_image, video.author_face, timeout=6.0) if video.author_face else None
            futs = [f for f in (fut_cov, fut_av) if f is not None]
            if futs:
                _done, not_done = _futures_wait(futs, timeout=10.0)
                for f in not_done:
                    f.cancel()
                if fut_cov is not None and fut_cov.done() and not fut_cov.cancelled():
                    try:
                        cover_img = fut_cov.result(timeout=0)
                    except Exception:
                        cover_img = None
                if fut_av is not None and fut_av.done() and not fut_av.cancelled():
                    try:
                        avatar_img = fut_av.result(timeout=0)
                    except Exception:
                        avatar_img = None
        img = None
        try:
            img = render_guide(
                video,
                cover_img=cover_img,
                avatar_img=avatar_img,
                event_label=event_label,
                mode_tag=mode_tag,
            )
            png = guide_png_bytes(img, max_width=max_width)
        finally:
            for tmp_im in (cover_img, avatar_img, img):
                if tmp_im is not None:
                    try:
                        tmp_im.close()
                    except Exception:
                        pass
        caption = format_guide_caption(video, event_label=event_label, extra_videos=extra_videos)
        return png, caption

    # ------------------------------------------------------------ 干员
    @staticmethod
    def _format_operator_summary(op: Any) -> str:
        """把已解析的 Operator 对象格式化为纯文本摘要。"""
        stars = (op.rarity + 1) if op.rarity is not None else "?"
        job = "·".join(x for x in (op.profession, op.branch) if x)
        lines = [f"{op.name}（{stars}★ {job} {op.position or ''}）".replace(" ）", "）")]
        if op.trait:
            lines.append(f"特性：{op.trait}")
        for key in ("e0", "e1", "e2"):
            blk = op.elite.get(key)
            if not blk:
                continue
            lines.append(
                f"精英{key[1]}满级（Lv{blk.level}）：生命 {blk.hp}｜攻击 {blk.atk}"
                f"｜防御 {blk.defense}｜法抗 {blk.res}"
            )
        if op.trust:
            bonus = "　".join(
                f"{label} +{op.trust.get(field_name)}"
                for field_name, label in (("hp", "生命"), ("atk", "攻击"), ("def", "防御"))
                if op.trust.get(field_name)
            )
            if bonus:
                lines.append("信赖加成：" + bonus)
        for talent in op.talents:
            cond = f"（{talent.condition}）" if talent.condition else ""
            lines.append(f"天赋「{talent.name}」{cond}：{talent.desc}")
        for skill in op.skills:
            head = f"技能「{skill.name}」"
            kinds = "/".join(x for x in (skill.sp_type, skill.trigger_type) if x)
            if kinds:
                head += f"（{kinds}）"
            lines.append(head)
            if not skill.levels:
                continue
            top = skill.levels.get("M3") or list(skill.levels.values())[-1]
            detail = []
            if top.sp_init:
                detail.append(f"初始 {top.sp_init}")
            if top.sp_cost:
                detail.append(f"消耗 {top.sp_cost}")
            if top.duration:
                detail.append(f"持续 {top.duration}")
            if detail:
                lines.append("  专三：" + "　".join(detail))
            if top.desc:
                lines.append("  " + top.desc)
        for module in op.modules:
            lines.append(f"模组「{module.name}」（{module.type_label or ''}）：{module.trait or ''}")
        if getattr(op, "is_class_change", False):
            unlock_stage = (getattr(op, "obtain_detail", "") or op.obtain or "推进对应主线关卡").strip()
            lines.append(f"升变解锁条件：术师阿米娅达到精英阶段 2；{unlock_stage}")
        return "\n".join(lines)

    def operator_with_summary(self, query: str) -> Tuple[Any, str]:
        """单次解析干员并返回 ``(Operator, 纯文本摘要)``，避免出卡与摘要重复解析同一页面。"""
        op = self.prts.operator(query)
        return op, self._format_operator_summary(op)

    def render_operator_bytes(self, op: Any, max_width: int = 0) -> bytes:
        """从已解析的 ``Operator`` 预取素材并渲染为 PNG 字节（带纯内存有界 LRU 成品缓存）。"""
        ckey = f"op:{getattr(op, 'char_id', '') or getattr(op, 'name', '')}:{int(max_width or 0)}:{self._card_fingerprint(op)}"
        cached = self._card_cache_get(ckey)
        if cached is not None:
            return cached[0]
        try:
            self.store.prefetch_operator(op)
        except Exception:
            pass
        img = render_operator(op, assets=self.store)
        try:
            png = to_png_bytes(img, max_width)
        finally:
            img.close()
        self._card_cache_put(ckey, png)
        return png

    def operator_card(self, query: str, elite: int = 2, max_width: int = 0) -> bytes:
        op = self.prts.operator(query)
        return self.render_operator_bytes(op, max_width=max_width)

    def operator_summary(self, query: str) -> str:
        """纯文本版数值摘要（发不出图时的兜底）。"""
        op = self.prts.operator(query)
        return self._format_operator_summary(op)

    def find_operator(self, query: str) -> Optional[str]:
        try:
            return self.prts.resolve(query) or self.prts.find_char(query)
        except Exception:
            return None

    # ------------------------------------------------------------ 敌人
    @staticmethod
    def _format_enemy_summary(em) -> str:
        meta = "｜".join(x for x in (em.rank, em.code_index, em.race) if x)
        atk_meta = "·".join(x for x in (em.damage_type, em.attack_type, em.motion) if x)
        head = f"{em.name}（{meta}）" if meta else em.name
        if atk_meta:
            head += f" [{atk_meta}]"
        lines = [head]
        if em.levels:
            lv0 = em.levels[0]
            lines.append(
                f"Lv.{lv0.index}：生命 {lv0.hp or '-'}｜攻击 {lv0.atk or '-'}"
                f"｜防御 {lv0.defense or '-'}｜法抗 {lv0.res or '-'}"
            )
            if lv0.immunities:
                lines.append("免疫：" + "、".join(lv0.immunities))
            mech = (lv0.talent or em.ability or "").strip()
            if mech:
                lines.append("机制：" + mech.replace("\n", " / "))
            for sk in lv0.skills:
                lines.append(f"技能「{sk.name}」：{sk.desc}")
        elif em.ability:
            lines.append("机制：" + em.ability.replace("\n", " / "))
        return "\n".join(lines)

    def enemy_summary(self, query: str) -> str:
        """敌人纯文本数值与机制摘要（发不出图时的兜底）。"""
        em = self.prts.enemy(query)
        return self._format_enemy_summary(em)

    def enemy_card(self, query: str, max_width: int = 0) -> Tuple[Optional[bytes], str]:
        """敌人数值与机制卡 → (png 字节, 文本摘要)。"""
        em = self.prts.enemy(query)
        ckey = f"en:{getattr(em, 'enemy_id', '') or getattr(em, 'name', '')}:{int(max_width or 0)}:{self._card_fingerprint(em)}"
        cached = self._card_cache_get(ckey)
        if cached is not None:
            return cached
        try:
            self.store.prefetch_enemy(em)
        except Exception:
            pass
        img = render_enemy(em, assets=self.store)
        try:
            png = enemy_png_bytes(img, max_width)
        finally:
            img.close()
        summary = self._format_enemy_summary(em)
        self._card_cache_put(ckey, png, summary)
        return png, summary

    # ------------------------------------------------------------ 技能卡 / 模组卡
    @staticmethod
    def _resize_png(img, max_width: int = 0) -> bytes:
        return to_png_bytes(img, max_width)

    @staticmethod
    def match_skill_index(op, selector: str) -> Optional[int]:
        """按序号（1/2/3、一/二/三、s1/s2/s3）或技能名定位技能下标。"""
        skills = getattr(op, "skills", None) or []
        if not skills:
            return None
        raw = str(selector or "").strip()
        if not raw:
            return None
        low = raw.lower()
        idx_map = {
            "1": 0, "一": 0, "s1": 0, "1技能": 0, "一技能": 0, "技能1": 0, "技能一": 0,
            "2": 1, "二": 1, "s2": 1, "2技能": 1, "二技能": 1, "技能2": 1, "技能二": 1,
            "3": 2, "三": 2, "s3": 2, "3技能": 2, "三技能": 2, "技能3": 2, "技能三": 2,
        }
        if low in idx_map:
            i = idx_map[low]
            return i if i < len(skills) else None
        # 精确匹配技能名
        for i, sk in enumerate(skills):
            if sk.name == raw:
                return i
        # 子串匹配（至少 2 字）
        if len(raw) >= 2:
            for i, sk in enumerate(skills):
                if raw in sk.name or sk.name in raw:
                    return i
        return None

    @staticmethod
    def match_module_index(op, selector: str) -> Optional[int]:
        """按 1模/2模、X/Y/Δ/特限模 或模组名定位可升级模组下标；未指定返回 None（表示展示全部）。"""
        valid_mods = [
            m for m in (getattr(op, "modules", None) or [])
            if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        if not valid_mods:
            return None
        raw = str(selector or "").strip()
        if not raw:
            return None
        low = raw.lower().replace("模组", "").replace("模", "").strip()
        if not low:
            return None
        # 1) 序号：1模 / 2模 / 3模
        num_map = {"1": 0, "一": 0, "2": 1, "二": 1, "3": 2, "三": 2}
        if low in num_map:
            i = num_map[low]
            return i if i < len(valid_mods) else None
        # 2) 类型后缀：X / Y / Δ(delta/d/三角) / 特限(α/alpha/a)
        # PRTS type_label 形如 "EXE-Y"、"MYC-X"、"CHA-Δ"、"PIS-α"；
        # 按尾缀/精确值匹配，严禁裸子串 `"x" in tl` 导致 EXE-Y / HEX-Y 误中 X 或 MYC-X / SKY-X 误中 Y。
        wanted_tail: Tuple[str, ...] = ()
        wanted_exact: Tuple[str, ...] = ()
        wanted_contains: Tuple[str, ...] = ()
        if low == "x":
            wanted_tail = ("-x",)
            wanted_exact = ("x",)
        elif low == "y":
            wanted_tail = ("-y",)
            wanted_exact = ("y",)
        elif low in ("Δ", "δ", "delta", "d", "三角"):
            wanted_tail = ("-δ", "-Δ", "-d")
            wanted_exact = ("δ", "Δ", "d", "delta")
            wanted_contains = ("δ", "Δ")
        elif low in ("α", "alpha", "a", "特限", "肉鸽", "集成战略"):
            wanted_tail = ("-α", "-a")
            wanted_exact = ("α", "a", "alpha")
            wanted_contains = ("α", "特限")
        if wanted_tail or wanted_exact or wanted_contains:
            for i, m in enumerate(valid_mods):
                tl = (m.type_label or "").strip().lower()
                if (
                    tl in wanted_exact
                    or any(tl.endswith(sfx) for sfx in wanted_tail)
                    or any(tok in tl for tok in wanted_contains)
                ):
                    return i
            return -1  # 明确指定了类型但该干员没有该类型模组
        # 3) 模组名匹配
        for i, m in enumerate(valid_mods):
            clean_name = (m.name or "").strip("《》")
            if raw == m.name or raw == clean_name or (len(raw) >= 2 and (raw in clean_name or clean_name in raw)):
                return i
        return -1

    def _find_operator_by_page_search(self, keyword: str) -> List[str]:
        """用 PRTS 全文搜索反查可能拥有某技能/模组名的干员候选标题。"""
        q = str(keyword or "").strip()
        if len(q) < 2:
            return []
        try:
            titles = self.prts.search(q, limit=6)
        except Exception:
            return []
        chars = {str((r or {}).get("cn") or "").strip() for r in (self.prts.all_chars() or [])}
        return [t for t in titles if t in chars]

    def skill_card(
        self,
        op_query: str = "",
        selector: str = "",
        max_width: int = 0,
    ) -> Tuple[Optional[bytes], str]:
        """渲染技能专卡；支持「干员+序号/技能名」、「干员（全部技能）」或仅传「技能名」反查。"""
        op = None
        skill_idx: Optional[int] = None

        if op_query:
            op = self.prts.operator(op_query)
            if not op.skills:
                return None, f"干员「{op.name}」暂时没有技能数据。"
            if selector:
                skill_idx = self.match_skill_index(op, selector)
                if skill_idx is None:
                    return None, f"没找到干员「{op.name}」的「{selector}」技能。"
        else:
            # 仅传技能名：通过 PRTS 搜索反查干员并严格核验技能名
            for cand in self._find_operator_by_page_search(selector):
                try:
                    cand_op = self.prts.operator(cand)
                except Exception:
                    continue
                idx = self.match_skill_index(cand_op, selector)
                if idx is not None:
                    op, skill_idx = cand_op, idx
                    break
            if op is None or skill_idx is None:
                return None, f"没找到名为「{selector}」的干员技能。"

        ckey = f"sk:{getattr(op, 'char_id', '') or getattr(op, 'name', '')}:{skill_idx}:{int(max_width or 0)}:{self._card_fingerprint(op)}"
        cached = self._card_cache_get(ckey)
        if cached is not None:
            return cached
        try:
            self.store.prefetch_skill(op, skill_index=skill_idx)
        except Exception:
            pass
        img = render_skill_card(op, skill_index=skill_idx, assets=self.store)
        try:
            png = self._resize_png(img, max_width)
        finally:
            img.close()
        if skill_idx is not None:
            sk = op.skills[skill_idx]
            top = sk.levels.get("M3") or sk.levels.get("7") or (list(sk.levels.values())[-1] if sk.levels else None)
            summary = f"{op.name} · 技能 {skill_idx + 1}「{sk.name}」"
            if top and top.desc:
                summary += f"\n{top.desc}"
        else:
            names = "、".join(f"技能{i + 1}「{s.name}」" for i, s in enumerate(op.skills))
            summary = f"{op.name} · 全部技能（{names}）"
        self._card_cache_put(ckey, png, summary)
        return png, summary

    def skill_summary(self, op_query: str = "", selector: str = "") -> str:
        """技能纯文本摘要（卡片渲染失败/缺字体时降级用）。"""
        op = None
        skill_idx: Optional[int] = None
        if op_query:
            op = self.prts.operator(op_query)
            if not op.skills:
                return f"干员「{op.name}」暂时没有技能数据。"
            if selector:
                skill_idx = self.match_skill_index(op, selector)
                if skill_idx is None:
                    return f"没找到干员「{op.name}」的「{selector}」技能。"
        else:
            for cand in self._find_operator_by_page_search(selector):
                try:
                    cand_op = self.prts.operator(cand)
                except Exception:
                    continue
                idx = self.match_skill_index(cand_op, selector)
                if idx is not None:
                    op, skill_idx = cand_op, idx
                    break
            if op is None or skill_idx is None:
                return f"没找到名为「{selector}」的干员技能。"
        targets = [skill_idx] if skill_idx is not None else list(range(len(op.skills)))
        lines = [f"{op.name} · 技能信息："]
        for i in targets:
            sk = op.skills[i]
            top = sk.levels.get("M3") or sk.levels.get("7") or (list(sk.levels.values())[-1] if sk.levels else None)
            sp_part = f"（初{top.sp_init or 0}/耗{top.sp_cost or 0}）" if top and (top.sp_init or top.sp_cost) else ""
            desc = (top.desc if top else "") or ""
            lines.append(f"技能{i + 1}「{sk.name}」{sp_part}：{desc}")
        return "\n".join(lines)

    def module_card(
        self,
        op_query: str = "",
        selector: str = "",
        max_width: int = 0,
    ) -> Tuple[Optional[bytes], str]:
        """渲染干员模组专卡；支持「干员+1模/2模/X/Y/Δ/特限模/模组名」或仅传模组名反查。"""
        op = None
        mod_idx: Optional[int] = None

        if op_query:
            op = self.prts.operator(op_query)
            valid_mods = [
                m for m in (op.modules or [])
                if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
            ]
            if not valid_mods:
                return None, f"干员「{op.name}」暂时没有可升级模组。"
            if selector:
                mod_idx = self.match_module_index(op, selector)
                if mod_idx is None or mod_idx < 0:
                    avail = "、".join(f"{m.type_label or m.name}" for m in valid_mods)
                    return None, f"干员「{op.name}」没有匹配「{selector}」的模组（现有：{avail}）。"
        else:
            for cand in self._find_operator_by_page_search(selector):
                try:
                    cand_op = self.prts.operator(cand)
                except Exception:
                    continue
                idx = self.match_module_index(cand_op, selector)
                if idx is not None and idx >= 0:
                    op, mod_idx = cand_op, idx
                    break
            if op is None:
                return None, f"没找到名为「{selector}」的干员模组。"

        ckey = f"md:{getattr(op, 'char_id', '') or getattr(op, 'name', '')}:{mod_idx}:{int(max_width or 0)}:{self._card_fingerprint(op)}"
        cached = self._card_cache_get(ckey)
        if cached is not None:
            return cached
        try:
            self.store.prefetch_module(op, module_index=mod_idx)
        except Exception:
            pass
        img = render_module_card(op, module_index=mod_idx, assets=self.store)
        try:
            png = self._resize_png(img, max_width)
        finally:
            img.close()
        valid_mods = [
            m for m in (op.modules or [])
            if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        if mod_idx is not None and 0 <= mod_idx < len(valid_mods):
            m = valid_mods[mod_idx]
            summary = f"{op.name} · 模组「{m.name}」（{m.type_label}）"
        else:
            summary = f"{op.name} · 模组档案（共 {len(valid_mods)} 套）"
        self._card_cache_put(ckey, png, summary)
        return png, summary

    def module_summary(self, op_query: str = "", selector: str = "") -> str:
        """模组纯文本摘要（卡片渲染失败/缺字体时降级用）。"""
        op = None
        mod_idx: Optional[int] = None
        if op_query:
            op = self.prts.operator(op_query)
            valid_mods = [
                m for m in (op.modules or [])
                if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
            ]
            if not valid_mods:
                return f"干员「{op.name}」暂时没有可升级模组。"
            if selector:
                mod_idx = self.match_module_index(op, selector)
                if mod_idx is None or mod_idx < 0:
                    avail = "、".join(f"{m.type_label or m.name}" for m in valid_mods)
                    return f"干员「{op.name}」没有匹配「{selector}」的模组（现有：{avail}）。"
        else:
            for cand in self._find_operator_by_page_search(selector):
                try:
                    cand_op = self.prts.operator(cand)
                except Exception:
                    continue
                idx = self.match_module_index(cand_op, selector)
                if idx is not None and idx >= 0:
                    op, mod_idx = cand_op, idx
                    break
            if op is None:
                return f"没找到名为「{selector}」的干员模组。"
        valid_mods = [
            m for m in (op.modules or [])
            if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        targets = [valid_mods[mod_idx]] if (mod_idx is not None and 0 <= mod_idx < len(valid_mods)) else valid_mods
        lines = [f"{op.name} · 模组信息："]
        for m in targets:
            tag = f"（{m.type_label}）" if m.type_label else ""
            trait = f" 特性：{m.trait}" if m.trait else ""
            lines.append(f"「{m.name}」{tag}{trait}")
        return "\n".join(lines)

    def cached_skill_module_index(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        """扫描本地已缓存的 PRTS 干员 wikitext，增量构建 {技能名: 干员名} 与 {模组名: 干员名} 索引。

        - 逐文件按 ``(mtime_ns, size)`` 增量缓存，仅解析新增/变更文件；
        - 先检查原文是否包含 ``{{CharinfoV2``，快速跳过日历/敌人/Cargo 缓存；
        - 同一裸技能/模组名归属 ``>=2`` 个不同干员时（如通用技能「强力击·γ型」），从反查表剔除以防误归属。
        """
        import json as _json
        from pathlib import Path as _Path
        from .model import parse_operator

        prts_dir = _Path(self.config.cache_dir) / "prts"
        if not prts_dir.is_dir():
            return {}, {}
        cur_stats: Dict[str, Tuple[int, int]] = {}
        max_mtime = 0
        for fp in prts_dir.rglob("*.json"):
            try:
                st = fp.stat()
            except OSError:
                continue
            mt = int(st.st_mtime_ns)
            sz = int(st.st_size)
            cur_stats[str(fp)] = (mt, sz)
            if mt > max_mtime:
                max_mtime = mt
        sig = (len(cur_stats), max_mtime)
        with self._lock:
            prev_files = dict(self._sk_mod_files)
            if (
                self._sk_mod_sig is not None
                and sig == self._sk_mod_sig
                and len(prev_files) == len(cur_stats)
                and all(
                    (entry := prev_files.get(k)) is not None
                    and entry[0] == mt_sz[0]
                    and entry[1] == mt_sz[1]
                    for k, mt_sz in cur_stats.items()
                )
            ):
                return dict(self._sk_mod_cache[0]), dict(self._sk_mod_cache[1])

        max_file_bytes = 2 * 1024 * 1024
        new_files: Dict[str, Tuple[int, int, str, Tuple[str, ...], Tuple[str, ...]]] = {}
        for fp_key, (mt, sz) in cur_stats.items():
            prev = prev_files.get(fp_key)
            if prev is not None and prev[0] == mt and prev[1] == sz:
                new_files[fp_key] = prev
                continue
            if sz > max_file_bytes:
                new_files[fp_key] = (mt, sz, "", (), ())
                continue
            try:
                raw = _Path(fp_key).read_text(encoding="utf-8")
                if "{{CharinfoV2" not in raw:
                    new_files[fp_key] = (mt, sz, "", (), ())
                    continue
                blob = _json.loads(raw)
                data = blob.get("data") if isinstance(blob, dict) else None
                if not isinstance(data, str) or "{{CharinfoV2" not in data:
                    new_files[fp_key] = (mt, sz, "", (), ())
                    continue
                op = parse_operator(data, "")
                op_name = (op.name or "").strip()
                if not op_name:
                    new_files[fp_key] = (mt, sz, "", (), ())
                    continue
                sk_names = tuple(dict.fromkeys(
                    sk.name for sk in op.skills if sk.name and len(sk.name) >= 2
                ))
                mod_names = tuple(dict.fromkeys(
                    clean
                    for m in op.modules
                    if (clean := (m.name or "").strip("《》")) and len(clean) >= 2
                ))
                new_files[fp_key] = (mt, sz, op_name, sk_names, mod_names)
            except Exception:
                new_files[fp_key] = (mt, sz, "", (), ())

        skill_owners: Dict[str, set[str]] = {}
        mod_owners: Dict[str, set[str]] = {}
        for _mt, _sz, op_name, sk_names, mod_names in new_files.values():
            if not op_name:
                continue
            for sname in sk_names:
                skill_owners.setdefault(sname, set()).add(op_name)
            for mname in mod_names:
                mod_owners.setdefault(mname, set()).add(op_name)
        skills_map = {k: next(iter(v)) for k, v in skill_owners.items() if len(v) == 1}
        mods_map = {k: next(iter(v)) for k, v in mod_owners.items() if len(v) == 1}
        with self._lock:
            if not self._closed:
                self._sk_mod_sig = sig
                self._sk_mod_files = new_files
                self._sk_mod_cache = (dict(skills_map), dict(mods_map))
        return skills_map, mods_map

    def _log_drop_warn(self, prefix: str, item: str, exc: Exception) -> None:
        if self.config.log_queries:
            _LOG.warning("%s item=%s: %s", prefix, item, exc)
        else:
            _LOG.warning("%s: %s", prefix, exc)
            _LOG.debug("%s item=%s: %s", prefix, item, exc)

    # ------------------------------------------------------------ 掉落
    def drop(self, item: str, limit: int = 5,
             include_event: Optional[bool] = None) -> str:
        if include_event is None:
            include_event = self.config.include_event_stages
        try:
            found, rows, value_ap, used_min_times = self._drop_table_with_min_times(
                item, limit=limit, include_event=include_event
            )
        except Exception as exc:
            self._log_drop_warn("掉率数据获取失败", item, exc)
            return "暂时拿不到掉率数据，请稍后再试。"
        if not rows:
            return f"企鹅物流里没有「{item}」的掉率数据（样本 ≥{used_min_times}）。"
        name = (found or {}).get("name") or item
        lines = [f"「{name}」综合效率推荐（企鹅物流掉率 × 一图流材料估值）："]
        for i, row in enumerate(rows, 1):
            tail = f"{row.zone}·" if row.zone else ""
            total = f"　关卡综合 {row.stage_rel * 100:.0f}%" if row.stage_rel is not None else ""
            lines.append(
                f"{i}. {tail}{row.code}　理智 {row.ap_cost}　掉率 {row.per_run * 100:.1f}%/次"
                f"　约 {row.ap_per_unit:.1f} 理智一个　相对效率 {row.target_rel * 100:.0f}%"
                f"{total}（样本 {fmt_times(row.times)}）"
            )
        if value_ap:
            lines.append(
                f"材料理智价值 {value_ap:.2f}／个；百分比都是相对值——"
                "相对效率以该材料最优关卡为 100%，关卡综合以本次最高关卡为 100%"
            )
        return "\n".join(lines)

    def _prefetch_drop_sources(
        self,
        item: str = "",
        *,
        with_icon: bool = False,
        deadline: Optional[float] = None,
    ) -> bool:
        """材料刷取冷启动并发预取：企鹅物流 3 接口 + 一图流 2 接口 + 材料图标并行拉取（硬 deadline 限时等待，不阻断退出）。

        返回 ``True`` 表示所有预取任务在预算内完成，``False`` 表示存在超时放弃的 pending 任务。
        """
        now = time.time()
        p = self.penguin
        y = self.yituliu
        eff_deadline = deadline if deadline is not None else (time.monotonic() + self._DROP_PREFETCH_BUDGET)
        tasks: List[Callable[[], Any]] = []
        if p._items is None or now - p._items_ts > p.ttl:
            tasks.append(lambda: p.items(deadline=eff_deadline, retries=1))
        if p._stages.get("CN") is None or now - p._stages_ts.get("CN", 0.0) > p.ttl:
            tasks.append(lambda: p.stages("CN", deadline=eff_deadline, retries=1))
        if p._zones is None or now - p._zones_ts > p.ttl:
            tasks.append(lambda: p.zones(deadline=eff_deadline, retries=1))
        if p._matrix.get("CN") is None or now - p._matrix_ts.get("CN", 0.0) > p.ttl:
            tasks.append(lambda: p.matrix("CN", deadline=eff_deadline, retries=1))
        if y._stages is None or now - y._stages_ts > y.ttl:
            tasks.append(lambda: y.stages(deadline=eff_deadline, retries=1))
        if (
            y._values is None
            or y._values_sample != max(50, int(self.config.sample_size))
            or now - y._values_ts > y.ttl
        ):
            tasks.append(lambda: y.item_values(self.config.sample_size, deadline=eff_deadline, retries=1))
        if with_icon and item:
            from .data import item_alias

            icon_name = item_alias((item or "").strip())
            if icon_name:
                tasks.append(lambda n=icon_name: self.store.icon("item", n))

        if not tasks:
            return True

        def _safe_run(fn: Callable[[], Any]) -> None:
            try:
                fn()
            except Exception:
                pass

        pool = ThreadPoolExecutor(max_workers=min(7, len(tasks)), thread_name_prefix="ark-drop-pre")
        try:
            futs = [pool.submit(_safe_run, fn) for fn in tasks]
            wait_s = max(0.5, eff_deadline - time.monotonic())
            _done, pending = _futures_wait(futs, timeout=wait_s)
            for fut in pending:
                fut.cancel()
            return not pending
        finally:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=False)

    def _drop_table_with_min_times(
        self,
        item: str,
        limit: int = 8,
        include_event: Optional[bool] = None,
        *,
        with_icon: bool = False,
        deadline: Optional[float] = None,
    ) -> Tuple[Optional[Dict[str, Any]], List[DropRow], float, int]:
        """返回 ``(材料信息, 综合效率行, 材料理智价值, 实际使用的最小样本量)``。"""
        if include_event is None:
            include_event = self.config.include_event_stages
        eff_deadline = deadline if deadline is not None else (time.monotonic() + self._DROP_PREFETCH_BUDGET)
        all_done = self._prefetch_drop_sources(item, with_icon=with_icon, deadline=eff_deadline)
        p = self.penguin
        # 断网/黑洞导致预取超时且企鹅关键表仍完全为空时立即快速降级，避免下游再起一轮 30s×2 串联阻塞
        if (not all_done or time.monotonic() >= eff_deadline - 0.3) and (
            p._items is None or p._stages.get("CN") is None or p._matrix.get("CN") is None
        ):
            raise TimeoutError("企鹅物流数据源响应超时")
        min_times = self.config.min_samples
        found, raw = self.penguin.best_stages(
            item,
            limit=max(limit * 3, 12),
            min_times=min_times,
            include_event=include_event,
            deadline=eff_deadline,
        )
        zone = self._zone_map(deadline=eff_deadline)
        for row in raw:
            row["zone_name"] = zone.get(row.get("zone_id", ""), "")
        # found 可能是 None（材料名不存在），这里不能直接 .get
        value_ap = self.item_sanity_value((found or {}).get("name") or item, deadline=eff_deadline)
        try:
            stage_table = self._stages_cached(deadline=eff_deadline)
        except Exception as exc:
            _LOG.warning("关卡综合效率表计算失败，降级仅展示目标材料效率：%s", exc)
            stage_table = []
        rows = build_rows(raw, stage_table, value_ap, limit=limit)
        return found, rows, value_ap, min_times

    def drop_table(
        self, item: str, limit: int = 8, include_event: Optional[bool] = None
    ) -> Tuple[Optional[Dict[str, Any]], List[DropRow], float]:
        """返回 ``(材料信息, 综合效率行, 该材料的理智价值)``。"""
        found, rows, value_ap, _used = self._drop_table_with_min_times(
            item, limit=limit, include_event=include_event
        )
        return found, rows, value_ap

    def _resolve_item_value_info(self, name: str, *, deadline: Optional[float] = None) -> Dict[str, Any]:
        """按材料名查找一图流估值记录；子串兜底严格要求双端 ≥2 字，防止单字「糖/碳」错配未知材料。"""
        if not name:
            return {}
        try:
            values = self.yituliu_values(deadline=deadline) if deadline is not None else self.yituliu_values()
        except Exception:
            return {}
        info = values.get(name)
        if not info and len(name) >= 2:
            for matcher in (
                lambda k: len(k) >= 2 and k.startswith(name),
                lambda k: len(k) >= 2 and (name in k or k in name),
            ):
                cands = [(key, val) for key, val in values.items() if matcher(key)]
                if cands:
                    cands.sort(key=lambda pair: len(pair[0]))
                    if len(cands) >= 2 and len(cands[0][0]) == len(cands[1][0]):
                        return {}
                    info = cands[0][1]
                    break
        return dict(info) if isinstance(info, dict) else {}

    def item_sanity_value(self, name: str, *, deadline: Optional[float] = None) -> float:
        """材料按理智折算的价值（一图流 itemValueAp），找不到或非有限数返回 0。"""
        info = self._resolve_item_value_info(name, deadline=deadline)
        if not info:
            return 0.0
        try:
            val = float(info.get("itemValueAp") or 0.0)
            return val if math.isfinite(val) and val > 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    def drop_card(self, item: str, max_width: int = 0, limit: int = 8,
                  include_event: Optional[bool] = None) -> Tuple[Optional[bytes], str]:
        """材料刷取综合效率推荐图 + 一句话摘要。"""
        if include_event is None:
            include_event = self.config.include_event_stages
        try:
            found, rows, value_ap, used_min_times = self._drop_table_with_min_times(
                item, limit=limit, include_event=include_event, with_icon=True
            )
        except TimeoutError as exc:
            self._log_drop_warn("掉率卡数据超时", item, exc)
            return None, "企鹅物流/一图流响应超时，暂时拿不到掉率数据，请稍后再试。"
        except Exception as exc:
            self._log_drop_warn("掉率卡数据获取失败", item, exc)
            return None, "暂时拿不到掉率数据，请稍后再试。"
        name = (found or {}).get("name") or item
        if not rows:
            return None, f"企鹅物流里没有「{item}」的掉率数据（样本 ≥{used_min_times}）。"
        info = self._resolve_item_value_info(name) if value_ap else {}
        raw_r_obj = info.get("rarity")
        if isinstance(raw_r_obj, bool) or raw_r_obj is None:
            raw_rarity = 0
        else:
            try:
                raw_rarity = max(0, min(6, int(raw_r_obj)))
            except (TypeError, ValueError):
                raw_rarity = 0
        try:
            raw_val = float(info.get("itemValue") or 0.0)
            if not math.isfinite(raw_val):
                raw_val = 0.0
        except (TypeError, ValueError):
            raw_val = 0.0
        img = render_drop(
            name,
            rows,
            rarity=raw_rarity,
            value_ap=value_ap,
            item_value=raw_val,
            min_times=used_min_times,
            include_event=include_event,
            assets=self.store,
        )
        try:
            png = drop_png_bytes(img, max_width)
        finally:
            img.close()
        top = rows[0]
        tail = f"{top.zone}·{top.code}" if top.zone else top.code
        summary = (
            f"「{name}」目标材料最省理智：{tail}　理智 {top.ap_cost}"
            f"　掉率 {top.per_run * 100:.1f}%/次（约 {top.ap_per_unit:.1f} 理智一个）"
        )
        return png, summary

    def _zone_map(self, *, deadline: Optional[float] = None) -> Dict[str, str]:
        """合并企鹅物流 ``/zones``（主）与一图流 ``/stage/info``（补）的 ``zoneId -> 中文名``，过滤「新活动关卡」等占位文案。"""
        merged: Dict[str, str] = {}
        try:
            p_zones = self.penguin.zone_names(deadline=deadline) if deadline is not None else self.penguin.zone_names()
        except Exception:
            p_zones = {}
        for zid, raw_name in (p_zones or {}).items():
            clean = str(raw_name or "").strip().replace("・", "·")
            if zid and not _is_placeholder_zone_name(clean, zid):
                merged[str(zid)] = clean
        try:
            y_zones = self.yituliu.zone_names(deadline=deadline) if deadline is not None else self.yituliu.zone_names()
        except Exception:
            y_zones = {}
        for zid, raw_name in (y_zones or {}).items():
            key = str(zid or "").strip()
            clean = str(raw_name or "").strip().replace("・", "·")
            if not key or key in merged or _is_placeholder_zone_name(clean, key):
                continue
            merged[key] = clean
        return merged

    def _stages_cached(self, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        """关卡综合效率表（按 drops/yituliu 中较短 TTL 自动过期，统一每趟独立 single-flight 容器防惊群与误覆盖）。"""
        ttl = min(float(self.config.drops_ttl or 21600), float(self.config.yituliu_ttl or 43200))
        for _attempt in range(2):
            now = time.time()
            wait_slot: Optional[Dict[str, Any]] = None
            owner_slot: Optional[Dict[str, Any]] = None
            has_stale = False
            with self._lock:
                if self._closed:
                    return list(self._stage_cache or [])
                if self._stage_cache is not None and now - self._stage_cache_ts <= ttl:
                    return self._stage_cache
                has_stale = self._stage_cache is not None
                if self._stage_inflight is not None:
                    wait_slot = self._stage_inflight
                else:
                    self._stage_gen += 1
                    owner_slot = {
                        "ev": threading.Event(),
                        "gen": self._stage_gen,
                        "ok": False,
                        "val": None,
                    }
                    self._stage_inflight = owner_slot
            if wait_slot is not None:
                cold_wait = (
                    self._STAGE_WAIT_TIMEOUT
                    if ("_STAGE_WAIT_TIMEOUT" in self.__dict__ and "_STAGE_COLD_WAIT_TIMEOUT" not in self.__dict__)
                    else self._STAGE_COLD_WAIT_TIMEOUT
                )
                wait_s = self._STAGE_WAIT_TIMEOUT if has_stale else cold_wait
                if deadline is not None:
                    wait_s = max(0.1, min(wait_s, deadline - time.monotonic()))
                signaled = wait_slot["ev"].wait(timeout=wait_s)
                if self._closed:
                    return list(self._stage_cache or [])
                if signaled and wait_slot["ok"] and wait_slot["val"] is not None:
                    return wait_slot["val"]
                with self._lock:
                    if self._stage_cache is not None and time.time() - self._stage_cache_ts <= ttl:
                        return self._stage_cache
                    # 有旧缓存且等待超时：立刻返回旧缓存不阻塞交互查询
                    if self._stage_cache is not None:
                        return self._stage_cache
                    if deadline is not None and time.monotonic() >= deadline - 0.1:
                        raise TimeoutError("关卡综合效率表计算超时")
                    if self._stage_inflight is wait_slot:
                        self._stage_gen += 1
                        owner_slot = {
                            "ev": threading.Event(),
                            "gen": self._stage_gen,
                            "ok": False,
                            "val": None,
                        }
                        self._stage_inflight = owner_slot
                    else:
                        continue
            try:
                if owner_slot is None:
                    raise RuntimeError("stage_values owner_slot 未初始化")
                computed = self.stage_values(deadline=deadline) if deadline is not None else self.stage_values()
                owner_slot["val"] = computed
                owner_slot["ok"] = True
                with self._lock:
                    if owner_slot["gen"] == self._stage_gen:
                        self._stage_cache = computed
                        self._stage_cache_ts = time.time()
                        return self._stage_cache
                    if self._stage_cache is not None and time.time() - self._stage_cache_ts <= ttl:
                        return self._stage_cache
                    return computed
            finally:
                with self._lock:
                    if self._stage_inflight is owner_slot:
                        self._stage_inflight = None
                if owner_slot is not None:
                    owner_slot["ev"].set()
        with self._lock:
            if self._stage_cache is not None:
                return self._stage_cache
        return self.stage_values(deadline=deadline) if deadline is not None else self.stage_values()

    # ------------------------------------------------------------ 性价比
    def stage_values(self, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        """算全关卡性价比：``Σ(掉率 × 材料价值) / 理智``。

        一图流没有现成的关卡效率接口，这里用「企鹅物流掉率 × 一图流材料估值」自己算。
        """
        names = self.penguin.item_names(deadline=deadline) if deadline is not None else self.penguin.item_names()
        usable_list = self.penguin.usable_stages(deadline=deadline) if deadline is not None else self.penguin.usable_stages()
        usable = {s["stageId"]: s for s in usable_list}
        min_times = self.config.min_samples
        agg: Dict[str, List[Tuple[str, float]]] = {}
        mat_rows = self.penguin.matrix(deadline=deadline) if deadline is not None else self.penguin.matrix()
        now_s = time.time()
        for row in mat_rows:
            if not self.penguin.matrix_row_active(row, now=now_s):
                continue
            sid = row.get("stageId") or ""
            if sid not in usable:
                continue
            times = row.get("times") or 0
            if times < min_times:
                continue
            name = names.get(str(row.get("itemId")))
            if not name:
                continue
            qty = row.get("quantity") or 0
            agg.setdefault(sid, []).append((name, qty / times))
        payload = [
            (sid, int(usable[sid].get("apCost") or 0), drops)
            for sid, drops in agg.items()
        ]
        ranked = (
            self.yituliu.efficiency_rank(
                payload, limit=10 ** 6, sample_size=self.config.sample_size, deadline=deadline
            )
            if deadline is not None
            else self.yituliu.efficiency_rank(
                payload, limit=10 ** 6, sample_size=self.config.sample_size
            )
        )
        zone = self._zone_map(deadline=deadline)
        for row in ranked:
            stage = usable.get(row["stage_id"], {})
            row["stage"] = stage.get("code") or row["stage_id"]
            row["zone"] = zone.get(stage.get("zoneId") or "", "")
        return ranked

    def yituliu_values(self, *, deadline: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        if deadline is not None:
            return self.yituliu.item_values(self.config.sample_size, deadline=deadline)
        return self.yituliu.item_values(self.config.sample_size)

    def yitilium_values(self) -> Dict[str, Dict[str, Any]]:
        """历史拼写兼容别名，建议使用 :meth:`yituliu_values`。"""
        return self.yituliu_values()

    # ------------------------------------------------------------ 公招
    # ------------------------------------------------------------ 公招识图
    def recruit_scan(self, image: Any, limit: int = 12) -> Tuple[List[str], str]:
        """识别截图里的公招标签，返回 (标签, 说明)。识别失败时标签为空。"""
        from . import recruit_scan

        try:
            tags = recruit_scan.read_tags(image)
        except recruit_scan.ScanError as exc:
            return [], f"图片解析失败：{exc}"
        if len(tags) < 2:
            return tags, "没能从这张图里认出公招标签，请发一张「公开招募」界面的完整截图。"
        return tags, ""

    def recruit_scan_card(self, image: Any, max_width: int = 0,
                          limit: int = 12) -> Tuple[Optional[bytes], str]:
        """公招截图 → (png 字节, 文本摘要)。"""
        from . import recruit_render, recruit_scan

        uncertain: List[str] = []
        try:
            tags, uncertain, _ui_ok = recruit_scan.read_tags_detail(image)
        except recruit_scan.ScanError as exc:
            return None, f"图片解析失败：{exc}"
        if len(tags) < 2:
            return None, "没能从这张图里认出公招标签，请发一张「公开招募」界面的完整截图。"
        all_combos = recruit_render.build_combos(self.recruit, tags, limit=25)
        combos = recruit_render.select_combos(all_combos, limit)
        if not combos:
            return None, f"识别到标签：{'、'.join(tags)}，但它们匹配不到任何干员。"
        assets = self.store
        if assets is not None:
            names = {op.name for c in combos for op in c.matches}
            try:
                assets.prefetch_avatars(names)
            except Exception:  # 头像拿不到不影响主体
                pass
        note = ""
        if uncertain:
            note = f"识别到 {len(tags)} 个标签 · 另有疑似低置信度词条（{'/'.join(uncertain)}），建议核对原图"
        elif len(tags) < 5:
            note = f"本次识别到 {len(tags)}/5 个标签，若截图被遮挡或过糊请核对"
        img = recruit_render.render_recruit(tags, combos, assets=assets, note=note, total_combos=len(all_combos))
        detail = recruit_render.to_png_bytes(img, max_width)
        top = combos[0]
        must_high = [c for c in combos if c.guarantee >= 4]
        must_robot = [c for c in combos if c.is_robot]
        if must_high:
            best_g = max(c.guarantee for c in must_high)
            best_tags = ["+".join(c.tags) for c in must_high if c.guarantee == best_g]
            head = f"识别到 {len(tags)} 个标签，标签保留时：{'、'.join(best_tags[:3])}（{best_g}★ 起，设 9:00:00）"
            if must_robot:
                head += f"；另可锁 1★ 小车：{'+'.join(must_robot[0].tags)}（设 3:50:00）"
        elif must_robot:
            head = f"识别到 {len(tags)} 个标签，可锁 1★ 支援机械：{'、'.join('+'.join(c.tags) for c in must_robot[:3])}（建议时长 3:50:00）"
        else:
            best = max(c.best for c in combos)
            head = f"识别到 {len(tags)} 个标签：{'、'.join(tags)}。保底 {top.guarantee}★，最高可出 {best}★"
        if uncertain:
            head += f"（另检测到疑似标签：{'/'.join(uncertain)}，请核对）"
        return detail, head

    def recruit_scan_summary(self, image: Any, limit: int = 12) -> str:
        """公招截图纯文本分析摘要（渲染失败/缺字体时降级用）。"""
        from . import recruit_render, recruit_scan

        try:
            tags, uncertain, _ui_ok = recruit_scan.read_tags_detail(image)
        except (recruit_scan.ScanError, recruit_scan.ScanUnavailable) as exc:
            return f"图片解析失败：{exc}"
        if len(tags) < 2:
            return "没能从这张图里认出公招标签，请发一张「公开招募」界面的完整截图。"
        all_combos = recruit_render.build_combos(self.recruit, tags, limit=25)
        combos = recruit_render.select_combos(all_combos, limit)
        if not combos:
            return f"识别到标签：{'、'.join(tags)}，但它们匹配不到任何干员。"
        lines = [f"公招识别标签：{'、'.join(tags)}（展示 {min(6, len(combos))}/{len(all_combos)} 组，须保留标签）"]
        for c in recruit_render.select_combos(combos, 6):
            tag_s = "+".join(c.tags)
            ops_s = "、".join(op.name for op in c.matches[:5])
            if len(c.matches) > 5:
                ops_s += f" 等{len(c.matches)}人"
            flag = "（小车 3:50）" if c.is_robot else (f"（必出 {c.guarantee}★）" if c.guarantee >= 4 else f"（保底 {c.guarantee}★）")
            lines.append(f"· {tag_s}{flag}：{ops_s}")
        if uncertain:
            lines.append(f"注：疑似低置信度标签（{'/'.join(uncertain)}），请核对原图。")
        return "\n".join(lines)

    # ------------------------------------------------------ 版本日历
    def calendar_snapshot(self, refresh: bool = False) -> Dict[str, Any]:
        """活动 + 卡池的当前快照（控制台页面与播报共用）。"""
        snap = self.calendar.snapshot(refresh=refresh)
        if isinstance(snap, dict):
            self._record_allowed_images(snap)
        return snap

    def _record_allowed_images(self, snap: Dict[str, Any]) -> set[str]:
        norm_set = {
            self.store._normalize_filename(x)
            for x in self._snapshot_images(snap, allow_network=False)
            if x
        }
        norm_set.discard("")
        if norm_set:
            with self._lock:
                self._allowed_img_cache = (time.time(), norm_set)
        return norm_set

    def _allowed_snapshot_images(self) -> set[str]:
        """只读内存/磁盘快照允许的海报文件名集合（零网络、带 15s 缓存，空则 fail-closed）。"""
        now = time.time()
        with self._lock:
            ts, cached = self._allowed_img_cache
            if cached and now - ts <= 15.0:
                return set(cached)
        norm_set: set[str] = set()
        try:
            raw_acts = self.calendar._read_disk("activities_v2", None) or []
            raw_bans = self.calendar._read_disk("banners_v2", None) or []
            for row in list(raw_acts) + list(raw_bans):
                if isinstance(row, dict) and row.get("image"):
                    norm = self.store._normalize_filename(str(row["image"]))
                    if norm:
                        norm_set.add(norm)
        except Exception:
            pass
        if norm_set:
            with self._lock:
                self._allowed_img_cache = (now, norm_set)
        return norm_set

    def _snapshot_images(
        self,
        snap: Optional[Dict[str, Any]] = None,
        *,
        allow_network: bool = True,
    ) -> List[str]:
        """提取日历快照里全部有效活动/卡池/常驻海报文件名（按视觉优先级排序去重）。"""
        if snap is None:
            if not allow_network:
                return sorted(self._allowed_snapshot_images())
            try:
                snap = self.calendar.snapshot(refresh=False)
            except Exception:
                snap = {}
        ordered: List[str] = []
        if not isinstance(snap, dict):
            return ordered
        for bucket in ("current", "upcoming"):
            for row in (snap.get("activities") or {}).get(bucket) or []:
                if row.get("image"):
                    ordered.append(str(row["image"]).strip())
        for bucket in ("current", "upcoming"):
            for row in (snap.get("banners") or {}).get(bucket) or []:
                if row.get("image"):
                    ordered.append(str(row["image"]).strip())
        for row in snap.get("permanent") or []:
            if row.get("image"):
                ordered.append(str(row["image"]).strip())
        for row in (snap.get("activities") or {}).get("ended") or []:
            if row.get("image"):
                ordered.append(str(row["image"]).strip())
        for row in (snap.get("banners") or {}).get("ended") or []:
            if row.get("image"):
                ordered.append(str(row["image"]).strip())
        return list(dict.fromkeys(x for x in ordered if x))

    def calendar_webui_enrich(
        self,
        snapshot: Dict[str, Any],
        *,
        asset_timeout: float = 5.5,
    ) -> Dict[str, Any]:
        """给 WebUI 自定义页面补齐首屏快速预览图与去重干员头像（控在 512 KiB 内，高清原图由 media 接口渐进替换）。"""
        if not isinstance(snapshot, dict):
            return {
                "activities": {"current": [], "upcoming": [], "ended": []},
                "permanent": [],
                "permanent_recent": [],
                "permanent_regular": [],
                "banners": {"current": [], "upcoming": [], "ended": []},
                "avatars": {},
            }
        self._record_allowed_images(snapshot)
        self._calendar_assets(snapshot, webui=True, timeout=asset_timeout)

        # 宿主 validate_json 上限 512 KiB（524288 B）；首屏快显包保留充足余量，
        # 首屏秒开后再由前端通过 arknights_calendar_media 分批拉取 1080px~原画高清海报无闪烁替换。
        budget = [380_000]
        encoded_urls: Dict[Tuple[str, int], str] = {}

        def _spend_poster(
            image_name: str,
            fallback_width: int,
            attempts: Sequence[Tuple[int, int]],
            per_limit: int,
            *,
            copies: int = 1,
        ) -> str:
            mult = max(1, int(copies))
            if not image_name or budget[0] <= 2400 * mult:
                return ""
            ckey = (image_name, per_limit)
            if ckey in encoded_urls:
                cached_url = encoded_urls[ckey]
                cost = len(cached_url) * mult
                if cached_url and cost <= budget[0]:
                    budget[0] = max(0, budget[0] - cost)
                    return cached_url
                return ""
            img = None
            try:
                img = self.store.poster(image_name, allow_network=False)
            except Exception:
                img = None
            if img is None:
                for w in (fallback_width, 640, 560, 440, 320):
                    try:
                        img = self.store.thumb(image_name, w, allow_network=False)
                    except Exception:
                        img = None
                    if img is not None:
                        break
            if img is None:
                encoded_urls[ckey] = ""
                return ""
            cap = min(per_limit, budget[0] // mult)
            url = _webui_data_url(img, attempts=attempts, max_chars=cap)
            encoded_urls[ckey] = url
            if url:
                budget[0] = max(0, budget[0] - len(url) * mult)
            return url

        def _spend_webp(
            img: Any,
            attempts: Sequence[Tuple[int, int]],
            per_limit: int,
        ) -> str:
            if img is None or budget[0] <= 2400:
                return ""
            cap = min(per_limit, budget[0])
            url = _webui_data_url(img, attempts=attempts, max_chars=cap)
            if url:
                budget[0] = max(0, budget[0] - len(url))
            return url

        acts = snapshot.get("activities") or {}
        bans = snapshot.get("banners") or {}
        perm_src = list(snapshot.get("permanent") or [])[:8]

        enriched_bans: Dict[str, List[Dict[str, Any]]] = {}
        for bucket in ("current", "upcoming", "ended"):
            rows: List[Dict[str, Any]] = []
            for row in (bans.get(bucket) or [])[:8]:
                prog = row.get("progress")
                prog_f: Optional[float] = (
                    float(prog)
                    if isinstance(prog, (int, float)) and not isinstance(prog, bool) and math.isfinite(float(prog))
                    else None
                )
                shop_set = set(row.get("shop_ops") or [])
                lim_set = set(row.get("limited_ops") or [])
                six_list = list(row.get("six_list") or [])[:8]
                five_list = list(row.get("five_list") or [])[:8]
                rows.append({
                    **row,
                    "progress": prog_f,
                    "progress_text": f"{prog_f:.0f}%" if prog_f is not None else "",
                    "banner_img": "",
                    "six_ops": [
                        {"name": n, "shop": n in shop_set, "limited": n in lim_set}
                        for n in six_list
                    ],
                    "five_ops": [
                        {"name": n, "shop": n in shop_set, "limited": n in lim_set}
                        for n in five_list
                    ],
                })
            enriched_bans[bucket] = rows

        enriched_acts: Dict[str, List[Dict[str, Any]]] = {}
        for bucket in ("current", "upcoming", "ended"):
            rows = []
            for row in (acts.get(bucket) or [])[:8]:
                prog = row.get("progress")
                prog_f = (
                    float(prog)
                    if isinstance(prog, (int, float)) and not isinstance(prog, bool) and math.isfinite(float(prog))
                    else None
                )
                rows.append({
                    **row,
                    "progress": prog_f,
                    "progress_text": f"{prog_f:.0f}%" if prog_f is not None else "",
                    "thumb": "",
                })
            enriched_acts[bucket] = rows

        enriched_perm: List[Dict[str, Any]] = [{**row, "thumb": ""} for row in perm_src]

        # 优先级 1：进行中 & 即将开启的官方卡池首屏预览（先判预算再解码，零 PIL 强引用滞留）
        banner_attempts = ((640, 80), (540, 76), (440, 70), (340, 62))
        for bucket in ("current", "upcoming"):
            for row in enriched_bans[bucket]:
                if budget[0] <= 2400:
                    break
                row["banner_img"] = _spend_poster(str(row.get("image") or ""), 640, banner_attempts, 34_000)

        # 优先级 2：进行中 & 即将开启的活动首屏预览
        act_attempts = ((600, 80), (480, 74), (380, 68), (280, 60))
        for bucket in ("current", "upcoming"):
            for row in enriched_acts[bucket]:
                if budget[0] <= 2400:
                    break
                row["thumb"] = _spend_poster(str(row.get("image") or ""), 560, act_attempts, 26_000)

        # 优先级 3：所有卡池 6★ + 5★ UP 干员头像（顶层去重表，每个干员只编码一次）
        avatars: Dict[str, str] = {}
        avatar_attempts = ((72, 82), (60, 76), (48, 68))
        for bucket in ("current", "upcoming", "ended"):
            if budget[0] <= 2400:
                break
            for row in enriched_bans[bucket]:
                if budget[0] <= 2400:
                    break
                for op_name in list(row.get("six_list") or [])[:8] + list(row.get("five_list") or [])[:8]:
                    if budget[0] <= 2400:
                        break
                    if not op_name or op_name in avatars:
                        continue
                    try:
                        img = self.store.avatar(op_name, allow_network=False)
                    except Exception:
                        img = None
                    url = _spend_webp(img, avatar_attempts, 3_600)
                    if url:
                        avatars[op_name] = url

        # 优先级 4：常驻玩法（会在 permanent + permanent_recent/regular 双份序列化，按 2 份计费）& 近期结束活动预览
        sub_attempts = ((500, 74), (400, 68), (300, 60))
        for row in enriched_perm:
            if budget[0] <= 4800:
                break
            row["thumb"] = _spend_poster(str(row.get("image") or ""), 440, sub_attempts, 18_000, copies=2)
        for row in enriched_acts["ended"]:
            if budget[0] <= 2400:
                break
            row["thumb"] = _spend_poster(str(row.get("image") or ""), 440, sub_attempts, 16_000)

        # 优先级 5：近期结束卡池海报预览
        ended_banner_attempts = ((520, 74), (420, 68), (320, 60))
        for row in enriched_bans["ended"]:
            if budget[0] <= 2400:
                break
            row["banner_img"] = _spend_poster(str(row.get("image") or ""), 640, ended_banner_attempts, 20_000)

        result = {
            "activities": enriched_acts,
            "permanent": enriched_perm,
            "permanent_recent": [r for r in enriched_perm if r.get("is_recent_update")],
            "permanent_regular": [r for r in enriched_perm if not r.get("is_recent_update")],
            "banners": enriched_bans,
            "avatars": avatars,
        }
        # 最终实际 UTF-8 字节兜底校验（≤485 KiB，为外层元字段与宿主 512 KiB validate_json 留足安全余量）
        max_json_bytes = 485_000
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > max_json_bytes:
            trim_targets: List[Tuple[Dict[str, Any], str]] = []
            for row in reversed(enriched_bans["ended"]):
                trim_targets.append((row, "banner_img"))
            for row in reversed(enriched_acts["ended"]):
                trim_targets.append((row, "thumb"))
            for row in reversed(enriched_perm):
                trim_targets.append((row, "thumb"))
            for row in reversed(enriched_acts["upcoming"]):
                trim_targets.append((row, "thumb"))
            for row in reversed(enriched_bans["upcoming"]):
                trim_targets.append((row, "banner_img"))
            for row in reversed(enriched_acts["current"]):
                trim_targets.append((row, "thumb"))
            for row in reversed(enriched_bans["current"]):
                trim_targets.append((row, "banner_img"))
            for row, key in trim_targets:
                if row.get(key):
                    row[key] = ""
                    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= max_json_bytes:
                        break
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > max_json_bytes and avatars:
                for op_k in list(avatars.keys()):
                    avatars.pop(op_k, None)
                    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= max_json_bytes:
                        break
        return result

    def calendar_media_batch(
        self,
        files: Sequence[str],
        *,
        mode: str = "card",
        timeout: float = 6.5,
    ) -> Dict[str, Any]:
        """按批次返回日历官方原图的高清 WebP data URL（单次严格控在 512 KiB 以内）。

        * ``mode="card"``  ：每批 1~3 张，输出 1040~1160px 超清 WebP，适合页面卡片无损观感；
        * ``mode="modal"`` ：单张独享 440 KiB 预算，输出接近原生 1560×500 / 1650×900 的满血原画。
        """
        mode_norm = "modal" if mode == "modal" else "card"
        max_count = 1 if mode_norm == "modal" else 3
        # 严格 fail-closed + 零网络磁盘白名单：磁盘快照不存在/为空时直接拒绝下载任意外部文件
        allowed_norm = self._allowed_snapshot_images()
        if not allowed_norm:
            return {
                "items": {},
                "mode": mode_norm,
                "missing": [str(x or "").strip()[:200] for x in files if str(x or "").strip()][:max_count],
            }

        req: List[Tuple[str, str]] = []
        seen_norm: set[str] = set()
        for raw in files:
            name = str(raw or "").strip()
            if not name or len(name) > 260:
                continue
            norm = self.store._normalize_filename(name)
            if not norm or len(norm) > 200 or "/" in norm or "\\" in norm or ".." in norm:
                continue
            if norm not in allowed_norm or norm in seen_norm:
                continue
            seen_norm.add(norm)
            req.append((name, norm))
            if len(req) >= max_count:
                break

        if not req:
            return {"items": {}, "mode": mode_norm, "missing": []}

        # 使用独立 WebUI 预取池确保请求的原图已在本地 posters/ 缓存就绪（严格限时 6.5s，超时取消未开始任务）
        futs = []
        for _raw_fn, norm_fn in req:
            fut = self._webui_submit(self.store.poster, norm_fn)
            if fut is not None:
                futs.append(fut)
        if futs:
            _done, not_done = _futures_wait(futs, timeout=timeout)
            for f in not_done:
                f.cancel()

        total_budget = 445_000
        remaining = total_budget
        items: Dict[str, str] = {}
        missing: List[str] = []

        if mode_norm == "modal":
            attempts: Sequence[Tuple[int, int]] = (
                (1650, 88),
                (1560, 86),
                (1440, 84),
                (1280, 82),
                (1120, 80),
                (960, 76),
                (800, 72),
            )
        else:
            attempts = (
                (1160, 85),
                (1040, 83),
                (960, 81),
                (860, 78),
                (760, 75),
                (640, 72),
            )

        for idx, (fn, norm_fn) in enumerate(req):
            left_n = max(1, len(req) - idx)
            img = None
            try:
                img = self.store.poster(norm_fn, allow_network=False)
            except Exception:
                img = None
            if img is None:
                missing.append(fn)
                continue
            if mode_norm == "modal":
                cap = remaining
            else:
                cap = min(225_000, max(120_000, remaining // left_n))
                cap = min(cap, remaining)
            url = _webui_data_url(img, attempts=attempts, max_chars=cap)
            if url:
                items[fn] = url
                remaining = max(0, remaining - len(url))
            else:
                missing.append(fn)

        return {"items": items, "mode": mode_norm, "missing": [x[:200] for x in missing[:max_count]]}

    def cleanup_cache(
        self,
        *,
        active_snap: Optional[Dict[str, Any]] = None,
        poster_ttl_days: Optional[int] = None,
        asset_ttl_days: Optional[int] = None,
        max_assets_mb: int = 300,
    ) -> Dict[str, Any]:
        """清理过期海报、长期未访问图片、过季日历页缓存与旧版 PRTS 查询文件。"""
        eff_poster_days = int(self.config.poster_cache_days if poster_ttl_days is None else poster_ttl_days)
        eff_asset_days = int(self.config.asset_cache_days if asset_ttl_days is None else asset_ttl_days)
        active_posters: List[str] = []
        if active_snap is not None:
            active_posters = self._snapshot_images(active_snap)
        else:
            # 仅读磁盘快照里的活跃海报，清理阶段不主动发起网络请求
            try:
                raw_acts = self.calendar._read_disk("activities_v2", None) or []
                raw_bans = self.calendar._read_disk("banners_v2", None) or []
                for row in raw_acts:
                    if isinstance(row, dict) and row.get("image"):
                        active_posters.append(str(row["image"]))
                for row in raw_bans:
                    if isinstance(row, dict) and row.get("image"):
                        active_posters.append(str(row["image"]))
            except Exception:
                pass

        res_assets = self.store.prune_disk(
            active_posters=active_posters,
            poster_ttl_days=eff_poster_days,
            asset_ttl_days=eff_asset_days,
            max_assets_mb=max_assets_mb,
        )
        cal_age_days = max(
            21,
            int(self.config.recent_ended_days) + 7,
            int(self.config.phase_upcoming_days),
        )
        res_cal = self.calendar.prune_cache(max_age_days=cal_age_days)
        res_prts = self.prts.prune_cache(max_age_days=30)
        res_ytl = self.yituliu.prune_cache(keep_sample_size=self.config.sample_size, max_age_days=14)
        bili_dir = os.path.join(self.config.cache_dir, "bili")
        if self._bilibili is not None or os.path.isdir(bili_dir):
            res_bili = self.bilibili.prune_cache(max_age_days=eff_poster_days)
        else:
            res_bili = {"removed_files": 0, "freed_bytes": 0}

        removed = (
            int(res_assets.get("removed_files", 0))
            + int(res_cal.get("removed_files", 0))
            + int(res_prts.get("removed_files", 0))
            + int(res_ytl.get("removed_files", 0))
            + int(res_bili.get("removed_files", 0))
        )
        freed = (
            int(res_assets.get("freed_bytes", 0))
            + int(res_cal.get("freed_bytes", 0))
            + int(res_prts.get("freed_bytes", 0))
            + int(res_ytl.get("freed_bytes", 0))
            + int(res_bili.get("freed_bytes", 0))
        )
        return {
            "removed_files": removed,
            "freed_bytes": freed,
            "freed_mb": round(freed / (1024 * 1024), 2),
            "assets": res_assets,
            "calendar": res_cal,
            "prts": res_prts,
            "yituliu": res_ytl,
            "bilibili": res_bili,
        }

    def calendar_summary(self, snapshot: Optional[Dict[str, Any]] = None) -> str:
        """日历的纯文本摘要，图发不出去时降级用。"""
        snap = snapshot or self.calendar_snapshot()
        acts = snap.get("activities") or {}
        bans = snap.get("banners") or {}
        lines = [f"版本日历（{snap.get('updated', '')}）"]
        current = acts.get("current") or []
        if current:
            lines.append("进行中：" + "、".join(f"{row['name']}（{row['left']}）" for row in current))
        upcoming = acts.get("upcoming") or []
        if upcoming:
            lines.append("即将开启：" + "、".join(f"{row['name']}（{row['left']}）" for row in upcoming))
        ended = acts.get("ended") or []
        if ended:
            lines.append("刚结束：" + "、".join(row["name"] for row in ended))
        permanent = snap.get("permanent") or []
        if permanent:
            lines.append("常驻玩法：" + "、".join(f"{row['name']}（{row.get('updated', '')} 更新）" for row in permanent))
        phases = snap.get("phases") or []
        if phases:
            lines.append(
                "内容更新："
                + "、".join(
                    f"{row['activity']}·{row['title']}（{row['start'][5:]}，{row['left']}）"
                    for row in phases[:6]
                )
            )
        cur_bans = bans.get("current") or []
        if cur_bans:
            lines.append(
                "当前卡池："
                + "、".join(f"{row['name']}（{row['left']}）" for row in cur_bans)
            )
        return "\n".join(lines)

    def _calendar_assets(
        self,
        snap: Dict[str, Any],
        *,
        webui: bool = False,
        timeout: float = 12.0,
    ) -> None:
        """并发预热活动横幅、官方卡池原图海报与干员头像，让渲染时都能命中缓存。"""
        if self._closed or self._store_is_closed() or timeout <= 0:
            return
        submit_fn = self._webui_submit if webui else self.store.submit
        futs = []
        if webui:
            # 限制 WebUI 单批预热张数并使用独立有界池，避免打满聊天侧共享 AssetStore 线程池
            for name in self._snapshot_images(snap, allow_network=False)[:12]:
                fut = submit_fn(self.store.poster, name)
                if fut is not None:
                    futs.append(fut)
        else:
            thumb_names: List[str] = []
            for bucket in ("current", "upcoming"):
                for row in (snap.get("activities") or {}).get(bucket) or []:
                    if row.get("image"):
                        thumb_names.append(str(row["image"]))
            if "permanent_recent" in snap:
                perm_prefetch = snap.get("permanent_recent") or []
            else:
                perm_prefetch = [
                    r
                    for r in (snap.get("permanent") or [])
                    if isinstance(r, dict) and (r.get("is_recent_update") or r.get("new_season"))
                ]
            for row in perm_prefetch:
                if isinstance(row, dict) and row.get("image"):
                    thumb_names.append(str(row["image"]))
            for bucket in ("current", "upcoming"):
                for row in (snap.get("banners") or {}).get(bucket) or []:
                    if row.get("image"):
                        thumb_names.append(str(row["image"]))
            for name in dict.fromkeys(thumb_names):
                fut = submit_fn(self.store.thumb, name, 480)
                if fut is not None:
                    futs.append(fut)

        ops: List[str] = []
        op_buckets = ("current", "upcoming", "ended") if webui else ("current", "upcoming")
        for bucket in op_buckets:
            for row in (snap.get("banners") or {}).get(bucket) or []:
                ops.extend(row.get("six_list") or [])
                ops.extend(row.get("five_list") or [])

        unique_ops = list(dict.fromkeys(ops))
        if webui:
            unique_ops = unique_ops[:24]
        for name in unique_ops:
            fut = submit_fn(self.store.avatar, name)
            if fut is not None:
                futs.append(fut)
        if futs:
            _done, not_done = _futures_wait(futs, timeout=timeout)
            for f in not_done:
                f.cancel()

    def calendar_card(self, max_width: int = 0, refresh: bool = False) -> Tuple[Optional[bytes], str]:
        """版本日历图 → (png 字节, 文本摘要)。相同快照指纹短时复用成品 PNG。"""
        snap = self.calendar_snapshot(refresh=refresh)
        summary = self.calendar_summary(snap)
        fp = ""
        try:
            fp_src = {k: v for k, v in snap.items() if k != "now"}
            fp = hashlib.sha1(
                f"{int(max_width)}:{json.dumps(fp_src, sort_keys=True, ensure_ascii=False)}".encode("utf-8"),
                usedforsecurity=False,
            ).hexdigest()
        except Exception:
            fp = ""
        if not refresh and fp:
            with self._lock:
                c_fp, c_ts, c_bytes = self._cal_card_cache
                if c_fp == fp and c_bytes and time.time() - c_ts <= 180.0:
                    return c_bytes, summary
        try:
            self._calendar_assets(snap)
            img = render_calendar(snap, assets=self.store)
            try:
                png = calendar_png_bytes(img, max_width)
            finally:
                img.close()
        except Exception as exc:
            _LOG.warning("日历图片生成失败，保留本次摘要：%s", exc)
            return None, summary
        if fp and png:
            with self._lock:
                self._cal_card_cache = (fp, time.time(), png)
        return png, summary

    # ------------------------------------------------------------ 同步
    def sync(
        self,
        verbose: bool = True,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> str:
        """按数据源并发刷新/预热全部缓存并在末尾自动清理过期资源（带全局互斥与线程级旧缓存归因）。"""
        if not self._sync_lock.acquire(blocking=False):
            return "已有数据同步任务正在进行中，已跳过重复执行。"
        try:
            return self._sync_unlocked(verbose=verbose, on_progress=on_progress)
        finally:
            self._sync_lock.release()

    @staticmethod
    def _safe_error_summary(exc: Exception) -> str:
        """面向 WebUI / 群聊展示的脱敏报错文案（不透出本地磁盘路径、代理或完整上游 URL）。"""
        from .bilibili import BiliError as _BiliError
        from .net import HttpError as _HttpError

        if isinstance(exc, _HttpError):
            if exc.status == 408:
                return "上游请求超时"
            if exc.status == 413:
                return "上游响应体积超限"
            if exc.status == 403:
                return "请求被拒绝或地址非法"
            return f"上游服务返回 HTTP {exc.status}"
        if isinstance(exc, _BiliError):
            msg = str(exc).split("http", 1)[0].strip()
            return (msg or "B站接口暂时不可用")[:80]
        if isinstance(exc, TimeoutError):
            return "数据源响应超时"
        if isinstance(exc, OSError):
            return "本地缓存读写异常"
        if isinstance(exc, PrtsError):
            msg = str(exc).split("http", 1)[0].strip()
            return (msg or "PRTS 接口异常")[:80]
        return "数据源暂时不可用"

    def _sync_unlocked(
        self,
        verbose: bool = True,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> str:
        latest_snap: List[Optional[Dict[str, Any]]] = [None]
        cleanup_note: List[str] = [""]
        sync_deadline = time.monotonic() + max(0.05, float(self._SYNC_TOTAL_BUDGET))

        def _source_stale(src_name: str) -> int:
            obj: Any = None
            if src_name == "prts":
                obj = self.prts
            elif src_name == "penguin":
                obj = self._penguin
            elif src_name == "yituliu":
                obj = self._yituliu
            if obj is None:
                return 0
            # 优先使用线程级计数，避免并发步骤之间与群聊查询互相污染
            fn = getattr(obj, "thread_stale_hits", None)
            if callable(fn):
                return int(fn())
            return int(getattr(obj, "_stale_hits", 0))

        def _calendar_sync() -> None:
            snap = self.calendar.snapshot(refresh=True)
            latest_snap[0] = snap
            try:
                self._calendar_assets(snap, webui=True, timeout=12.0)
            except Exception:
                pass

        def _cleanup_step() -> None:
            res = self.cleanup_cache(active_snap=latest_snap[0])
            cnt = int(res.get("removed_files") or 0)
            mb = float(res.get("freed_mb") or 0.0)
            cleanup_note[0] = f"释放 {cnt} 个过期文件（{mb:.2f} MB）" if cnt else "无过期缓存"

        # 按宿主站点拆分为互不干扰的并发通道：PRTS、一图流、企鹅物流(4 接口并发)、版本日历同时推进
        parallel_steps: List[Tuple[int, str, str, Callable[[], Any]]] = [
            (0, "PRTS 干员索引", "prts", lambda: self.prts.all_chars(refresh=True)),
            (1, "PRTS 敌人索引", "prts", lambda: self.prts.all_enemies(refresh=True)),
            (2, "PRTS 材料索引", "prts", lambda: self.prts.item_index(refresh=True)),
            (3, "一图流 关卡表", "yituliu", lambda: self.yituliu.stages(refresh=True, deadline=sync_deadline)),
            (4, "一图流 材料估值", "yituliu", lambda: self.yituliu.item_values(self.config.sample_size, refresh=True, deadline=sync_deadline)),
            (5, "企鹅物流 关卡表", "penguin", lambda: self.penguin.stages(refresh=True, deadline=sync_deadline)),
            (6, "企鹅物流 章节表", "penguin", lambda: self.penguin.zones(refresh=True, deadline=sync_deadline)),
            (7, "企鹅物流 掉落矩阵", "penguin", lambda: self.penguin.matrix(refresh=True, deadline=sync_deadline)),
            (8, "企鹅物流 物品表", "penguin", lambda: self.penguin.items(refresh=True, deadline=sync_deadline)),
            (9, "公开招募 数据表", "prts", lambda: self.recruit.pool(refresh=True)),
            (10, "版本日历与原图海报", "prts", _calendar_sync),
        ]
        total_steps = len(parallel_steps) + 1
        step_lines: Dict[int, str] = {}
        step_records: Dict[int, Dict[str, Any]] = {}
        done_count = [0]
        prog_lock = threading.Lock()

        def emit(step_idx: int, label: str, state: str) -> None:
            if on_progress is None:
                return
            try:
                with prog_lock:
                    ordered_recs = [step_records[k] for k in sorted(step_records)]
                on_progress({
                    "step": step_idx,
                    "total": total_steps,
                    "label": label,
                    "state": state,
                    "results": ordered_recs,
                })
            except Exception:
                pass

        def _exec_one(order_idx: int, label: str, src_name: str, fn: Callable[[], Any]) -> None:
            with prog_lock:
                if order_idx in step_records:
                    return
                cur_step = min(total_steps, done_count[0] + 1)
            emit(cur_step, label, "running")
            t0 = time.time()
            stale_before = _source_stale(src_name)
            try:
                result = fn()
                if label == "PRTS 干员索引" and (not result or not all(isinstance(r, dict) and r.get("charId") and r.get("cn") for r in result)):
                    raise ValueError("干员索引为空或字段不完整")
                elapsed = time.time() - t0
                extra = f" · {cleanup_note[0]}" if label == "清理过期缓存资源" and cleanup_note[0] else ""
                cal_stale = (
                    label == "版本日历与原图海报"
                    and isinstance(latest_snap[0], dict)
                    and bool(latest_snap[0].get("stale") or latest_snap[0].get("partial"))
                )
                if (src_name and _source_stale(src_name) > stale_before) or cal_stale:
                    line = f"⚠ {label}（网络异常，沿用旧缓存 · {elapsed:.1f}s）"
                    rec: Dict[str, Any] = {
                        "label": label,
                        "status": "warn",
                        "elapsed": round(elapsed, 1),
                        "detail": "网络异常，沿用旧缓存",
                    }
                else:
                    line = f"✓ {label}（{elapsed:.1f}s{extra}）"
                    rec = {"label": label, "status": "ok", "elapsed": round(elapsed, 1)}
                    if extra:
                        rec["detail"] = cleanup_note[0]
            except Exception as exc:  # 单步失败不影响其它源
                elapsed = time.time() - t0
                _LOG.warning("数据同步步骤失败（%s）：%s", label, exc)
                safe_err = self._safe_error_summary(exc)
                line = f"✗ {label}：{safe_err}"
                rec = {"label": label, "status": "error", "elapsed": round(elapsed, 1), "error": safe_err}
            with prog_lock:
                if order_idx in step_records:
                    return
                step_lines[order_idx] = line
                step_records[order_idx] = rec
                done_count[0] += 1
                finished_n = done_count[0]
            emit(finished_n, label, "step_done")

        def _run_lane(items: Sequence[Tuple[int, str, str, Callable[[], Any]]]) -> None:
            for it in items:
                if time.monotonic() >= sync_deadline:
                    break
                _exec_one(*it)

        prts_lane = [parallel_steps[0], parallel_steps[1], parallel_steps[2], parallel_steps[9]]
        yituliu_lane = [parallel_steps[3], parallel_steps[4]]
        penguin_meta_lane = [parallel_steps[5], parallel_steps[6]]
        # 企鹅矩阵/物品/元信息独立并发并受全局预算约束，超时不阻塞释放 _sync_lock
        pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="ark-sync")
        try:
            futs = [
                pool.submit(_run_lane, prts_lane),
                pool.submit(_run_lane, yituliu_lane),
                pool.submit(_run_lane, penguin_meta_lane),
                pool.submit(_exec_one, *parallel_steps[7]),
                pool.submit(_exec_one, *parallel_steps[8]),
                pool.submit(_exec_one, *parallel_steps[10]),
            ]
            wait_s = max(0.05, sync_deadline - time.monotonic())
            _done, pending = _futures_wait(futs, timeout=wait_s)
            for fut in pending:
                fut.cancel()
        finally:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=False)

        # 未在总预算内结束的步骤统一标记超时降级，避免报告缺项或死锁
        for order_idx, label, _src, _fn in parallel_steps:
            with prog_lock:
                if order_idx not in step_records:
                    step_lines[order_idx] = f"⚠ {label}（同步预算超时，已降级保留旧缓存）"
                    step_records[order_idx] = {
                        "label": label,
                        "status": "warn",
                        "elapsed": round(float(self._SYNC_TOTAL_BUDGET), 1),
                        "detail": "同步预算超时，已降级保留旧缓存",
                    }
                    done_count[0] += 1

        _exec_one(len(parallel_steps), "清理过期缓存资源", "", _cleanup_step)

        steps = [step_lines[k] for k in sorted(step_lines)]
        with self._lock:
            self._stage_gen += 1
            self._stage_cache = None
            self._stage_cache_ts = 0.0
            self._cal_card_cache = ("", 0.0, b"")
            self._card_cache.clear()
            self._card_cache_bytes = 0
        self.last_sync_results = tuple(step_records.values())
        if verbose:
            return "数据同步完成：\n" + "\n".join(steps)
        return "\n".join(steps)
