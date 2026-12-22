#!/usr/bin/env bash
# 兜底保存状态与文档（action.yml 与 .github/workflows/gitbot.yml 共用的唯一实现，勿在两处复制）。
# 环境变量：
#   GITBOT_GIT_TOKEN     必填：推送凭据（只写进临时 askpass，不进 .git/config）
#   GITBOT_BASE_BRANCH   必填：基线分支名
#   GITHUB_WORKSPACE     可选：工作区根目录（默认当前目录）
#   RUNNER_TEMP          可选：临时目录（默认 /tmp）
set -euo pipefail

: "${GITBOT_GIT_TOKEN:?缺少 GITBOT_GIT_TOKEN}"
: "${GITBOT_BASE_BRANCH:?缺少 GITBOT_BASE_BRANCH}"
RUNNER_TEMP="${RUNNER_TEMP:-/tmp}"
cd "${GITHUB_WORKSPACE:-$(pwd)}"

NOHOOKS=$(mktemp -d)   # 禁 hooks：agent 植入的 .git/hooks 不得在快照提交/推送时执行
git config user.name "gitbot[bot]"
git config user.email "gitbot@users.noreply.github.com"
printf '#!/bin/sh\ncase "$1" in\n  *[Uu]sername*) echo "x-access-token" ;;\n  *[Pp]assword*) echo "${GITBOT_GIT_TOKEN}" ;;\nesac\n' > "$RUNNER_TEMP/askpass.sh"
chmod 700 "$RUNNER_TEMP/askpass.sh"
export GIT_ASKPASS="$RUNNER_TEMP/askpass.sh"
# 快照抢救：无论 HEAD 在哪、工作区多脏，经 --detach worktree 把 state/docs 落回基线
rm -rf "$RUNNER_TEMP/snap"
git worktree prune 2>/dev/null || true
git fetch origin "$GITBOT_BASE_BRANCH"
git worktree add --detach "$RUNNER_TEMP/snap" "origin/$GITBOT_BASE_BRANCH"
# 镜像拷贝：先清目标再拷，防止已删除文件（如 corrupt 留证）在快照复活
rm -rf "$RUNNER_TEMP/snap/gitbot/state" "$RUNNER_TEMP/snap/gitbot/docs"
mkdir -p "$RUNNER_TEMP/snap/gitbot"
cp -R gitbot/state "$RUNNER_TEMP/snap/gitbot/" 2>/dev/null || true
cp -R gitbot/docs "$RUNNER_TEMP/snap/gitbot/" 2>/dev/null || true
rm -f "$RUNNER_TEMP/snap/gitbot/state"/state.json.corrupt-* 2>/dev/null || true
cd "$RUNNER_TEMP/snap"
git config user.name "gitbot[bot]"
git config user.email "gitbot@users.noreply.github.com"
git add -A -- . ':!.gitbot-deps' 2>/dev/null || true
if ! git diff --cached --quiet; then
  git -c core.hooksPath="$NOHOOKS" commit -m "chore: gitbot run snapshot [gitbot]"
  git -c core.hooksPath="$NOHOOKS" push origin "HEAD:refs/heads/$GITBOT_BASE_BRANCH" || {
    git fetch origin "$GITBOT_BASE_BRANCH" && git -c core.hooksPath="$NOHOOKS" rebase "origin/$GITBOT_BASE_BRANCH" &&
    git -c core.hooksPath="$NOHOOKS" push origin "HEAD:refs/heads/$GITBOT_BASE_BRANCH";
  }
fi