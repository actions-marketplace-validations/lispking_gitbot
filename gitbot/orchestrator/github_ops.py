"""GitHub 操作：issue、评论、标签、分支与 PR。"""
from __future__ import annotations

import atexit
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import requests

from .safety import ROLE_AUTHORS, clean_commit_message, redact_secrets

API = "https://api.github.com"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_MAX_SLEEP = 30.0  # 尊重 Retry-After 但封顶，避免一次限流把 job 睡穿


class GithubAPIError(RuntimeError):
    """GitHub REST 非 2xx 响应。status 供调用方按状态码分流（如 merge 不可合并）。"""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _as_list(value: Any, endpoint: str) -> list[Any]:
    """校验响应形状：API 返回意外结构时按 ApiError 降级，而不是属性错误崩溃。"""
    if not isinstance(value, list):
        raise GithubAPIError(f"GitHub API {endpoint} 响应不是数组", 200)
    return value


def _as_dict(value: Any, endpoint: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GithubAPIError(f"GitHub API {endpoint} 响应不是对象", 200)
    return value


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


# 本地 .git/config 中可能执行外部程序或改写远端/过滤器的键：agent 篡改后必须清理
_UNSAFE_LOCAL_PREFIXES = (
    "alias.", "credential.", "diff.", "difftool.", "filter.", "gpg.",
    "include.", "includeif.", "merge.", "mergetool.", "protocol.",
)
_UNSAFE_LOCAL_KEYS = {
    "core.hookspath", "core.fsmonitor", "core.sshcommand", "core.askpass",
    "core.pager", "core.editor", "core.attributesfile", "core.excludesfile",
    "core.worktree", "commit.gpgsign", "tag.gpgsign", "commit.template",
    "sequence.editor",
}


def _is_unsafe_local_key(key: str) -> bool:
    low = key.lower()
    if low in _UNSAFE_LOCAL_KEYS or low.startswith(_UNSAFE_LOCAL_PREFIXES):
        return True
    if low.startswith("http.") and low.endswith(".extraheader"):
        return True
    return low.startswith("url.") and low.endswith((".insteadof", ".pushinsteadof"))


class Github:
    def __init__(self) -> None:
        self.token = os.environ.get("GITHUB_TOKEN", "")
        self.repo = os.environ.get("GITHUB_REPOSITORY", "")
        self.branch = os.environ.get("GITBOT_BASE_BRANCH") or "main"  # 空串也回退（cron 下可能为空）
        if not self.token or not self.repo:
            raise SystemExit("缺少 GITHUB_TOKEN 或 GITHUB_REPOSITORY（workflow 会自动注入）")
        # 连接复用：idle 路径每步十余次 API 调用，复用 TLS 连接省时延
        self._session = requests.Session()
        # 禁用 hooks 的空目录：进程内复用（0700 现建），退出时清理
        self._hooks_dir: str | None = None

    # ---------- REST ----------

    @staticmethod
    def _is_rate_limited(resp: requests.Response) -> bool:
        # GitHub 二级限流：429 之外还会以 403 + retry-after / ratelimit-remaining: 0 出现
        if resp.status_code == 429:
            return True
        return resp.status_code == 403 and (
            "retry-after" in {k.lower() for k in resp.headers}
            or resp.headers.get("x-ratelimit-remaining") == "0"
        )

    @staticmethod
    def _retry_after(
        resp: requests.Response, attempt: int, *, allow_server_error: bool = True
    ) -> float | None:
        """返回本次失败应等待的秒数；None 表示不重试。"""
        if Github._is_rate_limited(resp):
            return Github._header_wait(resp, attempt)
        if resp.status_code in RETRY_STATUS and allow_server_error:
            return Github._header_wait(resp, attempt)
        return None

    @staticmethod
    def _header_wait(resp: requests.Response, attempt: int) -> float:
        raw = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
        if raw:
            try:
                wait = float(raw)
                if math.isfinite(wait):
                    return min(max(wait, 0.0), RETRY_MAX_SLEEP)
            except (TypeError, ValueError):
                pass
        return float(2 ** attempt)

    def _req(self, method: str, path: str, *, raw: bool = False, **kw: Any) -> Any:
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise GithubAPIError("GitHub API path 必须是站内绝对路径（以 / 开头）", 0)
        url = f"{API}{path}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        extra_headers = kw.pop("headers", None)
        if extra_headers is not None:
            if not isinstance(extra_headers, dict):
                raise GithubAPIError("GitHub API headers 必须是对象", 0)
            headers.update(extra_headers)
        timeout = kw.pop("timeout", 30)
        # 非幂等请求（开单/评论/建 PR/合并）在 5xx 或断网后服务端可能已处理，
        # 盲目重放会产生重复评论/issue 或把已合并误判为冲突；只对明确的限流响应重试。
        unsafe = method.upper() in {"POST", "PUT"}
        for attempt in range(3):
            try:
                resp = self._session.request(method, url, headers=headers, timeout=timeout, **kw)
            except requests.RequestException as exc:
                if attempt < 2 and not unsafe:  # 网络抖动/超时：幂等请求退避重试
                    time.sleep(2 ** attempt)
                    continue
                raise GithubAPIError(f"GitHub API {method} {path} 网络错误: {exc}", 0) from exc
            if resp.status_code < 400:
                if raw:
                    return resp.text
                if not resp.content:
                    return None
                try:
                    return resp.json()
                except ValueError as exc:
                    raise GithubAPIError(
                        f"GitHub API {method} {path} 返回非法 JSON: {exc}", resp.status_code
                    ) from exc
            if attempt < 2:
                wait = self._retry_after(resp, attempt, allow_server_error=not unsafe)
                if wait is not None:
                    time.sleep(wait)
                    continue
            raise GithubAPIError(
                f"GitHub API {method} {path} -> {resp.status_code}: {resp.text[:500]}",
                resp.status_code,
            )
        raise GithubAPIError(f"GitHub API {method} {path} 重试耗尽", 0)

    def list_issues(self, labels: list[str] | None = None, state: str = "open") -> list[dict[str, Any]]:
        params: dict[str, Any] = {"state": state, "per_page": 100, "sort": "created", "direction": "asc"}
        if labels:
            params["labels"] = ",".join(labels)
        issues: list[dict[str, Any]] = []
        page = 1
        while True:
            params["page"] = page
            batch = _as_list(
                self._req("GET", f"/repos/{self.repo}/issues", params=params) or [],
                f"/repos/{self.repo}/issues",
            )
            issues.extend(i for i in batch if isinstance(i, dict) and "pull_request" not in i)
            if len(batch) < params["per_page"]:
                return issues
            page += 1

    def get_issue(self, number: int) -> dict[str, Any]:
        endpoint = f"/repos/{self.repo}/issues/{number}"
        return _as_dict(self._req("GET", endpoint), endpoint)

    def get_comments(self, number: int, since: str | None = None) -> list[dict[str, Any]]:
        """拉取 issue 评论；since（ISO 时间）给定时只拉该时间之后更新过的评论。"""
        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            params: dict[str, Any] = {"per_page": 100, "page": page}
            if since:
                params["since"] = since
            batch = _as_list(
                self._req(
                    "GET",
                    f"/repos/{self.repo}/issues/{number}/comments",
                    params=params,
                ) or [],
                f"/repos/{self.repo}/issues/{number}/comments",
            )
            comments.extend(c for c in batch if isinstance(c, dict))
            if len(batch) < 100:
                return comments
            page += 1

    def comment(self, number: int, body: str) -> None:
        self._req("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": redact_secrets(body)})

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        endpoint = f"/repos/{self.repo}/issues"
        data = _as_dict(
            self._req(
                "POST",
                endpoint,
                json={"title": redact_secrets(title), "body": redact_secrets(body), "labels": labels},
            ),
            endpoint,
        )
        num = _positive_int(data.get("number"))
        if num is None:
            raise GithubAPIError(f"GitHub API {endpoint} 响应缺少有效 issue 编号", 200)
        return num

    def add_labels(self, number: int, labels: list[str]) -> None:
        self._req("POST", f"/repos/{self.repo}/issues/{number}/labels", json={"labels": labels})

    def remove_label(self, number: int, label: str) -> None:
        try:
            self._req("DELETE", f"/repos/{self.repo}/issues/{number}/labels/{quote(label, safe='')}")
        except GithubAPIError as exc:
            if exc.status == 404:
                return  # 标签本就不在：幂等成功
            # 其余失败（5xx 重试耗尽/权限）留痕，不静默
            print(f"[gitbot] remove_label #{number} `{label}` 失败: {exc}")

    def close_issue(self, number: int, comment: str | None = None) -> None:
        if comment:
            self.comment(number, comment)
        self._req("PATCH", f"/repos/{self.repo}/issues/{number}", json={"state": "closed"})

    def create_pr(self, title: str, body: str, head: str, base: str) -> dict[str, Any]:
        endpoint = f"/repos/{self.repo}/pulls"
        data = _as_dict(
            self._req(
                "POST",
                endpoint,
                json={"title": redact_secrets(title), "body": redact_secrets(body), "head": head, "base": base},
            ),
            endpoint,
        )
        if _positive_int(data.get("number")) is None:
            raise GithubAPIError(f"GitHub API {endpoint} 响应缺少有效 PR 编号", 200)
        return data

    def find_pr(self, head: str, base: str, state: str = "open") -> dict[str, Any] | None:
        prs = _as_list(
            self._req(
                "GET",
                f"/repos/{self.repo}/pulls",
                params={"state": state, "head": head, "base": base},
            ) or [],
            f"/repos/{self.repo}/pulls",
        )
        for pr in prs:
            if isinstance(pr, dict) and _positive_int(pr.get("number")) is not None:
                return pr
        return None

    def get_pr_diff(self, number: int) -> str:
        """取 PR 完整统一 diff（合并前 diff 级评审用）；不在此截断，超长由评审方分片处理。

        走 _req 的重试/退避：瞬时 5xx/429 不再直接把 issue 送人工。
        """
        text = self._req(
            "GET",
            f"/repos/{self.repo}/pulls/{number}",
            raw=True,
            headers={"Accept": "application/vnd.github.v3.diff"},
            timeout=60,
        )
        return text or ""

    def merge_pr(self, number: int, commit_title: str | None = None) -> bool:
        payload: dict[str, Any] = {"merge_method": "squash"}
        if commit_title:
            # 显式定死 squash 主题（`PR 标题 (#{pr})`），安全网按倒数第二个 (#N) 归因才可依赖
            payload["commit_title"] = commit_title
        endpoint = f"/repos/{self.repo}/pulls/{number}/merge"
        try:
            data = self._req("PUT", endpoint, json=payload)
        except GithubAPIError as exc:
            # 真实 GitHub 不可合并（冲突/保护规则/校验失败）返回 405/409/422，
            # 语义是「未合并」供上层转修复循环，而不是让整轮运行崩掉
            if exc.status in {405, 409, 422}:
                return False
            raise
        return bool(_as_dict(data, endpoint).get("merged"))

    def list_open_prs(self) -> list[dict[str, Any]]:
        endpoint = f"/repos/{self.repo}/pulls"
        prs: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = _as_list(
                self._req(
                    "GET",
                    endpoint,
                    params={"state": "open", "per_page": 100, "page": page},
                ) or [],
                endpoint,
            )
            prs.extend(pr for pr in batch if isinstance(pr, dict))
            if len(batch) < 100:
                return prs
            page += 1

    def list_commits(self, ref: str, limit: int = 8) -> list[dict[str, Any]]:
        """基线分支最近提交（sha + 完整 message），合并后安全网定位肇事提交用。"""
        endpoint = f"/repos/{self.repo}/commits"
        data = _as_list(
            self._req("GET", endpoint, params={"sha": ref, "per_page": limit}) or [],
            endpoint,
        )
        commits: list[dict[str, Any]] = []
        for c in data:
            if not isinstance(c, dict):
                continue
            sha = c.get("sha")
            if not isinstance(sha, str) or not sha:
                continue
            commit = c.get("commit")
            message = commit.get("message", "") if isinstance(commit, dict) else ""
            commits.append({"sha": sha, "message": message if isinstance(message, str) else ""})
        return commits

    def revert_commit(self, sha: str) -> bool:
        """在基线分支回滚指定提交并推送；冲突/推送失败都还原现场并返回 False。"""
        self._fresh_askpass()  # push 前现做凭据：不给 agent 留篡改窗口
        proc = self._git("revert", "--no-edit", sha, check=False)
        if proc.returncode != 0:
            self._git("revert", "--abort", check=False)
            return False
        push = self._git("push", "origin", f"HEAD:{self.branch}", check=False)
        if push.returncode != 0:
            # 本地 revert 提交不得残留：否则后续状态提交会把它顺带推上主干，
            # 与「回滚失败」的报告矛盾（人工再 revert 就把坏代码放回来了）
            self._git("reset", "--hard", "HEAD~1", check=False)
            return False
        return True

    def get_ci_failures(self, ref: str) -> list[str]:
        """返回某 commit 上失败的检查名（check-runs + commit status），PR 自愈依据。

        conclusion=cancelled 只有在同 commit 上没有任何成功检查时才计为失败：同一 sha
        上并发触发的重复 run 会互相取消，已有绿检查时被取消的那条不代表 CI 真红。
        """
        failures: list[str] = []
        cancelled: list[str] = []
        saw_success = False
        checks_url = f"/repos/{self.repo}/commits/{ref}/check-runs"
        page = 1
        while True:
            runs = _as_dict(
                self._req(
                    "GET",
                    checks_url,
                    params={"per_page": 100, "page": page},
                ) or {},
                checks_url,
            )
            batch = _as_list(runs.get("check_runs") or [], checks_url)
            for run in batch:
                if not isinstance(run, dict) or run.get("status") != "completed":
                    continue
                conclusion = run.get("conclusion")
                name = run.get("name")
                label = str(name) if name else "unnamed-check"
                if conclusion == "success":
                    saw_success = True
                elif conclusion == "cancelled":
                    cancelled.append(label)
                elif conclusion in {"failure", "timed_out", "action_required"}:
                    failures.append(label)
            if len(batch) < 100:
                break
            page += 1
        if not saw_success:
            failures.extend(cancelled)
        status_url = f"/repos/{self.repo}/commits/{ref}/status"
        statuses = _as_dict(self._req("GET", status_url) or {}, status_url)
        for s in _as_list(statuses.get("statuses") or [], status_url):
            if isinstance(s, dict) and s.get("state") in {"failure", "error"}:
                context = s.get("context")
                failures.append(str(context) if context else "unnamed-status")
        return failures

    def get_ci_state(self, ref: str) -> str:
        """CI 总态：failing（有终态失败）/ pending（有未完成检查）/ passing。

        cancelled 只有在同 commit 上没有任何成功检查时才判 failing，避免并发取消的
        重复 run 把已转绿的 PR 永久判红；failure/timed_out/action_required 始终判红。
        """
        pending = False
        saw_failure = False
        saw_cancelled = False
        saw_success = False
        checks_url = f"/repos/{self.repo}/commits/{ref}/check-runs"
        page = 1
        while True:
            runs = _as_dict(
                self._req(
                    "GET",
                    checks_url,
                    params={"per_page": 100, "page": page},
                ) or {},
                checks_url,
            )
            batch = _as_list(runs.get("check_runs") or [], checks_url)
            for run in batch:
                if not isinstance(run, dict):
                    continue
                if run.get("status") != "completed":
                    pending = True
                    continue
                conclusion = run.get("conclusion")
                if conclusion == "success":
                    saw_success = True
                elif conclusion == "cancelled":
                    saw_cancelled = True
                elif conclusion in {"failure", "timed_out", "action_required"}:
                    saw_failure = True
            if len(batch) < 100:
                break
            page += 1
        status_url = f"/repos/{self.repo}/commits/{ref}/status"
        statuses = _as_dict(self._req("GET", status_url) or {}, status_url)
        for s in _as_list(statuses.get("statuses") or [], status_url):
            if not isinstance(s, dict):
                continue
            state = s.get("state")
            if state in {"failure", "error"}:
                saw_failure = True
            elif state == "pending":
                pending = True
            elif state == "success":
                saw_success = True
        if saw_failure:
            return "failing"
        if pending:
            return "pending"
        if saw_cancelled and not saw_success:
            return "failing"
        return "passing"

    def wait_for_ci(self, ref: str, timeout_seconds: int, interval: float = 25) -> str:
        """轮询 CI 直到终态或超时。返回 failing / passing / pending（超时未终态）。

        轮询间隔从 interval 秒起按 1.5 倍退避、上限 60 秒，600s 窗口的 API 调用减半；
        剩余时间不足一个间隔时睡到 deadline 再最终判定，不提前放弃等待。
        """
        deadline = time.time() + max(0, timeout_seconds)
        delay = max(1.0, float(interval))
        while True:
            state = self.get_ci_state(ref)
            if state != "pending":
                return state
            remaining = deadline - time.time()
            if remaining <= 0:
                return "pending"
            time.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 60.0)

    # ---------- git ----------

    def _hooks_path(self) -> str:
        """编排器禁用 hooks 的空目录：进程内复用（0700 现建，agent 无从预植）。

        之前每次 git 调用都 mkdtemp+rmtree，一次阶段同步多出十几个临时目录读写。
        """
        if not self._hooks_dir or not os.path.isdir(self._hooks_dir):
            self._hooks_dir = tempfile.mkdtemp(prefix="gitbot-nohooks-")
            atexit.register(shutil.rmtree, self._hooks_dir, True)
        return self._hooks_dir

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        # 每次调用都禁用 credential helper 与 fsmonitor：即使 .git/config 被 agent 植入
        # 外部命令，也不会在 push/commit 时随环境继承到推送凭据
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-c", f"core.hooksPath={self._hooks_path()}",
                    "-c", "credential.helper=",
                    "-c", "core.fsmonitor=false",
                    "-c", "commit.gpgsign=false",
                    *args,
                ],
                cwd=os.environ.get("GITHUB_WORKSPACE") or ".",
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"git {args[0] if args else '?'} 超时（300s）") from exc
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"git {args[0]} 失败（exit {proc.returncode}）: {proc.stderr.strip()[-1000:]}"
            )
        return proc

    @staticmethod
    def _server_host(server: str) -> str:
        """提取平台 host（去 scheme/path/端口），askpass 只对该 host 吐 token。"""
        parsed = urlparse(server if "://" in server else f"https://{server}")
        host = re.sub(r"[^A-Za-z0-9.:\-]", "", parsed.hostname or "")
        return host or "github.com"

    def _fresh_askpass(self) -> None:
        """push 前现做 askpass（0700）：不给 agent 留篡改窗口；脚本只对本平台 host 吐 token。"""
        old = getattr(self, "_askpass_dir", None)
        if old:
            shutil.rmtree(old, ignore_errors=True)  # 上一代即清，防 /tmp 膨胀
        server = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").strip().rstrip("/")
        host = self._server_host(server)
        askdir = tempfile.mkdtemp(prefix="gitbot-cred-")
        ask = Path(askdir) / "askpass.sh"
        ask.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  *[Uu]sername*) echo \"x-access-token\" ;;\n"
            "  *[Pp]assword*)\n"
            "    rest=${1#*://}\n"
            "    case \"$rest\" in\n"
            "      \"$1\") false ;;\n"
            "      *)\n"
            "        authority=${rest%%[/?#]*}\n"
            "        authority=${authority%%\\'*}\n"
            "        authority=${authority%%\\\"*}\n"
            "        authority=${authority%% *}\n"
            "        authority=${authority##*@}\n"
            "        case \"$authority\" in\n"
            f"          \"{host}\"|\"{host}\":*) echo \"${{GITBOT_GIT_TOKEN}}\" ;;\n"
            "          *) false ;;\n"
            "        esac ;;\n"
            "    esac ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        ask.chmod(0o700)
        os.environ["GITBOT_GIT_TOKEN"] = self.token
        os.environ["GIT_ASKPASS"] = str(ask)
        os.environ["GIT_TERMINAL_PROMPT"] = "0"
        self._askpass_dir = askdir  # 下次现做时清掉这一代
        atexit.register(shutil.rmtree, askdir, True)  # 进程退出清最后一代，不在 /tmp 留 askpass

    def _local_config_ok(self, server: str) -> bool:
        """一条 `git config --list --local` 校验身份/远端/禁改项是否仍符合预期。

        agent 阶段跑完后 .git/config 可能被改；一次列出即可判定是否需要重写，
        常规路径把 6 次 subprocess 降到 1 次，被改则整体重写（自愈）。
        """
        proc = self._git("config", "--list", "--local", check=False)
        if proc.returncode != 0:
            return False
        kv: dict[str, list[str]] = {}
        for line in proc.stdout.splitlines():
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            kv.setdefault(key.lower(), []).append(val)
        if kv.get("user.name") != ["gitbot[bot]"] or kv.get("user.email") != ["gitbot@users.noreply.github.com"]:
            return False
        if kv.get("remote.origin.url") != [f"{server}/{self.repo}.git"]:
            return False
        if "remote.origin.pushurl" in kv:
            return False
        return not any(_is_unsafe_local_key(k) for k in kv)

    def _scrub_local_config(self) -> None:
        """逐键清理本地 config 的危险项（外部命令/过滤/签名/包含配置）。"""
        proc = self._git("config", "--local", "--list", check=False)
        if proc.returncode != 0:
            return
        for line in proc.stdout.splitlines():
            key = line.split("=", 1)[0].strip()
            if key and _is_unsafe_local_key(key):
                self._git("config", "--local", "--unset-all", key, check=False)

    def configure_git(self) -> None:
        """配置 git 身份与推送凭据。

        凭据写入工作区外的 askpass 脚本（0700），并移除 checkout 注入的
        auth extraheader——.git/config 里不留 token，执行 agent 的命令读不到。
        """
        # 钉死推送目标（config 直写：无 origin 也不崩）；pushurl/insteadOf 是已知绕过面，一并清掉。
        # askpass 的 host 白名单是第二道防线：即使改写成功，token 也不出本平台
        server = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").strip().rstrip("/")
        if not self._local_config_ok(server):
            self._git("config", "--replace-all", "user.name", "gitbot[bot]")
            self._git("config", "--replace-all", "user.email", "gitbot@users.noreply.github.com")
            self._git("config", "--replace-all", "remote.origin.url", f"{server}/{self.repo}.git")
            self._git("config", "--unset-all", "remote.origin.pushurl", check=False)
            # 所有会执行外部命令/携带凭据的本地配置项一律清掉（含自定义 GHE host 的 extraheader）
            self._scrub_local_config()
        self._fresh_askpass()

    def _push_pending(self, ref: str) -> bool:
        """暂存区无新改动时，若本地领先远端（上次 push 失败留下提交）则补推。"""
        remote_ref = f"origin/{ref}"
        if self._git("rev-parse", "--verify", remote_ref, check=False).returncode != 0:
            return False
        proc = self._git("rev-list", "--count", f"{remote_ref}..HEAD", check=False)
        if proc.returncode != 0:
            return False
        try:
            ahead = int(proc.stdout.strip() or "0")
        except ValueError:
            return False
        if ahead <= 0:
            return False
        self._git("push", "origin", f"HEAD:{ref}")
        return True

    def commit_and_push(
        self,
        message: str,
        branch: str | None = None,
        paths: list[str] | None = None,
        role: str | None = None,
    ) -> bool:
        """提交并推送。paths 指定时只暂存这些路径（防止崩溃时 WIP 混入基线）。

        role 指定时提交以对应 bot 角色署名（author 署名 + Bot-Role 标记）；
        伪造署名/虚荣签名由 clean_commit_message 清除。
        """
        self._scrub_local_config()  # 暂存/提交前清掉可能执行外部命令的本地配置
        self._fresh_askpass()  # push 前现做凭据：不给 agent 留篡改窗口
        ref = branch or self.branch
        if paths is not None:
            base = os.environ.get("GITHUB_WORKSPACE") or "."
            self._git("reset", check=False)  # 清掉 agent 暂存的 WIP，只提交限定路径
            existing = [p for p in paths if os.path.exists(os.path.join(base, p))]
            if existing:
                self._git("add", "--", *existing)
        else:
            # :(exclude) 防止依赖式接入把 .gitbot-deps（action 检出目录）带进提交；
            # .run-cache 是 agent 任务文件/隔离 HOME，调用方漏配 .gitignore 时也不得入库
            self._git(
                "add",
                "-A",
                "--",
                ".",
                ":(exclude).gitbot-deps",
                ":(exclude).run-cache",
                ":(exclude)gitbot/.run-cache",
            )
        if self._git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return self._push_pending(ref)
        # git-skills 规范：多段 body 走 -F 提交；角色署名经 --author + Bot-Role 落实
        msg = clean_commit_message(message, role=role)
        msg_dir = tempfile.mkdtemp(prefix="gitbot-msg-")
        try:
            msg_file = Path(msg_dir) / "COMMIT_EDITMSG"
            msg_file.write_text(msg + "\n", encoding="utf-8")
            cmd = ["commit", "-F", str(msg_file)]
            if role:
                cmd += ["--author", ROLE_AUTHORS.get(role, ROLE_AUTHORS["orchestrator"])]
            self._git(*cmd)
        finally:
            shutil.rmtree(msg_dir, ignore_errors=True)  # 用完即清：防 /tmp 膨胀
        self._git("push", "origin", f"HEAD:{ref}")
        return True

    def discard_worktree(self) -> None:
        """丢弃工作区未提交改动与未跟踪文件（保留 .gitbot-deps 依赖目录）。

        质量门禁失败且 commit_wip_on_failure=false 时调用：否则残留的 WIP 会被
        后续 checkout 带到基线，甚至在下一次 commit_and_push 里混入提交。
        """
        self._git("reset", "--hard")
        self._git("clean", "-fd", "--", ".", ":(exclude).gitbot-deps")

    def ensure_branch(self, name: str) -> None:
        """切到功能分支；跨运行以 origin 上的远端分支为准恢复，不从基线重建。"""
        remote = f"origin/{name}"
        if self._git("rev-parse", "--verify", remote, check=False).returncode == 0:
            self._git("checkout", "-B", name, remote)
        else:
            self._git("checkout", "-B", name)

    def checkout_base(self, force: bool = False) -> None:
        """切回基线并同步远端；force=True 丢弃已跟踪文件的本地改动（崩溃恢复用）。"""
        if force:
            self._git("checkout", "-f", self.branch)
        else:
            self._git("checkout", self.branch)
        self._git("pull", "origin", self.branch)
