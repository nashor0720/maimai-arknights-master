"""用 MaiBot 真实 venv 的 maibot_sdk 复现宿主的配置校验流程。"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

if len(sys.argv) < 2:
    print("用法: python tools/validate_config.py <插件目录>")
    raise SystemExit(2)
PLUGIN_DIR = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(PLUGIN_DIR))

import plugin  # noqa: E402

from maibot_sdk import config as cfg_mod  # noqa: E402

Model = plugin.ArknightsConfig

print("== 1. build_plugin_default_config ==")
defaults = cfg_mod.build_plugin_default_config(Model)
print("sections:", list(defaults))
print("[plugin]:", defaults["plugin"])

print("\n== 2. extract_plugin_config_version ==")
print("version:", cfg_mod.extract_plugin_config_version(defaults))

print("\n== 3. 磁盘上的 config.toml ==")
toml_path = PLUGIN_DIR / "config.toml"
with toml_path.open("rb") as fh:
    on_disk = tomllib.load(fh)
print("sections:", list(on_disk))
try:
    print("version:", cfg_mod.extract_plugin_config_version(on_disk))
except Exception as exc:  # noqa: BLE001
    print("FAIL:", type(exc).__name__, exc)
    raise SystemExit(1)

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
schema = cfg_mod.generate_plugin_config_schema(
    Model,
    plugin_id=plugin.PLUGIN_ID,
    plugin_name="憧憬成为明日方舟糕手",
    plugin_version="1.0.0",
    plugin_description="",
    plugin_author="arkmaster",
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
