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
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .assets import get_store
from .calendar import Calendar
from .calendar_render import render_calendar
from .calendar_render import to_png_bytes as calendar_png_bytes
from .drop_render import DropRow, build_rows, fmt_times, render_drop
from .drop_render import to_png_bytes as drop_png_bytes
from .drops import Penguin
from .prts import Prts, PrtsError
from .recruit import Recruit
from .render import render_operator, to_png_bytes
from .yituliu import Yituliu


def _jpeg_data_url(img: Any, max_chars: int = 23000) -> str:
    """把图片压成声明式 WebUI 能接受的 data URL（宿主限制 24KB 以内）。"""
    from io import BytesIO

    for width, quality in ((320, 72), (280, 66), (240, 60), (200, 55)):
        try:
            small = img.copy()
            small.thumbnail((width, 10000))
            buf = BytesIO()
            small.convert("RGB").save(buf, "JPEG", quality=quality, optimize=True)
            data = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            continue
        if len(data) + 23 <= max_chars:
            return f"data:image/jpeg;base64,{data}"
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


class ArkService:
    def __init__(self, config: ServiceConfig) -> None:
        self.config = config
        self.prts = Prts(config.cache_dir, ttl=config.prts_ttl)
        self.store = get_store(config.cache_dir)
        self._penguin: Optional[Penguin] = None
        self._yituliu: Optional[Yituliu] = None
        self._recruit: Optional[Recruit] = None
        self._calendar: Optional[Calendar] = None
        self._stage_cache: Optional[List[Dict[str, Any]]] = None
        self._drop_min_times: int = config.min_samples
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 懒加载
    @property
    def penguin(self) -> Penguin:
        if self._penguin is None:
            with self._lock:
                if self._penguin is None:
                    self._penguin = Penguin(self.config.cache_dir, ttl=self.config.drops_ttl)
        return self._penguin

    @property
    def yituliu(self) -> Yituliu:
        if self._yituliu is None:
            with self._lock:
                if self._yituliu is None:
                    self._yituliu = Yituliu(self.config.cache_dir, ttl=self.config.yituliu_ttl)
        return self._yituliu

    @property
    def recruit(self) -> Recruit:
        if self._recruit is None:
            with self._lock:
                if self._recruit is None:
                    self._recruit = Recruit(self.prts)
        return self._recruit

    @property
    def calendar(self) -> Calendar:
        if self._calendar is None:
            with self._lock:
                if self._calendar is None:
                    self._calendar = Calendar(
                        self.prts,
                        os.path.join(self.config.cache_dir, "calendar"),
                    )
        return self._calendar

    # ------------------------------------------------------------ 干员
    def operator_card(self, query: str, elite: int = 2, max_width: int = 0) -> bytes:
        op = self.prts.operator(query)
        try:
            self.store.prefetch_operator(op)
        except Exception:
            pass
        img = render_operator(op, assets=self.store)
        if max_width and img.width > int(max_width):
            from PIL import Image as _Image

            ratio = int(max_width) / float(img.width)
            img = img.resize(
                (int(max_width), max(1, int(img.height * ratio))), _Image.LANCZOS
            )
        return to_png_bytes(img)

    def operator_summary(self, query: str) -> str:
        """纯文本版数值摘要（发不出图时的兜底）。"""
        op = self.prts.operator(query)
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
        return "\n".join(lines)

    def find_operator(self, query: str) -> Optional[str]:
        try:
            return self.prts.resolve(query) or self.prts.find_char(query)
        except Exception:
            return None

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
            return f"暂时拿不到掉率数据（{exc}），请稍后再试。"
        if not rows:
            return f"企鹅物流里没有「{item}」的掉率数据（样本 ≥{used_min_times}）。"
        name = (found or {}).get("name") or item
        lines = [f"「{name}」综合效率推荐（企鹅物流掉率 × 一图流材料估值）："]
        for i, row in enumerate(rows, 1):
            tail = f"{row.zone}·" if row.zone else ""
            total = f"　关卡综合 {row.stage_rel * 100:.0f}%" if row.stage_rel is not None else ""
            lines.append(
                f"{i}. {tail}{row.code}　理智 {row.ap_cost}　掉率 {row.per_run * 100:.0f}%/次"
                f"　约 {row.ap_per_unit:.1f} 理智一个　相对效率 {row.target_rel * 100:.0f}%"
                f"{total}（样本 {fmt_times(row.times)}）"
            )
        if value_ap:
            lines.append(
                f"材料理智价值 {value_ap:.2f}／个；百分比都是相对值——"
                "相对效率以该材料最优关卡为 100%，关卡综合以本次最高关卡为 100%"
            )
        return "\n".join(lines)

    def _drop_table_with_min_times(
        self, item: str, limit: int = 8, include_event: Optional[bool] = None
    ) -> Tuple[Optional[Dict[str, Any]], List[DropRow], float, int]:
        """返回 ``(材料信息, 综合效率行, 材料理智价值, 实际使用的最小样本量)``。"""
        if include_event is None:
            include_event = self.config.include_event_stages
        min_times = self.config.min_samples
        used_min_times = min_times
        found, raw = self.penguin.best_stages(
            item,
            limit=max(limit * 3, 12),
            min_times=min_times,
            include_event=include_event,
        )
        if not raw and min_times > 5:
            # 稀有材料（例如晶体电子单元）单关样本常常很少，降低门槛再试一次
            found, raw = self.penguin.best_stages(
                item,
                limit=max(limit * 3, 12),
                min_times=5,
                include_event=include_event,
            )
            used_min_times = 5
        self._drop_min_times = used_min_times
        zone = self._zone_map()
        for row in raw:
            row["zone_name"] = zone.get(row.get("zone_id", ""), "")
        # found 可能是 None（材料名不存在），这里不能直接 .get
        value_ap = self.item_sanity_value((found or {}).get("name") or item)
        rows = build_rows(raw, self._stages_cached(), value_ap, limit=limit)
        return found, rows, value_ap, used_min_times

    def drop_table(
        self, item: str, limit: int = 8, include_event: Optional[bool] = None
    ) -> Tuple[Optional[Dict[str, Any]], List[DropRow], float]:
        """返回 ``(材料信息, 综合效率行, 该材料的理智价值)``。"""
        found, rows, value_ap, _used = self._drop_table_with_min_times(
            item, limit=limit, include_event=include_event
        )
        return found, rows, value_ap

    def item_sanity_value(self, name: str) -> float:
        """材料按理智折算的价值（一图流 itemValueAp），找不到返回 0。"""
        try:
            values = self.yituliu_values()
        except Exception:
            return 0.0
        info = values.get(name)
        if not info and name:
            # 子串兜底：候选按名称长度升序取最短，避免「固源岩」误配到「固源岩组」
            # 或反过来。只接受查询词与候选互相包含且不太离谱的情况。
            cands = [(key, val) for key, val in values.items()
                     if (name in key or key in name)]
            if cands:
                cands.sort(key=lambda pair: len(pair[0]))
                info = cands[0][1]
        if not info:
            return 0.0
        try:
            return float(info.get("itemValueAp") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def drop_card(self, item: str, max_width: int = 0, limit: int = 8,
                  include_event: Optional[bool] = None) -> Tuple[Optional[bytes], str]:
        """材料刷取综合效率推荐图 + 一句话摘要。"""
        if include_event is None:
            include_event = self.config.include_event_stages
        found, rows, value_ap, used_min_times = self._drop_table_with_min_times(
            item, limit=limit, include_event=include_event
        )
        name = (found or {}).get("name") or item
        if not rows:
            return None, f"企鹅物流里没有「{item}」的掉率数据（样本 ≥{used_min_times}）。"
        values = self.yituliu_values() if value_ap else {}
        info = values.get(name) or {}
        img = render_drop(
            name,
            rows,
            rarity=int(info.get("rarity") or 0),
            value_ap=value_ap,
            item_value=float(info.get("itemValue") or 0.0),
            min_times=used_min_times,
            include_event=include_event,
            assets=self.store,
        )
        top = rows[0]
        tail = f"{top.zone}·{top.code}" if top.zone else top.code
        summary = (
            f"「{name}」综合效率第一：{tail}　理智 {top.ap_cost}"
            f"　掉率 {top.per_run * 100:.0f}%/次（约 {top.ap_per_unit:.1f} 理智一个）"
        )
        return drop_png_bytes(img, max_width), summary

    def _zone_map(self) -> Dict[str, str]:
        try:
            return self.yituliu.zone_names()
        except Exception:
            return {}

    def _stages_cached(self) -> List[Dict[str, Any]]:
        """关卡综合效率表（算一次就缓存，``sync()`` 会清掉）。"""
        with self._lock:
            cached = self._stage_cache
        if cached is not None:
            return cached
        computed = self.stage_values()
        with self._lock:
            self._stage_cache = computed
            return self._stage_cache

    # ------------------------------------------------------------ 性价比
    def stage_values(self) -> List[Dict[str, Any]]:
        """算全关卡性价比：``Σ(掉率 × 材料价值) / 理智``。

        一图流没有现成的关卡效率接口，这里用「企鹅物流掉率 × 一图流材料估值」自己算。
        """
        names = self.penguin.item_names()
        usable = {s["stageId"]: s for s in self.penguin.usable_stages()}
        min_times = self.config.min_samples
        agg: Dict[str, List[Tuple[str, float]]] = {}
        for row in self.penguin.matrix():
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
        ranked = self.yituliu.efficiency_rank(
            payload, limit=10 ** 6, sample_size=self.config.sample_size
        )
        zone = self._zone_map()
        for row in ranked:
            stage = usable.get(row["stage_id"], {})
            row["stage"] = stage.get("code") or row["stage_id"]
            row["zone"] = zone.get(stage.get("zoneId") or "", "")
        return ranked

    def yituliu_values(self) -> Dict[str, Dict[str, Any]]:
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
        from . import recruit_render

        tags, err = self.recruit_scan(image, limit=limit)
        if not tags or err:
            return None, err or "没有识别到标签。"
        combos = recruit_render.build_combos(self.recruit, tags, limit=limit)
        if not combos:
            return None, f"识别到标签：{'、'.join(tags)}，但它们匹配不到任何干员。"
        assets = self.store
        if assets is not None:
            names = {op.name for c in combos for op in c.matches}
            try:
                assets.prefetch_avatars(names)
            except Exception:  # 头像拿不到不影响主体
                pass
        img = recruit_render.render_recruit(tags, combos, assets=assets)
        detail = recruit_render.to_png_bytes(img, max_width)
        top = combos[0]
        must = [c for c in combos if c.must]
        if must:
            head = f"识别到 {len(tags)} 个标签，有必出组合：{'、'.join('+'.join(c.tags) for c in must[:3])}（{top.guarantee}★ 起）"
        else:
            best = max(c.best for c in combos)
            head = f"识别到 {len(tags)} 个标签：{'、'.join(tags)}。保底 {top.guarantee}★，最高可出 {best}★"
        return detail, head

    # ------------------------------------------------------ 版本日历
    def calendar_snapshot(self, refresh: bool = False) -> Dict[str, Any]:
        """活动 + 卡池的当前快照（控制台页面与播报共用）。"""
        return self.calendar.snapshot(refresh=refresh)

    def calendar_highlights(self, snapshot: Dict[str, Any], limit: int = 6) -> List[Dict[str, Any]]:
        """WebUI 用的活动缩略图 + 进度（data URL，声明式页面只能吃内联图片）。

        进行中活动按快照顺序取前 ``limit`` 个，不足的位置补空占位：
        声明式页面没有循环能力，只能按固定下标绑定再用 when 隐藏空位。
        """
        items = list((snapshot.get("activities") or {}).get("current") or [])[:limit]
        out: List[Dict[str, Any]] = []
        for item in items:
            thumb = ""
            image = str(item.get("image") or "")
            if image:
                try:
                    img = self.store.thumb(image, 320)
                    if img is not None:
                        thumb = _jpeg_data_url(img)
                except Exception:
                    thumb = ""
            out.append(
                {
                    "name": str(item.get("name") or ""),
                    "full_name": str(item.get("full_name") or item.get("name") or ""),
                    "kind": str(item.get("kind") or ""),
                    "span": str(item.get("span") or ""),
                    "thumb": thumb,
                    "progress": float(item.get("progress") or 0.0),
                }
            )
        while len(out) < limit:
            out.append(
                {"name": "", "full_name": "", "kind": "", "span": "", "thumb": "", "progress": 0.0}
            )
        return out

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

    def _calendar_assets(self, snap: Dict[str, Any]) -> None:
        """预热活动缩略图与卡池头像，让渲染时都能命中缓存。"""
        names: List[str] = []
        for bucket in ("current", "upcoming", "ended"):
            for row in (snap.get("activities") or {}).get(bucket) or []:
                if row.get("image"):
                    names.append(row["image"])
        for row in snap.get("permanent") or []:
            if row.get("image"):
                names.append(row["image"])
        ops: List[str] = []
        for bucket in ("current", "upcoming"):
            for row in (snap.get("banners") or {}).get(bucket) or []:
                ops.extend(row.get("six_list") or [])
                ops.extend(row.get("five_list") or [])
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="ark-cal") as pool:
            futures = [pool.submit(self.store.thumb, name, 320) for name in dict.fromkeys(names)]
            futures.extend(pool.submit(self.store.avatar, name) for name in dict.fromkeys(ops))
            for future in futures:
                try:
                    future.result(timeout=30)
                except Exception:
                    continue

    def calendar_card(self, max_width: int = 0, refresh: bool = False) -> Tuple[Optional[bytes], str]:
        """版本日历图 → (png 字节, 文本摘要)。"""
        snap = self.calendar_snapshot(refresh=refresh)
        summary = self.calendar_summary(snap)
        self._calendar_assets(snap)
        img = render_calendar(snap, assets=self.store)
        return calendar_png_bytes(img, max_width), summary

    # ------------------------------------------------------------ 同步
    def sync(self, verbose: bool = True) -> str:
        """刷新/预热所有数据源缓存。"""
        steps: List[str] = []

        def run(label: str, fn) -> None:
            t0 = time.time()
            try:
                fn()
                steps.append(f"✓ {label}（{time.time() - t0:.1f}s）")
            except Exception as exc:  # 单步失败不影响其它源
                steps.append(f"✗ {label}：{exc}")

        run("PRTS 干员索引", lambda: self.prts.all_chars(refresh=True))
        run("PRTS 材料索引", lambda: self.prts.item_index(refresh=True))
        run("一图流 关卡表", lambda: self.yituliu.stages(refresh=True))
        run(
            "一图流 材料估值",
            lambda: self.yituliu.item_values(self.config.sample_size, refresh=True),
        )
        run("企鹅物流 关卡表", lambda: self.penguin.stages(refresh=True))
        run("企鹅物流 掉落矩阵", lambda: self.penguin.matrix(refresh=True))
        run("企鹅物流 物品表", lambda: self.penguin.items(refresh=True))
        run("公开招募 数据表", lambda: self.recruit.pool(refresh=True))
        run("版本日历", lambda: self.calendar.snapshot(refresh=True))
        with self._lock:
            self._stage_cache = None
        if verbose:
            return "数据同步完成：\n" + "\n".join(steps)
        return "\n".join(steps)
