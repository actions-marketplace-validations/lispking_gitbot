"""GitHub 操作：issue、评论、标签、分支与 PR。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import requests

from .safety import ROLE_AUTHORS, clean_commit_message, redact_secrets

API = "https://api.github.com"
RETRY_STATUS = {429, 500, 502, 503, 504}

# 编排器所有 git 操作禁用 hooks：agent 在工作区植入 .git/hooks 也劫持不到 commit/push。
# 目录每次现建（0700）：agent 无从预植 hooks 进去
def _no_hooks_dir() -> str:
    return tempfile.mkdtemp(prefix="gitbot-nohooks-")


class GithubAPIError(RuntimeError):
    """GitHub REST 非 2xx 响应。status 供调用方按状态码分流（如 merge 不可合并）。"""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class Github:
    def __init__(self) -> None:
        self.token = os.environ.get("GITHUB_TOKEN", "")
        self.repo = os.environ.get("GITHUB_REPOSITORY", "")
        self.branch = os.environ.get("GITBOT_BASE_BRANCH") or "main"  # 空串也回退（cron 下可能为空）
        if not self.token or not self.repo:
            raise SystemExit("缺少 GITHUB_TOKEN 或 GITHUB_REPOSITORY（workflow 会自动注入）")

    # ---------- REST ----------

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        url = path if path.startswith("http") else f"{API}{path}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        for attempt in range(3):
            resp = requests.request(method, url, headers=headers, timeout=30, **kw)
            if resp.status_code < 400:
                return resp.json() if resp.content else None
            if resp.status_code in RETRY_STATUS and attempt < 2:
                time.sleep(2 ** attempt)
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
            batch = self._req("GET", f"/repos/{self.repo}/issues", params=params) or []
            issues.extend(i for i in batch if "pull_request" not in i)
            if len(batch) < params["per_page"]:
                return issues
            page += 1

    def get_issue(self, number: int) -> dict[str, Any]:
        return self._req("GET", f"/repos/{self.repo}/issues/{number}")

    def get_comments(self, number: int) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self._req(
                "GET",
                f"/repos/{self.repo}/issues/{number}/comments",
                params={"per_page": 100, "page": page},
            )
            comments.extend(batch)
            if len(batch) < 100:
                return comments
            page += 1

    def comment(self, number: int, body: str) -> None:
        self._req("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": redact_secrets(body)})

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        data = self._req(
            "POST",
            f"/repos/{self.repo}/issues",
            json={"title": redact_secrets(title), "body": redact_secrets(body), "labels": labels},
        )
        return int(data["number"])

    def add_labels(self, number: int, labels: list[str]) -> None:
        self._req("POST", f"/repos/{self.repo}/issues/{number}/labels", json={"labels": labels})

    def remove_label(self, number: int, label: str) -> None:
        try:
            self._req("DELETE", f"/repos/{self.repo}/issues/{number}/labels/{label}")
        except RuntimeError:
            pass

    def close_issue(self, number: int, comment: str | None = None) -> None:
        if comment:
            self.comment(number, comment)
        self._req("PATCH", f"/repos/{self.repo}/issues/{number}", json={"state": "closed"})

    def create_pr(self, title: str, body: str, head: str, base: str) -> dict[str, Any]:
        return self._req(
            "POST",
            f"/repos/{self.repo}/pulls",
            json={"title": redact_secrets(title), "body": redact_secrets(body), "head": head, "base": base},
        )

    def find_pr(self, head: str, base: str, state: str = "open") -> dict[str, Any] | None:
        prs = self._req(
            "GET",
            f"/repos/{self.repo}/pulls",
            params={"state": state, "head": head, "base": base},
        )
        return prs[0] if prs else None

    def get_pr_diff(self, number: int, max_chars: int = 20000) -> str:
        """取 PR 的统一 diff（合并前 diff 级评审用），超长截断。"""
        resp = requests.get(
            f"{API}/repos/{self.repo}/pulls/{number}",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github.v3.diff",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30,
        )
        if resp.status_code >= 400:
            raise GithubAPIError(
                f"GitHub API GET /pulls/{number}.diff -> {resp.status_code}: {resp.text[:300]}",
                resp.status_code,
            )
        text = resp.text or ""
        if len(text) > max_chars:
            text = text[:max_chars] + "\n…（diff 超长已截断）"
        return text

    def merge_pr(self, number: int, commit_title: str | None = None) -> bool:
        payload: dict[str, Any] = {"merge_method": "squash"}
        if commit_title:
            # 显式定死 squash 主题（`PR 标题 (#{pr})`），安全网按倒数第二个 (#N) 归因才可依赖
            payload["commit_title"] = commit_title
        try:
            data = self._req(
                "PUT",
                f"/repos/{self.repo}/pulls/{number}/merge",
                json=payload,
            )
        except GithubAPIError as exc:
            # 真实 GitHub 不可合并（冲突/保护规则/校验失败）返回 405/409/422，
            # 语义是「未合并」供上层转修复循环，而不是让整轮运行崩掉
            if exc.status in {405, 409, 422}:
                return False
            raise
        return bool((data or {}).get("merged"))

    def list_open_prs(self) -> list[dict[str, Any]]:
        return self._req("GET", f"/repos/{self.repo}/pulls", params={"state": "open", "per_page": 50})

    def list_commits(self, ref: str, limit: int = 8) -> list[dict[str, Any]]:
        """基线分支最近提交（sha + 完整 message），合并后安全网定位肇事提交用。"""
        data = self._req("GET", f"/repos/{self.repo}/commits", params={"sha": ref, "per_page": limit}) or []
        return [
            {"sha": c.get("sha", ""), "message": (c.get("commit") or {}).get("message", "")}
            for c in data
        ]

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
        """返回某 commit 上失败的检查名（check-runs + commit status），PR 自愈依据。"""
        failures: list[str] = []
        page = 1
        while True:
            runs = self._req(
                "GET",
                f"/repos/{self.repo}/commits/{ref}/check-runs",
                params={"per_page": 100, "page": page},
            ) or {}
            batch = runs.get("check_runs", [])
            for run in batch:
                if run.get("status") == "completed" and run.get("conclusion") in {
                    "failure", "timed_out", "cancelled", "action_required",
                }:
                    failures.append(run.get("name", "unnamed-check"))
            if len(batch) < 100:
                break
            page += 1
        statuses = self._req("GET", f"/repos/{self.repo}/commits/{ref}/status") or {}
        for s in statuses.get("statuses", []):
            if s.get("state") in {"failure", "error"}:
                failures.append(s.get("context", "unnamed-status"))
        return failures

    def get_ci_state(self, ref: str) -> str:
        """CI 总态：failing（有终态失败）/ pending（有未完成检查）/ passing。"""
        pending = False
        page = 1
        while True:
            runs = self._req(
                "GET",
                f"/repos/{self.repo}/commits/{ref}/check-runs",
                params={"per_page": 100, "page": page},
            ) or {}
            batch = runs.get("check_runs", [])
            for run in batch:
                if run.get("status") != "completed":
                    pending = True
                elif run.get("conclusion") in {"failure", "timed_out", "cancelled", "action_required"}:
                    return "failing"
            if len(batch) < 100:
                break
            page += 1
        statuses = self._req("GET", f"/repos/{self.repo}/commits/{ref}/status") or {}
        for s in statuses.get("statuses", []):
            if s.get("state") in {"failure", "error"}:
                return "failing"
            if s.get("state") == "pending":
                pending = True
        return "pending" if pending else "passing"

    def wait_for_ci(self, ref: str, timeout_seconds: int, interval: int = 25) -> str:
        """轮询 CI 直到终态或超时。返回 failing / passing / pending（超时未终态）。"""
        deadline = time.time() + max(0, timeout_seconds)
        while True:
            state = self.get_ci_state(ref)
            if state != "pending":
                return state
            if time.time() + interval > deadline:
                return "pending"
            time.sleep(interval)

    # ---------- git ----------

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        hooks_dir = _no_hooks_dir()  # 每次现建（0700）：agent 无从预植 hooks
        try:
            proc = subprocess.run(
                ["git", "-c", f"core.hooksPath={hooks_dir}", *args],
                cwd=os.environ.get("GITHUB_WORKSPACE", "."),
                capture_output=True,
                text=True, check=False)
        finally:
            shutil.rmtree(hooks_dir, ignore_errors=True)  # 用完即清：否则 /tmp 每轮膨胀上百目录
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"git {args[0]} 失败（exit {proc.returncode}）: {proc.stderr.strip()[-1000:]}"
            )
        return proc

    def _fresh_askpass(self) -> None:
        """push 前现做 askpass（0700）：不给 agent 留篡改窗口；脚本只对本平台 host 吐 token。"""
        old = getattr(self, "_askpass_dir", None)
        if old:
            shutil.rmtree(old, ignore_errors=True)  # 上一代即清，防 /tmp 膨胀
        server = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
        host = re.sub(r"[^A-Za-z0-9.:\-]", "", server.split("//", 1)[-1])
        askdir = tempfile.mkdtemp(prefix="gitbot-cred-")
        ask = Path(askdir) / "askpass.sh"
        ask.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  *[Uu]sername*) echo \"x-access-token\" ;;\n"
            "  *[Pp]assword*)\n"
            f"    case \"$1\" in\n"
            f"      *{host}*) echo \"${{GITBOT_GIT_TOKEN}}\" ;;\n"
            "      *) exit 1 ;;\n"
            "    esac ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        ask.chmod(0o700)
        os.environ["GITBOT_GIT_TOKEN"] = self.token
        os.environ["GIT_ASKPASS"] = str(ask)
        os.environ["GIT_TERMINAL_PROMPT"] = "0"
        self._askpass_dir = askdir  # 下次现做时清掉这一代

    def configure_git(self) -> None:
        """配置 git 身份与推送凭据。

        凭据写入工作区外的 askpass 脚本（0700），并移除 checkout 注入的
        auth extraheader——.git/config 里不留 token，执行 agent 的命令读不到。
        """
        self._git("config", "user.name", "gitbot[bot]")
        self._git("config", "user.email", "gitbot@users.noreply.github.com")
        self._git("config", "--unset-all", "http.https://github.com/.extraheader", check=False)
        # 钉死推送目标（config 直写：无 origin 也不崩）；pushurl/insteadOf 是已知绕过面，一并清掉。
        # askpass 的 host 白名单是第二道防线：即使改写成功，token 也不出本平台
        server = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
        self._git("config", "remote.origin.url", f"{server}/{self.repo}.git")
        self._git("config", "--unset-all", "remote.origin.pushurl", check=False)
        self._git("config", "--local", "--unset-regexp", r"^url\..*\.insteadof$", check=False)
        self._fresh_askpass()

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
        self._fresh_askpass()  # push 前现做凭据：不给 agent 留篡改窗口
        if paths:
            base = os.environ.get("GITHUB_WORKSPACE", ".")
            self._git("reset", check=False)  # 清掉 agent 暂存的 WIP，只提交限定路径
            existing = [p for p in paths if os.path.exists(os.path.join(base, p))]
            if existing:
                self._git("add", "--", *existing)
        else:
            # :(exclude) 防止依赖式接入时把 .gitbot-deps（action 检出目录）带进提交
            self._git("add", "-A", "--", ".", ":(exclude).gitbot-deps")
        if self._git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return False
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
        ref = branch or self.branch
        self._git("push", "origin", f"HEAD:{ref}")
        return True

    def ensure_branch(self, name: str) -> None:
        """切到功能分支；跨运行以 origin 上的远端分支为准恢复，不从基线重建。"""
        remote = f"origin/{name}"
        if self._git("rev-parse", "--verify", remote, check=False).returncode == 0:
            self._git("checkout", "-B", name, remote)
        else:
            self._git("checkout", "-B", name)

    def checkout_base(self) -> None:
        self._git("checkout", self.branch)
        self._git("pull", "origin", self.branch)
