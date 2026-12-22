#!/usr/bin/env python3
"""计算下一个 release 版本号（严格 semver，过滤 vN 浮动主版本 tag）。

用法：
    python scripts/next_version.py [--bump patch|minor|major] [--version X.Y.Z]

- `--version` 显式指定（必须为三段 semver，且必须高于当前最新版本）
- 否则按 `--bump` 在最近的 vX.Y.Z tag 上递增；无 tag 时从 0.0.0 起
输出仅版本号（无 v 前缀）到 stdout，非法输入非零退出。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys

SEMVER_CORE = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
SEMVER_RE = re.compile(rf"^v?({SEMVER_CORE})$")
TAG_RE = re.compile(rf"^v({SEMVER_CORE})$")  # 只认三段 tag，排除 v1/v2 浮动主版本 tag


class GitError(RuntimeError):
    """git 子命令失败，主入口打印可读错误而不是抛 traceback。"""


def git(*args: str) -> str:
    res = subprocess.run(["git", *args], check=False, capture_output=True, text=True)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        raise GitError(f"git {' '.join(args)} 失败：{detail}")
    return res.stdout


def release_tags() -> list[tuple[int, int, int, str]]:
    out = git("tag", "--list", "v*", "--sort=-v:refname").split()
    tags = []
    for tag in out:
        m = TAG_RE.match(tag)
        if m:
            try:
                a, b, c = (int(x) for x in m.group(1).split("."))
            except ValueError:
                continue  # 超长数字段超出 Python int 限制：忽略畸形 tag
            tags.append((a, b, c, tag))
    return sorted(tags, reverse=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bump", choices=["patch", "minor", "major"], default="patch")
    ap.add_argument("--version", default="")
    args = ap.parse_args()

    tags = release_tags()
    latest = tags[0] if tags else (0, 0, 0, "")

    if args.version:
        m = SEMVER_RE.match(args.version.strip())
        if not m:
            print(f"非法版本号（需为 X.Y.Z）：{args.version}", file=sys.stderr)
            return 2
        try:
            ver = tuple(int(x) for x in m.group(1).split("."))
        except ValueError:
            print(f"非法版本号（数值过大）：{args.version}", file=sys.stderr)
            return 2
        if ver <= (latest[0], latest[1], latest[2]):
            print(
                f"版本 {args.version} 未高于当前最新 v{latest[0]}.{latest[1]}.{latest[2]}，拒绝降级发布",
                file=sys.stderr,
            )
            return 3
    else:
        a, b, c = latest[0], latest[1], latest[2]
        if args.bump == "major":
            a, b, c = a + 1, 0, 0
        elif args.bump == "minor":
            b, c = b + 1, 0
        else:
            c += 1
        ver = (a, b, c)

    print(f"{ver[0]}.{ver[1]}.{ver[2]}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GitError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)
