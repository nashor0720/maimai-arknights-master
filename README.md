<div align="center">

<img src="assets/icon.png" width="128" height="128" alt="憧憬成为明日方舟糕手" />

# 憧憬成为明日方舟糕手

**面向 MaiBot 的《明日方舟》群聊助手插件**

查干员、查敌人、算公招、找刷图关卡、看版本日历——在群里发一句话，回你一张图。

[![Release](https://img.shields.io/github/v/release/nashor0720/maimai-arknights-master?style=flat-square&label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=3a7ad6)](https://github.com/nashor0720/maimai-arknights-master/releases/latest)
[![MaiBot](https://img.shields.io/badge/MaiBot-1.4.9%20~%201.5.0-6c5ce7?style=flat-square)](https://github.com/Mai-with-u/MaiBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-2ea44f?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/github/license/nashor0720/maimai-arknights-master?style=flat-square&label=%E5%BC%80%E6%BA%90%E5%8D%8F%E8%AE%AE)](LICENSE)

[效果预览](#preview) ·
[快速开始](#quickstart) ·
[功能一览](#features) ·
[指令速查](#commands) ·
[配置面板](#config) ·
[常见问题](#faq) ·
[更新日志](CHANGELOG.md) ·
[问题反馈](https://github.com/nashor0720/maimai-arknights-master/issues)

</div>

---

## ✨ 亮点

<table>
<tr>
<td width="50%" valign="top">

**🗂️ 一图看全的档案卡**<br/>
干员、技能、模组、敌人均以统一的「罗德岛战术档案」风格渲染为高清卡片，绰号、简称、社区外号都能识别。

</td>
<td width="50%" valign="top">

**📸 公招截图直接识别**<br/>
发一张公开招募截图即可识别标签并给出高星组合，纯本地字形匹配，不依赖任何外部 OCR 服务。

</td>
</tr>
<tr>
<td width="50%" valign="top">

**📊 有数据支撑的刷图建议**<br/>
结合企鹅物流掉率与一图流理智估值本地计算关卡效率，当期活动关也会一并纳入比较。

</td>
<td width="50%" valign="top">

**🗓️ 版本日历 + 主动提醒**<br/>
附带 PRTS 风格的 WebUI 日历页，活动开始、临近结束、卡池上新都可以按机器人人设口吻推送到群里。

</td>
</tr>
</table>

---

<a id="preview"></a>

## 🖼️ 效果预览

> 以下均为插件实际发送到群里的图片，实时数据以查询时为准。

### 干员档案卡

<p align="center">
  <img src="docs/preview/operator.png" width="720" alt="干员档案卡：铃兰" />
  <br/><sub><code>/ark 铃兰</code></sub>
</p>

### 技能与模组专卡

<table>
<tr>
<td width="50%" align="center" valign="top">
<img src="docs/preview/skill.png" alt="技能专卡：铃兰 狐火渺然" /><br/>
<sub><code>/ark 技能 铃兰 3</code></sub>
</td>
<td width="50%" align="center" valign="top">
<img src="docs/preview/module.png" alt="模组专卡：铃兰 怀中御守" /><br/>
<sub><code>/ark 模组 铃兰 x</code></sub>
</td>
</tr>
</table>

### 敌人机制卡 · 版本日历

<table>
<tr>
<td width="50%" align="center" valign="top">
<img src="docs/preview/enemy.png" alt="敌人机制卡：奎隆" /><br/>
<sub><code>/ark 敌人 奎隆</code></sub>
</td>
<td width="50%" align="center" valign="top">
<img src="docs/preview/calendar.png" alt="版本日历" /><br/>
<sub><code>/ark 日历</code></sub>
</td>
</tr>
</table>

### 公招识图 · 材料刷取推荐

<table>
<tr>
<td width="40%" align="center" valign="top">
<img src="docs/preview/recruit.jpg" alt="公开招募识图" /><br/>
<sub>发送公招截图自动识别</sub>
</td>
<td width="60%" align="center" valign="top">
<img src="docs/preview/drop.png" alt="材料刷取推荐：炽合金" /><br/>
<sub><code>/ark 刷 炽合金</code></sub>
</td>
</tr>
</table>

---

<a id="quickstart"></a>

## 🚀 快速开始

### 1. 安装插件

**插件市场（推荐）**：在 MaiBot 管理后台的「插件市场」中搜索 **憧憬成为明日方舟糕手**（ID：`github.arkmaster.arknights-master`），一键安装。

**手动安装**：从 [Releases](https://github.com/nashor0720/maimai-arknights-master/releases/latest) 下载 `arkmaster_arknights_master.zip`，解压到 `<MaiBot>/plugins/` 目录下。

### 2. 确认依赖

插件市场安装会自动处理依赖；手动安装时请确认 MaiBot 运行环境中已安装：

```bash
python -m pip install pillow numpy
```

| 依赖 | 是否必需 | 用途 |
| --- | :---: | --- |
| `Pillow` | ✅ | 卡片渲染、截图解码 |
| `numpy` | ✅ | 公招识图、立绘智能取景 |
| `httpx` | 可选 | HTTP 连接复用，缺失时回退 `urllib` |
| `scipy` | 可选 | 加速立绘对焦计算，缺失时回退 `numpy.fft` |
| `qrcode` | 可选 | 攻略卡片上的直达二维码，缺失时改为文字链接 |

### 3. 启用并试用

重启 MaiBot，在插件管理中启用本插件。首次加载会自动生成 `config.toml`（可参考 [config.example.toml](config.example.toml)），之后在 WebUI 面板中修改即可热生效。

在群里发送 `/ark 帮助`，能看到指令指南就说明一切就绪。

---

<a id="features"></a>

## 🧭 功能一览

### 档案与机制查询

| 功能 | 说明 |
| --- | --- |
| **干员档案卡** | 精英化满级属性、信赖与潜能加成、天赋、技能专精、模组与养成材料一图呈现；支持代号、外文名和常见绰号（如「小羊」），1★–6★ 立绘自动取景。 |
| **技能专卡** | 按序号（`2`、`s2`、`2技能`）或技能名查询单个技能，也可一次查看全部技能。 |
| **模组专卡** | 按序号（`1模`）、类型（`X` / `Y` / `Δ` / 特限）或模组名查询；没有模组的干员会直接文字提示。 |
| **敌人机制卡** | 多级别四维、移速 / 攻速 / 重量、11 项异常抗性，形态机制与敌方技能自动分段高亮；支持「大锁」「黑蛇」「爱国者」等外号。 |

### 刷图与公招

| 功能 | 说明 |
| --- | --- |
| **材料刷取推荐** | 基于[企鹅物流](https://penguin-stats.cn/)掉率与[一图流](https://ark.yituliu.cn/)估值计算综合效率，过滤低样本关卡，材料名写错几个字也能纠正。 |
| **公开招募识图** | 识别截图中的标签（含已勾选的高亮标签），列出 1★ 小车（`3:50`）与 2★–6★ 精选组合，招募池与 PRTS 保持同步。 |

### 版本日程与推送

| 功能 | 说明 |
| --- | --- |
| **版本日历图** | `/ark 日历` 返回当期活动、今日开放资源与寻访卡池一览卡片（有近期更新的常驻玩法会自动展示）。 |
| **WebUI 日历页** | 在 MaiBot 后台「方舟日历 → 版本日历」中浏览活动 / 卡池官方海报、常驻玩法更新、当日开放资源本，并可一键刷新或同步全量数据。支持浅色 / 深色主题。 |
| **活动提醒播报** | 新活动、后续新关卡追加（EX/S/MO 关等）、寻访卡池上线或临近结束时向指定群推送日历图与提醒文案；支持分项开关自定义，开启/新关卡播报默认延后至 **08:00**（`start_at_hour = 8`）后再首次发送以避免凌晨 4 点打扰；当全局开启攻略监测、配置了有效 UP 列表且目标群在攻略推送群内时自动联动提示追踪状态。 |
| **摆完挂机攻略监测** <sup>实验性</sup> | 默认关闭。开启后在活动或新阶段开放期间监测指定 B 站 UP 主，发现新攻略即推送视频卡片，命中后自动停止本轮监测。 |

### 群管与体验

- **防误触的自然语言识别**：只在意图明确时触发，日常闲聊不会被打扰。
- **黑白名单**：群聊、私聊分别配置，支持全局用户黑名单与管理员豁免。
- **回复延迟与关键词回复**：可设置发送前等待时间，避免「秒回」；支持自定义关键词固定回复。
- **后台自动更新**：定时同步 PRTS、企鹅物流与一图流数据，常用查询基本都能命中本地缓存。

---

<a id="commands"></a>

## 📖 指令速查

默认前缀为 `/ark`，可在「基础设置」中修改或追加。

| 指令 | 示例 | 作用 |
| --- | --- | --- |
| `/ark <干员>` | `/ark 逻各斯` · `/ark 小羊` | 干员完整档案卡 |
| `/ark 技能 <干员> [序号/技能名]` | `/ark 技能 黍 3` · `/ark 技能 逻各斯` | 单个或全部技能 |
| `/ark 模组 <干员> [类型]` | `/ark 模组 空弦 y` · `/ark 模组 逻各斯` | 单个或全部模组 |
| `/ark 敌人 <名称/简称>` | `/ark 敌人 奎隆` · `/ark 爱国者` | 敌人属性与机制 |
| `/ark 刷 <材料>` | `/ark 刷 固源岩` · `/ark 掉率 异铁组` | 材料刷取推荐 |
| `/ark 日历 [刷新]` | `/ark 日历` | 版本活动与卡池日历 |
| `/ark 播报 重绑` | `/ark 播报 重绑` | 会话冲突时，由管理员在订阅群内重新绑定当前机器人会话 |
| `/ark 播报 [测试]` | `/ark 播报 测试` | 查看本群提醒状态 / 立即试发 |
| `/ark 攻略 [状态/测试]` | `/ark 攻略` · `/ark 攻略 状态` | 最新摆完挂机攻略（实验性） |
| `/ark 状态` | — | 当前会话的群号与权限判定 |
| `/ark 帮助` | — | 显示指令指南 |

> [!NOTE]
> `日历 刷新`、`播报 测试`、`播报 重绑`、`攻略 测试` 仅限「管理员权限」中配置的管理员使用。

### 免前缀触发

开启「自然语言自动识别」与「公开招募截图识别」后，以下消息无需前缀即可触发：

| 场景 | 例句 |
| --- | --- |
| 干员面板 | `逻各斯面板`、`看看小羊的数值` |
| 技能 / 模组 | `逻各斯2技能数值`、`铃兰x模面板`、`令y模升级材料` |
| 敌人机制 | `奎隆机制`、`爱国者的机制是什么`、`蒸汽骑士面板` |
| 材料刷取 | `固源岩在哪刷最好`、`半自动溶剂怎么刷` |
| 公招识图 | 直接发送游戏内「公开招募」界面截图（普通图片和表情包会被忽略） |

---

<a id="config"></a>

## ⚙️ 配置面板

全部配置均可在 MaiBot 插件设置面板中可视化修改，保存后热生效。

| 面板分区 | 配置段 | 主要内容 |
| --- | --- | --- |
| 基础设置 | `[basic]` | 指令前缀、自然语言识别、公招截图识别、缓存目录、查询日志 |
| 卡片渲染 | `[render]` | 是否发图、卡片最大宽度（默认 1080px）、渲染超时、失败时文字回退 |
| 数据源设置 | `[data]` | 各数据源缓存时长、估值取样量、最低掉率样本数、是否计入活动关 |
| 版本日历与保留 | `[calendar]` | 活动节点 / 常驻更新 / 往期内容的保留天数，海报与图片缓存清理周期 |
| 后台自动更新 | `[sync]` | 定时同步开关、同步间隔、启动时补更 |
| 活动提醒播报 | `[broadcast]` | 接收群、提醒时段（默认结束前一天 `at_hour = 16`，开启/新关卡最早 `start_at_hour = 8` 避开凌晨 4 点）、活动/后续新关卡（`notify_phases = true`）/卡池（`include_banners = true`）/签到轻量（`include_login_events = true`）/复刻（`include_reruns = true`）分项开关、人设口吻与攻略追踪联动 |
| 摆完挂机攻略监测（实验性） | `[guide]` | UP 主列表、标题关键词与排除词、监测窗口、轮询间隔、推送群 |
| 管理员权限 | `[permission]` | 管理员 QQ 号 |
| 黑白名单控制 | `[access]` | 名单模式（`off` / `whitelist` / `blacklist`）、群聊与私聊名单、用户黑名单 |
| !?325?! | `[keyword]` | 关键词固定回复、冷却时间、防自触发片段 |
| 回复延迟 | `[delay]` | 发送前等待秒数（默认 1.5s） |

> [!TIP]
> 不知道群号？在目标群里发送 `/ark 状态` 即可查看，再填入播报或名单配置中。

---

<a id="faq"></a>

## ❓ 常见问题

<details>
<summary><b>发指令或自然语言都没有反应</b></summary>
<br/>

先在该群发送 `/ark 状态`，确认群号没有被名单拦截；再检查面板中的「启用插件」「允许群聊使用 / 允许私聊使用」以及指令前缀设置。

</details>

<details>
<summary><b>第一次查询某个干员或材料比较慢</b></summary>
<br/>

首次查询需要从 PRTS 下载立绘、图标并拉取掉率数据，写入缓存后再查就很快了。建议保持「后台自动更新」开启。

</details>

<details>
<summary><b>活动提醒没有使用机器人的人设语气</b></summary>
<br/>

确认「活动提醒播报 → 使用人设语气播报」已开启。从旧版本升级后需要**重启一次 MaiBot**，让宿主重新加载插件权限，之后可用 `/ark 播报 测试` 验证。

</details>

<details>
<summary><b>游戏更新后想马上看到新活动 / 新干员</b></summary>
<br/>

打开 WebUI「版本日历」页面：**强制刷新** 只即时拉取最新活动与卡池；**同步数据** 会在后台全量同步干员、敌人、公招、掉率、估值与日历，并显示分步进度。

</details>

<details>
<summary><b>新活动开了，但材料掉率查询里还没看到新活动关或掉率没更新</b></summary>
<br/>

材料刷取推荐的关卡、活动名与掉率数据直接同步自[企鹅物流数据统计](https://penguin-stats.cn/)。如果新活动刚开服时查询结果里还没看到新活动关或数据滞后，通常是因为企鹅物流本身尚未更新收录或有效样本量未达到阈值（默认 `min_samples = 30`）；待企鹅物流更新并积累足够样本后，等待后台定时同步或在 WebUI 点击「同步数据」即可更新。

</details>

<details>
<summary><b>攻略监测开启了但一直没推送</b></summary>
<br/>

该功能只在活动或新阶段开放后的监测窗口内工作（默认 2 小时），非活动期不会发起请求。可用 `/ark 攻略 状态` 查看当前窗口与各 UP 主的监测进度。

> 如需在活动开启播报中自动带出「已开启攻略追踪 / 攻略已推送」联动提示，需同时满足：① 开启 `[guide].enabled`；② 填写有效的 `up_list`；③ 目标群属于攻略推送群（`[guide].group_ids` 留空时默认复用 `[broadcast].group_ids`）。

</details>

---

## 🛠️ 开发与自检

> 以下命令仅适用于源码仓库，插件市场发布包不包含 `tools/` 与 `tests/`。运行插件需要 Python 3.10+；`tools/validate_config.py` 需在 MaiBot 虚拟环境（Python 3.11+）中执行。

```powershell
python tools\check_version.py         # 校验版本号一致性与 manifest 编码
python tests\test_plugin.py quick     # 离线快速测试（追加 --strict 禁止跳过）
python tests\test_plugin.py           # 完整回归测试（含联网与渲染）
python tools\package.py               # 打包到 dist\
python tools\package.py --install     # 打包并安装到本机 MaiBot（保留现有 config.toml）
```

<details>
<summary><b>目录结构</b></summary>
<br/>

```text
arknights-master/
├── plugin.py            # 插件入口：指令解析、权限、播报与 WebUI 接口
├── arkmaster/           # 核心模块
│   ├── prts.py          #   PRTS Wiki 数据获取
│   ├── drops.py         #   企鹅物流掉率
│   ├── yituliu.py       #   一图流材料估值
│   ├── recruit*.py      #   公招计算与截图识别
│   ├── calendar*.py     #   版本日历数据与渲染
│   ├── bilibili.py      #   B 站攻略监测
│   └── *_render.py      #   各类卡片渲染
├── webui/calendar.html  # WebUI 版本日历页
├── assets/              # 插件图标等静态资源
├── docs/preview/        # README 效果预览图（不进入发布包）
├── tools/               # 打包与校验脚本
└── tests/               # 回归测试
```

</details>

---

## 🤝 反馈与参与

- 🐛 **报告问题**：卡片显示异常、识别漏判或误触发，欢迎提交 [Issue](https://github.com/nashor0720/maimai-arknights-master/issues/new)，附上触发语句和截图会更好定位。
- 💡 **功能建议**：同样通过 [Issues](https://github.com/nashor0720/maimai-arknights-master/issues) 提出。
- 🔧 **贡献代码**：欢迎提交 [Pull Request](https://github.com/nashor0720/maimai-arknights-master/pulls)。
- 📜 **版本记录**：各版本改动见 [CHANGELOG.md](CHANGELOG.md)，历史安装包见 [Releases](https://github.com/nashor0720/maimai-arknights-master/releases)。

---

## 📚 数据来源与声明

| 数据 | 来源 |
| --- | --- |
| 干员 / 敌人资料、立绘图标、公招池、活动与卡池 | [PRTS Wiki](https://prts.wiki/)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)） |
| 关卡掉率统计 | [企鹅物流数据统计](https://penguin-stats.cn/) |
| 材料理智估值 | [明日方舟一图流](https://ark.yituliu.cn/) |
| 攻略视频信息 | [哔哩哔哩](https://www.bilibili.com/) |

感谢以上社区项目长期维护的数据。

- **开源协议**：插件源代码采用 [MIT License](LICENSE)；第三方数据遵循其各自的原始许可。
- **隐私**：默认不记录聊天内容，日志中的 QQ 号与群号均做打码处理；仅在手动开启「记录查询日志」时输出详细调试信息。
- **版权**：本项目为非官方、非营利的社区工具，与上海鹰角网络科技有限公司无隶属或合作关系。《明日方舟》相关名称、角色立绘、图标及设定文本版权归 **上海鹰角网络科技有限公司（Hypergryph）** 所有。

<div align="center">
<br/>
<sub>如果这个插件对你有帮助，欢迎点一个 ⭐ Star</sub>
</div>
