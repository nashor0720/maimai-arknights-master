# 更新日志 (Changelog)

本项目遵循语义化版本规范，记录「憧憬成为明日方舟糕手」各版本的主要变更。

---

## [2.6.14] - 2026-12-15

### ✨ 活动后续新关卡播报、凌晨延后与攻略实时联动
- **后续新关卡追加播报与分项自定义开关**：`arkmaster/calendar.py` 新增 `Calendar.starting_phases()` 独立发现 EX / S / MO 关卡及赛季新序列开放节点（与 `guide_windows()` 1:1 对齐，自动过滤商店、寻访、修订/调整/实装等非关卡公告节点并与首日活动开服时间去重）；`[broadcast]` 新增 4 项开关：`notify_phases`（后续新关卡）、`include_login_events`（签到/登录/轻量福利）、`include_reruns`（复刻活动）与 `start_at_hour`（默认 `8` 点，0~23）。
- **凌晨静默延后与跨夜补发**：开启与新关卡播报在每日 `00:00 ~ start_at_hour:00` 期间保持静默（避免凌晨 4 点开服打扰），到 `08:00` 后自动推送；跨夜掉线时按扣除静默时段后的有效经过时长（≤12 小时）补发，确保昨晚开服提醒次日早间不丢失。
- **攻略追踪实时联动与播报文案润色**：当全局开启 `[guide].enabled`、配置有效 UP 列表且目标群在攻略推送群内时，活动开启播报自动按群 × 开启项 × UP 实时推送态带出联动提示（区分「正在蹲更新 / 已发部分攻略 / 攻略已抢先发到群里」）；重构人设播报提示词显式纠偏宿主 `DocumentReplyGenerator` 帖子腔，剥离 `SideStory` 等 Wiki 前缀并修复 `23:55–23:59` 跨日进位，无图降级时不再误提日历图。

### 🧩 MaiBot 1.4.11 深度适配与核心问题修复
- **MaiBot 1.4.11 统一数据目录与运行时契约适配**：默认缓存目录优先落至宿主 `ctx.paths.data_dir`（首次加载自动无损迁移旧 `data/` 下 4 个轻量状态 JSON，自定义 `basic.cache_dir` 的状态文件隔离存放在 `<cache_dir>/_state/` 并兼容只读回退旧 `.parent`）；声明 `config_reload_subscriptions = ("bot",)`、适配 `int` 类型 `bot.qq_account` 与新版 `personality.get_current()` 字段；同步 `_LEGACY_NUM_BOUNDS` 范围、放宽 `handle_command` 超时至 `95000ms`、防护全新会话首条消息钩子死锁，并在 90 秒窗口内恢复 `@Tool` 最新真实发言人的管理员豁免。
- **自然语言掉率收紧防误触**：免前缀材料名表仅收录企鹅物流 `MATERIAL` 与 `CHIP`（彻底剔除公招标签、狗粮、家具、活动道具）；移除裸「在哪 / 去哪 / 怎么得 / 怎么拿」意图词并显式排除「在哪买 / 在哪看 / 在哪抽」语境；自然语言查无掉率时静默放行绝不抢答吞消息；同步支持 `/ark 刷新日历` / `/ark 刷新活动`。
- **公招池降级保护与紧裁切/高分屏识图恢复**：`prts.recruit_pool_names()` 失败或不完整时补齐过期磁盘缓存降级，`Recruit.pool()` 在远端异常或空集合时优先保留内存中已有健康池（冷启动 3★ 兜底收紧为 PRTS 精确 16 人白名单，排除 `卡缇` 与 `预备干员`）；公招识图 `inset_x`/`inset_y` 按膨胀半径夹紧并放宽单段宽度上限，恢复局部裁切及 2x/3x 高分屏 5/5 稳定识别（含 `高级资深干员`），同时收紧深色非公招图误判校验与像素/长边/并发超时护栏。
- **模组匹配、攻略监测与 WebUI 状态机修复**：修复 `ArkService.match_module_index` 中 `EXE-Y`/`MYC-X` 等跨类型子串误匹配；修复 `always_monitor` 模式联动崩溃、按 UP 归属精准统计及同活动同刻双阶段（如 EX + MO）重复空刷问题；WebUI 进度抽屉改为按 `finished_at` 决定终态优先级，彻底解决新「强制刷新失败」被旧「同步完成」遮蔽，合成后台定时同步改显示不确定进度条并消除 `0s` 误报，HD 海报队列瞬时 429/繁忙错误新增 8 次封顶与指数退避。

### 🛡️ 网络、解析、性能与渲染加固
- **网络与 Wikitext 加固**：`arkmaster/net.py` 对 3xx 缺 `Location` 统一抛出 `HttpError`、为 `deflate` 补齐 `decomp.eof` 截断校验并关闭 `urllib.error.HTTPError` 句柄；`arkmaster/wikitext.py` 将 `strip_comments` / `clean_links` 重写为 O(n) 线性扫描并兼容 CRLF 章节头。
- **服务预算、增量索引与渲染防护**：`cached_skill_module_index()` 改为按 `(mtime_ns, size)` 逐文件增量缓存并剔除跨干员冲突的通用技能名；`Penguin` 与 `Yituliu` 新增 20 秒短期失败负缓存并透传 `deadline` 防止掉率查询级联超时；B 站攻略文案清洗外站 `[CQ:` / `&#91;` / 控制符；大数格式化统一防 `OverflowError`；长活动名掉率胶囊与分 P 徽章防越界截断；技能/模组卡临时图像纳入 `try/finally` 释放；Linux 字体回退避开拉丁版 `NotoSans-Regular` 并实测 CJK 字形。

### 📝 文档、工程工具与离线测试套件
- **测试套件真离线化与全量回归**：`tests/test_plugin.py` `quick` 模式自动清洗 Windows 代理 `NO_PROXY=[::1]` 并切断全部背景同步/预热/资产预取外网链路，新增 `test_v2614_broadcast_phase_and_guide_linkage` 与 `test_v2614_audit_remediation` 回归套件及 WebUI 沙盒校验（27/27 全绿 0 跳过）。
- **文档与发版工具完善**：更新 `README.md` 与 `config.example.toml` 补充播报新开关、8 点延后与攻略联动条件说明；`tools/check_version.py` 对未跟踪本地 `config.toml` 版本差异改为温和提示，`tools/package.py` 补充 `CHANGELOG.md` 版本一致性校验。

---

## [2.6.13] - 2026-12-13

### 🧩 MaiBot 1.4.10 公招识图适配与代理容错
- **修复 MaiBot 1.4.10 公招截图无法识别**：MaiBot 1.4.10 在 `chat.receive.after_process` 阶段传参 `include_binary_data=False`，导致消息中的图片原始二进制数据被剥离。`plugin.py` 新增 `chat.receive.before_process` 阻塞钩子 `arknights_recruit_image_handler`，在图片二进制仍可用时自动执行公招识图，并通过有界消息去重（30s TTL / 256 条）保留 `after_process` 对旧版宿主与离线测试的兼容，避免常规图片重复扫描。
- **修复系统代理 `NO_PROXY=[::1]` 下 `httpx` 初始化崩溃**：`arkmaster/net.py` 为 `httpx.Client(trust_env=True)` 构造增加异常兜底，在 Windows 系统代理包含 `httpx` 不兼容的 `NO_PROXY` 条目时记录一条清晰告警并自动降级为标准库 `urllib`，避免每次网络请求均因 `InvalidURL` 反复重试失败；重载时 `reopen_http_pool()` 自动重置状态。

### 🛡️ 安全纵深与权限防线加固
- **阻断 `@Tool` 路径 LLM 参数伪造管理员越权**：`plugin.py` 为 `_access_block()` 引入 `allow_admin_bypass` 开关；在 MaiBot 1.4.10 `@Tool` 无宿主 `message` 对象的调用路径下，强制关闭管理员白名单豁免，且优先采用本地受信任会话表 `_session_ctx` / `_known_sessions` 还原 `group_id`，防止被注入的 `user_id`/`group_id` 绕过群黑白名单。
- **公招识图解前静默限频**：`plugin.py` 新增只读 `_has_recruit_quota()` 预检，在 `base64.b64decode` 与图像解析前先行拒绝超限用户的图片，降低高频刷图时的 CPU/内存开销。
- **CQ 码注入与素材文件名纵深防护**：`plugin.py` 的 `_validate_persona_output()` 拦截 `[cq:`、`[cq,` 与 `&#91;` 等畸形/伪装 CQ 码；`arkmaster/assets.py` 在 `AssetStore._normalize_filename()` 入口统一拦截空名、超长（>200 字符）、路径分隔符、上级目录 `..` 与控制字符。

### 🚀 并发背压、全链路预算与成品卡缓存
- **纯内存有界成品卡 LRU 缓存**：`arkmaster/service.py` 为干员卡、敌人卡、技能卡与模组卡新增纯内存有界 LRU 缓存（最多 24 张、总上限 20 MiB、900s TTL，零磁盘写入不触发宿主 `watchfiles` 热重载），按对象内容 SHA-1 指纹与 `max_width` 精确寻址，并在 `sync()` 与 `close()` 时自动清空，高频热点查卡无需重复 PIL 渲染。
- **交互线程池背压与统一超时预算**：`plugin.py` 为交互线程池新增在途请求上限（16 并发）与 `_PoolBusyError` 优雅降级；`_answer()` 为干员 / 敌人 / 技能 / 模组 / 材料掉率查询统一采用单次剩余时间预算 `_rem_budget()`，彻底消除「拉数据 + 渲染」双段串联导致的超时翻倍。

### 📝 回归测试与仓库卫生
- **消除时间窗口脆弱用例与真实渲染离线冒烟**：`tests/test_plugin.py` 修复两处依赖当前时刻偏移而在北京时间 10:00–16:00 窗口失败的播报回归用例，新增测试临时子插件自动卸载收尾与 `test_v2613_audit_and_recruit_before_process` 专项回归（覆盖真实 PIL 离线渲染冒烟、`before_process` 公招识图与去重、以及全部安全/代理/并发/缓存修复点）。
- **清理仓库忽略项**：`.gitignore` 补充忽略 `*.log`、`.coverage`、`htmlcov/`。

---

## [2.6.12] - 2026-12-11

### 🎨 阿米娅升变态干员卡材料区优化
- **升变解锁条件替代空白精英化区**：`arkmaster/model.py` 自动识别带 `{{异格干员/升变}}` 且无独立精英化材料的阿米娅升变形态（近卫 / 医疗，并自动兼容未来新升变形态），动态解析 PRTS `{{干员获得方式|覆盖=...}}` 中的解锁关卡。
- **底部双栏紧凑排布**：`arkmaster/render.py` 为阿米娅升变态保留左侧 340px 栏位展示极简「升变解锁条件」（`前置：术师阿米娅达到精英阶段 2` + `关卡：通关主线关卡 JT8-2 / 14-22`），右侧双技能专精恢复匀称排布，彻底消除大面积留白；术师本体 `阿米娅` 原有精一/精二材料排布不受影响；纯文本降级摘要同步补齐解锁条件。

### 🛡️ 技能卡 / 模组卡自然语言触发收紧
- **全面对齐干员卡强意图标准**：`plugin.py` 收紧 `_parse_skill_natural()` 与 `_parse_module_natural()`，免前缀自然语言路径必须同时命中「已知干员名 + 技能/模组定位 + 明确数值/查卡强意图词」（如 `铃兰x模数值`、`逻各斯2技能面板`、`令y模升级材料`）。
- **彻底杜绝日常词误弹卡片**：移除宽泛查询词及免前缀下的裸技能名/模组名触发与无意图短句/疑问句触发，修复群内闲聊发送「孩子们」（铃兰模组名）、「火山」「令y模」「我给令开了y模」等直接误弹模组卡/技能卡的问题；`/ark` 前缀指令（如 `/ark 令 y模`、`/ark 技能 爆裂黎明`、`/ark 模组 孩子们`）保持完整兼容。

### 📝 文档与回归测试
- **README 视觉与结构重构**：重新设计 `README.md` 布局并补充效果预览图，干员 / 技能 / 模组预览图统一更新为铃兰，同步更新免前缀触发示例与帮助文案。
- **专项回归覆盖**：`tests/test_plugin.py` 新增 `test_amiya_class_change_and_trigger_tighten` 离线回归测试，覆盖阿米娅近卫/医疗/术师解析与渲染，以及技能/模组自然语言正反用例与 `/ark` 前缀兼容。

---

## [2.6.11] - 2026-12-09

### ✨ 活动期 B 站「摆完挂机」攻略监测（实验性，默认关闭）
- **精准活动窗口监测与单 UP 独立早停**：新增 `[guide]` 配置段（面板显示为 **「摆完挂机攻略监测（实验性）」**，默认关闭）。开启并填写目标 B 站 UP 主 UID/主页链接后，在新活动或二阶段关卡（EX/S/MO 等）开启时间到达时立即触发首检（兼容提前 90 分钟抢跑投稿），并在开服后 2 小时内按轮询间隔持续监测；任意 UP 主发布符合关键词的摆完挂机攻略并完成推送后立即停止该 UP 在本窗口内的后续监测，非活动期零 B 站请求。
- **罗德岛战术视频卡片与快捷指令**：新增 `arkmaster/bilibili.py` 与 `arkmaster/guide_render.py`，推送含高清封面、UP 主头像、播放/点赞/收藏数据、分 P 关卡速览与直达二维码（缺 `qrcode` 依赖时自动降级链接提示）的战术卡片；新增 `/ark 攻略`（手动查最新攻略）、`/ark 攻略 状态`（查看监测与早停进度）与管理员专用 `/ark 攻略 测试`（不污染去重状态）。
- **严谨去重与防误判**：支持排除词过滤（默认排除终末地、录播及其他游戏）、重叠活动窗口归属追踪（不误早停相邻窗口）、单轮推送上限积压续推、全天候模式 30 天单调基线防复推、风控/HTTP 412 指数退避与目标群全退避零请求跳过。

### 🛡️ 全量安全与权限防线加固
- **严格会话权限边界（Fail-Closed）**：`_tool_block()` 严禁从 `_session_ctx` 借用 `user_id`，杜绝非白名单群内管理员发言后被同群普通成员借权绕过；裸 `user_id` 缺上下文及未知 MD5 均按 `unknown_scope` 保守拦截；`/ark 攻略 测试`、`/ark 播报 测试`、`/ark 日历 刷新` 统一强制管理员 Fail-Closed 校验与冷却，非管理员 `/ark 攻略` 增加会话冷却。
- **间接提示词注入与信息泄漏防护**：活动播报 `_persona_reminder()` 对 PRTS 外部名称/时间清洗脱敏并用 `<untrusted_data>` 隔离，校验模型输出长度与中英文提示词泄漏特征；`_skill_names` 仅收录规范官方技能名防止跨群内存污染；限制 `/ark` 命令体最大长度 120 字；被拦截自然语言静默返回 `None` 不阻断宿主聊天；入口即拦截自身消息；查询日志剥离 `_ctx` 并对群号/QQ/会话号打码，报错文案全面脱敏。
- **ReDoS、OOM 与多线程安全修复**：重写 `recruit.py` / `calendar.py` / `wikitext.py` 高复杂度正则消除指数/三次方回溯风险；`guide_render` / `calendar_render` / `enemy_render` 改为原图坐标空间先裁后缩并转 RGBA 防止极端纵横比图 OOM；`FontLibrary` 改用 `threading.local()` 消除 FreeType 跨线程共享崩溃；`AssetStore` 异步落盘改用 `img.copy()` 消除并发 `save`/`close` 竞态，`prune_disk()` 拒绝符号链接与非规范文件名并新增 `reopen_stores()` 防止关闭后复活；`recruit_scan` 强化解前体积校验、像素/单边上限、连通域预算与 4 秒内部 deadline。

### 🧩 数据准确性、渲染与生命周期修复
- **算法与数据源纠错**：修复 `Penguin.best_stages()` 排序基准改为按期望理智 `expected_ap` 升序；`Recruit.pool()` 在 `all_chars()` 为空时拒绝缓存残缺公招池；`normalize_tag()` 改为长标签优先并拦截歧义子串；`Prts._mem` 加上 256 项有界 LRU 上限，`all_enemies()` 校验 MediaWiki 错误响应且分页中断不落盘，`wikitext_resolved()` 拦截含 `|` 标题；`Yituliu` 过滤 `NaN`/`Inf` 估值；修复 `wikitext` 编号参数 `2=`、`section(level=1)` 与 `parse_int("5weeks")` 边界。
- **渲染细节与边界防护**：钳制 `drop_render` 稀有度范围 `[0, 6]` 与全链路负 `limit`/`max_events`，清洗药丸/标签内换行符，校验 `e2_focus_v2.json` 有限值并按 `max(W, H)` 缩放对焦图，修复 `calendar_render` 超限首块条目溢出与 `O(N^2)` 纵坐标累计。
- **事件循环与生命周期**：`on_unload()` 首行原子置位 `_unloading` 并并发收敛后台任务；`on_config_update()` 加 `asyncio.Lock` 串行化；`ArkService` 所有懒属性关闭后拒绝访问；关键词回复冷却在延迟前原子预占位防并发连发；JSON 状态写盘全面下放后台线程池避免阻塞主事件循环；修复 `render.send_image=False` 播报路径与非 24 倍数 `hours_before` 静音时段偏差。

### 🎨 WebUI 状态机与无障碍修复
- **根除 >24 张海报无限 LRU RPC 循环**：`webui/calendar.html` 引入本视图已升清记录 `hdUpgradedInView`、DOM 清晰度检测与单视图上限，超过 24 张海报时升清完成后自动终止，不再与 24 项 LRU 缓存冲突引发请求风暴。
- **消除刷新/同步轮询竞态与前后端契约对齐**：引入动作与轮询世代号（`pollSeq` / `refreshActionSeq` / `syncActionSeq`），防止在途旧 `sync_status` 响应误把刚启动的同步判为完成；后端将 `warn` 视为降级且不设 60s 冷却，前端 `renderSyncChips` 透出 `r.detail || r.error`。
- **安全与键盘无障碍**：独立窗口模式严格校验 `message` 来源，所有动态映射改用 `Object.create(null)` 并拦截 `__proto__`/`constructor`/`prototype`；所有卡片补齐 `role="button" tabindex="0"`、`:focus-visible` 与 `Enter`/`Space` 监听；首屏预算略过缩略图时弹窗仍预留容器供原画回填；响应 `res.disabled` 立即停止重试，过滤 `NaN` 进度并在 `beforeunload` 断开 `MutationObserver` 与清理定时器。

### 📝 打包、配置治理与测试体系
- **安全打包与无损迁移**：`tools/package.py` 打包前拒绝符号链接与仓库外路径、校验 `webui.json` 无 BOM 与多处版本号一致、写入空 `data/` 目录项并扩充脏文件黑名单；停止盲改已安装 `config.toml` 的 `config_version`，完整交由 MaiBot 宿主执行配置段合并迁移；`tools/validate_config.py` 严格拒绝 `_manifest.json` / `webui.json` 的 UTF-8 BOM。
- **配置与测试可信度升级**：补齐 `_LEGACY_NUM_BOUNDS` 全部 11 项遗漏字段与浮点取整；`tests/test_plugin.py` 解除 `stub_sdk` 抢占使真 SDK 下 `quick --strict` 实现 23/23 零跳过全绿，隔离 `quick` 模式离线运行并新增全量安全审计与强化 WebUI 沙盒回归测试；`stub_sdk` 补齐 `Field` 数值边界校验。

---

## [2.6.10] - 2026-12-07

### 🧩 公招已勾选标签识图修复与防护
- **支持识别已勾选高亮标签**：`recruit_scan.py` 新增亮蓝底白字（普通已勾选）与亮黄底黑字（资深/高资已勾选）双路文字抠取扫描，彻底修复公招截图中已点选标签漏识别的问题；实测含已勾选 5 标签截图 5/5 准确命中。
- **识图资源与入口防护**：新增 ACL 静默前置拦截、单条消息最多扫描 12 段 / 接收 3 张 / 单张 ≤8 MB、解码前按 base64 魔数预筛并移出事件循环执行、每人每分钟 6 张静默限频，以及 40 MP 像素解前拦截、非原地 EXIF 自动扶正、单次最多保留 5 个高置信度标签与缺字体 `ScanUnavailable` 统一封装。

### 🛡️ 全链路安全与稳定性深度加固
- **网络防 SSRF 与流式防炸弹**：`net.py` 启用 `https`-only 与域名后缀白名单（仅放行 `prts.wiki`、`penguin-stats.cn`、`yituliu.cn` 及其子域，兼容系统代理），关闭自动重定向并改为逐跳校验（最多 5 跳）；响应体改为分块流式读取（每块检查 `deadline`）与增量解压（16 MiB 传输 / 32 MiB 解压上限），防 gzip 炸弹与大响应 OOM；新增 Windows 冲突重试的 `atomic_replace()`。
- **自然语言防卡顿与防误触**：`_parse_natural()` 增加 300 字上限（10 KB 群聊长文 <50 ms 跳过）、`_fuzzy_item_name()` 限 64 字并加有界缓存；移除裸 `endswith("是什么")` 技能误触兜底，减少日常对话误查 PRTS。
- **渲染峰值内存优化与无字体降级**：`render.py` 精二立绘与对焦改为「先按原图坐标裁剪视窗再转 RGBA 并缩放」，消除 32 MP 大图整图放大的 OOM 尖峰；5 类卡片统一加入 12000 px 画布高度护栏与二分截断 `ellipsize()`；`FontLibrary` 缓存改为有界 `OrderedDict(128)` 并新增启动中文字体自检，敌人 / 技能 / 模组 / 公招 4 类卡片补齐渲染失败纯文本摘要降级；`AssetStore` 引入 32 MP 解码限幅与并发解码信号量（上限 3）。
- **PRTS Cargo 分页与多源数据可靠性**：`prts.py` 为 `all_chars()` 与 `item_index()` 引入 500 条分页拉取，根治 PRTS Cargo 服务端 `limit=500` 静默截断；拆分含 `|` 标题避免破坏批量查询；`model.py` 修复 `Operator.rarity` 默认值并拒绝把普通词条误解析为干员；`drops.py` 按服务器隔离内存缓存并校验合法服务器名；`yituliu.py` 升级材料估值匹配（前缀优先 + 同长多歧义拒判）并联动清理旧取样量缓存；`wikitext.py` 单趟栈扫描模板并设 16 层递归上限；`recruit.py` 修复 `ROOKIE` 常量名与跨表稀有度污染。
- **宿主并发隔离、配置热更新与日志脱敏**：`plugin.py` 拆分交互 / 后台 / WebUI 读三套独立线程池；`on_config_update()` 延迟退役旧 `ArkService` 避免打断在途请求，`ArkService.close()` 禁止复活 `store` 并唤醒等待中的掉率计算，`_sync_unlocked()` 设 300s 总预算与非阻塞池关闭；配置数值增加 Pydantic 边界与旧配置自动归一化（含 `NaN` 兜底）；`_tool_block()` / `_chat_context()` 加固群/私聊与畸形报文边界，`@Tool` 发图成功附加 `stop_after_execution=True`；常规拦截、关键词与播报日志对 QQ/群号中间打码且省略完整 `session_id`。

### 🎨 WebUI 安全性、无闪烁轮询与无障碍升级
- **图片白名单与原型污染防护**：`webui/calendar.html` 新增 `safeImgUrl()`（仅放行 `data:image/(webp|png|jpeg|gif);base64,` 与 `blob:`）、`normStatus()` 状态白名单、`ev.source === window.parent` 来源校验，所有查表统一改用 `hasOwn()` 防原型链键污染；后端 `calendar_webui_enrich()` 强化 UTF-8 实际字节 ≤485 KiB 裁剪，`api_calendar()` 接入严格布尔解析与 20s 冷却。
- **60s 静默轮询防闪烁与退避分级**：引入渲染指纹 `computeRenderKey()`，数据未变化时跳过 `#content.innerHTML` 重建，彻底消除整页闪烁与焦点丢失；页面隐藏时暂停高清海报队列并在恢复可见时续跑；宿主 busy/429/超时瞬时错误退避重试而不消耗单图重试配额。
- **键盘导航与视觉无障碍**：补全分页栏方向键（`ArrowLeft`/`ArrowRight`/`Home`/`End`）、roving `tabindex`、`aria-controls` / `role="tabpanel"`，以及弹窗 `.wrap` `inert` 隔离与 `Tab`/`Shift+Tab` 焦点陷阱；提升 `--text-faint` 对比度至 WCAG AA ≥4.5:1，新增 `@media (prefers-reduced-motion: reduce)` 减动效适配。

### 📝 工具链、文档与测试加固
- **工具脚本升级**：`tools/validate_config.py` 动态读取 manifest 版本并在缺 `config.toml` 时自动回退校验 `config.example.toml`；`tools/check_version.py` 扩展校验 `CHANGELOG.md`、`PLUGIN_ID` 与配置段完整性；`tools/package.py` 增加 zip 产物净度强校验（严禁夹带 `config.toml` / `__pycache__` / `AUDIT*.md`），全新安装默认不拷贝仓库本地 `config.toml`。
- **测试与文档**：`tests/test_plugin.py` 新增 `--strict` 参数、用例间状态隔离、两轮审计离线回归与扩展 Node.js WebUI 沙盒用例；`README.md` 补充 Python 版本要求、日志隐私与非官方版权声明；`.gitignore` 忽略 `/AUDIT*.md`。

---

## [2.6.9] - 2026-12-07

### 🚀 冷启动响应全面提速
- **材料刷取与全量同步并发化（冷启动 ~18s → ~10s）**：
  - `drop_card` 冷启动将企鹅物流 3 个接口、一图流 2 个接口与材料图标改为 6 路并发拉取；
  - `ArkService.sync()` 改为按数据源多通道并发推进，并为 `Yituliu`、`Prts.all_chars()` 与 `Prts.all_enemies()` 补齐 single-flight，避免启动预热与用户首查重复请求。
- **PRTS 批量拉取与版本日历去串行瀑布（冷启动 ~3.5s → ~1.1s）**：
  - 新增 `Prts.wikitexts()` 与 `Prts.revisions_batch()`，基于 `action=query&prop=revisions` 单次请求批量拉取最多 25–40 页原始 wikitext 与修订时间，绕开服务端 `action=parse` 开销；
  - `Calendar.snapshot()` 将卡池与基础页提前至与活动查询并发起跑（冷启动请求数由 22 次降至 6 次），`calendar_card()` 新增短时成品 PNG 缓存，多群重复查询毫秒级返回。
- **干员 / 技能 / 模组 / 敌人卡冷启动加速**：
  - 新增 `Prts.wikitext_resolved()` 单 RTT 直查与外号重定向跟随（外号冷查 `0.41s → 0.17s`，开机未预热完不卡等全表索引）；
  - `Prts.enemy()` 改为惰性候选并去掉 `find_enemy` 命中后的多余 `resolve()`；敌人头像改为原图优先，避免缩略图超宽返回 HTTP 400 额外耗时 ~350ms；
  - 干员立绘优先拉取 `900px`、缓存预裁透明边版本并改为原始字节后台异步落盘，立绘与半身像到位即并发计算精二对焦；技能专卡与模组专卡改用按需预取（`prefetch_skill` / `prefetch_module`），启动 `_warmup()` 并发预加载 `numpy`、`scipy.fft` 与常用字体。

### 🧩 修复新干员模组图标缺失
- **优先使用 PRTS 官方图床 ID**：`AssetStore` 与 `render.py` 优先使用 PRTS 模组模板提供的官方图床 ID（`torappu.prts.wiki/assets/uniequip_img/{icon}.png`），彻底修复莫菲丝、望、复奏等新干员模组图标连撞 3 次 404 不显示的问题；老干员空 ID 自动回落原中文文件名。

### 🛡️ 稳定性加固与文档优化
- **v2.6.8 复审加固收口**：
  - `on_unload()` 升级为两阶段真中断时序（15s 优雅排空，仅超时后先关闭 Service / AssetStore / HTTP 连接池打断阻塞 I/O，再补等 2s 收尾）；
  - `calendar._split_sections(level=2)` 升级为两端严格边界断言 `(?!=)` / `(?<!=)`，完整兼容 PRTS 含 `style="..."` 等带 `=` 的二级标题；
  - `Calendar` 单飞超时改为单线程原子接管，`activities` / `banners` 隔离刷新参数与活动集指纹并共享回填 `_page_cache`，冷缓存下常驻查询返回空 200 不再覆盖落盘；
  - WebUI 精确对接 MaiBot 宿主桥接事件（`maibot:context` + `window.maibot.ready` 跟随宿主浅/深色切换，移除系统深色强制覆盖；`MutationObserver` 跟踪 `--maibot-viewport-*` 让原画弹窗实时居中；避免 `loadCalendar` 完成触发二次重复重载）；
  - `AssetStore` 内存命中磁盘续命移出 `_lock` 执行并设记录表上限，同步在 `close()` 清理；清理死代码 `_jpeg_data_url` / `calendar_highlights()`；修复 `calendar_render.py` 中 `recent_ended_days=0` 的边界判断。
- **文档与测试**：优化 GitHub README「功能特性」排版（消除左栏文字竖排挤压），补齐模组图床优先级、按需预取、PRTS 批量拉取与复审回归用例。

---

## [2.6.8] - 2026-12-06

### 修复与加固
- **WebUI 日历降级保护与同步状态机修复**：
  - 后端超时或快照异常返回显式 `degraded: true`，前端保留已有有效快照不再洗白整页，`api_calendar_refresh` 在降级载荷下返回 `ok: false`，连续静默刷新失败时在页脚展示提示；
  - `api_sync` 与 `api_calendar_refresh` 启动任务前同步置位 `running=true`，根治点击「同步数据」瞬间误弹「0s 已完成」的问题，并为同步进度回调补齐世代号（`_webui_sync_gen`）防超时迟到回调倒灌；
  - WebUI 磁盘缓存探测移入线程池避免阻塞事件循环，全链路共享单一 8s 总预算；`callHost` 新增 12s 超时恢复与 `pendingReload` 补拉队列，高清图缓存 `hdCardCache` / `hdModalCache` 升级为有界 LRU（24 张 / 8 张）并按当前标签页按需加载；
  - 移除声明式时代遗留的 WebUI 死字段 `highlights`，减少响应体积与编码开销。
- **日历并发架构、单飞防惊群与资源隔离**：
  - `Calendar` 将网络 I/O 移出 `self._lock`，升级为锁外按 key 单飞合并；`ArkService._stages_cached` 等待上限收敛至 8s（超时且有旧缓存立即直返旧缓存），`sync()` 与 `close()` 清缓存时递增 `_stage_gen` 防止旧计算回写；
  - `calendar_media_batch` 改为严格 **fail-closed** 零网络磁盘白名单校验；WebUI 海报预热隔离至独立有界线程池（`_webui_pool`，4 线程、单批 ≤ 12 张）并取消超时未开始任务；`AssetStore` 新增线程安全 `submit()` 消除关池提交竞态。
- **卸载时序、数据解析与回归加固**：
  - 调整 `on_unload()` 排空等待顺序；新增 `calendar._top_sections()` 修复带 `=== 子标题 ===` 的公告页卡池整条丢失与分段节点截断；
  - 修复 `PRTS:Gameinfo/国服/基础` 资源收集限时全开解析、`Prts.api` 错误/空 `ask` 响应防投毒落盘、卡池归并按基名与尾号严格校验防止同期同六星不同期池互吞，以及全路径会话隔离、播报图文投递对称性与 `/ark逻各斯` 无空格前缀兼容；
  - `net.fetch` 支持单调时钟总 `deadline` 不跨重试放大，`Prts.prune_cache` / `Calendar.prune_cache` 补齐容量 LRU 兜底与配置联动，`render.py` 精二对焦未命中新增 1 小时内存负缓存并闭合有潜能面板高度吸收，`theme.py` 损坏字体自动跳过回退，`calendar_render.py` 计数与文案跟随 `[calendar]` 保留配置；补齐离线与 Node.js WebUI 自动化回归用例。

---

## [2.6.7] - 2026-12-03

### 新增与优化
- **PRTS 风格宽屏 WebUI 与官方高清原图海报**：
  - 全面重构 WebUI 版本日历界面（罗德岛终端视觉体系，完整适配浅色与深色模式），直接拉取并展示 PRTS 官方活动横幅与寻访卡池宣传图，搭配 6★/5★ UP 干员、「限定 / 进店」角标与实时剩余进度条；
  - 突破宿主 WebUI RPC 512 KiB 响应体限制，设计**两阶段渐进式高清原图加载**：首屏秒开轻量预览图，后台按队列分批（并发受控避免触发宿主限流）静默替换为 `1040~1160px` 高清 WebP 海报；点击卡片弹窗动态加载原生高分辨率原画（`1560px` 级）并做前端内存缓存。
- **全数量自适应 Bento 排版与卡池优先级排序**：
  - 寻访卡池与活动列表改用 6 列 Bento 自适应网格，针对 `1 ~ 8+` 任意数量自动匹配单卡聚光灯、等宽双列、三列或 `2+3 / 4+3` 混合拼盘，消除行尾空白；
  - 新增卡池官方优先级排序：**当期活动卡池（限定/联动最前）＞其他类型卡池（联合/定向/中坚甄选等）＞标准寻访＞中坚寻访**。
- **常驻玩法升级与 7 天近期更新分块**：
  - 接入 PRTS 专题并行检索，补齐 **集成战略、生息演算、卫戍协议** 等常驻玩法及其官方 `==主题更新记录==` / 活动时间轴；
  - 自动划分为 **「常驻近期更新」** 与 **「常驻玩法」** 两个板块：更新后置顶至近期更新板块，超过保留期（默认 7 天）自动移回常驻板块，无近期更新时自动隐藏更新板块。
- **新增「当日开放资源本」看板与 `[calendar]` 自定义保留期**：
  - 严格依据国服 **04:00 换日** 规则与 PRTS `关卡一览/资源收集` 排期，展示当日开放的 5 类物资筹备与 4 类芯片搜索关卡及下次轮换倒计时（节假日全开放自动识别），支持一键展开/收起全周排期表；
  - 活动内容更新节点「已开放」提示精简为紧凑单行提示（默认保留 3 天、预告 30 天），插件面板新增 **「版本日历与保留」** 分区，支持自定义各模块保留天数与过季海报（30 天）/ 未访问素材（90 天）清理周期。

### 修复与加固
- **修复 WebUI「强制刷新」超时并新增一键「同步数据」**：
  - `Calendar` 拉取升级为多线程并发 + 共享页面缓存；WebUI「强制刷新」改为后台非阻塞任务 + 4.5s 等待上限与自动状态轮询，根治 `ApiError: 插件调用超时`（504）；
  - 顶部工具栏新增 **「同步数据」** 按钮与实时分步进度抽屉，支持一键后台全量同步各数据源并实时回显步骤进度与耗时。
- **过期资源自动清理与磁盘容量管控**：
  - 过季高清海报独立存放至 `posters/` 目录并以高画质 WebP 持久化；新增 `AssetStore.prune_disk()`、`Calendar.prune_cache()`、`Prts.prune_cache()` 与 `ArkService.cleanup_cache()`，在全量同步末尾与插件启动时（24 小时节流）自动清理过期文件并设定 300 MB LRU 磁盘上限。
- **修复弹窗定位、子页留白与重复卡池**：
  - 详情弹窗接入宿主 `--maibot-viewport-top` / `--maibot-viewport-height` 动态居中；移除 `body { min-height: 100vh }` 解决切换短分页时底部大片留白；修复公告页与专题页起止时间偏差 ≤ 24h 时同一特殊卡池重复展示的问题。

---

## [2.6.6] - 2026-12-02

### 新增与优化
- **大幅提升干员卡片响应速度（热缓存 ~8–9s → <0.6s）**：
  - 修复 `AssetStore.prefetch_operator` 对卡片不绘制的「基础证章」模组（`XX证章`）反复尝试 3 个必 404 URL 导致每次额外空等 5–7s 的问题，素材并发下载线程由 `8` 提至 `14`；
  - `net.fetch` 升级为 `httpx.Client` 全局线程安全 HTTP Keep-Alive 连接池（无依赖时自动回退 `urllib`），热重载/卸载自动关闭释放连接；
  - `Prts._candidate_titles` 优先查本地 `all_chars()` 精确命中跳过多余 `resolve()`；新增 `operator_with_summary()` / `render_operator_bytes()` 消除重复解析；发送延迟改为扣除已耗渲染时间后补齐。
- **干员卡与敌人卡自适应 Bento 排版及 FFT 精二对焦**：
  - 干员卡双技能干员自动将后勤技能下沉为全宽双列横卡，使左右双栏天然齐平；支持超长三技能右栏微扩与养成材料居中对齐；
  - 敌人卡套用同款自适应 Bento 引擎，按技能与机制篇幅自动切换等宽双栏、底置双列技能横卡或分阶段全宽机制框并齐平底边；
  - 精二立绘智能对焦升级为 **Alpha 掩码多尺度 ZNCC（`scipy.fft`）** 并持久化至 `e2_focus_v2.json`（首次 ~70ms，复用 0ms），根治极境、黑键等大背景立绘偏歪切角，同步修复 Hero 左下角渐隐小缺角。

### 修复与加固
- **消除主事件循环同步拉网卡死隐患**：
  - `Prts.all_enemies()` / `Prts.find_enemy()` 增加 `allow_network=False, allow_disk=False` 纯内存零 IO 模式，冷缓存未知前缀词下沉至线程池回退查敌人；
  - 收敛 `net.fetch` 与立绘超时重试，1★–3★ 无精二干员跳过必 404 的精二立绘请求。
- **修复缓存时效架空与多群并发安全**：
  - `Prts.api` / `Prts.wikitext` 新增 `max_age` 穿透校验，修复版本日历 30 分钟 TTL 被 7 天缓存架空；`Penguin`、`Yituliu`、`Prts`、`Recruit` 与 `_stage_cache` 全部补齐内存 TTL 校验，后台同步完成自动刷新内存名称索引；
  - 按 `stream_id` 独立维护 `_session_ctx`（上限 256 条）并移除全局 `_last_*` 兜底；`_skill_names`、`_module_names`、`_known_sessions` 改为 Copy-on-Write 原子替换，杜绝跨线程迭代异常。
- **修复生命周期泄漏与指令/估值口径**：
  - 卸载与热重载前统一释放 `AssetStore` 线程池与内存位图（新增像素上限与停落盘保护），`ArkService.close()` 不再误关全局共享 `AssetStore`，`close_http_pool()` 防止卸载期重建孤儿连接池；
  - 支持 `plugin.enabled` 热启停后台任务，播报连续失败新增指数退避；修复 `/ark 刷取` / `/ark 敌人卡` / `/ark 技能卡` 等前缀指令切词残留，统一一图流关卡效率为 `itemValueAp` 口径并过滤过期活动关；`_manifest.json` 与 `README.md` 补齐 `Pillow` + `numpy` 依赖声明。
- **修复数据解析、公招防误触与卡片细节**：
  - 修复敌人 3 级及以上 `levelcontent` 链式继承、ISO-8601 日历时间与无空格区间解析、同期同起止时间多卡池覆盖、`broadcast.hours_before > 24` 锁死，以及 `{{变动数值}}` / 嵌套模板 / 空格标题 / 中文单位 / `{{人员档案}}` / 公告六星括号说明等解析问题；
  - 公招识图新增浅色结果卡版式排除（防自家公招卡循环触发）与低置信度疑似标签提示；企鹅矩阵与关卡效率表补齐 single-flight，统一全渲染器 `to_png_bytes(img, max_width=0)` 快压缩并修复文本溢出与边距细节。

---

## [2.6.5] - 2026-12-01

### 新增与优化
- **干员卡片自适应排版与三模组横卡重构**：
  - 落单的第 3 套模组（如空弦 `ISW-α`、缪尔赛思 `TAC-D`）及单模组干员（如玛恩纳 `LIB-X`）自动切换为全宽左右分栏横卡（左词条、右升级材料），消除模组区半侧空白；
  - 将集成战略特勤干员（如电弧）的 `精通` 分支拆分为独立的「特勤精通」双列对称卡片；
  - 少技能干员（3★–4★）自动将后勤技能流式移入右栏并采用紧凑单行材料条，无主动技能干员（1★–2★）自动改为双等宽栏，常规干员自动微调内部间距实现左右双栏底边齐平。
- **六星精二立绘智能对焦**：结合官方精二半身像与 `1280px` 高清精二立绘做两阶段稀疏像素对齐，修复塔露拉等超大背景立绘中人物偏下、过小的问题。
- **重写 `/ark 帮助` 与 `/ark 状态` 文案**：升级为分区清晰的指令指南与运行状态自检面板（含中文名单状态、缓存索引统计与群聊订阅状态），并在 `/ark 播报` 中区分「待播报」与「本轮已推送」。
- **支持子模块热重载**：在 `plugin.py` 重载时按依赖序同步刷新 `arkmaster.*` 子模块，无需重启进程即可即时生效渲染与数据改动。

### 修复
- **彻底拦截插件触发后的多余文字追评**：
  - 补齐全部单字干员（`芬`、`黍`、`令`、`年`、`夕`、`山`、`W` 等）与单字官方材料（`糖`、`碳`）的自然语言安全识别与日常复合词排除，命中后在接收阶段直接 `abort`；
  - 新增 `maisaka.replyer.before_request` 阻塞钩子，在 `@Tool` 直接发出卡片图片后自动取消同轮多余的文字回复（不影响插件自身活动播报，下一条普通消息自动恢复）。
- **修复启动初期适配器未就绪导致活动提醒漏发**：增加 15 秒启动握手缓冲，并严格校验 `ctx.send.image` / `ctx.send.text` 的布尔返回值，避免 OneBot/QQ 适配器尚未连接时返回 `False` 却误写入 `broadcast_state.json` 去重记录，确保适配器恢复后自动补发。
- **修复 PRTS 模组与天赋文本标记残留**：修复 `{{变动数值lite}}` 导致模组词条数值与新增句被误解析为 `up`/`down`/`橙` 的问题，清理 `{{mdi}}` / `{{fa}}` 图标类名外露，并过滤基础天赋区中重复的特限模组词条。

---

## [2.6.4] - 2026-12-01

### 新增与优化
- **放宽敌人查询简称匹配**：支持逗号/中点分段名（如「奎隆」→「奎隆，摩诃萨埵权化」、「安多恩」→「“殉道者”，安多恩」）、去定语前缀名（如「蒸汽骑士」→「“最后的蒸汽骑士”」、「黑蛇」→「“不死的黑蛇”」、「大锁」→「“伤心的大锁”」）、社区常用外号以及带明确意图时的主体模糊匹配，并压低 `S` / `第二形态` 等变体后缀优先级。
- **新增更新日志与仓库精简**：新增 `CHANGELOG.md`，清理 `tools/` 下的历史一次性调试脚本与内部笔记文档。

### 修复
- **严格校对公开招募池与标签规则**：
  - 接入 PRTS `char_obtain` 表精确同步 1★–6★ 公开招募干员池，剔除联动/活动赠送 1★ 干员（如 `U-Official`、`泰拉大陆调查团`、`虎狼丸`）与仅寻访 3★ 干员（如 `卡缇`），补全全部常驻公招 4★/5★/6★ 干员；
  - 补齐全部公招干员的 `近战位` / `远程位` 站位标签；
  - 修正星级与时长规则：`新手` 标签仅匹配 2★ 干员（不再误出 1★ 小车），1★ 支援机械仅在勾选 `支援机械` 标签时出现并标注 `3:50` 时长提示，互斥星级标签（如 `新手 + 支援机械`、`资深 + 高级资深`）不再并集混出。
- **修复无精二立绘干员（1★–3★）卡片切头问题**：针对无精二立绘的人形全身立绘与 1★ 支援机械单独优化 Hero 右侧取景比例与顶部留白，完整保留角色头部、耳朵与帽檐。

---

## [2.6.3] - 2026-12-01

### 修复与加固
- **异步加载名称索引**：将 `_cache_names()` 统一改为线程池异步预备并增加断网冷却，消除冷启动或弱网下阻塞宿主事件循环的风险。
- **消除刷材料与模组日常误触**：修复「今天掉率感人」「去哪里刷存在感」误触发材料报错，排除 `x模式` / `第1模拟` / `a模型` 等模组单字误匹配，增加英文代号单词边界与同形二字敌人名语境校验。
- **兼容同名首领后缀**：支持 `(敌方)` / `(敌人)` 后缀首领（如「泥岩(敌方)」「塔露拉(敌方)」「弑君者(敌方)」）的自动识别与干员/敌人消歧。
- **缓存与字体健壮性**：防止敌人分页拉取中途断网将半截列表写入磁盘缓存；Linux / Docker 字体兜底改为递归扫描 `/usr/share/fonts` 子目录。

---

## [2.6.2] - 2026-12-01

### 修复
- **关键词固定回复接入黑白名单**：在 `_try_keyword_reply()` 命中关键词后调用统一的 `_blocked_reply()` 访问控制校验，修复白名单/黑名单模式下关键词回复绕过 `[access]` 限制的问题。
- **收紧宿主适配版本声明**：将 `_manifest.json` 中 `host_application` 范围调整为 `1.4.9 ~ 1.4.99`。

---

## [2.6.1] - 2026-11-30

### 修复与优化
- **修复活动提醒人设语气播报**：在 `_manifest.json` 中补齐 `maisaka.reply.generate`、`personality.get_current`、`llm.generate`、`config.get` 能力声明，并增加宿主 LLM 兜底生成；修复 `/ark 播报 测试` 二次触发被去重拦截的问题。
- **规范化插件市场结构与面板文案**：按麦麦插件市场规范移除仓库根目录 `config.toml`（保留 `config.example.toml`），补齐 `LICENSE`（MIT）与 Manifest v2 元信息，全面润色 10 个设置面板分区的中文说明。

---

## [2.6.0] - 2026-11-30

### 新增
- **统一罗德岛战术档案视觉重构**：全面重绘干员数值卡、材料刷取推荐卡、公招组合图与版本日历图，修复透明道具与模组图标圆角黑边。
- **新增技能详卡与模组详卡**：支持按序号、技能名、模组类型（`1模/2模/X/Y/Δ/特限模`）或干员名查询单个及全部技能/模组卡片，附上透明底模组实物图；无模组干员自动回复文字提示。
- **新增敌人属性与机制卡**：支持查询敌方单位多级别四维、抗性、形态机制与敌方技能，新增专用「机制」触发词。
- **重做定制 WebUI 版本日历**：升级为交互式自定义页面，支持分类切换、详情弹窗、进度条与 60 秒自动同步。
- **收紧自然语言触发原则**：改为严格匹配明确面板/数值/技能/模组/机制意图，消除日常闲聊误触。

---

## [2.5.1 ~ 2.5.2] - 2026-11-30

### 修复与优化
- 修复公招无「资深干员」标签时 5★ 候选上限规则、非白名单群普通图片误拦截、PRTS 缓存刷新传播与线程池泄漏问题。
- 内置 325 默认彩蛋文案，默认指令前缀精简为 `["/ark"]`。

---

## [2.4.4 ~ 2.5.0] - 2026-11

### 初始发布
- 支持干员数值卡、企鹅物流 × 一图流材料刷取综合效率推荐图、公开招募截图本地模板识图、版本活动与卡池日历、活动临近结束/开始提醒播报，以及群聊/私聊分离的黑白名单与回复延迟。
