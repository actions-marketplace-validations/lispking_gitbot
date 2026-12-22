"""入口脚本：GITBOT_STEPS 校验、崩溃计数挂起与状态推送失败退出码。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gitbot.orchestrator import __main__ as entry
from gitbot.orchestrator.state import BotState, Phase


def _patch_entry(monkeypatch, settings, *, push, state=None, run_error=None):
    events: list[tuple] = []
    monkeypatch.setattr(entry, "load_settings", lambda: settings)
    monkeypatch.setattr(entry, "ensure_workspace", lambda: None)
    monkeypatch.setattr(entry, "Github", lambda: SimpleNamespace(
        comment=lambda *a: None,
        configure_git=lambda: None,
        checkout_base=lambda *a, **k: events.append(("checkout", k)),
        commit_and_push=push,
    ))
    monkeypatch.setattr(entry, "LLM", lambda _s: object())
    monkeypatch.setattr(entry, "load_state", lambda: state if state is not None else BotState())
    monkeypatch.setattr(entry, "save_state", lambda _st: events.append(("save",)))
    ran = []
    parked = []

    class DummyMachine:
        def __init__(self, *a):
            pass

        def run(self, _st, steps=0):
            ran.append(steps)
            if run_error is not None:
                raise run_error

        def _park(self, st, issue, reason):
            parked.append((issue["number"], reason))
            st.phase = Phase.DONE

        def finish(self, _st):
            pass

    monkeypatch.setattr(entry, "Machine", DummyMachine)
    return ran, parked, events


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


def test_main_parks_issue_after_repeated_errors(monkeypatch, settings):
    """连续异常达到阈值：挂起当前 issue 交人工并清零计数，避免事件/cron 反复重跑刷屏。"""
    monkeypatch.setenv("GITBOT_STEPS", "1")
    settings.raw["workflow"] = {"error_park_threshold": 3}
    st = BotState(phase=Phase.ANALYZE, issue_number=12, issue_title="x", error_streak=2)
    _ran, parked, _events = _patch_entry(
        monkeypatch, settings, push=lambda *a, **k: True, state=st, run_error=RuntimeError("boom")
    )
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    assert parked and parked[0][0] == 12 and "连续 3 次" in parked[0][1]
    assert "boom" in parked[0][1]
    assert st.error_streak == 0


def test_main_keeps_issue_active_below_error_threshold(monkeypatch, settings):
    monkeypatch.setenv("GITBOT_STEPS", "1")
    settings.raw["workflow"] = {"error_park_threshold": 3}
    st = BotState(phase=Phase.ANALYZE, issue_number=12, issue_title="x")
    _ran, parked, _events = _patch_entry(
        monkeypatch, settings, push=lambda *a, **k: True, state=st, run_error=RuntimeError("boom")
    )
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    assert parked == [] and st.phase is Phase.ANALYZE
    assert st.error_streak == 1


def test_main_resets_error_streak_on_success(monkeypatch, settings):
    monkeypatch.setenv("GITBOT_STEPS", "1")
    st = BotState(error_streak=2)
    _patch_entry(monkeypatch, settings, push=lambda *a, **k: True, state=st)
    entry.main()
    assert st.error_streak == 0


def test_main_auto_chain_uses_chain_cap(monkeypatch, settings):
    monkeypatch.delenv("GITBOT_STEPS", raising=False)
    settings.raw["workflow"] = {"steps_per_run": 5, "auto_chain": True, "chain_max_steps": 30}
    ran, _, _events = _patch_entry(monkeypatch, settings, push=lambda *a, **k: True)
    entry.main()
    assert ran == [30]


def test_main_without_auto_chain_uses_steps_per_run(monkeypatch, settings):
    monkeypatch.delenv("GITBOT_STEPS", raising=False)
    settings.raw["workflow"] = {"steps_per_run": 5, "auto_chain": False, "chain_max_steps": 30}
    ran, _, _events = _patch_entry(monkeypatch, settings, push=lambda *a, **k: True)
    entry.main()
    assert ran == [5]


def test_main_explicit_steps_env_wins(monkeypatch, settings):
    monkeypatch.setenv("GITBOT_STEPS", "7")
    settings.raw["workflow"] = {"steps_per_run": 5, "auto_chain": True, "chain_max_steps": 30}
    ran, _, _events = _patch_entry(monkeypatch, settings, push=lambda *a, **k: True)
    entry.main()
    assert ran == [7]


def test_main_forces_base_checkout_then_saves_state(monkeypatch, settings):
    """崩溃恢复：先强制切回基线，再从内存重写状态后提交；初始落盘保留给快照脚本兜底。"""
    monkeypatch.setenv("GITBOT_STEPS", "0")
    st = BotState(phase=Phase.ANALYZE, issue_number=3)
    _ran, _parked, events = _patch_entry(monkeypatch, settings, push=lambda *a, **k: True, state=st)
    entry.main()
    assert [e[0] for e in events] == ["save", "checkout", "save"], "须在强制 checkout 后重写状态再提交"
    assert events[1][1].get("force") is True