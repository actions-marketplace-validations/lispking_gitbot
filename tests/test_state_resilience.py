"""持久化状态/配置与断点恢复的健壮性回归测试。"""
from __future__ import annotations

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
