"""编排器健壮性回归测试：配置隔离、API/LLM 容错、维护任务降级、状态解析。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from gitbot.orchestrator import config as cfg
from gitbot.orchestrator.github_ops import Github, GithubAPIError
from gitbot.orchestrator.llm import LLM
from gitbot.orchestrator.state import BotState


def _llm_with_replies(*replies: str) -> LLM:
    """按调用顺序依次返回给定文本的 LLM 替身。"""
    queue = list(replies)
    captured: list[list[dict]] = []

    def create(**kw):
        captured.append([dict(m) for m in kw["messages"]])
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        msg = SimpleNamespace(content=text, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    llm.captured = captured  # type: ignore[attr-defined]
    return llm


def test_config_defaults_are_deep_copied_and_model_is_known(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "missing.yml")
    a = cfg.load_settings()
    a.raw["policy"]["max_fix_cycles"] = 999
    a.raw["labels"]["target"] = "hacked"
    assert cfg.DEFAULTS["policy"]["max_fix_cycles"] == 25, "运行时改 settings.raw 不得写回全局 DEFAULTS"
    assert cfg.DEFAULTS["labels"]["target"] == "gitbot:target"
    b = cfg.load_settings()
    assert b.get("policy.max_fix_cycles") == 25 and b.get("labels.target") == "gitbot:target"

    cfg._warn_unknown_keys({"model": "x", "policy": {"max_fix_cycles": 1}})
    assert capsys.readouterr().err == "", "config.yml 的 model 是合法键，不得误报未知配置"


def test_remove_label_url_encodes_custom_label():
    gh = Github()
    calls: list[tuple] = []
    gh._req = lambda method, path, **kw: calls.append((method, path))  # type: ignore[method-assign]
    gh.remove_label(5, "needs human/审核")
    assert calls == [("DELETE", "/repos/o/r/issues/5/labels/needs%20human%2F%E5%AE%A1%E6%A0%B8")]


def test_req_invalid_json_raises_github_api_error():
    def bad_json():
        raise ValueError("not json")

    resp = SimpleNamespace(status_code=200, headers={}, content=b"<html>oops</html>", text="<html>oops</html>", json=bad_json)
    gh = Github()
    gh._session = SimpleNamespace(request=lambda *a, **k: resp)  # type: ignore[assignment]
    try:
        gh._req("GET", "/repos/o/r/issues")
    except GithubAPIError as exc:
        assert "非法 JSON" in str(exc)
    else:
        raise AssertionError("非法 JSON 响应必须抛 GithubAPIError，便于调用方按 API 错误处理")


def test_chat_json_skips_non_json_braces_before_real_object():
    llm = _llm_with_replies('说明：{此处不是 JSON}，结论如下：\n```json\n{"selected": "B"}\n```')
    assert llm.chat_json("s", "u") == {"selected": "B"}


def test_tool_loop_rejects_non_object_arguments_without_crashing():
    tc = SimpleNamespace(id="1", function=SimpleNamespace(name="t", arguments="[1, 2]"))
    first = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[tc]))], usage=None)
    second = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="完成", tool_calls=None))], usage=None)
    replies = [first, second]
    captured: list[list[dict]] = []

    def create(**kw):
        captured.append([dict(m) for m in kw["messages"]])
        return replies.pop(0)

    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    called: list = []
    tools = [{"type": "function", "function": {"name": "t", "parameters": {}}}]
    out = llm.tool_loop("s", "u", tools, {"t": lambda **kw: called.append(kw) or "ok"}, max_turns=4)
    assert out == "完成"
    assert called == [], "参数不是 JSON 对象时不得调用工具"
    tool_msgs = [m for m in captured[-1] if m.get("role") == "tool"]
    assert tool_msgs and "JSON 对象" in tool_msgs[-1]["content"]


def test_parked_sweep_tolerates_comment_fetch_failure(machine_factory, fake_gh):
    for n in (81, 82):
        fake_gh.issues[n] = {"number": n, "title": "t", "body": "b", "state": "open",
                             "labels": [{"name": "gitbot:needs-human"}]}
    fake_gh.add_comment(81, "/gitbot retry", cid=1)
    fake_gh.add_comment(82, "/gitbot retry", cid=2)
    orig = fake_gh.get_comments

    def flaky(n, since=None):
        if n == 81:
            raise GithubAPIError("boom", 502)
        return orig(n, since=since)

    fake_gh.get_comments = flaky
    m = machine_factory()
    assert m._sweep_parked_commands(BotState()) is True
    assert (82, "gitbot:needs-human") in fake_gh.labels_removed
    assert (81, "gitbot:needs-human") not in fake_gh.labels_removed


def test_triage_skips_issue_when_label_api_fails(machine_factory, fake_gh, settings, fake_llm):
    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3, "triage_batch": 3}
    fake_gh.issues[91] = {"number": 91, "title": "a", "body": "b", "state": "open", "labels": []}
    fake_gh.issues[92] = {"number": 92, "title": "c", "body": "d", "state": "open", "labels": []}
    orig_add = fake_gh.add_labels

    def flaky(n, labels):
        if n == 91:
            raise GithubAPIError("boom", 502)
        return orig_add(n, labels)

    fake_gh.add_labels = flaky
    m = machine_factory()
    assert m._triage_new_issues(BotState()) is True
    assert 91 not in fake_gh.labels_added
    assert "gitbot:triaged" in fake_gh.labels_added[92]


def test_close_finished_parents_survives_subtask_fetch_failure(machine_factory, fake_gh):
    fake_gh.issues[50] = {"number": 50, "title": "p", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:parent"}]}

    def boom(*a, **k):
        raise GithubAPIError("boom", 502)

    fake_gh.list_issues = boom
    machine_factory()._close_finished_parents([fake_gh.issues[50]])
    assert 50 not in fake_gh.closed


def test_load_state_tolerates_null_scalars(monkeypatch, tmp_path):
    from gitbot.orchestrator import state as sm

    sp = tmp_path / "state.json"
    sp.write_text(
        '{"phase": "review", "issue_number": 7, "review_round": null, "fix_attempts": null, '
        '"idle_runs": null, "cost_tokens_in": null, "cost_tokens_out": null, "cost_usd": null}',
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "STATE_PATH", sp)
    st = sm.load_state()
    assert st.phase.value == "review" and st.issue_number == 7
    assert st.review_round == 0 and st.fix_attempts == 0 and st.idle_runs == 0 and st.cost_usd == 0.0
    assert not list(tmp_path.glob("state.json.corrupt-*")), "null 标量应按 0 处理，不得整份状态判损坏"


def test_quality_gate_unexecutable_command_is_failure_not_crash(machine_factory, settings, monkeypatch):
    settings.raw["quality"] = {"lint_command": "x", "test_command": ""}
    from gitbot.orchestrator import gates

    def boom(*a, **k):
        raise OSError("exec format error")

    monkeypatch.setattr(gates, "_run_guarded", boom)
    ok, report = machine_factory()._run_quality_gates()
    assert ok is False and "无法执行" in report


def test_tool_loop_reports_malformed_json_arguments():
    tc = SimpleNamespace(id="1", function=SimpleNamespace(name="t", arguments="{bad json"))
    first = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[tc]))], usage=None)
    second = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="完成", tool_calls=None))], usage=None)
    replies = [first, second]
    captured: list[list[dict]] = []

    def create(**kw):
        captured.append([dict(m) for m in kw["messages"]])
        return replies.pop(0)

    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    called: list = []
    tools = [{"type": "function", "function": {"name": "t", "parameters": {}}}]
    out = llm.tool_loop("s", "u", tools, {"t": lambda **kw: called.append(kw) or "ok"}, max_turns=4)
    assert out == "完成" and called == [], "参数 JSON 解析失败不得用空参数调用工具"
    tool_msgs = [m for m in captured[-1] if m.get("role") == "tool"]
    assert tool_msgs and "不是合法 JSON" in tool_msgs[-1]["content"]

def test_stop_tolerates_corrupt_checkpoint(machine_factory, fake_gh, make_state):
    from gitbot.orchestrator.state import Phase

    fake_gh.issues[70] = {"number": 70, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}, {"name": "gitbot:in-progress"}]}
    fake_gh.add_comment(70, "/gitbot stop", cid=7001)
    st = make_state(num=70, phase=Phase.IMPLEMENT)
    st.checkpoints["70"] = "corrupt"
    assert machine_factory()._dispatch_commands(st) == "handled"
    assert 70 in fake_gh.closed and st.phase is Phase.DONE


def test_triage_skips_malformed_verdict(machine_factory, fake_gh, settings, monkeypatch):
    from gitbot.orchestrator import bots

    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3, "triage_batch": 3}
    fake_gh.issues[95] = {"number": 95, "title": "a", "body": "b", "state": "open", "labels": []}
    monkeypatch.setattr(bots, "triage_bot", lambda *a, **k: {})
    m = machine_factory()
    assert m._triage_new_issues(BotState()) is False
    assert 95 not in fake_gh.labels_added


def test_pr_self_heal_tolerates_corrupt_prior_checkpoint(machine_factory, fake_gh, settings):
    from gitbot.orchestrator.state import Phase

    settings.raw["policy"] = {"autonomy": "full", "pr_self_heal": True, "max_fix_cycles": 3}
    fake_gh.issues[31] = {"number": 31, "title": "f", "body": "b", "state": "closed",
                          "labels": [{"name": "gitbot:target"}]}
    fake_gh.prs = [{"number": 9, "head": {"ref": "gitbot/issue-31", "sha": "abc"}}]
    fake_gh.ci_failures = ["ci/test"]
    st = BotState()
    st.checkpoints["31"] = "corrupt"
    assert machine_factory()._pr_self_heal(st) is True
    assert st.phase is Phase.FIX and st.issue_number == 31
    assert "PR #9" in st.artifacts["fix_context"]


def test_quality_gate_tolerates_dirty_timeout_config(machine_factory, settings):
    settings.raw["quality"] = {"test_command": "true", "lint_command": "", "timeout_seconds": "oops"}
    ok, report = machine_factory()._run_quality_gates()
    assert ok is True and "通过" in report



def test_llm_chat_validates_response_shape_and_usage():
    replies = [SimpleNamespace(choices=[], usage=None), SimpleNamespace(choices=[SimpleNamespace(message=None)], usage=None)]
    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()

    for reply in replies:
        llm.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda _r=reply, **kw: _r))
        )
        with pytest.raises(RuntimeError, match="LLM 响应缺少"):
            llm.chat("s", "u")

    ok = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="  hi  "))],
        usage=SimpleNamespace(prompt_tokens=float("inf"), completion_tokens="bad"),
    )
    llm.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: ok))
    )
    assert llm.chat("s", "u") == "hi"
    usage = llm.drain_usage()
    assert usage["in"] == 0 and usage["out"] == 0


def test_llm_tool_loop_rejects_empty_choices():
    bad = SimpleNamespace(choices=[], usage=None)
    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    llm.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: bad))
    )
    with pytest.raises(RuntimeError, match="choices"):
        llm.tool_loop("s", "u", [], {})


def test_digest_tolerates_malformed_stats(machine_factory, fake_gh, settings):
    from datetime import datetime, timedelta, timezone

    m = machine_factory()
    st = BotState()
    st.last_digest_at = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.stats = {"issues_closed": "bad", "tokens_in": None, "tokens_out": float("inf"),
                "fix_rounds": -2, "usd": "oops"}
    assert m._maybe_post_digest(st) is True
    report = next(fake_gh.issues[n] for n, _t, labels in fake_gh.created if "gitbot:report" in labels)
    body = report["body"]
    assert "| 关闭 issue | 0 |" in body and "| 修复轮次 | 0 |" in body
    assert "| tokens（入+出） | 0 |" in body and "$0.00" in body


def test_maintenance_tolerates_malformed_issue_and_pr_shapes(machine_factory, fake_gh, settings):
    settings.raw["policy"] = {"autonomy": "full", "pr_self_heal": True, "max_fix_cycles": 3,
                              "auto_triage": True, "triage_batch": 3}
    m = machine_factory()
    fake_gh.issues[120] = {"number": 120, "title": "p", "body": "b", "state": "open",
                           "labels": [{"name": "gitbot:parent"}]}
    fake_gh.issues[121] = {"number": 121, "title": "s", "body": "parent: #120", "state": "closed",
                           "labels": [{"name": "gitbot:subtask"}]}

    def fake_list_issues(**kwargs):
        if kwargs.get("state") == "all":
            return [None, {"number": "bad", "body": 123, "labels": "bad"}, fake_gh.issues[121]]
        return []

    fake_gh.list_issues = fake_list_issues
    m._close_finished_parents([None, {"labels": "bad"}, fake_gh.issues[120]])
    assert 120 in fake_gh.closed

    fake_gh.prs = [None, {"head": "bad"}, {"head": {"ref": 123}},
                   {"head": {"ref": "gitbot/issue-" + "9" * 5000}}]
    fake_gh.ci_failures = ["ci/test"]
    assert m._pr_self_heal(BotState()) is False
    assert m._triage_new_issues(BotState(), [None, {"number": "bad"}, {"number": 0, "labels": []}]) is False
    issue = {"labels": "bad"}
    m._mirror_labels(issue, ["gitbot:triaged"])
    m._mirror_labels(issue, ["gitbot:triaged"])
    assert issue["labels"] == [{"name": "gitbot:triaged"}]


def test_safety_net_tolerates_malformed_commits_and_issue_numbers(machine_factory, fake_gh, settings):
    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3}
    fake_gh.commits = [
        {"sha": "c1", "message": "[gitbot] x (#" + "9" * 5000 + ") (#9)"},
        None,
        {"sha": "c2", "message": 123},
    ]
    fake_gh.ci_state = "failing"
    m = machine_factory()
    st = BotState()
    assert m._safety_net_check(st) is True
    assert fake_gh.reverts == ["c1"]
    assert st.reverted_merges == ["c1"]


def test_triage_tolerates_non_string_issue_fields(fake_llm):
    from gitbot.orchestrator import bots

    verdict = bots.triage_bot(fake_llm, {"number": 1, "title": 123, "body": {"detail": "x"}})
    assert verdict["kind"] in {"bug", "feature", "question", "unclear"}
    assert verdict["confidence"] in {"high", "low"}


def test_tool_loop_tolerates_malformed_tool_call_entries():
    good = SimpleNamespace(id="good-1", function=SimpleNamespace(name="t", arguments='{"x": 1}'))
    bad_calls = [
        None,
        SimpleNamespace(id=None, function=None),
        SimpleNamespace(id=123, function=SimpleNamespace(name=None, arguments="{}")),
        good,
    ]
    first = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=bad_calls))], usage=None
    )
    second = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="完成", tool_calls=None))], usage=None
    )
    replies = [first, second]
    captured: list[list[dict]] = []

    def create(**kw):
        captured.append([dict(m) for m in kw["messages"]])
        return replies.pop(0)

    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    called: list = []
    out = llm.tool_loop("s", "u", [], {"t": lambda **kw: called.append(kw) or "ok"}, max_turns=4)

    assert out == "完成"
    assert called == [{"x": 1}], "合法调用必须照常执行"
    history = captured[-1]
    assistant = next(m for m in history if m.get("role") == "assistant" and m.get("tool_calls"))
    ids = [tc["id"] for tc in assistant["tool_calls"]]
    assert len(ids) == len(bad_calls) and len(set(ids)) == len(ids)
    assert all(isinstance(tc["function"]["name"], str) and tc["function"]["name"] for tc in assistant["tool_calls"])
    tool_msgs = [m for m in history if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ids
    assert all("格式非法" in m["content"] for m in tool_msgs[:3])


def test_load_prompt_and_template_reject_symlinks_and_traversal(tmp_path, monkeypatch):
    from gitbot.orchestrator import llm as lm

    secret = tmp_path / "secret.md"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "evil.md").symlink_to(secret)
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "evil.md").symlink_to(secret)
    monkeypatch.setattr(lm, "PROMPTS_DIR", prompts)
    monkeypatch.setattr(lm, "TEMPLATES_DIR", templates)

    llm = LLM.__new__(LLM)
    with pytest.raises(FileNotFoundError):
        llm.load_prompt("evil")
    with pytest.raises(FileNotFoundError):
        llm.load_prompt("../secret")
    assert lm.read_template("evil") == ""
    assert lm.read_template("../secret") == ""


def test_unknown_issue_state_stays_blocked_not_finished(machine_factory, fake_gh):
    m = machine_factory()
    fake_gh.issues[300] = {"number": 300, "title": "p", "body": "", "state": "open",
                           "labels": [{"name": "gitbot:parent"}]}
    fake_gh.issues[301] = {"number": 301, "title": "c", "body": "parent: #300", "state": None,
                           "labels": [{"name": "gitbot:subtask"}]}
    m._close_finished_parents([fake_gh.issues[300]])
    assert 300 not in fake_gh.closed, "未知 state 的子任务不得视为已完成"

    fake_gh.issues[302] = {"number": 302, "title": "dep", "body": "", "state": "weird", "labels": []}
    child = {"number": 303, "title": "c2", "body": "**依赖**: #302", "labels": [{"name": "gitbot:subtask"}]}
    assert m._subtask_ready(child) is False, "依赖状态未知时应保守等待"

    fake_gh.issues[305] = {"number": 305, "title": "p", "body": "", "state": "weird", "labels": []}
    sat = {"number": 304, "title": "s", "body": "来源 #305", "labels": []}
    assert m._satellite_ready(sat) is False, "父任务状态未知时应保守等待"


def test_satellite_ready_handles_missing_and_unreadable_parent(machine_factory, fake_gh, monkeypatch):
    from gitbot.orchestrator.github_ops import GithubAPIError

    m = machine_factory()
    sat = {"number": 304, "title": "s", "body": "来源 #305", "labels": []}

    def raise404(n):
        raise GithubAPIError("not found", 404)

    monkeypatch.setattr(fake_gh, "get_issue", raise404)
    assert m._satellite_ready(sat) is True, "父单已删除：放行卫星单"

    def raise502(n):
        raise GithubAPIError("bad gateway", 502)

    monkeypatch.setattr(fake_gh, "get_issue", raise502)
    assert m._satellite_ready(sat) is False, "父单瞬时不可读：保守等待，避免重复实施"

    def raise_key(n):
        raise KeyError(n)

    monkeypatch.setattr(fake_gh, "get_issue", raise_key)
    assert m._satellite_ready(sat) is False, "未知读取异常：保守等待，不得炸断整轮选题"


def test_llm_chat_and_tool_loop_tolerate_missing_content_attr():
    class _Msg:
        tool_calls = None

    resp = SimpleNamespace(choices=[SimpleNamespace(message=_Msg())], usage=None)
    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    llm.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: resp))
    )
    assert llm.chat("s", "u") == ""
    assert llm.tool_loop("s", "u", [], {}, max_turns=1) == ""


def test_pr_self_heal_requires_exact_branch_name(machine_factory, fake_gh, settings):
    settings.raw["policy"] = {"autonomy": "full", "pr_self_heal": True, "max_fix_cycles": 3}
    fake_gh.issues[42] = {"number": 42, "title": "x", "body": "b", "state": "closed",
                          "labels": [{"name": "gitbot:target"}]}
    fake_gh.prs = [{"number": 9, "head": {"ref": "gitbot/issue-42-unrelated", "sha": "abc"}}]
    fake_gh.ci_failures = ["ci/test"]
    m = machine_factory()
    from gitbot.orchestrator.state import Phase

    st = BotState()
    assert m._pr_self_heal(st) is False, "带尾随后缀的分支不得触发其他 issue 的自愈"
    assert st.phase is Phase.WAITING_ISSUE and not st.checkpoints


def test_safety_net_pending_candidate_does_not_consume_budget(machine_factory, fake_gh, settings):
    settings.raw["policy"] = {"autonomy": "full", "revert_lookback": 1}
    fake_gh.commits = [
        {"sha": "tip", "message": "fix: latest"},
        {"sha": "pending", "message": "[gitbot] pending merge (#10) (#1)"},
        {"sha": "red", "message": "[gitbot] red merge (#11) (#2)"},
    ]
    fake_gh.ci_states = {"tip": "failing", "pending": "pending", "red": "failing"}
    m = machine_factory()
    st = BotState()
    assert m._safety_net_check(st) is True
    assert fake_gh.reverts == ["red"], "未终态候选不应占用回溯名额"


def test_prompt_and_template_reject_symlinked_directories(tmp_path, monkeypatch):
    from gitbot.orchestrator import llm as lm

    prompts_real = tmp_path / "prompts_real"
    prompts_real.mkdir()
    (prompts_real / "ok.md").write_text("PROMPT", encoding="utf-8")
    prompts_link = tmp_path / "prompts_link"
    prompts_link.symlink_to(prompts_real, target_is_directory=True)
    templates_real = tmp_path / "templates_real"
    templates_real.mkdir()
    (templates_real / "ok.md").write_text("TEMPLATE", encoding="utf-8")
    templates_link = tmp_path / "templates_link"
    templates_link.symlink_to(templates_real, target_is_directory=True)
    monkeypatch.setattr(lm, "PROMPTS_DIR", prompts_link)
    monkeypatch.setattr(lm, "TEMPLATES_DIR", templates_link)

    llm = LLM.__new__(LLM)
    with pytest.raises(FileNotFoundError):
        llm.load_prompt("ok")
    assert lm.read_template("ok") == ""


def test_restore_checkpoint_parses_quoted_boolean_policy(machine_factory):
    m = machine_factory()
    st = BotState()
    m._restore_checkpoint(st, {"phase": "review", "require_all_approvals": "false"})
    assert st.require_all_approvals is False, "断点恢复不得把字符串 false 当 True"


def test_waiting_normalizes_string_issue_number_and_missing_title(machine_factory, fake_gh):
    fake_gh.issues[77] = {"number": "77", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = BotState()
    assert m._waiting(st) is True
    assert st.issue_number == 77 and isinstance(st.issue_number, int)
    assert st.issue_title == ""


def test_autonomy_setting_is_normalized(machine_factory, settings):
    m = machine_factory()
    st = BotState()
    st.artifacts["is_bug"] = True
    settings.raw["policy"] = {"autonomy": "  MANUAL  "}
    assert m._gate_allows_autobuild(st) is False
    settings.raw["policy"] = {"autonomy": " Full "}
    assert m._gate_allows_autobuild(st) is True


def test_save_doc_rejects_path_traversal_issue_number(tmp_path, monkeypatch):
    from gitbot.orchestrator import bots

    monkeypatch.setattr(bots, "DOCS_DIR", tmp_path / "docs")
    outside = tmp_path / "evil"
    for bad in ("../../evil", -1, True, None):
        with pytest.raises(ValueError, match="issue 编号"):
            bots.save_doc(bad, "note.md", "x")
    assert not outside.exists()


def test_pr_self_heal_cap_checkpoint_keeps_issue_metadata(machine_factory, fake_gh, settings):
    from gitbot.orchestrator.state import Phase

    settings.raw["policy"] = {"autonomy": "full", "pr_self_heal": True, "max_fix_cycles": 1}
    fake_gh.issues[95] = {"number": 95, "title": "bugfix", "body": "b", "state": "closed",
                          "labels": [{"name": "gitbot:bug"}, {"name": "gitbot:subtask"}]}
    fake_gh.prs = [{"number": 9, "head": {"ref": "gitbot/issue-95", "sha": "abc"}}]
    fake_gh.ci_failures = ["ci/test"]
    st = BotState()
    st.heal_attempts["95"] = 1  # 下一次即超限 park
    m = machine_factory()
    assert m._pr_self_heal(st) is True
    ck = st.checkpoints["95"]
    assert ck["phase"] == Phase.FIX.value
    assert ck["artifacts"].get("is_bug") is True and ck["artifacts"].get("is_subtask") is True
    assert "ci/test" in ck["artifacts"].get("fix_context", "")
