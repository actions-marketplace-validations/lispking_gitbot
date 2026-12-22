"""评审证据化、裁决解析、红队 JSON 提取、上下文装箱。"""
from gitbot.orchestrator import bots
from gitbot.orchestrator.llm import box, estimate_tokens
from gitbot.orchestrator.state import BotState, Phase


def test_reviewer_prompts_put_json_after_prose():
    """审核提示词须与 _extract_payload「收尾结论优先」一致：正文在前、唯一 JSON 放文末。"""
    from gitbot.orchestrator.config import PROMPTS_DIR

    for name in ("reviewer_arch", "reviewer_security", "reviewer_dx"):
        text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        assert "之后写审核意见正文" not in text, name
        assert text.index("审核意见正文") < text.index("```json"), f"{name}: JSON 必须在正文之后"


def test_estimate_tokens_and_box_priority():
    # 英文约 4 字符/token；CJK 约 1 字符/token（旧实现一律 len//2 会把英文高估约一倍）
    assert estimate_tokens("hello world") == 3
    assert estimate_tokens("高优先级") == 4
    out = box([("高优先级", 4), ("低优先级", 4), ("中", 1)], 5)
    assert "高优先级" in out and "中" in out and "低优先级" not in out
    assert "丢弃" in out


def test_box_clips_overflow_instead_of_dropping_whole_item():
    out = box([("a" * 400, 100), ("b" * 400, 90)], 150)
    assert "a" * 400 in out
    assert "…（已截断）" in out and out.count("b") > 20
    assert "b" * 400 not in out
    assert "丢弃" not in out and "已截断" in out


def test_default_budget_keeps_requirements_design_and_fix_context():
    from gitbot.orchestrator.config import DEFAULTS

    items = [
        ("### requirements_summary\n" + "需" * 2000, 100),
        ("### fix_context\n" + "修" * 3000, 95),
        ("### design_summary\n" + "设" * 2000, 90),
    ]
    out = box(items, DEFAULTS["context"]["token_budget"])
    assert "需" * 2000 in out and "设" * 2000 in out and "修" * 3000 in out
    assert "截断" not in out and "丢弃" not in out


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


def test_revise_design_updates_design_path(fake_llm, make_state):
    st = make_state(phase=Phase.REVIEW)
    st.review_round = 2
    st.artifacts["design_path"] = "gitbot/docs/issue-7/02-design.md"
    st.artifacts["design_summary"] = "旧设计"
    out = bots.revise_design(fake_llm, {"number": 7, "title": "x", "body": "y"}, st)
    assert out and st.artifacts["design_path"] == "gitbot/docs/issue-7/02-design-rev2.md"
    assert st.artifacts["design_summary"] == out[:2000]


def test_revise_design_keeps_history_on_repeated_round(fake_llm, make_state):
    """人工反复 revise 会把轮次重置为 0：重名修订稿自动加序号，不覆盖旧稿。"""
    st = make_state(phase=Phase.REVIEW)
    st.review_round = 0
    issue = {"number": 7, "title": "x", "body": "y"}
    bots.revise_design(fake_llm, issue, st)
    assert st.artifacts["design_path"].endswith("/02-design-rev0.md")
    bots.revise_design(fake_llm, issue, st)
    assert st.artifacts["design_path"].endswith("/02-design-rev0-2.md")
    d = bots.DOCS_DIR / "issue-7"
    assert (d / "02-design-rev0.md").is_file() and (d / "02-design-rev0-2.md").is_file()


def test_reviewer_round_keeps_docs_after_round_reset(fake_llm, make_state):
    """轮次重置后再次跑到同一轮号：旧评审记录保留，新记录另存 -2。"""
    st = make_state(phase=Phase.REVIEW)
    issue = {"number": 7, "title": "x", "body": "y"}
    st.review_round = 1
    bots.reviewer_round(fake_llm, issue, st)
    st.review_round = 1  # 模拟人工 revise 重置轮次后重新审核
    bots.reviewer_round(fake_llm, issue, st)
    d = bots.DOCS_DIR / "issue-7"
    assert (d / "03-review-round-1.md").is_file()
    assert (d / "03-review-round-1-2.md").is_file()


def test_unique_doc_name_versions_collisions_only():
    from gitbot.orchestrator import bots

    bots.save_doc(8, "04-implementation-fix-1.md", "old")
    assert bots.unique_doc_name(8, "04-implementation-fix-1.md") == "04-implementation-fix-1-2.md"
    assert bots.unique_doc_name(8, "fresh.md") == "fresh.md"
    assert bots.unique_doc_name(8, "../escape.md") == "../escape.md"  # 非法名交 save_doc 拒绝


def test_evidence_less_reject_is_downgraded(fake_llm, make_state):
    """只写 verdict: reject 却拿不出证据的反对票不得阻塞僵持早停。"""
    orig = fake_llm.chat

    def chat(system, user, **kw):
        if "[prompt:reviewer_security]" in system:
            return "verdict: reject\n感觉不行，但没有证据。"
        return orig(system, user, **kw)

    fake_llm.chat = chat
    st = make_state(phase=Phase.REVIEW)
    st.review_round = 1
    st.artifacts["design_summary"] = "设计"
    outcome = bots.reviewer_round(fake_llm, {"number": 7, "title": "x", "body": "y"}, st)
    assert outcome["rejects"] == 0, "无证据 reject 不应计为硬性反对"
    assert outcome["new_findings"] == 0 and outcome["open_high"] == 0
    assert outcome["result"] == "revise"  # 仍非全票，但可被 stagnant_rounds 早停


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


def test_extract_payload_nested_json_in_fence():
    """嵌套 JSON 的栅栏块必须整体解码（非贪婪正则不能截断到第一个 `}`）。"""
    text = (
        '红队结论：\n```json\n'
        '{"metrics": {"attempted": 3, "escaped": 0, "false_rejects": 0}, '
        '"findings": [{"title": "注入", "severity": "high"}]}\n```'
    )
    data = bots._extract_payload(text)
    assert data["metrics"]["attempted"] == 3
    assert data["findings"] == [{"title": "注入", "severity": "high"}]


def test_extract_payload_wrapper_key_with_nested_findings():
    """外层包裹非目标键（如 report）时也要能找到嵌套的 findings/metrics。"""
    text = (
        '```json\n'
        '{"report": "总体安全", "findings": [{"title": "x"}], '
        '"metrics": {"attempted": 1, "escaped": 0, "false_rejects": 0}}\n```'
    )
    data = bots._extract_payload(text)
    assert data["findings"] == [{"title": "x"}]
    assert data["metrics"]["attempted"] == 1


def test_extract_payload_inline_wrapper_key():
    """行内（无栅栏）外层包裹键的 JSON 同样要能解析出 findings。"""
    text = '前置说明 {"report": "总体安全", "findings": [{"title": "x"}]} 结束'
    data = bots._extract_payload(text)
    assert data["findings"] == [{"title": "x"}]


def test_extract_payload_fence_with_prose_prefix():
    """栅栏内 JSON 前有说明文字时也要能解析。"""
    text = '```json\n报告如下： {"report": "ok", "findings": [{"title": "y"}]}\n```'
    data = bots._extract_payload(text)
    assert data["findings"] == [{"title": "y"}]


def test_redteam_metrics_tolerate_garbage_values(fake_llm):
    """指标字段是脏数据（非数字）时不得让整条流水线崩溃，按 0 计。"""
    from gitbot.orchestrator.state import BotState

    st = BotState()
    orig = bots._extract_payload
    bots._extract_payload = lambda text: {
        "metrics": {"attempted": "很多", "escaped": None, "false_rejects": [1]},
        "findings": [],
    }
    try:
        _report, findings = bots.redteam_bot(fake_llm, {"number": 1, "title": "t", "body": "b"}, st)
    finally:
        bots._extract_payload = orig
    assert findings == []
    assert st.redteam_metrics["escape_rate"] == 0.0


def test_extract_payload_example_findings_not_used_as_conclusion():
    """示例 findings 块 + 结论只含 metrics → 取结论（无 findings 键），红队按解析失败转人工。"""
    text = (
        '格式示例：\n```json\n{"findings": [{"title": "示例不要用"}]}\n```\n'
        '结论：\n```json\n{"metrics": {"attempted": 2, "escaped": 0}}\n```'
    )
    data = bots._extract_payload(text)
    assert data is not None
    assert "findings" not in data, "示例 findings 不得被当结论"
    assert data["metrics"]["attempted"] == 2


def test_extract_payload_nested_fragment_not_preferred_over_outer():
    """外层含 findings 的对象不被内层 metrics 片段抢走（取最外层）。"""
    text = '{"findings": [{"title": "real"}], "note": {"metrics": {"attempted": 1}}}'
    data = bots._extract_payload(text)
    assert data["findings"] == [{"title": "real"}]


def test_reviewers_speak_in_parallel():
    """三位审核人必须并发发言：串行执行会卡在 Barrier 上超时。"""
    import threading

    from gitbot.orchestrator.state import BotState

    st = BotState()
    st.artifacts["design_summary"] = "设计"
    st.review_round = 1

    barrier = threading.Barrier(3, timeout=10)

    class ParallelLLM:
        def __init__(self):
            self.mode = "approve"

        def load_prompt(self, name):
            return f"[prompt:{name}]"

        def chat(self, system, user, **kw):
            barrier.wait()  # 三方到齐才放行；串行必然 BrokenBarrierError
            return "verdict: approve\n无问题。"

        def drain_usage(self):
            return {"in": 0, "out": 0, "seconds": 0.0}

    outcome = bots.reviewer_round(ParallelLLM(), {"number": 7, "title": "t", "body": "b"}, st)
    assert outcome["total"] == 3 and outcome["result"] == "approve"
    assert [r["reviewer"] for r in st.review_log] == list(bots.REVIEWERS)


def test_register_findings_counts_only_new():
    st = BotState()
    n1 = bots._register_findings(st, "架构师", 1, [{"issue": "a", "evidence": "e", "severity": "low"}])
    n2 = bots._register_findings(st, "架构师", 2, [{"issue": "a", "evidence": "e2", "severity": "low"}])
    n3 = bots._register_findings(st, "架构师", 2, [{"issue": "b", "evidence": "e", "severity": "low"}])
    assert (n1, n2, n3) == (1, 0, 1), "reopen 不计新增，早停判据只看新问题"


def test_redteam_rejects_non_object_findings_and_clears_stale_metrics():
    class _LLM:
        def __init__(self, reply):
            self.reply = reply

        def load_prompt(self, name):
            return "p"

        def chat(self, *a, **k):
            return self.reply

    issue = {"number": 1, "title": "t", "body": "b"}
    st = BotState()
    _, findings = bots.redteam_bot(_LLM('```json\n{"findings": ["坏条目"]}\n```'), issue, st)
    assert findings is None, "findings 含非对象条目须按解析失败转人工，不得放任崩溃/放行"
    st.redteam_metrics = {"escaped": 9}
    _, findings = bots.redteam_bot(_LLM('```json\n{"findings": [], "metrics": "oops"}\n```'), issue, st)
    assert findings == [] and st.redteam_metrics == {}, "脏指标不得沿用上一轮旧值"


def test_brainstorm_tolerates_bad_convergence_payload():
    class _LLM:
        def __init__(self, payload=None, error=False):
            self.payload = payload
            self.error = error

        def load_prompt(self, name):
            return "p"

        def chat(self, *a, **k):
            return "发言"

        def chat_json(self, *a, **k):
            if self.error:
                raise ValueError("bad json")
            return self.payload

    assert bots.brainstorm_bot(_LLM({"ideas": "not-a-list"}), BotState()) == []
    assert bots.brainstorm_bot(_LLM(error=True), BotState()) == []
    mixed = [{"title": "ok"}, "bad"]
    assert bots.brainstorm_bot(_LLM({"ideas": mixed}), BotState()) == [{"title": "ok"}]


def test_split_diff_chunks_clamps_nonpositive_limit():
    chunks = bots.split_diff_chunks("abcdef", max_chars=0)
    assert "".join(chunks) == "abcdef" and all(len(c) == 1 for c in chunks)


def test_diff_review_rejects_non_object_findings():
    class _LLM:
        def load_prompt(self, name):
            return "p"

        def chat(self, *a, **k):
            return '```json\n{"findings": ["坏条目"]}\n```'

    report, findings = bots.diff_review_bot(_LLM(), {"number": 2, "title": "t", "body": "b"}, BotState(), "diff --git a b")
    assert "坏条目" in report and findings is None


def test_parse_review_response_tolerates_non_list_findings():
    for raw in ('{"findings": 123}', '{"findings": {"issue": "x"}}'):
        verdict, findings = bots.parse_review_response(f"verdict: revise\n```json\n{raw}\n```")
        assert verdict == "revise" and findings == []


def test_analyst_tolerates_non_list_subtasks(fake_llm, monkeypatch):
    monkeypatch.setattr(fake_llm, "chat", lambda *a, **k: '分析完成 {"subtasks": 7}')
    st = BotState()
    bots.analyst_bot(fake_llm, {"number": 1, "title": "t", "body": "b"}, st)
    assert "subtasks" not in st.artifacts


def test_redteam_metrics_tolerate_infinite_values(fake_llm):
    from gitbot.orchestrator.state import BotState

    st = BotState()
    orig = bots._extract_payload
    bots._extract_payload = lambda text: {
        "metrics": {"attempted": float("inf"), "escaped": 1e999, "false_rejects": True},
        "findings": [],
    }
    try:
        bots.redteam_bot(fake_llm, {"number": 1, "title": "t", "body": "b"}, st)
    finally:
        bots._extract_payload = orig
    assert st.redteam_metrics["attempted"] == 0
    assert st.redteam_metrics["escaped"] == 0
    assert st.redteam_metrics["false_rejects"] == 0
    assert st.redteam_metrics["escape_rate"] == 0.0


def test_review_severity_is_normalized_and_blocks_existing_high(fake_llm, make_state):
    _, findings = bots.parse_review_response(
        'verdict: revise\n{"findings": [{"issue": "x", "evidence": "a.py:1", "severity": "HIGH"}]}'
    )
    assert findings[0]["severity"] == "high"
    _, findings2 = bots.parse_review_response(
        'verdict: revise\n{"findings": [{"issue": "x", "evidence": "a.py:1", "severity": "CRITICAL"}]}'
    )
    assert findings2[0]["severity"] == "high"
    _, findings3 = bots.parse_review_response(
        'verdict: revise\n{"findings": [{"issue": "x", "evidence": "a.py:1", "severity": "weird"}]}'
    )
    assert findings3[0]["severity"] == "medium"

    st = make_state(phase=Phase.REVIEW)
    st.review_round = 1
    st.artifacts["design_summary"] = "设计"
    st.review_findings = [
        {"id": 1, "reviewer": "外部", "issue": "遗留高危", "evidence": "e", "severity": "HIGH",
         "status": "open", "round": 1, "last_seen_round": 1}
    ]
    fake_llm.mode = "approve"
    outcome = bots.reviewer_round(fake_llm, {"number": 7, "title": "x", "body": "y"}, st)
    assert outcome["result"] == "revise", "大小写不一致的遗留 high finding 仍须拦截放行"


def test_register_findings_updates_escalated_severity():
    st = BotState()
    bots._register_findings(
        st, "架构师", 1,
        [{"issue": "同一个问题", "evidence": "e1", "severity": "low"}],
    )
    bots._register_findings(
        st, "架构师", 2,
        [{"issue": "同一个问题", "evidence": "e2", "severity": "high"}],
    )
    assert st.review_findings[0]["severity"] == "high"


def test_high_severity_supports_legacy_aliases():
    assert bots._is_high_severity({"severity": "blocker"}) is True
    assert bots._is_high_severity({"severity": "FATAL"}) is True
    assert bots._is_high_severity({"severity": "weird"}) is False


def test_repeated_stage_runs_keep_every_process_doc(fake_llm, make_state):
    """同一阶段重跑（ops/redteam/diff_review/brainstorm/需求/设计）不得覆盖旧过程文档。"""
    issue = {"number": 7, "title": "x", "body": "y"}
    st = make_state(phase=Phase.OPS)
    bots.ops_bot(fake_llm, issue, st)
    bots.ops_bot(fake_llm, issue, st)
    bots.redteam_bot(fake_llm, issue, st)
    bots.redteam_bot(fake_llm, issue, st)
    bots.diff_review_bot(fake_llm, issue, st, "diff --git a/x b/x\n")
    bots.diff_review_bot(fake_llm, issue, st, "diff --git a/x b/x\n")
    bots.brainstorm_bot(fake_llm, st)
    bots.brainstorm_bot(fake_llm, st)
    bots.analyst_bot(fake_llm, issue, st)
    bots.analyst_bot(fake_llm, issue, st)
    bots.architect_bot(fake_llm, issue, st)
    bots.architect_bot(fake_llm, issue, st)
    d = bots.DOCS_DIR / "issue-7"
    for base in (
        "01-requirements", "02-design", "06-release-checklist",
        "07-redteam-report", "08-diff-review",
    ):
        assert (d / f"{base}.md").is_file(), base
        assert (d / f"{base}-2.md").is_file(), f"{base} 重跑必须另存 -2 而非覆盖"
    assert (bots.DOCS_DIR / "issue-0" / "brainstorm.md").is_file()
    assert (bots.DOCS_DIR / "issue-0" / "brainstorm-2.md").is_file()
    assert st.artifacts["requirements_path"].endswith("/01-requirements-2.md")
    assert st.artifacts["design_path"].endswith("/02-design-2.md")
    assert st.artifacts["redteam_report_path"].endswith("/07-redteam-report-2.md")


def test_latest_doc_helpers_pick_highest_round_or_sequence():
    d = bots.DOCS_DIR / "issue-88"
    d.mkdir(parents=True)
    (d / "01-requirements.md").write_text("需求 v1", encoding="utf-8")
    (d / "01-requirements-2.md").write_text("需求 v2", encoding="utf-8")
    (d / "01-requirements-10.md").write_text("需求 v10", encoding="utf-8")
    assert bots.latest_requirements_doc(88) == ("01-requirements-10.md", "需求 v10")
    (d / "02-design.md").write_text("设计 v1", encoding="utf-8")
    (d / "02-design-2.md").write_text("设计 v2", encoding="utf-8")
    assert bots.latest_design_doc(88) == ("02-design-2.md", "设计 v2"), "重名顺延稿须被识别"
    (d / "02-design-rev1.md").write_text("修订 v1", encoding="utf-8")
    assert bots.latest_design_doc(88) == ("02-design-rev1.md", "修订 v1")
    (d / "02-design-rev1-2.md").write_text("修订 v1-2", encoding="utf-8")
    assert bots.latest_design_doc(88) == ("02-design-rev1-2.md", "修订 v1-2")
    assert bots.latest_requirements_doc(999) == ("", "")
    assert bots.latest_requirements_doc(True) == ("", "")


def test_latest_design_doc_prefers_rev0_over_base():
    """/gitbot revise 会把 review_round 归零写出 02-design-rev0.md，不得按文件名选回旧基线稿。"""
    d = bots.DOCS_DIR / "issue-87"
    d.mkdir(parents=True)
    (d / "02-design.md").write_text("原始设计", encoding="utf-8")
    (d / "02-design-rev0.md").write_text("人工修订后的设计", encoding="utf-8")
    assert bots.latest_design_doc(87) == ("02-design-rev0.md", "人工修订后的设计")


def test_revise_design_boxes_oversized_review_context(fake_llm, make_state):
    """revise_design 的评审意见上下文须装箱：超长 review_log 不得整段灌进 prompt。"""
    st = make_state(phase=Phase.REVIEW)
    st.review_round = 3
    st.review_log = [
        {"round": i, "reviewer": "架构师", "verdict": "revise", "comments": "评" * 2000}
        for i in range(1, 10)
    ]
    captured = {}

    def chat(system, user, **kw):
        captured["user"] = user
        return "修订设计"

    fake_llm.chat = chat
    out = bots.revise_design(fake_llm, {"number": 7, "title": "x", "body": "y"}, st)
    assert out == "修订设计"
    user = captured["user"]
    assert len(user) < 6000, f"评审上下文未装箱，prompt 长度 {len(user)}"
    assert "截断" in user or "丢弃" in user
