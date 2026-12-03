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
import logging
import os
import threading
import time
from concurrent.futures import wait as _futures_wait
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .assets import AssetStore, get_store

_LOG = logging.getLogger(__name__)
from .calendar import Calendar
from .calendar_render import render_calendar
from .calendar_render import to_png_bytes as calendar_png_bytes
from .drop_render import DropRow, build_rows, fmt_times, render_drop
from .drop_render import to_png_bytes as drop_png_bytes
from .drops import Penguin
from .enemy_render import render_enemy
from .enemy_render import to_png_bytes as enemy_png_bytes
from .prts import Prts, PrtsError
from .recruit import Recruit
from .render import render_module_card, render_operator, render_skill_card, to_png_bytes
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
        self._penguin: Optional[Penguin] = None
        self._yituliu: Optional[Yituliu] = None
        self._recruit: Optional[Recruit] = None
        self._calendar: Optional[Calendar] = None
        self._stage_cache: Optional[List[Dict[str, Any]]] = None
        self._stage_cache_ts: float = 0.0
        self._stage_inflight: Optional[threading.Event] = None
        self._sk_mod_sig: Tuple[int, int] = (-1, -1)
        self._sk_mod_cache: Tuple[Dict[str, str], Dict[str, str]] = ({}, {})
        self._lock = threading.Lock()

    @property
    def store(self) -> AssetStore:
        """惰性获取当前缓存目录对应的共享 AssetStore（若已被关闭会自动重建活实例）。"""
        return get_store(self.config.cache_dir)

    def close(self, *, close_store: bool = False) -> None:
        """释放自有内存缓存（PRTS / 掉落计算缓存）。

        默认不关闭全局共享的 ``AssetStore``（避免 ``on_config_update`` 重建 service 时
        把在途渲染或新实例绑定的共享 store 误置为 ``_closed=True``）；共享 store 的释放
        由插件卸载 / 热重载前的 ``close_all_stores()`` 统一负责。
        """
        if close_store:
            try:
                self.store.close()
            except Exception:
                pass
        try:
            self.prts.clear_memory()
        except Exception:
            pass
        with self._lock:
            self._penguin = None
            self._yituliu = None
            self._recruit = None
            self._calendar = None
            self._stage_cache = None
            self._stage_cache_ts = 0.0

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
        return "\n".join(lines)

    def operator_with_summary(self, query: str) -> Tuple[Any, str]:
        """单次解析干员并返回 ``(Operator, 纯文本摘要)``，避免出卡与摘要重复解析同一页面。"""
        op = self.prts.operator(query)
        return op, self._format_operator_summary(op)

    def render_operator_bytes(self, op: Any, max_width: int = 0) -> bytes:
        """从已解析的 ``Operator`` 预取素材并渲染为 PNG 字节。"""
        try:
            self.store.prefetch_operator(op)
        except Exception:
            pass
        img = render_operator(op, assets=self.store)
        return to_png_bytes(img, max_width)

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
        try:
            self.store.prefetch_enemy(em)
        except Exception:
            pass
        img = render_enemy(em, assets=self.store)
        return enemy_png_bytes(img, max_width), self._format_enemy_summary(em)

    # ------------------------------------------------------------ 技能卡 / 模组卡
    @staticmethod
    def _resize_png(img, max_width: int = 0) -> bytes:
        if max_width and img.width > int(max_width):
            from PIL import Image as _Image

            ratio = int(max_width) / float(img.width)
            img = img.resize(
                (int(max_width), max(1, int(img.height * ratio))), _Image.LANCZOS
            )
        return to_png_bytes(img)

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
        wanted_suffixes: Tuple[str, ...] = ()
        if low in ("x",):
            wanted_suffixes = ("-x", "x")
        elif low in ("y",):
            wanted_suffixes = ("-y", "y")
        elif low in ("Δ", "δ", "delta", "d", "三角"):
            wanted_suffixes = ("-δ", "-Δ", "-d", "δ", "Δ")
        elif low in ("α", "alpha", "a", "特限", "肉鸽", "集成战略"):
            wanted_suffixes = ("-α", "α", "特限")
        if wanted_suffixes:
            for i, m in enumerate(valid_mods):
                tl = (m.type_label or "").lower()
                if any(tl.endswith(sfx) or sfx in tl for sfx in wanted_suffixes):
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

        try:
            self.store.prefetch_operator(op)
        except Exception:
            pass
        img = render_skill_card(op, skill_index=skill_idx, assets=self.store)
        if skill_idx is not None:
            sk = op.skills[skill_idx]
            top = sk.levels.get("M3") or sk.levels.get("7") or (list(sk.levels.values())[-1] if sk.levels else None)
            summary = f"{op.name} · 技能 {skill_idx + 1}「{sk.name}」"
            if top and top.desc:
                summary += f"\n{top.desc}"
        else:
            names = "、".join(f"技能{i + 1}「{s.name}」" for i, s in enumerate(op.skills))
            summary = f"{op.name} · 全部技能（{names}）"
        return self._resize_png(img, max_width), summary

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

        try:
            self.store.prefetch_operator(op)
        except Exception:
            pass
        img = render_module_card(op, module_index=mod_idx, assets=self.store)
        valid_mods = [
            m for m in (op.modules or [])
            if m.stage_stats and any(any(v for v in s.values()) for s in m.stage_stats)
        ]
        if mod_idx is not None and 0 <= mod_idx < len(valid_mods):
            m = valid_mods[mod_idx]
            summary = f"{op.name} · 模组「{m.name}」（{m.type_label}）"
        else:
            summary = f"{op.name} · 模组档案（共 {len(valid_mods)} 套）"
        return self._resize_png(img, max_width), summary

    def cached_skill_module_index(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        """扫描本地已缓存的 PRTS 干员 wikitext，构建 {技能名: 干员名} 与 {模组名: 干员名} 索引（按文件签名缓存，避免反复全盘重扫）。"""
        import json as _json
        from pathlib import Path as _Path
        from .model import parse_operator

        prts_dir = _Path(self.config.cache_dir) / "prts"
        if not prts_dir.is_dir():
            return {}, {}
        files = list(prts_dir.rglob("*.json"))
        max_mtime = 0
        for fp in files:
            try:
                mt = fp.stat().st_mtime_ns
                if mt > max_mtime:
                    max_mtime = mt
            except OSError:
                continue
        sig = (len(files), max_mtime)
        with self._lock:
            if sig == self._sk_mod_sig and (self._sk_mod_cache[0] or self._sk_mod_cache[1]):
                return dict(self._sk_mod_cache[0]), dict(self._sk_mod_cache[1])

        skills_map: Dict[str, str] = {}
        mods_map: Dict[str, str] = {}
        for fp in files:
            try:
                blob = _json.loads(fp.read_text(encoding="utf-8"))
                data = blob.get("data")
                if not isinstance(data, str) or "{{CharinfoV2" not in data:
                    continue
                op = parse_operator(data, "")
                if not op.name:
                    continue
                for sk in op.skills:
                    if sk.name and len(sk.name) >= 2:
                        skills_map[sk.name] = op.name
                for m in op.modules:
                    clean_name = (m.name or "").strip("《》")
                    if clean_name and len(clean_name) >= 2:
                        mods_map[clean_name] = op.name
            except Exception:
                continue
        with self._lock:
            self._sk_mod_sig = sig
            self._sk_mod_cache = (dict(skills_map), dict(mods_map))
        return skills_map, mods_map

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
            _LOG.warning("掉率数据获取失败 item=%s: %s", item, exc)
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

    def _resolve_item_value_info(self, name: str) -> Dict[str, Any]:
        """按材料名查找一图流估值记录；子串兜底严格要求双端 ≥2 字，防止单字「糖/碳」错配未知材料。"""
        if not name:
            return {}
        try:
            values = self.yituliu_values()
        except Exception:
            return {}
        info = values.get(name)
        if not info and len(name) >= 2:
            cands = [
                (key, val)
                for key, val in values.items()
                if len(key) >= 2 and (name in key or key in name)
            ]
            if cands:
                cands.sort(key=lambda pair: len(pair[0]))
                info = cands[0][1]
        return dict(info) if isinstance(info, dict) else {}

    def item_sanity_value(self, name: str) -> float:
        """材料按理智折算的价值（一图流 itemValueAp），找不到返回 0。"""
        info = self._resolve_item_value_info(name)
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
        info = self._resolve_item_value_info(name) if value_ap else {}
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
            f"　掉率 {top.per_run * 100:.1f}%/次（约 {top.ap_per_unit:.1f} 理智一个）"
        )
        return drop_png_bytes(img, max_width), summary

    def _zone_map(self) -> Dict[str, str]:
        try:
            return self.yituliu.zone_names()
        except Exception:
            return {}

    def _stages_cached(self) -> List[Dict[str, Any]]:
        """关卡综合效率表（按 drops/yituliu 中较短 TTL 自动过期，带 single-flight 防并发惊群）。"""
        ttl = min(float(self.config.drops_ttl or 21600), float(self.config.yituliu_ttl or 43200))
        for _attempt in range(2):
            now = time.time()
            wait_ev: Optional[threading.Event] = None
            owner_ev: Optional[threading.Event] = None
            with self._lock:
                if self._stage_cache is not None and now - self._stage_cache_ts <= ttl:
                    return self._stage_cache
                if self._stage_inflight is not None:
                    wait_ev = self._stage_inflight
                else:
                    owner_ev = threading.Event()
                    self._stage_inflight = owner_ev
            if wait_ev is not None:
                wait_ev.wait(timeout=30.0)
                with self._lock:
                    if self._stage_cache is not None and time.time() - self._stage_cache_ts <= ttl:
                        return self._stage_cache
                    # 前一个计算者已超时仍未返回：仅由第一个醒来的等待者接管 single-flight 令牌，避免多线程惊群
                    if self._stage_inflight is wait_ev:
                        owner_ev = threading.Event()
                        self._stage_inflight = owner_ev
                    else:
                        continue
            try:
                computed = self.stage_values()
                with self._lock:
                    self._stage_cache = computed
                    self._stage_cache_ts = time.time()
                    return self._stage_cache
            finally:
                with self._lock:
                    if self._stage_inflight is owner_ev:
                        self._stage_inflight = None
                if owner_ev is not None:
                    owner_ev.set()
        computed = self.stage_values()
        with self._lock:
            self._stage_cache = computed
            self._stage_cache_ts = time.time()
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
        from . import recruit_render, recruit_scan

        uncertain: List[str] = []
        try:
            tags, uncertain, _ui_ok = recruit_scan.read_tags_detail(image)
        except recruit_scan.ScanError as exc:
            return None, f"图片解析失败：{exc}"
        if len(tags) < 2:
            return None, "没能从这张图里认出公招标签，请发一张「公开招募」界面的完整截图。"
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
        note = ""
        if uncertain:
            note = f"识别到 {len(tags)} 个标签 · 另有疑似低置信度词条（{'/'.join(uncertain)}），建议核对原图"
        elif len(tags) < 5:
            note = f"本次识别到 {len(tags)}/5 个标签，若截图被遮挡或过糊请核对"
        img = recruit_render.render_recruit(tags, combos, assets=assets, note=note)
        detail = recruit_render.to_png_bytes(img, max_width)
        top = combos[0]
        must_high = [c for c in combos if c.guarantee >= 4]
        must_robot = [c for c in combos if c.is_robot]
        if must_high:
            best_g = max(c.guarantee for c in must_high)
            head = f"识别到 {len(tags)} 个标签，有必出组合：{'、'.join('+'.join(c.tags) for c in must_high[:3])}（{best_g}★ 起，设 9:00:00）"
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

    def calendar_webui_enrich(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """给 WebUI 自定义页面补齐活动缩略图与卡池六星头像的轻量 data URL。"""
        self._calendar_assets(snapshot)

        def thumb_url(image_name: str, max_chars: int = 16000) -> str:
            if not image_name:
                return ""
            try:
                # 预取阶段已在共享超时内并发拉过，此处只读本地缓存避免 WebUI 串行阻塞
                img = self.store.thumb(image_name, 320, allow_network=False)
                if img is not None:
                    return _jpeg_data_url(img, max_chars=max_chars)
            except Exception:
                pass
            return ""

        def avatar_url(op_name: str) -> str:
            if not op_name:
                return ""
            try:
                img = self.store.avatar(op_name, allow_network=False)
                if img is not None:
                    return _jpeg_data_url(img, max_chars=5000)
            except Exception:
                pass
            return ""

        acts = snapshot.get("activities") or {}
        enriched_acts: Dict[str, List[Dict[str, Any]]] = {}
        for bucket in ("current", "upcoming", "ended"):
            rows: List[Dict[str, Any]] = []
            for row in (acts.get(bucket) or [])[:8]:
                prog = row.get("progress")
                prog_f = float(prog) if isinstance(prog, (int, float)) else 0.0
                rows.append({
                    **row,
                    "progress": prog_f,
                    "progress_text": f"{prog_f:.0f}%",
                    "thumb": thumb_url(str(row.get("image") or "")),
                })
            enriched_acts[bucket] = rows

        enriched_perm: List[Dict[str, Any]] = []
        for row in (snapshot.get("permanent") or [])[:6]:
            enriched_perm.append({
                **row,
                "thumb": thumb_url(str(row.get("image") or "")),
            })

        bans = snapshot.get("banners") or {}
        enriched_bans: Dict[str, List[Dict[str, Any]]] = {}
        for bucket in ("current", "upcoming", "ended"):
            rows = []
            for row in (bans.get(bucket) or [])[:8]:
                six_list = list(row.get("six_list") or [])
                avatars = [{"name": n, "avatar": avatar_url(n)} for n in six_list[:8]]
                rows.append({**row, "six_avatars": avatars})
            enriched_bans[bucket] = rows

        return {
            "activities": enriched_acts,
            "permanent": enriched_perm,
            "banners": enriched_bans,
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
        if getattr(self.store, "_closed", False):
            return
        futs = [self.store._pool.submit(self.store.thumb, name, 320) for name in dict.fromkeys(names)]
        futs.extend(self.store._pool.submit(self.store.avatar, name) for name in dict.fromkeys(ops))
        if futs:
            _futures_wait(futs, timeout=12.0)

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

        def stale_total() -> int:
            total = int(getattr(self.prts, "_stale_hits", 0))
            if self._penguin is not None:
                total += int(getattr(self._penguin, "_stale_hits", 0))
            if self._yituliu is not None:
                total += int(getattr(self._yituliu, "_stale_hits", 0))
            return total

        def run(label: str, fn) -> None:
            t0 = time.time()
            stale_before = stale_total()
            try:
                fn()
                elapsed = time.time() - t0
                if stale_total() > stale_before:
                    steps.append(f"⚠ {label}（网络异常，沿用旧缓存 · {elapsed:.1f}s）")
                else:
                    steps.append(f"✓ {label}（{elapsed:.1f}s）")
            except Exception as exc:  # 单步失败不影响其它源
                steps.append(f"✗ {label}：{exc}")

        run("PRTS 干员索引", lambda: self.prts.all_chars(refresh=True))
        run("PRTS 敌人索引", lambda: self.prts.all_enemies(refresh=True))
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
