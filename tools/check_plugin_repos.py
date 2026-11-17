"""检查 MaiBot 插件目录里所有 git 仓库的健康状态。

用法：python tools/check_plugin_repos.py [--plugins <插件目录>]
仅只读检查，不修改任何仓库。
"""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

DEFAULT_PLUGINS = Path(
    os.path.expandvars(
        r"%APPDATA%\MaiBotOneKeyDesktop\3bdafaa1ab58\modules\MaiBot\plugins"
    )
)


def git(repo: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plugins", default=str(DEFAULT_PLUGINS))
    args = ap.parse_args()
    root = Path(args.plugins)
    if not root.is_dir():
        print(f"插件目录不存在：{root}")
        return 2

    repos = [p for p in sorted(root.iterdir()) if (p / ".git").is_dir()]
    unhealthy = 0
    print(f"插件目录：{root}")
    print(f"带 git 的插件：{len(repos)} 个\n")
    for repo in repos:
        _, shallow = git(repo, "rev-parse", "--is-shallow-repository")
        _, tags = git(repo, "tag")
        _, changed = git(repo, "status", "--porcelain")
        fsck_code, fsck_out = git(repo, "fsck", "--connectivity-only")
        tag_count = len([t for t in tags.splitlines() if t.strip()])
        dirty = [ln for ln in changed.splitlines() if ln.strip()]
        modified = [ln for ln in dirty if not ln.startswith("??")]
        bad = shallow.strip() != "false" or fsck_code != 0
        if bad:
            unhealthy += 1
        flag = "✗" if bad else "✓"
        print(f"{flag} {repo.name}")
        print(f"    shallow={shallow.strip()}  tags={tag_count}  fsck={fsck_code}")
        if dirty:
            print(f"    工作区 {len(dirty)} 项：未跟踪 {len(dirty) - len(modified)}，已修改 {len(modified)}")
            for line in modified:
                print(f"      {line.strip()}")
        if bad and fsck_out.strip():
            head = "\n".join(fsck_out.strip().splitlines()[:3])
            print(f"    fsck: {head}")
    print(f"\n结论：{len(repos) - unhealthy}/{len(repos)} 健康（shallow=false 且 fsck 通过）")
    return 0 if unhealthy == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
