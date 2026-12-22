"""/gitbot 指令：全阶段 stop/status/retry，评审门 approve/revise，挂起 issue 扫描。"""
from gitbot.orchestrator.state import Phase


def test_stop_works_outside_review(machine_factory, fake_gh, settings, stub_agents, make_state):
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(phase=Phase.IMPLEMENT)
    fake_gh.add_comment(7, "/gitbot stop", cid=11)
    result = m._dispatch_commands(st)
    assert result == "handled" and st.phase is Phase.DONE
    # 指令只消费一次
    st.phase = Phase.IMPLEMENT
    assert m._dispatch_commands(st) is None


def test_status_is_non_blocking_and_reports_cost(machine_factory, fake_gh, settings, make_state):
    m = machine_factory()
    st = make_state(phase=Phase.TEST)
    st.cost_tokens_in, st.cost_tokens_out, st.cost_usd = 10, 20, 0.1
    fake_gh.add_comment(7, "/gitbot status", cid=12)
    assert m._dispatch_commands(st) is None  # 继续本阶段
    assert st.phase is Phase.TEST
    body = fake_gh.comments[7][-1]["body"]
    assert "GitBot 状态" in body and "0.1" in body and "test" in body


def test_retry_resets_fix_counters(machine_factory, fake_gh, settings, make_state):
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open", "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(num=7, phase=Phase.FIX)
    st.fix_attempts = 2
    st.heal_attempts["7"] = 1
    fake_gh.add_labels(7, ["gitbot:needs-human"])
    fake_gh.add_comment(7, "/gitbot retry", cid=13)
    assert m._dispatch_commands(st) is None
    assert st.fix_attempts == 0 and st.heal_attempts["7"] == 0
    assert (7, "gitbot:needs-human") in fake_gh.labels_removed


def test_retry_reports_hint_during_stuck_review(machine_factory, fake_gh, settings, make_state):
    """审核僵持时 retry 不改变裁决：回复真实可用的指令，不再谎称自动流程恢复。"""
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open", "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(num=7, phase=Phase.REVIEW)
    st.artifacts["review_status"] = "stuck"
    fake_gh.add_comment(7, "/gitbot retry", cid=14)
    assert m._dispatch_commands(st) is None
    body = fake_gh.comments[7][-1]["body"]
    assert "stuck" in body and "/gitbot approve" in body and "自动流程恢复" not in body
    assert st.phase is Phase.REVIEW and st.artifacts["review_status"] == "stuck"


def test_retry_reports_hint_at_plan_gate(machine_factory, fake_gh, settings, make_state):
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open", "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(num=7, phase=Phase.REVIEW)
    st.artifacts["review_status"] = "approved"
    fake_gh.add_comment(7, "/gitbot retry", cid=15)
    assert m._dispatch_commands(st) is None
    body = fake_gh.comments[7][-1]["body"]
    assert "计划门" in body and "自动流程恢复" not in body


def test_approve_only_in_review(machine_factory, fake_gh, settings, make_state):
    m = machine_factory()
    st = make_state(phase=Phase.IMPLEMENT)
    fake_gh.add_comment(7, "/gitbot approve", cid=14)
    assert m._dispatch_commands(st) is None  # 非评审阶段：提示并继续
    assert any("仅在评审" in c["body"] for c in fake_gh.comments[7])

    st2 = make_state(phase=Phase.REVIEW)
    st2.artifacts["review_status"] = "stuck"
    fake_gh.add_comment(7, "/gitbot approve", cid=15)
    assert m._dispatch_commands(st2) == "handled"
    assert st2.phase is Phase.IMPLEMENT


def test_revise_requires_feedback_in_review(machine_factory, fake_gh, settings, monkeypatch, make_state):
    from gitbot.orchestrator import bots

    monkeypatch.setattr(bots, "revise_design", lambda *a, **k: "修订版")
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open", "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(phase=Phase.IMPLEMENT)
    fake_gh.add_comment(7, "/gitbot revise 加缓存", cid=16)
    assert m._dispatch_commands(st) is None
    assert st.phase is Phase.IMPLEMENT

    st2 = make_state(phase=Phase.REVIEW)
    fake_gh.add_comment(7, "/gitbot revise 加缓存", cid=17)
    assert m._dispatch_commands(st2) == "handled"
    assert st2.artifacts["human_feedback"] == "加缓存" and st2.review_round == 0


def test_unknown_command_consumed_once(machine_factory, fake_gh, settings, make_state):
    m = machine_factory()
    st = make_state(phase=Phase.TEST)
    fake_gh.add_comment(7, "/gitbot dance", cid=18)
    m._dispatch_commands(st)
    assert any("无法识别" in c["body"] for c in fake_gh.comments[7])
    assert m._dispatch_commands(st) is None  # 不重复回复


def test_parked_issue_retry_via_idle_sweep(machine_factory, fake_gh, settings, make_state):
    m = machine_factory()
    st = make_state(num=None) if False else __import__("gitbot.orchestrator.state", fromlist=["BotState"]).BotState()
    fake_gh.issues[40] = {
        "number": 40, "title": "挂起", "body": "y", "state": "open",
        "labels": [{"name": "gitbot:target"}, {"name": "gitbot:needs-human"}],
    }
    fake_gh.add_comment(40, "/gitbot retry", cid=19)
    assert m._sweep_parked_commands(st) is True
    assert (40, "gitbot:needs-human") in fake_gh.labels_removed
    # 恢复后下一次等待会重新选中它
    fake_gh.issues[40]["labels"] = [{"name": "gitbot:target"}]
    st2 = __import__("gitbot.orchestrator.state", fromlist=["BotState"]).BotState()
    m._waiting(st2)
    assert st2.issue_number == 40


def test_parked_status_reports_labels(machine_factory, fake_gh, settings, make_state):
    from gitbot.orchestrator.state import BotState

    m = machine_factory()
    st = BotState()
    fake_gh.issues[41] = {
        "number": 41, "title": "挂起", "body": "y", "state": "open",
        "labels": [{"name": "gitbot:bug"}, {"name": "gitbot:needs-human"}],
    }
    fake_gh.add_comment(41, "/gitbot status", cid=20)
    m._sweep_parked_commands(st)
    body = fake_gh.comments[41][-1]["body"]
    assert "非活动" in body and "gitbot:bug" in body


def test_command_consumed_only_after_success(machine_factory, fake_gh, settings, monkeypatch):
    """handler 中途失败不消费指令，下次运行可重试。"""
    from gitbot.orchestrator import bots

    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    from gitbot.orchestrator.state import BotState, reset_for_new_issue

    st = BotState()

    reset_for_new_issue(st, 7, "x")
    st.phase = Phase.REVIEW
    fake_gh.add_comment(7, "/gitbot revise 加缓存", cid=601)

    calls = {"n": 0}
    def boom(*a, **k):
        calls["n"] += 1
        raise RuntimeError("api down")
    monkeypatch.setattr(bots, "revise_design", boom)
    try:
        m._dispatch_commands(st)
    except RuntimeError:
        pass
    assert "7:601" not in st.consumed_comments, "失败的指令不得被消费"
    monkeypatch.setattr(bots, "revise_design", lambda *a, **k: "修订版")
    assert m._dispatch_commands(st) == "handled"
    assert "7:601" in st.consumed_comments


def test_stop_closes_issue(machine_factory, fake_gh, settings, stub_agents):
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    from gitbot.orchestrator.state import BotState, Phase, reset_for_new_issue

    st = BotState()
    reset_for_new_issue(st, 7, "x")
    st.phase = Phase.IMPLEMENT
    fake_gh.add_comment(7, "/gitbot stop", cid=602)
    m.run(st, steps=2)
    assert 7 in fake_gh.closed and fake_gh.issues[7]["state"] == "closed"


def test_commands_run_chronologically_latest_wins(machine_factory, fake_gh, settings, monkeypatch, make_state):
    """同批指令按时间正序执行，最新指令生效（旧 revise 不再推翻新 approve）。"""
    from gitbot.orchestrator import bots

    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    monkeypatch.setattr(bots, "revise_design", lambda *a, **k: "修订版")
    m = machine_factory()
    st = make_state(num=7, phase=Phase.REVIEW)
    st.artifacts["review_status"] = "stuck"
    fake_gh.add_comment(7, "/gitbot revise 加缓存", cid=801)   # 旧
    fake_gh.add_comment(7, "/gitbot approve", cid=802)        # 新
    assert m._dispatch_commands(st) == "handled"
    assert st.phase is Phase.IMPLEMENT, "最新指令 approve 应生效"
    assert "7:801" in st.consumed_comments and "7:802" in st.consumed_comments


def test_malformed_comment_ids_and_bodies_tolerated(machine_factory, fake_gh, make_state):
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(phase=Phase.IMPLEMENT)
    fake_gh.comments[7] = [
        {"id": "bad", "body": "/gitbot status", "author_association": "OWNER"},
        {"id": "9" * 5000, "body": "/gitbot status", "author_association": "OWNER"},
        {"id": 901, "body": 123, "author_association": ["OWNER"]},
        {"id": 902, "body": "/gitbot stop", "author_association": "OWNER"},
    ]
    assert m._dispatch_commands(st) == "handled"
    assert st.phase is Phase.DONE


def test_malformed_labels_tolerated_in_status_and_sweep(machine_factory, fake_gh, make_state):
    from gitbot.orchestrator.state import BotState

    m = machine_factory()
    make_state(phase=Phase.TEST)
    report = m._status_report(
        BotState(),
        {"number": 45, "labels": ["bad", None, {"name": 5}, {"name": "gitbot:bug"}]},
    )
    assert "gitbot:bug" in report and "非活动" in report
    fake_gh.issues[45] = {
        "number": 45, "title": "挂起", "body": "y", "state": "open",
        "labels": [None, "bad", {"name": 5}, {"name": "gitbot:needs-human"}],
    }
    fake_gh.add_comment(45, "/gitbot status", cid=910)
    assert m._sweep_parked_commands(BotState(), [fake_gh.issues[45]]) is False
    assert "非活动" in fake_gh.comments[45][-1]["body"]


def test_non_command_slash_prefix_and_malformed_comments_ignored(machine_factory, fake_gh, make_state):
    fake_gh.issues[7] = {"number": 7, "title": "x", "body": "y", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = make_state(phase=Phase.TEST)
    fake_gh.comments[7] = [
        "not-a-dict",
        None,
        {"id": 930, "body": "/gitbotfoo", "author_association": "OWNER"},
        {"id": 931, "body": "/gitbot status", "author_association": "OWNER"},
    ]
    assert m._dispatch_commands(st) is None
    assert st.phase is Phase.TEST
    assert "7:930" not in st.consumed_comments
    assert "7:931" in st.consumed_comments
    replies = [c for c in fake_gh.comments[7] if isinstance(c, dict)]
    assert not any("无法识别" in c.get("body", "") for c in replies)
    assert any("GitBot 状态" in c.get("body", "") for c in replies)


def test_parked_and_status_commands_normalize_string_issue_number(machine_factory, fake_gh):
    fake_gh.issues[77] = {"number": "77", "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:needs-human"}]}
    fake_gh.comments[77] = [{"id": 5, "body": "/gitbot retry", "author_association": "OWNER",
                             "created_at": "2026-01-01T00:00:00Z"}]
    from gitbot.orchestrator.state import BotState

    m = machine_factory()
    st = BotState()
    assert m._sweep_parked_commands(st, [fake_gh.issues[77]]) is True
    assert (77, "gitbot:needs-human") in fake_gh.labels_removed

    st.issue_number = 77
    report = m._status_report(st, {"number": "77", "labels": []})
    assert "阶段：" in report and "非活动" not in report


def test_advance_cursor_prunes_consumed_keys_before_cursor(machine_factory, fake_gh):
    """游标之前的已消费键随游标推进裁剪；同秒边界键保留，旧指令不得重放。"""
    from gitbot.orchestrator.state import BotState, reset_for_new_issue

    fake_gh.issues[64] = {"number": 64, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    fake_gh.comments[64] = [
        {"id": 1, "body": "/gitbot status", "author_association": "OWNER",
         "updated_at": "2026-01-01T00:00:00Z"},
        {"id": 2, "body": "/gitbot status", "author_association": "OWNER",
         "updated_at": "2026-01-01T00:01:00Z"},
    ]
    m = machine_factory()
    st = BotState()
    reset_for_new_issue(st, 64, "t")
    assert m._dispatch_commands(st) is None
    assert st.comments_since["64"] == "2026-01-01T00:01:00Z"
    assert "64:1" not in st.consumed_comments, "游标之前的已消费键须裁剪"
    assert "64:2" in st.consumed_comments, "与游标同秒的边界键须保留去重"
    fake_gh.comments[64].append(
        {"id": 3, "body": "/gitbot status", "author_association": "OWNER",
         "updated_at": "2026-01-01T00:01:00Z"}
    )
    assert m._dispatch_commands(st) is None
    replies = [c for c in fake_gh.comments[64] if "GitBot 状态" in c["body"]]
    assert len(replies) == 3, "同秒新指令须执行、边界旧指令不得重放"
    assert "64:1" not in st.consumed_comments
