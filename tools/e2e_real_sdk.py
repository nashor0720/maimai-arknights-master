"""用 MaiBot 真实 SDK 做端到端验证：配置注入 -> on_load -> 消息钩子 -> 发图。

覆盖三种触发路径（这一版新增群聊与名单相关）：
  1. `/ark 干员名`   前缀指令（用户在群里实际用的就是这种）
  2. 群聊无前缀      话题明确时自动作答
  3. 名单拦截       黑名单群 / 白名单外用户 / 关掉群聊

用法（必须用 MaiBot 自己的 venv 解释器）：

    <MaiBot venv>/python.exe tools/e2e_real_sdk.py <插件目录> [查询词]
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

from PIL import Image

PLUGIN_DIR = Path(sys.argv[1]).resolve()
QUERY = sys.argv[2] if len(sys.argv) > 2 else "逻各斯"

sys.path.insert(0, str(PLUGIN_DIR))

import plugin as plugin_mod  # noqa: E402
from maibot_sdk.context import PluginContext  # noqa: E402

CALLS: list[tuple[str, dict[str, Any]]] = []


async def fake_rpc(method: str, plugin_id: str, payload: dict[str, Any]) -> bool:
    """宿主 RPC 签名：rpc_call(method, plugin_id, payload)。"""
    CALLS.append((method, payload))
    return True


def _unwrap(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if "capability" in payload:
        return str(payload["capability"]), dict(payload.get("args") or {})
    return "?", payload


def drain() -> list[tuple[str, dict[str, Any]]]:
    out = list(CALLS)
    CALLS.clear()
    return out


def describe(calls: list[tuple[str, dict[str, Any]]]) -> str:
    parts = []
    for _method, payload in calls:
        cap, args = _unwrap(payload)
        blob = args.get("image_base64")
        if blob:
            raw = base64.b64decode(blob)
            parts.append(
                f"{cap}: 图片 {len(raw)/1024:.0f}KB stream={args.get('stream_id')}"
                f" PNG={raw[:4] == b'\x89PNG'}"
            )
        elif args.get("text"):
            parts.append(f"{cap}: 文本 {str(args['text'])[:110]!r}")
    return "; ".join(parts) or "（无输出）"


def has_image(calls: list[tuple[str, dict[str, Any]]]) -> bool:
    for _m, payload in calls:
        cap, args = _unwrap(payload)
        if "image" in cap and args.get("image_base64"):
            return True
    return False


def has_text(calls: list[tuple[str, dict[str, Any]]]) -> bool:
    for _m, payload in calls:
        cap, args = _unwrap(payload)
        if "text" in cap and args.get("text"):
            return True
    return False


def texts(calls: list[tuple[str, dict[str, Any]]]) -> str:
    out = []
    for _m, payload in calls:
        cap, args = _unwrap(payload)
        if "text" in cap and args.get("text"):
            out.append(str(args["text"]))
    return "\n".join(out)


LAST: dict[str, Any] = {}


def real_session(platform: str = "qq", *, group_id: str = "", user_id: str = "") -> str:
    """复刻宿主 ``SessionUtils.calculate_session_id``（MD5）。"""
    raw = f"{platform}_{group_id}" if group_id else f"{platform}_{user_id}_private"
    return hashlib.md5(raw.encode()).hexdigest()


async def send(
    p,
    text: str,
    session: str,
    user: str = "10001",
    group_id: str = "",
) -> list[tuple[str, dict[str, Any]]]:
    info: dict[str, Any] = {"user_info": {"user_id": user}}
    if group_id:
        info["group_info"] = {"group_id": group_id, "group_name": "测试群"}
    LAST["result"] = await p.handle_command(
        message={
            "session_id": session,
            "is_notify": False,
            "processed_plain_text": text,
            "platform": "qq",
            "message_info": info,
        }
    )
    await asyncio.sleep(0.3)
    return drain()


async def main() -> int:
    data = tomllib.load((PLUGIN_DIR / "config.toml").open("rb"))
    p = plugin_mod.create_plugin()

    p.set_plugin_config(data)
    print("config injected:", type(p.config).__name__ if p._plugin_config_instance else "FAILED")
    # 磁盘上的 config.toml 可能是用户自己的设置（比如已开白名单），
    # 这里统一复位成「不限制」再逐项验证，否则用例会被用户的名单配置干扰。
    p.config.access.mode = "off"
    p.config.access.group_whitelist = []
    p.config.access.group_blacklist = []
    p.config.access.private_whitelist = []
    p.config.access.private_blacklist = []
    p.config.access.user_blacklist = []
    p.config.access.allow_private = True
    p.config.access.allow_group = True
    # 用户可能自己在设置里关掉了「自然语言自动回答」，用例要验证这条链路，统一打开
    p.config.basic.group_auto_reply = True
    p.config.permission.admin_users = []
    # 自动更新会立刻开始抓全量数据，和下面的用例抢网络，先关掉；第 17 项单独验证
    p.config.sync.enabled = False

    ctx = PluginContext(plugin_mod.PLUGIN_ID, rpc_call=fake_rpc)
    p._set_context(ctx)
    await p.on_load()
    print("on_load ok, cache dir:", p._cache_dir())

    gid = "828684887"
    group = real_session(group_id=gid)          # 真实形态：MD5
    priv = real_session(user_id="2363561268")
    fails: list[str] = []

    # 0) 会话上下文：真实 session_id 是 MD5，群聊只能靠 group_info 认出来
    ctx_cases = (
        ({"session_id": group, "platform": "qq",
          "message_info": {"user_info": {"user_id": "10001"},
                           "group_info": {"group_id": gid, "group_name": "测试群"}}}, True, gid),
        ({"session_id": priv, "platform": "qq",
          "message_info": {"user_info": {"user_id": "2363561268"}}}, False, "2363561268"),
    )
    for sample_msg, want_group, want_id in ctx_cases:
        plat, is_group, chat_id = p._chat_context(sample_msg)
        print(f"  session={sample_msg['session_id'][:8]}… -> group={is_group} platform={plat} id={chat_id}")
        if is_group != want_group or chat_id != want_id:
            fails.append(f"会话上下文解析错：{sample_msg['session_id'][:8]}… -> {is_group}/{chat_id}")

    # 1) 前缀指令（群聊里 /ark）
    calls = await send(p, f"/ark {QUERY}", group, group_id=gid)
    print("1. /ark 前缀  ->", describe(calls))
    if not has_image(calls):
        fails.append("/ark 前缀没有发图")
    if (LAST.get("result") or {}).get("action") != "abort":
        fails.append("/ark 前缀没有 abort 后续链路（会重复发图并被评价）")

    # 2) 前缀指令（私聊 #ark）
    calls = await send(p, f"#ark {QUERY}", priv)
    print("2. #ark 私聊  ->", describe(calls))
    if not has_image(calls):
        fails.append("#ark 私聊没有发图")

    # 3) 群聊无前缀 + 明确话题
    calls = await send(p, "固源岩在哪关刷最好", group, group_id=gid)
    print("3. 群聊自动   ->", describe(calls))
    if not (has_text(calls) or has_image(calls)):
        fails.append("群聊自动回答没触发")

    # 4) 群聊无关闲聊（应保持安静，且不 abort 别人的消息）
    calls = await send(p, "今天天气不错", group, group_id=gid)
    print("4. 无关闲聊   ->", describe(calls))
    if calls:
        fails.append("无关闲聊被误触发")
    if LAST.get("result") is not None:
        fails.append("无关闲聊被 abort（会吞掉宿主自己的回复）")

    # 5) 群聊黑名单
    p.config.access.mode = "blacklist"
    p.config.access.group_blacklist = [gid]
    calls = await send(p, f"/ark {QUERY}", group, group_id=gid)
    print("5. 群聊黑名单 ->", describe(calls))
    if calls:
        fails.append("黑名单群仍被响应")

    # 6) 群聊白名单命中：发送者不在任何私聊名单里也必须放行
    p.config.access.mode = "whitelist"
    p.config.access.group_blacklist = []
    p.config.access.group_whitelist = [gid]
    p.config.access.private_whitelist = []
    calls = await send(p, f"/ark {QUERY}", group, user="20002", group_id=gid)
    print("6. 群白名单命中 ->", describe(calls))
    if not has_image(calls):
        fails.append("群聊白名单命中却被拦（群号没对上 / 仍按用户白名单判定）")

    # 6b) 群聊白名单未命中 → 静默
    calls = await send(p, f"/ark {QUERY}", real_session(group_id="999999"),
                       user="20002", group_id="999999")
    print("6b. 群白名单未命中 ->", describe(calls))
    if calls:
        fails.append("白名单外的群仍被响应")

    # 6c) 私聊白名单：命中放行、未命中静默
    p.config.access.private_whitelist = ["30003"]
    calls = await send(p, f"#ark {QUERY}", real_session(user_id="30003"), user="30003")
    print("6c. 私聊白名单命中 ->", describe(calls))
    if not has_image(calls):
        fails.append("私聊白名单命中却没响应")
    calls = await send(p, f"#ark {QUERY}", real_session(user_id="40004"), user="40004")
    print("6d. 私聊白名单未命中 ->", describe(calls))
    if calls:
        fails.append("私聊白名单外仍被响应")

    # 7) 管理员豁免
    p.config.access.group_whitelist = []
    p.config.access.private_whitelist = []
    p.config.permission.admin_users = ["10001"]
    calls = await send(p, f"/ark {QUERY}", group, group_id=gid)
    print("7. 管理员豁免 ->", describe(calls))
    if not has_image(calls):
        fails.append("管理员没有豁免")

    # 8) 工具入口也受名单约束
    p.config.permission.admin_users = []
    p.config.access.user_blacklist = ["10001"]
    res = await p.tool_drop(item="固源岩")
    print("8. 工具拦截   ->", res.get("content", "")[:80])
    if "无权" not in res.get("content", ""):
        fails.append("@Tool 入口没走名单")

    # 还原并测状态
    p.config.access.mode = "off"
    p.config.access.user_blacklist = []
    calls = await send(p, "#ark 状态", group, group_id=gid)
    print("9. 状态自查   ->", describe(calls))
    status_text = " ".join(
        str(args.get("text", "")) for _m, payload in calls for _cap, args in [_unwrap(payload)]
    )
    if "群聊" not in status_text or gid not in status_text:
        fails.append("状态自查没认出群聊/群号")

    # 10) 帮助命令
    calls = await send(p, "#ark 帮助", group, group_id=gid)
    body = " ".join(str(args.get("text", "")) for _m, payload in calls for cap, args in [_unwrap(payload)])
    print("10. 帮助命令  ->", describe(calls))
    if "可用指令" not in body:
        fails.append("帮助命令没有列出可用指令")
    if (LAST.get("result") or {}).get("action") != "abort":
        fails.append("帮助命令没有 abort")

    # 11) 前缀已发图后，同一会话的工具调用不再重复发图
    before = drain()
    await p.tool_operator(QUERY, stream_id=group)
    await asyncio.sleep(0.5)
    dup = drain()
    print("11. 同会话工具 ->", describe(dup))
    if has_image(dup):
        fails.append("同会话 tool_operator 重复发了图")
    # before 应包含上一步前缀指令发的图：没有它，「不重复发图」这个断言就没有意义
    if not has_image(before):
        fails.append("前缀指令没有先发图，步骤 11 的去重前提不成立")

    # 12) 新会话的工具调用应当正常发图
    res = await p.tool_operator(QUERY, stream_id="qq_group_100000002")
    await asyncio.sleep(0.5)
    fresh = drain()
    print("12. 新会话工具 ->", describe(fresh))
    if not has_image(fresh):
        fails.append("新会话 tool_operator 没有发图")
    if len(res.get("content", "")) < 100:
        fails.append("tool_operator 文本过短")

    # 13) 公招截图识图：发图 → 自动识别标签 → 回组合可能性图
    sample = None
    _tools_dir = Path(__file__).resolve().parent
    for cand in (
        _tools_dir / "fixtures" / "recruit_sample.png",
        _tools_dir / "fixtures" / "recruit_sample_gold.png",
        _tools_dir / "_recruit_sample.png",
        Path("tools/_recruit_sample.png").resolve(),
        PLUGIN_DIR / "tools" / "_recruit_sample.png",
    ):
        if cand.exists():
            sample = cand
            break
    if sample is not None:
        blob = base64.b64encode(sample.read_bytes()).decode()
        LAST["result"] = await p.handle_command(
            message={
                "session_id": group,
                "is_notify": False,
                "processed_plain_text": "",
                "message_info": {"user_info": {"user_id": "10001"}},
                "raw_message": [{"type": "image", "binary_data_base64": blob}],
            }
        )
        await asyncio.sleep(0.5)
        scan = drain()
        print("13. 公招截图   ->", describe(scan))
        if not has_image(scan):
            fails.append("公招截图没有识别出标签/没发组合图")
        if (LAST.get("result") or {}).get("action") != "abort":
            fails.append("公招截图没有 abort 后续链路")
    else:
        # 公招识图是四大功能之一，夹具缺失必须算失败，不能静默跳过让整条链路从未被验证
        print("13. 公招截图   -> 失败（找不到样例图 tools/fixtures/recruit_sample.png）")
        fails.append("公招截图夹具缺失，端到端识图链路未验证")

    # 14) 自然语言（无前缀）= 与带前缀一致：发图后 abort，不进大模型
    private = real_session(user_id="10001")
    natural = await send(p, "帮我看看逻各斯的数值", private)
    print("14. 自然语言   ->", describe(natural))
    if not has_image(natural):
        fails.append("自然语言没发图")
    if (LAST.get("result") or {}).get("action") != "abort":
        fails.append("自然语言没有 abort 后续链路")

    # 15) 找不到干员时给中文提示，绝不外泄 MediaWiki 英文报错
    miss = await send(p, "#ark 这个干员好强", private)
    print("15. 未命中     ->", describe(miss))
    miss_text = texts(miss)
    if "没找到" not in miss_text:
        fails.append("未命中干员没有中文提示")
    if "doesn't exist" in miss_text or "PRTS 页面解析失败" in miss_text:
        fails.append("未命中干员时外泄了英文报错")
    if (LAST.get("result") or {}).get("action") != "abort":
        fails.append("未命中提示没有 abort 后续链路")

    # 16) 非查询句不能触发任何输出
    noise = await send(p, "这个干员好强", private)
    print("16. 非查询句   ->", describe(noise))
    if has_image(noise) or has_text(noise):
        fails.append("非查询句被误触发")
    if LAST.get("result") is not None:
        fails.append("非查询句不该 abort")

    # 16b) 只提到干员名（没有查询意图）不能发图，也不能 abort
    for i, mention in enumerate(("塔露拉", "我抽到塔露拉了", "塔露拉好帅啊"), start=1):
        got = await send(p, mention, private)
        print(f"16b.{i} 只提名  ->", describe(got))
        if has_image(got) or has_text(got):
            fails.append(f"{mention!r} 被误触发成查数值")
        if LAST.get("result") is not None:
            fails.append(f"{mention!r} 不该 abort 消息链")

    # 16c) 自然语言查不到干员：静默（不回「没找到」）
    unknown = await send(p, "帮我看看这个面板", private)
    print("16c. 自然语言未命中 ->", describe(unknown))
    if has_image(unknown) or has_text(unknown):
        fails.append("自然语言未命中时回复了内容（应静默）")
    if LAST.get("result") is not None:
        fails.append("自然语言未命中不该 abort 消息链")

    # 16d) 刷材料：发「综合效率推荐」图，不再只是一段掉率文本
    ratio = await send(p, "#ark 刷 固源岩", private)
    print("16d. 刷材料图 ->", describe(ratio))
    if not has_image(ratio):
        fails.append("刷材料没有出「综合效率推荐」图")
    else:
        blob = next(
            args["image_base64"]
            for _m, payload in ratio
            for cap, args in [_unwrap(payload)]
            if "image" in cap and args.get("image_base64")
        )
        raw = base64.b64decode(blob)
        if raw[:4] != b"\x89PNG" or len(raw) < 20000:
            fails.append(f"刷材料图不是有效 PNG 或太小（{len(raw)}B）")
    ratio_text = texts(ratio)
    if ratio_text and "效率" not in ratio_text:
        fails.append("刷材料摘要没提到效率")
    if (LAST.get("result") or {}).get("action") != "abort":
        fails.append("刷材料没有 abort 后续链路")

    # 18) 版本日历：指令触发才发图（自然语言不认）
    cal = await send(p, "#ark 日历", group, user="2363561268")
    print("18. 版本日历   ->", describe(cal))
    if not has_image(cal):
        fails.append("版本日历没有发图")
    else:
        blob = next(
            args["image_base64"]
            for _m, payload in cal
            for cap, args in [_unwrap(payload)]
            if "image" in cap and args.get("image_base64")
        )
        raw = base64.b64decode(blob)
        if raw[:4] != b"\x89PNG" or len(raw) < 20000:
            fails.append(f"日历图不是有效 PNG 或太小（{len(raw)}B）")
    if (LAST.get("result") or {}).get("action") != "abort":
        fails.append("版本日历没有 abort 后续链路")

    natural_cal = await send(p, "现在开什么活动", private)
    print("18b. 日历自然语言 ->", describe(natural_cal))
    if has_image(natural_cal):
        fails.append("版本日历被自然语言触发了（应只能指令触发）")

    # 18c) WebUI 静态 API + webui.json 声明
    api = await p.api_calendar()
    print("18c. WebUI API ->", sorted(api.keys()), "| 进行中", api["stats"]["current"])
    if set(api) != {"updated", "activities", "banners", "stats", "phases"}:
        fails.append(f"WebUI API 字段不对：{sorted(api)}")
    decl_path = PLUGIN_DIR / "webui.json"
    if not decl_path.exists():
        fails.append("插件目录缺少 webui.json（控制台页面不会出现）")
    else:
        decl = json.loads(decl_path.read_text(encoding="utf-8"))
        if decl.get("schema_version") != 2:
            fails.append("webui.json 的 schema_version 不是 2")
        if decl.get("pages", [{}])[0].get("queries", {}).get("cal", {}).get("api") != "arknights_calendar":
            fails.append("webui.json 没有绑定 arknights_calendar")

    # 19) 活动提醒：判定正确、能发到白名单群、不重复、任务随生命周期起停
    tmp = tempfile.mkdtemp(prefix="arke2e-bcast-")
    orig_cache = p.config.basic.cache_dir
    orig_ids = list(p.config.broadcast.group_ids)
    orig_enabled = p.config.broadcast.enabled
    p.config.basic.cache_dir = os.path.join(tmp, "cache")
    p.config.broadcast.enabled = True
    p.config.broadcast.group_ids = ["828684887"]
    p._announced = {}
    end_ts = time.time() + 6 * 3600
    row = {"type": "activity", "name": "测试活动", "left": "剩 6.0 小时",
           "end": "11-08 22:00", "end_ts": end_ts,
           "key": f"activity:测试活动:{int(end_ts)}"}

    class _Cal:
        calendar = None

        def __init__(self):
            _Cal.calendar = self

        def ending_soon(self, now=None, hours: float = 24.0):
            return [row]

        def calendar_card(self, max_width: int = 0, refresh: bool = False):
            tiny = Image.new("RGB", (60, 40), (30, 30, 36))
            buf = io.BytesIO()
            tiny.save(buf, format="PNG")
            return buf.getvalue(), "摘要"

        def calendar_summary(self, snapshot=None):
            return "摘要"

        def calendar_snapshot(self, refresh: bool = False):
            return {"updated": "", "activities": {}, "banners": {}, "stats": {}}

    p._service = _Cal()  # type: ignore[assignment]
    fired = await p._broadcast_once(now=end_ts - 6 * 3600)
    print("19. 活动提醒   ->", "已播报" if fired else "没播报",
          "| 群 =", p._guess_stream("qq", "828684887")[:8] + "…")
    if not fired:
        fails.append("到点的活动没有播报")
    again = await p._broadcast_once(now=end_ts - 5 * 3600)
    if again:
        fails.append("同一活动重复播报了")
    p.config.broadcast.enabled = orig_enabled
    p.config.broadcast.group_ids = orig_ids
    p.config.basic.cache_dir = orig_cache
    p._service = None
    p._announced = {}
    shutil.rmtree(tmp, ignore_errors=True)

    # 20) 自动更新：任务随 on_load 起、状态文件可读写、on_unload 后停
    stamp_path = p._sync_state_path()
    p._write_last_sync(1000.0)
    got = p._read_last_sync()
    print("20. 自动更新   -> state =", stamp_path.name, "| 写入 1000 ->", got, "|", p._fmt_ago(got))
    if p._sync_task is None:
        fails.append("自动更新任务没有随 on_load 启动")
    if abs(got - 1000.0) > 0.001:
        fails.append("sync_state.json 读写不一致")
    if "小时" not in p._fmt_ago(time.time() - 7200):
        fails.append("_fmt_ago 没有输出小时数")

    await p.on_unload()
    if p._sync_task is not None:
        fails.append("自动更新任务没有随 on_unload 停止")
    if fails:
        print("\nRESULT: FAIL")
        for item in fails:
            print("  ✗", item)
        return 1
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
