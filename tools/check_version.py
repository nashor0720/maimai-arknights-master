"""核对各处版本号、PLUGIN_ID、CHANGELOG 最新版本、配置段一致性，并检查 manifest 是否有 BOM。"""

from __future__ import annotations

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def grab(rel: str, pattern: str, *, flags: int = 0) -> str:
    path = ROOT / rel
    if not path.exists():
        return "?"  # 全新 clone 可能没有 config.toml（被 gitignore）
    text = path.read_text(encoding="utf-8-sig")
    m = re.search(pattern, text, flags)
    return m.group(1) if m else "?"


def toml_sections(rel: str) -> set[str]:
    path = ROOT / rel
    if not path.exists():
        return set()
    text = path.read_text(encoding="utf-8-sig")
    return {m.group(1).strip() for m in re.finditer(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*$", text, re.M)}


def main() -> int:
    # BOM 检查与解析放最前：manifest 带 BOM 时不能让 json.loads 先抛晦涩异常
    raw = (ROOT / "_manifest.json").read_bytes()
    bom = raw[:3] == b"\xef\xbb\xbf"
    manifest_data = json.loads(raw.decode("utf-8-sig"))
    manifest_version = str(manifest_data.get("version") or "?")
    manifest_id = str(manifest_data.get("id") or "?")
    plugin_id = grab("plugin.py", r'PLUGIN_ID\s*=\s*"([^"]+)"')

    values = {
        "plugin.py CONFIG_VERSION": grab("plugin.py", r'CONFIG_VERSION\s*=\s*"([^"]+)"'),
        "_manifest.json version": manifest_version,
        "arkmaster/__init__.py": grab("arkmaster/__init__.py", r'__version__\s*=\s*"([^"]+)"'),
        "config.example.toml": grab("config.example.toml", r'config_version\s*=\s*"([^"]+)"'),
        "CHANGELOG.md latest": grab("CHANGELOG.md", r"^##\s+\[([^\]]+)\]", flags=re.M),
    }
    local_cfg_ver: str | None = None
    if (ROOT / "config.toml").exists():
        local_cfg_ver = grab("config.toml", r'config_version\s*=\s*"([^"]+)"')
    width = max([len(k) for k in values] + [len("config.toml (local)")])
    for key, val in values.items():
        print(f"  {key.ljust(width)} = {val}")
    if local_cfg_ver is not None:
        print(f"  {'config.toml (local)'.ljust(width)} = {local_cfg_ver}")
    print(f"  {'manifest id'.ljust(width)} = {manifest_id}")
    print(f"  {'plugin.py PLUGIN_ID'.ljust(width)} = {plugin_id}")
    print(f"  {'manifest BOM'.ljust(width)} = {bom}")

    # 任何 '?'（缺文件/正则没匹配到）都算失败，不能从一致性判断里剔除掉（本地 gitignored config.toml 仅告警不阻断）
    missing = [k for k, v in values.items() if v == "?"]
    uniq = set(values.values())
    id_ok = manifest_id != "?" and plugin_id != "?" and manifest_id == plugin_id
    ok = not missing and len(uniq) == 1 and id_ok
    if missing:
        print(f"  未取到版本号：{', '.join(missing)}")
    if not id_ok:
        print(f"  PLUGIN_ID 不一致：manifest={manifest_id!r} vs plugin.py={plugin_id!r}")
    if local_cfg_ver is not None and len(uniq) == 1 and local_cfg_ver != next(iter(uniq)):
        print(
            f"  警告：本地未跟踪 config.toml 的 config_version={local_cfg_ver!r} "
            f"与源码版本 {next(iter(uniq))!r} 不一致（不影响发版包，将在下次加载宿主时迁移）"
        )

    # 额外提醒：本地 config.toml 是否缺少 config.example.toml 中的新增段
    if (ROOT / "config.toml").exists():
        example_secs = toml_sections("config.example.toml")
        local_secs = toml_sections("config.toml")
        missing_secs = sorted(example_secs - local_secs)
        if missing_secs:
            print(f"  提示：本地 config.toml 缺少示例配置段：{', '.join(missing_secs)}")

    print("  一致" if ok else f"  不一致：{sorted(uniq)}")
    return 0 if ok and not bom else 1


if __name__ == "__main__":
    raise SystemExit(main())
