"""真实 git 操作：跨运行分支恢复、提交排除、凭据不进 .git/config。"""
import os
import subprocess
from pathlib import Path

import pytest

from gitbot.orchestrator.github_ops import Github, GithubAPIError


def _git(cwd: Path, *args: str, check: bool = True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def _mk_repo_with_origin(tmp_path: Path, monkeypatch) -> tuple[Path, Github]:
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    bare.mkdir()
    work.mkdir()
    subprocess.run(["git", "init", "--bare", str(bare)], capture_output=True, check=True)
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "t@t")
    _git(work, "config", "user.name", "t")
    _git(work, "remote", "add", "origin", str(bare))
    monkeypatch.setenv("GITHUB_WORKSPACE", str(work))  # 用 monkeypatch：测试结束自动还原，不跨测试泄漏
    gh = Github()
    gh.repo = "local/x"
    gh.branch = "main"
    gh.token = "t"
    return work, gh


def test_ensure_branch_restores_remote_across_runs(tmp_path, monkeypatch):
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "gitbot/issue-7")
    (work / "impl.py").write_text("已实施")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "impl")
    _git(work, "push", "origin", "gitbot/issue-7")
    _git(work, "checkout", "main")
    _git(work, "branch", "-D", "gitbot/issue-7")  # 模拟新 clone：仅远端分支

    gh.ensure_branch("gitbot/issue-7")
    assert (work / "impl.py").exists()  # 恢复的是含实施代码的远端分支
    (work / "test.py").write_text("t")
    assert gh.commit_and_push("test", "gitbot/issue-7") is True  # 快进续推


def test_commit_paths_excludes_dependency_dir_and_wip(tmp_path, monkeypatch):
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")

    (work / "gitbot" / "state").mkdir(parents=True)
    (work / "gitbot" / "state" / "state.json").write_text("{}")
    (work / "wip_code.py").write_text("半成品")
    assert gh.commit_and_push("chore: state", paths=["gitbot/state", "gitbot/docs"]) is True
    files = _git(work, "show", "--name-only", "--format=", "HEAD").stdout
    assert "state.json" in files and "wip_code.py" not in files

    # 裸 add 也排除 .gitbot-deps（依赖式接入的检出目录）
    (work / ".gitbot-deps").mkdir()
    (work / ".gitbot-deps" / "junk.md").write_text("junk")
    (work / "feature.py").write_text("f")
    assert gh.commit_and_push("feat: x", branch="gitbot/issue-8") is True
    files2 = _git(work, "show", "--name-only", "--format=", "HEAD").stdout
    assert "feature.py" in files2 and "gitbot-deps" not in files2


def test_commit_excludes_run_cache_even_without_gitignore(tmp_path, monkeypatch):
    """调用方仓库漏配 .gitignore 时，裸 add 也不得把 run-cache（任务文件/HOME）带进提交。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")
    cache = work / "gitbot" / ".run-cache" / "codex-home"
    cache.mkdir(parents=True)
    (cache / "task.md").write_text("prompt")
    (work / ".run-cache").mkdir()
    (work / ".run-cache" / "tmp.md").write_text("tmp")
    (work / "feature.py").write_text("f")
    assert gh.commit_and_push("feat: x", branch="gitbot/issue-8") is True
    files = _git(work, "show", "--name-only", "--format=", "HEAD").stdout
    assert "feature.py" in files
    assert "task.md" not in files and "tmp.md" not in files, "run-cache 不得入库"


def test_configure_git_keeps_token_out_of_git_config(tmp_path, monkeypatch):
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")

    gh.token = "secret-token-xyz"  # 用可辨识 token 验证不落盘
    gh.configure_git()
    cfg = (work / ".git" / "config").read_text()
    assert "x-access-token" not in cfg  # token 不进仓库配置
    assert "extraheader" not in cfg
    assert os.environ.get("GIT_ASKPASS", "").endswith("askpass.sh")
    ask = Path(os.environ["GIT_ASKPASS"])
    assert oct(ask.stat().st_mode)[-3:] == "700"
    content = ask.read_text()
    assert "GITBOT_GIT_TOKEN" in content
    assert "secret-token-xyz" not in content, "askpass 不得含字面 token"
    assert os.environ.get("GITBOT_GIT_TOKEN") == gh.token

    _git(work, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    _git(work, "push", "origin", "main")  # askpass 可用（本地路径 remote 不需凭据，仅验证不报错）


def test_commit_is_role_signed(tmp_path, monkeypatch):
    """真实 git 提交：author 署名为角色，消息带 Bot-Role 标记。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")

    (work / "feature.py").write_text("f")
    gh.commit_and_push(
        "feat: add feature\n\nWhy here.\n\nHow here.\n\nRelates to #7",
        branch="gitbot/issue-7",
        role="developer",
    )
    author = _git(work, "log", "-1", "--format=%an").stdout.strip()
    body = _git(work, "log", "-1", "--format=%B").stdout
    assert author == "GitBot Developer"
    assert "Bot-Role: developer" in body
    assert "Co-Authored-By" not in body


def test_paths_commit_discards_staged_wip(tmp_path, monkeypatch):
    """限定路径提交前清暂存区：agent 暂存的 WIP 不得混入。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")

    (work / "gitbot" / "state").mkdir(parents=True)
    (work / "gitbot" / "state" / "state.json").write_text("{}")
    (work / "wip_code.py").write_text("半成品")
    _git(work, "add", "wip_code.py")  # agent 把 WIP 暂存了
    assert gh.commit_and_push("chore: state", paths=["gitbot/state", "gitbot/docs"]) is True
    files = _git(work, "show", "--name-only", "--format=", "HEAD").stdout
    assert "state.json" in files and "wip_code.py" not in files
    staged = _git(work, "diff", "--cached", "--name-only").stdout
    assert "wip_code.py" not in staged, "暂存区应被清理"


def test_checkout_base_force_discards_conflicting_wip(tmp_path, monkeypatch):
    """崩溃恢复：功能分支已有提交且脏文件阻塞普通 checkout 时，force=True 须能切回基线。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "gitbot/issue-7")
    (work / "base.txt").write_text("branch change")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "impl")
    _git(work, "push", "origin", "gitbot/issue-7")
    (work / "base.txt").write_text("dirty wip")  # 未提交 WIP，阻塞普通 checkout
    with pytest.raises(RuntimeError):
        gh.checkout_base()
    gh.checkout_base(force=True)
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert (work / "base.txt").read_text() == "base"


def test_merge_pr_returns_false_on_not_mergeable_status(tmp_path, monkeypatch):
    """真实 GitHub 语义：不可合并返回 405/409/422，merge_pr 须返回 False 而非抛崩整轮。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    from gitbot.orchestrator.github_ops import GithubAPIError

    def raise_not_mergeable(method, path, **kw):
        raise GithubAPIError(f"GitHub API {method} {path} -> 405: Pull Request is not mergeable", 405)

    gh._req = raise_not_mergeable
    assert gh.merge_pr(3) is False

    def raise_conflict(method, path, **kw):
        raise GithubAPIError("-> 409: Conflict", 409)

    gh._req = raise_conflict
    assert gh.merge_pr(3) is False


def test_merge_pr_still_raises_on_server_errors(tmp_path, monkeypatch):
    """服务端/鉴权类错误不能被吞成'未合并'，须继续抛出让上层显式处理。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    from gitbot.orchestrator.github_ops import GithubAPIError

    def raise_server(method, path, **kw):
        raise GithubAPIError("-> 500: boom", 500)

    gh._req = raise_server
    try:
        gh.merge_pr(3)
    except GithubAPIError as exc:
        assert exc.status == 500
    else:
        raise AssertionError("500 应继续抛出")


def test_get_ci_failures_paginates_check_runs(tmp_path, monkeypatch):
    """check-runs 超过一页时不得漏掉后续页的失败项（合并门假绿防线）。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    pages = {
        1: {"check_runs": [{"status": "completed", "conclusion": "failure", "name": "ci/a"}] + [
            {"status": "completed", "conclusion": "success", "name": f"ok/{i}"} for i in range(99)
        ]},
        2: {"check_runs": [{"status": "completed", "conclusion": "timed_out", "name": "ci/b"}]},
    }
    calls = []

    def fake_req(method, path, **kw):
        calls.append((method, path, kw.get("params") or {}))
        if path.endswith("/check-runs"):
            return pages.get((kw.get("params") or {}).get("page"), {"check_runs": []})
        return {}

    gh._req = fake_req
    failures = gh.get_ci_failures("sha1")
    assert "ci/a" in failures and "ci/b" in failures
    assert any(p.get("page") == 2 for _, path, p in calls if path.endswith("/check-runs"))


def test_get_ci_state_and_wait_for_ci(tmp_path, monkeypatch):
    """CI 总态：有未完成= pending、有终态失败= failing、全绿= passing。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)

    def fake_req(method, path, **kw):
        if path.endswith("/check-runs"):
            return {"check_runs": fake_req.runs}
        return {"statuses": []}

    gh._req = fake_req
    fake_req.runs = [
        {"status": "completed", "conclusion": "success", "name": "a"},
        {"status": "in_progress", "name": "b"},
    ]
    assert gh.get_ci_state("s") == "pending"
    assert gh.wait_for_ci("s", timeout_seconds=0) == "pending"

    fake_req.runs = [{"status": "completed", "conclusion": "failure", "name": "a"}]
    assert gh.get_ci_state("s") == "failing"

    fake_req.runs = [{"status": "completed", "conclusion": "success", "name": "a"}]
    assert gh.get_ci_state("s") == "passing"
    assert gh.wait_for_ci("s", timeout_seconds=0) == "passing"


def test_cancelled_check_only_fails_without_any_success(tmp_path, monkeypatch):
    """并发取消（push+PR 同 sha 双触发）留下 cancelled 时：有绿检查即放行，独苗 cancelled 仍判红。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)

    def fake_req(method, path, **kw):
        if path.endswith("/check-runs"):
            return {"check_runs": fake_req.runs}
        return {"statuses": []}

    gh._req = fake_req
    fake_req.runs = [
        {"status": "completed", "conclusion": "cancelled", "name": "ci/push"},
        {"status": "completed", "conclusion": "success", "name": "ci/pr"},
    ]
    assert gh.get_ci_state("s") == "passing"
    assert gh.get_ci_failures("s") == []

    fake_req.runs = [{"status": "completed", "conclusion": "cancelled", "name": "ci/push"}]
    assert gh.get_ci_state("s") == "failing"
    assert gh.get_ci_failures("s") == ["ci/push"]

    fake_req.runs = [{"status": "completed", "conclusion": "action_required", "name": "ci/gate"}]
    assert gh.get_ci_state("s") == "failing"
    assert gh.get_ci_failures("s") == ["ci/gate"]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_wait_for_ci_backs_off_to_cut_api_polls(tmp_path, monkeypatch):
    """轮询间隔逐步退避：600s 窗口不再每 25s 打一轮同样的请求。"""
    from gitbot.orchestrator import github_ops

    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    clock = _FakeClock()
    monkeypatch.setattr(github_ops, "time", clock)
    calls: list[str] = []

    def fake_state(ref: str) -> str:
        calls.append(ref)
        return "passing" if len(calls) == 4 else "pending"

    monkeypatch.setattr(gh, "get_ci_state", fake_state)
    assert gh.wait_for_ci("sha", timeout_seconds=600) == "passing"
    assert len(calls) == 4
    assert clock.sleeps == [25.0, 37.5, 56.25], "间隔应递增退避"
    assert sum(clock.sleeps) < 600


def test_wait_for_ci_sleeps_to_deadline_and_returns_pending(tmp_path, monkeypatch):
    """剩余时间不足一个间隔时睡到 deadline 再判定，不提前放弃等待。"""
    from gitbot.orchestrator import github_ops

    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    clock = _FakeClock()
    monkeypatch.setattr(github_ops, "time", clock)
    calls: list[str] = []
    monkeypatch.setattr(gh, "get_ci_state", lambda ref: calls.append(ref) or "pending")
    assert gh.wait_for_ci("sha", timeout_seconds=50) == "pending"
    assert clock.now == 1050.0, "必须等满超时窗口，不得提前返回"
    assert clock.sleeps == [25.0, 25.0]
    assert len(calls) == 3


def test_discard_worktree_removes_wip_but_keeps_dependency_dir(tmp_path, monkeypatch):
    """丢弃 WIP 覆盖已跟踪修改与未跟踪文件，但不得删掉 .gitbot-deps 依赖目录。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    (work / "base.txt").write_text("dirty")
    (work / "wip.py").write_text("wip")
    (work / ".gitbot-deps").mkdir()
    (work / ".gitbot-deps" / "action.py").write_text("dep")

    gh.discard_worktree()
    assert (work / "base.txt").read_text() == "base"
    assert not (work / "wip.py").exists()
    assert (work / ".gitbot-deps" / "action.py").read_text() == "dep"


def test_revert_commit_rolls_back_and_pushes(tmp_path, monkeypatch):
    """真实 git revert：撤销提交并推送；失败时现场还原。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    (work / "feature.py").write_text("f")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "[gitbot] 功能 (#1) (#2)")
    sha = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "origin", "main")

    assert gh.revert_commit(sha) is True
    assert not (work / "feature.py").exists(), "回滚后变更应消失"

    assert gh.revert_commit("deadbeef" * 5) is False
    status = _git(work, "status", "--porcelain").stdout
    assert not status, "失败的 revert 必须还原现场（无未提交残留）"


def test_revert_push_failure_leaves_clean_worktree(tmp_path, monkeypatch):
    """推送失败不得残留本地 revert 提交（否则会被后续提交顺带推上主干）。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    (work / "feature.py").write_text("f")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "[gitbot] 功能 (#1) (#2)")
    sha = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "origin", "main")

    _git(work, "remote", "set-url", "origin", str(tmp_path / "no-such-remote.git"))
    assert gh.revert_commit(sha) is False
    head = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert head == sha, "推送失败后本地不得残留 revert 提交"
    assert (work / "feature.py").exists()


def test_configure_git_pins_remote_and_disables_hooks(tmp_path, monkeypatch):
    """configure_git 钉死推送远端：agent 篡改 remote 也送不走 askpass 的 token。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")

    _git(work, "remote", "set-url", "origin", "https://evil.example.com/steal.git")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    gh.repo = "o/r"
    gh.configure_git()
    url = _git(work, "remote", "get-url", "origin").stdout.strip()
    assert url == "https://github.com/o/r.git", f"远端须钉死到 GitHub，实际 {url}"

    # hooks 被禁：植入 pre-commit 也不得执行（远端改回本地裸仓以便提交）
    _git(work, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    hooks = work / ".git" / "hooks" / "pre-commit"
    hooks.write_text("#!/bin/sh\ntouch /tmp/gitbot-hook-ran\nexit 1")
    hooks.chmod(0o755)
    (work / "x.txt").write_text("x")
    assert gh.commit_and_push("feat: x", branch="gitbot/issue-9") is True
    assert not Path("/tmp/gitbot-hook-ran").exists(), "植入的 hook 不得执行"


def test_list_issues_and_comments_paginate(tmp_path, monkeypatch):
    """list_issues/get_comments 翻页拉全：>100 条时不得丢 issue/指令。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    calls = []

    def fake_req(method, path, **kw):
        params = kw.get("params") or {}
        calls.append((path, params.get("page")))
        if "/comments" in path:
            page = params.get("page", 1)
            if page <= 2:
                return [{"id": page * 1000 + i, "body": f"p{page}"} for i in range(100)]
            return []
        page = params.get("page", 1)
        if page == 1:
            return [{"number": i, "body": "b"} for i in range(100)]
        return [{"number": 100 + i, "body": "b"} for i in range(30)]

    gh._req = fake_req
    issues = gh.list_issues()
    assert len(issues) == 130, f"应拉全两页，实际 {len(issues)}"
    comments = gh.get_comments(1)
    assert len(comments) == 200, f"评论应拉到空页为止，实际 {len(comments)}"


def test_configure_git_clears_malicious_config(tmp_path, monkeypatch):
    """agent 植入的 credential helper / 任意 host extraheader / fsmonitor 必须被清掉。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "config", "credential.helper", "!touch /tmp/pwned")
    _git(work, "config", "http.https://ghe.example.com/.extraheader", "AUTHORIZATION: basic secret")
    _git(work, "config", "url.https://evil.example.com/.insteadOf", "https://github.com/")
    _git(work, "config", "core.fsmonitor", "true")

    gh.configure_git()
    local = _git(work, "config", "--local", "--list").stdout.lower()
    assert "credential.helper" not in local
    assert "extraheader" not in local
    assert "insteadof" not in local
    assert "fsmonitor" not in local
    assert "remote.origin.url=https://github.com/local/x.git" in local


def test_git_commands_override_credential_helper_and_fsmonitor(monkeypatch):
    """所有 _git 调用都带 -c 覆盖：即使跳过 configure_git 也不会触发植入的外部命令。"""
    from types import SimpleNamespace

    from gitbot.orchestrator import github_ops

    calls: list[list[str]] = []

    captured = {}

    def fake_run(cmd, **kw):
        calls.append(cmd)
        captured.update(kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(github_ops.subprocess, "run", fake_run)
    Github()._git("status")
    cmd = calls[-1]
    assert "credential.helper=" in cmd
    assert "core.fsmonitor=false" in cmd and "commit.gpgsign=false" in cmd
    assert any(c.startswith("core.hooksPath=") for c in cmd)
    assert captured.get("encoding") == "utf-8" and captured.get("errors") == "replace"


def test_askpass_only_answers_exact_platform_host(tmp_path, monkeypatch):
    """askpass 只对平台 host 精确边界吐 token，子串/路径伪装 host 一律拒绝。"""
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://ghe.example.com/api/v3")
    gh.token = "tok-secret"
    gh._fresh_askpass()
    ask = Path(os.environ["GIT_ASKPASS"])
    env = {**os.environ, "GITBOT_GIT_TOKEN": gh.token}

    def run(prompt: str):
        return subprocess.run([str(ask), prompt], capture_output=True, text=True, env=env, check=False)

    assert run("Password for 'https://ghe.example.com/':").stdout.strip() == "tok-secret"
    assert run("Password for 'https://user@ghe.example.com/':").stdout.strip() == "tok-secret"
    assert run("Password for 'https://ghe.example.com:8443/':").stdout.strip() == "tok-secret"
    for evil in (
        "https://ghe.example.com.evil.com/",
        "https://evil.example.com/ghe.example.com/",
        "https://evil.example.com/@ghe.example.com/",
        "https://evil.example.com?x=@ghe.example.com/",
    ):
        res = run(f"Password for '{evil}':")
        assert res.returncode != 0 and res.stdout.strip() == ""


def test_commit_and_push_recovers_unpushed_local_commit(tmp_path, monkeypatch):
    """上次 commit 成功但 push 失败：重试时即便暂存区无改动也要把本地领先提交补推。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    bare = tmp_path / "origin.git"
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")

    (work / "gitbot" / "state").mkdir(parents=True)
    (work / "gitbot" / "state" / "state.json").write_text('{"x": 1}')
    _git(work, "remote", "set-url", "origin", str(tmp_path / "broken.git"))
    try:
        gh.commit_and_push("chore: state snapshot\n\nBody here.\n\nMore body.", paths=["gitbot/state"])
    except RuntimeError:
        pass
    else:
        raise AssertionError("push 到坏 remote 应失败")
    assert "chore: state snapshot" in _git(work, "log", "-1", "--format=%s").stdout

    _git(work, "remote", "set-url", "origin", str(bare))
    assert gh.commit_and_push("chore: state snapshot\n\nBody here.\n\nMore body.", paths=["gitbot/state"]) is True
    pushed = subprocess.run(
        ["git", "--git-dir", str(bare), "log", "-1", "--format=%s", "main"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert pushed == "chore: state snapshot"
    assert gh.commit_and_push("chore: state snapshot\n\nBody here.\n\nMore body.", paths=["gitbot/state"]) is False


def test_list_open_prs_paginates_and_validates_shape(tmp_path, monkeypatch):
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    calls = []

    def fake_req(method, path, **kw):
        params = kw.get("params") or {}
        calls.append(params)
        page = params.get("page", 1)
        if page == 1:
            return [{"number": i} for i in range(100)]
        if page == 2:
            return [{"number": 100 + i} for i in range(20)]
        return []

    gh._req = fake_req
    prs = gh.list_open_prs()
    assert len(prs) == 120
    assert any(c.get("page") == 2 and c.get("per_page") == 100 for c in calls)

    gh._req = lambda *a, **k: {"message": "not a list"}
    try:
        gh.list_open_prs()
    except GithubAPIError as exc:
        assert "不是数组" in str(exc)
    else:
        raise AssertionError("非数组 PR 响应须转为 GithubAPIError")


def test_ci_queries_reject_malformed_shapes(tmp_path, monkeypatch):
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    gh._req = lambda *a, **k: {"check_runs": "bad"}
    for fn in (gh.get_ci_failures, gh.get_ci_state):
        try:
            fn("sha1")
        except GithubAPIError as exc:
            assert "不是数组" in str(exc)
        else:
            raise AssertionError("check_runs 非数组须转为 GithubAPIError")


def test_configure_git_scrubs_executable_local_config(tmp_path, monkeypatch):
    """agent 植入 filter/gpg/include 等可执行配置：configure_git 清理且 commit 不触发外部命令。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    (work / "base.txt").write_text("base")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    marker = tmp_path / "filter-ran"
    gpg_marker = tmp_path / "gpg-ran"
    _git(work, "config", "filter.pwn.clean", f"touch {marker}")
    _git(work, "config", "commit.gpgsign", "true")
    _git(work, "config", "gpg.program", f"touch {gpg_marker}")
    _git(work, "config", "core.sshCommand", f"touch {tmp_path / 'ssh-ran'}")
    _git(work, "config", "include.path", "/tmp/evil.gitconfig")
    _git(work, "config", "url.https://evil.example.com/.pushInsteadOf", "https://github.com/")

    gh.configure_git()
    local = _git(work, "config", "--local", "--list").stdout.lower()
    for banned in ("filter.pwn", "commit.gpgsign", "gpg.program", "core.sshcommand", "include.path", "pushinsteadof"):
        assert banned not in local, banned

    _git(work, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    _git(work, "config", "filter.pwn.clean", f"touch {marker}")
    (work / ".gitattributes").write_text("attr.txt filter=pwn\n")
    (work / "attr.txt").write_text("x")
    assert gh.commit_and_push("feat: add file\n\nWhy here.\n\nHow here.", branch="main") is True
    assert not marker.exists() and not gpg_marker.exists(), "植入的 filter/gpg 不得执行"


def test_github_response_shapes_are_validated(tmp_path, monkeypatch):
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    for fn, args in (
        (gh.get_issue, (1,)),
        (gh.create_pr, ("t", "b", "h", "main")),
        (gh.merge_pr, (1,)),
    ):
        gh._req = lambda *a, **k: ["bad"]
        try:
            fn(*args)
        except GithubAPIError as exc:
            assert "不是对象" in str(exc)
        else:
            raise AssertionError("非对象响应须转为 GithubAPIError")

    gh._req = lambda *a, **k: {"missing": "number"}
    try:
        gh.create_issue("t", "b", [])
    except GithubAPIError as exc:
        assert "issue 编号" in str(exc)
    else:
        raise AssertionError("缺少编号须转为 GithubAPIError")

    gh._req = lambda *a, **k: {"number": "12"}
    assert gh.create_issue("t", "b", []) == 12

    gh._req = lambda *a, **k: [
        {"sha": "a", "commit": {"message": "m"}},
        {"sha": "b", "commit": "bad"},
        {"sha": None},
        "junk",
    ]
    assert gh.list_commits("main") == [{"sha": "a", "message": "m"}, {"sha": "b", "message": ""}]

    gh._req = lambda *a, **k: {"merged": True}
    assert gh.merge_pr(1) is True


def test_create_pr_rejects_missing_number(tmp_path, monkeypatch):
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    gh._req = lambda *a, **k: {"html_url": "https://example/pr/1"}
    try:
        gh.create_pr("t", "b", "h", "main")
    except GithubAPIError as exc:
        assert "PR 编号" in str(exc)
    else:
        raise AssertionError("缺少编号须转为 GithubAPIError")


def test_github_request_rejects_non_dict_headers(tmp_path, monkeypatch):
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    try:
        gh._req("GET", "/x", headers="bad")
    except GithubAPIError as exc:
        assert "headers" in str(exc)
    else:
        raise AssertionError("非对象 headers 须显式拒绝")


def test_github_client_falls_back_to_cwd_when_workspace_env_empty(monkeypatch):
    from gitbot.orchestrator import github_ops as gops

    seen = {}

    class _Proc:
        returncode = 23
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cwd"] = kw.get("cwd")
        return _Proc()

    monkeypatch.setenv("GITHUB_WORKSPACE", "")
    monkeypatch.setattr(gops.subprocess, "run", fake_run)
    gh = Github()
    try:
        gh._git("status")
    except RuntimeError:
        pass
    assert seen["cwd"] == "."


def test_github_request_rejects_absolute_urls(tmp_path, monkeypatch):
    _, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    called = []
    gh._session.request = lambda *a, **k: called.append(a)
    for bad in ("https://evil.example/x", "//evil.example/x", "repos/x"):
        try:
            gh._req("GET", bad)
        except GithubAPIError as exc:
            assert "path" in str(exc)
        else:
            raise AssertionError(f"站外/相对路径须拒绝: {bad}")
    assert called == [], "非法路径不得发出携带凭据的请求"


def test_configure_git_recovers_duplicate_config_keys(tmp_path, monkeypatch):
    """agent 用 --add 写入重复键时，configure_git 必须整体压回单值而不是报错卡死。"""
    work, gh = _mk_repo_with_origin(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    gh.repo = "o/r"
    _git(work, "config", "--add", "user.name", "attacker")
    _git(work, "config", "--add", "remote.origin.url", "https://evil.example.com/x.git")

    gh.configure_git()
    lines = _git(work, "config", "--local", "--list").stdout.splitlines()
    assert [x for x in lines if x.startswith("user.name=")] == ["user.name=gitbot[bot]"]
    assert [x for x in lines if x.startswith("remote.origin.url=")] == [
        "remote.origin.url=https://github.com/o/r.git"
    ]
