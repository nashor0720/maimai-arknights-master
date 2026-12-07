<div align="center">

<img src="assets/icon.png" width="116" height="116" alt="憧憬成为明日方舟糕手" style="border-radius: 24px;" />

# 憧憬成为明日方舟糕手

**适用于 MaiBot 的《明日方舟》综合战术辅助插件**  
统一「罗德岛战术档案」视觉体系 · 高清信息卡渲染 · 本地公招识图 · 定制 WebUI 版本日历

[![Release](https://img.shields.io/github/v/release/nashor0720/maimai-arknights-master?style=flat-square&label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=3a7ad6)](https://github.com/nashor0720/maimai-arknights-master/releases/latest)
[![MaiBot](https://img.shields.io/badge/MaiBot-1.4.9%20~%201.4.99-6c5ce7?style=flat-square)](https://github.com/Mai-with-u/MaiBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-2ea44f?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/github/license/nashor0720/maimai-arknights-master?style=flat-square&label=%E5%BC%80%E6%BA%90%E5%8D%8F%E8%AE%AE)](LICENSE)

[**功能特性**](#功能特性) · [**安装部署**](#安装与部署) · [**指令与触发**](#指令与触发指南) · [**配置说明**](#配置面板说明) · [**常见问题**](#常见问题) · [**更新日志**](CHANGELOG.md) · [**下载发布包**](https://github.com/nashor0720/maimai-arknights-master/releases/latest) · [**问题反馈**](https://github.com/nashor0720/maimai-arknights-master/issues)

</div>

---

## 功能特性

- **干员档案卡**：支持国服代号、外文名与常见绰号（如「小羊」），自动适配 1★–6★ 立绘取景，一图呈现精英化满级白值、信赖与潜能、天赋、技能专精、透明底模组实物图（支持新干员官方图床直连）与养成材料。
- **技能 / 模组专卡**：支持单独查询指定技能（`1/2/3技能`、`s1/s2/s3` 或技能名）与模组（`1模/2模`、`X/Y/Δ/特限模` 或模组名），也可笼统查询干员全部技能或全部模组；无模组干员自动回复文字提示。
- **敌人属性与机制卡**：支持全名、分段简称与社区外号（如「爱国者」「奎隆」「蒸汽骑士」「大锁」「黑蛇」），展示多级别四维、移速/攻速/重量、11 项异常状态抗性、自动分段高亮的形态机制与敌方技能。
- **材料刷取效率图**：结合 **企鹅物流** 掉率统计与 **明日方舟一图流** 材料理智估值，本地计算关卡综合效率，自动纳入当期开放的活动关卡并过滤低样本噪声，内置材料名错字容错。
- **公开招募本地识图**：基于 `Pillow` + `numpy` 本地字形模板匹配，**无需外部 OCR 或 OpenCV**。发送公招界面截图即可自动识别标签并计算 1★ 小车（`3:50` 提示）与 2★–6★ 全部组合，精确同步 PRTS 公招池。
- **版本日历与提醒**：提供高清版本日历图片与 **PRTS 风格交互式 WebUI 页面** —— 展示活动/卡池官方高清原图（渐进式原画加载 + 点击视口居中原画弹窗）、全数量自适应 Bento 排版与卡池优先级排序、常驻玩法（集成战略/生息演算/卫戍协议）7 天更新自动分块、国服 04:00 换日「当日开放资源本」看板、后台非阻塞「强制刷新」与一键全量「同步数据」进度抽屉，并支持浅/深色主题与活动/卡池人设口吻提醒。
- **冷启动加速与群管增强**：内置 PRTS 批量页面拉取、多源并发预热与后台异步缓存落盘，冷启动响应大幅提速；支持严格防误触自然语言识别、群聊/私聊分离的黑白名单、管理员豁免、后台定时缓存同步、可调回复延迟与自定义关键词彩蛋回复。

---

## 安装与部署

### 方式一：麦麦插件市场安装（推荐）
在 MaiBot 管理后台的 **插件市场** 中搜索 **「憧憬成为明日方舟糕手」**（或 ID `github.arkmaster.arknights-master`）一键安装。

### 方式二：手动下载安装
1. 前往 [**Releases 页面**](https://github.com/nashor0720/maimai-arknights-master/releases/latest) 下载最新的 `arkmaster_arknights_master.zip`，解压至 `<MaiBot>/plugins/` 目录。
2. 确保 MaiBot 运行环境已安装核心依赖 `Pillow` 与 `numpy`（用于卡片渲染、公招本地识图与精二立绘智能对焦）：
   ```bash
   python -m pip install pillow numpy
   ```
   > 可选加速依赖：`httpx`（HTTP Keep-Alive 连接池）与 `scipy`（FFT 对焦进一步提速），缺失时会自动无缝回退标准库 `urllib` 与 `numpy.fft`。
3. **重启 MaiBot** 并在插件管理面板中启用插件。首次加载时会自动生成默认 `config.toml`（仓库内附带 [config.example.toml](config.example.toml) 供参考），在 WebUI 配置面板中修改参数后可热生效。

---

## 指令与触发指南

### 1. 前缀指令

默认指令前缀为 `/ark`（可在配置面板中增改）：

| 指令格式 | 示例 | 说明 |
| --- | --- | --- |
| `/ark <干员名/绰号>` | `/ark 逻各斯`、`/ark 小羊` | 查询完整干员数值档案卡 |
| `/ark 技能 <干员> [序号/技能名]` | `/ark 技能 逻各斯 2`、`/ark 技能 爆裂黎明` | 查询单个或全部技能详卡 |
| `/ark 模组 <干员> [1模/Y模/Δ模]` | `/ark 模组 逻各斯 y`、`/ark 模组 逻各斯` | 查询单个或全部模组详卡 |
| `/ark 敌人 <敌人名/简称>` | `/ark 敌人 爱国者`、`/ark 奎隆`、`/ark 蒸汽骑士` | 查询敌人属性与机制档案卡 |
| `/ark 刷 <材料名>` | `/ark 刷 固源岩`、`/ark 掉率 异铁组` | 查询材料最佳刷取关卡推荐图 |
| `/ark 日历 [刷新]` | `/ark 日历`、`/ark 日历 刷新` | 获取版本活动与卡池日历图（仅指令触发） |
| `/ark 播报 [测试]` | `/ark 播报`、`/ark 播报 测试` | 查看本群播报白名单状态，或立即试发一次提醒 |
| `/ark 状态` / `/ark 帮助` | `/ark 状态`、`/ark 帮助` | 查看当前会话群号与名单判定 / 查看指令速查表 |

### 2. 自然语言与截图自动触发

开启「自然语言自动识别」与「公开招募截图识别」后，遵循 **「宁可少发，绝不多发」** 原则，仅在意图明确时触发，日常闲聊保持静默：

- **干员大卡**：明确提及面板/数值/卡片词时触发 —— 例：`逻各斯面板`、`看看小羊的数值`
- **技能 / 模组专卡**：明确询问具体技能或模组时触发 —— 例：`爆裂黎明技能是什么`、`逻各斯2技能`、`逻各斯的技能是什么`、`逻各斯y模`
- **敌人与机制卡**：支持明确面板词及专用 **「机制」** 触发词 —— 例：`爱国者的机制是什么`、`奎隆机制`、`蒸汽骑士面板`、`泥岩的机制是什么`
- **材料刷取推荐**：包含刷取/掉落意图并命中材料名时触发 —— 例：`固源岩在哪刷最好`、`半自动溶剂怎么刷`（支持错字纠正）
- **公开招募识图**：在聊天中直接发送游戏内「公开招募」界面截图即可自动识别标签并回复组合图（普通图片与表情包自动忽略）

---

## 配置面板说明

所有配置项均可在 MaiBot 插件设置面板中可视化调整：

- **基础设置 (`[basic]`)**：指令前缀列表、自然语言自动识别开关、公招截图识别开关、自定义缓存路径与调试日志。
- **卡片渲染 (`[render]`)**：图片发送开关、卡片最大宽度（默认 `1080px`）、渲染超时与失败纯文本回退。
- **数据源与后台更新 (`[data]` / `[sync]`)**：PRTS / 企鹅物流 / 一图流缓存时长、估值取样量、最低掉率样本阈值、当期活动关卡开关与后台定时同步间隔。
- **版本日历与保留 (`[calendar]`)**：自定义活动更新节点「已开放 / 即将开启」保留天数（默认 `3 / 30` 天）、常驻玩法「近期更新」保留天数（默认 `7` 天后自动移回常驻）、往期已结束归档天数（默认 `14` 天），以及过季高清海报（默认 `30` 天）与常规未访问图片缓存（默认 `90` 天）的自动清理周期。
- **活动提醒播报 (`[broadcast]`)**：播报白名单群号、结束提醒起始时段、提前提醒小时数、活动开始提醒、寻访卡池提醒与机器人自身人设口吻文案生成。
- **管理员与黑白名单 (`[permission]` / `[access]`)**：管理员 QQ 列表、名单模式（`off` / `whitelist` / `blacklist`）、群聊与私聊独立黑白名单、全局用户黑名单与管理员豁免。
- **彩蛋与回复延迟 (`[keyword]` / `[delay]`)**：325 等自定义关键词固定回复、冷却时间、防自触发特征句及发送前等待延迟（默认 `1.5s`）。

---

## 开发与自检

> 以下命令仅适用于 GitHub 源码仓库根目录（发行的插件市场压缩包已精简 `tools/` 与 `tests/` 目录）。插件运行时需 **Python 3.10+**；`tools\validate_config.py` 依赖内置 `tomllib` 与 `maibot_sdk`，需在 MaiBot 虚拟环境（**Python 3.11+**）中执行。

```powershell
python tools\check_version.py            # 校验版本号、PLUGIN_ID、CHANGELOG 及 manifest 无 BOM
python tests\test_plugin.py quick        # 运行离线快速单元测试（加 --strict 严禁跳过）
python tests\test_plugin.py              # 运行完整联网与渲染回归测试
python tools\package.py                  # 构建发布目录与 zip 至 dist\（含产物净度校验）
python tools\package.py --install        # 打包并覆盖安装至本机 MaiBot（保留现有 config.toml）
```

---

## 常见问题

<details>
<summary><b>Q：群聊里发指令或自然语言没有反应？</b></summary>

发送 `/ark 状态` 查看当前群号是否处于白名单外或黑名单内，并检查插件面板中的「启用插件」「允许群聊使用」及指令前缀设置。
</details>

<details>
<summary><b>Q：首次查某位干员或刷材料耗时偏长？</b></summary>

首次冷缓存查询需从 PRTS 下载高清立绘/图标并拉取企鹅物流掉落矩阵，落盘缓存后再次查询即可秒出；建议保持 `[sync]` 后台自动更新开启。
</details>

<details>
<summary><b>Q：活动提醒播报没有使用机器人的人设语气？</b></summary>

确认「活动提醒播报 → 使用人设语气播报」已开启；从旧版本升级后请**重启一次 MaiBot**，让宿主加载 `_manifest.json` 中的人设生成能力权限，随后可发 `/ark 播报 测试` 验证。
</details>

<details>
<summary><b>Q：版本更新后想立刻同步最新活动/干员数据，或调整日历保留时间？</b></summary>

在 MaiBot WebUI 的 **「版本日历」** 页面顶部可直接点击 **「强制刷新」**（仅即时拉取 PRTS 最新活动与卡池，不阻塞超时）或 **「同步数据」**（后台全量同步干员、敌人、公招、掉率、估值、日历并自动清理过期海报与缓存，附带实时分步进度条）。各模块保留天数与缓存清理周期可在插件面板 **「版本日历与保留」** 中自由调整。
</details>

---

## 快捷链接与问题反馈

- **版本更新日志**：查阅各版本完整改动 → [**CHANGELOG.md**](CHANGELOG.md)
- **历史版本与安装包下载**：前往 → [**GitHub Releases**](https://github.com/nashor0720/maimai-arknights-master/releases)
- **Bug 反馈与功能建议**：遇到卡片渲染异常、词条漏判或有新点子，欢迎提交 → [**GitHub Issues**](https://github.com/nashor0720/maimai-arknights-master/issues/new)
- **参与贡献**：欢迎提交 [**Pull Requests**](https://github.com/nashor0720/maimai-arknights-master/pulls)

---

## 数据来源与版权声明

| 数据项 | 来源 |
| --- | --- |
| 干员/敌人资料、立绘图标、公招池、活动与卡池 | [PRTS Wiki](https://prts.wiki/)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)） |
| 关卡掉率统计 | [企鹅物流数据统计](https://penguin-stats.cn/) |
| 材料理智估值 | [明日方舟一图流](https://ark.yituliu.cn/) |

- **开源协议**：本插件源代码基于 [**MIT License**](LICENSE) 开源（仅涵盖插件源码；上述第三方 Wiki/统计数据遵循各自原始许可，如 PRTS Wiki 为 CC BY-NC-SA 4.0）。
- **日志与隐私说明**：默认不记录完整聊天内容，常规黑白名单拦截、关键词命中与群播报日志均对 QQ 号与群号做中间打码脱敏且不输出完整会话标识；仅在手动开启 `[basic].log_queries` 时输出详细查询调试日志。
- **非官方与版权声明**：本项目为社区维护的非官方非营利性同人辅助工具，与上海鹰角网络科技有限公司无任何隶属或合作关系。《明日方舟》游戏内相关名称、角色立绘、图标及设定文本等素材版权均归 **上海鹰角网络科技有限公司（Hypergryph）** 所有，严禁用于任何商业用途。
