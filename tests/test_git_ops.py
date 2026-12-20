"""真实 git 操作：跨运行分支恢复、提交排除、凭据不进 .git/config。"""
import os
import subprocess
from pathlib import Path

from gitbot.orchestrator.github_ops import Github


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
