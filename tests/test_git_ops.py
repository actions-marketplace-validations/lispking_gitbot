"""真实 git 操作：跨运行分支恢复、提交排除、凭据不进 .git/config。"""
import os
import subprocess
from pathlib import Path

from gitbot.orchestrator.github_ops import Github


def _git(cwd: Path, *args: str, check: bool = True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def _mk_repo_with_origin(tmp_path: Path) -> tuple[Path, Github]:
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    bare.mkdir()
    work.mkdir()
    subprocess.run(["git", "init", "--bare", str(bare)], capture_output=True, check=True)
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "t@t")
    _git(work, "config", "user.name", "t")
    _git(work, "remote", "add", "origin", str(bare))
    os.environ["GITHUB_WORKSPACE"] = str(work)
    gh = Github()
    gh.repo = "local/x"
    gh.branch = "main"
    gh.token = "t"
    return work, gh


def test_ensure_branch_restores_remote_across_runs(tmp_path):
    work, gh = _mk_repo_with_origin(tmp_path)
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


def test_commit_paths_excludes_dependency_dir_and_wip(tmp_path):
    work, gh = _mk_repo_with_origin(tmp_path)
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


def test_configure_git_keeps_token_out_of_git_config(tmp_path):
    work, gh = _mk_repo_with_origin(tmp_path)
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


def test_commit_is_role_signed(tmp_path):
    """真实 git 提交：author 署名为角色，消息带 Bot-Role 标记。"""
    work, gh = _mk_repo_with_origin(tmp_path)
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


def test_paths_commit_discards_staged_wip(tmp_path):
    """限定路径提交前清暂存区：agent 暂存的 WIP 不得混入。"""
    work, gh = _mk_repo_with_origin(tmp_path)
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
