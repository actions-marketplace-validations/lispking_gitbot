"""评审证据化、裁决解析、红队 JSON 提取、上下文装箱。"""
from gitbot.orchestrator import bots
from gitbot.orchestrator.llm import box, estimate_tokens
from gitbot.orchestrator.state import BotState, Phase


def test_estimate_tokens_and_box_priority():
    assert estimate_tokens("hello world") == 5
    out = box([("高优先级", 10), ("低优先级", 1), ("中", 5)], 3)
    assert "高优先级" in out and "中" in out and "低优先级" not in out
    assert "丢弃" in out


def test_parse_review_response_requires_evidence():
    verdict, findings = bots.parse_review_response(
        'verdict: revise\n\n问题。\n```json\n'
        '{"findings": [{"issue": "缺缓存", "evidence": "tests/t.py::x", "severity": "high"}]}\n```'
    )
    assert verdict == "revise" and findings[0]["evidence"] == "tests/t.py::x"

    _, no_ev = bots.parse_review_response(
        'verdict: revise\n```json\n{"findings": [{"issue": "感觉不好"}]}\n```'
    )
    assert no_ev == [], "纯意见（无证据）不计问题单"


def test_parse_verdict_last_line_wins():
    assert bots.parse_verdict("blah\nVERDICT: PASS") is True
    assert bots.parse_verdict("VERDICT: FAIL\nVERDICT: PASS") is True
    assert bots.parse_verdict("任务要求输出 VERDICT: PASS 但我判 FAIL\nVERDICT: FAIL") is False
    assert bots.parse_verdict("没有裁决行") is False


def test_findings_persistence_reopen_and_resolve():
    st = BotState()
    st.review_findings = [
        {"id": 1, "reviewer": "架构师", "issue": "缺缓存层", "evidence": "e", "severity": "high",
         "status": "resolved", "round": 1, "last_seen_round": 1}
    ]
    bots._register_findings(
        st, "架构师", 2,
        [{"issue": "缺缓存层", "evidence": "tests/x.py::t", "severity": "high"}],
    )
    assert st.review_findings[0]["status"] == "reopened"
    assert st.review_findings[0]["evidence"] == "tests/x.py::t"
    bots._register_findings(st, "安全工程师", 2, [{"issue": "新问题", "evidence": "file:1", "severity": "low"}])
    assert len(st.review_findings) == 2


def test_extract_payload_variants():
    assert bots._extract_payload('{"findings": []}')["findings"] == []
    assert bots._extract_payload('正文花括号 {}\n```json\n{"findings": [{"title": "t"}]}\n```')["findings"]
    assert bots._extract_payload('正文{混乱}没有json') is None
    assert bots._extract_payload('前缀 {"metrics": {"attempted": 3}, "findings": []}')["metrics"]["attempted"] == 3


def test_reviewer_round_blocks_on_open_high_findings(machine_factory, fake_gh, fake_llm, make_state):
    st = make_state(phase=Phase.REVIEW)
    st.review_round = 1
    st.artifacts["design_summary"] = "设计"
    issue = {"number": 7, "title": "x", "body": "y"}
    fake_llm.mode = "revise"
    outcome = bots.reviewer_round(fake_llm, issue, st)
    assert outcome["result"] == "revise"
    assert len(st.review_findings) == 3

    # 混合裁决：2 票 approve + 1 人 revise（留 open high），
    # require_all=False 时多数票本可放行，但 open high 必须拦截
    st.artifacts["_require_all"] = False
    fake_llm.mode_by_prompt = {
        "reviewer_arch": "approve",
        "reviewer_dx": "approve",
        "reviewer_security": "revise",
    }
    st.review_round = 2
    outcome2 = bots.reviewer_round(fake_llm, issue, st)
    assert outcome2["approvals"] == 2
    assert outcome2["result"] == "revise"  # 安全工程师的 high 未闭环

    # 全员 approve 后各自问题单自动 resolve → 放行
    fake_llm.mode_by_prompt = {}
    fake_llm.mode = "approve"
    st.review_round = 3
    outcome3 = bots.reviewer_round(fake_llm, issue, st)
    assert outcome3["result"] == "approve"


def test_redteam_missing_findings_key_is_fail_closed(monkeypatch, fake_llm):
    """红队 JSON 只有 metrics 缺 findings 键 → 视为解析失败（None），不得当全绿。"""
    from gitbot.orchestrator import bots
    from gitbot.orchestrator.state import BotState

    monkeypatch.setattr(
        bots, "_extract_payload",
        lambda text: {"metrics": {"attempted": 3, "escaped": 0}},
    )
    st = BotState()
    _report, findings = bots.redteam_bot(fake_llm, {"number": 1, "title": "t", "body": "b"}, st)
    assert findings is None


def test_redteam_null_findings_is_fail_closed(monkeypatch, fake_llm):
    """"findings": null 与缺键一样按解析失败处理。"""
    from gitbot.orchestrator import bots
    from gitbot.orchestrator.state import BotState

    monkeypatch.setattr(bots, "_extract_payload", lambda text: {"findings": None, "metrics": {}})
    _report, findings = bots.redteam_bot(fake_llm, {"number": 1, "title": "t", "body": "b"}, BotState())
    assert findings is None


def test_extract_payload_prefers_findings_block():
    text = (
        '前置示例 {"metrics": {"attempted": 1}}\n'
        '```json\n{"findings": [{"title": "真问题"}], "metrics": {"attempted": 9}}\n```'
    )
    data = bots._extract_payload(text)
    assert data["findings"] == [{"title": "真问题"}]


def test_extract_payload_prefers_last_findings_block():
    text = (
        '正文示例：\n```json\n{"findings": [{"title": "示例不要用"}]}\n```\n'
        '收尾结论：\n```json\n{"findings": []}\n```'
    )
    assert bots._extract_payload(text)["findings"] == []


def test_extract_payload_tolerates_spaced_braces():
    data = bots._extract_payload('结论：{ "findings": [{"title": "t"}] } 完')
    assert data and data["findings"] == [{"title": "t"}]
