"""核对四处版本号是否一致，并检查 manifest 是否有 BOM。"""

from __future__ import annotations

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def grab(rel: str, pattern: str) -> str:
    text = (ROOT / rel).read_text(encoding="utf-8")
    m = re.search(pattern, text)
    return m.group(1) if m else "?"


def main() -> int:
    values = {
        "plugin.py CONFIG_VERSION": grab("plugin.py", r'CONFIG_VERSION\s*=\s*"([^"]+)"'),
        "_manifest.json version": json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))["version"],
        "arkmaster/__init__.py": grab("arkmaster/__init__.py", r'__version__\s*=\s*"([^"]+)"'),
        "config.example.toml": grab("config.example.toml", r'config_version\s*=\s*"([^"]+)"'),
        "config.toml": grab("config.toml", r'config_version\s*=\s*"([^"]+)"'),
    }
    width = max(len(k) for k in values)
    for key, val in values.items():
        print(f"  {key.ljust(width)} = {val}")
    uniq = {v for v in values.values() if v != "?"}
    ok = len(uniq) == 1
    raw = (ROOT / "_manifest.json").read_bytes()
    bom = raw[:3] == b"\xef\xbb\xbf"
    print(f"  manifest BOM      = {bom}")
    print("  一致" if ok else f"  不一致：{sorted(uniq)}")
    return 0 if ok and not bom else 1


if __name__ == "__main__":
    raise SystemExit(main())
