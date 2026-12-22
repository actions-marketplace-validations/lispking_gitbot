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
