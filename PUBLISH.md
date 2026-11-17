# 发布 / 同步到 GitHub（私有仓库）

本文件记录把插件发布到 **私有 GitHub 仓库** 的操作步骤。仓库里只放源码，不放运行期数据。

## 一、仓库里有什么、没什么

| 进仓库 | 说明 |
|---|---|
| `plugin.py`、`_manifest.json`、`webui.json` | 插件本体（manifest / WebUI 页面声明） |
| `arkmaster/` | 抓取、解析、渲染全部逻辑 |
| `assets/icon.png` | 插件图标 |
| `config.example.toml` | 配置模板（**不含**真实 QQ / 群号） |
| `README.md`、`PUBLISH.md`、`.gitignore` | 文档 |
| `tests/` | 单测 + 替身 SDK（`stub_sdk`） |
| `tools/` | 打包、校验、回归、图标生成、仓库体检脚本 + 两张测试夹具 |

| 不进仓库 | 原因 |
|---|---|
| `config.toml` | 含管理员 QQ、群号白名单（个人数据） |
| `data/` | 运行期缓存、同步时间戳、播报状态、会话号 |
| `dist/` | 打包产物，可由 `tools/package.py` 重新生成 |
| `tests/_cache/`、`tests/_cold/`、`tools/_cache*/` | 几十 MB 的抓取缓存 |
| `tools/_*.png` 等调试图 | 跑脚本可重新生成 |

`.gitignore` 已覆盖以上全部。若曾误提交，用 `git rm -r --cached <路径>` 清出索引后重提交（历史里仍存在，需要 `git filter-repo` 才彻底清除）。

## 二、首次推送

```powershell
cd "E:\DeepSeek Workbench\arknights-master"

# 1) 仓库已初始化并暂存好（git init -b main + git add 已完成），先确认身份
git config user.name  "你的名字"
git config user.email "你的邮箱"

# 2) 首次提交
git commit -m "feat: 憧憬成为明日方舟糕手 v2.4.4（干员卡/公招识图/材料刷取/版本日历）"

# 3) 关联私有仓库并推送（先在 GitHub 网页建一个 Private 仓库，不要勾选 README/.gitignore）
git remote add origin git@github.com:<你的账号>/<仓库名>.git
git push -u origin main
```

用 HTTPS 的话把第 3 行换成 `https://github.com/<账号>/<仓库名>.git`，密码位置填 Personal Access Token（含 `repo` 权限）。

## 三、之后每次更新的固定动作

```powershell
# 1) 改代码（版本号只递增末位：2.4.4 -> 2.4.5，见下）
# 2) 跑测试
python tests\test_plugin.py quick     # 不联网的快速检查
python tests\test_plugin.py           # 全量（联网，慢）
# 3) 提交 + 推送
git add -A
git commit -m "fix: 说明改了什么"
git tag v2.4.5                        # 打 tag，方便回滚与按版本安装
git push && git push --tags
```

**版本号规则**（用户要求）：小修只动最后一位 `2.4.4 → 2.4.5 → … → 2.4.99`，不要一有小改动就跳到 `2.5.0`。改版本号时要同步 4 处，缺一不可：

1. `plugin.py` 的 `CONFIG_VERSION`
2. `_manifest.json` 的 `version`
3. `arkmaster/__init__.py` 的 `__version__`
4. `config.toml` / `config.example.toml` 的 `config_version`

用 `python tools\check_version.py` 一次性核对（同时检查 manifest 有没有 BOM），输出「一致」即可。

## 四、打包给 MaiBot 用

```powershell
python tools\package.py                 # 生成 dist\arkmaster_arknights_master\ 与 zip
python tools\package.py --install       # 同时覆盖安装到本机 MaiBot 插件目录（保留对方 config.toml）
```

`dist` 里是运行所需的 24 个文件（不含 `tools/`、`tests/`、`data/`）。

## 五、两个坑（都踩过）

1. **不要用 PowerShell 的 `Set-Content -Encoding UTF8` 改中文文件**：PS 5.1 会写成「BOM + 把原文件按 ANSI 读成乱码」。改文本一律用 Python（`Path.read_text(encoding='utf-8')` / `write_text(..., encoding='utf-8')`）。
2. **`_manifest.json` 绝不能带 BOM**：MaiBot 用 `json.load` 解析，带 BOM 会报 `Unexpected UTF-8 BOM (decode using utf-8-sig)`，插件直接从列表消失。`tools/package.py` 已有护栏，会剥掉 BOM 并校验字段。

## 六、如果我自己的插件也要装到这台机器

```powershell
python tools\validate_config.py "C:\Users\<你>\AppData\Roaming\MaiBotOneKeyDesktop\<id>\modules\MaiBot\plugins\github_arkmaster_arknights-master"
python tools\e2e_real_sdk.py   "…同上路径…" 逻各斯
```

第二条会用真 SDK 跑 20 个场景（发图、群聊前缀、黑白名单、日历、播报、WebUI API）。跑完记得删掉 `data\sync_state.json` 和 `data\broadcast_state.json`（里面是演练用的假数据）。
