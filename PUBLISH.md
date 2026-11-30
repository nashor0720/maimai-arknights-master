# 开发与发布指南

本文件记录「憧憬成为明日方舟糕手」的日常维护、版本校验、打包与发布流程。

## 一、仓库结构约定

| 入库文件 | 说明 |
| --- | --- |
| `plugin.py`、`_manifest.json`、`webui.json` | 插件入口、清单声明与 WebUI 扩展配置 |
| `arkmaster/` | PRTS / 企鹅物流 / 一图流抓取、解析与卡片渲染模块 |
| `webui/` | 定制交互式版本日历页面 |
| `assets/icon.png` | 插件图标 |
| `config.example.toml` | 配置模板（MaiBot 插件市场要求根目录不得包含 `config.toml`，该文件已写入 `.gitignore`） |
| `README.md`、`LICENSE`、`PUBLISH.md`、`.gitignore` | 文档与开源协议 |
| `tests/`、`tools/` | 自动化测试、替身 SDK、打包与校验脚本 |

运行期目录（`data/`、`dist/`、各测试缓存与临时预览图）均已写入 `.gitignore`，不要提交至仓库。

## 二、发版前检查清单

1. **同步版本号**：以下 5 处版本号必须保持一致：
   - `_manifest.json` → `version`
   - `plugin.py` → `CONFIG_VERSION`
   - `arkmaster/__init__.py` → `__version__`
   - `config.toml` → `config_version`
   - `config.example.toml` → `config_version`
2. **校验一致性与编码**：
   ```powershell
   python tools\check_version.py
   ```
   确认输出 `一致` 且 `manifest BOM = False`。
3. **运行测试与编译检查**：
   ```powershell
   python -m compileall -q plugin.py arkmaster
   python tests\test_plugin.py quick     # 离线快速检查
   python tests\test_plugin.py           # 完整测试（含联网抓取与渲染）
   ```
4. **打包验证**：
   ```powershell
   python tools\package.py               # 生成 dist\arkmaster_arknights_master\ 与发布 zip
   python tools\package.py --install     # 打包并覆盖安装至本机 MaiBot（自动保留现有 config.toml）
   ```
   如需指定非默认 MaiBot 插件目录，可设置环境变量 `MAIBOT_PLUGINS_DIR`。

## 三、提交与打标签

```powershell
git status
git add -A
git commit -m "feat: vX.Y.Z 更新说明"
git tag vX.Y.Z
git push && git push --tags
```

## 四、注意事项

1. **`_manifest.json` 必须使用 UTF-8 无 BOM 编码**：若带有 BOM，MaiBot 解析时会报错并导致插件无法加载。
2. **避免使用 PowerShell 5.1 的 `Set-Content -Encoding UTF8` 修改中文文件**：容易写入 BOM 或产生乱码，建议通过编辑器或 Python UTF-8 写入。
3. **切勿将个人配置提交到仓库**：`config.toml` 在仓库中应始终保持空的白名单与管理员列表。
