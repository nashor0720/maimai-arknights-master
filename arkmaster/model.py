"""干员数据模型与 PRTS wikitext -> 模型 的解析器。"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import wikitext as wt

RARITY_CN = {0: "1", 1: "2", 2: "3", 3: "4", 4: "5", 5: "6"}
PROFESSIONS = ["先锋", "近卫", "重装", "狙击", "术师", "医疗", "辅助", "特种"]
# 技能等级在 wikitext 中的键名
SKILL_LEVEL_KEYS = {
    "7": "技能7",
    "M1": "技能专精1",
    "M2": "技能专精2",
    "M3": "技能专精3",
}
# 技能模板名：老干员用 {{技能}}，较新/重制过的干员用 {{技能2}}（偶见 {{技能3}}）
SKILL_TEMPLATE_NAMES = {"技能", "技能2", "技能3"}


@dataclass
class StatBlock:
    level: int = 0
    hp: int = 0
    atk: int = 0
    defense: int = 0
    res: int = 0


@dataclass
class Talent:
    group: str = ""
    name: str = ""
    condition: str = ""
    desc: str = ""
    potential_desc: str = ""


@dataclass
class SkillLevel:
    desc: str = ""
    sp_init: str = ""
    sp_cost: str = ""
    duration: str = ""


@dataclass
class Skill:
    name: str = ""
    sp_type: str = ""
    trigger_type: str = ""
    level: int = 0          # 开放等级 0/1/2
    range_id: str = ""
    icon: str = ""
    levels: Dict[str, SkillLevel] = field(default_factory=dict)
    mastery_materials: List[List["Material"]] = field(default_factory=list)  # M1/M2/M3
    remark: str = ""


@dataclass
class BaseSkill:
    name: str = ""
    room: str = ""
    stage: str = ""
    desc: str = ""
    icon_id: str = ""


@dataclass
class Material:
    name: str = ""
    qty: str = ""


@dataclass
class Module:
    name: str = ""
    icon: str = ""
    type_icon: str = ""
    type_label: str = ""
    stage_stats: List[Dict[str, str]] = field(default_factory=list)  # [{hp,atk,def,res}]
    trait_added: bool = False
    trait: str = ""
    talent_updates: List[str] = field(default_factory=list)
    materials: List[List[Material]] = field(default_factory=list)  # 1/2/3 级
    unlock_level: int = 0
    tasks: List[str] = field(default_factory=list)


@dataclass
class Operator:
    name: str = ""
    name_en: str = ""
    name_jp: str = ""
    char_id: str = ""
    rarity: int = 5
    profession: str = ""
    branch: str = ""
    position: str = ""
    tags: List[str] = field(default_factory=list)
    trait: str = ""
    painter: str = ""
    cv_cn: str = ""
    nation: str = ""
    org: str = ""
    team: str = ""
    obtain: str = ""
    obtain_time: str = ""
    obtain_detail: str = ""
    is_class_change: bool = False
    redeploy: str = ""
    cost: str = ""
    block: str = ""
    atk_interval: str = ""
    elite: Dict[str, StatBlock] = field(default_factory=dict)  # e0/e1/e2
    trust: Dict[str, int] = field(default_factory=dict)
    potentials: List[str] = field(default_factory=list)
    talents: List[Talent] = field(default_factory=list)
    skills: List[Skill] = field(default_factory=list)
    base_skills: List[BaseSkill] = field(default_factory=list)
    elite_materials: Dict[str, List[Material]] = field(default_factory=dict)
    skill_materials: Dict[str, List[Material]] = field(default_factory=dict)
    modules: List[Module] = field(default_factory=list)
    profile: Dict[str, str] = field(default_factory=dict)
    source_url: str = ""

    @property
    def rarity_cn(self) -> str:
        return RARITY_CN.get(self.rarity, str(self.rarity + 1))

    def max_stats(self, elite: str = "e2") -> Optional[StatBlock]:
        return self.elite.get(elite)


def _stat_from(params: Dict[str, str], prefix: str, level: int) -> StatBlock:
    return StatBlock(
        level=level,
        hp=wt.parse_int(params.get(f"{prefix}_生命上限", "")),
        atk=wt.parse_int(params.get(f"{prefix}_攻击", "")),
        defense=wt.parse_int(params.get(f"{prefix}_防御", "")),
        res=wt.parse_int(params.get(f"{prefix}_法术抗性", "")),
    )


def parse_operator(wikitext: str, page_name: str = "") -> Operator:
    """解析 PRTS 干员页面 wikitext。"""
    src = wt.strip_comments(wikitext)
    op = Operator(name=page_name)
    op.source_url = (
        f"https://prts.wiki/w/{urllib.parse.quote(page_name.replace(' ', '_'), safe='/:')}"
        if page_name
        else ""
    )

    # ---- 干员信息 CharinfoV2 ----
    found_charinfo = False
    has_class_change_flag = False
    for _name, body, _s, _e in wt.find_templates(src, {"CharinfoV2", "干员信息"}):
        found_charinfo = True
        _n, p, _pos = wt.parse_template(body)
        op.name = wt.strip_markup(p.get("干员名", "")) or op.name
        op.name_en = wt.strip_markup(p.get("干员外文名", ""))
        op.name_jp = wt.strip_markup(p.get("干员名jp", ""))
        op.char_id = wt.strip_markup(p.get("干员id", ""))
        has_class_change_flag = bool(wt.strip_markup(p.get("升变", "")))
        op.rarity = max(0, min(5, wt.parse_int(p.get("稀有度", "5"), 5)))
        op.profession = wt.strip_markup(p.get("职业", ""))
        op.branch = wt.strip_markup(p.get("分支", ""))
        op.position = wt.strip_markup(p.get("位置", ""))
        op.tags = [t.strip() for t in re.split(r"[，,、]", wt.strip_markup(p.get("标签", ""))) if t.strip()]
        op.trait = wt.strip_markup(p.get("特性", ""))
        op.painter = wt.strip_markup(p.get("画师", ""))
        op.cv_cn = wt.strip_markup(p.get("中文配音", ""))
        op.nation = wt.strip_markup(p.get("所属国家", ""))
        op.org = wt.strip_markup(p.get("所属组织", ""))
        op.team = wt.strip_markup(p.get("所属团队", ""))
        break
    if not found_charinfo:
        # 非干员页面（如「源石」「公开招募」「剧情」）不含干员信息模板，置空 name 防伪干员卡
        op.name = ""
        return op

    # ---- 获得方式 ----
    for _name, body, _s, _e in wt.find_templates(src, {"干员获得方式", "获得方式"}):
        _n, p, _pos = wt.parse_template(body)
        op.obtain = wt.strip_markup(p.get("获得方式", ""))
        op.obtain_time = wt.strip_markup(p.get("上线时间", ""))
        raw_override = re.sub(r"\s+", " ", wt.strip_markup(p.get("覆盖", ""))).strip()
        op.obtain_detail = re.sub(r"([\u4e00-\u9fff])([A-Za-z0-9])", r"\1 \2", raw_override)
        break

    # ---- 属性 ----
    for _name, body, _s, _e in wt.find_templates(src, {"属性"}):
        _n, p, _pos = wt.parse_template(body)
        op.redeploy = wt.strip_markup(p.get("再部署", ""))
        op.cost = wt.strip_markup(p.get("部署费用", ""))
        op.block = wt.strip_markup(p.get("阻挡数", ""))
        op.atk_interval = wt.strip_markup(p.get("攻击速度", ""))
        op.trust = {
            "hp": wt.parse_int(p.get("信赖加成_生命上限", "")),
            "atk": wt.parse_int(p.get("信赖加成_攻击", "")),
            "def": wt.parse_int(p.get("信赖加成_防御", "")),
        }
        for key, prefix in (("e0", "精英0"), ("e1", "精英1"), ("e2", "精英2")):
            maxlv = wt.parse_int(p.get(f"{prefix}_满级", "0"))
            if maxlv:
                op.elite[key] = _stat_from(p, f"{prefix}_满级", maxlv)
        break

    # ---- 潜能 ----
    for _name, body, _s, _e in wt.find_templates(src, {"潜能提升"}):
        _n, p, _pos = wt.parse_template(body)
        for i in range(2, 7):
            val = wt.strip_markup(p.get(f"潜能{i}", ""))
            if val:
                op.potentials.append(val)
        break

    # ---- 天赋 ----
    for _name, body, _s, _e in wt.find_templates(src, {"天赋列表3", "天赋列表", "天赋列表2"}):
        _n, p, _pos = wt.parse_template(body)
        group = wt.strip_markup(p.get("天赋", ""))
        for i in range(1, 9):
            tname = wt.strip_markup(p.get(f"天赋{i}", ""))
            desc = wt.strip_markup(p.get(f"天赋{i}效果", ""))
            if not tname and not desc:
                continue
            op.talents.append(
                Talent(
                    group=group,
                    name=tname,
                    condition=wt.strip_markup(p.get(f"天赋{i}条件", "")),
                    desc=desc,
                    potential_desc=wt.strip_markup(p.get(f"潜能增强_天赋{i}效果", "")),
                )
            )

    # ---- 技能 ----
    skill_icon_names: List[str] = []
    # 技能图标名来自渲染后的 classname，无法在 wikitext 里取到，用“技能_<技能名>”
    for _name, body, _s, _e in wt.find_templates(src, SKILL_TEMPLATE_NAMES):
        _n, p, _pos = wt.parse_template(body)
        sname = wt.strip_markup(p.get("技能名", ""))
        if not sname:
            continue
        skill = Skill(
            name=sname,
            sp_type=wt.strip_markup(p.get("技能类型1", "")),
            trigger_type=wt.strip_markup(p.get("技能类型2", "")),
            range_id=wt.strip_markup(p.get("技能范围", "")),
            remark=wt.strip_markup(p.get("备注", "")),
        )
        for lvl_key, prefix in SKILL_LEVEL_KEYS.items():
            skill.levels[lvl_key] = SkillLevel(
                desc=wt.strip_markup(p.get(f"{prefix}描述", "")),
                sp_init=wt.strip_markup(p.get(f"{prefix}初始", "")),
                sp_cost=wt.strip_markup(p.get(f"{prefix}消耗", "")),
                duration=wt.strip_markup(p.get(f"{prefix}持续", "")),
            )
        op.skills.append(skill)
        skill_icon_names.append(sname)

    # 技能开放等级：wikitext 中是 '''技能1（精英0开放）''' 这样的粗体行，按明确槽位序号回填避免缺行错位
    opens = re.findall(r"'''技能(\d+)（精英(\d)开放）'''", src)
    for slot_str, elite_lv in opens:
        idx = int(slot_str) - 1
        if 0 <= idx < len(op.skills):
            op.skills[idx].level = int(elite_lv)

    # ---- 后勤技能 ----
    for _name, body, _s, _e in wt.find_templates(src, {"后勤技能"}):
        _n, p, _pos = wt.parse_template(body)
        for g in (1, 2, 3):
            for s in (1, 2, 3):
                bname = wt.strip_markup(p.get(f"后勤技能{g}-{s}", ""))
                if not bname:
                    continue
                op.base_skills.append(
                    BaseSkill(
                        name=bname,
                        room=wt.strip_markup(p.get(f"后勤技能{g}-{s}房间", "")),
                        stage=wt.strip_markup(p.get(f"后勤技能{g}-{s}阶段", "")),
                        desc=wt.strip_markup(p.get(f"后勤技能{g}-{s}描述", "")),
                        icon_id=wt.strip_markup(p.get(f"后勤技能{g}-{s}图标", "")),
                    )
                )

    # ---- 精英化 / 技能材料 ----
    for _name, body, _s, _e in wt.find_templates(src, {"精英化材料"}):
        _n, p, _pos = wt.parse_template(body)
        for key in ("精1", "精2"):
            if p.get(key):
                op.elite_materials[key] = [Material(n, q) for n, q in wt.parse_materials(p[key])]
        break

    # 阿米娅升变形态（近卫 / 医疗等）：带 {{异格干员/升变}} 且无独立精英化材料（术师本体含精一/精二材料不受影响）
    has_class_change_tpl = bool(wt.find_templates(src, {"异格干员/升变"}))
    op.is_class_change = bool((has_class_change_tpl or has_class_change_flag) and not op.elite_materials)

    for _name, body, _s, _e in wt.find_templates(src, {"技能升级材料"}):
        _n, p, _pos = wt.parse_template(body)
        for key, val in p.items():
            op.skill_materials[key] = [Material(n, q) for n, q in wt.parse_materials(val)]
        break

    # 专精材料：键名形如 一8/一9/一10（技能槽一/二/三 × 专精1/2/3）
    for idx, numeral in enumerate(("一", "二", "三")):
        if idx >= len(op.skills):
            break
        stages: List[List[Material]] = []
        for level in ("8", "9", "10"):
            stages.append(op.skill_materials.get(f"{numeral}{level}", []))
        if any(stages):
            op.skills[idx].mastery_materials = stages

    # ---- 模组 ----
    mod_sec = wt.section(src, "模组", 2)
    mod_subs = wt.subsections(mod_sec, 3) if mod_sec else []
    if mod_sec and not mod_subs:
        mod_subs = [("", mod_sec)]
    for sub_title, sub_body in mod_subs:
        for _name, body, _s, _e in wt.find_templates(sub_body, {"模组"}):
            _n, p, _pos = wt.parse_template(body)
            mod = Module(
                name=wt.strip_markup(p.get("名称", sub_title)),
                icon=wt.strip_markup(p.get("模组图标", "")),
                type_icon=wt.strip_markup(p.get("类型图标", "")),
                type_label=wt.strip_markup(p.get("类型", "")),
                trait_added=bool(p.get("特性追加")),
                trait=wt.strip_markup(p.get("特性", "")),
                unlock_level=wt.parse_int(p.get("解锁等级", "0")),
            )
            for lvl in ("", "2", "3"):
                mod.stage_stats.append(
                    {
                        "hp": wt.strip_markup(p.get(f"生命{lvl}", "")),
                        "atk": wt.strip_markup(p.get(f"攻击{lvl}", "")),
                        "def": wt.strip_markup(p.get(f"防御{lvl}", "")),
                        "res": wt.strip_markup(p.get(f"法术抗性{lvl}", "")),
                    }
                )
            for lvl in ("2", "3"):
                t = wt.strip_markup(p.get(f"天赋{lvl}", ""))
                if t:
                    mod.talent_updates.append(t)
            stage_mats = [
                [Material(n, q) for n, q in wt.parse_materials(p[f"材料消耗{lvl}"])]
                if p.get(f"材料消耗{lvl}")
                else []
                for lvl in ("", "2", "3")
            ]
            while stage_mats and not stage_mats[-1]:
                stage_mats.pop()
            mod.materials = stage_mats
            for i in (1, 2):
                task = wt.strip_markup(p.get(f"任务{i}", ""))
                if task:
                    mod.tasks.append(task)
            op.modules.append(mod)

    # ---- 档案（兼容 PRTS {{人员档案}} 模板与历史 {{干员档案}} 键名）----
    prof_body = wt.section(src, "干员档案", 2) or wt.section(src, "人员档案", 2) or src
    for _name, body, _s, _e in wt.find_templates(prof_body, {"人员档案", "干员档案"}):
        _n, p, _pos = wt.parse_template(body)
        for key in (
            "基础档案", "综合体检测试", "客观履历", "临床诊断分析", "晋升记录",
            "档案1文本", "档案2文本", "档案3文本", "档案4文本",
            "档案1", "档案2", "档案3", "档案4",
        ):
            val = wt.strip_markup(p.get(key, ""))
            if val:
                norm_key = key[:-2] if key.endswith("文本") else key
                op.profile.setdefault(norm_key, val)
        break
    return op


# =========================================================================
# 敌人数据模型与解析器
# =========================================================================

_ENEMY_IMMUNITY_FIELDS = (
    ("眩晕抗性", "眩晕"),
    ("沉默抗性", "沉默"),
    ("沉睡抗性", "沉睡"),
    ("冻结抗性", "冻结"),
    ("浮空抗性", "浮空"),
    ("战栗抗性", "战栗"),
    ("恐惧抗性", "恐惧"),
    ("麻痹抗性", "麻痹"),
    ("诱导抗性", "诱导"),
    ("传送抗性", "传送"),
    ("缚地抗性", "缚地"),
)

_AVG_IMG_RE = re.compile(r"\[\[(?:文件|File):([^|\]]+\.(?:png|jpg|jpeg|webp))", re.I)


@dataclass
class EnemySkill:
    name: str = ""
    desc: str = ""
    sp_init: str = ""
    sp_cost: str = ""


@dataclass
class EnemyLevel:
    index: int = 0
    hp: str = ""
    atk: str = ""
    defense: str = ""
    res: str = ""
    move_speed: str = ""
    atk_speed: str = ""
    atk_interval: str = ""
    hp_regen: str = ""
    weight: str = ""
    life_point: str = ""
    range_radius: str = ""
    elemental_res: str = ""
    damage_res: str = ""
    immunities: List[str] = field(default_factory=list)
    vulnerabilities: List[str] = field(default_factory=list)
    skills: List[EnemySkill] = field(default_factory=list)
    talent: str = ""


@dataclass
class Enemy:
    enemy_id: str = ""
    name: str = ""
    code_index: str = ""
    rank: str = ""          # 领袖 / 精英 / 普通
    desc: str = ""
    damage_type: str = ""
    attack_type: str = ""
    motion: str = ""
    race: str = ""
    ability: str = ""
    appear: str = ""
    portrait_file: str = ""
    levels: List[EnemyLevel] = field(default_factory=list)
    source_url: str = ""


def parse_enemy(wikitext: str, page_name: str = "") -> Enemy:
    """解析 PRTS 敌人页面 wikitext（{{敌人信息/common2}} + {{敌人信息/levelcontent}}）。"""
    src = wt.strip_comments(wikitext)
    enemy = Enemy(name=page_name)
    enemy.source_url = (
        f"https://prts.wiki/w/{urllib.parse.quote(page_name.replace(' ', '_'), safe='/:')}"
        if page_name
        else ""
    )

    # 页面顶部可选剧情立绘（如 Avg avg npc 025 1.png）
    head_part = re.split(r"==[ \t]*级别", src, maxsplit=1)[0]
    m_img = _AVG_IMG_RE.search(head_part)
    if m_img:
        enemy.portrait_file = m_img.group(1).strip()

    # ---- 基础信息 common2 ----
    found_common = False
    for _name, body, _s, _e in wt.find_templates(src, {"敌人信息/common2", "敌人信息/common", "敌方信息"}):
        found_common = True
        _n, p, _pos = wt.parse_template(body)
        enemy.enemy_id = wt.strip_markup(p.get("id", ""))
        enemy.name = wt.strip_markup(p.get("名称", "")) or enemy.name
        enemy.code_index = wt.strip_markup(p.get("index", ""))
        enemy.rank = wt.strip_markup(p.get("地位级别", "")) or wt.strip_markup(p.get("地位", ""))
        enemy.desc = wt.strip_markup(p.get("描述", ""))
        enemy.damage_type = wt.strip_markup(p.get("伤害类型", ""))
        enemy.attack_type = wt.strip_markup(p.get("攻击方式", ""))
        enemy.motion = wt.strip_markup(p.get("行动方式", ""))
        enemy.race = wt.strip_markup(p.get("种类", ""))
        enemy.ability = wt.strip_markup(p.get("能力修正", "") or p.get("能力", ""))
        enemy.appear = wt.strip_markup(p.get("登场活动", ""))
        break

    # ---- 各级别详细数值与机制 levelcontent ----
    base_params: Dict[str, str] = {}
    for _name, body, _s, _e in wt.find_templates(src, {"敌人信息/levelcontent"}):
        _n, p, _pos = wt.parse_template(body)
        merged = dict(base_params)
        for k, v in p.items():
            if v != "":
                merged[k] = v
        # 逐级链式继承（Lv.0 → Lv.1 → Lv.2），避免中间级改过的字段在后续等级回退为 Lv.0
        base_params = dict(merged)

        lv_idx = wt.parse_int(p.get("index", str(len(enemy.levels))), len(enemy.levels))
        immunities: List[str] = []
        vulnerabilities: List[str] = []
        seen_imm_keys = set()
        for field_key, label in _ENEMY_IMMUNITY_FIELDS:
            seen_imm_keys.add(field_key)
            val = wt.strip_markup(merged.get(field_key, ""))
            if val == "有":
                immunities.append(label)
            elif val == "无":
                vulnerabilities.append(label)
        # 动态兼容 PRTS 后续新增的其他「XX抗性」状态字段，避免硬编码静默遗漏
        for field_key, raw_val in merged.items():
            if field_key in seen_imm_keys or not field_key.endswith("抗性"):
                continue
            if field_key in ("法术抗性", "元素抗性"):
                continue
            label = field_key[:-2].strip()
            val = wt.strip_markup(raw_val)
            if label and val == "有":
                immunities.append(label)
            elif label and val == "无":
                vulnerabilities.append(label)

        skills: List[EnemySkill] = []
        for si in range(0, 12):
            sname = wt.strip_markup(merged.get(f"技能{si}", "")).replace("\n", " ")
            sdesc = wt.strip_markup(merged.get(f"技能{si}效果", ""))
            if not sname and not sdesc:
                continue
            sp_init = wt.strip_markup(merged.get(f"技能{si}初始", ""))
            sp_cost = wt.strip_markup(merged.get(f"技能{si}消耗", ""))
            # PRTS 用 9999 / / / - 表示被动或特定血线触发、不走常规技力充能
            if sp_init in ("9999", "99999", "/", "-", "—", "无"):
                sp_init = ""
            if sp_cost in ("9999", "99999", "/", "-", "—", "无"):
                sp_cost = ""
            skills.append(EnemySkill(name=sname or f"技能 {si + 1}", desc=sdesc, sp_init=sp_init, sp_cost=sp_cost))

        lvl = EnemyLevel(
            index=lv_idx,
            hp=wt.strip_markup(merged.get("最大生命值", "")),
            atk=wt.strip_markup(merged.get("攻击力", "")),
            defense=wt.strip_markup(merged.get("防御力", "")),
            res=wt.strip_markup(merged.get("法术抗性", "")),
            move_speed=wt.strip_markup(merged.get("移动速度", "")),
            atk_speed=wt.strip_markup(merged.get("攻击速度", "")),
            atk_interval=wt.strip_markup(merged.get("攻击间隔", "")),
            hp_regen=wt.strip_markup(merged.get("生命恢复速度", "")),
            weight=wt.strip_markup(merged.get("重量等级", "")),
            life_point=wt.strip_markup(merged.get("数量", "")),
            range_radius=wt.strip_markup(merged.get("攻击范围半径", "")),
            elemental_res=wt.strip_markup(merged.get("元素抗性", "")),
            damage_res=wt.strip_markup(merged.get("损伤抵抗", "")),
            immunities=immunities,
            vulnerabilities=vulnerabilities,
            skills=skills,
            talent=wt.strip_markup(merged.get("天赋", "")),
        )
        enemy.levels.append(lvl)
        if not enemy.rank:
            enemy.rank = wt.strip_markup(merged.get("地位", ""))
        if not enemy.race:
            enemy.race = wt.strip_markup(merged.get("种类", ""))

    if not found_common and not enemy.levels:
        enemy.name = ""
    return enemy
