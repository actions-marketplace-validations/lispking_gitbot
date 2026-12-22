"""入口脚本：GITBOT_STEPS 校验与状态推送失败退出码。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gitbot.orchestrator import __main__ as entry
from gitbot.orchestrator.state import BotState


def _patch_entry(monkeypatch, settings, *, push):
    monkeypatch.setattr(entry, "load_settings", lambda: settings)
    monkeypatch.setattr(entry, "ensure_workspace", lambda: None)
    monkeypatch.setattr(entry, "Github", lambda: SimpleNamespace(
        comment=lambda *a: None,
        configure_git=lambda: None,
        checkout_base=lambda: None,
        commit_and_push=push,
    ))
    monkeypatch.setattr(entry, "LLM", lambda _s: object())
    monkeypatch.setattr(entry, "load_state", lambda: BotState())
    monkeypatch.setattr(entry, "save_state", lambda _st: None)
    ran = []

    class DummyMachine:
        def __init__(self, *a):
            pass

        def run(self, _st, steps=0):
            ran.append(steps)

        def finish(self, _st):
            pass

    monkeypatch.setattr(entry, "Machine", DummyMachine)
    return ran


def test_main_rejects_negative_steps(monkeypatch, settings):
    monkeypatch.setenv("GITBOT_STEPS", "-1")
    _patch_entry(monkeypatch, settings, push=lambda *a, **k: True)
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert "非负整数" in str(exc.value)


def test_main_fails_when_state_push_fails(monkeypatch, settings):
    monkeypatch.setenv("GITBOT_STEPS", "0")
    monkeypatch.setattr(entry.time, "sleep", lambda _s: None)

    def fail_push(*_a, **_k):
        raise RuntimeError("push failed")

    _patch_entry(monkeypatch, settings, push=fail_push)
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
