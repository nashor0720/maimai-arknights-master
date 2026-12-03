"""端到端测试：用 maibot_sdk 替身跑通插件（不需要真的 MaiBot）。

运行：

    python tests\\test_plugin.py           # 全部
    python tests\\test_plugin.py quick     # 跳过联网的慢用例
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import traceback


class Skipped(Exception):
    """用例因缺少可选夹具而跳过：不算通过，也不算失败。"""


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "stub_sdk"))
sys.path.insert(0, ROOT)

import plugin as plugin_mod  # noqa: E402


def make_plugin():
    p = plugin_mod.ArknightsMasterPlugin()
    p.config.basic.cache_dir = os.path.join(HERE, "_cache")
    p.config.plugin.enabled = True
    p.config.render.timeout_sec = 90.0
    return p


def real_session(platform: str = "qq", *, group_id: str = "", user_id: str = "") -> str:
    """复刻宿主 ``SessionUtils.calculate_session_id``（MD5），用于贴近真实会话号。"""
    if group_id:
        raw = f"{platform}_{group_id}"
    else:
        raw = f"{platform}_{user_id}_private"
    return hashlib.md5(raw.encode()).hexdigest()


def msg(
    text: str,
    user_id: str = "10001",
    session: str = "sess-1",
    group_id: str = "",
    platform: str = "qq",
) -> dict:
    info = {"user_info": {"user_id": user_id}}
    if group_id:
        info["group_info"] = {"group_id": group_id, "group_name": "测试群"}
    return {
        "processed_plain_text": text,
        "session_id": session,
        "is_notify": False,
        "platform": platform,
        "message_info": info,
    }


async def call_hook(p, text: str, **kwargs):
    return await p.handle_command(message=msg(text, **kwargs))


async def test_usage_help(p) -> None:
    result = await call_hook(p, "/ark")
    stream, text = p.ctx.send.texts[-1]
    assert stream == "sess-1", stream
    assert "指令" in text, text
    assert "/ark 刷" in text, text
    # 现在只保留三个功能：干员卡、材料卡、公招截图
    for gone in ("公招 减速", "性价比", "估值", "同步", "攒抽", "结局"):
        assert gone not in text, f"帮助里不该再出现「{gone}」：{text}"
    assert isinstance(result, dict) and result.get("action") == "abort", result
    print("  ✓ /ark 帮助文案，并 abort 掉后续链路")

    before = len(p.ctx.send.texts)
    result = await call_hook(p, "/ark 帮助")
    assert len(p.ctx.send.texts) == before + 1, "帮助子命令没有回复"
    assert "指令" in p.ctx.send.texts[-1][1]
    print("  ✓ /ark 帮助 子命令")

    # 已彻底移除的功能不再有关键词回复（落到干员查询的「没找到」提示）
    before = len(p.ctx.send.texts)
    result = await call_hook(p, "/ark 攒抽 18000")
    assert len(p.ctx.send.texts) == before + 1, "前缀指令应当有回复"
    said = p.ctx.send.texts[-1][1]
    assert "没找到" in said, said
    assert isinstance(result, dict) and result.get("action") == "abort", result
    print("  ✓ 已移除的关键词没有专门回复")

    result = await call_hook(p, "今天天气不错")
    assert result is None, result
    print("  ✓ 无关消息不 abort（交还原有链路）")


async def test_operator(p) -> None:
    await call_hook(p, "/ark 逻各斯")
    assert p.ctx.send.texts or p.ctx.send.images, "没有任何输出"
    if p.ctx.send.images:
        stream, b64 = p.ctx.send.images[-1]
        assert stream == "sess-1"
        assert len(b64) > 100000, f"图片太小：{len(b64)}"
        print(f"  ✓ 干员卡片图片已发送（base64 {len(b64) // 1024} KB）")
    else:
        stream, text = p.ctx.send.texts[-1]
        assert "逻各斯" in text, text
        print("  ✓ 干员数值文本（图片未发送，走了降级）")


async def test_no_double_send(p) -> None:
    _reset_send(p)
    result = await call_hook(p, "/ark 逻各斯")
    assert isinstance(result, dict) and result.get("action") == "abort", result
    images_after_hook = len(p.ctx.send.images)
    assert images_after_hook >= 1, "钩子没有发图"

    # 模拟同一会话里大模型又调了一次工具：必须不再发第二张图
    await p.tool_operator(name="逻各斯", stream_id="sess-1")
    await asyncio.sleep(0.05)
    assert len(p.ctx.send.images) == images_after_hook, "工具重复发了第二张图"
    print("  ✓ 钩子已发图时，工具不再重复发图")

    # 新会话（不同 stream）应正常发图
    await p.tool_operator(name="逻各斯", stream_id="sess-2")
    await asyncio.sleep(0.4)
    assert len(p.ctx.send.images) == images_after_hook + 1, "新会话被误去重"
    print("  ✓ 不同会话不受去重影响")


async def test_drop(p) -> None:
    before_img = len(p.ctx.send.images)
    before_txt = len(p.ctx.send.texts)
    await call_hook(p, "/ark 刷 固源岩")
    if len(p.ctx.send.images) > before_img:
        _, b64 = p.ctx.send.images[-1]
        raw = base64.b64decode(b64)
        assert raw[:4] == b"\x89PNG", raw[:8]
        assert len(raw) > 20000, f"图片太小：{len(raw)}"
        if len(p.ctx.send.texts) > before_txt:
            _, text = p.ctx.send.texts[-1]
            assert "固源岩" in text and "效率" in text, text
        print(f"  ✓ 材料刷取推荐图（base64 {len(b64) // 1024} KB）")
    else:
        _, text = p.ctx.send.texts[-1]
        assert "固源岩" in text and "理智" in text, text
        print("  ✓ 材料刷取推荐（文本降级）\n   " + text.splitlines()[1])


async def test_drop_rules(p) -> None:
    """百分比一律 ≤100%（最优 = 100%），且活动关只留当期活动。"""
    import time as _time

    svc = p.svc
    found, rows, value_ap = svc.drop_table("固源岩", limit=8)
    assert rows, "固源岩没有推荐结果"
    rels = [r.target_rel for r in rows]
    stage_rels = [r.stage_rel for r in rows if r.stage_rel is not None]
    assert all(0.0 <= v <= 1.0001 for v in rels), rels
    assert abs(max(rels) - 1.0) < 1e-6, f"材料效率最高应为 100%，实际 {max(rels)}"
    assert all(0.0 <= v <= 1.0001 for v in stage_rels), stage_rels
    assert abs(max(stage_rels) - 1.0) < 1e-6, f"关卡综合最高应为 100%，实际 {max(stage_rels)}"
    print(f"  ✓ 百分比都是相对值（材料效率最高 {max(rels) * 100:.0f}%）")

    now_ms = _time.time() * 1000
    stages = svc.penguin.stage_map("CN")
    stage_by_code = {s.get("code"): s for s in stages.values()}
    for r in rows:
        if r.stage_type != "ACTIVITY":
            continue
        st = stage_by_code.get(r.code) or {}
        entry = (st.get("existence") or {}).get("CN") or {}
        close_ms = entry.get("closeTime")
        assert close_ms and close_ms > now_ms, f"{r.code} 不是当期活动却被推荐了"
    print(f"  ✓ 活动关只留当期活动（{sum(1 for r in rows if r.stage_type == 'ACTIVITY')} 个）")


async def test_removed_features(p) -> None:
    """性价比/估值/公招文本查询/手动同步都已移除：前缀会落到干员查询。"""
    for cmd in ("/ark 性价比", "/ark 估值 固源岩", "/ark 公招 减速 狙击", "/ark 公招 必出", "/ark 同步"):
        before = len(p.ctx.send.texts)
        await call_hook(p, cmd)
        assert len(p.ctx.send.texts) == before + 1, f"{cmd} 应当有回复"
        said = p.ctx.send.texts[-1][1]
        assert "没找到" in said, f"{cmd} 不该再有专门功能：{said}"
    print("  ✓ 已移除的查询类功能都落到普通干员查询")


async def test_tools_registered(p) -> None:
    names = set()
    for attr in dir(plugin_mod.ArknightsMasterPlugin):
        fn = getattr(plugin_mod.ArknightsMasterPlugin, attr)
        info = getattr(fn, "__tool__", None)
        if info:
            names.add(info["name"])
            assert info["description"], f"{info['name']} 缺少 description"
    expected = {
        "arknights_operator_values",
        "arknights_material_drop",
    }
    missing = expected - names
    assert not missing, f"缺少工具注册：{missing}"
    gone = names - expected
    assert not gone, f"这些工具应当已删除：{gone}"
    print(f"  ✓ {len(names)} 个 @Tool 已注册：{', '.join(sorted(names))}")


async def test_config(p) -> None:
    # [plugin] 是 MaiBot 的保留节，缺了会导致"配置校验失败，工具和调度已暂停"
    assert p.config.plugin.enabled is True
    assert p.config.plugin.config_version, "plugin.config_version 不能为空"
    assert p.config.render.send_image is True
    assert p.config.permission.admin_users == []
    assert p.config.access.mode == "off"
    assert p.config.basic.command_prefixes == ["/ark"]
    assert p.config.sync.enabled is True
    assert 1 <= p.config.sync.interval_hours <= 720
    assert p.config.data.include_event_stages is True, "当期活动关卡应默认参与推荐"
    assert p.config.keyword.enabled is True
    assert "325是什么意思" in p.config.keyword.keywords
    assert "真拿你没办法，坐好喽" in p.config.keyword.reply_text, "325 默认回复文案不能为空"
    assert 0.0 <= p.config.delay.send_delay_seconds <= 30.0
    print(f"  ✓ 配置模型可实例化（含嵌套段，config_version={p.config.plugin.config_version}）")


async def test_keyword_reply(p) -> None:
    """从 325 插件合并来的关键词固定回复：命中→单条原样文案→abort；回显不触发；延迟生效。"""
    cfg = p.config
    cfg.keyword.enabled = True
    cfg.keyword.keywords = ["325是什么意思"]
    cfg.keyword.reply_text = "坐好喽，答案是325分"
    cfg.keyword.cooldown_seconds = 0
    cfg.keyword.reply_in_group = True
    cfg.delay.send_delay_seconds = 0.0  # 测试不等延迟
    cfg.access.mode = "off"

    _reset_send(p)
    p._keyword_last_at.clear()
    p._keyword_last_msg.clear()
    p._self_ids = set()

    # 1) 命中关键词 → 原样单条回复 + abort
    res = await call_hook(p, "325是什么意思？", group_id="726536549")
    assert isinstance(res, dict) and res.get("action") == "abort", res
    assert p.ctx.send.texts and p.ctx.send.texts[-1][1] == "坐好喽，答案是325分", p.ctx.send.texts
    assert len(p.ctx.send.texts) == 1, "关键词只回一条"
    assert not p.ctx.send.images
    print("  ✓ 关键词命中：单条原样回复并 abort")

    # 2) 回显片段（文案自身）→ 不触发，放行给正常链路
    _reset_send(p)
    res = await call_hook(p, "真拿你没办法，坐好喽", group_id="726536549")
    assert res is None, res
    assert not p.ctx.send.texts
    print("  ✓ 自身回显不触发（防自问自答）")

    # 3) 机器人自己的账号发的 → 不触发
    _reset_send(p)
    p._self_ids = {"99999"}
    res = await call_hook(p, "325是什么意思", user_id="99999", group_id="726536549")
    assert res is None, res
    assert not p.ctx.send.texts
    p._self_ids = set()
    print("  ✓ 自身消息不触发")

    # 4) 无关消息不触发
    _reset_send(p)
    res = await call_hook(p, "今天天气不错", group_id="726536549")
    assert res is None, res
    print("  ✓ 无关消息放行")

    # 5) 延迟配置真的被读取（用 monkeypatch 计数 sleep）
    cfg.delay.send_delay_seconds = 2.0
    slept = []
    orig_sleep = p._send_text_delayed
    async def spy(text, stream):
        slept.append(cfg.delay.send_delay_seconds)
        await orig_sleep(text, stream)
    p._send_text_delayed = spy  # type: ignore[assignment]
    _reset_send(p)
    cfg.keyword.reply_text = "延迟测试"
    await call_hook(p, "325是什么意思", group_id="726536549")
    assert slept and slept[0] == 2.0, "关键词回复应走延迟发送路径"
    p._send_text_delayed = orig_sleep  # type: ignore[assignment]
    cfg.delay.send_delay_seconds = 0.0
    print("  ✓ 回复延迟路径已接入")

    # 6) 关键词回复受 [access] 黑白名单约束（不可绕过访问限制）
    cfg.access.mode = "whitelist"
    cfg.access.group_whitelist = ["888888"]
    cfg.access.refused_hint = ""
    cfg.permission.admin_users = ["10000"]
    _reset_send(p)
    res = await call_hook(p, "325是什么意思", user_id="20001", group_id="726536549")
    assert res is None and not p.ctx.send.texts, f"非白名单群不应触发关键词回复: {res} {p.ctx.send.texts}"
    # 管理员豁免仍可触发
    _reset_send(p)
    res = await call_hook(p, "325是什么意思", user_id="10000", group_id="726536549")
    assert isinstance(res, dict) and res.get("action") == "abort" and p.ctx.send.texts, "管理员豁免应触发"
    # 黑名单用户 + 统一拦截提示
    cfg.access.mode = "off"
    cfg.access.user_blacklist = ["20001"]
    cfg.access.refused_hint = "暂未开放"
    _reset_send(p)
    res = await call_hook(p, "325是什么意思", user_id="20001", group_id="726536549")
    assert isinstance(res, dict) and res.get("action") == "abort", res
    assert p.ctx.send.texts and p.ctx.send.texts[-1][1] == "暂未开放", p.ctx.send.texts
    # 还原
    cfg.access.user_blacklist = []
    cfg.access.group_whitelist = []
    cfg.access.refused_hint = ""
    cfg.permission.admin_users = []
    print("  ✓ 关键词回复受黑白名单约束（含静默/统一提示/管理员豁免）")


async def test_fuzzy_item(p) -> None:
    # 材料名打错字也要接住（半自动溶剂 vs 半自然溶剂），否则整句会漏进大模型，多出一句点评
    saved = p._item_names
    p._item_names = {"半自然溶剂", "精炼溶剂", "固源岩", "异铁"}
    try:
        assert p._find_item_name("半自然溶剂怎么刷") == "半自然溶剂"
        assert p._fuzzy_item_name("半自动溶剂怎么刷") == "半自然溶剂"
        assert p._fuzzy_item_name("今天天气不错") == ""
        assert p._parse_natural("半自动溶剂怎么刷") == ("drop", {"item": "半自然溶剂"})
        assert p._parse_natural("半自动溶剂在哪刷") == ("drop", {"item": "半自然溶剂"})
        # 只提材料名、没有刷取意图时依然安静
        assert p._parse_natural("半自动溶剂") is None
    finally:
        p._item_names = saved
    print("  ✓ 材料名错字可纠正（半自动溶剂 → 半自然溶剂）")


def _reset_send(p) -> None:
    p.ctx.send.texts.clear()
    p.ctx.send.images.clear()


async def test_prefix_and_group(p) -> None:
    # /ark 前缀（用户在群里打的就是这个）
    _reset_send(p)
    result = await call_hook(p, "/ark")
    _, text = p.ctx.send.texts[-1]
    assert "指令" in text, text
    assert isinstance(result, dict) and result.get("action") == "abort"
    print("  ✓ /ark 前缀命中并 abort")

    # "arknights" 不能被当成 "ark" 前缀吃掉
    _reset_send(p)
    result = await call_hook(p, "arknights")
    assert not p.ctx.send.texts and not p.ctx.send.images, "arknights 被误判成指令"
    assert result is None, result
    print("  ✓ 长单词不会被前缀误伤")

    # 群聊 + 明确话题 → 自动作答；无关闲聊 → 保持安静
    gid = "828684887"
    gsess = real_session(group_id=gid)
    _reset_send(p)
    result = await call_hook(p, "固源岩在哪关刷最好", session=gsess, group_id=gid)
    assert p.ctx.send.images or p.ctx.send.texts, "群聊自动回答没触发"
    assert isinstance(result, dict) and result.get("action") == "abort"
    print("  ✓ 群聊自动识别（刷材料）并 abort")

    _reset_send(p)
    result = await call_hook(p, "今天天气不错啊", session=gsess, group_id=gid)
    assert not p.ctx.send.texts and not p.ctx.send.images, "无关闲聊被误触发"
    assert result is None, result
    print("  ✓ 无关闲聊保持安静")


async def test_access(p) -> None:
    cfg = p.config
    gid, uid, other = "828684887", "10001", "20002"
    gsess = real_session(group_id=gid)
    psess = real_session(user_id=uid)

    # 关键回归：真实 session_id 是 MD5，群聊必须靠 message_info.group_info 判定
    cfg.access.mode = "whitelist"
    cfg.access.group_whitelist = [gid]
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=gsess, group_id=gid)
    assert p.ctx.send.texts, "群聊白名单命中却被拦（MD5 会话号判定失败）"
    print("  ✓ 群聊白名单命中（MD5 会话号 + group_info）")

    # 群聊白名单未命中 → 静默（即便发送者在私聊白名单里也不该放行群聊）
    cfg.access.private_whitelist = [other]
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=real_session(group_id="999999"), group_id="999999")
    assert not p.ctx.send.texts, "白名单外的群仍被响应"
    print("  ✓ 群聊白名单未命中 → 静默（私聊白名单不参与群聊判定）")

    # 私聊白名单命中 → 有响应；未命中 → 静默
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=psess)
    assert p.ctx.send.texts, "私聊白名单命中却没响应"
    _reset_send(p)
    await call_hook(p, "/ark", user_id="30003", session=real_session(user_id="30003"))
    assert not p.ctx.send.texts, "私聊白名单外仍被响应"
    print("  ✓ 私聊白名单只作用于私聊")

    # 群聊黑名单优先于群聊白名单
    cfg.access.group_blacklist = [gid]
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=gsess, group_id=gid)
    assert not p.ctx.send.texts, "群聊黑名单没有优先于白名单"
    print("  ✓ 群聊黑名单优先")
    cfg.access.group_blacklist = []

    # 私聊黑名单
    cfg.access.mode = "off"
    cfg.access.private_blacklist = [other]
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=psess)
    assert not p.ctx.send.texts, "私聊黑名单没有生效"
    print("  ✓ 私聊黑名单生效")
    cfg.access.private_blacklist = []

    # 全局用户黑名单：群里也挡
    cfg.access.user_blacklist = [other]
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=gsess, group_id=gid)
    assert not p.ctx.send.texts, "全局用户黑名单没有生效"
    print("  ✓ 全局用户黑名单")
    cfg.access.user_blacklist = []

    # 管理员豁免
    cfg.access.mode = "whitelist"
    cfg.permission.admin_users = [uid]
    _reset_send(p)
    await call_hook(p, "/ark", user_id=uid, session=real_session(group_id="777777"), group_id="777777")
    assert p.ctx.send.texts, "管理员没有被豁免"
    print("  ✓ 管理员豁免")

    # 关掉群聊
    cfg.access.mode = "off"
    cfg.access.allow_group = False
    _reset_send(p)
    await call_hook(p, "/ark", user_id=other, session=gsess, group_id=gid)
    assert not p.ctx.send.texts, "allow_group=false 仍然响应"
    print("  ✓ allow_group 开关生效")

    # 工具入口同样受名单约束（传入宿主真实上下文 stream_id/group_id/user_id，绝不依赖全局 _last_*）
    cfg.access.allow_group = True
    cfg.access.user_blacklist = [other]
    res = await p.tool_drop(item="固源岩", stream_id=gsess, group_id=gid, user_id=other)
    # 工具入口的拒答不应泄漏具体拦截原因（如「你在黑名单里」），只给通用文案
    assert "不可用" in res["content"] and "黑名单" not in res["content"], res
    print("  ✓ @Tool 入口也走黑白名单（且不泄漏拦截原因）")

    # 还原
    cfg.access.user_blacklist = []
    cfg.permission.admin_users = []
    cfg.access.group_whitelist = []
    cfg.access.private_whitelist = []
    p._last_user_id = uid
    p._last_stream_id = gsess

    # 状态查询：应认得出群聊与群号
    _reset_send(p)
    await call_hook(p, "/ark 状态", user_id=uid, session=gsess, group_id=gid)
    _, text = p.ctx.send.texts[-1]
    assert "会话号" in text and "名单模式" in text, text
    assert "群聊" in text and gid in text, text
    print("  ✓ 状态自查（认得群聊 + 群号）")


async def test_recruit_scan(p) -> None:
    # 用仓库里的公招截图样例跑「发图 → 自动识别 → 回组合图」这条路径
    sample = os.path.join(ROOT, "tools", "fixtures", "recruit_sample.png")
    assert os.path.exists(sample), "随仓库提供的公招夹具缺失：tools/fixtures/recruit_sample.png"
    import base64

    with open(sample, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()

    _reset_send(p)
    message = msg("", user_id="10001", session="sess-1")
    message["raw_message"] = [{"type": "image", "binary_data_base64": b64}]
    result = await p.handle_command(message=message)
    assert isinstance(result, dict) and result.get("action") == "abort", result
    assert p.ctx.send.images, "没有发出公招可能性图"
    stream, img_b64 = p.ctx.send.images[-1]
    assert stream == "sess-1"
    assert len(img_b64) > 60000, f"图片太小：{len(img_b64)}"
    assert any("识别到" in t for _, t in p.ctx.send.texts), p.ctx.send.texts
    print(f"  ✓ 公招截图识别并发图（base64 {len(img_b64) // 1024} KB）")

    # 普通图片不该被当成公招图
    _reset_send(p)
    card = os.path.join(ROOT, "assets", "icon.png")
    with open(card, "rb") as fh:
        nb64 = base64.b64encode(fh.read()).decode()
    message = msg("今天天气不错", user_id="10001", session="sess-1")
    message["raw_message"] = [{"type": "image", "binary_data_base64": nb64}]
    result = await p.handle_command(message=message)
    assert result is None, result
    assert not p.ctx.send.images and not p.ctx.send.texts, (p.ctx.send.images, p.ctx.send.texts)
    print("  ✓ 非公招图片保持安静")


async def test_recruit_scan_gold(p) -> None:
    """金色高亮的「高级资深干员」与「支援机械」这两种难认的标签。"""
    from arkmaster import recruit_scan

    sample = os.path.join(ROOT, "tools", "fixtures", "recruit_sample_gold.png")
    assert os.path.exists(sample), "随仓库提供的金色标签夹具缺失：tools/fixtures/recruit_sample_gold.png"
    tags = recruit_scan.read_tags(sample)
    expect = ["先锋", "高级资深干员", "支援", "减速", "支援机械"]
    missing = [t for t in expect if t not in tags]
    assert not missing, f"没认出来：{missing}（实际 {tags}）"
    print(f"  ✓ 金色高亮标签与支援机械都能认出（{len(tags)} 个）")


async def test_recruit_scan_gold5(p) -> None:
    """金色高亮的 5★「资深干员」也要能认出（合成截图，跑 tools/make_recruit_fixture.py 生成）。"""
    from arkmaster import recruit_scan

    sample = os.path.join(ROOT, "tools", "_recruit_gold5.png")
    if not os.path.exists(sample):
        raise Skipped("缺少可选夹具 tools/_recruit_gold5.png（运行 tools/make_recruit_fixture.py 生成）")
    tags = recruit_scan.read_tags(sample)
    expect = ["先锋", "资深干员", "支援", "群攻", "减速"]
    missing = [t for t in expect if t not in tags]
    assert not missing, f"没认出来：{missing}（实际 {tags}）"
    print(f"  ✓ 金色高亮的资深干员也能认出（{len(tags)} 个）")


async def test_schema_labels(p) -> None:
    # UI 汉化：字段标题取 json_schema_extra['label']，缺失会回落到英文键名。
    # 这段必须用真 SDK，替身里没有 config 模块，跳过后由 tools/validate_config.py 覆盖。
    try:
        from maibot_sdk import config as cfg_mod
    except ImportError:
        raise Skipped("替身 SDK 无 config 模块；UI 汉化真校验见 tools/validate_config.py")

    schema = cfg_mod.generate_plugin_config_schema(
        plugin_mod.ArknightsConfig,
        plugin_id=plugin_mod.PLUGIN_ID,
        plugin_name="憧憬成为明日方舟糕手",
        plugin_version="1.1.0",
        plugin_description="",
        plugin_author="arkmaster",
    )
    tags = {"plugin", "basic", "render", "data", "sync", "permission", "access"}
    assert tags <= set(schema["sections"]), set(schema["sections"])
    bad = []
    for name, sec in schema["sections"].items():
        for fname, field in (sec.get("fields") or {}).items():
            label = field.get("label") or ""
            if not any("\u4e00" <= ch <= "\u9fff" for ch in label):
                bad.append(f"{name}.{fname}={label!r}")
    assert not bad, f"未汉化字段：{bad}"
    print(f"  ✓ {len(schema['sections'])} 段配置全中文（含黑白名单）")


async def test_natural_language(p) -> None:
    # 自然语言（无前缀）= 与带前缀完全一致：发完即 abort，不被大模型点评
    sess = real_session(user_id="10001")

    _reset_send(p)
    result = await call_hook(p, "帮我看看逻各斯的数值", session=sess)
    assert p.ctx.send.images, "自然语言没发图"
    assert isinstance(result, dict) and result.get("action") == "abort", result
    print("  ✓ 自然语言命中干员并 abort")

    _reset_send(p)
    result = await call_hook(p, "固源岩在哪关刷最好", session=sess)
    # 现在是「综合效率推荐图」，图片成功就不额外发文本
    assert p.ctx.send.images or p.ctx.send.texts, "自然语言没回答材料掉落"
    if p.ctx.send.texts:
        _, text = p.ctx.send.texts[-1]
        assert "固源岩" in text and ("理智" in text or "掉率" in text), text
    assert isinstance(result, dict) and result.get("action") == "abort"
    print("  ✓ 自然语言命中材料掉落并 abort")

    # 各种「刷材料」说法都要走钩子（否则消息会进大模型，工具发完图后大模型还会补一句点评）
    for asked in ("要怎么刷固源岩", "固源岩怎么刷", "刷固源岩", "固源岩在哪打", "固源岩掉率"):
        _reset_send(p)
        result = await call_hook(p, asked, session=sess)
        assert p.ctx.send.images or p.ctx.send.texts, f"{asked!r} 应该直接给出刷取结果"
        assert isinstance(result, dict) and result.get("action") == "abort", (asked, result)
    print("  ✓ 「怎么刷/刷X/掉率」等说法都走钩子")

    # 只提到材料名、没有刷取意图时不触发
    for mention in ("固源岩", "我要固源岩", "这个固源岩挺好看"):
        _reset_send(p)
        result = await call_hook(p, mention, session=sess)
        assert not p.ctx.send.texts and not p.ctx.send.images, f"{mention!r} 被误触发"
        assert result is None, (mention, result)
    print("  ✓ 只提材料名不触发")

    # 句子里没有真正的干员名时，不能跑去查一次 PRTS 再回「没找到」
    for noise in ("这个干员好强", "今天天气不错", "晚上吃什么"):
        _reset_send(p)
        result = await call_hook(p, noise, session=sess)
        assert not p.ctx.send.texts and not p.ctx.send.images, f"{noise!r} 被误触发"
        assert result is None, result
    print("  ✓ 非查询句保持安静")

    # 只是「提到」干员名或意图不够明确（没有明确查数值/面板/卡片词）也不许发图
    for mention in (
        "塔露拉",
        "我抽到塔露拉了",
        "塔露拉好帅啊",
        "塔露拉这个角色我好喜欢",
        "刚打完塔露拉",
        "逻各斯",
        "帮我查一下逻各斯",
    ):
        _reset_send(p)
        result = await call_hook(p, mention, session=sess)
        assert not p.ctx.send.texts and not p.ctx.send.images, f"{mention!r} 被误触发成查数值"
        assert result is None, f"{mention!r} 不该 abort 消息链：{result}"
    print("  ✓ 只提到干员名或意图不明确时不触发")

    # 带明确数值/面板/卡片/技能意图才算，且前缀/自然语言都能命中
    for asked in ("逻各斯的数值", "看看逻各斯的面板", "逻各斯技能数据", "逻各斯干员卡"):
        _reset_send(p)
        result = await call_hook(p, asked, session=sess)
        assert p.ctx.send.images, f"{asked!r} 应该发数值卡"
        assert isinstance(result, dict) and result.get("action") == "abort", result
    print("  ✓ 有明确查询意图才触发")

    # 找不到干员时给中文提示，绝不出英文 MediaWiki 报错
    _reset_send(p)
    result = await call_hook(p, "/ark 这个干员好强", session=sess)
    assert p.ctx.send.texts, "未给出未命中的提示"
    _, text = p.ctx.send.texts[-1]
    assert "没找到" in text and "doesn't exist" not in text, text
    assert isinstance(result, dict) and result.get("action") == "abort"
    print("  ✓ 未命中给中文提示（前缀）")

    # 自然语言查不到干员/材料或日常同形词：静默，既不发文字也不 abort（把消息还给宿主）
    for unknown in (
        "这个干员的数值是多少",
        "帮我看看这个面板",
        "查一下那个尾巴干员的数据",
        "今天掉率感人",
        "去哪里刷存在感",
        "doc 文档属性怎么看",
        "逻各斯打这关开x模式",
        "第1模拟考多少分",
    ):
        _reset_send(p)
        result = await call_hook(p, unknown, session=sess)
        assert not p.ctx.send.texts and not p.ctx.send.images, f"{unknown!r} 不该有回复"
        assert result is None, f"{unknown!r} 不该 abort 消息链：{result}"
    print("  ✓ 自然语言查不到或日常易混语境时静默")


class _FakeSvc:
    """只记录被调用次数的 sync 替身，避免测试里真的联网。"""

    def __init__(self) -> None:
        self.calls = 0

    def sync(self, verbose: bool = True) -> str:
        self.calls += 1
        return "[1/1] ok"


async def test_auto_sync(p) -> None:
    tmp = tempfile.mkdtemp(prefix="arksync-")
    orig_cache = p.config.basic.cache_dir
    orig_service = p._service
    p.config.basic.cache_dir = os.path.join(tmp, "cache")  # 状态文件落在 tmp 里，互不干扰

    # 1. 同步时间落盘 + 人类可读
    assert p._read_last_sync() == 0.0
    p._write_last_sync(12345.0)
    assert abs(p._read_last_sync() - 12345.0) < 1e-6
    assert "从未" in p._fmt_ago(0.0)
    assert p._fmt_ago(time.time()) == "刚刚"
    assert "小时前" in p._fmt_ago(time.time() - 7200)
    print("  ✓ 同步时间落盘与格式化")

    # 2. 跑一次自动更新（走替身，不联网）
    fake = _FakeSvc()
    p._service = fake  # type: ignore[assignment]
    p._write_last_sync(0.0)
    await p._auto_sync_once()
    assert fake.calls == 1, fake.calls
    assert p._read_last_sync() > 0, "更新后应记录时间"
    print("  ✓ 自动更新执行一次并记录时间")

    # 3. 关掉自动更新后，循环不会去同步
    p.config.sync.enabled = False
    fake.calls = 0
    task = asyncio.create_task(p._auto_sync_loop())
    await asyncio.sleep(0.1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert fake.calls == 0, fake.calls
    print("  ✓ 关闭自动更新后不再同步")

    # 4. 生命周期：on_load 起任务、on_unload 收任务
    async def _noop() -> None:
        return None

    p._warmup = _noop  # type: ignore[assignment]  # 避免预热联网
    await p.on_load()
    assert p._sync_task is not None, "on_load 应启动自动更新任务"
    await p.on_unload()
    assert p._sync_task is None, "on_unload 应停掉自动更新任务"
    print("  ✓ on_load 起任务 / on_unload 收任务")

    # 还原现场，别污染后面的联网用例
    p.config.basic.cache_dir = orig_cache
    p.config.sync.enabled = True
    p._service = orig_service
    shutil.rmtree(tmp, ignore_errors=True)


async def test_riic_removed(p) -> None:
    # 基建知识库已回退删除：不该再有模块、工具或专门回答
    import importlib.util

    assert importlib.util.find_spec("arkmaster.riic") is None, "arkmaster.riic 应已删除"
    assert not hasattr(plugin_mod.ArknightsMasterPlugin, "tool_riic"), "tool_riic 应已删除"
    assert not hasattr(p.svc, "riic_answer"), "svc.riic_answer 应已删除"

    # 「基建」现在既不是指令也不是话题词，只会落到普通干员查询
    assert p._parse_command("基建 制造站生产力怎么算")[0] == "operator"
    assert p._parse_natural("搓玉值得吗") is None
    assert p._parse_natural("无人机优先投哪") is None

    sess = real_session(user_id="10001")
    _reset_send(p)
    await call_hook(p, "/ark 基建 制造站生产力怎么算", session=sess)
    _, body = p.ctx.send.texts[-1]
    assert "没找到" in body, body[:200]
    print("  ✓ 基建已彻底移除（只剩普通干员查询）")


class _FakeCalendarSvc:
    """只提供日历相关方法的替身：不联网、时间可控。"""

    def __init__(self, rows=None, start_rows=None, png: bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 40000) -> None:
        self.rows = rows or []
        self.start_rows = start_rows or []
        self.png = png
        self.cards = 0

    @property
    def calendar(self):
        """真 ArkService 通过 .calendar 暴露 Calendar，这里直接指向自己。"""
        return self

    def ending_soon(self, now=None, hours: float = 24.0, missed_grace: float = 0.0):
        return list(self.rows)

    def starting_soon(self, now=None, grace_hours: float = 12.0):
        return list(self.start_rows)

    def calendar_card(self, max_width: int = 0, refresh: bool = False):
        self.cards += 1
        return self.png, "版本日历摘要"

    def calendar_summary(self, snapshot=None) -> str:
        return "版本日历（测试）"

    def calendar_snapshot(self, refresh: bool = False):
        return {
            "updated": "2026-11-08 16:30",
            "activities": {
                "current": [{"name": "时间啊，向前！", "kind": "支线故事",
                             "span": "11-01 12:00 → 11-22 03:59", "left": "剩 13.5 天"}],
                "upcoming": [],
                "ended": [],
            },
            "banners": {
                "current": [{"name": "将雪投火", "series": "限定寻访·庆典",
                             "span": "11-01 12:00 → 11-15 03:59", "left": "剩 6.5 天",
                             "six": "塔露拉、冻河", "five": "奥尔佳"}],
                "upcoming": [],
                "ended": [],
            },
        }


async def test_calendar(p) -> None:
    # 1. 只能指令触发：自然语言不认
    assert p._parse_command("日历")[0] == "calendar"
    assert p._parse_command("版本")[0] == "calendar"
    assert p._parse_command("活动")[0] == "calendar"
    assert p._parse_command("日历 刷新")[1]["refresh"] is True
    assert p._parse_natural("现在有什么活动") is None, "日历不该走自然语言"
    print("  ✓ 日历只能指令触发")

    # 2. `/ark 日历` 真的发图并 abort
    sess = real_session(group_id="828684887")
    _reset_send(p)
    result = await call_hook(p, "/ark 日历", session=sess, group_id="828684887")
    assert isinstance(result, dict) and result.get("action") == "abort", result
    assert p.ctx.send.images, "没有发出日历图"
    _, b64 = p.ctx.send.images[-1]
    assert base64.b64decode(b64)[:4] == b"\x89PNG", "不是 PNG"
    print(f"  ✓ /ark 日历 发图（base64 {len(b64) // 1024} KB）")

    # 3. WebUI 静态 API 的返回结构
    api = await p.api_calendar()
    assert {
        "updated",
        "activities",
        "banners",
        "permanent",
        "stats",
        "phases",
        "highlights",
        "avatars",
        "sync_status",
        "refresh_status",
        "last_sync_ago",
    } <= set(api), sorted(api.keys())
    assert api["stats"]["current"] == len(api["activities"]["current"])
    for b in api["banners"]["current"]:
        if b.get("image"):
            assert b.get("banner_img", "").startswith("data:image/"), b.get("display_name")
    # 缩略图槽位固定 6 个（声明式页面没有循环，只能按下标绑定）
    slots = api["highlights"]
    assert len(slots) == 6, len(slots)
    assert all({"name", "thumb", "progress", "span"} <= set(s) for s in slots), slots
    filled = [s for s in slots if s["name"]]
    assert len(filled) == min(6, len(api["activities"]["current"])), slots
    for slot in filled:
        assert slot["thumb"].startswith("data:image/jpeg;base64,"), slot["thumb"][:40]
        # 宿主限制 data URL ≤ 24KB
        assert len(slot["thumb"]) < 24000, len(slot["thumb"])
        assert 0 <= slot["progress"] <= 100, slot["progress"]
    blanks = [s for s in slots if not s["name"]]
    assert all(not s["thumb"] for s in blanks), blanks
    print(f"  ✓ WebUI API 返回结构完整（缩略图 {len(filled)} 个）")

    # 4. 阶段节点与特殊卡池（含卫戍寻访这类只在公告里的池子）
    snap = p.svc.calendar_snapshot()
    phases = snap.get("phases") or []
    assert phases, "没有解析到活动内容更新节点"
    assert all({"activity", "title", "start", "left"} <= set(row) for row in phases), phases
    special = [
        row
        for bucket in ("current", "upcoming")
        for row in (snap.get("banners") or {}).get(bucket) or []
        if row.get("special")
    ]
    for row in special:
        assert row["series"] == "特殊寻访", row
        assert row.get("note"), row
    print(f"  ✓ 阶段节点 {len(phases)} 个 / 特殊卡池 {len(special)} 个")

    # 5. 卡池去重：同时间窗只留一个（公告空壳不能挤掉有 up 干员的真池）
    bans = snap.get("banners") or {}
    all_bans = [row for bucket in ("current", "upcoming", "ended") for row in bans.get(bucket) or []]
    windows = [(r.get("start_ts") or r.get("start"), r.get("end_ts") or r.get("end")) for r in all_bans]
    # 用显示时间判重（start/end 文案一致即同一窗口）
    disp = [(r.get("span"), r.get("series"), r.get("display_name")) for r in all_bans]
    spans = [d[0] for d in disp]
    assert len(spans) == len(set(spans)), f"同时间窗卡池重复：{spans}"
    assert all(d[2] for d in disp), f"卡池缺少 display_name：{disp}"
    up_names = [d[2] for d in disp if d[2] and "标准寻访 ·" in d[2]]
    assert up_names, "应有带 up 干员的标准寻访池"
    # 每个池都要有日历图名；常驻用 PRTS 小节标题，限时用池本名
    for r in all_bans:
        assert r.get("calendar_name"), f"卡池缺 calendar_name：{r}"
        is_rotating = "常驻" in (r.get("section") or "")
        if is_rotating:
            assert r["calendar_name"] in ("常驻标准寻访", "常驻中坚寻访&中坚甄选"), r
    print(f"  ✓ 卡池去重 + 规范名（{len(all_bans)} 个池，{len(up_names)} 个带 up 名）")

    # 6. 命名规则（合成数据，不依赖当天池子）：限时=池名+干员，常驻=标准/中坚+干员
    from arkmaster.calendar import Banner
    limited = Banner(name="海渊巡游", page="", series="", start=0, end=1, six=["克莱门莎"])
    assert limited.display_name == "海渊巡游 · 克莱门莎", limited.display_name
    assert limited.calendar_name == "海渊巡游", limited.calendar_name
    std = Banner(name="轮换 #197", page="", series="标准寻访", start=0, end=1,
                 six=["薇薇安娜", "隐德来希"], section="常驻标准寻访")
    assert std.display_name == "标准寻访 · 薇薇安娜/隐德来希", std.display_name
    assert std.calendar_name == "常驻标准寻访", std.calendar_name
    kernel = Banner(name="甄选 15", page="", series="中坚甄选", start=0, end=1,
                    section="常驻中坚寻访&中坚甄选")
    assert kernel.display_name == "中坚甄选" and not kernel.six
    assert kernel.calendar_name == "常驻中坚寻访&中坚甄选", kernel.calendar_name
    # 播报优先用 display_name
    assert limited.to_dict(0)["display_name"] == "海渊巡游 · 克莱门莎"
    print("  ✓ 卡池命名规则（限时池名+干员 / 常驻标准·中坚 / 日历图名）")

    # 7. webui.json 与本插件 API 对得上
    decl = json.loads(
        open(os.path.join(ROOT, "webui.json"), encoding="utf-8").read()
    )
    assert decl["schema_version"] == 2
    page0 = decl["pages"][0]
    assert page0["queries"]["cal"]["api"] == "arknights_calendar"
    assert page0["queries"]["sync_status"]["api"] == "arknights_sync_status"
    assert page0["queries"]["media"]["api"] == "arknights_calendar_media"
    assert page0["actions"]["refresh"]["api"] == "arknights_calendar_refresh"
    assert page0["actions"]["sync"]["api"] == "arknights_sync"
    assert p.api_calendar.__api__["name"] == "arknights_calendar"
    assert p.api_sync_status.__api__["name"] == "arknights_sync_status"
    assert p.api_calendar_media.__api__["name"] == "arknights_calendar_media"
    assert p.api_calendar_refresh.__api__["name"] == "arknights_calendar_refresh"
    assert p.api_sync.__api__["name"] == "arknights_sync"
    st = await p.api_sync_status()
    assert {"refresh", "sync", "last_sync_ago"} <= set(st), st
    print("  ✓ webui.json 与本插件 5 个 WebUI API 全部对得上")


async def test_broadcast(p) -> None:
    tmp = tempfile.mkdtemp(prefix="arkbcast-")
    orig_cache = p.config.basic.cache_dir
    orig_service = p._service
    orig_ids = list(p.config.broadcast.group_ids)
    orig_enabled = p.config.broadcast.enabled
    p.config.basic.cache_dir = os.path.join(tmp, "cache")
    p.config.broadcast.enabled = True
    p.config.broadcast.group_ids = ["828684887"]
    p.config.broadcast.at_hour = 16
    p._announced = {}

    end = time.time() + 6 * 3600  # 6 小时后结束
    rows = [{"type": "activity", "name": "测试活动", "left": "剩 6.0 小时",
             "end": "11-08 22:00", "end_ts": end,
             "key": f"activity:测试活动:{int(end)}"}]
    fake = _FakeCalendarSvc(rows=rows)
    p._service = fake  # type: ignore[assignment]

    # 1. 还没到「结束前一天 16:00」→ 不播报
    assert await p._broadcast_once(now=end - 3 * 86400) == []
    assert fake.cards == 0
    print("  ✓ 未到提醒时间不播报")

    # 2. 到点后 → 往白名单群发图 + 文字（人设不可用时退回固定文案）
    _reset_send(p)
    p.ctx.persona_text = ""
    fired = await p._broadcast_once(now=end - 6 * 3600)
    assert fired, "到点却没有播报"
    assert fake.cards == 1
    assert p.ctx.send.images, "播报没发图"
    stream, b64 = p.ctx.send.images[-1]
    assert stream == p._guess_stream("qq", "828684887"), stream
    assert base64.b64decode(b64)[:4] == b"\x89PNG"
    assert p.ctx.send.texts, "既没人设文案也没有兜底文字"
    assert "活动即将结束" in p.ctx.send.texts[-1][1], p.ctx.send.texts[-1]
    print("  ✓ 到点向播报白名单群发图 + 兜底文字")

    # 2b. 人设可用时用宿主回复人设生成的文案
    p._announced = {}
    _reset_send(p)
    p.ctx.persona_text = "兄弟们，签到别拖到最后一天啊，今晚就过期了。"
    await p._broadcast_once(now=end - 6 * 3600)
    assert p.ctx.send.texts[-1][1] == p.ctx.persona_text, p.ctx.send.texts[-1]
    assert any(m == "maisaka.reply.generate" for m, _ in p.ctx.capabilities), p.ctx.capabilities
    print("  ✓ 优先使用宿主回复人设生成的文案")

    # 3. 同一条活动不重复播报（记录已落盘）
    assert p._announced, "没有记录已播报"
    assert await p._broadcast_once(now=end - 5 * 3600) == [], "重复播报了"
    assert fake.cards == 2
    saved = json.loads(p._state_file("broadcast_state.json").read_text(encoding="utf-8"))
    assert saved["announced"], saved
    print("  ✓ 同一活动不重复播报，且已持久化")

    # 3b. 错过窗口（那段时间机器人不在线）→ 结束后 12 小时内补一句
    p._announced = {}
    p.ctx.persona_text = ""
    _reset_send(p)
    assert await p._broadcast_once(now=end + 3 * 3600), "错过窗口后没有补发"
    assert p.ctx.send.texts, "补发只有图没有文字"
    p._announced = {}
    _reset_send(p)
    assert await p._broadcast_once(now=end + 20 * 3600) == [], "超过宽限期还在播报"
    print("  ✓ 错过窗口 12 小时内补发，超过则不再提")

    # 4. 学到真实会话号后优先用它
    p._known_sessions = {"828684887": "learned-session"}
    p._announced = {}
    _reset_send(p)
    await p._broadcast_once(now=end - 4 * 3600)
    assert p.ctx.send.images[-1][0] == "learned-session", p.ctx.send.images[-1]
    print("  ✓ 优先使用学到的群会话号")

    # 4b. 状态文案：不暴露具体群号，只提示本群是否在白名单
    p._last_chat_id = "828684887"
    text = p._broadcast_status_text()
    assert "828684887" not in text, "播报状态不能列出具体群号"
    assert "本群：在播报白名单内" in text and "16:00" in text, text
    p._last_chat_id = "别的群"
    assert "本群：不在播报白名单内" in p._broadcast_status_text()
    p.config.broadcast.group_ids = []
    assert "没有配置播报白名单群" in p._broadcast_status_text()
    p.config.broadcast.group_ids = orig_ids
    print("  ✓ 播报状态文案脱敏（只提示本群是否在名单）")

    # 4c. 指令： 播报 / 播报 测试
    assert p._parse_command("播报")[0] == "broadcast"
    assert p._parse_command("播报 测试")[1]["action"] == "test"
    p._announced = {}
    _reset_send(p)
    p._last_stream_id = "learned-session"
    body, image = await p._answer("broadcast", {"action": "test"})
    assert image is None and body == "", (body, image)
    assert p.ctx.send.images and p.ctx.send.images[-1][0] == "learned-session"
    assert p.ctx.send.texts, "测试播报没有文字"
    p._last_stream_id = ""
    print("  ✓ /ark 播报 测试 在当前会话立刻试发")

    # 5. 开播播报：刚开启的活动即时提醒
    saved_rows = fake.rows
    fake.rows = []
    p.config.broadcast.group_ids = ["828684887"]
    started = time.time() - 3600
    fake.start_rows = [
        {
            "type": "activity",
            "name": "新活动",
            "display_name": "新活动",
            "span": "11-22 16:00 → 12-02 03:59",
            "start": "2026-11-22 16:00",
            "end": "2026-12-02 03:59",
            "left": "剩 9.7 天",
            "status": "current",
            "start_ts": started,
        }
    ]
    p.config.broadcast.notify_start = True
    p._announced = {}
    p.ctx.persona_text = ""
    _reset_send(p)
    fired = await p._broadcast_once(now=started + 3600)
    assert fired, f"活动开启却没有播报 texts={p.ctx.send.texts} logs={p.ctx.logger.records[-6:]}"
    assert "新活动开启" in p.ctx.send.texts[-1][1], p.ctx.send.texts[-1]
    assert any(k.startswith("start:") for k in p._announced), p._announced
    print("  ✓ 活动开始也会播报")

    # 5b. 关掉开播开关后安静
    p.config.broadcast.notify_start = False
    p._announced = {}
    _reset_send(p)
    assert await p._broadcast_once(now=started + 3600) == []
    assert not p.ctx.send.images
    p.config.broadcast.notify_start = True
    fake.start_rows = []
    fake.rows = saved_rows
    p.config.broadcast.group_ids = orig_ids
    print("  ✓ 关闭开播提醒后安静")

    # 5c. 启动初期适配器未连接（ctx.send.image / text 返回 False 而不抛异常）：
    #     绝不能误记为已播报，等适配器恢复后下一轮必须能自动补发
    p.config.broadcast.group_ids = ["828684887"]
    p._announced = {}
    _reset_send(p)
    orig_send_img = p.ctx.send.image
    orig_send_txt = p.ctx.send.text

    async def _fail_img(b64: str, stream_id: str = "") -> bool:
        return False

    async def _fail_txt(txt: str, stream_id: str = "") -> bool:
        return False

    p.ctx.send.image = _fail_img  # type: ignore[assignment]
    p.ctx.send.text = _fail_txt  # type: ignore[assignment]
    assert await p._broadcast_once(now=end - 3 * 3600) == [], "发送返回 False 时不应算播报成功"
    assert not p._announced, f"发送失败时绝不能写入 _announced：{p._announced}"
    p.ctx.send.image = orig_send_img  # type: ignore[assignment]
    p.ctx.send.text = orig_send_txt  # type: ignore[assignment]
    recovered = await p._broadcast_once(now=end - 3 * 3600 + 60)
    assert recovered, "适配器恢复后下一轮应成功补发"
    assert p._announced, "补发成功后应记录去重状态"
    p.config.broadcast.group_ids = orig_ids
    print("  ✓ 适配器未就绪（send 返回 False）时不吞去重状态，恢复后自动补发")

    # 6. 关掉总开关就什么都不做
    p.config.broadcast.enabled = False
    p._announced = {}
    _reset_send(p)
    assert await p._broadcast_once(now=end - 2 * 3600) == []
    assert not p.ctx.send.images
    print("  ✓ 关闭后不播报")

    p.config.broadcast.enabled = orig_enabled
    p.config.broadcast.group_ids = orig_ids
    p.config.basic.cache_dir = orig_cache
    p._service = orig_service
    p._announced = {}
    p._known_sessions = {}
    shutil.rmtree(tmp, ignore_errors=True)


async def test_single_char_and_followup_suppression(p) -> None:
    """验证单字干员/单字材料识别（如「芬数值」「去哪里刷糖」）及插件发图后拦截宿主追评回复。"""
    p._op_names_1char.update({"芬", "黍", "令", "望", "余", "年", "黑", "W", "w"})
    p._item_names_1char.update({"糖", "碳"})
    p._item_names.update({"糖组", "代糖", "碳素"})

    # 1. 单字干员自然语言识别（直击钩子并 abort，绝不漏进大模型）
    assert p._parse_natural("芬数值") == ("operator", {"name": "芬", "quiet": True})
    assert p._parse_natural("看看黍的面板") == ("operator", {"name": "黍", "quiet": True})
    assert p._parse_natural("令y模") == ("module", {"op": "令", "selector": "y", "quiet": True})
    assert p._parse_natural("黍3技能是什么") == ("skill", {"op": "黍", "selector": "3", "quiet": True})
    assert p._parse_natural("W数值") == ("operator", {"name": "W", "quiet": True})

    # 2. 单字干员在日常复合词里绝不误触
    for non_ark in ("期望数值是多少", "剩余属性点", "指令面板", "今年面板数据", "暗黑属性", "如果是空的话面板会变吗"):
        assert p._parse_natural(non_ark) is None, f"{non_ark!r} 不该误触单字干员：{p._parse_natural(non_ark)}"
    print("  ✓ 单字干员识别（芬/黍/令/W）且日常复合词不误触")

    # 3. 单字材料识别（「去哪里刷糖」直击钩子，「刷糖组」优先最长匹配，「刷糖果」不误触）
    assert p._parse_natural("去哪里刷糖") == ("drop", {"item": "糖"})
    assert p._parse_natural("碳在哪刷") == ("drop", {"item": "碳"})
    assert p._parse_natural("去哪里刷糖组") == ("drop", {"item": "糖组"})
    assert p._parse_natural("去哪里刷糖果") is None
    assert p._parse_natural("无糖可乐在哪里买") is None
    print("  ✓ 单字材料识别（糖/碳）且复合词优先级与排除表正常")

    # 4. 即使经由 @Tool 发图，也会注册会话级回复拦截并在下一条普通消息到来时自动解除
    sess = "sess-suppress-check"
    p._suppress_followup_reply(sess, ttl=15.0)
    # 插件自身通过 maisaka.reply.generate 发起的活动播报（request_type=plugin.replyer）必须放行
    allow_plugin = await p.suppress_followup_reply(session_id=sess, request_type="plugin.replyer")
    assert allow_plugin is None, allow_plugin
    # 宿主聊天回复器（request_type=maisaka.replyer）必须被 abort 拦截（且多次重试同样拦截）
    blocked_1 = await p.suppress_followup_reply(session_id=sess, request_type="maisaka.replyer")
    blocked_2 = await p.suppress_followup_reply(session_id=sess, request_type="maisaka.replyer")
    assert isinstance(blocked_1, dict) and blocked_1.get("action") == "abort", blocked_1
    assert isinstance(blocked_2, dict) and blocked_2.get("action") == "abort", blocked_2
    # 新一条非插件查询消息进入后，立即解除该会话的拦截，恢复正常对话
    passthrough = await call_hook(p, "今天晚饭吃什么好呢", session=sess)
    assert passthrough is None
    after_normal = await p.suppress_followup_reply(session_id=sess, request_type="maisaka.replyer")
    assert after_normal is None, after_normal
    print("  ✓ @Tool 发图后拦截同轮多余文字回复，新普通消息自动恢复")


async def test_v266_audit_regressions(p) -> None:
    """验证 v2.6.6 全量代码审查修复项：敌人多级继承链、ISO时间、日历穿透与并存卡池、禁网解析、并发会话隔离等。"""
    from pathlib import Path
    from arkmaster.calendar import Banner, Calendar, _to_ts
    from arkmaster.model import parse_enemy
    from arkmaster.prts import Prts
    from arkmaster.service import ArkService, ServiceConfig
    from arkmaster import net as ark_net

    # 1. 敌人 3 级链式继承（Lv.1 改过的攻击力与抗性必须在 Lv.2 保留，不能退回 Lv.0）
    wikitext_3lv = (
        "{{敌人信息/common2|id=E1|名称=测试首领|地位级别=领袖}}\n"
        "{{敌人信息/levelcontent|index=0|最大生命值=10000|攻击力=500|防御力=300|法术抗性=20|眩晕抗性=无}}\n"
        "{{敌人信息/levelcontent|index=1|攻击力=800|眩晕抗性=有|天赋=第一阶段强化}}\n"
        "{{敌人信息/levelcontent|index=2|最大生命值=25000}}\n"
    )
    en = parse_enemy(wikitext_3lv, "测试首领")
    assert len(en.levels) == 3
    assert en.levels[2].hp == "25000"
    assert en.levels[2].atk == "800", f"Lv.2 攻击力回退到了 Lv.0：{en.levels[2].atk}"
    assert "眩晕" in en.levels[2].immunities, f"Lv.2 眩晕免疫丢失：{en.levels[2].immunities}"
    assert en.levels[2].talent == "第一阶段强化"
    print("  ✓ 敌人多等级（Lv.0 → Lv.1 → Lv.2）逐级链式继承正确")

    # 2. 日历 _to_ts 支持 ISO-8601 T 分隔符、秒数与 Z/+08:00/+09:00 时区
    ts_plain = _to_ts("2026-11-01 16:00")
    ts_iso_naive = _to_ts("2026-11-01T16:00:00")
    ts_iso_cn = _to_ts("2026-11-01T16:00:00+08:00")
    ts_iso_utc = _to_ts("2026-11-01T08:00:00Z")
    ts_iso_jp = _to_ts("2026-11-01T17:00:00+09:00")
    assert ts_plain is not None and ts_plain == ts_iso_naive == ts_iso_cn == ts_iso_utc == ts_iso_jp
    print("  ✓ 日历时间解析完整兼容 ISO-8601 T 分隔符与各时区偏移")

    # 3. 日历 30 分钟 max_age 穿透 PRTS 7 天旧缓存 + 同时间窗双卡池不互相覆盖
    tmp_cal = tempfile.mkdtemp(prefix="ark-v266-")
    try:
        prts_tmp = Prts(tmp_cal, ttl=7 * 86400)
        cal_tmp = Calendar(prts_tmp, os.path.join(tmp_cal, "calendar"), ttl=1800)
        # 预置一份 2 小时前的 PRTS wikitext 缓存（对 7 天 TTL 未过期，但对日历 30 分钟 TTL 已过期）
        key_b1 = "wikitext:卡池一览/限时寻访"
        prts_tmp._cache_write(key_b1, "OLD_WIKITEXT")
        prts_tmp._mem_ts[key_b1] = time.time() - 7200
        p_disk = prts_tmp._cache_path(key_b1)
        if p_disk and os.path.exists(p_disk):
            blob = json.loads(Path(p_disk).read_text(encoding="utf-8"))
            blob["ts"] = time.time() - 7200
            Path(p_disk).write_text(json.dumps(blob), encoding="utf-8")
        assert prts_tmp._cache_read(key_b1) == "OLD_WIKITEXT"
        assert prts_tmp._cache_read(key_b1, max_age=1800) is None, "max_age 未穿透 7 天旧缓存"

        # 同期同起止时间的限定池 + 联合行动池必须同时保留，而公告空壳池自动归并
        b_lim = Banner(name="将雪投火", page="将雪投火", series="限定寻访·庆典", start=1000, end=2000, six=["塔露拉", "冻河"])
        b_joint = Banner(name="联合行动24", page="联合行动24", series="", start=1000, end=2000, six=["林", "焰影苇草"])
        b_shell = Banner(name="将雪投火寻访", page="", series="特殊寻访", start=1000, end=2000, six=[], section="某活动")
        orig_wt = prts_tmp.wikitext
        prts_tmp.wikitext = lambda page, refresh=False, max_age=None: ""  # type: ignore[assignment]
        from arkmaster import calendar as cal_mod
        orig_pb, orig_pr = cal_mod.parse_banners, cal_mod.parse_rotating_banners
        cal_mod.parse_banners = lambda _t: [b_lim, b_joint, b_shell]  # type: ignore[assignment]
        cal_mod.parse_rotating_banners = lambda _t: []  # type: ignore[assignment]
        try:
            merged_bans = cal_tmp.banners(activities=[])
            names_kept = {b.name for b in merged_bans}
            assert names_kept == {"将雪投火", "联合行动24"}, f"同期双卡池被误覆盖：{names_kept}"
        finally:
            cal_mod.parse_banners, cal_mod.parse_rotating_banners = orig_pb, orig_pr
            prts_tmp.wikitext = orig_wt  # type: ignore[assignment]
        print("  ✓ 日历缓存 max_age 穿透生效，且同期并存多卡池不再互相覆盖")

        # 4. 解析期 allow_network=False 严禁触发任何网络请求
        orig_fetch = ark_net.fetch_json
        net_called = 0

        def _forbid_net(*_a, **_kw):
            nonlocal net_called
            net_called += 1
            raise AssertionError("解析期不应发起同步 HTTP 请求")

        ark_net.fetch_json = _forbid_net  # type: ignore[assignment]
        try:
            empty_prts = Prts(os.path.join(tmp_cal, "empty_prts"), ttl=60)
            assert empty_prts.find_enemy("未知怪物", allow_network=False) is None
            assert net_called == 0
        finally:
            ark_net.fetch_json = orig_fetch  # type: ignore[assignment]
        print("  ✓ 解析期 find_enemy(allow_network=False) 零网络阻塞验证通过")

        # 5. 单字材料「糖/碳」不会错配未知新材料
        svc_tmp = ArkService(ServiceConfig(cache_dir=os.path.join(tmp_cal, "svc")))
        svc_tmp.yituliu_values = lambda: {  # type: ignore[assignment]
            "糖": {"itemValue": 2.0, "itemValueAp": 5.7, "rarity": 1},
            "碳": {"itemValue": 1.0, "itemValueAp": 2.1, "rarity": 1},
            "固源岩": {"itemValue": 1.5, "itemValueAp": 4.8, "rarity": 1},
        }
        assert svc_tmp.item_sanity_value("未知焦糖结晶") == 0.0
        assert svc_tmp.item_sanity_value("高纯碳纤维板") == 0.0
        assert svc_tmp.item_sanity_value("糖") == 5.7
        svc_tmp.close()
        print("  ✓ 一图流估值兜底不再将未知材料错配为单字「糖/碳」")
    finally:
        shutil.rmtree(tmp_cal, ignore_errors=True)

    # 6. 前缀指令切词修复（/ark 刷取、/ark 刷材料、/ark 敌人卡、/ark 技能卡、/ark 模组卡）
    assert p._parse_command("刷取 固源岩") == ("drop", {"item": "固源岩"})
    assert p._parse_command("刷材料 异铁组") == ("drop", {"item": "异铁组"})
    assert p._parse_command("敌人卡 爱国者")[0] == "enemy" and "卡 " not in p._parse_command("敌人卡 爱国者")[1]["name"]
    assert p._parse_command("技能卡 逻各斯 2") == ("skill", {"op": "逻各斯", "selector": "2"})
    assert p._parse_command("模组卡 空弦 y") == ("module", {"op": "空弦", "selector": "y"})
    print("  ✓ 前缀指令动词切词（刷取/刷材料/敌人卡/技能卡/模组卡）无残留字")

    # 7. 多群并发会话隔离：其他群管理员插话不能让非白名单群的 @Tool 绕过黑白名单
    orig_mode = p.config.access.mode
    orig_wl = list(p.config.access.group_whitelist)
    orig_admins = list(p.config.permission.admin_users)
    try:
        p.config.access.mode = "whitelist"
        p.config.access.group_whitelist = ["726536549"]
        p.config.permission.admin_users = ["2363561268"]
        # 非白名单群 999999999 普通用户先发消息
        await call_hook(p, "今天天气不错", user_id="10001", group_id="999999999", session="sess-unauth")
        # 紧接着白名单群管理员发消息（覆盖了全局 _last_*）
        await call_hook(p, "晚上好", user_id="2363561268", group_id="726536549", session="sess-admin")
        # 此时大模型异步回调 sess-unauth 的工具调用：必须按 sess-unauth 拦截，绝不能借用管理员放行
        blk = p._tool_block("arknights_operator_values", {"stream_id": "sess-unauth"})
        assert blk is not None and "不可用" in blk["content"], f"并发会话串台导致越权放行：{blk}"
        allow_adm = p._tool_block("arknights_operator_values", {"stream_id": "sess-admin"})
        assert allow_adm is None, f"白名单会话被误拦：{allow_adm}"
        print("  ✓ 多会话并发 @Tool 权限校验严格按 stream_id 隔离")
    finally:
        p.config.access.mode = orig_mode
        p.config.access.group_whitelist = orig_wl
        p.config.permission.admin_users = orig_admins

    # 8. AUDIT.md 复核修复回归：变动数值 / 嵌套模板 / 人员档案 / 带空格小节 / 中文单位
    import io
    from arkmaster import wikitext as wt
    from arkmaster.model import parse_operator
    from arkmaster.calendar import Activity, parse_announce_banners, parse_timeline, _split_sections
    from arkmaster.drops import Penguin
    from arkmaster.yituliu import Yituliu
    from arkmaster import render as op_render
    from arkmaster import recruit_render, recruit_scan
    from arkmaster.recruit import RecruitOp
    from PIL import Image as _PILImage

    assert wt.strip_markup("造成相当于攻击力{{变动数值|5%|-}}的真实溅射伤害") == "造成相当于攻击力5%的真实溅射伤害"
    assert wt.strip_markup("可吸收{{变动数值|20001|+}}法术伤害") == "可吸收20001法术伤害"
    assert wt.strip_markup("{{变动数值lite|up|蓝|115%}}伤害") == "115%伤害"
    assert wt.strip_markup("保留<del>删掉</del><section begin=a/>正文") == "保留删掉正文"
    nested = wt.find_templates("{{outer|a={{inner|x=1}}}}{{inner|y=2}}", {"inner"})
    assert len(nested) == 2 and "x=1" in nested[0][1] and "y=2" in nested[1][1], nested
    assert wt.parse_int("3w") == 30000 and wt.parse_int("1.2万") == 12000
    assert "内容" in wt.section("== 模组 ==\n内容\n== 其他 ==", "模组", 2)
    op_prof = parse_operator("{{CharinfoV2|干员名=测试干员}}\n== 干员档案 ==\n{{人员档案|基础档案=基础|档案1文本=第一份档案}}", "测试干员")
    assert op_prof.profile.get("基础档案") == "基础" and op_prof.profile.get("档案1") == "第一份档案", op_prof.profile
    print("  ✓ 变动数值/嵌套模板/空格标题/中文单位/人员档案 解析回归通过")

    # 9. AUDIT.md 日历深度回归：无空格区间不误判 -2026 时区 / 公告六星括号说明 / 未来常驻 / 时间轴 / 末尾标题 / 同名不同号卡池
    assert _to_ts("2026-11-01 16:00-2026-11-15 03:59") == _to_ts("2026-11-01 16:00"), "日期区间误把 -2026 当成时区偏移"
    assert _split_sections("AAAA\n== 末尾 ==")[-1] == ("末尾", "")
    ann_text = (
        "== 【卫戍寻访】限时开启 ==\n"
        "活动时间：11月08日 16:00 - 11月22日 03:59\n"
        "★★★★★★（6★出率：2%）：Mon3tr / 烛煌 / 真言\n"
        "★★★★★（5★出率：8%）：拉普兰德 / 德克萨斯\n"
    )
    ann_bans = parse_announce_banners(ann_text, year_hint=_to_ts("2026-11-01 00:00"))
    assert len(ann_bans) == 1 and ann_bans[0].six == ["Mon3tr", "烛煌", "真言"] and ann_bans[0].page == "", ann_bans
    now_oct = _to_ts("2026-10-01 20:00")
    future_perm = Activity(name="卫戍协议", start=_to_ts("2026-11-08 16:00"), end=_to_ts("2027-11-07 03:59"))
    assert Calendar(Prts())._permanent_rows([future_perm], now_oct) == [], "未来常驻玩法不应出现在近期常驻更新"
    tl_phases = parse_timeline("{{活动时间轴\n|t1=2026-11-08 16:00;;序列Ⅰ更新\n}}", future_perm)
    assert len(tl_phases) == 1 and tl_phases[0].end is None, tl_phases
    print("  ✓ 日历无空格区间时区、公告六星括号正则、未来常驻与时间轴回归通过")

    # 10. 一图流严格 itemValueAp / 企鹅过期活动关过滤与单字禁子串 / render.to_png_bytes 缩放 / 公招卡防自循环识图
    assert Yituliu._ap_val({"itemValue": 1.0, "itemValueAp": 0.0}) == 0.0
    peng = Penguin()
    peng._items = [{"itemId": "1", "name": "异铁", "alias": {}}, {"itemId": "2", "name": "糖", "alias": {}}]
    peng._items_ts = time.time()
    assert peng.find_item("铁") is None and (peng.find_item("糖") or {}).get("name") == "糖"
    peng._stages = [
        {"stageId": "main_01-07", "code": "1-7", "stageType": "MAIN", "apCost": 6},
        {"stageId": "act_old_01", "code": "OLD-1", "stageType": "ACTIVITY", "apCost": 18,
         "existence": {"CN": {"exist": True, "openTime": 1000, "closeTime": 2000}}},
    ]
    peng._stages_ts = time.time()
    assert [s["stageId"] for s in peng.usable_stages()] == ["main_01-07"]
    scaled_png = op_render.to_png_bytes(_PILImage.new("RGB", (1080, 540), (20, 24, 30)), 400)
    with _PILImage.open(io.BytesIO(scaled_png)) as im_check:
        assert im_check.width == 400
    # 插件自己渲染的白底公招结果卡绝不能再被 has_recruit_ui 误认成游戏截图（先断言 numpy 可用且真实夹具识别通过，杜绝假通过）
    assert recruit_scan.np is not None, "缺少 numpy 依赖，公招识图回归不能假通过"
    fixture_checked = 0
    for fx in ("tools/fixtures/recruit_sample.png", "tools/fixtures/recruit_sample_gold.png"):
        fx_path = Path(ROOT) / fx
        assert fx_path.exists(), f"缺少公招截图回归夹具：{fx}"
        assert recruit_scan.has_recruit_ui(str(fx_path)) is True, f"真实截图未通过版式校验：{fx}"
        fixture_checked += 1
    assert fixture_checked == 2
    sample_combo = recruit_render.Combo(
        tags=("费用回复", "新手"),
        matches=[RecruitOp(name="夜刀", tags=["先锋", "新手"], rarity=2)],
    )
    rendered_card = recruit_render.render_recruit(["费用回复", "新手", "近卫", "狙击", "术师"], [sample_combo])
    assert recruit_scan.has_recruit_ui(rendered_card) is False, "插件自己画的公招卡被误判成了游戏截图"
    print("  ✓ 估值口径、过期活动关过滤、PNG 统一缩放与公招卡防自循环识图回归通过")

    # 11. v2.6.6 深化修复回归：共享 AssetStore 不被配置更新误关 / 并发 @Tool 发图隔离 / HTTP 池关后禁重建 / 纯内存零盘读 / _session_ctx 上限 / fmt_left
    from arkmaster.calendar import fmt_left as _fmt_left
    assert _fmt_left(30) == "剩不足 1 分钟" and _fmt_left(90) == "剩 1 分钟"

    # 11a. on_config_update 不能把全局共享 AssetStore 置为 _closed=True
    store_before = p.svc.store
    assert not store_before._closed
    await p.on_config_update("plugin", {}, p.config.plugin.config_version)
    assert not store_before._closed, "on_config_update 误关了全局共享 AssetStore"
    assert p.svc.store is store_before and not p.svc.store._closed

    # 11b. 并发双会话 @Tool 发图隔离 + 无上下文时绝不借用 _last_stream_id 发图
    orig_answer = p._answer
    orig_delay = p.config.delay.send_delay_seconds
    fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    p.config.delay.send_delay_seconds = 0.0
    p._served.clear()

    async def _fake_answer(kind, params):
        return f"摘要:{params.get('name', '')}", fake_png

    p._answer = _fake_answer  # type: ignore[assignment]
    try:
        p._last_stream_id = "sess-other"
        _reset_send(p)
        await asyncio.gather(
            p.tool_operator(name="逻各斯", stream_id="sess-A", group_id="1001", user_id="u1"),
            p.tool_operator(name="极境", stream_id="sess-B", group_id="1002", user_id="u2"),
        )
        sent_streams = [s for s, _ in p.ctx.send.images]
        assert set(sent_streams) == {"sess-A", "sess-B"} and len(sent_streams) == 2, sent_streams

        # 无上下文调用：必须降级纯文本，严禁借用 _last_stream_id 发错群
        _reset_send(p)
        res_no_ctx = await p.tool_operator(name="黑键")
        assert not p.ctx.send.images, f"无上下文 @Tool 误借 _last_stream_id 发图：{p.ctx.send.images}"
        assert "摘要:黑键" in res_no_ctx["content"] and "定位不到会话" in res_no_ctx["content"], res_no_ctx
    finally:
        p._answer = orig_answer  # type: ignore[assignment]
        p.config.delay.send_delay_seconds = orig_delay

    # 11c. close_http_pool 后禁止重建连接池，reopen_http_pool 后恢复
    if ark_net._httpx is not None:
        ark_net.reopen_http_pool()
        cli_a = ark_net._get_http_client()
        assert cli_a is not None
        ark_net.close_http_pool()
        assert ark_net._get_http_client() is None, "close_http_pool 后仍重建了无人回收的连接池"
        ark_net.reopen_http_pool()
        cli_b = ark_net._get_http_client()
        assert cli_b is not None and cli_b is not cli_a

    # 11d. find_enemy(allow_network=False, allow_disk=False) 严格纯内存零盘读
    tmp_mem = tempfile.mkdtemp(prefix="ark-memonly-")
    try:
        prts_disk = Prts(tmp_mem, ttl=3600)
        prts_disk._cache_write("prts:all_enemies:v1", ["源石虫", "爱国者"])
        prts_fresh = Prts(tmp_mem, ttl=3600)
        assert prts_fresh.find_enemy("爱国者", allow_network=False, allow_disk=False) is None
        assert prts_fresh.find_enemy("爱国者", allow_network=False, allow_disk=True) == "爱国者"
    finally:
        shutil.rmtree(tmp_mem, ignore_errors=True)

    # 11e. _session_ctx 在 >256 活跃会话时硬裁剪至 256 条
    orig_ctx_map = dict(p._session_ctx)
    try:
        now_t = time.time()
        p._session_ctx = {f"active-{i}": {"stream_id": f"active-{i}", "ts": now_t - (300 - i)} for i in range(280)}
        await call_hook(p, "今天天气不错", user_id="10001", session="active-new")
        assert len(p._session_ctx) <= 256 and "active-new" in p._session_ctx, len(p._session_ctx)
    finally:
        p._session_ctx = orig_ctx_map

    print("  ✓ 共享 Store 隔离、并发工具发图、连接池防重建、纯内存解析与会话上限回归通过")


async def main(argv) -> int:
    quick = "quick" in argv
    p = make_plugin()
    await p.on_load()

    cases = [test_config, test_tools_registered, test_usage_help, test_removed_features,
             test_prefix_and_group, test_access, test_schema_labels, test_keyword_reply,
             test_auto_sync, test_fuzzy_item, test_natural_language,
             test_single_char_and_followup_suppression, test_v266_audit_regressions,
             test_riic_removed, test_broadcast]
    if not quick:
        cases += [test_operator, test_no_double_send, test_drop, test_drop_rules,
                  test_recruit_scan, test_recruit_scan_gold, test_recruit_scan_gold5,
                  test_calendar]

    failed = 0
    skipped = 0
    for case in cases:
        t0 = time.time()
        print(f"[{case.__name__}]")
        try:
            await case(p)
        except Skipped as exc:
            skipped += 1
            print(f"  ⊘ 跳过：{exc}")
        except Exception:
            failed += 1
            print(f"  ✗ 失败（{time.time() - t0:.1f}s）")
            traceback.print_exc()
    await p.on_unload()
    summary = f"{failed} 个用例失败" if failed else "全部通过"
    if skipped:
        summary += f"，{skipped} 个跳过（缺可选夹具）"
    print(f"\n{summary}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
