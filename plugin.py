"""憧憬成为明日方舟糕手 —— MaiBot 插件。

做四件事：

* **干员卡片**：名称/绰号识别 → PRTS 数值渲染成干员数据卡图片
* **材料卡片**：某材料在哪一关刷最好 → 企鹅物流掉率 × 一图流材料估值，综合效率推荐图
* **公招截图识图**：收到「公开招募」界面截图 → 自动认出已选标签 → 4~6★ 组合可能性图
* **版本日历**：``#ark 日历`` → 刚结束/进行中/即将开启的活动与卡池；含 WebUI 控制台页面，
  以及「活动结束前一天 16:00 后」向播报白名单群主动提醒

另有基础设施：后台定时更新数据、群聊/私聊分离的黑白名单、``#ark 帮助`` 与 ``#ark 状态``。
协议层只做收发，所有业务逻辑在 ``arkmaster`` 包里。
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, cast

from maibot_sdk import API, Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo, ToolParamType

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:  # 保证 arkmaster 包可导入
    sys.path.insert(0, str(_HERE))

from arkmaster.net import atomic_write_text as _atomic_write_text  # noqa: E402
from arkmaster.service import ArkService, ServiceConfig  # noqa: E402

PLUGIN_ID = "github.arkmaster.arknights-master"
# 与 _manifest.json 的 version 保持一致；改了配置结构（增删字段、改默认值语义）就递增它
CONFIG_VERSION = "2.5.1"

# 会话号形如 qq_group_700000001 / qq_private_10001
_SESSION_RE = re.compile(
    r"^(?P<platform>[A-Za-z]+)[_:/](?P<chat>group|private|guild|channel|discuss|friend)[_:/](?P<id>\w+)$"
)
# 这些 chat 类型算「群聊」
_GROUP_CHATS = {"group", "guild", "channel", "discuss"}
# 常见干员简称：不算整齐的名字也常被拿来提问
_SHORT_NAMES = ("小羊", "桃子", "狗子", "老玛", "银老板", "陈sir", "黑丝羊")
# 自然语言触发必须带「明确想查数据」的意图：光提到干员名不算。
# ↓ 数据名词：说出来就是要看数值卡
_INTENT_DATA_WORDS = (
    "数值", "面板", "属性", "数据", "资料", "白值", "技能", "天赋", "模组", "专精",
    "精英化", "潜能", "立绘", "练度", "攻击间隔", "阻挡数", "部署费用", "再部署",
    "生命上限", "法抗", "基建技能", "后勤技能",
)
# ↓ 请求动词：这是让我去查，而不是在聊
_INTENT_REQUEST_WORDS = (
    "帮我", "帮忙", "请问", "问一下", "问下", "查一下", "查下", "查查", "查询",
    "看看", "看一下", "看下", "介绍一下", "介绍下", "分析", "告诉我", "发一下",
    "来一张", "贴一下",
)
# ↓ 评价类疑问：必须配合问号/吗/呢 才算（避免「塔露拉好强」这种感叹被当成提问）
_INTENT_QUESTION_WORDS = (
    "怎么样", "如何", "强不强", "厉害吗", "好用吗", "值不值得", "值得练",
    "要不要练", "能不能练", "厉害不", "好用不",
)
# 从整句里抠干员名时要去掉的语气/动词（长的排前面，避免「看看」被拆成「看」）
_NAME_NOISE = (
    "帮我看看", "帮我看", "我想知道", "请问一下", "请问", "麻烦", "看一下", "看下", "看看",
    "查一下", "查查", "查询", "干员", "明日方舟", "方舟", "的", "资料", "数据", "信息",
)
# 从整句里抠材料名时要去掉的词
_ITEM_NOISE = (
    "在哪里刷最好", "在哪刷最好", "在哪刷", "哪里刷", "哪个关卡", "哪一关", "哪关", "刷什么",
    "掉落率", "掉率", "概率", "理智", "关卡", "最好", "材料", "比较", "一点", "时候",
    "去哪里", "在哪", "最好刷", "刷", "打", "掉", "出", "的", "吗", "呢", "在", "里",
)
# 出现「刷/掉/去哪」这类字眼的材料名前缀才算想查刷取（防止「固源岩」单独出现就发图）
_DROP_INTENT_WORDS = (
    "刷", "肝", "掉率", "掉落", "掉么", "哪里出", "哪关", "哪一关", "哪个关卡",
    "在哪", "去哪", "怎么得", "怎么拿", "怎么刷", "怎么获得", "哪里多", "哪里好",
)
def _has_data_intent(text: str) -> bool:
    """这句话是不是在明确要数据（而不是单纯提到干员名）。

    判定：出现数据名词 / 请求动词 → 是；评价类疑问只有配合问号或「吗/呢」才算。
    「塔露拉」「塔露拉好帅」「我抽到塔露拉了」这类都返回 False，插件不接话。
    """
    raw = str(text or "")
    if any(word in raw for word in _INTENT_DATA_WORDS):
        return True
    if any(word in raw for word in _INTENT_REQUEST_WORDS):
        return True
    if any(word in raw for word in _INTENT_QUESTION_WORDS):
        return any(mark in raw for mark in ("?", "？", "吗", "呢"))
    return False


# 钩子返回值：abort 会终止该条消息的后续链路（不会再进 MaiSaka / 大模型），
# 从而保证插件发完之后机器人不会重复发图、也不会对图片发表评论。
# 依据：src/plugin_runtime/host/hook_dispatcher.py 的 _normalize_action 只认 continue/abort，
# 且 chat.receive.after_process 的 allow_abort=True。
_ABORT: Dict[str, Any] = {"action": "abort"}
# 同一查询的去重窗口（秒）：钩子与工具同时命中时只发一次
# 同一会话同一次查询的去重窗口（秒）：钩子发过图后，工具入口不再重复发
_DEDUPE_TTL = 8.0
# 自动更新循环的检查节拍（秒）：每轮重读配置，所以改间隔不用重启任务
_AUTO_SYNC_TICK = 60.0
# 活动到期播报：东八区、检查节拍
_CN_TZ = timezone(timedelta(hours=8))
_BROADCAST_TICK = 60.0
# 错过提醒窗口（机器人那段时间不在线）后，还愿意补一句「已经结束」的宽限时长
_MISS_GRACE = 12 * 3600.0
# 已播报记录保留时长（秒）：超过 30 天的旧条目自动清理，避免 broadcast_state.json 无限增长
_ANNOUNCED_TTL = 30 * 86400.0


# =========================================================================
# 配置
# =========================================================================


def _ui(label: str, hint: str = "", **extra: Any) -> Dict[str, Any]:
    """构造字段的 ``json_schema_extra``。

    MaiBot 设置界面的字段标题取 ``label``（缺省时回落到英文键名），
    副标题取 ``hint``，因此每个字段都要显式给中文 ``label`` 才能全中文显示。
    """

    extra["label"] = label
    if hint:
        extra["hint"] = hint
    return extra


class PluginSectionConfig(PluginConfigBase):
    """``[plugin]`` 是 MaiBot 的保留节：必须存在且带 config_version，否则配置校验不通过。"""

    __ui_label__ = "插件信息"
    __ui_icon__ = "info"
    __ui_order__ = -1

    enabled: bool = Field(
        default=True,
        description="关掉后插件不再响应任何指令与工具调用，但会保留缓存文件",
        json_schema_extra=_ui("启用插件", "总开关。关闭后不会响应消息，也不向大模型暴露工具"),
    )
    config_version: str = Field(
        default=CONFIG_VERSION,
        description="配置结构版本号，MaiBot 用它判断是否需要迁移配置，请勿随意修改",
        json_schema_extra=_ui(
            "配置版本",
            "由插件维护，升级插件时会自动迁移；手动改小会导致旧字段被重新补默认值",
            rows=1,
        ),
    )


class BasicConfig(PluginConfigBase):
    """指令与触发方式。"""

    __ui_label__ = "基础设置"
    __ui_icon__ = "settings"
    __ui_order__ = 0

    command_prefixes: List[str] = Field(
        default=["#ark", "/ark", "ark"],
        description="强制指令前缀列表，命中任意一个就开始查询；留空则只走自然语言工具调用",
        json_schema_extra=_ui(
            "指令前缀",
            "每行一个。默认 #ark 与 /ark 都认，群聊里直接打 /ark 逻各斯 就能出图",
            placeholder="#ark",
            min_items=0,
        ),
    )
    group_auto_reply: bool = Field(
        default=True,
        description="不带前缀时，识别到明确的明日方舟话题是否自动回答（群聊与私聊都生效）",
        json_schema_extra=_ui(
            "自然语言自动回答",
            "开启后说「公招 减速 狙击」「刷固源岩去哪」「帮我看看逻各斯的数值」这类话会直接作答，"
            "效果与带前缀一致（发完即结束，不会被大模型再点评）；关闭后只能靠前缀或大模型主动调用工具",
        ),
    )
    log_queries: bool = Field(
        default=False,
        description="是否在日志里记录每次查询内容（排查问题时打开）",
        json_schema_extra=_ui("记录查询日志", "排查用：把每次解析出的查询类型与参数写进日志"),
    )
    scan_recruit_image: bool = Field(
        default=True,
        description="有人发公开招募界面截图时，自动识别标签并生成组合可能性图",
        json_schema_extra=_ui(
            "识别公招截图",
            "开启后把「公开招募」界面截图发到群里，插件自动认出已选标签并回一张组合可能性图；"
            "认不出标签的普通图片不会被理会",
        ),
    )
    cache_dir: str = Field(
        default="",
        description="数据缓存目录（留空则使用插件目录下的 data/cache）",
        json_schema_extra=_ui(
            "缓存目录",
            "留空最省事；要放别的盘就写绝对路径，例如 D:/maibot_cache/arknights",
            placeholder="（留空 = 插件目录/data/cache）",
        ),
    )


class RenderConfig(PluginConfigBase):
    """干员数据卡的渲染与发送。"""

    __ui_label__ = "干员卡片渲染"
    __ui_icon__ = "image"
    __ui_order__ = 1

    send_image: bool = Field(
        default=True,
        description="是否发送渲染好的干员数据卡图片",
        json_schema_extra=_ui("发送图片", "关闭后只回纯文本数值摘要"),
    )
    max_width: int = Field(
        default=1080,
        description="卡片画布宽度（像素），建议 900~1400",
        json_schema_extra=_ui("卡片宽度", "像素。移动端 1080 最清晰，太宽会被聊天软件压缩", min=600, max=2000, step=20),
    )
    timeout_sec: float = Field(
        default=45.0,
        description="单次渲染 + 取图的总超时（秒），超时则降级为纯文本",
        json_schema_extra=_ui("渲染超时", "秒。首次查询要下载立绘与图标，超时可以调大", min=5, max=180, step=5),
    )
    text_fallback: bool = Field(
        default=True,
        description="发图失败时是否降级为纯文本数值摘要",
        json_schema_extra=_ui("失败降级文本", "图片发不出去时改为发送文字版数值"),
    )


class DataConfig(PluginConfigBase):
    """PRTS / 企鹅物流 / 一图流 三个数据源的缓存与取样参数。"""

    __ui_label__ = "数据源"
    __ui_icon__ = "database"
    __ui_order__ = 2

    prts_ttl_hours: float = Field(
        default=168.0,
        description="PRTS wiki 缓存有效期（小时，默认 7 天）",
        json_schema_extra=_ui("PRTS 缓存时间", "小时。干员数据变动不频繁，168 小时足够", min=1, max=720, step=1),
    )
    drops_ttl_hours: float = Field(
        default=6.0,
        description="企鹅物流掉率缓存有效期（小时）",
        json_schema_extra=_ui("掉率缓存时间", "小时。掉率每天在变，建议 4~12", min=0.5, max=72, step=0.5),
    )
    yituliu_ttl_hours: float = Field(
        default=12.0,
        description="一图流材料估值缓存有效期（小时）",
        json_schema_extra=_ui("估值缓存时间", "小时。材料理智价值变化慢，12 小时足够", min=0.5, max=168, step=0.5),
    )
    sample_size: int = Field(
        default=300,
        description="一图流材料估值取样量（接口要求不小于 50）",
        json_schema_extra=_ui("估值取样量", "越大越稳但越慢，接口最小值 50", min=50, max=2000, step=10),
    )
    min_samples: int = Field(
        default=30,
        description="企鹅物流掉率统计的最小样本量，低于该次数的关卡会被过滤",
        json_schema_extra=_ui("最小样本量", "样本太少时掉率不可信，30 是保守值", min=1, max=10000, step=1),
    )
    include_event_stages: bool = Field(
        default=True,
        description="刷材料推荐里是否包含当期活动关卡",
        json_schema_extra=_ui(
            "包含当期活动关卡",
            "默认开启：材料在活动关更划算时能一起推荐出来；活动结束后这些关卡会自动消失",
        ),
    )


class BroadcastConfig(PluginConfigBase):
    """活动到期提醒：在活动结束前一天的设定时刻之后，向播报白名单群推一张日历图。"""

    __ui_label__ = "活动提醒播报"
    __ui_icon__ = "megaphone"
    __ui_order__ = 5

    enabled: bool = Field(
        default=True,
        description="是否开启活动即将结束的主动播报",
        json_schema_extra=_ui(
            "开启活动提醒",
            "开启后，活动/卡池结束前一天的设定时刻之后，插件会向「播报白名单群」发一张日历图提醒",
        ),
    )
    group_ids: List[str] = Field(
        default=[],
        description="播报白名单群：只往这些群里主动推提醒",
        json_schema_extra=_ui(
            "播报白名单群",
            "每行一个群号；群号可在那群里发「#ark 状态」查。留空则不播报任何群",
            placeholder="700000001",
        ),
    )
    at_hour: int = Field(
        default=16,
        ge=0,
        le=23,
        description="活动结束前一天的几点之后才开始播报",
        json_schema_extra=_ui(
            "当天几点后播报",
            "默认 16（下午四点）：16:00 以后才会推提醒，凌晨不会打扰",
            min=0,
            max=23,
            step=1,
        ),
    )
    hours_before: int = Field(
        default=24,
        ge=1,
        le=168,
        description="离结束只剩多少小时以内才提醒",
        json_schema_extra=_ui(
            "提前小时数",
            "默认 24：结束前一天提醒。改大会更早提醒（最多 168 小时＝一周）",
            min=1,
            max=168,
            step=1,
        ),
    )
    include_banners: bool = Field(
        default=True,
        description="卡池结束前是否也提醒",
        json_schema_extra=_ui("卡池也提醒", "开启后寻访卡池到期也会一起播报"),
    )
    notify_start: bool = Field(
        default=True,
        description="活动/卡池开始时是否也播报",
        json_schema_extra=_ui("开播也提醒", "开启后活动或卡池刚开启时也会推一条播报"),
    )
    platform: str = Field(
        default="qq",
        description="播报用的平台名，用于推算群会话号（一般不用改）",
        json_schema_extra=_ui("平台", "默认 qq；换了适配器才需要改", placeholder="qq"),
    )
    persona: bool = Field(
        default=True,
        description="用人设语气补一段文字播报",
        json_schema_extra=_ui(
            "人设语气文字",
            "开启后由 MaiBot 自己的回复人设写一两句口语化提醒；关闭则发固定格式的清单文案",
        ),
    )
    timeout_sec: float = Field(
        default=30.0,
        ge=5,
        le=180,
        description="人设文案生成的超时秒数",
        json_schema_extra=_ui("文案超时", "人设文案生成最多等多久；超时就用固定文案", min=5, max=180, step=5),
    )


class PermissionConfig(PluginConfigBase):
    """谁能触发高开销操作。"""

    __ui_label__ = "权限"
    __ui_icon__ = "key"
    __ui_order__ = 6

    admin_users: List[str] = Field(
        default=[],
        description="管理员 QQ 号，可无视黑白名单使用插件",
        json_schema_extra=_ui("管理员 QQ", "每行一个 QQ 号；留空表示没人有特权", placeholder="123456789"),
    )


class AccessConfig(PluginConfigBase):
    """黑白名单：群聊与私聊分开配置，谁的名单管谁。"""

    __ui_label__ = "黑白名单"
    __ui_icon__ = "shield"
    __ui_order__ = 7

    mode: Literal["off", "whitelist", "blacklist"] = Field(
        default="off",
        description="名单模式：off 不限制 / whitelist 仅白名单可用 / blacklist 黑名单不可用",
        json_schema_extra=_ui(
            "名单模式",
            "白名单模式：群聊只认「群聊白名单」、私聊只认「私聊白名单」；黑名单模式：名单内的被禁止。黑名单优先于白名单",
        ),
    )
    group_whitelist: List[str] = Field(
        default=[],
        description="群聊白名单（群号），仅白名单模式下生效",
        json_schema_extra=_ui("群聊白名单", "每行一个群号；群号可发「#ark 状态」查", placeholder="700000001"),
    )
    group_blacklist: List[str] = Field(
        default=[],
        description="群聊黑名单（群号），任何模式下都会生效",
        json_schema_extra=_ui("群聊黑名单", "每行一个群号，进黑名单的群一律不响应", placeholder="123456789"),
    )
    private_whitelist: List[str] = Field(
        default=[],
        description="私聊白名单（QQ 号），仅白名单模式下生效，只管私聊",
        json_schema_extra=_ui(
            "私聊白名单",
            "每行一个 QQ 号；只有名单内的人私聊能用。群聊不受这里影响",
            placeholder="10001",
        ),
    )
    private_blacklist: List[str] = Field(
        default=[],
        description="私聊黑名单（QQ 号），任何模式下都会生效，只管私聊",
        json_schema_extra=_ui("私聊黑名单", "每行一个 QQ 号；这些人私聊不响应", placeholder="10002"),
    )
    user_blacklist: List[str] = Field(
        default=[],
        description="全局用户黑名单（QQ 号），任何会话都不响应，优先级最高",
        json_schema_extra=_ui("全局用户黑名单", "每行一个 QQ 号；群里、私聊都屏蔽", placeholder="10001"),
    )
    allow_private: bool = Field(
        default=True,
        description="是否允许私聊使用（关闭后只有群聊能调用）",
        json_schema_extra=_ui("允许私聊", "关掉后私聊发指令不会响应"),
    )
    allow_group: bool = Field(
        default=True,
        description="是否允许群聊使用（关闭后只有私聊能调用）",
        json_schema_extra=_ui("允许群聊", "关掉后群里发指令不会响应"),
    )
    admin_bypass: bool = Field(
        default=True,
        description="管理员是否无视黑白名单",
        json_schema_extra=_ui("管理员豁免", "开启后「权限 → 管理员 QQ」里的人永远可用"),
    )
    refused_hint: str = Field(
        default="",
        description="被名单拦下时回复的话（留空则完全不回复，静默忽略）",
        json_schema_extra=_ui(
            "拦截提示语",
            "留空最省事：被拦下时插件一声不吭，不会暴露自己存在",
            placeholder="这个功能在本群没有开通呢",
            rows=2,
        ),
    )


class SyncConfig(PluginConfigBase):
    """数据自动更新：按设定间隔在后台刷新 PRTS / 企鹅物流 / 一图流 的本地缓存。"""

    __ui_label__ = "自动更新"
    __ui_icon__ = "refresh"
    __ui_order__ = 4

    enabled: bool = Field(
        default=True,
        description="是否开启后台定时更新数据",
        json_schema_extra=_ui(
            "开启自动更新",
            "开启后插件会在后台按间隔重新抓取三个站点的数据，聊天里查询就不用等",
        ),
    )
    interval_hours: int = Field(
        default=24,
        ge=1,
        le=720,
        description="每隔多少小时更新一次数据",
        json_schema_extra=_ui(
            "更新间隔（小时）",
            "1~720 小时。常用：6（跟活动节奏）、12、24（每天一次）、168（每周一次）",
            min=1,
            max=720,
            step=1,
        ),
    )
    run_on_start: bool = Field(
        default=True,
        description="插件启动时，若距上次更新已超过间隔则立即更新一次",
        json_schema_extra=_ui(
            "启动时补更",
            "开启：重启 MaiBot 时如果该更新了就顺手更新；关闭：重启后从头开始计时",
        ),
    )


class KeywordConfig(PluginConfigBase):
    """关键词固定回复（从 325 关键词插件合并而来）。"""

    __ui_label__ = "!?325?!"
    __ui_icon__ = "message"
    __ui_order__ = 8

    enabled: bool = Field(
        default=True,
        description="是否开启关键词固定回复",
        json_schema_extra=_ui("启用关键词回复", "命中关键词后单条固定回复并中止后续链路"),
    )
    keywords: List[str] = Field(
        default=["325是什么意思"],
        description="任一关键词出现在消息文本中即触发（逐条判定）",
        json_schema_extra=_ui("关键词", "消息文本包含其中任一条即触发；留空则关闭此功能"),
    )
    reply_text: str = Field(
        default="",
        description="命中后原样发出的完整文案（单条消息）",
        json_schema_extra=_ui("回复文案", "命中关键词后原样发送，留空则不回复"),
    )
    case_sensitive: bool = Field(
        default=False,
        description="是否区分大小写",
        json_schema_extra=_ui("区分大小写", "默认不区分"),
    )
    reply_in_group: bool = Field(
        default=True,
        description="群聊中是否触发",
        json_schema_extra=_ui("群聊触发", "群聊里命中关键词是否回复"),
    )
    reply_in_private: bool = Field(
        default=True,
        description="私聊中是否触发",
        json_schema_extra=_ui("私聊触发", "私聊里命中关键词是否回复"),
    )
    cooldown_seconds: int = Field(
        default=3,
        ge=0,
        description="同一会话两次固定回复的最小间隔（秒），0 表示不限制",
        json_schema_extra=_ui("冷却秒数", "冷却期内的命中按普通消息放行"),
    )
    echo_guard_phrases: List[str] = Field(
        default=["真拿你没办法，坐好喽"],
        description="消息含这些片段时视为机器人自身回显，直接忽略（防自问自答）",
        json_schema_extra=_ui("回显过滤片段", "回复文案本身含关键词时务必保留"),
    )


class DelayConfig(PluginConfigBase):
    """回复延迟：避免机器人秒回。"""

    __ui_label__ = "回复延迟"
    __ui_icon__ = "clock"
    __ui_order__ = 9

    send_delay_seconds: float = Field(
        default=1.5,
        ge=0.0,
        le=30.0,
        description="插件发出回复前的等待秒数，0 表示立即发送",
        json_schema_extra=_ui(
            "发送延迟（秒）",
            "0~30 秒。命中关键词或查询后先等一会儿再发，避免秒回；只影响本插件发的消息",
            min=0,
            max=30,
            step=0.5,
        ),
    )


class ArknightsConfig(PluginConfigBase):
    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    basic: BasicConfig = Field(default_factory=BasicConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    broadcast: BroadcastConfig = Field(default_factory=BroadcastConfig)
    permission: PermissionConfig = Field(default_factory=PermissionConfig)
    access: AccessConfig = Field(default_factory=AccessConfig)
    keyword: KeywordConfig = Field(default_factory=KeywordConfig)
    delay: DelayConfig = Field(default_factory=DelayConfig)


# =========================================================================
# 插件
# =========================================================================


class ArknightsMasterPlugin(MaiBotPlugin):
    config_model = ArknightsConfig

    _last_stream_id: str = ""
    _last_user_id: str = ""
    _last_is_group: bool = False
    _last_platform: str = ""
    _last_chat_id: str = ""
    _service: Optional[ArkService] = None
    _executor: Optional[ThreadPoolExecutor] = None
    _sync_task: Optional["asyncio.Task[None]"] = None
    _broadcast_task: Optional["asyncio.Task[None]"] = None
    _warmup_task: Optional["asyncio.Task[None]"] = None
    _known_sessions: Dict[str, str]
    _announced: Dict[str, float]
    _op_names: set
    _item_names: set
    _served: Dict[str, float]
    _keyword_last_at: Dict[str, float]
    _keyword_last_msg: Dict[str, str]
    _self_ids: set

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: D107
        super().__init__(*args, **kwargs)
        self._op_names = set()
        self._item_names = set()
        self._last_platform = ""
        self._last_chat_id = ""
        self._served = {}
        self._known_sessions = {}
        self._announced = {}
        self._keyword_last_at = {}
        self._keyword_last_msg = {}
        self._self_ids = set()

    # ------------------------------------------------------------ 生命周期
    async def on_load(self) -> None:
        cfg = cast(ArknightsConfig, self.config)
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="arkmaster")
        await self._refresh_self_ids()
        self.ctx.logger.info(
            "憧憬成为明日方舟糕手 已加载：缓存 %s，关键词回复=%s，发送延迟=%.1fs",
            self._cache_dir(), "开" if cfg.keyword.enabled else "关",
            float(cfg.delay.send_delay_seconds),
        )
        if cfg.plugin.enabled:
            # 后台预热最常用的轻量索引，失败不影响使用
            self._warmup_task = asyncio.create_task(self._warmup())
            # 后台定时更新数据
            self._sync_task = asyncio.create_task(self._auto_sync_loop())
            self.ctx.logger.info(
                "自动更新：%s，间隔 %d 小时",
                "开启" if cfg.sync.enabled else "关闭",
                int(cfg.sync.interval_hours),
            )
            # 活动到期提醒
            self._load_broadcast_state()
            self._broadcast_task = asyncio.create_task(self._broadcast_loop())
            self.ctx.logger.info(
                "活动提醒：%s，播报群 %s，结束前一天 %d:00 后推送",
                "开启" if cfg.broadcast.enabled else "关闭",
                "、".join(self._broadcast_targets()) or "（未配置）",
                int(cfg.broadcast.at_hour),
            )

    async def on_unload(self) -> None:
        if self._warmup_task is not None:
            self._warmup_task.cancel()
            try:
                await self._warmup_task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - 卸载时尽量不抛
                pass
            self._warmup_task = None
        if self._broadcast_task is not None:
            self._broadcast_task.cancel()
            try:
                await self._broadcast_task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - 卸载时尽量不抛
                pass
            self._broadcast_task = None
        if self._sync_task is not None:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - 卸载时尽量不抛
                pass
            self._sync_task = None
        if self._executor:
            self._executor.shutdown(wait=False)
            self._executor = None
        self.ctx.logger.info("憧憬成为明日方舟糕手 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self.ctx.logger.info("配置已更新: scope=%s version=%s", scope, version)
        self._service = None  # 参数变了，重建 service
        if scope == "bot":
            await self._refresh_self_ids()  # 换号后更新防自触发名单
        # 间隔/开关跟着新配置走：循环每轮都会重读配置，无需重启任务

    async def _refresh_self_ids(self) -> None:
        """读宿主 bot 配置里的自身账号，用于关键词回复防自问自答。"""
        ids: set = set()
        try:
            qq = await self.ctx.config.get("bot.qq_account", "")
            if isinstance(qq, str) and qq.strip() not in ("", "0"):
                ids.add(qq.strip())
            platforms = await self.ctx.config.get("bot.platforms", [])
            if isinstance(platforms, list):
                for entry in platforms:
                    text = str(entry or "").strip()
                    if ":" in text:
                        account = text.split(":", 1)[1].strip()
                        if account:
                            ids.add(account)
        except Exception as exc:  # noqa: BLE001 读不到不影响主流程
            self.ctx.logger.debug("读取机器人自身账号失败（不影响回复）：%s", exc)
        self._self_ids = ids

    # ------------------------------------------------------------ 基础设施
    def _cache_dir(self) -> str:
        cfg = cast(ArknightsConfig, self.config)
        if cfg.basic.cache_dir.strip():
            path = Path(cfg.basic.cache_dir.strip())
        else:
            path = _HERE / "data" / "cache"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    @property
    def svc(self) -> ArkService:
        if self._service is None:
            cfg = cast(ArknightsConfig, self.config)
            self._service = ArkService(
                ServiceConfig(
                    cache_dir=self._cache_dir(),
                    prts_ttl=cfg.data.prts_ttl_hours * 3600,
                    drops_ttl=cfg.data.drops_ttl_hours * 3600,
                    yituliu_ttl=cfg.data.yituliu_ttl_hours * 3600,
                    sample_size=max(50, cfg.data.sample_size),
                    min_samples=max(1, cfg.data.min_samples),
                    include_event_stages=cfg.data.include_event_stages,
                )
            )
        return self._service

    async def _run(self, fn, *args, **kwargs):
        """把阻塞的抓取/渲染丢进线程池，避免卡住事件循环。"""
        loop = asyncio.get_running_loop()
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="arkmaster")
        return await loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs))

    async def _warmup(self) -> None:
        try:
            await asyncio.wait_for(self._run(self.svc.prts.all_chars), timeout=90)
            self._cache_names()
            self.ctx.logger.info("PRTS 干员索引预热完成（%d 个名字）", len(self._op_names))
        except Exception as exc:
            self.ctx.logger.warning("PRTS 干员索引预热失败：%s", exc)

    # ------------------------------------------------------------ 自动更新
    def _sync_state_path(self) -> Path:
        return Path(self._cache_dir()).parent / "sync_state.json"

    def _read_last_sync(self) -> float:
        try:
            data = json.loads(self._sync_state_path().read_text(encoding="utf-8"))
            return float(data.get("last_sync") or 0.0)
        except Exception:
            return 0.0

    def _write_last_sync(self, stamp: float) -> None:
        try:
            self._atomic_write_text(
                self._sync_state_path(),
                json.dumps({"last_sync": stamp}, ensure_ascii=False),
            )
        except Exception as exc:
            self.ctx.logger.warning("写入同步时间失败：%s", exc)

    @staticmethod
    def _fmt_ago(stamp: float) -> str:
        if stamp <= 0:
            return "从未更新"
        delta = max(0.0, time.time() - stamp)
        if delta < 90:
            return "刚刚"
        if delta < 5400:
            return f"{int(delta // 60)} 分钟前"
        if delta < 172800:
            return f"{delta / 3600:.1f} 小时前"
        return f"{delta / 86400:.1f} 天前"

    async def _auto_sync_once(self) -> None:
        started = time.time()
        self.ctx.logger.info("后台更新明日方舟数据…")
        try:
            text = await asyncio.wait_for(self._run(self.svc.sync, False), timeout=1800)
            self._write_last_sync(time.time())
            self.ctx.logger.info(
                "后台更新完成（%.1fs）：%s",
                time.time() - started,
                str(text).replace("\n", " | ")[:400],
            )
        except Exception as exc:
            self.ctx.logger.warning("后台更新失败：%s", exc)

    async def _auto_sync_loop(self) -> None:
        """按配置的间隔在后台刷新数据；配置改动下一轮就生效。"""
        while True:
            try:
                cfg = cast(ArknightsConfig, self.config)
                if not cfg.sync.enabled:
                    await asyncio.sleep(_AUTO_SYNC_TICK)
                    continue
                interval = max(1, int(cfg.sync.interval_hours)) * 3600
                last = self._read_last_sync()
                if last <= 0:
                    if not cfg.sync.run_on_start:
                        # 关闭「启动时补更」：重启后从头计时
                        self._write_last_sync(time.time())
                        await asyncio.sleep(_AUTO_SYNC_TICK)
                        continue
                    wait = 0.0
                else:
                    wait = interval - (time.time() - last)
                    if wait <= 0 and not cfg.sync.run_on_start and time.time() - last > interval * 2:
                        # 停机太久且关闭了补更：不追这一次，重新计时
                        self._write_last_sync(time.time())
                        await asyncio.sleep(_AUTO_SYNC_TICK)
                        continue
                if wait > 0:
                    await asyncio.sleep(min(wait, _AUTO_SYNC_TICK))
                    continue
                await self._auto_sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 循环不能死
                self.ctx.logger.warning("自动更新循环异常：%s", exc)
                await asyncio.sleep(300)

    # ------------------------------------------------------------ 活动播报
    def _state_file(self, name: str) -> Path:
        return Path(self._cache_dir()).parent / name

    @staticmethod
    def _atomic_write_text(path: Path, text: str) -> None:
        """写临时文件后 os.replace，避免进程崩溃时留下半截 JSON。"""
        _atomic_write_text(path, text)

    def _read_json_state(self, name: str) -> Dict[str, Any]:
        try:
            data = json.loads(self._state_file(name).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_json_state(self, name: str, data: Dict[str, Any]) -> None:
        try:
            self._atomic_write_text(
                self._state_file(name), json.dumps(data, ensure_ascii=False)
            )
        except Exception as exc:
            self.ctx.logger.warning("写入状态文件 %s 失败：%s", name, exc)

    def _load_broadcast_state(self) -> None:
        """载入「群号 → 会话号」与已播报记录（插件重载后不会重复播报）。"""
        sessions = self._read_json_state("group_sessions.json")
        self._known_sessions = {
            str(k): str(v) for k, v in sessions.items() if k and isinstance(v, str) and v
        }
        state = self._read_json_state("broadcast_state.json").get("announced")
        if isinstance(state, dict):
            self._announced = {
                str(k): float(v)
                for k, v in state.items()
                if isinstance(v, (int, float)) or (isinstance(v, str) and v.replace(".", "", 1).isdigit())
            }
        else:
            self._announced = {}

    def _remember_session(self, chat_id: str, stream_id: str) -> None:
        """记住「群号 → 会话号」，主动播报时才有地方发。"""
        if not chat_id or not stream_id:
            return
        if self._known_sessions.get(chat_id) == stream_id:
            return
        self._known_sessions[chat_id] = stream_id
        self._write_json_state("group_sessions.json", dict(self._known_sessions))

    @staticmethod
    def _guess_stream(platform: str, group_id: str) -> str:
        """宿主 SessionUtils.calculate_session_id 在无 account/scope 时的算法。"""
        raw = f"{platform or 'qq'}_{group_id}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def _group_stream(self, group_id: str, platform: str) -> str:
        return self._known_sessions.get(group_id) or self._guess_stream(platform, group_id)

    def _broadcast_targets(self) -> List[str]:
        cfg = cast(ArknightsConfig, self.config)
        seen: List[str] = []
        for raw in cfg.broadcast.group_ids:
            gid = str(raw).strip()
            if gid and gid not in seen:
                seen.append(gid)
        return seen

    def _pending_reminders(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """还没播报过、且已经到时间提醒的活动/卡池。

        正常情况是「结束前一天 at_hour 之后、结束之前」；如果机器人整段时间都不在线，
        结束后的 _MISS_GRACE 小时内补一句「已经结束」，避免整条提醒凭空消失。
        """
        cfg = cast(ArknightsConfig, self.config)
        stamp = time.time() if now is None else float(now)
        rows: List[Dict[str, Any]] = []
        try:
            items = self.svc.calendar.ending_soon(
                stamp,
                hours=max(1, int(cfg.broadcast.hours_before)),
                missed_grace=_MISS_GRACE,
            )
        except Exception as exc:
            self.ctx.logger.warning("读取待提醒活动失败：%s", exc)
            return []
        for row in items:
            if row.get("type") == "banner" and not cfg.broadcast.include_banners:
                continue
            end = float(row.get("end_ts") or 0.0)
            missed = end <= stamp
            if missed and stamp - end > _MISS_GRACE:
                continue
            key = f"{row.get('type')}:{row.get('name')}:{int(end)}"
            if not missed:
                # 结束前一天的 at_hour 之后才允许播报；活动不到一天了也算到点
                end_dt = datetime.fromtimestamp(end, _CN_TZ)
                trigger = datetime(
                    end_dt.year, end_dt.month, end_dt.day, cfg.broadcast.at_hour, 0, tzinfo=_CN_TZ
                ) - timedelta(days=1)
                if stamp < trigger.timestamp():
                    continue
            rows.append({**row, "key": key, "missed": missed})
        return rows

    def _pending_start_reminders(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """刚开启、且还没播报过开播的活动/卡池。

        开播即时提醒（不等结束前一天的时刻）；若开播时机器人不在线，
        恢复后 12 小时内也会补一句「已开启」。
        """
        cfg = cast(ArknightsConfig, self.config)
        if not cfg.broadcast.notify_start:
            return []
        stamp = time.time() if now is None else float(now)
        rows: List[Dict[str, Any]] = []
        try:
            items = self.svc.calendar.starting_soon(stamp, grace_hours=12.0)
        except Exception as exc:
            self.ctx.logger.warning("读取待开播活动失败：%s", exc)
            return []
        for row in items:
            if row.get("type") == "banner" and not cfg.broadcast.include_banners:
                continue
            start = float(row.get("start_ts") or 0.0)
            if not start:
                continue
            key = f"start:{row.get('type')}:{row.get('name')}:{int(start)}"
            rows.append({**row, "key": key, "missed": False, "start_event": True})
        return rows

    def _reminder_lines(self, rows: Sequence[Dict[str, Any]], mode: str = "end") -> str:
        def label(r: Dict[str, Any]) -> str:
            return str(r.get("display_name") or r.get("name") or "")
        if mode == "start":
            return "\n".join(
                f"· {label(r)}　已开启（{r.get('span') or ''}）" for r in rows
            )
        return "\n".join(f"· {label(r)}　{r.get('left')}（{r.get('end')}）" for r in rows)

    async def _persona_reminder(
        self,
        stream_id: str,
        rows: Sequence[Dict[str, Any]],
        start_rows: Sequence[Dict[str, Any]] = (),
    ) -> str:
        """让宿主用自己的回复人设写一句提醒；失败就退回固定文案。"""
        cfg = cast(ArknightsConfig, self.config)
        blocks: List[str] = []
        if start_rows:
            blocks.append("【新活动开启】\n" + self._reminder_lines(start_rows, "start"))
        if rows:
            blocks.append("【活动即将结束】\n" + self._reminder_lines(rows))
        head = "\n\n".join(blocks)
        if not cfg.broadcast.persona:
            return head
        facts: List[str] = []
        for r in start_rows:
            facts.append(
                f"{r.get('display_name') or r.get('name')}：刚刚开启（{r.get('span') or ''}）"
            )
        for r in rows:
            facts.append(
                f"{r.get('display_name') or r.get('name')}："
                + (
                    "已于 " + str(r.get("end")) + " 结束"
                    if r.get("missed")
                    else str(r.get("left")) + "后结束（" + str(r.get("end")) + "）"
                )
            )
        reference = "明日方舟里最近有变动的内容（北京时间）：\n" + "\n".join(facts)
        if start_rows and rows:
            instruction = (
                "你是这个群里的老玩家，用你自己平时的说话语气口语化地提醒大家："
                "有哪些新内容刚开、哪些快到期了；两到三句，别用列表和序号，"
                "别把每个数字都念一遍；不要编造卡池或活动内容，也不要承诺官方未公布的事。"
            )
        elif start_rows:
            instruction = (
                "你是这个群里的老玩家，用你自己平时的说话语气口语化地告诉大家有新内容开了："
                "一到两句，别用列表和序号，别把每个数字都念一遍；"
                "不要编造卡池或活动内容，也不要承诺官方未公布的事。"
            )
        else:
            instruction = (
                "你是这个群里的老玩家，用你自己平时的说话语气口语化地提醒大家这件事："
                "一到两句，别用列表和序号，别把每个数字都念一遍，只说他快到期了和还剩多久；"
                "不要编造卡池或活动内容，也不要承诺官方未公布的事。"
            )
        try:
            result = await asyncio.wait_for(
                self.ctx.maisaka.reply.generate(
                    stream_id,
                    reference,
                    format_instruction=instruction,
                    timeout_ms=int(cfg.broadcast.timeout_sec * 1000),
                ),
                timeout=cfg.broadcast.timeout_sec + 5.0,
            )
        except Exception as exc:
            self.ctx.logger.warning("人设文案生成失败，改用固定文案：%s", exc)
            return head
        text = ""
        if isinstance(result, dict) and result.get("success", True):
            text = str(result.get("text") or "").strip()
        if not text:
            reason = result.get("error") if isinstance(result, dict) else ""
            self.ctx.logger.warning("人设文案为空，改用固定文案：%s", reason or "未知原因")
            return head
        return text

    async def _broadcast_once(
        self,
        now: Optional[float] = None,
        dry_run: bool = False,
        force: bool = False,
        stream_id: str = "",
    ) -> List[Dict[str, Any]]:
        """检查并在必要时向播报白名单群推一张日历图 + 一段人设文案。"""
        cfg = cast(ArknightsConfig, self.config)
        if not cfg.broadcast.enabled and not force:
            return []
        targets: List[Tuple[str, str]] = []
        if force and stream_id:
            gid = next((g for g, s in self._known_sessions.items() if s == stream_id), stream_id)
            targets.append((gid, stream_id))
        else:
            targets = [
                (gid, self._group_stream(gid, cfg.broadcast.platform)) for gid in self._broadcast_targets()
            ]
        if not targets:
            return []
        rows = await self._run(self._pending_reminders, now)
        start_rows = await self._run(self._pending_start_reminders, now)
        if force and not rows and not start_rows:
            # 测试播报：挑离现在最近的未结束内容，哪怕还没到窗口
            try:
                # 测试播报用不带 end 的 key，刻意与正常播报的 key 区分：
                # 试发不应被正式播报的去重抑制，也不应占用正式条目的去重名额。
                ending = await self._run(self.svc.calendar.ending_soon, now, 24 * 7)
                rows = [
                    {**row, "key": f"test:{row.get('type')}:{row.get('name')}", "missed": False}
                    for row in ending[:2]
                ]
            except Exception as exc:
                self.ctx.logger.warning("测试播报取数失败：%s", exc)
                rows = []
        if not rows and not start_rows:
            return []

        def unannounced(item: Dict[str, Any]) -> bool:
            return any(f"{item['key']}@{stream}" not in self._announced for _gid, stream in targets)

        # 所有目标都已经播过的条目不再重复渲染
        rows = [r for r in rows if unannounced(r)]
        start_rows = [r for r in start_rows if unannounced(r)]
        if not rows and not start_rows:
            return []
        if dry_run:
            return start_rows + rows
        stamp = time.time() if now is None else float(now)
        names = "、".join(str(r.get("name") or "") for r in (start_rows + rows)[:4])
        try:
            image, _summary = await asyncio.wait_for(
                self._run(self.svc.calendar_card, cfg.render.max_width, False),
                timeout=max(30.0, cfg.render.timeout_sec * 3),
            )
        except Exception as exc:
            self.ctx.logger.warning("活动提醒图渲染失败：%s", exc)
            image = None
        delivered = 0
        for gid, stream in targets:
            pending = [r for r in rows if f"{r['key']}@{stream}" not in self._announced]
            pending_start = [
                r for r in start_rows if f"{r['key']}@{stream}" not in self._announced
            ]
            if not pending and not pending_start:
                continue
            sent_any = False
            try:
                if image:
                    sent_any = bool(await self._send_image(image, stream)) or sent_any
                text = await self._persona_reminder(stream, pending, pending_start)
                if text:
                    await self.ctx.send.text(text, stream)
                    sent_any = True
            except Exception as exc:
                self.ctx.logger.warning(
                    "活动提醒播报失败（%s）：%s —— 若目标群没发过指令，先在那个群发一次「#ark 状态」让插件记住会话号",
                    gid,
                    exc,
                )
                continue
            if not sent_any:
                continue
            delivered += 1
            for row in pending + pending_start:
                self._announced[f"{row['key']}@{stream}"] = stamp
            self.ctx.logger.info("活动提醒已播报到 %s（%s）", gid, names)
        if delivered:
            # 顺手清理超过 30 天的旧去重记录，防止 broadcast_state.json 无限增长
            cutoff = stamp - _ANNOUNCED_TTL
            self._announced = {k: v for k, v in self._announced.items() if v >= cutoff}
            self._write_json_state("broadcast_state.json", {"announced": dict(self._announced)})
        return (start_rows + rows) if delivered else []

    def _broadcast_status_text(self, chat_id: Optional[str] = None) -> str:
        cfg = cast(ArknightsConfig, self.config)
        targets = self._broadcast_targets()
        lines = ["【活动提醒播报】"]
        if not cfg.broadcast.enabled:
            lines.append("状态：已关闭（插件设置 → 活动提醒播报 → 开启）")
        elif not targets:
            lines.append("状态：已开启，但还没有配置播报白名单群")
        else:
            lines.append(f"状态：已开启，白名单共 {len(targets)} 个群")
        # 只提示「本群是否在白名单」，不暴露任何具体群号
        if cfg.broadcast.enabled and targets:
            here = str((self._last_chat_id if chat_id is None else chat_id) or "").strip()
            in_list = bool(here and here in targets)
            lines.append(f"本群：{'在播报白名单内' if in_list else '不在播报白名单内'}")
        lines.append(
            f"规则：内容结束前一天的 {cfg.broadcast.at_hour}:00 之后提醒，"
            f"卡池{'也提醒' if cfg.broadcast.include_banners else '不提醒'}"
        )
        lines.append(f"开播提醒：{'开启（新内容开启时即时播报）' if cfg.broadcast.notify_start else '关闭'}")
        try:
            rows = self._pending_reminders()
        except Exception:
            rows = []
        try:
            start_rows = self._pending_start_reminders()
        except Exception:
            start_rows = []
        pending_lines: List[str] = []
        if start_rows:
            pending_lines.append("待播报（已开启）：\n" + self._reminder_lines(start_rows, "start"))
        if rows:
            pending_lines.append("待播报（即将结束）：\n" + self._reminder_lines(rows))
        if pending_lines:
            lines.extend(pending_lines)
        else:
            try:
                upcoming = self.svc.calendar.ending_soon(time.time(), hours=max(1, cfg.broadcast.hours_before))
            except Exception:
                upcoming = []
            if upcoming:
                lines.append("还没到提醒时间，最近会结束的是：\n" + self._reminder_lines(upcoming[:3]))
            else:
                lines.append("最近没有会结束的内容。")
        lines.append("发「#ark 播报 测试」可以立刻在当前会话试发一次。")
        return "\n".join(lines)

    async def _broadcast_loop(self) -> None:
        """每分钟检查一次：活动结束前一天的 at_hour 之后，向播报白名单群推提醒。"""
        while True:
            try:
                cfg = cast(ArknightsConfig, self.config)
                if not cfg.broadcast.enabled or not self._broadcast_targets():
                    await asyncio.sleep(_BROADCAST_TICK)
                    continue
                await self._broadcast_once()
                await asyncio.sleep(_BROADCAST_TICK)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 循环不能死
                self.ctx.logger.warning("活动播报循环异常：%s", exc)
                await asyncio.sleep(300)

    def _is_admin(self, user_id: str) -> bool:
        cfg = cast(ArknightsConfig, self.config)
        return bool(user_id) and user_id in {str(u).strip() for u in cfg.permission.admin_users}

    # ------------------------------------------------------------ 会话与名单
    @property
    def _shared(self) -> "ArkService":
        return self.svc

    def _cache_names(self) -> None:
        """把干员名与材料名缓存成集合，供自然语言识别使用（避免每条消息都查网络）。"""
        try:
            chars = self.svc.prts.all_chars()
        except Exception:
            chars = []
        names = set()
        for row in chars or []:
            for key in ("cn", "jp", "en"):
                value = str((row or {}).get(key) or "").strip()
                if len(value) >= 2:
                    names.add(value)
                    names.add(value.lower())
        self._op_names = names
        try:
            items = self.svc.penguin.item_map()
        except Exception:
            return
        item_names = set()
        for entry in (items or {}).values():
            name = str((entry or {}).get("name") or "").strip()
            if len(name) >= 2:
                item_names.add(name)
            for alias in ((entry or {}).get("alias") or {}).get("zh") or []:
                alias_text = str(alias or "").strip()
                if len(alias_text) >= 2:
                    item_names.add(alias_text)
        self._item_names = item_names

    @staticmethod
    def _session_info(session_id: str) -> Tuple[str, bool, str]:
        """解析会话号，返回 (平台, 是否群聊, 会话 id)。

        **注意**：MaiBot 的真实 ``session_id`` 是 MD5
        （``SessionUtils.calculate_session_id`` 把 ``platform[_account][_scope]_group_id``
        做 md5），形如 ``9f2c…``，既看不出平台也看不出群号，所以这里只能做兜底解析；
        真正可靠的来源是消息体里的 ``platform`` 与 ``message_info.group_info``，
        见 :meth:`_chat_context`。
        """
        raw = str(session_id or "").strip()
        if not raw:
            return "", False, ""
        match = _SESSION_RE.match(raw)
        if match:
            chat = match.group("chat").lower()
            return match.group("platform").lower(), chat in _GROUP_CHATS, match.group("id")
        lowered = raw.lower()
        is_group = any(token in lowered for token in ("group", "guild", "channel", "discuss"))
        digits = re.findall(r"\d{4,}", raw)
        return "", is_group, digits[-1] if digits else ""

    @classmethod
    def _chat_context(cls, message: Any) -> Tuple[str, bool, str]:
        """从消息体里取 (平台, 是否群聊, 群号/私聊对象号)。

        优先用宿主直接给的字段：``platform`` 与 ``message_info.group_info.group_id``
        （群聊才有），这样不依赖会话号的形态；取不到再退回解析 ``session_id``。
        """
        info: Dict[str, Any] = {}
        platform = ""
        if isinstance(message, dict):
            platform = str(message.get("platform") or "").strip().lower()
            raw_info = message.get("message_info")
            if isinstance(raw_info, dict):
                info = raw_info
        group = info.get("group_info") if isinstance(info, dict) else None
        if isinstance(group, dict):
            group_id = str(group.get("group_id") or "").strip()
            if group_id:
                return platform, True, group_id
        user = info.get("user_info") if isinstance(info, dict) else None
        if isinstance(user, dict):
            user_id = str(user.get("user_id") or "").strip()
            if user_id:
                return platform, False, user_id
        return cls._session_info(str(message.get("session_id") or "") if isinstance(message, dict) else "")

    def _access_block(
        self,
        session_id: str,
        user_id: str,
        *,
        is_group: Optional[bool] = None,
        chat_id: Optional[str] = None,
    ) -> Optional[str]:
        """返回拦截提示；``None`` 表示放行。

        ``is_group`` / ``chat_id`` 由调用方从消息体里取（见 :meth:`_chat_context`）；
        不传时退回到按 ``session_id`` 解析 + 上一次缓存的值。
        """
        cfg = cast(ArknightsConfig, self.config)
        acc = cfg.access
        if is_group is None or chat_id is None:
            parsed_group = self._session_info(session_id)
            if is_group is None:
                is_group = parsed_group[1]
            if chat_id is None:
                chat_id = parsed_group[2]
        is_group = bool(is_group)
        chat_id = str(chat_id or "").strip()
        user_id = str(user_id or "").strip()

        # 管理员豁免优先级最高：「永远可用」是配置的明确意图，避免管理员把
        # 自己锁在名单外。全局黑名单对普通用户仍是最高优先级（见下方）。
        if acc.admin_bypass and self._is_admin(user_id):
            return None

        if is_group and not acc.allow_group:
            return "本插件已在群聊中关闭"
        if not is_group and not acc.allow_private:
            return "本插件已在私聊中关闭"

        users = {str(s).strip() for s in acc.user_blacklist if str(s).strip()}
        if user_id and user_id in users:
            return "你在全局黑名单里"

        if is_group:
            denied = {str(s).strip() for s in acc.group_blacklist if str(s).strip()}
            if chat_id and chat_id in denied:
                return "本群在群聊黑名单里"
            if acc.mode != "whitelist":
                return None
            allowed = {str(s).strip() for s in acc.group_whitelist if str(s).strip()}
            if chat_id and chat_id in allowed:
                return None
            return "本群不在群聊白名单里"

        denied = {str(s).strip() for s in acc.private_blacklist if str(s).strip()}
        if user_id and user_id in denied:
            return "你在私聊黑名单里"
        if acc.mode != "whitelist":
            return None
        allowed = {str(s).strip() for s in acc.private_whitelist if str(s).strip()}
        if user_id and user_id in allowed:
            return None
        return "你不在私聊白名单里"

    def _blocked_reply(
        self,
        session_id: str,
        user_id: str,
        *,
        is_group: Optional[bool] = None,
        chat_id: Optional[str] = None,
    ) -> Optional[str]:
        """被名单拦下时给用户看的话；``None`` 表示放行，空串表示静默拒绝。"""
        block = self._access_block(session_id, user_id, is_group=is_group, chat_id=chat_id)
        if block is None:
            return None
        cfg = cast(ArknightsConfig, self.config)
        hint = (cfg.access.refused_hint or "").strip()
        self.ctx.logger.info(
            "名单拦截：session=%s user=%s 群聊=%s 会话对象=%s 原因=%s",
            session_id,
            user_id,
            is_group,
            chat_id,
            block,
        )
        return hint

    # ------------------------------------------------------------ 触发识别
    def _match_prefix(self, text: str) -> Optional[Tuple[str, str]]:
        """命中指令前缀时返回 (前缀, 前缀后的正文)。"""
        cfg = cast(ArknightsConfig, self.config)
        raw = text.strip()
        if not raw:
            return None
        lowered = raw.lower()
        for item in cfg.basic.command_prefixes:
            prefix = str(item or "").strip()
            if not prefix:
                continue
            head = prefix.lower()
            if not lowered.startswith(head):
                continue
            body = raw[len(prefix):]
            # 纯英文前缀要求后面跟着分隔符，避免 "arknights" 被误判成 "ark" 指令
            if head.isascii() and body and not body[0].isspace() and body[0] not in "，,：:、":
                continue
            return prefix, body.strip()
        return None

    def _looks_like_arknights(self, text: str) -> bool:
        """这句话能不能被插件确定为一次明日方舟查询。

        现在只有一条判据：自然语言解析器能拆出明确的查询请求。
        干员名只被提到（「塔露拉」「我抽到塔露拉了」）不算查询，直接放行给大模型。
        """
        return self._parse_natural(text) is not None

    def _resolve_stream(self, kwargs: Dict[str, Any]) -> str:
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        stream = (
            kwargs.get("stream_id")
            or (message or {}).get("session_id")
            or self._last_stream_id
            or ""
        )
        return str(stream)

    async def _send_image(self, data: bytes, stream_id: str) -> bool:
        if not data or not stream_id:
            return False
        try:
            delay = max(0.0, float(cast(ArknightsConfig, self.config).delay.send_delay_seconds))
            if delay > 0:
                await asyncio.sleep(delay)
            await self.ctx.send.image(base64.b64encode(data).decode("ascii"), stream_id)
            return True
        except Exception as exc:
            self.ctx.logger.warning("发送干员卡片失败：%s", exc)
            return False

    # ------------------------------------------------------------ 统一回答
    async def _not_found_text(self, name: str) -> str:
        """没找到干员时给一句人话（绝不把 MediaWiki 的英文报错抛给用户）。"""
        svc = self.svc
        hints: List[str] = []
        prts = getattr(svc, "prts", None)
        if prts is not None:
            try:
                hints = await self._run(prts.suggest, name, 3)
            except Exception:
                hints = []
        msg = f"没找到干员「{name}」。"
        if hints:
            msg += "是不是想说：" + "、".join(f"「{h}」" for h in hints) + "？"
        else:
            msg += "可以试试全名或常用绰号，比如「逻各斯」「小羊」。"
        return msg

    async def _answer(self, kind: str, params: Dict[str, Any]) -> Tuple[str, Optional[bytes]]:
        """返回 (文本, 可选图片)。所有查询都从这里走，钩子与工具共用。"""
        cfg = cast(ArknightsConfig, self.config)
        svc = self.svc
        if kind == "operator":
            name = (params.get("name") or "").strip()
            if not name:
                return "要查哪位干员？把名字或绰号告诉我就行，比如「逻各斯」「小羊」。", None
            try:
                text = await self._run(svc.operator_summary, name)
            except Exception as exc:
                self.ctx.logger.info("干员查询未命中 name=%s: %s", name, exc)
                if params.get("quiet"):
                    # 自然语言问的、又查不到：静默，绝不回「没找到干员…」
                    return "", None
                return await self._not_found_text(name), None
            image: Optional[bytes] = None
            if cfg.render.send_image:
                try:
                    image = await asyncio.wait_for(
                        self._run(svc.operator_card, name, 2, cfg.render.max_width),
                        timeout=cfg.render.timeout_sec,
                    )
                except Exception as exc:
                    self.ctx.logger.warning("干员卡片渲染失败：%s", exc)
            if image is None and not cfg.render.text_fallback:
                text = f"{name} 的数据卡渲染失败，请稍后再试。"
            return text, image
        if kind == "drop":
            item = (params.get("item") or "").strip()
            if not item:
                return "要查哪个材料？比如「固源岩」「异铁组」「聚酸酯」。", None
            limit = int(params.get("limit") or 8)
            include_event = bool(params.get("include_event", cfg.data.include_event_stages))
            if cfg.render.send_image:
                image = summary = None
                try:
                    image, summary = await asyncio.wait_for(
                        self._run(svc.drop_card, item, cfg.render.max_width, limit, include_event),
                        timeout=cfg.render.timeout_sec,
                    )
                except asyncio.TimeoutError:
                    self.ctx.logger.warning("材料刷取图渲染超时：%s", item)
                except Exception as exc:
                    self.ctx.logger.warning("材料刷取图渲染失败：%s", exc)
                if image:
                    return summary or "", image
                if not cfg.render.text_fallback:
                    return "材料刷取图渲染失败，请稍后再试。", None
            text = await self._run(svc.drop, item, limit, include_event)
            return text, None
        if kind == "calendar":
            refresh = bool(params.get("refresh"))
            image: Optional[bytes] = None
            summary = ""
            try:
                image, summary = await asyncio.wait_for(
                    self._run(svc.calendar_card, cfg.render.max_width, refresh),
                    timeout=max(30.0, cfg.render.timeout_sec * 3),
                )
            except Exception as exc:
                self.ctx.logger.warning("版本日历渲染失败：%s", exc)
            if image:
                return "", image
            try:
                summary = await self._run(svc.calendar_summary)
            except Exception as exc:
                self.ctx.logger.warning("版本日历摘要失败：%s", exc)
                return "版本日历暂时读不出来，稍后再试。", None
            return summary, None
        if kind == "broadcast":
            req_ctx = params.get("_ctx") or {}
            if params.get("action") == "test":
                stream = str(req_ctx.get("stream_id") or self._last_stream_id or "")
                rows = await self._broadcast_once(force=True, stream_id=stream)
                if not rows:
                    return "当前没有能预告的内容，或播报已关闭；发「#ark 播报」看状态。", None
                return "", None
            # 状态自查里有网络读取（最近会结束什么），放线程池里跑
            chat_id = req_ctx.get("chat_id") if "chat_id" in req_ctx else self._last_chat_id
            return await self._run(self._broadcast_status_text, chat_id), None
        if kind == "help":
            req_ctx = params.get("_ctx") or {}
            prefixes = cast(ArknightsConfig, self.config).basic.command_prefixes
            chat_id = req_ctx.get("chat_id") if "chat_id" in req_ctx else self._last_chat_id
            return self._help_text(prefixes[0] if prefixes else "#ark", chat_id=chat_id), None
        if kind == "debug":
            req_ctx = params.get("_ctx") or {}
            stream_id = str(req_ctx.get("stream_id") if "stream_id" in req_ctx else self._last_stream_id)
            user_id = str(req_ctx.get("user_id") if "user_id" in req_ctx else self._last_user_id)
            is_group = bool(req_ctx.get("is_group") if "is_group" in req_ctx else self._last_is_group)
            chat_id = str(req_ctx.get("chat_id") if "chat_id" in req_ctx else self._last_chat_id)
            platform = str(req_ctx.get("platform") if "platform" in req_ctx else self._last_platform)
            if not chat_id:
                platform, is_group, chat_id = self._session_info(stream_id)
            block = self._access_block(
                stream_id, user_id, is_group=is_group, chat_id=chat_id
            )
            lines = [
                "【插件状态】",
                f"会话号：{stream_id or '（未知）'}",
                f"会话类型：{'群聊' if is_group else '私聊'}"
                + (f"（{platform}）" if platform else ""),
                f"会话 ID：{chat_id or '（未解析出）'}",
                f"你的 QQ：{user_id or '（未知）'}",
                f"名单模式：{cfg.access.mode}",
                f"当前是否放行：{'禁止（' + block + '）' if block else '放行'}"
                + ("（管理员豁免）" if cfg.access.admin_bypass and self._is_admin(user_id) else ""),
                "自动更新："
                + (
                    f"每 {int(cfg.sync.interval_hours)} 小时一次"
                    if cfg.sync.enabled
                    else "已关闭"
                )
                + f"，上次更新 {self._fmt_ago(self._read_last_sync())}",
            ]
            return "\n".join(lines), None
        return "还不支持这种查询。", None

    async def _reply(self, kwargs: Dict[str, Any], text: str, image: Optional[bytes]) -> None:
        stream_id = self._resolve_stream(kwargs)
        if image and stream_id:
            ok = await self._send_image(image, stream_id)
            if not ok and text:
                await self.ctx.send.text(text, stream_id)
            return
        if text and stream_id:
            await self._send_text_delayed(text, stream_id)

    async def _send_text_delayed(self, text: str, stream_id: str) -> None:
        """按配置延迟后发送文本，避免秒回。"""
        delay = max(0.0, float(cast(ArknightsConfig, self.config).delay.send_delay_seconds))
        if delay > 0:
            await asyncio.sleep(delay)
        await self.ctx.send.text(text, stream_id)

    # ------------------------------------------------------------ 关键词固定回复
    @staticmethod
    def _kw_match(text: str, keywords: List[str], case_sensitive: bool) -> Optional[str]:
        hay = str(text or "")
        if not hay.strip():
            return None
        if not case_sensitive:
            hay = hay.casefold()
        for raw in keywords or []:
            kw = str(raw or "").strip()
            if not kw:
                continue
            needle = kw if case_sensitive else kw.casefold()
            if needle in hay:
                return kw
        return None

    def _kw_is_echo(self, text: str, phrases: List[str]) -> bool:
        low = str(text or "").casefold()
        for phrase in phrases or []:
            needle = str(phrase or "").strip().casefold()
            if needle and needle in low:
                return True
        return False

    async def _try_keyword_reply(
        self, message: Dict[str, Any], text: str, stream_id: str, user_id: str,
        is_group: bool, message_id: str,
    ) -> bool:
        """命中关键词则延迟后固定回复并返回 True（调用方据此 abort）。"""
        cfg = cast(ArknightsConfig, self.config).keyword
        if not cfg.enabled or not cfg.keywords or not str(cfg.reply_text or "").strip():
            return False
        if is_group and not cfg.reply_in_group:
            return False
        if not is_group and not cfg.reply_in_private:
            return False
        # 自身消息 / 回显保护：回复文案本身含关键词，不拦会自问自答
        if user_id and user_id in self._self_ids:
            return False
        if self._kw_is_echo(text, cfg.echo_guard_phrases):
            return False
        hit = self._kw_match(text, cfg.keywords, cfg.case_sensitive)
        if not hit:
            return False
        # 同一条消息只回一次（hook 重复派发兜底）
        if message_id and self._keyword_last_msg.get(stream_id) == message_id:
            return True
        now = time.time()
        cooldown = int(cfg.cooldown_seconds or 0)
        if cooldown > 0 and now - self._keyword_last_at.get(stream_id, 0.0) < cooldown:
            return False
        if not stream_id:
            return False
        try:
            await self._send_text_delayed(str(cfg.reply_text).strip(), stream_id)
        except Exception as exc:  # 发送失败则放行，避免吞消息
            self.ctx.logger.warning("关键词固定回复发送失败，放行：%s", exc)
            return False
        self._keyword_last_at[stream_id] = now
        if message_id:
            self._keyword_last_msg[stream_id] = message_id
        if len(self._keyword_last_at) > 256:
            cutoff = now - max(cooldown, 60) * 4
            self._keyword_last_at = {k: v for k, v in self._keyword_last_at.items() if v >= cutoff}
            self._keyword_last_msg = {
                k: v for k, v in self._keyword_last_msg.items() if k in self._keyword_last_at
            }
        self.ctx.logger.info("关键词「%s」命中（stream=%s user=%s），已固定回复", hit, stream_id, user_id)
        return True

    # ------------------------------------------------------------ 消息钩子
    @HookHandler(
        "chat.receive.after_process",
        name="arknights_master_handler",
        description=(
            "识别干员数值、材料刷取推荐与公开招募截图等明日方舟查询；"
            "支持 #ark、/ark、ark 前缀指令，群聊与私聊中话题明确时也会自动作答"
        ),
        mode=HookMode.BLOCKING,
    )
    async def handle_command(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        message = kwargs.get("message", {})
        if not isinstance(message, dict) or message.get("is_notify"):
            return None

        cfg = cast(ArknightsConfig, self.config)
        if not cfg.plugin.enabled:
            return None

        text = (message.get("processed_plain_text") or "").strip()

        stream_id = str(message.get("session_id") or "")
        if stream_id:
            self._last_stream_id = stream_id
        user_info = message.get("message_info", {}).get("user_info", {}) or {}
        user_id = str(user_info.get("user_id") or "")
        self._last_user_id = user_id
        # 会话号是 MD5，看不出群号；平台与群号要直接从消息体取
        platform, is_group, chat_id = self._chat_context(message)
        self._last_is_group = is_group
        self._last_platform = platform
        self._last_chat_id = chat_id
        req_ctx: Dict[str, Any] = {
            "stream_id": stream_id,
            "user_id": user_id,
            "is_group": is_group,
            "platform": platform,
            "chat_id": chat_id,
        }
        if is_group and chat_id and stream_id:
            # 记下群会话号：活动提醒要靠它才能主动推送到该群
            self._remember_session(chat_id, stream_id)

        # -1) 关键词固定回复（从 325 插件合并）：优先级最高，命中即延迟回复并中止
        if text:
            message_id = str(
                (message.get("message_id") or message.get("msg_id")
                 or (message.get("message_info") or {}).get("message_id") or "")
            )
            if await self._try_keyword_reply(
                message, text, stream_id, user_id, is_group, message_id
            ):
                return _ABORT

        # 0) 图片：公开招募界面截图 → 先识别是否公招图，确认后再判名单，
        #    避免非白名单群里的普通图片被错误拦截并 abort 吞掉消息。
        if cfg.basic.scan_recruit_image:
            images = self._extract_images(message)
            if images and await self._try_recruit_scan(
                kwargs, images, stream_id,
                user_id=user_id, is_group=is_group, chat_id=chat_id,
            ):
                return _ABORT

        if not text:
            return None

        # 1) 前缀指令：确定性路径，群聊私聊同样可靠
        matched = self._match_prefix(text)
        if matched:
            prefix, body = matched
            blocked = self._blocked_reply(
                stream_id, user_id, is_group=is_group, chat_id=chat_id
            )
            if blocked is not None:
                if blocked:
                    await self._send_text_delayed(blocked, stream_id)
                return _ABORT
            if not body:
                await self._send_text_delayed(self._help_text(prefix, chat_id=chat_id), stream_id)
                return _ABORT
            kind, params = self._parse_command(body)
            params["_ctx"] = req_ctx
            await self._dispatch(kwargs, kind, params, stream_id)
            return _ABORT

        # 2) 无前缀：自然语言也走同一条确定性路径
        #    与带前缀的效果完全一致 —— 插件自己发完就 abort，
        #    消息不会再进大模型，所以不会有任何多余的点评。
        #    但只有「找到干员名 + 明确要数据」才动手；查不到就静默，把消息还给宿主。
        if not cfg.basic.group_auto_reply:
            return None
        parsed = self._parse_natural(text)
        if parsed is None:
            return None
        blocked = self._blocked_reply(
            stream_id, user_id, is_group=is_group, chat_id=chat_id
        )
        if blocked is not None:
            if blocked:
                await self._send_text_delayed(blocked, stream_id)
            return _ABORT
        kind, params = parsed
        params["_ctx"] = req_ctx
        if cfg.basic.log_queries:
            self.ctx.logger.info("自然语言命中 kind=%s params=%s", kind, params)
        answered = await self._dispatch(kwargs, kind, params, stream_id)
        return _ABORT if answered else None

    # ------------------------------------------------------------ 公招识图
    @staticmethod
    def _extract_images(message: Dict[str, Any]) -> List[bytes]:
        """从钩子消息里取出图片字节（宿主已把图片塞进 raw_message）。"""
        out: List[bytes] = []
        for seg in message.get("raw_message") or []:
            if not isinstance(seg, dict) or seg.get("type") != "image":
                continue
            blob = seg.get("binary_data_base64")
            if not blob:
                data = seg.get("data")
                if isinstance(data, dict):
                    blob = data.get("base64") or data.get("binary_data_base64")
                elif isinstance(data, str) and len(data) > 512:
                    blob = data
            if not isinstance(blob, str) or len(blob) < 64:
                continue
            try:
                out.append(base64.b64decode(blob))
            except Exception:
                continue
        return out

    async def _try_recruit_scan(
        self,
        kwargs: Dict[str, Any],
        images: List[bytes],
        stream_id: str,
        *,
        user_id: Optional[str] = None,
        is_group: Optional[bool] = None,
        chat_id: Optional[str] = None,
    ) -> bool:
        """识别公招截图；认出来就回图并返回 True，普通图片返回 False 放行。"""
        from arkmaster import recruit_scan

        cfg = cast(ArknightsConfig, self.config)
        hit: Optional[bytes] = None
        for raw in images:
            try:
                if await self._run(recruit_scan.has_recruit_ui, raw):
                    hit = raw
                    break
            except Exception as exc:  # 图片解不开就当作没识别到
                self.ctx.logger.info("公招截图解析失败：%s", exc)
        if hit is None:
            return False

        # 确认是公招截图后再校验黑白名单，避免误拦普通图片。
        blocked = self._blocked_reply(
            stream_id,
            self._last_user_id if user_id is None else user_id,
            is_group=self._last_is_group if is_group is None else is_group,
            chat_id=self._last_chat_id if chat_id is None else chat_id,
        )
        if blocked is not None:
            if blocked:
                await self._send_text_delayed(blocked, stream_id)
            return True

        try:
            data, head = await self._run(
                self.svc.recruit_scan_card, hit, cfg.render.max_width
            )
        except Exception as exc:
            self.ctx.logger.error("公招识图失败：%s", exc)
            await self._send_text_delayed("这张公招截图没算出来，稍后再试一次。", stream_id)
            return True

        sent = False
        if data:
            sent = await self._send_image(data, stream_id)
        if head:
            await self.ctx.send.text(head if sent else f"{head}\n（图片发送失败，以下是摘要）", stream_id)
        self._mark_served("recruit_scan", {"n": len(hit)}, stream_id)
        return True

    def _help_text(self, prefix: str, chat_id: Optional[str] = None) -> str:
        cfg = cast(ArknightsConfig, self.config)
        targets = self._broadcast_targets()
        here = str((self._last_chat_id if chat_id is None else chat_id) or "").strip()
        lines = [
            "【方舟糕手 · 指令】",
            f"{prefix} 干员名　干员数值卡（属性/技能/模组/材料）",
            f"{prefix} 刷 材料　刷取推荐图（哪关最划算）",
            f"{prefix} 日历　版本日历（活动与卡池，发图）",
            f"{prefix} 播报　提醒状态；加「测试」立即试发",
            f"{prefix} 状态　名单判定；{prefix} 帮助　这张表",
            "发公招截图自动出组合图；也能直接用大白话问。",
        ]
        if cfg.broadcast.enabled and targets:
            lines.append("本群" + ("在" if here and here in targets else "不在") + "播报白名单")
        return "\n".join(lines)


    async def _dispatch(
        self, kwargs: Dict[str, Any], kind: str, params: Dict[str, Any], stream_id: str
    ) -> bool:
        """执行一次查询并回复；真的发出了内容返回 True，被静默掉的返回 False。"""
        cfg = cast(ArknightsConfig, self.config)
        req_ctx = params.get("_ctx") or {}
        params.setdefault("user_id", req_ctx.get("user_id", self._last_user_id))
        if cfg.basic.log_queries:
            self.ctx.logger.info("指令查询 kind=%s params=%s", kind, params)
        try:
            answer, image = await self._answer(kind, params)
        except Exception as exc:
            self.ctx.logger.error("查询失败 kind=%s: %s", kind, exc)
            if not params.get("quiet"):
                await self._send_text_delayed(f"查询失败了：{exc}", stream_id)
            return False
        if not answer and not image:
            return False
        self._mark_served(kind, params, stream_id)
        await self._reply(kwargs, answer, image)
        return True

    # ------------------------------------------------------------ 去重
    @staticmethod
    def _dedupe_key(kind: str, params: Dict[str, Any], stream_id: str) -> str:
        raw = (
            params.get("name")
            or params.get("item")
            or params.get("tags")
            or params.get("stage")
            or params.get("theme")
            or params.get("target")
            or ""
        )
        return f"{stream_id}|{kind}|{str(raw).strip().lower()}"

    def _mark_served(self, kind: str, params: Dict[str, Any], stream_id: str) -> None:
        """记录「这条查询刚刚已经由插件发过了」。"""
        if not stream_id:
            return
        self._served[self._dedupe_key(kind, params, stream_id)] = time.time()
        if len(self._served) > 64:
            cutoff = time.time() - _DEDUPE_TTL * 4
            self._served = {k: v for k, v in self._served.items() if v >= cutoff}

    def _already_served(self, kind: str, params: Dict[str, Any], stream_id: str) -> bool:
        """同一会话、同一次查询是否刚刚已经发过（用于避免重复发图）。"""
        stamp = self._served.get(self._dedupe_key(kind, params, stream_id))
        return bool(stamp and time.time() - stamp < _DEDUPE_TTL)

    def _parse_command(self, body: str) -> Tuple[str, Dict[str, Any]]:
        """解析前缀之后的文本。"""
        body = str(body or "").strip()
        lowered = body.lower()
        if lowered in ("帮助", "help", "指令", "命令", "?", "？", "菜单", "用法"):
            return "help", {}
        if lowered.startswith("状态") or lowered.startswith("debug"):
            return "debug", {}
        if lowered.startswith("播报") or lowered.startswith("提醒"):
            rest = body[2:].strip().lower()
            action = "test" if rest.startswith("测试") or rest.startswith("试") else "status"
            return "broadcast", {"action": action}
        if lowered.startswith("日历") or lowered.startswith("版本") or lowered.startswith("活动"):
            # 只能由指令触发：不参与自然语言判定
            head = body[:2]
            refresh = "刷新" in body or "更新" in body
            return "calendar", {"refresh": refresh, "head": head}
        if lowered.startswith("掉率"):
            return "drop", {"item": body[2:].strip()}
        if lowered.startswith("刷"):
            return "drop", {"item": body[1:].strip()}
        name, _known = self._extract_operator_name(body)
        return "operator", {"name": name or body}

    def _extract_operator_name(self, text: str) -> Tuple[str, bool]:
        """从一句话里找出干员名（支持绰号与句中提及）。

        返回 ``(名字, 是否确定是干员)``。第二项为 False 时名字只是"去掉噪声后的
        残余片段"，调用方需要自己决定要不要真的去查（自然语言路径直接放弃，
        前缀路径则可以查一次并给出「没找到」提示）。
        """
        raw = str(text or "").strip()
        if not raw:
            return "", False
        if not self._op_names:
            self._cache_names()
        if raw in self._op_names or raw in _SHORT_NAMES:
            return raw, True
        best = ""
        for name in self._op_names:
            if len(name) >= 2 and name in raw and len(name) > len(best):
                best = name
        for alias in _SHORT_NAMES:
            if alias in raw and len(alias) > len(best):
                best = alias
        if best:
            return best, True
        cleaned = raw
        for word in sorted(_NAME_NOISE, key=len, reverse=True):
            cleaned = cleaned.replace(word, "")
        cleaned = re.sub(r"[\s，。！？、,.!?：:；;\"'“”‘’()（）【】\[\]]+", "", cleaned)
        if 2 <= len(cleaned) <= 10:
            return cleaned, False
        return "", False

    def _parse_natural(self, text: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        """把自然语言拆成 (kind, params)；拆不出来就返回 None（保持安静）。

        干员查询必须同时满足「找到干员名」+「明确的数据查询意图」，
        光提到干员名（例如「塔露拉」「我抽到塔露拉了」）一律不触发。
        """
        raw = str(text or "").strip()
        if len(raw) < 2:
            return None
        # 先判刷取意图：没有「刷/掉/去哪」之类字眼就不碰材料名，
        # 更不做昂贵的模糊匹配（_fuzzy_item_name 是数百材料名 × 滑动窗口）。
        if self._has_drop_intent(raw):
            item = self._find_item_name(raw)
            if not item:
                item = self._fuzzy_item_name(raw)
            if item:
                return "drop", {"item": item}
        if any(k in raw for k in ("掉率", "在哪刷", "哪里刷", "哪关", "刷什么")):
            item = self._extract_item_name(raw)
            return ("drop", {"item": item}) if item else None
        if not _has_data_intent(raw):
            return None
        name, known = self._extract_operator_name(raw)
        # 自然语言必须确认是真干员名；_known=False 只是去噪残余（如「这个技能怎么样」），
        # 拿它去查会白跑一次网络请求，直接放弃交给大模型。
        if name and known:
            return "operator", {"name": name, "quiet": True}
        return None

    def _find_item_name(self, text: str) -> str:
        """在句子里找已知材料名（最长匹配），找不到返回空串。"""
        raw = str(text or "")
        if not raw:
            return ""
        best = ""
        for name in self._item_names:
            if name in raw and len(name) > len(best):
                best = name
        return best

    def _fuzzy_item_name(self, text: str) -> str:
        """材料名打错字时兜底：滑动窗口比对已知材料名。

        例：「半自动溶剂怎么刷」——企鹅物流里其实叫「半自然溶剂」，
        精确匹配失败，这里用等长窗口算相似度（0.8）能纠回来，
        否则整句会漏进大模型，工具发完图后大模型还会补一句点评。
        """
        raw = re.sub(r"\s+", "", str(text or ""))
        if len(raw) < 3 or not self._item_names:
            return ""
        best_name, best_score = "", 0.0
        for name in self._item_names:
            length = len(name)
            if length < 3 or length > len(raw):
                continue
            if name in raw:
                return name
            for start in range(0, len(raw) - length + 1):
                window = raw[start : start + length]
                score = difflib.SequenceMatcher(None, window, name).ratio()
                if score > best_score:
                    best_score, best_name = score, name
        return best_name if best_score >= 0.72 else ""

    @staticmethod
    def _has_drop_intent(text: str) -> bool:
        """句子里有「刷/掉/去哪」这类意思才算想查材料刷取。"""
        raw = str(text or "")
        return any(word in raw for word in _DROP_INTENT_WORDS)

    @staticmethod
    def _extract_item_name(text: str) -> str:
        """从「固源岩在哪关刷最好」里抠出材料名。"""
        cleaned = str(text or "").strip()
        for word in sorted(_ITEM_NOISE, key=len, reverse=True):
            cleaned = cleaned.replace(word, "")
        cleaned = re.sub(r"[\s，。！？、,.!?：:；;\"'“”‘’()（）【】\[\]]+", "", cleaned)
        return cleaned if 2 <= len(cleaned) <= 10 else ""

    # ------------------------------------------------------------ 工具注册
    def _tool_block(self, name: str) -> Optional[Dict[str, Any]]:
        """工具入口的名单校验；被拦时返回给大模型的说明，放行时返回 None。"""
        cfg = cast(ArknightsConfig, self.config)
        if not cfg.plugin.enabled:
            return {"name": name, "content": "明日方舟插件已被管理员停用。"}
        block = self._access_block(
            self._last_stream_id,
            self._last_user_id,
            is_group=self._last_is_group,
            chat_id=self._last_chat_id,
        )
        if block is None:
            return None
        self.ctx.logger.info("工具调用被名单拦截：tool=%s 原因=%s", name, block)
        # 不要把内部拦截原因（如「你在全局黑名单里」）喂给大模型——会泄漏管理策略。
        # 与钩子路径一致：有 refused_hint 就用它，否则只给一句无原因的通用拒答。
        hint = (cfg.access.refused_hint or "").strip()
        message = hint if hint else "这个功能当前不可用。"
        return {
            "name": name,
            "content": f"{message}请直接这样告诉用户并停止，不要重试，也不要追问原因。",
        }

    @Tool(
        "arknights_operator_values",
        description=(
            "查询明日方舟干员的完整数值：名称与绰号识别、精英化各阶段属性（生命/攻击/防御/法抗）、"
            "天赋、技能各等级与专精数据、模组、后勤技能、精英化与专精材料，并直接发送成一张数据卡图片。"
            "只要用户提到明日方舟/方舟的干员名并想看数值、面板、技能数据、模组数据，"
            "或说「帮我看看XX的数值」「XX的面板」「XX技能专精数据」时调用，群聊里同样适用。"
            "支持干员绰号（如「小羊」「瑕光」）与常见错别字。"
        ),
        parameters=[
            ToolParameterInfo(
                name="name",
                param_type=ToolParamType.STRING,
                description="干员名称或常用绰号，例如「逻各斯」「艾雅法拉」「小羊」",
                required=True,
            ),
        ],
    )
    async def tool_operator(self, name: str = "", **kwargs: Any) -> Dict[str, Any]:
        blocked = self._tool_block("arknights_operator_values")
        if blocked:
            return blocked
        stream_id = self._resolve_stream(kwargs)
        # 同一条消息里的前缀指令已经发过卡片时，这里不再重复发图
        if stream_id and self._already_served("operator", {"name": name}, stream_id):
            self.ctx.logger.info("跳过重复发图：干员 %s 刚刚已由前缀指令发出", name)
            return {
                "name": "arknights_operator_values",
                "content": f"「{name}」的数据卡刚刚已经发在聊天里了，不要再发一次，也不要复述卡片内容。",
            }
        try:
            text, image = await self._answer("operator", {"name": name})
        except Exception as exc:
            self.ctx.logger.error("工具查询失败 name=%s: %s", name, exc)
            return {
                "name": "arknights_operator_values",
                "content": f"查询「{name}」失败，请直接告诉用户稍后再试，不要猜测数据。",
            }
        note = ""
        if image:
            if stream_id:
                self._mark_served("operator", {"name": name}, stream_id)
                # 等发送结果再决定话术：发失败时让大模型用下面的数值摘要兜底，
                # 而不是谎称「已发出」又禁止它输出任何文字。
                sent = await self._send_image(image, stream_id)
                note = (
                    "\n（数据卡已直接发出；不要再输出任何文字，不要复述、点评或补充说明）"
                    if sent else "\n（图片发送失败，请用上面的数值摘要用文字回答，不要声称发了图片）"
                )
            else:
                note = "\n（暂时定位不到会话，未能发送图片，可用纯文本数值回答）"
        elif not cast(ArknightsConfig, self.config).render.send_image:
            note = "\n（图片发送已在配置中关闭）"
        return {"name": "arknights_operator_values", "content": text + note}

    @Tool(
        "arknights_material_drop",
        description=(
            "查询某个明日方舟材料在哪一关刷最划算，数据来自企鹅物流掉率统计 + 一图流材料估值。"
            "会直接发一张「综合效率推荐」图片：按材料效率（掉率 × 材料理智价值 ÷ 理智）排序，"
            "同时给出关卡综合效率（含副产物）、期望理智每件与样本量。"
            "当用户问「XX材料在哪刷」「XX去哪刷最好」「刷XX要多少理智」时调用，群聊里同样适用。"
        ),
        parameters=[
            ToolParameterInfo(
                name="item",
                param_type=ToolParamType.STRING,
                description="材料名称，例如「固源岩」「异铁组」「聚酸酯块」",
                required=True,
            ),
            ToolParameterInfo(
                name="limit",
                param_type=ToolParamType.INTEGER,
                description="返回几条关卡推荐，默认 5",
                required=False,
            ),
        ],
    )
    async def tool_drop(self, item: str = "", limit: int = 8, **kwargs: Any) -> Dict[str, Any]:
        blocked = self._tool_block("arknights_material_drop")
        if blocked:
            return blocked
        stream_id = self._resolve_stream(kwargs)
        # 与 tool_operator 对齐：去重检查放在渲染之前，避免并发调用重复发图
        if stream_id and self._already_served("drop", {"item": item}, stream_id):
            return {
                "name": "arknights_material_drop",
                "content": "「" + item + "」的刷取推荐图刚刚已经发在聊天里了，不要再发一次，"
                "也不要复述图片内容。",
            }
        try:
            text, image = await self._answer("drop", {"item": item, "limit": limit})
        except Exception as exc:
            return {"name": "arknights_material_drop", "content": f"查询「{item}」掉率失败：{exc}"}
        if image:
            if stream_id:
                self._mark_served("drop", {"item": item}, stream_id)
            sent = await self._send_image(image, stream_id) if stream_id else False
            if sent:
                note = text or f"「{item}」的刷取推荐图已发送。"
                return {
                    "name": "arknights_material_drop",
                    "content": note + "（图片已直接发出；不要再输出任何文字，不要复述、点评或补充说明）",
                }
            return {
                "name": "arknights_material_drop",
                "content": text + "\n（图片发送失败或定位不到会话，请用上面的文字内容回答，不要声称发了图片）"
                if text else f"未能发送「{item}」的推荐图，请告诉用户稍后再试。",
            }
        return {"name": "arknights_material_drop", "content": text}

    # ------------------------------------------------------ WebUI 控制台页面
    @API(
        "arknights_calendar",
        description="版本日历数据：进行中/即将开启/刚结束的活动与卡池",
        version="1",
    )
    async def api_calendar(self, **kwargs: Any) -> Dict[str, Any]:
        """给插件 WebUI 页面（webui.json）用的只读数据接口。"""
        empty: Dict[str, Any] = {
            "updated": "",
            "activities": {"current": [], "upcoming": [], "ended": []},
            "banners": {"current": [], "upcoming": [], "ended": []},
            "highlights": [
                {"name": "", "full_name": "", "kind": "", "span": "", "thumb": "", "progress": 0.0}
                for _ in range(6)
            ],
            "stats": {"current": 0, "upcoming": 0, "ended": 0, "banners": 0},
            "phases": [],
        }
        try:
            snap = await self._run(self.svc.calendar_snapshot, False)
        except Exception as exc:
            self.ctx.logger.warning("WebUI 日历数据获取失败：%s", exc)
            return empty
        if not isinstance(snap, dict):
            return empty
        acts = snap.get("activities") or {}
        bans = snap.get("banners") or {}

        def with_progress(rows: Any) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for row in rows or []:
                prog = row.get("progress")
                if not isinstance(prog, (int, float)):
                    prog = 0.0
                out.append({**row, "progress": float(prog), "progress_text": f"{float(prog):.0f}%"})
            return out

        try:
            highlights = await self._run(self.svc.calendar_highlights, snap, 6)
        except Exception as exc:
            self.ctx.logger.warning("WebUI 活动缩略图生成失败：%s", exc)
            highlights = []

        return {
            "updated": str(snap.get("updated") or ""),
            "activities": {
                "current": with_progress(acts.get("current")),
                "upcoming": with_progress(acts.get("upcoming")),
                "ended": with_progress(acts.get("ended")),
            },
            "banners": {
                "current": list(bans.get("current") or []),
                "upcoming": list(bans.get("upcoming") or []),
                "ended": list(bans.get("ended") or []),
            },
            "highlights": highlights,
            "stats": {
                "current": len(acts.get("current") or []),
                "upcoming": len(acts.get("upcoming") or []),
                "ended": len(acts.get("ended") or []),
                "banners": len(bans.get("current") or []),
            },
            "phases": list(snap.get("phases") or []),
        }


def create_plugin() -> MaiBotPlugin:
    """Plugin factory export for MaiBot 1.2+."""
    return ArknightsMasterPlugin()
