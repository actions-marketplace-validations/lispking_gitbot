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
ASKPASS_DIR=$(mktemp -d)  # 私有 askpass 目录：不复用可被 agent 预植符号链接的固定路径
cleanup() { rm -rf "$NOHOOKS" "$ASKPASS_DIR"; }
trap cleanup EXIT
# 通过 GIT_CONFIG_* 环境变量对脚本内所有 git 子命令（含 worktree add / fetch）生效；
# 同时禁用 credential helper 与 fsmonitor，防本地配置里的外部命令继承 GITBOT_GIT_TOKEN
export GIT_CONFIG_COUNT=4
export GIT_CONFIG_KEY_0=core.hooksPath
export GIT_CONFIG_VALUE_0="$NOHOOKS"
export GIT_CONFIG_KEY_1=credential.helper
export GIT_CONFIG_VALUE_1=
export GIT_CONFIG_KEY_2=core.fsmonitor
export GIT_CONFIG_VALUE_2=false
export GIT_CONFIG_KEY_3=commit.gpgsign
export GIT_CONFIG_VALUE_3=false
git config --replace-all user.name "gitbot[bot]"
git config --replace-all user.email "gitbot@users.noreply.github.com"

# 凭据只对本平台 host 吐出（防 agent 改写 remote 指向外域把 token 骗走）
SERVER_URL="${GITHUB_SERVER_URL:-https://github.com}"
SERVER_URL="${SERVER_URL%/}"
SERVER_HOST=$(printf '%s' "$SERVER_URL" \
  | sed -E 's#^[A-Za-z][A-Za-z0-9+.-]*://##; s#/.*$##' | tr -cd 'A-Za-z0-9.:-')
if [ -z "$SERVER_HOST" ]; then SERVER_HOST="github.com"; fi
ASKPASS="$ASKPASS_DIR/askpass.sh"
cat > "$ASKPASS" <<EOF
#!/bin/sh
HOST="$SERVER_HOST"
case "\$1" in
  *[Uu]sername*) echo "x-access-token" ;;
  *[Pp]assword*)
    rest=\${1#*://}
    case "\$rest" in
      "\$1") false ;;
      *)
        authority=\${rest%%[/?#]*}
        authority=\${authority%%\'*}
        authority=\${authority%%\"*}
        authority=\${authority%% *}
        authority=\${authority##*@}
        case "\$authority" in
          "\$HOST"|"\$HOST":*) echo "\${GITBOT_GIT_TOKEN}" ;;
          *) false ;;
        esac ;;
    esac ;;
esac
EOF
chmod 700 "$ASKPASS"
export GIT_ASKPASS="$ASKPASS"

# 钉死推送远端为当前仓库（与编排器 configure_git 同语义，防 .git/config 被改写）
if [ -n "${GITHUB_REPOSITORY:-}" ]; then
  git config --replace-all remote.origin.url "${SERVER_URL}/${GITHUB_REPOSITORY}.git"
  git config --unset-all remote.origin.pushurl 2>/dev/null || true
fi
git config --unset-all credential.helper 2>/dev/null || true
# 本地 config 的过滤器/签名/包含配置可能让 git add/commit 执行 agent 植入的命令并读取 token，逐键清理
while IFS= read -r _line; do
  [ -n "$_line" ] || continue
  _key="${_line%%=*}"
  _low=$(printf '%s' "$_key" | tr '[:upper:]' '[:lower:]')
  case "$_low" in
    alias.*|credential.*|diff.*|difftool.*|filter.*|gpg.*|include.*|includeif.*|merge.*|mergetool.*|protocol.*|core.hookspath|core.fsmonitor|core.sshcommand|core.askpass|core.pager|core.editor|core.attributesfile|core.excludesfile|core.worktree|commit.gpgsign|tag.gpgsign|commit.template|sequence.editor|http.*.extraheader|url.*.insteadof|url.*.pushinsteadof)
      git config --local --unset-all "$_key" 2>/dev/null || true ;;
  esac
done < <(git config --local --list 2>/dev/null || true)

# 快照抢救：无论 HEAD 在哪、工作区多脏，经 --detach worktree 把 state/docs 落回基线
rm -rf "$RUNNER_TEMP/snap"
git worktree prune 2>/dev/null || true
git fetch origin "$GITBOT_BASE_BRANCH"
git worktree add --detach "$RUNNER_TEMP/snap" "origin/$GITBOT_BASE_BRANCH"
# 镜像拷贝：先清目标再拷，防止已删除文件（如 corrupt 留证）在快照复活；
# 拒绝跟随 agent 植入的符号链接（否则可能把工作区外文件拷进快照并推送，或误删目标目录）
if [ -L gitbot ] || { [ -e gitbot ] && [ ! -d gitbot ]; }; then
  echo "[gitbot] 跳过状态镜像：gitbot 已被替换为符号链接或非目录" >&2
else
  mkdir -p "$RUNNER_TEMP/snap/gitbot"
  if [ -L gitbot/state ] || { [ -e gitbot/state ] && [ ! -d gitbot/state ]; }; then
    echo "[gitbot] 跳过状态镜像：gitbot/state 是符号链接或非目录" >&2
  else
    rm -rf "$RUNNER_TEMP/snap/gitbot/state"
    if [ -d gitbot/state ]; then cp -RP gitbot/state "$RUNNER_TEMP/snap/gitbot/" 2>/dev/null || true; fi
  fi
  if [ -L gitbot/docs ] || { [ -e gitbot/docs ] && [ ! -d gitbot/docs ]; }; then
    echo "[gitbot] 跳过状态镜像：gitbot/docs 是符号链接或非目录" >&2
  else
    rm -rf "$RUNNER_TEMP/snap/gitbot/docs"
    if [ -d gitbot/docs ]; then cp -RP gitbot/docs "$RUNNER_TEMP/snap/gitbot/" 2>/dev/null || true; fi
  fi
  if [ -d "$RUNNER_TEMP/snap/gitbot/state" ] && [ ! -L "$RUNNER_TEMP/snap/gitbot/state" ]; then
    rm -f "$RUNNER_TEMP/snap/gitbot/state"/state.json.corrupt-* 2>/dev/null || true
  fi
fi
cd "$RUNNER_TEMP/snap"
git config --replace-all user.name "gitbot[bot]"
git config --replace-all user.email "gitbot@users.noreply.github.com"
git add -A -- . ':!.gitbot-deps' 2>/dev/null || true
if ! git diff --cached --quiet; then
  git -c core.hooksPath="$NOHOOKS" commit -m "chore: gitbot run snapshot [gitbot]"
  git -c core.hooksPath="$NOHOOKS" push origin "HEAD:refs/heads/$GITBOT_BASE_BRANCH" || {
    git fetch origin "$GITBOT_BASE_BRANCH" && git -c core.hooksPath="$NOHOOKS" rebase "origin/$GITBOT_BASE_BRANCH" &&
    git -c core.hooksPath="$NOHOOKS" push origin "HEAD:refs/heads/$GITBOT_BASE_BRANCH";
  }
fi