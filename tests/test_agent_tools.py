"""Agent 工具性能回归测试：目录剪枝与流式读取。"""
from __future__ import annotations

from gitbot.orchestrator import agent_loop
from gitbot.orchestrator import config as cfg


def test_list_files_prunes_heavy_dirs_and_handles_file(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("a", encoding="utf-8")
    pkg = ws / "node_modules" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "index.js").write_text("x", encoding="utf-8")
    (ws / "node_modules" / "top.py").write_text("x", encoding="utf-8")
    (ws / ".venv" / "bin").mkdir(parents=True)
    (ws / ".venv" / "bin" / "py").write_text("x", encoding="utf-8")
    monkeypatch.setattr(agent_loop, "WORKSPACE", ws)
    runner = agent_loop.AgentRunner(llm=None, settings=cfg.load_settings())
    assert runner.list_files(".").splitlines() == ["src/a.py"]
    assert runner.list_files("src/a.py") == "src/a.py"


def test_read_file_caps_large_file_without_full_read(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.txt").write_text("A" * 50000, encoding="utf-8")
    monkeypatch.setattr(agent_loop, "WORKSPACE", ws)
    runner = agent_loop.AgentRunner(llm=None, settings=cfg.load_settings())
    assert len(runner.read_file("big.txt")) == 30000

def test_codex_home_rejects_symlink_and_reset_handles_symlink(tmp_path, monkeypatch):
    import pytest

    ws = tmp_path / "ws"
    (ws / "gitbot").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws / "gitbot" / ".run-cache").symlink_to(outside)
    monkeypatch.setattr(agent_loop, "WORKSPACE", ws)
    with pytest.raises(ValueError, match="符号链接"):
        agent_loop._codex_home()
    link = tmp_path / "out.md"
    target = tmp_path / "target.md"
    target.write_text("secret", encoding="utf-8")
    link.symlink_to(target)
    agent_loop._reset_path(link)
    assert not link.exists() and target.read_text(encoding="utf-8") == "secret"
    assert agent_loop._read_bounded(target, 3) == "sec"


def test_external_cli_rejects_non_string_template(settings):
    s = settings
    s.raw.setdefault("implementation", {})["cli_command"] = ["echo"]
    assert agent_loop.run_external_cli(s, agent_loop.WORKSPACE / "task.md") == "未配置 implementation.cli_command"


def test_cli_mode_rejects_symlinked_cache(monkeypatch, settings):
    import pytest

    from gitbot.orchestrator import bots

    cache = bots.DOCS_DIR.parent / ".run-cache"
    outside = bots.DOCS_DIR.parent / "outside"
    outside.mkdir()
    cache.symlink_to(outside)
    settings.raw.setdefault("implementation", {})["mode"] = "cli"
    with pytest.raises(ValueError, match="符号链接"):
        bots._run_agent_phase(settings, None, "developer", "task")
    assert not (outside / "cli-task.md").exists()


def test_cli_mode_replaces_symlinked_task_file(monkeypatch, settings):
    from gitbot.orchestrator import bots

    cache = bots.DOCS_DIR.parent / ".run-cache"
    cache.mkdir(parents=True)
    target = bots.DOCS_DIR.parent / "target.txt"
    target.write_text("keep", encoding="utf-8")
    task_file = cache / "cli-task.md"
    task_file.symlink_to(target)
    settings.raw.setdefault("implementation", {})["mode"] = "cli"
    monkeypatch.setattr(bots, "run_external_cli", lambda _s, tf: tf.read_text(encoding="utf-8"))
    assert bots._run_agent_phase(settings, None, "developer", "task body") == "task body"
    assert target.read_text(encoding="utf-8") == "keep"
    assert not task_file.is_symlink()


def test_run_guarded_timeout_does_not_block_on_escaped_child(monkeypatch):
    import subprocess

    import pytest

    class _Stream:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class _HungProc:
        pid = 43210

        def __init__(self):
            self.timeouts = []
            self.killed = 0
            self.stdin, self.stdout, self.stderr = _Stream(), _Stream(), _Stream()

        def communicate(self, timeout=None, input=None):
            self.timeouts.append(timeout)
            raise subprocess.TimeoutExpired("cmd", timeout or 0)

        def kill(self):
            self.killed += 1

    proc = _HungProc()
    kills = []

    def fake_killpg(pid, sig):
        kills.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(agent_loop.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(agent_loop.os, "killpg", fake_killpg)
    with pytest.raises(subprocess.TimeoutExpired):
        agent_loop._run_guarded("cmd", timeout=1)
    assert kills and kills[0][0] == proc.pid
    assert proc.timeouts == [1, 5], "清理阶段必须使用有界等待，不能在超时后无限阻塞"
    assert proc.killed >= 1
    assert all(s.closed for s in (proc.stdin, proc.stdout, proc.stderr))


def test_cli_mode_rejects_symlinked_cache_parent(tmp_path, monkeypatch, settings):
    import pytest

    from gitbot.orchestrator import bots

    outside = tmp_path / "outside"
    outside.mkdir()
    parent_link = tmp_path / "gitbot_link"
    parent_link.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(bots, "DOCS_DIR", parent_link / "docs")
    settings.raw.setdefault("implementation", {})["mode"] = "cli"
    with pytest.raises(ValueError, match="符号链接"):
        bots._run_agent_phase(settings, None, "developer", "task")
    assert not (outside / ".run-cache").exists()
