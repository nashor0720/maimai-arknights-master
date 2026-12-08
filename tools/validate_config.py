"""用 MaiBot 真实 venv 的 maibot_sdk 复现宿主的配置校验流程。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError as exc:
    print("错误：tools/validate_config.py 需要 Python 3.11+（内置 tomllib 模块）；当前解释器版本为", sys.version.split()[0])
    raise SystemExit(2) from exc

if len(sys.argv) < 2:
    print("用法: python tools/validate_config.py <插件目录>")
    raise SystemExit(2)
PLUGIN_DIR = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(PLUGIN_DIR))

import plugin  # noqa: E402

try:
    from maibot_sdk import config as cfg_mod  # noqa: E402
except ImportError as exc:
    print(f"错误：未能导入 maibot_sdk（{exc}）。请使用 MaiBot 虚拟环境的 python 并设置 MAIBOT_INSTANCE_DIR 后重试。")
    raise SystemExit(2) from exc

Model = plugin.ArknightsConfig

print("== 1. build_plugin_default_config ==")
defaults = cfg_mod.build_plugin_default_config(Model)
print("sections:", list(defaults))
print("[plugin]:", defaults["plugin"])

print("\n== 2. extract_plugin_config_version ==")
print("version:", cfg_mod.extract_plugin_config_version(defaults))

print("\n== 3. 磁盘上的配置文件 ==")
toml_path = PLUGIN_DIR / "config.toml"
if not toml_path.exists():
    fallback_toml = PLUGIN_DIR / "config.example.toml"
    if fallback_toml.exists():
        print(f"提示：未找到 {toml_path.name}，自动回退校验 {fallback_toml.name}")
        toml_path = fallback_toml
    else:
        print(f"FAIL: 目录下既无 config.toml 也无 config.example.toml：{PLUGIN_DIR}")
        raise SystemExit(1)
with toml_path.open("rb") as fh:
    on_disk = tomllib.load(fh)
print("sections:", list(on_disk))
try:
    print("version:", cfg_mod.extract_plugin_config_version(on_disk))
except Exception as exc:  # noqa: BLE001
    print("FAIL:", type(exc).__name__, exc)
    raise SystemExit(1) from exc

print("\n== 4. merge + validate ==")
merged, changed = cfg_mod.merge_plugin_config_data(defaults, on_disk)
print("merge changed:", changed)
try:
    instance = cfg_mod.validate_plugin_config(Model, merged)
    print("validate OK:", type(instance).__name__)
    print("plugin.enabled:", instance.plugin.enabled, "version:", instance.plugin.config_version)
    print("basic.command_prefixes:", instance.basic.command_prefixes)
    print("access.mode:", instance.access.mode, "allow_group:", instance.access.allow_group)
except Exception as exc:  # noqa: BLE001
    print("VALIDATE FAIL:", type(exc).__name__, exc)
    raise

print("\n== 5. generate_plugin_config_schema ==")
manifest_path = PLUGIN_DIR / "_manifest.json"
manifest_data = {}
if manifest_path.exists():
    raw_manifest = manifest_path.read_bytes()
    if raw_manifest.startswith(b"\xef\xbb\xbf"):
        print("FAIL: _manifest.json 带 UTF-8 BOM（MaiBot 宿主 json.load 会拒绝解析）")
        raise SystemExit(1)
    manifest_data = json.loads(raw_manifest.decode("utf-8"))
webui_path = PLUGIN_DIR / "webui.json"
if webui_path.exists():
    raw_webui = webui_path.read_bytes()
    if raw_webui.startswith(b"\xef\xbb\xbf"):
        print("FAIL: webui.json 带 UTF-8 BOM")
        raise SystemExit(1)
    json.loads(raw_webui.decode("utf-8"))
plugin_version = str(manifest_data.get("version") or getattr(plugin, "CONFIG_VERSION", "1.0.0"))
plugin_name = str(manifest_data.get("name") or "憧憬成为明日方舟糕手")
plugin_desc = str(manifest_data.get("description") or "")
author_raw = manifest_data.get("author")
plugin_author = (
    str(author_raw.get("name") or "arkmaster")
    if isinstance(author_raw, dict)
    else str(author_raw or "arkmaster")
)
schema = cfg_mod.generate_plugin_config_schema(
    Model,
    plugin_id=plugin.PLUGIN_ID,
    plugin_name=plugin_name,
    plugin_version=plugin_version,
    plugin_description=plugin_desc,
    plugin_author=plugin_author,
)
print("schema sections:", list(schema["sections"]))
bad_labels = []
for name, sec in schema["sections"].items():
    print(f"  {name}: title={sec.get('title')} fields={list((sec.get('fields') or {}))}")
    for fname, field in (sec.get("fields") or {}).items():
        label = field.get("label") or ""
        if not any("\u4e00" <= ch <= "\u9fff" for ch in label):
            bad_labels.append(f"{name}.{fname}={label!r}")
if bad_labels:
    print("FAIL 未汉化字段:", bad_labels)
    raise SystemExit(1)
print("UI 汉化检查：全部字段标题含中文 ✓")

print("\n== 6. 插件实例化 ==")
p = plugin.create_plugin()
print("class:", type(p).__name__)
print("tools:", sorted(k for k in dir(p) if k.startswith("tool_")))
print(json.dumps({"ok": True}, ensure_ascii=False))
