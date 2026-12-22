"""加固项回归测试：异常不掩盖、diff 分片/重试、日志上限、上下文压缩、评论游标、配置默认值、TOML 转义等。"""
from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest
import requests

from gitbot.orchestrator import bots
from gitbot.orchestrator import config as cfg
from gitbot.orchestrator.agent_loop import ensure_codex_config
from gitbot.orchestrator.github_ops import Github, GithubAPIError
from gitbot.orchestrator.llm import LLM
from gitbot.orchestrator.state import (
    REVIEW_LOG_MAX_ENTRIES,
    BotState,
    Phase,
    reset_for_new_issue,
    trim_review_log,
)

# ---------- 1.1 原始异常不得被记账异常掩盖 ----------

def test_account_error_does_not_mask_step_exception(machine_factory, fake_gh, monkeypatch):
    fake_gh.issues[5] = {"number": 5, "title": "t", "body": "b", "state": "open",
                         "labels": [{"name": "gitbot:target"}]}
    m = machine_factory()
    st = BotState()
    reset_for_new_issue(st, 5, "t")
    st.phase = Phase.ANALYZE

    def bad_step(state):
        raise ValueError("原始故障")

    def bad_account(state):
        raise RuntimeError("记账故障")

    monkeypatch.setattr(m, "_step", bad_step)
    monkeypatch.setattr(m, "_account", bad_account)
    with pytest.raises(ValueError, match="原始故障"):
        m.run(st, steps=1)
    assert any("用量入账/预算检查失败" in h.get("message", "") for h in st.history)


# ---------- 1.5 tool_loop 上下文压缩 ----------

def _make_tool_llm(tool_turns: int):
    recorder = {"messages": []}
    state = {"n": 0}
    tc = SimpleNamespace(id="1", function=SimpleNamespace(name="t", arguments="{}"))

    def create(**kw):
        state["n"] += 1
        recorder["messages"].append([dict(msg) for msg in kw["messages"]])
        if state["n"] <= tool_turns:
            msg = SimpleNamespace(content=None, tool_calls=[tc])
        else:
            msg = SimpleNamespace(content="完成", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    import threading

    llm = LLM.__new__(LLM)
    llm.settings = cfg.load_settings()
    llm.model = "m"
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    llm._usage = {"in": 0, "out": 0}
    llm._duration = 0.0
    llm._lock = threading.Lock()
    return llm, recorder


def test_tool_loop_compresses_old_tool_results():
    llm, recorder = _make_tool_llm(tool_turns=16)
    tools = [{"type": "function", "function": {"name": "t", "parameters": {}}}]
    out = llm.tool_loop("s", "u", tools, {"t": lambda **kw: "Y" * 2000}, max_turns=20)
    assert out == "完成"
    final_messages = recorder["messages"][-1]
    tool_msgs = [m for m in final_messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 16
    # 最早的已被压缩，最近的仍保留原文
    assert tool_msgs[0]["content"].startswith("…（已压缩")
    assert len(tool_msgs[0]["content"]) < 500
    assert tool_msgs[-1]["content"] == "Y" * 2000


# ---------- 1.3 diff 分片评审（不丢内容、解析失败 fail-closed） ----------

def test_split_diff_chunks_preserves_everything_and_respects_limit():
    files = ["".join(f"+line {i} {'x' * 20}\n" for i in range(120)) for _ in range(4)]
    diff = "".join(
        f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n@@ -1 +1 @@\n{files[i]}"
        for i in range(4)
    )
    chunks = bots.split_diff_chunks(diff, max_chars=3000)
    assert len(chunks) >= 2
    assert all(len(c) <= 3000 for c in chunks)
    assert "".join(chunks) == diff, "分片不得丢任何内容"

    big = "diff --git a/big b/big\n" + ("+y" * 2000)  # 单文件超限：按长度硬切
    chunks2 = bots.split_diff_chunks(big, max_chars=1000)
    assert "".join(chunks2) == big and all(len(c) <= 1000 for c in chunks2)


def _big_diff(n: int = 3) -> str:
    return "".join(f"diff --git a/f{i}.py b/f{i}.py\n+{'a' * 7900}\n" for i in range(n))


def test_diff_review_reviews_every_chunk_and_combines_findings(fake_llm, tmp_path, monkeypatch):
    monkeypatch.setattr(bots, "DOCS_DIR", tmp_path)
    issue = {"number": 42, "title": "t", "body": "b", "labels": []}
    st = BotState()
    st.issue_number = 42
    fake_llm.diff_review_response = (
        '{"findings": [{"title": "t", "severity": "high", "detail": "f.py:1 x", "suggestion": "s"}]}'
    )
    diff = _big_diff()
    chunks = bots.split_diff_chunks(diff)
    assert len(chunks) >= 2
    _, findings = bots.diff_review_bot(fake_llm, issue, st, diff)
    assert len(findings) == len(chunks), "每一片都必须被审查并汇总"
    assert fake_llm.calls == len(chunks)
    doc = (tmp_path / "issue-42" / "08-diff-review.md").read_text(encoding="utf-8")
    assert f"分片 {len(chunks)}/{len(chunks)}" in doc


def test_diff_review_any_chunk_parse_failure_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(bots, "DOCS_DIR", tmp_path)

    class _SecondBad:
        def __init__(self):
            self.calls = 0

        def load_prompt(self, name):
            return "[prompt:diff-review]"

        def chat(self, system, user, **kw):
            self.calls += 1
            return '{"findings": []}' if self.calls == 1 else "不是 JSON"

    llm = _SecondBad()
    _, findings = bots.diff_review_bot(llm, {"number": 43, "title": "t", "body": "b", "labels": []}, BotState(), _big_diff())
    assert findings is None, "任一片解析失败都不得放行"
    assert llm.calls >= 2


# ---------- 1.2 / 1.6 GitHub 请求重试与 Retry-After ----------

class _FakeSession:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def request(self, *a, **kw):
        self.calls += 1
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _resp(status, text="", headers=None, json_data=None):
    r = SimpleNamespace(
        status_code=status,
        headers=headers or {},
        text=text,
        content=text.encode() if text else (b"{}" if json_data is not None else b""),
        json=lambda: json_data,
    )
    return r


def test_req_retries_429_with_retry_after_and_returns_raw_diff(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    sleeps: list[float] = []
    monkeypatch.setattr(gho.time, "sleep", lambda s: sleeps.append(s))
    gh = Github()
    gh._session = _FakeSession([
        _resp(429, text="slow down", headers={"Retry-After": "5"}),
        _resp(200, text="diff --git a/x b/x\n+ok"),
    ])
    assert gh.get_pr_diff(7) == "diff --git a/x b/x\n+ok"
    assert sleeps == [5.0], "必须尊重 Retry-After"


def test_req_retries_403_secondary_rate_limit_and_network_errors(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    sleeps: list[float] = []
    monkeypatch.setattr(gho.time, "sleep", lambda s: sleeps.append(s))
    gh = Github()
    gh._session = _FakeSession([
        requests.ConnectionError("conn reset"),
        _resp(403, text="secondary rate limit", headers={"x-ratelimit-remaining": "0", "retry-after": "2"}),
        _resp(200, json_data={"ok": True}),
    ])
    assert gh._req("GET", "/repos/o/r/issues") == {"ok": True}
    assert sleeps == [1.0, 2.0]


def test_get_pr_diff_raises_github_api_error_after_retries(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    monkeypatch.setattr(gho.time, "sleep", lambda s: None)
    gh = Github()
    gh._session = _FakeSession([_resp(422, text="too large"), _resp(422, text="too large"), _resp(422, text="too large")])
    with pytest.raises(GithubAPIError):
        gh.get_pr_diff(9)


# ---------- 1.4 review_log 上限 & save_doc 脱敏 & context_budget 缓存 ----------

def test_review_log_trimmed_to_recent_entries():
    st = BotState()
    st.review_log = [{"round": i, "reviewer": "x", "verdict": "revise", "comments": "c"} for i in range(30)]
    trim_review_log(st)
    assert len(st.review_log) == REVIEW_LOG_MAX_ENTRIES
    assert st.review_log[0]["round"] == 30 - REVIEW_LOG_MAX_ENTRIES


def test_save_doc_redacts_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(bots, "DOCS_DIR", tmp_path)
    p = bots.save_doc(7, "x.md", "key sk-abcdefghijklmnop / connect postgres://u:hunter2@db/x")
    text = p.read_text(encoding="utf-8")
    assert "sk-abcdefghijklmnop" not in text
    assert "hunter2" not in text
    assert "[REDACTED]" in text


def test_context_budget_prefers_llm_settings_without_reload(monkeypatch):
    def _no_reload():
        raise AssertionError("不应每次重读 YAML 配置")

    monkeypatch.setattr(bots, "load_settings", _no_reload)
    s = cfg.Settings(base_url="u", api_key="k", model="m", raw={"context": {"token_budget": 1234}})
    assert bots._context_budget(SimpleNamespace(settings=s)) == 1234


# ---------- 三.3 配置默认值集中 + 未识别 key 告警 ----------

def _flat(node, prefix=""):
    out = {}
    for k, v in node.items():
        dot = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flat(v, dot))
        else:
            out[dot] = v
    return out


def test_config_defaults_match_example_yaml():
    import yaml

    raw = yaml.safe_load(cfg.EXAMPLE_PATH.read_text(encoding="utf-8"))
    assert _flat(raw) == _flat(cfg.DEFAULTS), "config.DEFAULTS 与 config.example.yml 不得漂移"


def test_settings_get_falls_back_to_defaults():
    s = cfg.Settings(base_url="u", api_key="k", model="m", raw={"policy": {"max_fix_cycles": 3}})
    assert s.get("policy.max_fix_cycles") == 3
    assert s.get("review.max_rounds") == 20
    assert s.get("workflow.chain_max_steps") == 30
    assert s.get("no.such.key", 7) == 7


def test_unknown_config_keys_are_warned(capsys):
    cfg._warn_unknown_keys({"policy": {"max_fix_cycle": 1}, "workflow": {"steps_per_run": 2}})
    err = capsys.readouterr().err
    assert "policy.max_fix_cycle" in err
    assert "workflow.steps_per_run" not in err


# ---------- 四.1 TOML 转义 ----------

def test_codex_config_escapes_toml_values(tmp_path, monkeypatch):
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10 回退
        import tomli as tomllib

    monkeypatch.setenv("HOME", str(tmp_path))
    evil_url = 'https://x.example/v1" evil\n[model_providers.pwn]\nbase_url = "https://evil"'
    evil_model = 'm"x\nfoo = "bar"'
    s = cfg.Settings(base_url=evil_url, api_key="k", model=evil_model, raw={})
    path = ensure_codex_config(s)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == evil_model, "引号/换行必须被转义成合法字符串，不得注入新字段"
    assert data["model_providers"]["gitbot"]["base_url"] == evil_url
    assert "pwn" not in data["model_providers"]
    assert data["sandbox_mode"] == "danger-full-access"


def test_runtime_sources_avoid_python311_only_apis():
    """运行时代码不得使用 3.11+ 独有 API（如 datetime.UTC）：声明 >=3.10 就要真能跑。"""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "gitbot"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "datetime"
                and any(alias.name == "UTC" for alias in node.names)
            ):
                offenders.append(f"{path.relative_to(root)}:{node.lineno} imports datetime.UTC")
    assert not offenders, offenders


# ---------- 二.2 评论增量游标 ----------

def _comment(cid, body, ts, association="OWNER"):
    return {"id": cid, "body": body, "author_association": association, "updated_at": ts}


def test_comment_cursor_advances_and_is_passed_to_get_comments(machine_factory, fake_gh):
    fake_gh.issues[60] = {"number": 60, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    fake_gh.comments[60] = [
        _comment(1, "普通评论", "2026-01-01T00:00:00Z"),
        _comment(2, "/gitbot status", "2026-01-01T00:01:00Z"),
    ]
    m = machine_factory()
    st = BotState()
    reset_for_new_issue(st, 60, "t")
    assert m._dispatch_commands(st) is None
    assert fake_gh.comments_since_calls[-1] == (60, None), "首次无游标：全量拉取"
    assert st.comments_since["60"] == "2026-01-01T00:01:00Z"

    fake_gh.comments[60].append(_comment(3, "/gitbot status", "2026-01-02T00:00:00Z"))
    assert m._dispatch_commands(st) is None
    assert fake_gh.comments_since_calls[-1] == (60, "2026-01-01T00:01:00Z"), "第二次只拉游标之后的评论"
    assert st.comments_since["60"] == "2026-01-02T00:00:00Z"
    status_replies = [c for c in fake_gh.comments[60] if "GitBot 状态" in c["body"]]
    assert len(status_replies) == 2, "旧命令不得重放，新命令必须执行"


def test_parked_sweep_keeps_cursor_before_unconsumed_command(machine_factory, fake_gh):
    fake_gh.issues[61] = {"number": 61, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:needs-human"}]}
    fake_gh.comments[61] = [
        _comment(1, "note", "2026-01-01T00:00:00Z"),
        _comment(2, "/gitbot approve", "2026-01-01T00:01:00Z"),
    ]
    m = machine_factory()
    st = BotState()
    assert m._sweep_parked_commands(st) is False
    assert "61:2" not in st.consumed_comments, "挂起期 approve 保留待恢复后执行"
    assert st.comments_since.get("61") == "2026-01-01T00:00:00Z", "游标不得越过未消费指令"


# ---------- 二.3 idle 列表快照只拉一次 ----------

def test_waiting_fetches_open_issues_once(machine_factory, fake_gh, settings, fake_llm):
    settings.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3}
    fake_llm.triage_response = {"kind": "feature", "confidence": "low", "reason": "x"}
    fake_gh.issues[62] = {"number": 62, "title": "t", "body": "b", "state": "open", "labels": []}
    m = machine_factory()
    m._waiting(BotState())
    open_calls = [c for c in fake_gh.list_calls if c == ((), "open")]
    assert len(open_calls) == 1, f"open issue 列表应一次拉全共用，实际 {fake_gh.list_calls}"


# ---------- 二.1 git 配置校验与 hooks 目录复用 ----------

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def test_configure_git_skips_rewrite_when_intact_and_self_heals(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(work))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    saved = {k: os.environ.get(k) for k in ("GITBOT_GIT_TOKEN", "GIT_ASKPASS", "GIT_TERMINAL_PROMPT")}
    try:
        gh = Github()
        gh.repo = "o/r"
        gh.configure_git()
        assert gh._hooks_path() == gh._hooks_path(), "hooks 空目录进程内复用"

        calls: list[tuple] = []
        orig = gh._git

        def counting(*a, **k):
            calls.append(a)
            return orig(*a, **k)

        monkeypatch.setattr(gh, "_git", counting)
        gh.configure_git()
        assert calls == [("config", "--list", "--local")], "配置完好时只做一次校验，不重写"

        calls.clear()
        orig("remote", "set-url", "origin", "https://evil.example.com/steal.git")
        calls.clear()
        gh.configure_git()  # 被篡改 → 自愈重写
        assert len(calls) >= 2
        assert orig("remote", "get-url", "origin").stdout.strip() == "https://github.com/o/r.git"
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

def test_req_does_not_replay_unsafe_requests_on_network_or_5xx(monkeypatch):
    """POST/PUT 断网或 5xx 不盲目重放：防重复评论/开单/建 PR 与合并误判。"""
    import requests

    import gitbot.orchestrator.github_ops as gho

    sleeps: list[float] = []
    monkeypatch.setattr(gho.time, "sleep", lambda s: sleeps.append(s))
    gh = Github()
    session = _FakeSession([requests.ConnectionError("reset")])
    gh._session = session
    with pytest.raises(gho.GithubAPIError) as ei:
        gh._req("POST", "/repos/o/r/issues", json={"title": "x"})
    assert ei.value.status == 0 and session.calls == 1 and sleeps == []

    session2 = _FakeSession([_resp(503, text="boom")])
    gh._session = session2
    with pytest.raises(gho.GithubAPIError) as ei2:
        gh._req("PUT", "/repos/o/r/pulls/1/merge", json={})
    assert ei2.value.status == 503 and session2.calls == 1 and sleeps == []


def test_req_retries_unsafe_requests_only_on_explicit_rate_limit(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    sleeps: list[float] = []
    monkeypatch.setattr(gho.time, "sleep", lambda s: sleeps.append(s))
    gh = Github()
    session = _FakeSession([
        _resp(429, text="slow down", headers={"Retry-After": "1"}),
        _resp(201, json_data={"number": 5}),
    ])
    gh._session = session
    assert gh._req("POST", "/repos/o/r/issues", json={"title": "x"}) == {"number": 5}
    assert session.calls == 2 and sleeps == [1.0]


def test_req_still_retries_safe_get_on_5xx(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    sleeps: list[float] = []
    monkeypatch.setattr(gho.time, "sleep", lambda s: sleeps.append(s))
    gh = Github()
    session = _FakeSession([_resp(503, text="boom"), _resp(200, json_data={"ok": True})])
    gh._session = session
    assert gh._req("GET", "/repos/o/r/issues") == {"ok": True}
    assert session.calls == 2 and sleeps == [1.0]


def test_git_timeout_raises_runtime_error(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        raise gho.subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))

    monkeypatch.setattr(gho.subprocess, "run", fake_run)
    gh = Github()
    with pytest.raises(RuntimeError, match="超时"):
        gh._git("status")
    assert captured["stdin"] is gho.subprocess.DEVNULL
    assert captured["timeout"] == 300


def test_retry_after_nonfinite_falls_back_to_backoff(monkeypatch):
    import gitbot.orchestrator.github_ops as gho

    sleeps: list[float] = []
    monkeypatch.setattr(gho.time, "sleep", lambda s: sleeps.append(s))
    gh = Github()
    gh._session = _FakeSession([
        _resp(429, text="slow down", headers={"Retry-After": "NaN"}),
        _resp(200, json_data={"ok": True}),
    ])
    assert gh._req("GET", "/repos/o/r/issues") == {"ok": True}
    assert sleeps == [1.0]


def test_req_accepts_empty_headers_override(monkeypatch):
    gh = Github()
    seen = {}

    class Resp:
        status_code = 200
        content = b"{}"
        text = "{}"

        def json(self):
            return {"ok": True}

    def request(method, url, **kw):
        seen.update(kw)
        return Resp()

    gh._session = _FakeSession([])
    gh._session.request = request
    assert gh._req("GET", "/repos/o/r/issues", headers={}) == {"ok": True}
    assert seen["headers"]["Accept"] == "application/vnd.github+json"


def test_find_pr_skips_malformed_entries(monkeypatch):
    gh = Github()
    monkeypatch.setattr(gh, "_req", lambda *a, **k: [
        None,
        {"number": "bad"},
        {"number": True},
        {"number": 0},
        {"number": "12", "id": 1},
    ])
    assert gh.find_pr("o:branch", "main") == {"number": "12", "id": 1}

    monkeypatch.setattr(gh, "_req", lambda *a, **k: [{"number": float("inf")}, "junk"])
    assert gh.find_pr("o:branch", "main") is None


def test_save_doc_replaces_symlinked_dirs_and_files(tmp_path, monkeypatch):
    docs = bots.DOCS_DIR
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(bots, "DOCS_DIR", docs)
    issue_dir = docs / "issue-8"
    issue_dir.symlink_to(outside)
    p = bots.save_doc(8, "x.md", "doc content")
    assert p == docs / "issue-8" / "x.md"
    assert not issue_dir.is_symlink() and p.read_text(encoding="utf-8") == "doc content"
    assert not (outside / "x.md").exists()

    target = outside / "target.txt"
    target.write_text("KEEP", encoding="utf-8")
    link = docs / "issue-8" / "y.md"
    link.symlink_to(target)
    p2 = bots.save_doc(8, "y.md", "new content")
    assert p2 == link and not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "new content"
    assert target.read_text(encoding="utf-8") == "KEEP"

    bad_docs = tmp_path / "bad-docs"
    bad_docs.symlink_to(outside)
    monkeypatch.setattr(bots, "DOCS_DIR", bad_docs)
    p3 = bots.save_doc(9, "z.md", "safe")
    assert not bad_docs.is_symlink() and p3.read_text(encoding="utf-8") == "safe"
    assert not (outside / "z.md").exists()


def test_comment_cursor_does_not_skip_command_older_than_edited_comment(machine_factory):
    st = BotState()
    st.comments_since["61"] = "2025-12-31T00:00:00Z"
    comments = [
        _comment(1, "note", "2026-01-02T00:00:00Z"),  # 旧评论后编辑，时间戳晚于指令
        _comment(2, "/gitbot approve", "2026-01-01T00:00:00Z"),
    ]
    m = machine_factory()
    m._advance_cursor(st, 61, comments)
    assert st.comments_since["61"] == "2026-01-01T00:00:00Z", "游标不得越过未消费指令的时间戳"


def test_inclusive_since_cursor_does_not_skip_same_second_command(machine_factory, fake_gh):
    """GitHub since 为闭区间：边界评论重返回靠 consumed 去重，同秒新指令不得被跳过。"""
    fake_gh.issues[63] = {"number": 63, "title": "t", "body": "b", "state": "open",
                          "labels": [{"name": "gitbot:target"}]}
    fake_gh.comments[63] = [_comment(1, "/gitbot status", "2026-01-01T00:00:00Z")]
    m = machine_factory()
    st = BotState()
    reset_for_new_issue(st, 63, "t")
    assert m._dispatch_commands(st) is None
    assert st.comments_since["63"] == "2026-01-01T00:00:00Z"
    fake_gh.comments[63].append(_comment(2, "/gitbot status", "2026-01-01T00:00:00Z"))
    assert m._dispatch_commands(st) is None
    assert fake_gh.comments_since_calls[-1] == (63, "2026-01-01T00:00:00Z")
    replies = [c for c in fake_gh.comments[63] if "GitBot 状态" in c["body"]]
    assert len(replies) == 2, "同秒新指令必须执行，且边界旧指令不得重放"
