"""持久化状态/配置与断点恢复的健壮性回归测试。"""
from __future__ import annotations

import pytest

from gitbot.orchestrator import config as cfg
from gitbot.orchestrator.state import BotState, Phase


def test_load_state_tolerates_null_collections_and_non_dict(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    sp.write_text(
        '{"phase": "implement", "issue_number": 5, "artifacts": null, "review_log": null, '
        '"review_findings": null, "redteam_metrics": null, "consumed_comments": null, '
        '"comments_since": null, "heal_attempts": null, "checkpoints": null, "history": null, '
        '"reverted_merges": null, "stats": null}',
        encoding="utf-8",
    )
    st = sm.load_state()
    assert st.phase is Phase.IMPLEMENT and st.issue_number == 5
    assert st.artifacts == {} and st.review_log == [] and st.review_findings == []
    assert st.redteam_metrics == {} and st.consumed_comments == [] and st.comments_since == {}
    assert st.heal_attempts == {} and st.checkpoints == {} and st.history == []
    assert st.reverted_merges == [] and st.stats == {}
    assert not list(tmp_path.glob("state.json.corrupt-*")), "null 集合应按空值处理，不得判损坏"

    sp.write_text("[1, 2, 3]", encoding="utf-8")
    recovered = sm.load_state()
    assert recovered.phase is Phase.WAITING_ISSUE, "非对象 JSON 应备份后安全重置，而非 AttributeError 崩溃"
    assert list(tmp_path.glob("state.json.corrupt-*")), "损坏状态须留证备份"


def test_corrupt_state_backups_are_gitignored():
    """损坏状态留证备份属于本地排障文件，不得被 _sync_base 提交入库。"""
    from pathlib import Path

    ignore = (Path(__file__).resolve().parents[1] / ".gitignore").read_text(encoding="utf-8")
    assert "gitbot/state/state.json.corrupt-*" in ignore


def test_config_invalid_yaml_and_env_trimming(tmp_path, monkeypatch):
    bad = tmp_path / "bad.yml"
    bad.write_text("policy: [unclosed", encoding="utf-8")
    monkeypatch.setattr(cfg, "CONFIG_PATH", bad)
    try:
        cfg.load_settings()
    except SystemExit as exc:
        assert "bad.yml" in str(exc)
    else:
        raise AssertionError("非法 YAML 须给出明确 SystemExit")
    good = tmp_path / "good.yml"
    good.write_text("model:  my-model  \n", encoding="utf-8")
    monkeypatch.setattr(cfg, "CONFIG_PATH", good)
    monkeypatch.setenv("GITBOT_BASE_URL", "  https://gw.example.com/v1/  ")
    monkeypatch.setenv("GITBOT_API_KEY", "  sk-test  ")
    monkeypatch.delenv("GITBOT_MODEL", raising=False)
    s = cfg.load_settings()
    assert s.base_url == "https://gw.example.com/v1"
    assert s.api_key == "sk-test" and s.model == "my-model"


def test_waiting_tolerates_malformed_checkpoint(machine_factory, fake_gh, settings):
    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3}
    fake_gh.issues[77] = {"number": 77, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = BotState()
    st.checkpoints["77"] = {
        "phase": None, "artifacts": ["bad"], "review_round": None,
        "review_findings": ["bad", {"id": 1, "status": "open"}], "review_log": "bad",
        "redteam_metrics": [], "stagnant_rounds": "oops",
    }
    assert m._waiting(st) is True
    assert st.issue_number == 77 and st.phase is Phase.ANALYZE
    assert st.artifacts == {} and st.review_round == 0 and st.stagnant_rounds == 0
    assert st.review_findings == [{"id": 1, "status": "open"}]
    assert st.review_log == [] and st.redteam_metrics == {}


def test_park_checkpoint_is_deep_snapshot(machine_factory, fake_gh):
    fake_gh.issues[78] = {"number": 78, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = BotState()
    st.phase = Phase.FIX
    st.artifacts = {"linked_bug_issues": [1], "nested": {"x": 1}}
    m._park(st, fake_gh.issues[78], "原因")
    st.artifacts["linked_bug_issues"].append(2)
    st.artifacts["nested"]["x"] = 2
    assert st.checkpoints["78"]["artifacts"] == {"linked_bug_issues": [1], "nested": {"x": 1}}

def test_load_state_filters_corrupt_review_entries(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    sp.write_text(
        '{"phase": "review", "issue_number": 3, '
        '"review_findings": ["not-a-dict", {"id": 1, "status": "open"}], '
        '"review_log": [{"round": 1}, 42, null]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    st = sm.load_state()
    assert st.phase is Phase.REVIEW
    assert st.review_findings == [{"id": 1, "status": "open"}]
    assert st.review_log == [{"round": 1}]
    assert not list(tmp_path.glob("state.json.corrupt-*"))


def test_config_non_mapping_top_level_is_clean_exit(tmp_path, monkeypatch):
    bad = tmp_path / "list.yml"
    bad.write_text("- a\n- b\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "CONFIG_PATH", bad)
    try:
        cfg.load_settings()
    except SystemExit as exc:
        assert "顶层必须是映射" in str(exc)
    else:
        raise AssertionError("非映射 YAML 顶层须给出明确 SystemExit")


def test_settings_numeric_getters_fallback_and_clamp(tmp_path, monkeypatch, capsys):
    num = tmp_path / "num.yml"
    num.write_text(
        "workflow:\n  steps_per_run: oops\n"
        "policy:\n  ci_wait_seconds: 0\n"
        "budget:\n  max_usd_per_issue: -5.5\n"
        "implementation:\n  codex_timeout_seconds: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "CONFIG_PATH", num)
    s = cfg.load_settings()
    assert s.get_int("workflow.steps_per_run", 1) == 1
    assert "workflow.steps_per_run" in capsys.readouterr().err
    assert s.get_int("policy.ci_wait_seconds", 600) == 0
    assert s.get_float("budget.max_usd_per_issue", 25.0, minimum=0.0) == 0.0
    assert s.get_int("implementation.codex_timeout_seconds", 3600) == 3600
    assert s.get_int("review.max_rounds", 20) == 20


def test_load_state_sanitizes_stats_attempts_and_entries(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    sp.write_text(
        '{"phase": "waiting_issue", '
        '"stats": {"issues_closed": "bad", "tokens_in": 3, "usd": NaN, "flag": true}, '
        '"heal_attempts": {"7": "2", "8": "x", "9": -1, "10": true}, '
        '"comments_since": {"7": "2026-01-01T00:00:00Z", "8": 123}, '
        '"consumed_comments": ["7:1", 5, null], '
        '"reverted_merges": ["abc", 3], '
        '"history": [{"message": "ok"}, "bad"]}',
        encoding="utf-8",
    )
    st = sm.load_state()
    assert st.stats == {"tokens_in": 3}
    assert st.heal_attempts == {"7": 2}
    assert st.comments_since == {"7": "2026-01-01T00:00:00Z"}
    assert st.consumed_comments == ["7:1"]
    assert st.reverted_merges == ["abc"]
    assert st.history == [{"message": "ok"}]


def test_note_survives_corrupt_oversized_events_log(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    events = tmp_path / "events.jsonl"
    monkeypatch.setattr(sm, "EVENTS_PATH", events)
    events.write_bytes(b"\xff\xff\n" * 200000)  # >512KB 且非法 UTF-8
    st = BotState()
    st.note(Phase.ANALYZE, "恢复事件")
    assert events.stat().st_size <= 512 * 1024 + 2000
    assert "恢复事件" in events.read_text(encoding="utf-8").splitlines()[-1]


def test_close_linked_bugs_tolerates_corrupt_entries(machine_factory, fake_gh):
    fake_gh.issues[300] = {
        "number": 300, "title": "bug", "body": "b", "state": "open",
        "labels": [{"name": "gitbot:bug"}],
    }
    st = BotState()
    st.artifacts["linked_bug_issues"] = [300, "bad", None]
    m = machine_factory()
    m._close_linked_bugs(st, 7, "完成")
    assert 300 in fake_gh.closed
    assert "linked_bug_issues" not in st.artifacts
    assert sum("编号无效" in e["message"] for e in st.history) == 2

    st2 = BotState()
    st2.artifacts["linked_bug_issues"] = "corrupt"
    m._close_linked_bugs(st2, 8, "完成")  # 不得抛 TypeError


def test_get_int_handles_infinite_float(tmp_path, monkeypatch, capsys):
    num = tmp_path / "inf.yml"
    num.write_text("workflow:\n  steps_per_run: .inf\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "CONFIG_PATH", num)
    s = cfg.load_settings()
    assert s.get_int("workflow.steps_per_run", 2) == 2
    assert "workflow.steps_per_run" in capsys.readouterr().err


def test_context_budget_tolerates_nonfinite_and_nonpositive():
    from types import SimpleNamespace

    from gitbot.orchestrator import bots

    for raw, expected in ((float("inf"), 8000), (-50, 8000), (True, 8000), (64, 64)):
        cfg_obj = cfg.Settings(
            base_url="u", api_key="k", model="m", raw={"context": {"token_budget": raw}}
        )
        assert bots._context_budget(SimpleNamespace(settings=cfg_obj)) == expected


def test_load_state_handles_nonfinite_numbers(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    for idx, payload in enumerate(('{"review_round": 1e999}', '{"cost_usd": Infinity}')):
        d = tmp_path / str(idx)
        d.mkdir()
        sp = d / "state.json"
        monkeypatch.setattr(sm, "STATE_PATH", sp)
        sp.write_text(payload, encoding="utf-8")
        st = sm.load_state()
        assert st.review_round == 0 and st.cost_usd == 0.0
        assert list(d.glob("state.json.corrupt-*")), "非有限字段应按损坏状态备份重建"


def test_save_state_sanitizes_nonfinite_values():
    from gitbot.orchestrator import state as sm

    st = BotState()
    st.artifacts["weird"] = {"x": float("inf")}
    sm.save_state(st)
    saved = sm.STATE_PATH.read_text(encoding="utf-8")
    assert "Infinity" not in saved and "-Infinity" not in saved


def test_checkpoint_handles_overflow_and_oversized_counts(machine_factory, fake_gh, settings):
    import math

    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3}
    fake_gh.issues[79] = {"number": 79, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = BotState()
    st.checkpoints["79"] = {"phase": "review", "review_round": float("inf"),
                            "stagnant_rounds": "9" * 5000, "artifacts": {"x": 1}}
    assert m._waiting(st) is True
    assert st.phase is Phase.REVIEW and st.review_round == 0 and st.stagnant_rounds == 0
    assert math.isfinite(st.cost_usd)


def test_done_checkpoint_does_not_add_working_label(machine_factory, fake_gh, settings):
    from gitbot.orchestrator.state import BotState

    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3}
    fake_gh.issues[81] = {"number": 81, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}, {"name": "gitbot:working"}]}
    m = machine_factory()
    st = BotState()
    st.checkpoints["81"] = {"phase": "done", "artifacts": {}}
    assert m._waiting(st) is True
    assert st.phase is Phase.DONE
    assert (81, "gitbot:working") in fake_gh.labels_removed
    assert "gitbot:working" not in fake_gh.labels_added.get(81, [])


def test_get_float_handles_overflowing_int(capsys):
    s = cfg.Settings(
        base_url="u", api_key="k", model="m",
        raw={"budget": {"max_usd_per_issue": 10 ** 400}},
    )
    assert s.get_float("budget.max_usd_per_issue", 25.0, minimum=0.0) == 25.0
    assert "budget.max_usd_per_issue" in capsys.readouterr().err


def test_state_paths_replace_symlinked_dirs_and_files(tmp_path, monkeypatch):
    from gitbot.orchestrator import state as sm

    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("KEEP", encoding="utf-8")

    linked_dir = tmp_path / "state-link"
    linked_dir.symlink_to(outside)
    monkeypatch.setattr(sm, "STATE_DIR", linked_dir)
    monkeypatch.setattr(sm, "STATE_PATH", linked_dir / "state.json")
    monkeypatch.setattr(sm, "EVENTS_PATH", linked_dir / "events.jsonl")

    st = BotState(issue_number=1)
    sm.save_state(st)
    st.note(Phase.ANALYZE, "safe state")
    assert not linked_dir.is_symlink()
    assert (linked_dir / "state.json").is_file()
    assert "safe state" in (linked_dir / "events.jsonl").read_text(encoding="utf-8")
    assert not (outside / "state.json").exists() and not (outside / "events.jsonl").exists()

    # 事件文件与临时文件被替换成符号链接时不得写到指向的外部目标
    events = linked_dir / "events.jsonl"
    events.unlink()
    events.symlink_to(victim)
    tmp = linked_dir / "events.jsonl.tmp"
    tmp.symlink_to(victim)
    st.note(Phase.ANALYZE, "second event")
    assert not events.is_symlink() and "second event" in events.read_text(encoding="utf-8")
    assert victim.read_text(encoding="utf-8") == "KEEP"


def test_load_state_rejects_symlinked_state_file(tmp_path, monkeypatch):
    from gitbot.orchestrator import state as sm

    target = tmp_path / "crafted.json"
    target.write_text('{"phase": "done", "issue_number": 99}', encoding="utf-8")
    link = tmp_path / "state.json"
    link.symlink_to(target)
    monkeypatch.setattr(sm, "STATE_PATH", link)
    st = sm.load_state()
    assert st.phase is Phase.WAITING_ISSUE and st.issue_number is None
    assert not link.exists() and target.read_text(encoding="utf-8") == '{"phase": "done", "issue_number": 99}'


def test_load_state_rejects_symlinked_state_directory(tmp_path, monkeypatch):
    from gitbot.orchestrator import state as sm

    outside = tmp_path / "outside"
    outside.mkdir()
    crafted = outside / "state.json"
    crafted.write_text('{"phase": "done", "issue_number": 99}', encoding="utf-8")
    link_dir = tmp_path / "state-link"
    link_dir.symlink_to(outside)
    monkeypatch.setattr(sm, "STATE_PATH", link_dir / "state.json")
    st = sm.load_state()
    assert st.phase is Phase.WAITING_ISSUE and st.issue_number is None
    assert not link_dir.is_symlink() and link_dir.is_dir()
    assert crafted.read_text(encoding="utf-8") == '{"phase": "done", "issue_number": 99}'


def test_ensure_workspace_recovers_from_symlinked_and_file_paths(tmp_path, monkeypatch):
    from gitbot.orchestrator import config as cfg

    outside = tmp_path / "outside"
    outside.mkdir()
    state_dir = tmp_path / "state-bad"
    state_dir.symlink_to(outside)
    docs_dir = tmp_path / "docs-bad"
    docs_dir.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(cfg, "STATE_DIR", state_dir)
    monkeypatch.setattr(cfg, "DOCS_DIR", docs_dir)

    cfg.ensure_workspace()
    assert not state_dir.is_symlink() and state_dir.is_dir()
    assert docs_dir.is_dir()
    assert list(outside.iterdir()) == [], "不得在符号链接目标目录里创建或写入内容"


def test_reset_non_dir_unlinks_fifo(tmp_path):
    """非普通文件（FIFO）走 rmtree 会抛 NotADirectoryError：须 unlink，否则启动恢复即崩。"""
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo unavailable")
    fifo = tmp_path / "state-fifo"
    os.mkfifo(fifo)
    cfg._reset_non_dir(fifo)
    assert not fifo.exists() and not fifo.is_symlink()


def test_get_bool_parses_strings_and_falls_back_on_invalid(monkeypatch, capsys):
    from gitbot.orchestrator.config import Settings

    s = Settings(
        base_url="https://example.test",
        api_key="k",
        model="m",
        raw={
            "policy": {"auto_merge": "false", "pr_self_heal": "yes", "auto_triage": "maybe"},
            "review": {"require_all_approvals": 0},
        },
    )
    assert s.get_bool("policy.auto_merge", True) is False
    assert s.get_bool("policy.pr_self_heal", False) is True
    assert s.get_bool("policy.auto_triage", True) is True
    assert s.get_bool("review.require_all_approvals", True) is False
    assert s.get_bool("missing.flag", False) is False
    assert "必须是布尔值" in capsys.readouterr().err


def test_machine_tolerates_malformed_labels_config(machine_factory, settings):
    settings.raw["labels"] = ["gitbot:target"]
    assert machine_factory().labels["target"] == "gitbot:target"
    settings.raw["labels"] = {"target": "  custom  ", "bug": None, "extra": 123}
    labels = machine_factory().labels
    assert labels["target"] == "custom" and labels["bug"] == "gitbot:bug"
    assert "extra" not in labels


def test_load_state_clamps_negative_counters(tmp_path, monkeypatch):
    import json

    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    sp.write_text(json.dumps({
        "phase": "review",
        "issue_number": -3,
        "review_round": -1,
        "stagnant_rounds": -2,
        "fix_attempts": -4,
        "idle_runs": -5,
        "cost_tokens_in": -100,
        "cost_tokens_out": -200,
        "cost_usd": -9.5,
    }), encoding="utf-8")
    st = sm.load_state()
    assert st.issue_number is None and st.phase is Phase.REVIEW
    assert st.review_round == 0 and st.stagnant_rounds == 0
    assert st.fix_attempts == 0 and st.idle_runs == 0
    assert st.cost_tokens_in == 0 and st.cost_tokens_out == 0 and st.cost_usd == 0.0
    assert list(tmp_path.glob("state.json.corrupt-*")) == [], "负计数应被收敛而不是判为损坏"


def test_load_state_rejects_oversized_state_file(tmp_path, monkeypatch):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    monkeypatch.setattr(sm, "STATE_MAX_BYTES", 16)
    sp.write_text('{"phase": "done", "padding": "0123456789"}', encoding="utf-8")
    st = sm.load_state()
    assert st.phase is Phase.WAITING_ISSUE and st.issue_number is None
    assert not sp.exists(), "超大状态文件应清理重建，避免下轮继续读取/入库"


def test_load_state_parses_quoted_boolean_review_policy(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    sp.write_text('{"phase": "review", "issue_number": 3, "require_all_approvals": "false"}', encoding="utf-8")
    st = sm.load_state()
    assert st.require_all_approvals is False, "字符串 false 不得被 bool() 误判为 True"
    sp.write_text('{"phase": "review", "require_all_approvals": "yes"}', encoding="utf-8")
    assert sm.load_state().require_all_approvals is True


def test_load_settings_reports_non_utf8_config_cleanly(tmp_path, monkeypatch):
    bad = tmp_path / "binary.yml"
    bad.write_bytes(b"\xff\xfe\x00not-utf8")
    monkeypatch.setattr(cfg, "CONFIG_PATH", bad)
    with pytest.raises(SystemExit, match="读取配置") as exc:
        cfg.load_settings()
    assert "binary.yml" in str(exc.value)


def test_ensure_workspace_rejects_symlinked_parent_directory(tmp_path, monkeypatch):
    from gitbot.orchestrator import config as cfg

    outside = tmp_path / "outside"
    outside.mkdir()
    parent = tmp_path / "gitbot-link"
    parent.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(cfg, "STATE_DIR", parent / "state")
    monkeypatch.setattr(cfg, "DOCS_DIR", parent / "docs")

    cfg.ensure_workspace()
    assert not parent.is_symlink() and parent.is_dir()
    assert (parent / "state").is_dir() and (parent / "docs").is_dir()
    assert list(outside.iterdir()) == [], "不得跟随父目录符号链接在工作区外创建目录"


def test_events_rotation_discards_oversized_log_without_reading(tmp_path, monkeypatch):
    from gitbot.orchestrator import state as sm

    events = tmp_path / "events.jsonl"
    events.write_text("OLD_MARKER\n" * 100, encoding="utf-8")
    monkeypatch.setattr(sm, "EVENTS_PATH", events)
    monkeypatch.setattr(sm, "EVENTS_HARD_MAX_BYTES", 16)
    st = BotState(issue_number=1)
    st.note(Phase.ANALYZE, "fresh event")
    content = events.read_text(encoding="utf-8")
    assert "OLD_MARKER" not in content and "fresh event" in content


def test_load_settings_rejects_non_string_model(tmp_path, monkeypatch):
    good = tmp_path / "model.yml"
    good.write_text("model:\n  - not\n  - a-string\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "CONFIG_PATH", good)
    monkeypatch.setenv("GITBOT_BASE_URL", "https://gw.example.com/v1")
    monkeypatch.setenv("GITBOT_API_KEY", "sk-test")
    monkeypatch.delenv("GITBOT_MODEL", raising=False)
    s = cfg.load_settings()
    assert s.model == "deepseek-flash"


def test_save_state_redacts_secret_like_dict_keys():
    from gitbot.orchestrator import state as sm

    secret = "sk-" + "a" * 24
    st = BotState()
    st.artifacts[secret] = "value"
    sm.save_state(st)
    saved = sm.STATE_PATH.read_text(encoding="utf-8")
    assert secret not in saved and "[REDACTED]" in saved


def test_load_state_does_not_treat_booleans_as_counts(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    sp.write_text(
        '{"phase": "implement", "issue_number": true, "review_round": true, "fix_attempts": false}',
        encoding="utf-8",
    )
    st = sm.load_state()
    assert st.phase is Phase.IMPLEMENT
    assert st.issue_number is None and st.review_round == 0 and st.fix_attempts == 0
    assert not list(tmp_path.glob("state.json.corrupt-*"))
