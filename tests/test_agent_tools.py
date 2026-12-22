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