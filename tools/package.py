"""把插件打包成可直接放进 MaiBot 的目录 + zip（自动排除缓存与 __pycache__）。

用法：

    python tools\\package.py                           # 重新生成 dist/arkmaster_arknights_master{,.zip}
    python tools\\package.py --install                 # 顺便覆盖已安装的那份（保留其 config.toml 里的个人设置）
    python tools\\package.py --install --copy-local-config  # 首次全新安装时显式拷贝仓库根本地 config.toml
"""

from __future__ import annotations

import json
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
        cands = [cand for cand in base.glob(r"*\modules\MaiBot\plugins") if cand.is_dir()]
        if cands:
            cands.sort(key=lambda p: p.parent.stat().st_mtime, reverse=True)
            return cands[0] / "github_arkmaster_arknights-master"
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
SKIP_NAMES = {
    "__pycache__",
    "data",
    ".pytest_cache",
    ".ruff_cache",
    "Thumbs.db",
    ".DS_Store",
    "desktop.ini",
    "config.toml",
}
SKIP_SUFFIX = {".pyc", ".pyo"}


def _is_skipped_name(name: str) -> bool:
    return (
        name in SKIP_NAMES
        or Path(name).suffix in SKIP_SUFFIX
        or name.endswith((".local.toml", "_state.json"))
        or ".tmp." in name
    )


def _ignore(cur_dir: str, names: list[str]) -> set[str]:
    skipped: set[str] = set()
    for n in names:
        if _is_skipped_name(n):
            skipped.add(n)
            continue
        p = Path(cur_dir) / n
        if p.is_symlink():
            raise SystemExit(f"禁止打包符号链接：{p}")
    return skipped


def _assert_safe_sources() -> None:
    """拒绝任何符号链接与仓库目录外逃逸路径，防止越界打包敏感文件。"""
    real_root = os.path.realpath(str(ROOT))

    def _check_path(p: Path) -> None:
        if p.is_symlink():
            raise SystemExit(f"禁止打包符号链接：{p}")
        real_p = os.path.realpath(str(p))
        try:
            in_root = os.path.commonpath([real_root, real_p]) == real_root
        except ValueError:
            in_root = False
        if not in_root:
            raise SystemExit(f"禁止打包仓库外路径：{p} -> {real_p}")

    for name in INCLUDE_FILES:
        src = ROOT / name
        if not src.exists():
            raise SystemExit(f"缺少必需分发文件：{src}")
        _check_path(src)

    for name in INCLUDE_DIRS:
        root_dir = ROOT / name
        if not root_dir.is_dir():
            raise SystemExit(f"缺少必需分发目录：{root_dir}")
        _check_path(root_dir)
        for cur, dirs, files in os.walk(root_dir, followlinks=False):
            cur_p = Path(cur)
            keep_dirs: list[str] = []
            for d in dirs:
                if _is_skipped_name(d):
                    continue
                dp = cur_p / d
                _check_path(dp)
                keep_dirs.append(d)
            dirs[:] = keep_dirs
            for f in files:
                if _is_skipped_name(f):
                    continue
                _check_path(cur_p / f)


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
    """打包前校验 manifest、webui.json（UTF-8 无 BOM + JSON 合法）以及多处版本号一致。"""
    path = ROOT / "_manifest.json"
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise SystemExit("_manifest.json 带 UTF-8 BOM，MaiBot 会解析失败；请另存为「UTF-8 无 BOM」")
    data = json.loads(raw.decode("utf-8"))
    for key in ("manifest_version", "id", "version", "name"):
        if not data.get(key):
            raise SystemExit(f"_manifest.json 缺少字段：{key}")

    webui_path = ROOT / "webui.json"
    if not webui_path.exists():
        raise SystemExit("缺少 webui.json")
    webui_raw = webui_path.read_bytes()
    if webui_raw.startswith(b"\xef\xbb\xbf"):
        raise SystemExit("webui.json 带 UTF-8 BOM，请另存为「UTF-8 无 BOM」")
    webui_data = json.loads(webui_raw.decode("utf-8"))
    if not isinstance(webui_data, dict):
        raise SystemExit("webui.json 根节点必须为 JSON 对象")

    ver = str(data["version"])
    checks = [
        (ROOT / "plugin.py", r'CONFIG_VERSION\s*=\s*"([^"]+)"', "plugin.py:CONFIG_VERSION"),
        (ROOT / "arkmaster" / "__init__.py", r'__version__\s*=\s*"([^"]+)"', "arkmaster/__init__.py:__version__"),
        (ROOT / "config.example.toml", r'(?m)^\s*config_version\s*=\s*"([^"]+)"', "config.example.toml:config_version"),
    ]
    for fpath, pat, label in checks:
        m = re.search(pat, fpath.read_text(encoding="utf-8"))
        found = m.group(1) if m else "<缺失>"
        if found != ver:
            raise SystemExit(f"版本号不一致：_manifest.json={ver}，但 {label}={found}")

    print(f"manifest & webui OK：{data['id']} v{ver}（{data['name']}）")


def build() -> int:
    _check_manifest()
    _assert_safe_sources()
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
        # 显式写入空 data/ 目录项，确保解压后目录存在
        data_info = zipfile.ZipInfo(f"{NAME}/data/")
        data_info.external_attr = 0o755 << 16
        zf.writestr(data_info, b"")

    # 产物净度强校验：严禁夹带个人 config.toml、本地覆盖配置、状态文件、系统垃圾、字节码或审计报告
    with zipfile.ZipFile(ZIP, "r") as zf:
        bad_entries: list[str] = []
        for entry in zf.namelist():
            parts = [p for p in entry.replace("\\", "/").split("/") if p]
            base = parts[-1] if parts else ""
            if (
                base in ("config.toml", "Thumbs.db", ".DS_Store", "desktop.ini")
                or "__pycache__" in parts
                or ".pytest_cache" in parts
                or ".ruff_cache" in parts
                or base.endswith((".pyc", ".pyo", ".local.toml", "_state.json"))
                or ".tmp." in base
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
    """原样保留已安装目录里的 config.toml（仅剥离可能存在的 UTF-8 BOM）。

    不再盲改 config_version，以免欺骗 MaiBot 宿主跳过新配置段（如 [calendar]/[guide]）的合并迁移。
    """
    src = INSTALLED / "config.toml"
    if not src.exists():
        return None
    return src.read_text(encoding="utf-8-sig")


def install(*, copy_local_config: bool = False) -> int:
    """覆盖已安装目录里的代码文件，保留目标目录已有的 config.toml（全新安装默认不私自拷贝仓库本地配置）。"""
    if not INSTALLED.parent.exists():
        print(f"未找到 MaiBot 插件目录：{INSTALLED.parent}")
        return 1
    _assert_safe_sources()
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
