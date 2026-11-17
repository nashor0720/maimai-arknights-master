"""把已安装插件的 git 仓库修成「更新流程能走通」的状态。

背景：MaiBot 更新插件时会
    git -C <插件> fetch --no-tags <候选目录(depth=1)> <新 commit>
    git -C <插件> merge-base --is-ancestor HEAD <新 commit>
候选目录是浅克隆，新 commit 的父提交不会跟着过来；若本地仓库里没有那段历史，
merge-base 就会打印 `error: Could not read <父提交>` / `could not parse commit <父提交>`，
整个更新中止。修复办法：把本地仓库补成完整历史（非 shallow）并把远端所有 tag / 分支都拉下来，
这样新 commit 的父链在本地已经存在，fetch 变成空操作，merge-base 正常返回。

用法：
    python tools/_fix_repos.py            # 只诊断
    python tools/_fix_repos.py --apply    # 执行修复
"""

import os
import subprocess
import sys
from pathlib import Path

PLUGINS = Path(
    os.path.expandvars(
        r"%APPDATA%\MaiBotOneKeyDesktop\3bdafaa1ab58\modules\MaiBot\plugins"
    )
)
APPLY = "--apply" in sys.argv


def git(repo: Path, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )


def state(repo: Path) -> str:
    shallow = git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    tags = len([t for t in git(repo, "tag").stdout.split() if t])
    commits = git(repo, "rev-list", "--count", "HEAD").stdout.strip()
    return f"shallow={str(shallow):<5} commits={commits:<5} tags={tags:<3}"


def repair(repo: Path) -> list[str]:
    steps = []
    if git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        proc = git(repo, "fetch", "--unshallow", "origin")
        steps.append(f"unshallow:exit={proc.returncode}")
    proc = git(repo, "fetch", "--tags", "origin")
    steps.append(f"tags:exit={proc.returncode}")
    proc = git(repo, "fetch", "origin", "+refs/heads/*:refs/remotes/origin/*")
    steps.append(f"branches:exit={proc.returncode}")
    return steps


def main() -> None:
    dirs = sorted(p for p in PLUGINS.iterdir() if p.is_dir() and (p / ".git").is_dir())
    print(f"带 .git 的插件：{len(dirs)} 个 | 模式：{'修复' if APPLY else '只诊断'}\n")
    for d in dirs:
        head = git(d, "rev-parse", "--short", "HEAD").stdout.strip()
        shallow = git(d, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
        if not APPLY:
            print(f"{d.name:<45} {state(d)} head={head}")
            continue
        need = shallow or not git(d, "tag").stdout.strip()
        if not need:
            # 仍补齐一次 tag，保证父链完整
            pass
        steps = repair(d)
        print(f"{d.name:<45} {state(d)}  " + " ".join(steps))
    print()
    if not APPLY:
        print("加 --apply 执行修复")


main()
