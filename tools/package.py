"""把插件打包成可直接放进 MaiBot 的目录 + zip（自动排除缓存与 __pycache__）。

用法：

    python tools\\package.py                           # 重新生成 dist/arkmaster_arknights_master{,.zip}
    python tools\\package.py --install                 # 顺便覆盖已安装的那份（保留其 config.toml 里的个人设置）
    python tools\\package.py --install --copy-local-config  # 首次全新安装时显式拷贝仓库根本地 config.toml
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
NAME = "arkmaster_arknights_master"
TARGET = DIST / NAME
ZIP = DIST / f"{NAME}.zip"
def _detect_installed_dir() -> Path:
    """自动定位本机 MaiBot 插件安装目录（支持通过 MAIBOT_PLUGINS_DIR 覆盖）。"""
    env_dir = os.environ.get("MAIBOT_PLUGINS_DIR", "").strip()
    if env_dir:
        return Path(env_dir) / "github_arkmaster_arknights-master"
    base = Path(os.path.expandvars(r"%APPDATA%\MaiBotOneKeyDesktop"))
    if base.exists():
        for cand in sorted(base.glob(r"*\modules\MaiBot\plugins")):
            if cand.is_dir():
                return cand / "github_arkmaster_arknights-master"
    return base / "modules" / "MaiBot" / "plugins" / "github_arkmaster_arknights-master"


INSTALLED = _detect_installed_dir()

INCLUDE_FILES = [
    "_manifest.json",
    "plugin.py",
    "config.example.toml",
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "webui.json",
]
INCLUDE_DIRS = ["arkmaster", "assets", "webui"]
SKIP_NAMES = {"__pycache__", "data", ".pytest_cache"}
SKIP_SUFFIX = {".pyc", ".pyo"}


def _ignore(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in SKIP_NAMES or Path(n).suffix in SKIP_SUFFIX}


def _copy_text(src: Path, dst: Path) -> None:
    """复制文本文件并**去掉 UTF-8 BOM**。

    Windows 上 `Set-Content -Encoding UTF8` / 某些编辑器会写 BOM，而 MaiBot 用
    `json.load` 解析 `_manifest.json`，遇到 BOM 会直接报
    `Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1`，插件从列表里消失。
    """
    raw = src.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
        print(f"  ! 已去掉 BOM：{src.name}")
    dst.write_bytes(raw)


def _check_manifest() -> None:
    """打包前先确认 manifest 能被 `json.load` 原样解析（不带 BOM）。"""
    import json

    path = ROOT / "_manifest.json"
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise SystemExit("_manifest.json 带 UTF-8 BOM，MaiBot 会解析失败；请另存为「UTF-8 无 BOM」")
    data = json.loads(raw.decode("utf-8"))
    for key in ("manifest_version", "id", "version", "name"):
        if not data.get(key):
            raise SystemExit(f"_manifest.json 缺少字段：{key}")
    print(f"manifest OK：{data['id']} v{data['version']}（{data['name']}）")


def build() -> int:
    _check_manifest()
    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True)
    for name in INCLUDE_FILES:
        _copy_text(ROOT / name, TARGET / name)
    for name in INCLUDE_DIRS:
        shutil.copytree(ROOT / name, TARGET / name, ignore=_ignore)
    (TARGET / "data").mkdir(exist_ok=True)  # 运行时缓存落点，保持空目录

    if ZIP.exists():
        ZIP.unlink()
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(TARGET.rglob("*")):
            if path.is_file():
                zf.write(path, Path(NAME) / path.relative_to(TARGET))

    # 产物净度强校验：严禁夹带个人 config.toml、字节码缓存或审计报告
    with zipfile.ZipFile(ZIP, "r") as zf:
        bad_entries: list[str] = []
        for entry in zf.namelist():
            parts = [p for p in entry.replace("\\", "/").split("/") if p]
            base = parts[-1] if parts else ""
            if (
                base == "config.toml"
                or "__pycache__" in parts
                or base.endswith((".pyc", ".pyo"))
                or (base.upper().startswith("AUDIT") and base.lower().endswith(".md"))
            ):
                bad_entries.append(entry)
        if bad_entries:
            ZIP.unlink(missing_ok=True)
            raise SystemExit(f"打包产物包含禁止分发文件：{bad_entries}")

    files = [p for p in TARGET.rglob("*") if p.is_file()]
    print(f"目录：{TARGET}")
    print(f"文件：{len(files)} 个")
    print(f"zip ：{ZIP}（{ZIP.stat().st_size / 1024:.1f} KB，净度校验通过）")
    return 0


def _carry_over_personal_config() -> str | None:
    """把已安装目录里 config.toml 的 admin_users 等个人设置抄到安装目录，并同步最新 config_version。"""
    import json

    src = INSTALLED / "config.toml"
    if not src.exists():
        return None
    # utf-8-sig 会把可能存在的 BOM 吃掉，避免它被原样搬回去
    text = src.read_text(encoding="utf-8-sig")
    ver = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8")).get("version", "")
    if ver:
        text = re.sub(r'(config_version\s*=\s*)"[^"]*"', rf'\1"{ver}"', text, count=1)
    return text


def install(*, copy_local_config: bool = False) -> int:
    """覆盖已安装目录里的代码文件，保留目标目录已有的 config.toml（全新安装默认不私自拷贝仓库本地配置）。"""
    if not INSTALLED.parent.exists():
        print(f"未找到 MaiBot 插件目录：{INSTALLED.parent}")
        return 1
    keep = _carry_over_personal_config()
    INSTALLED.mkdir(parents=True, exist_ok=True)
    for name in INCLUDE_FILES:
        _copy_text(ROOT / name, INSTALLED / name)
    for name in INCLUDE_DIRS:
        dest = INSTALLED / name
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(ROOT / name, dest, ignore=_ignore)
    if keep is not None:
        (INSTALLED / "config.toml").write_bytes(keep.encode("utf-8"))
        print("已保留已安装目录里的 config.toml（个人设置不丢）")
    elif copy_local_config and (ROOT / "config.toml").exists():
        _copy_text(ROOT / "config.toml", INSTALLED / "config.toml")
        print("已按 --copy-local-config 拷贝仓库本地 config.toml")
    else:
        print("全新安装未拷贝本地 config.toml：首次启动 MaiBot 时将自动生成默认配置")

    removed = 0
    for cache in INSTALLED.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
        removed += 1
    print(f"已安装到：{INSTALLED}（清理 {removed} 个 __pycache__）")
    return 0


def main(argv: list[str]) -> int:
    rc = build()
    if "--install" in argv:
        rc |= install(copy_local_config="--copy-local-config" in argv)
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
