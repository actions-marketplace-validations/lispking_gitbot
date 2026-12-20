"""共享测试假件：FakeGH / FakeLLM 与环境隔离。"""
from __future__ import annotations

import pytest

from gitbot.orchestrator.config import load_settings
from gitbot.orchestrator.state import BotState


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    """每个测试一套干净的凭据环境与落盘目录。"""
    monkeypatch.setenv("GITBOT_BASE_URL", "https://gw.example.com/v1")
    monkeypatch.setenv("GITBOT_API_KEY", "sk-test-key")
    monkeypatch.setenv("GITBOT_MODEL", "test-model")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.delenv("GITBOT_CODE_ROOT", raising=False)
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)

    from gitbot.orchestrator import state as state_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(state_mod, "STATE_DIR", state_dir)
    monkeypatch.setattr(state_mod, "STATE_PATH", state_dir / "state.json")
    monkeypatch.setattr(state_mod, "EVENTS_PATH", state_dir / "events.jsonl")

    # 过程文档也落临时目录，避免测试污染仓库
    from gitbot.orchestrator import bots as bots_mod

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    monkeypatch.setattr(bots_mod, "DOCS_DIR", docs_dir)
    yield


class FakeGH:
    """行为对齐 orchestrator.github_ops.Github 的测试替身（按 label 过滤）。"""

    repo = "o/r"
    branch = "main"
    token = "t"

    def __init__(self):
        self.issues: dict[int, dict] = {}
        self.created: list[tuple] = []
        self.comments: dict[int, list[dict]] = {}
        self.labels_added: dict[int, list[str]] = {}
        self.labels_removed: list[tuple] = []
        self.closed: list[int] = []
        self.prs: list[dict] = []
        self.closed_prs: list[dict] = []  # state=all 时可见（含 merged_at 字段判是否已合并）
        self.commits: list[dict] = []
        self.reverts: list[str] = []
        self.revert_result = True
        self.ci_failures: list[str] = []
        self.merged: list[int] = []
        self.merge_result = True
        self.merge_commit_titles: list = []
        self.commit_messages: list[str] = []  # commit_and_push 的消息记录（勿与 list_commits 混用）
        self.commit_roles: list = []
        self._cid = 1000

    def list_issues(self, labels=None, state="open"):
        out = [
            i for i in self.issues.values()
            if state == "all" or i.get("state", "open") == "open"
        ]
        if labels:
            out = [i for i in out if any(lbl["name"] in labels for lbl in i.get("labels", []))]
        return out

    def get_issue(self, n):
        return self.issues[n]

    def get_comments(self, n):
        return self.comments.get(n, [])

    def add_comment(self, n, body, cid=None, association="OWNER"):
        self._cid += 1
        self.comments.setdefault(n, []).append({
            "id": cid or self._cid,
            "body": body,
            "author_association": association,
        })

    def comment(self, n, body):
        self.add_comment(n, body, association="OWNER")

    def create_issue(self, title, body, labels):
        num = 100 + len(self.created)
        self.created.append((num, title, labels))
        self.issues[num] = {
            "number": num,
            "title": title,
            "body": body,
            "state": "open",
            "labels": [{"name": lbl} for lbl in labels],
        }
        return num

    def add_labels(self, n, labels):
        self.labels_added.setdefault(n, []).extend(labels)
        names = {lbl["name"] for lbl in self.issues[n]["labels"]}
        self.issues[n]["labels"] += [{"name": lbl} for lbl in labels if lbl not in names]

    def remove_label(self, n, label):
        self.labels_removed.append((n, label))
        self.issues[n]["labels"] = [x for x in self.issues[n]["labels"] if x["name"] != label]

    def close_issue(self, n, comment=None):
        self.closed.append(n)
        if n in self.issues:
            self.issues[n]["state"] = "closed"

    def create_pr(self, title=None, body=None, head=None, base=None):
        num = 7 + len(self.prs)  # 每个 PR 唯一编号
        pr = {"number": num, "html_url": f"http://pr/{num}", "head": {"ref": (head or "").split(":")[-1], "sha": "sha1"}}
        self.prs.append(pr)
        return pr

    def find_pr(self, head=None, base=None, state="open"):
        ref = (head or "").split(":")[-1]
        pool = list(self.prs) + (list(self.closed_prs) if state == "all" else [])
        for pr in pool:
            if (pr.get("head") or {}).get("ref", "") == ref:  # 精确匹配（issue-1 不命中 issue-10）
                return pr
        return None

    def merge_pr(self, n, commit_title=None):
        self.merged.append(n)
        self.merge_commit_titles.append(commit_title)
        return self.merge_result

    def configure_git(self):
        pass

    def commit_and_push(self, message=None, branch=None, paths=None, role=None):
        self.commit_messages.append(message or "")
        self.commit_roles.append(role)
        return True

    def ensure_branch(self, name):
        pass

    def checkout_base(self):
        pass

    def list_open_prs(self):
        return list(self.prs)

    def list_commits(self, ref, limit=8):
        return list(getattr(self, "commits", []))[:limit]

    def revert_commit(self, sha):
        self.reverts.append(sha)
        return getattr(self, "revert_result", True)

    def get_ci_failures(self, ref):
        return list(self.ci_failures)

    def get_pr_diff(self, number, max_chars=20000):
        return getattr(self, "pr_diff", "diff --git a/x.py b/x.py\n+ok")

    def get_ci_state(self, ref):
        per_sha = getattr(self, "ci_states", None) or {}
        if ref in per_sha:
            return per_sha[ref]
        if self.ci_failures:
            return "failing"
        return getattr(self, "ci_state", "passing")

    def wait_for_ci(self, ref, timeout_seconds, interval=25):
        return self.get_ci_state(ref)


class FakeLLM:
    """可控评审口径的 LLM 替身；usage 可驱动预算熔断。"""

    def __init__(self):
        self.mode = "approve"  # approve | revise | revise_soft
        self.mode_by_prompt: dict[str, str] = {}  # prompt 名片段 -> 裁决
        self.calls = 0
        self.json_calls = 0
        self.usage = {"in": 0, "out": 0}
        self.triage_response = {"kind": "feature", "confidence": "high", "reason": "需求清晰"}
        self.diff_review_response = '{"findings": []}'

    def load_prompt(self, name):
        from gitbot.orchestrator.config import PROMPTS_DIR

        path = PROMPTS_DIR / f"{name}.md"
        body = path.read_text(encoding="utf-8") if path.exists() else ""
        return f"[prompt:{name}]\n{body}"

    def drain_usage(self):
        u = {"in": self.usage["in"], "out": self.usage["out"], "seconds": 0.0}
        self.usage = {"in": 0, "out": 0}
        return u

    def chat(self, system, user, **kw):
        self.calls += 1
        self.usage["in"] += 50
        self.usage["out"] += 100
        # 按 system 里的 prompt 名分流，避免 revise/开发任务因正文含 "findings" 拿到红队响应
        if "[prompt:redteam]" in system:
            return '{"metrics": {"attempted": 8, "escaped": 1, "false_rejects": 0}, "findings": []}'
        if "[prompt:diff-review]" in system:
            return self.diff_review_response
        if "verdict: approve / revise" in user:
            mode = self.mode
            for key, m in self.mode_by_prompt.items():
                if key in system:
                    mode = m
            if mode == "approve":
                return "verdict: approve\n无问题。"
            if mode == "revise_soft":
                return "verdict: revise\n风格上还有改进空间，无证据级问题。"
            return (
                "verdict: revise\n有问题。\n```json\n"
                '{"findings": [{"issue": "缺缓存层", "evidence": "tests/t.py::x", "severity": "high"}]}\n```'
            )
        return "ok"

    def chat_json(self, system, user, **kw):
        self.json_calls += 1  # 分诊等走 chat_json 的路径也要计入消耗，防假绿
        if "[prompt:triage]" in system:
            return dict(self.triage_response)
        if "[prompt:brainstorm]" in system:
            return {"ideas": []}
        return {"selected": "A", "rationale": "r", "alternatives": []}

    def tool_loop(self, *a, **kw):
        self.calls += 1  # 开发/测试内置循环也计入，防「零 LLM 消耗」断言失明
        return "完成\nVERDICT: PASS"


@pytest.fixture
def fake_gh():
    return FakeGH()


@pytest.fixture
def fake_llm():
    return FakeLLM()


@pytest.fixture
def settings():
    s = load_settings()
    s.raw.setdefault("workflow", {})["brainstorm_every_n_runs"] = 999
    s.raw["policy"] = {"autonomy": "full", "max_fix_cycles": 3}
    return s


@pytest.fixture
def machine_factory(settings, fake_gh, fake_llm):
    from gitbot.orchestrator.machine import Machine

    def _make(gh=None, llm=None, s=None):
        return Machine(s or settings, gh or fake_gh, llm or fake_llm)

    return _make


@pytest.fixture
def make_state():
    def _make(num=7, title="t", labels=("gitbot:target",), phase=None):
        st = BotState()
        if num:
            from gitbot.orchestrator.state import reset_for_new_issue

            reset_for_new_issue(st, num, title)
            if "gitbot:bug" in labels:
                st.artifacts["is_bug"] = True
        if phase:
            st.phase = phase
        return st

    return _make


@pytest.fixture
def stub_agents(monkeypatch):
    """把开发/测试 bot 换成确定性替身，返回记录列表。"""
    from gitbot.orchestrator import bots

    calls = {"dev": 0, "test": 0, "test_pass": True}

    def dev(*a, **k):
        calls["dev"] += 1
        return "实现完成"

    def tester(*a, **k):
        calls["test"] += 1
        return ("报告\n" + ("VERDICT: PASS" if calls["test_pass"] else "VERDICT: FAIL"), calls["test_pass"])

    monkeypatch.setattr(bots, "developer_bot", dev)
    monkeypatch.setattr(bots, "tester_bot", tester)
    return calls
