#!/usr/bin/env python3
"""按 Conventional Commits 生成 release 更新说明。

用法：
    python scripts/release_notes.py [--since TAG] [--repo OWNER/NAME]

从 `--since`（上一个 release tag，省略则取最近的 v* tag；都没有则全部历史）
到 HEAD 的提交，按类型分组输出 Markdown，供 `gh release create -F` 使用。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys

# 展示顺序与分组标题（组内保持时间序）
GROUPS = [
    ("feat", "✨ 新功能"),
    ("fix", "🐛 缺陷修复"),
    ("perf", "⚡ 性能优化"),
    ("refactor", "♻️ 重构"),
    ("test", "✅ 测试"),
    ("docs", "📄 文档"),
    ("ci", "🔧 CI"),
    ("chore", "🔨 杂项"),
]
SUBJECT_RE = re.compile(r"^(\w+)(\([A-Za-z0-9_\-/]+\))?!?:\s*(.+)$")
SEMVER_TAG_RE = re.compile(r"^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")


class GitError(RuntimeError):
    """git 子命令失败，主入口打印可读错误而不是抛 traceback。"""


def git(*args: str) -> str:
    res = subprocess.run(["git", *args], check=False, capture_output=True, text=True)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        raise GitError(f"git {' '.join(args)} 失败：{detail}")
    return res.stdout


def latest_tag() -> str | None:
    # 只认 vX.Y.Z 三段发布 tag；v1/v2 等浮动主版本 tag 不是发布边界
    out = git("tag", "--list", "v*", "--sort=-v:refname").split()
    for tag in out:
        if SEMVER_TAG_RE.match(tag):
            return tag
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=None, help="起始 tag（默认取最近 v* tag）")
    ap.add_argument("--repo", default=None, help="owner/name，用于生成对比链接")
    args = ap.parse_args()

    since = args.since or latest_tag()
    if since is not None:
        if since.startswith("-"):
            print(f"非法 --since 起始引用：{since}", file=sys.stderr)
            return 1
        git("rev-parse", "--verify", "--quiet", f"{since}^{{commit}}")
    rev_range = f"{since}..HEAD" if since else "HEAD"
    log = git("log", rev_range, "--pretty=format:%H%x09%s", "--reverse")
    commits = [line.split("\t", 1) for line in log.splitlines() if "\t" in line]

    if not commits:
        print("自上一 release 以来没有新提交。", file=sys.stderr)
        return 1

    grouped: dict[str, list[tuple[str, str]]] = {k: [] for k, _ in GROUPS}
    other: list[tuple[str, str]] = []
    for sha, subject in commits:
        m = SUBJECT_RE.match(subject)
        bucket = m.group(1).lower() if m else ""
        entry = (subject, sha[:7])
        if bucket in grouped:
            grouped[bucket].append(entry)
        else:
            other.append(entry)

    lines: list[str] = []
    for key, title in GROUPS:
        items = grouped[key]
        if not items:
            continue
        lines.append(f"## {title}")
        lines.append("")
        for subject, short in items:
            lines.append(f"- {subject} ({short})")
        lines.append("")
    if other:
        lines.append("## 其他")
        lines.append("")
        for subject, short in other:
            lines.append(f"- {subject} ({short})")
        lines.append("")

    if args.repo and since:
        lines.append(
            f"**完整变更**：https://github.com/{args.repo}/compare/{since}...HEAD"
        )
    print("\n".join(lines).strip())
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GitError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)
