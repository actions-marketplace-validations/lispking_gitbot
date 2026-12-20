"""状态机：每次运行推进当前阶段一步。"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime
from typing import Any, ClassVar

from . import bots
from .agent_loop import _run_guarded, _scrub_env, drain_external_usage
from .config import WORKSPACE, Settings
from .github_ops import Github, GithubAPIError
from .llm import LLM
from .state import BotState, Phase, reset_for_new_issue, save_state

_LABEL_DEFAULTS = {
    "target": "gitbot:target",
    "idea": "gitbot:idea",
    "bug": "gitbot:bug",
    "subtask": "gitbot:subtask",
    "parent": "gitbot:parent",
    "in_progress": "gitbot:working",
    "done": "gitbot:done",
    "needs_human": "gitbot:needs-human",
    "triaged": "gitbot:triaged",
    "report": "gitbot:report",
}


def _write_doc(issue_num: int, name: str, content: str) -> None:
    bots.save_doc(issue_num, name, content)


def _parse_dep_indices(raw: Any) -> list[int]:
    """归一化 depends_on（[0,2] / ["0"] / 0 / "0,2" / "无"）为下标列表；坏值静默忽略。"""
    if raw is None:
        return []
    if isinstance(raw, bool):
        return []
    if isinstance(raw, int):
        return [raw] if raw >= 0 else []
    if isinstance(raw, str):
        s = raw.strip().strip("[]")
        if not s or s in {"无", "none", "None", "-"}:
            return []
        out = []
        for part in s.split(","):
            part = part.strip().strip("'\"")
            if part.isdigit():
                out.append(int(part))
        return out
    if isinstance(raw, (list, tuple)):
        out = []
        for item in raw:
            if isinstance(item, bool):
                continue
            if isinstance(item, int) and item >= 0:
                out.append(item)
            elif isinstance(item, str) and item.strip().isdigit():
                out.append(int(item.strip()))
        return out
    return []


class Machine:
    def __init__(self, settings: Settings, gh: Github, llm: LLM):
        self.settings = settings
        self.gh = gh
        self.llm = llm
        # 用户只覆盖部分标签键时不会丢默认值
        self.labels = {**_LABEL_DEFAULTS, **(settings.raw.get("labels") or {})}

    # ---------- 入口 ----------

    def run(self, state: BotState, steps: int | None = None) -> None:
        if steps is None:
            steps = int(self.settings.get("workflow.steps_per_run", 1))
        done = 0
        while done < steps:
            if state.phase is Phase.DONE:
                # 复位不消耗步数，使一次运行可连续处理多个 issue
                self.finish(state)
                continue
            try:
                progressed = self._step(state)
            finally:
                # 抛错也入账落盘：已烧的 tokens 不得随崩溃绕过预算熔断。
                # 嵌套 try：_account 熔断路径会调 GitHub API，它抛错不得吞掉原始异常、也不得跳过落盘
                try:
                    self._account(state)
                finally:
                    save_state(state)
            done += 1
            if not progressed:
                break  # 停顿（等人/空转）：链式续跑到此为止，不空烧步数

    def _step(self, state: BotState) -> bool:
        """推进一步。True=有进展可继续链式续跑；False=在等人/空转。"""
        if state.phase is Phase.WAITING_ISSUE:
            return self._waiting(state)
        # /gitbot 指令全阶段生效（stop/status/retry，评审阶段另有 approve/revise）
        if self._dispatch_commands(state) == "handled":
            return True
        if state.phase is Phase.BRAINSTORM:
            self._brainstorm(state)
        elif state.phase is Phase.ANALYZE:
            self._analyze(state)
        elif state.phase is Phase.DESIGN:
            self._design(state)
        elif state.phase is Phase.REVIEW:
            return self._review(state)
        elif state.phase is Phase.IMPLEMENT:
            self._implement(state)
        elif state.phase is Phase.TEST:
            self._test(state)
        elif state.phase is Phase.OPS:
            self._ops(state)
        elif state.phase is Phase.REDTEAM:
            return self._redteam(state)
        elif state.phase is Phase.FIX:
            self._fix(state)
        return True

    def _account(self, state: BotState) -> None:
        """成本三元组入账 + issue 级预算熔断（Terminal-Bench 式：tokens/时长/金额）。"""
        usage = self.llm.drain_usage()
        ext = drain_external_usage()
        add_in = int(usage.get("in", 0)) + int(ext.get("in", 0))
        add_out = int(usage.get("out", 0)) + int(ext.get("out", 0))
        state.cost_tokens_in += add_in
        state.cost_tokens_out += add_out
        rate = float(self.settings.get("budget.usd_per_1m_tokens", 2.0) or 0)
        total = state.cost_tokens_in + state.cost_tokens_out
        state.cost_usd = round(total / 1_000_000 * rate, 4)
        if add_in or add_out:
            state.stats["tokens_in"] = state.stats.get("tokens_in", 0) + add_in
            state.stats["tokens_out"] = state.stats.get("tokens_out", 0) + add_out
            state.stats["usd"] = state.stats.get("usd", 0) + (add_in + add_out) / 1_000_000 * rate
        if state.phase in (Phase.DONE, Phase.WAITING_ISSUE) or not state.issue_number:
            return
        max_tokens = int(self.settings.get("budget.max_tokens_per_issue", 0) or 0)
        max_usd = float(self.settings.get("budget.max_usd_per_issue", 0) or 0)
        over = (max_tokens and total > max_tokens) or (max_usd and state.cost_usd > max_usd)
        if over:
            issue = self.gh.get_issue(state.issue_number)
            self._park(
                state,
                issue,
                f"预算超限（tokens={total}，估算 ${state.cost_usd}），已熔断自动流程",
            )

    def _gate_allows_autobuild(self, state: BotState) -> bool:
        """计划门（分级自治）：是否允许不经人工批准直接实施。"""
        autonomy = str(self.settings.get("policy.autonomy", "full"))
        if autonomy == "full":
            return True
        if autonomy == "manual":
            return False
        # plan-gate：bug 小修放行，其余等 /gitbot approve
        return bool(state.artifacts.get("is_bug"))

    def _wait_plan_gate(self, state: BotState, note: str) -> None:
        """停留在审核阶段等人批：零 LLM 消耗，/gitbot approve 即进实施。"""
        state.artifacts["review_status"] = "approved"
        self.gh.comment(
            state.issue_number,
            f"✅ {note}。计划已就绪，等待人工批准：`/gitbot approve` 进入实施，"
            f"`/gitbot revise <意见>` 返工，`/gitbot status` 看进度，`/gitbot stop` 停止。",
        )
        state.note(Phase.REVIEW, "计划门等待人工批准")

    # ---------- 阶段 ----------

    def _sync_base(self, message: str) -> None:
        """把状态与过程文档提交到基线分支；只暂存 gitbot/ 产物，避免 WIP 混入。"""
        self.gh.configure_git()
        self.gh.checkout_base()
        self.gh.commit_and_push(message, paths=["gitbot/state", "gitbot/docs"], role="orchestrator")

    def _pick_issue(self, state: BotState) -> dict[str, Any] | None:
        """选中下一个待处理 issue：目标标签优先，其次 bug；跳过完成/待人工/父任务/依赖未就绪。"""
        skip = {self.labels["done"], self.labels["needs_human"], self.labels["parent"]}
        for label in (self.labels["target"], self.labels["bug"]):
            for issue in self.gh.list_issues(labels=[label]):
                names = {lbl["name"] for lbl in issue.get("labels", [])}
                if names & skip:
                    continue
                if not self._subtask_ready(issue):
                    continue  # 依赖的兄弟子任务未完成：拓扑序，先做别的
                if not self._satellite_ready(issue):
                    continue  # 跟踪卫星单等父任务收尾联动，不单独进流水线
                return issue
        return None

    def _subtask_ready(self, issue: dict[str, Any]) -> bool:
        """子任务依赖门：`**依赖**: #N` 引用的子任务全部完成才可开工。"""
        names = {lbl["name"] for lbl in issue.get("labels", [])}
        if self.labels["subtask"] not in names:
            return True
        m = re.search(r"\*\*依赖\*\*:([^\n]*)", issue.get("body") or "")
        if not m:
            return True
        for dep in re.findall(r"#(\d+)", m.group(1)):
            try:
                d = self.gh.get_issue(int(dep))
            except GithubAPIError as exc:
                if exc.status == 404:
                    continue  # 依赖单已删除：不再阻塞
                return False  # 瞬时故障（5xx/网络）：保守当未完成，宁可晚开工
            except Exception:  # noqa: BLE001 - 测试替身等非 API 异常同样保守
                return False
            d_labels = {lbl["name"] for lbl in d.get("labels", [])}
            if d.get("state", "open") == "open" and self.labels["done"] not in d_labels:
                return False
        return True

    def _satellite_ready(self, issue: dict[str, Any]) -> bool:
        """卫星单门：自动开的跟踪 bug（正文带「来源 #N」）在父任务收尾前不单独开工。"""
        m = re.search(r"来源[:：]?\s*#(\d+)", issue.get("body") or "")
        if not m:
            return True
        try:
            parent = self.gh.get_issue(int(m.group(1)))
        except Exception:  # noqa: BLE001 - 父单读不到按消失处理，放行卫星单
            return True
        names = {lbl["name"] for lbl in parent.get("labels", [])}
        parent_open = parent.get("state", "open") == "open" and self.labels["done"] not in names
        # 父任务仍 open（含挂起）：等联动关单或人工收掉父任务
        return not parent_open

    def _close_finished_parents(self) -> None:
        """子任务全部关闭后自动关闭父任务（大任务分解的收尾）。"""
        try:
            parents = self.gh.list_issues(labels=[self.labels["parent"]])
        except Exception:  # noqa: BLE001
            return
        if not parents:
            return
        all_subs = self.gh.list_issues(labels=[self.labels["subtask"]], state="all")
        for p in parents:
            num = p["number"]
            mine = [s for s in all_subs if re.search(rf"parent: #{num}\b", s.get("body") or "")]

            def _finished(sub: dict[str, Any]) -> bool:
                labels = {lbl["name"] for lbl in sub.get("labels", [])}
                return sub.get("state", "open") != "open" or self.labels["done"] in labels

            if mine and all(_finished(s) for s in mine):
                self.gh.close_issue(num, "🎉 所有子任务已完成，自动关闭父任务。")

    def _pr_self_heal(self, state: BotState) -> bool:
        """PR 阻塞自愈（Agent Merge 模式）：CI 失败的 gitbot PR 自动进修复循环。"""
        if not bool(self.settings.get("policy.pr_self_heal", True)):
            return False
        max_cycles = int(self.settings.get("policy.max_fix_cycles", 25))
        try:
            prs = self.gh.list_open_prs()
        except Exception:  # noqa: BLE001
            return False
        for pr in prs:
            head_ref = (pr.get("head") or {}).get("ref", "")
            m = re.match(r"gitbot/issue-(\d+)", head_ref)
            if not m:
                continue
            num = int(m.group(1))
            sha = (pr.get("head") or {}).get("sha", "")
            try:
                failures = self.gh.get_ci_failures(sha) if sha else []
            except Exception:  # noqa: BLE001, S112 - CI 状态不可读（403/网络）时跳过本轮自愈
                continue
            if not failures:
                continue
            try:
                issue = self.gh.get_issue(num)
            except Exception:  # noqa: BLE001, S112 - 单个 issue 读取失败跳过，不影响其余
                continue
            names = {lbl["name"] for lbl in issue.get("labels", [])}
            # 允许 issue 已关闭（流水线走完、PR 未合并时 CI 才可能变红），仅跳过待人工的
            if self.labels["needs_human"] in names or self.labels["done"] in names:
                continue
            key = str(num)
            state.heal_attempts[key] = state.heal_attempts.get(key, 0) + 1
            if state.heal_attempts[key] > max_cycles:
                state.artifacts["fix_context"] = (
                    f"PR #{pr.get('number')} CI 失败：{', '.join(failures)}\n请修复实现使 CI 通过。"
                )
                state.phase = Phase.FIX  # 断点落在修复阶段，续跑直接修
                self._park(state, issue, f"PR CI 自愈 {max_cycles} 轮仍未通过（{', '.join(failures)}）")
                return True  # 已挂起即结束本轮，不得再被当空闲触发脑洞
            prior = state.checkpoints.pop(str(num), None)
            reset_for_new_issue(state, num, issue["title"])
            if prior:
                # 自愈续跑：保留断点里的产物（快速通道标记、联动 bug 清单等）
                state.artifacts.update(dict(prior.get("artifacts") or {}))
            # _fix 入口会 +1，预置 N-1 使第 N 轮真正执行（否则第 max 轮宣告后即 park）
            state.fix_attempts = max(0, state.heal_attempts[key] - 1)
            state.artifacts["is_bug"] = self.labels["bug"] in names or bool(state.artifacts.get("is_bug"))
            state.artifacts["is_subtask"] = self.labels["subtask"] in names or bool(state.artifacts.get("is_subtask"))
            state.artifacts["fix_context"] = (
                f"PR #{pr.get('number')} CI 失败：{', '.join(failures)}\n请修复实现使 CI 通过。"
            )
            state.phase = Phase.FIX
            self.gh.comment(
                num,
                f"🔧 PR CI 失败（{', '.join(failures)}），启动自愈修复"
                f"（第 {state.heal_attempts[key]}/{max_cycles} 轮）。",
            )
            state.note(Phase.FIX, f"PR 自愈触发: {failures}")
            return True
        return False

    def _waiting(self, state: BotState) -> bool:
        self._close_finished_parents()
        if self._sweep_parked_commands(state):
            return True
        safety = self._safety_net_check(state)
        digest = self._maybe_post_digest(state)
        triaged = self._triage_new_issues(state)
        issue = self._pick_issue(state)
        if issue:
            ck = state.checkpoints.pop(str(issue["number"]), None)
            if ck:
                # 断点续跑：恢复阶段与产物（retry 视为人工接受继续，清零成本与修复计数）
                state.issue_number = issue["number"]
                state.issue_title = issue["title"]
                state.phase = Phase(ck.get("phase", Phase.ANALYZE.value))
                state.artifacts = dict(ck.get("artifacts") or {})
                state.review_round = int(ck.get("review_round", 0))
                state.review_findings = list(ck.get("review_findings") or [])
                state.review_log = list(ck.get("review_log") or [])
                state.redteam_metrics = dict(ck.get("redteam_metrics") or {})
                state.fix_attempts = 0
                state.heal_attempts[str(issue["number"])] = 0  # 续跑视为重新开始自愈预算
                state.cost_tokens_in = state.cost_tokens_out = 0
                state.cost_usd = 0.0
                state.idle_runs = 0  # 与 reset_for_new_issue 对齐：挂起期攒的空转不得提前触发脑洞
                self.gh.add_labels(issue["number"], [self.labels["in_progress"]])
                self.gh.comment(
                    issue["number"],
                    f"🔁 已从断点恢复自动流程（阶段 `{state.phase.value}`），成本/修复计数已重置。",
                )
                state.note(state.phase, "断点续跑")
                return True
            reset_for_new_issue(state, issue["number"], issue["title"])
            names = {lbl["name"] for lbl in issue.get("labels", [])}
            if self.labels["bug"] in names:
                state.artifacts["is_bug"] = True
            self.gh.add_labels(issue["number"], [self.labels["in_progress"]])
            if self.labels["subtask"] in names and bool(self.settings.get("policy.fast_track_subtasks", True)):
                # 子任务快速通道：拆分时已带目标+验收、父任务设计已定，直接落地
                state.artifacts["is_subtask"] = True
                if not self._gate_allows_autobuild(state):
                    state.phase = Phase.REVIEW
                    self._wait_plan_gate(state, "子任务快速通道已就绪")
                    state.note(Phase.REVIEW, "子任务等待人工批准")
                    return True
                state.phase = Phase.IMPLEMENT
                self.gh.comment(
                    issue["number"],
                    "🤖 GitBot 已接管本子任务，⚡ **快速通道**：继承父任务设计，直接进入实施"
                    "（跳过需求分析/设计/评审/发布准备，保留测试与红蓝对抗）。",
                )
                state.note(Phase.IMPLEMENT, "子任务快速通道：直接实施")
                return True
            self.gh.comment(
                issue["number"],
                f"🤖 GitBot 已接管本 issue，进入**需求分析**阶段。\n\n"
                f"（状态机 → `{state.phase.value}`）",
            )
            return True

        if self._pr_self_heal(state):
            return True

        state.idle_runs += 1
        every = int(self.settings.get("workflow.brainstorm_every_n_runs", 4))
        if state.idle_runs >= every:
            state.phase = Phase.BRAINSTORM
            state.note(Phase.BRAINSTORM, "空闲触发脑洞讨论")
            return True
        state.note(Phase.WAITING_ISSUE, f"暂无待处理 issue（第 {state.idle_runs} 次空转）")
        return triaged or safety or digest

    def _maybe_post_digest(self, state: BotState) -> bool:
        """周期报表：到点把区间累计（吞吐/成本/迭代）出成一条汇总 issue，出完清零。"""
        if not bool(self.settings.get("digest.enabled", True)):
            return False
        now = datetime.now(UTC)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not state.last_digest_at:
            state.last_digest_at = stamp  # 首次见到：起算观察期，不出零数据报
            return False
        try:
            last = datetime.strptime(state.last_digest_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            state.last_digest_at = stamp
            return False
        hours = float(self.settings.get("digest.interval_hours", 168) or 168)
        if (now - last).total_seconds() < hours * 3600:
            return False
        s = state.stats
        days = max(1.0, (now - last).total_seconds() / 86400)
        body = (
            f"## 📊 GitBot 周期报表（{state.last_digest_at[:10]} ~ {stamp[:10]}，{days:.0f} 天）\n\n"
            f"| 指标 | 数值 |\n|------|------|\n"
            f"| 关闭 issue | {int(s.get('issues_closed', 0))} |\n"
            f"| 合并 PR | {int(s.get('merged_prs', 0))} |\n"
            f"| 拆分子任务 | {int(s.get('subtasks_opened', 0))} |\n"
            f"| 脑洞点子 | {int(s.get('ideas', 0))} |\n"
            f"| 评审轮次 | {int(s.get('review_rounds', 0))} |\n"
            f"| 修复轮次 | {int(s.get('fix_rounds', 0))} |\n"
            f"| tokens（入+出） | {int(s.get('tokens_in', 0) + s.get('tokens_out', 0))} |\n"
            f"| 成本估算 | ${s.get('usd', 0):.2f} |\n\n"
            f"_报表累计自上次清零；下份约在 {int(hours / 24)} 天后（`digest.interval_hours`）。_"
        )
        # 先记账防重再出报：崩溃宁可丢一期报表，也不得重复发（未出报的 stats 并入下期）
        state.last_digest_at = stamp
        save_state(state)
        try:
            num = self.gh.create_issue(
                title=f"📊 GitBot 报表（{stamp[:10]}）",
                body=body,
                labels=[self.labels["report"]],
            )
        except Exception:  # noqa: BLE001 - 出报失败不得炸断链式续跑，累计并入下期
            state.note(Phase.WAITING_ISSUE, "报表发布失败（API），本期并入下期")
            return False
        state.stats = {}
        save_state(state)
        state.note(Phase.WAITING_ISSUE, f"报表发布 #{num}")
        return True

    def _safety_net_check(self, state: BotState) -> bool:
        """合并后安全网：主干因 gitbot 合并变红 → 自动回滚肇事合并并开 bug。

        归因规则：只回滚「自身 CI 就是红的」[gitbot] 合并——主干红若是后来的
        人工提交所致，先前绿着的 bot 合并不是肇因，绝不误伤。
        """
        if not bool(self.settings.get("policy.auto_revert_on_red_main", True)):
            return False
        try:
            # 拉宽窗口：状态/文档提交会挤占回溯名额，候选上限只按 [gitbot] 合并计
            commits = self.gh.list_commits(self.gh.branch, limit=50)
        except Exception:  # noqa: BLE001
            return False
        if not commits:
            return False
        tip = commits[0]
        try:
            if self.gh.get_ci_state(tip.get("sha", "")) != "failing":
                return False  # 主干绿（或未终态）：无事可做
        except Exception:  # noqa: BLE001
            return False
        reverted = set(state.reverted_merges)
        budget = max(0, int(self.settings.get("policy.revert_lookback", 8) or 0))
        for c in commits:
            if budget <= 0:
                break
            sha = c.get("sha", "")
            subject = (c.get("message") or "").splitlines()[0] if c.get("message") else ""
            # 只回滚我们自己的 PR 合并（标题以 [gitbot] 开头），状态/文档提交绝不回滚
            if not subject.startswith("[gitbot]") or sha in reverted:
                continue
            try:
                ci = self.gh.get_ci_state(sha)
            except Exception:  # noqa: BLE001, S112 - 读不到不消耗名额，跳过不误判
                continue
            budget -= 1  # 只有确知终态的候选才占回溯名额，防止不可读 sha 挤掉真凶
            if ci != "failing":
                continue  # 该合并自身是绿的：红是别人弄的，不背锅
            # squash 标题形如 [gitbot] {标题} (#{issue}) (#{pr})：倒数第二个才是 issue 号
            nums = re.findall(r"\(#(\d+)\)", subject)
            issue_num = int(nums[-2]) if len(nums) >= 2 else None
            self._revert_merge(state, sha, subject, issue_num)
            return True  # 每次只处理一个，避免级联误伤
        return False

    def _revert_merge(self, state: BotState, sha: str, subject: str, issue_num: int | None) -> None:
        try:
            self.gh.configure_git()
            self.gh.checkout_base()
            ok = self.gh.revert_commit(sha)
        except Exception:  # noqa: BLE001
            ok = False
        # 回滚动作完成（成功或已尝试）即记账：防硬杀后二次 revert 误报
        state.reverted_merges.append(sha)
        state.reverted_merges = state.reverted_merges[-50:]
        save_state(state)
        try:
            failures = self.gh.get_ci_failures(sha)
        except Exception:  # noqa: BLE001 - 失败名单只是佐证
            failures = []
        fail_note = f"失败检查：{', '.join(failures)}" if failures else "（失败检查名单不可读）"
        ref = f"#{issue_num}" if issue_num else sha[:7]
        if ok:
            title = f"🚨 主干回滚：{subject[:60]}"
            body = (
                f"主干 CI 因合并 `{ref}` 变红，已自动回滚 `{sha[:7]}`。\n\n"
                f"- 合并提交：`{subject}`\n- {fail_note}\n\n"
                f"请修复后重新交付；本单按 bug 流程自动处理。"
            )
        else:
            title = f"🚨 主干回滚失败：{subject[:50]}"
            body = (
                f"主干 CI 因合并 `{ref}` 变红，自动回滚 `{sha[:7]}` 失败（冲突或分支保护），请人工回滚。\n\n"
                f"- 合并提交：`{subject}`\n- {fail_note}"
            )
        try:
            num = self.gh.create_issue(title=title, body=body, labels=[self.labels["bug"]])
        except Exception:  # noqa: BLE001
            # 开单失败降级到源 issue 留言：回滚已记账，绝不重放；跟踪单丢失但不静默
            num = None
            if issue_num:
                try:
                    self.gh.comment(issue_num, f"🚨 主干 CI 变红，已回滚 `{sha[:7]}`（跟踪单开失败，请人工补录）。")
                except Exception:  # noqa: BLE001, S110
                    pass
        if issue_num and num is not None:
            try:
                self.gh.comment(issue_num, f"🚨 合并后主干 CI 变红，已{'自动回滚' if ok else '尝试回滚（失败，需人工）'}；跟踪 issue `#{num}`。")
            except Exception:  # noqa: BLE001, S110
                pass
        state.note(Phase.WAITING_ISSUE, f"安全网：回滚 {'成功' if ok else '失败'} {sha[:7]}，开单 {f'#{num}' if num else '（失败降级）'}")

    def _triage_new_issues(self, state: BotState) -> bool:
        """自动分诊：未打任何 gitbot 标签的新 issue 由 LLM 分类，高置信自动打标接管。"""
        if not bool(self.settings.get("policy.auto_triage", True)):
            return False
        try:
            issues = self.gh.list_issues(state="open")
        except Exception:  # noqa: BLE001
            return False
        managed = set(self.labels.values())
        budget = int(self.settings.get("policy.triage_batch", 3) or 3)
        acted = False
        for issue in issues:
            if budget <= 0:
                break
            names = {lbl["name"] for lbl in issue.get("labels", [])}
            if names & managed:
                continue  # 已带 gitbot 标签（含 triaged/report）：分诊过或在流程内
            budget -= 1
            num = issue["number"]
            try:
                verdict = bots.triage_bot(self.llm, issue)
            except Exception:  # noqa: BLE001, S112 - 单条分诊失败不打断整轮，下次再试
                continue
            if verdict["confidence"] == "high" and verdict["kind"] in ("bug", "feature"):
                label = self.labels["bug"] if verdict["kind"] == "bug" else self.labels["target"]
                self.gh.add_labels(num, [self.labels["triaged"], label])
                self.gh.comment(
                    num,
                    f"🤖 **自动分诊**：判定为 `{verdict['kind']}`，已打 `{label}` 接管流水线。\n\n"
                    f"依据：{verdict['reason'] or '（无）'}\n\n"
                    f"_误判请移除标签（或 `/gitbot stop`），人工指定请用 `{self.labels['target']}` / `{self.labels['bug']}`。_",
                )
            else:
                self.gh.add_labels(num, [self.labels["triaged"]])
                self.gh.comment(
                    num,
                    f"🤖 **自动分诊**：类型不确定（`{verdict['kind']}`，置信 {verdict['confidence']}），请人工打标："
                    f"`{self.labels['target']}`（需求）或 `{self.labels['bug']}`（缺陷）。\n\n"
                    f"依据：{verdict['reason'] or '（无）'}",
                )
            state.note(state.phase, f"分诊 #{num} → {verdict['kind']}/{verdict['confidence']}")
            acted = True
        return acted

    def _brainstorm(self, state: BotState) -> None:
        ideas = bots.brainstorm_bot(self.llm, state)
        self._sync_base("docs: brainstorm [gitbot]")
        state.idle_runs = 0
        state.phase = Phase.WAITING_ISSUE
        if not ideas:
            state.note(Phase.BRAINSTORM, "脑洞讨论未产出可落点子")
            return
        created = []
        for idea in ideas[:3]:
            body = (
                f"{idea.get('issue_body') or idea.get('mvp', '')}\n\n"
                f"---\n**目标用户**: {idea.get('audience', '')}\n"
                f"**痛点**: {idea.get('pain', '')}\n"
                f"**为什么现在**: {idea.get('why_now', '')}\n\n"
                f"_由脑洞大开 bot 组产出。想推进请打 `{self.labels['target']}` 标签接管流水线；"
                f"不想做请关闭本 issue（不会自动开工）。_"
            )
            num = self.gh.create_issue(
                title=f"💡 {idea.get('title', '新产品点子')}",
                body=body,
                labels=[self.labels["idea"], self.labels["triaged"]],
            )
            created.append(f"#{num} {idea.get('title')}")
        state.stats["ideas"] = state.stats.get("ideas", 0) + len(created)
        state.note(Phase.BRAINSTORM, f"脑洞产出: {', '.join(created)}")

    def _analyze(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        if state.artifacts.get("subtasks_created"):
            # 崩溃恢复：拆分已落盘的父任务直接转跟踪，避免与子任务重复实施
            self.gh.add_labels(issue["number"], [self.labels["parent"]])
            if not any("拆分已完成" in (c.get("body") or "") for c in self.gh.get_comments(issue["number"])[-10:]):
                self.gh.comment(issue["number"], "🧩 拆分已完成，父任务转跟踪（子任务逐个自动处理）。")
            state.note(Phase.ANALYZE, "拆分已完成，转跟踪")
            state.phase = Phase.DONE
            return
        if not state.artifacts.get("subtasks"):
            bots.analyst_bot(self.llm, issue, state)  # 已有拆分计划则续拆，不重新分析
        self._sync_base(f"docs: requirements for #{state.issue_number} [gitbot]")
        state.note(Phase.ANALYZE, "需求分析完成")

        # 大任务分解（Factory/OpenHands 模式）：拆出子任务 issue，父任务转跟踪
        subtasks = [s for s in (state.artifacts.get("subtasks") or []) if isinstance(s, dict)]
        if subtasks and not state.artifacts.get("subtasks_created"):
            # 幂等续拆：崩溃/重试后按已建数量只补尾部，不重复建树
            linked = [
                s for s in self.gh.list_issues(labels=[self.labels["subtask"]], state="all")
                if re.search(rf"parent: #{state.issue_number}\b", s.get("body") or "")
            ]
            nums = [f"#{s['number']}" for s in linked]
            # 下标 → issue 号映射（depends_on 解析用）：续拆时前缀即已建子任务，与创建顺序一致
            num_by_index: list[int] = [int(s["number"]) for s in linked]
            for abs_idx in range(len(linked), min(len(subtasks), 20)):
                s = subtasks[abs_idx]
                dep_nums = []
                for d in _parse_dep_indices(s.get("depends_on")):
                    if 0 <= d < len(num_by_index) and num_by_index[d]:
                        dep_nums.append(f"#{num_by_index[d]}")
                dep_text = ", ".join(dep_nums) if dep_nums else "无"
                num = self.gh.create_issue(
                    title=f"🧩 {s.get('title', '子任务')}",
                    body=(
                        f"{s.get('goal', '')}\n\n**验收**: {s.get('acceptance', '')}\n\n"
                        f"**依赖**: {dep_text}　**可并行**: {s.get('parallel', True)}\n\n"
                        f"parent: #{state.issue_number}（父任务）"
                    ),
                    labels=[self.labels["target"], self.labels["subtask"]],
                )
                num_by_index.append(int(num))
                nums.append(f"#{num}")
                save_state(state)  # 每建一个即落盘，硬杀也不丢计划
            state.stats["subtasks_opened"] = state.stats.get("subtasks_opened", 0) + max(0, len(nums) - len(linked))
            state.artifacts["subtasks_created"] = True
            save_state(state)  # 标志立即落盘，防止崩溃后重拆
            self.gh.add_labels(issue["number"], [self.labels["parent"]])
            dropped = max(0, len(subtasks) - 20)
            trunc_note = f"\n\n⚠️ 拆分共 {len(subtasks)} 条，超出上限 20 的 {dropped} 条已忽略（合并为子任务或另开 issue 处理）。" if dropped else ""
            self.gh.comment(
                issue["number"],
                f"🧩 **已拆分为 {len(nums)} 个细粒度子任务**：{', '.join(nums)}。{trunc_note}\n\n"
                f"子任务走快速通道（继承本设计直接实施），逐个自动处理；全部完成后自动关闭本父任务。",
            )
            state.note(Phase.ANALYZE, f"拆分子任务: {', '.join(nums)}")
            state.phase = Phase.DONE
            return

        self.gh.comment(state.issue_number, "📋 **需求分析完成**，进入方案设计。\n\n" f"`{state.artifacts.get('requirements_path')}`")
        state.phase = Phase.DESIGN

    def _design(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        bots.architect_bot(self.llm, issue, state)
        self._sync_base(f"docs: design for #{state.issue_number} [gitbot]")
        choice = state.artifacts.get("design_choice", {})
        state.review_round = 0
        state.artifacts.pop("_stagnant_rounds", None)
        state.artifacts["_require_all"] = bool(self.settings.get("review.require_all_approvals", True))
        state.note(Phase.DESIGN, f"设计完成，选定 {choice.get('selected')}")
        self.gh.comment(
            state.issue_number,
            "📐 **详细设计完成**，进入技术审核组多轮评审。\n\n"
            f"**选定方案**: {choice.get('selected')}\n**理由**: {choice.get('rationale', '')}",
        )
        if state.artifacts.get("is_bug") and bool(self.settings.get("review.skip_for_bugs", True)):
            if self._gate_allows_autobuild(state):
                self.gh.comment(state.issue_number, "🐛 bug 修复路径：跳过多轮技术审核，直接进入实施。")
                state.note(Phase.DESIGN, "bug 路径跳过审核")
                state.phase = Phase.IMPLEMENT
            else:
                state.note(Phase.DESIGN, "bug 路径跳过审核，过计划门")
                state.phase = Phase.REVIEW
                self._wait_plan_gate(state, "设计完成（bug 路径免多轮审核）")
        else:
            state.phase = Phase.REVIEW

    def _review(self, state: BotState) -> bool:
        issue = self.gh.get_issue(state.issue_number)
        max_rounds = int(self.settings.get("review.max_rounds", 20))

        # 已通过（计划门/人工模式等 /gitbot approve）或已僵持（auto_resolve 关闭时）：不再消耗 LLM
        if state.artifacts.get("review_status") in ("approved", "stuck"):
            return False

        if state.review_round >= max_rounds:
            self._resolve_stalemate(state, issue, max_rounds)
            return True

        state.review_round += 1
        state.stats["review_rounds"] = state.stats.get("review_rounds", 0) + 1
        try:
            outcome = bots.reviewer_round(self.llm, issue, state)
        except Exception:
            state.review_round -= 1
            state.stats["review_rounds"] = max(0.0, state.stats.get("review_rounds", 0) - 1)
            raise
        self._sync_base(f"docs: review round {state.review_round} for #{state.issue_number} [gitbot]")
        self.gh.comment(
            state.issue_number,
            f"🔍 **技术审核 第 {state.review_round} 轮** → `{outcome['result']}`"
            f"（{outcome['approvals']}/{outcome['total']} 通过）",
        )

        if outcome["result"] == "approve":
            state.artifacts["review_status"] = "approved"
            if not self._gate_allows_autobuild(state):
                self._wait_plan_gate(state, "技术审核通过")
                return True
            self.gh.comment(state.issue_number, "✅ 审核通过，进入**开发实施**。")
            state.phase = Phase.IMPLEMENT
            state.note(Phase.REVIEW, "审核通过")
            return True

        if state.review_round >= max_rounds:
            self._resolve_stalemate(state, issue, max_rounds)
            return True

        # 早停：连续 N 轮零新增 finding、无人 reject、无高危未闭环 —— 意见已收敛，
        # 再辩只是重复表态，按僵持策略收口（多数意见放行/等人工），省掉尾部轮次的 LLM
        stagnant = 0
        if not outcome["new_findings"] and not outcome["rejects"] and not outcome["open_high"]:
            stagnant = int(state.artifacts.get("_stagnant_rounds", 0) or 0) + 1
        state.artifacts["_stagnant_rounds"] = stagnant
        threshold = int(self.settings.get("review.stagnant_rounds", 2) or 2)
        if stagnant >= threshold:
            self._resolve_stalemate(state, issue, max_rounds, reason=f"连续 {stagnant} 轮无新发现")
            return True

        bots.revise_design(self.llm, issue, state)
        self._sync_base(f"docs: design revision for #{state.issue_number} [gitbot]")
        state.note(Phase.REVIEW, f"第 {state.review_round} 轮未通过，已修订设计")
        return True

    def _resolve_stalemate(
        self, state: BotState, issue: dict[str, Any], max_rounds: int, reason: str | None = None
    ) -> None:
        """审核僵持/收敛处理：默认全自动按多数意见放行（分歧存档）；auto_resolve 关闭时等人工。"""
        trigger = reason or f"审核已达 {max_rounds} 轮上限"
        open_findings = [
            f for f in state.review_findings if f.get("status") in ("open", "reopened")
        ]
        dissent = "\n".join(
            f"- [{f.get('severity')}] {f.get('issue')}（{f.get('reviewer')}，证据：{f.get('evidence')}）"
            for f in open_findings[:10]
        ) or "（无未闭环问题单）"
        if bool(self.settings.get("review.auto_resolve_stalemate", True)):
            state.artifacts["review_status"] = "approved"
            gated = not self._gate_allows_autobuild(state)
            headline = (
                "🤖 **{trigger}，按策略放行**（需人工批准后实施；分歧存档，实施/测试中必须处理）"
                if gated
                else "🤖 **{trigger}，按全自动策略放行实施**（分歧存档，实施/测试中必须处理）"
            ).format(trigger=trigger)
            self.gh.comment(state.issue_number, f"{headline}：\n\n{dissent}")
            state.note(Phase.REVIEW, f"{trigger}自动放行，未闭环问题单 {len(open_findings)} 条")
            if gated:
                self._wait_plan_gate(state, "审核僵持已自动放行")
                return
            state.phase = Phase.IMPLEMENT
            return
        state.artifacts["review_status"] = "stuck"
        self.gh.comment(
            state.issue_number,
            f"⚠️ {trigger}，仍未通过。请人工介入："
            f"`/gitbot approve` 强制通过，`/gitbot revise <意见>` 打回修订，或 `/gitbot stop` 停止。\n\n{dissent}",
        )
        state.note(Phase.REVIEW, "审核僵持，等待人工")

    def _implement(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        branch = f"gitbot/issue-{issue['number']}"
        self._sync_base(f"docs: pre-implement sync for #{issue['number']} [gitbot]")
        self.gh.configure_git()
        self.gh.ensure_branch(branch)

        result = bots.developer_bot(self.llm, self.settings, issue, state)
        if not self._gate_or_route_to_fix(state, issue, branch, "实施"):
            return
        commit_msg = bots.finalize_commit_message(bots.parse_commit_message(result), "feat", issue["number"], result)
        self.gh.commit_and_push(commit_msg, branch, role="developer")
        self.gh.checkout_base()
        _write_doc(issue["number"], "04-implementation.md", result)
        self._sync_base(f"docs: implementation notes for #{issue['number']} [gitbot]")

        if bool(self.settings.get("policy.auto_create_pr", True)):
            pr = self.gh.find_pr(f"{self.gh.repo.split('/')[0]}:{branch}", self.gh.branch)
            auto_merge = bool(self.settings.get("policy.auto_merge", True))
            merge_note = "评估（测试 + 红蓝对抗）全绿后将自动合并。" if auto_merge else "请人工评审合并。"
            if not pr:
                pr = self.gh.create_pr(
                    title=f"[gitbot] {issue['title']} (#{issue['number']})",
                    body=f"Closes #{issue['number']}\n\n## 实施总结\n{result[:3000]}",
                    head=branch,
                    base=self.gh.branch,
                )
                self.gh.comment(issue["number"], f"🔨 **开发实施完成**，PR: {pr.get('html_url', '')}\n\n🔀 {merge_note}")
            else:
                self.gh.comment(issue["number"], f"🔨 **开发实施完成**，已推送到 `{branch}`。\n\n🔀 {merge_note}")

        state.note(Phase.IMPLEMENT, "实施完成")
        state.phase = Phase.TEST

    def _test(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        branch = f"gitbot/issue-{issue['number']}"
        self._sync_base(f"docs: pre-test sync for #{issue['number']} [gitbot]")
        self.gh.configure_git()
        self.gh.ensure_branch(branch)

        report, passed = bots.tester_bot(self.llm, self.settings, issue, state)
        commit_msg = bots.finalize_commit_message(bots.parse_commit_message(report), "test", issue["number"], report)
        self.gh.commit_and_push(commit_msg, branch, role="tester")
        self.gh.checkout_base()
        _write_doc(issue["number"], "05-test-report.md", report)
        self._sync_base(f"docs: test report for #{issue['number']} [gitbot]")

        self.gh.comment(
            issue["number"],
            f"🧪 **测试验收** → `{'PASS' if passed else 'FAIL'}`\n\n{report[:1500]}",
        )
        state.note(Phase.TEST, f"测试 {'通过' if passed else '不通过'}")

        if passed:
            state.artifacts.pop("fix_context", None)
            if state.artifacts.get("is_subtask") and bool(self.settings.get("policy.fast_track_subtasks", True)):
                state.phase = Phase.REDTEAM  # 发布准备属于整体交付，子任务跳过
            else:
                state.phase = Phase.OPS
        else:
            state.artifacts["fix_context"] = report[:3000]
            if bool(self.settings.get("policy.auto_file_bugs", True)) and not state.artifacts.get("bug_filed"):
                # 先认领去重标志再开单：硬杀/重放不得重复开单（跟踪单丢失可补，重复单会双重实施）
                state.artifacts["bug_filed"] = True
                save_state(state)
                try:
                    num = self.gh.create_issue(
                        title=f"🐞 测试未通过：{issue['title']}",
                        body=f"来源 #{issue['number']} 测试验收未通过。\n\n{report[:2000]}",
                        labels=[self.labels["bug"]],
                    )
                except Exception:  # noqa: BLE001
                    state.note(state.phase, "测试 bug 单开失败（内容在 fix_context/报告中）")
                else:
                    state.artifacts.setdefault("linked_bug_issues", []).append(num)
                    save_state(state)
            state.phase = Phase.FIX

    def _ops(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        doc = bots.ops_bot(self.llm, issue, state)
        self._sync_base(f"docs: release checklist for #{issue['number']} [gitbot]")
        self.gh.comment(issue["number"], f"📦 **发布准备完成**\n\n{doc[:1500]}")
        state.note(Phase.OPS, "发布清单就绪")
        state.phase = Phase.REDTEAM

    def _redteam(self, state: BotState) -> bool:
        issue = self.gh.get_issue(state.issue_number)
        if state.artifacts.get("redteam_passed"):
            # 全绿后仅剩合并门（如等 CI 终态）：直接重试合并，不重复烧红队
            if self._merge_pr_after_evaluation(state, issue):
                self._finish_issue(state, issue)
                return True
            # 合并门暂未放行：已转修复算进展；仍在 REDTEAM 等 CI 则停链（下轮/事件重试）
            return state.phase is not Phase.REDTEAM
        report, findings = bots.redteam_bot(self.llm, issue, state)
        self._sync_base(f"docs: redteam report for #{issue['number']} [gitbot]")
        metrics_note = (
            f"；指标：{json.dumps(state.redteam_metrics, ensure_ascii=False)}"
            if state.redteam_metrics
            else ""
        )
        self.gh.comment(
            state.issue_number,
            f"🛡️ **红蓝对抗完成**，发现 {len(findings) if findings is not None else '?'} 个问题{metrics_note}\n\n{report[:1200]}",
        )

        if findings is None:
            # 报告解析失败：不能当作「无问题」放行
            self._park(state, issue, "红队报告无法解析，无法自动裁决")
            return True

        if findings:
            state.artifacts["fix_context"] = json.dumps(findings, ensure_ascii=False)[:3000]
            if bool(self.settings.get("policy.redteam_auto_file", True)) and not state.artifacts.get("redteam_filed"):
                # 先认领批次再逐单开：循环中途崩溃/重放不得整批重复开单
                state.artifacts["redteam_filed"] = True
                save_state(state)
                cap = int(self.settings.get("policy.redteam_file_cap", 10) or 10)
                for f in findings[:cap]:
                    try:
                        num = self.gh.create_issue(
                            title=f"🔴 [{f.get('severity', 'medium')}] {f.get('title', '红蓝对抗发现')}",
                            body=(
                                f"{f.get('detail', '')}\n\n**修复建议**: {f.get('suggestion', '')}\n\n"
                                f"_来源: #{issue['number']} 红蓝对抗_"
                            ),
                            labels=[self.labels["bug"]],
                        )
                    except Exception:  # noqa: BLE001, S112 - 单条开失败跳过，其余照开
                        continue
                    state.artifacts.setdefault("linked_bug_issues", []).append(num)
                    save_state(state)  # 每单即时落盘，记录已开清单
                if len(findings) > cap:
                    self.gh.comment(
                        issue["number"],
                        f"ℹ️ 红队共 {len(findings)} 条发现，自动开单上限 {cap} 条；"
                        f"其余见 07-redteam-report.md，修复循环按 fix_context 全量处理。",
                    )
            state.phase = Phase.FIX
            state.note(Phase.REDTEAM, f"红蓝发现 {len(findings)} 个问题，转修复")
            return True
        # 评估链全绿（评审 + 测试 + 红蓝对抗）→ 按策略合并 PR 后收尾
        state.artifacts["redteam_passed"] = True
        save_state(state)  # 先落盘：合并门等 CI 期间崩溃也无需重跑红队
        if not self._merge_pr_after_evaluation(state, issue):
            return state.phase is not Phase.REDTEAM
        self._finish_issue(state, issue)
        return True

    def _finish_issue(self, state: BotState, issue: dict[str, Any]) -> None:
        self._close_linked_bugs(state, issue["number"], "红蓝对抗通过，相关问题已修复")
        self.gh.remove_label(issue["number"], self.labels["in_progress"])
        self.gh.close_issue(issue["number"], "🎉 全流程完成：需求 → 设计 → 审核 → 实施 → 测试 → 发布准备 → 红蓝对抗通过。")
        state.stats["issues_closed"] = state.stats.get("issues_closed", 0) + 1
        state.note(Phase.REDTEAM, "通过，issue 关闭")
        state.phase = Phase.DONE

    def _fix(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        # 任何修复都使红队/diff 评审结论失效，须重新评估
        state.artifacts.pop("redteam_passed", None)
        state.artifacts.pop("diff_review_passed", None)
        state.fix_attempts += 1
        max_cycles = int(self.settings.get("policy.max_fix_cycles", 25))
        if state.fix_attempts > max_cycles:
            self._park(state, issue, f"连续自动修复 {max_cycles} 轮仍未收敛")
            return  # 没真正开跑的轮次不计报表
        state.stats["fix_rounds"] = state.stats.get("fix_rounds", 0) + 1
        try:
            self._fix_body(state, issue, max_cycles)
        except Exception:
            state.fix_attempts -= 1
            state.stats["fix_rounds"] = max(0.0, state.stats.get("fix_rounds", 0) - 1)
            raise

    def _fix_body(self, state: BotState, issue: dict[str, Any], max_cycles: int) -> None:
        self._sync_base(f"docs: pre-fix sync for #{issue['number']} [gitbot]")
        self.gh.configure_git()
        branch = f"gitbot/issue-{issue['number']}"
        self.gh.ensure_branch(branch)
        result = bots.developer_bot(self.llm, self.settings, issue, state)
        if not self._gate_or_route_to_fix(state, issue, branch, f"修复第 {state.fix_attempts} 轮"):
            return
        commit_msg = bots.finalize_commit_message(bots.parse_commit_message(result), "fix", issue["number"], result)
        self.gh.commit_and_push(commit_msg, branch, role="developer")
        self.gh.checkout_base()
        _write_doc(issue["number"], "04-implementation.md", result)
        self._sync_base(f"docs: fix notes for #{issue['number']} [gitbot]")
        self.gh.comment(
            issue["number"],
            f"🔧 **修复完成**（第 {state.fix_attempts}/{max_cycles} 轮），回到测试验收。\n\n{result[:800]}",
        )
        state.note(Phase.FIX, f"第 {state.fix_attempts} 轮修复完成")
        state.phase = Phase.TEST

    def _run_quality_gates(self) -> tuple[bool, str]:
        """开发/修复提交前的硬门禁：lint + test 不绿不流转（quality.* 配置，未配置则放行）。"""
        gates = [
            ("lint", str(self.settings.get("quality.lint_command", "") or "").strip()),
            ("test", str(self.settings.get("quality.test_command", "") or "").strip()),
        ]
        gates = [(n, c) for n, c in gates if c]
        if not gates:
            return True, "（未配置 quality.lint_command / quality.test_command，跳过硬门禁）"
        timeout = int(self.settings.get("quality.timeout_seconds", 600) or 600)
        report: list[str] = []
        passed = True
        for name, cmd in gates:
            try:
                proc = _run_guarded(
                    cmd,
                    timeout=timeout,
                    shell=True,
                    cwd=str(WORKSPACE),
                    text=True,
                    env=_scrub_env(),
                )
                ok = proc.returncode == 0
                tail = ((proc.stdout or "") + "\n" + (proc.stderr or ""))[-1500:]
                report.append(f"### {name}：`{cmd}` → {'✅ 通过' if ok else '❌ 失败'}\n```\n{tail}\n```")
                passed = passed and ok
            except subprocess.TimeoutExpired:
                report.append(f"### {name}：`{cmd}` → ❌ 超时（{timeout}s）")
                passed = False
        return passed, "\n".join(report)

    def _gate_or_route_to_fix(self, state: BotState, issue: dict[str, Any], branch: str, verb: str) -> bool:
        """质量门禁：通过返回 True 继续提交流转；失败则保存 WIP 并转修复。"""
        ok, gate_report = self._run_quality_gates()
        if ok:
            return True
        if bool(self.settings.get("quality.commit_wip_on_failure", True)):
            self.gh.commit_and_push(f"wip: quality gate failed for #{issue['number']} [gitbot]", branch, role="developer")
        self.gh.checkout_base()
        self.gh.comment(
            issue["number"],
            f"🚧 **质量门禁未通过**（{verb}），不进入测试/合并，转修复循环。\n\n{gate_report[:1500]}",
        )
        state.artifacts["fix_context"] = f"质量门禁失败（lint/test 未过），必须先修复：\n{gate_report[:3000]}"
        state.note(state.phase, "质量门禁未通过")
        state.phase = Phase.FIX
        return False

    def _merge_pr_after_evaluation(self, state: BotState, issue: dict[str, Any]) -> bool:
        """评估全绿后的 PR 合并门。返回 False 表示本次不收尾（等 CI/转修复/转人工）。"""
        if not bool(self.settings.get("policy.auto_create_pr", True)):
            return True  # 无 PR 可合
        branch = f"gitbot/issue-{issue['number']}"
        pr = self.gh.find_pr(f"{self.gh.repo.split('/')[0]}:{branch}", self.gh.branch)
        if not pr:
            # 区分「已合并/只推分支」与「人工关掉 PR 未合并」：后者不得宣告全流程完成
            closed = self.gh.find_pr(f"{self.gh.repo.split('/')[0]}:{branch}", self.gh.branch, state="all")
            if closed and closed.get("state") == "closed" and not closed.get("merged_at"):
                self._park(state, issue, "PR 被人工关闭且未合并，不能宣告完成")
                return False
            self.gh.comment(issue["number"], "ℹ️ 未找到可合并的 PR（可能已合并或仅推了分支）。")
            return True
        # diff 级代码评审：设计已过不等于实现没走样；有问题/解析失败都不进合并。
        # 无论是否自动合并都要跑——人工合并者同样需要这道「实现不走样」的硬校验
        if bool(self.settings.get("review.diff_review", True)) and not state.artifacts.get("diff_review_passed"):
            try:
                diff = self.gh.get_pr_diff(int(pr["number"]))
            except Exception:  # noqa: BLE001
                # diff 拉不到就无从审起：fail-closed 转人工，绝不能当空评审放行
                self._park(state, issue, "diff 不可读，无法完成合并前代码评审")
                return False
            report, findings = bots.diff_review_bot(self.llm, issue, state, diff)
            self._sync_base(f"docs: diff review for #{issue['number']} [gitbot]")
            if findings is None:
                self._park(state, issue, "diff 评审报告无法解析，无法自动裁决")
                return False
            if findings:
                state.artifacts["fix_context"] = (
                    f"diff 级代码评审发现 {len(findings)} 个问题（必须先修复）：\n"
                    f"{json.dumps(findings, ensure_ascii=False)[:3000]}"
                )
                self.gh.comment(
                    issue["number"],
                    f"🔎 **diff 级代码评审**发现 {len(findings)} 个问题，转修复。\n\n{report[:1000]}",
                )
                state.note(Phase.REDTEAM, f"diff 评审发现 {len(findings)} 个问题，转修复")
                state.phase = Phase.FIX
                return False
            state.artifacts["diff_review_passed"] = True
            self.gh.comment(issue["number"], "🔎 **diff 级代码评审**通过，无阻塞问题。")
        if not bool(self.settings.get("policy.auto_merge", True)):
            return True  # 未开自动合并：PR 留人工合并，流水线照常收尾（diff 评审仍已把关）
        sha = (pr.get("head") or {}).get("sha", "")
        # 配置解析放 try 外：笔误不得混进「CI 不可读降级放行」语义
        ci_wait = int(self.settings.get("policy.ci_wait_seconds", 600) or 0)
        try:
            # 先等 CI 进终态再裁决：只看瞬间快照会把「还在跑」误当绿灯放行
            ci_state = self.gh.wait_for_ci(sha, ci_wait) if sha else "passing"
        except Exception:  # noqa: BLE001 - CI 状态整体不可读时降级放行并留痕
            self.gh.comment(issue["number"], "ℹ️ 无法读取 PR CI 状态（权限或网络），本次跳过 CI 门。")
            ci_state, failures = "passing", []
        else:
            # 失败名单只是佐证：读不到不得把已确知的 failing 改写成放行
            try:
                failures = self.gh.get_ci_failures(sha) if sha else []
            except Exception:  # noqa: BLE001
                failures = []
        if ci_state == "pending":
            self.gh.comment(
                issue["number"],
                "⏳ PR CI 仍在运行，暂不合并；CI 出结果后（check_suite 事件）或下轮运行将直接重试合并，不重复红队。",
            )
            state.note(Phase.REDTEAM, "等待 CI 终态")
            return False
        if failures or ci_state == "failing":
            names = ", ".join(failures) or "（未知检查）"
            state.artifacts["fix_context"] = (
                f"PR #{pr.get('number')} CI 失败：{names}\n请修复实现使 CI 通过。"
            )
            self.gh.comment(
                issue["number"],
                f"⚠️ 评估已通过，但 PR CI 仍有失败（{names}），暂不合并；转修复循环。",
            )
            state.phase = Phase.FIX
            return False
        merged = self.gh.merge_pr(
            int(pr["number"]),
            commit_title=f"{pr.get('title', '').strip() or '[gitbot]'} (#{pr['number']})",
        )
        if not merged:
            # 全自动：合并失败（冲突等）不等人，进修复循环解决；分支保护类问题最终由 fix 上限兜底
            state.artifacts["fix_context"] = (
                f"PR #{pr.get('number')} 自动合并失败（冲突或分支保护）。"
                f"请把 {self.gh.branch} 合并进功能分支解决冲突，并确保满足合并条件后重新交付。"
            )
            self.gh.comment(
                issue["number"],
                "⚠️ 评估已通过，但 PR 自动合并失败；按全自动策略转修复循环解决冲突/合并条件。",
            )
            state.note(Phase.REDTEAM, "合并失败，转修复")
            state.phase = Phase.FIX
            return False
        self.gh.comment(issue["number"], "🔀 评估全绿（测试 + 红蓝对抗），PR 已自动合并。")
        state.stats["merged_prs"] = state.stats.get("merged_prs", 0) + 1
        state.note(Phase.REDTEAM, f"PR #{pr.get('number')} 自动合并")
        return True

    # ---------- 移交人工 ----------

    def _park(self, state: BotState, issue: dict[str, Any], reason: str) -> None:
        """自动流程卡住：打 needs-human 标签并释放流水线，移除标签即可恢复。"""
        if state.phase is Phase.DONE:
            return
        state.checkpoints[str(issue["number"])] = {
            "phase": state.phase.value,
            "artifacts": dict(state.artifacts),
            "review_round": state.review_round,
            "review_findings": list(state.review_findings),
            "review_log": list(state.review_log),
            "redteam_metrics": dict(state.redteam_metrics),
        }
        self.gh.add_labels(issue["number"], [self.labels["needs_human"]])
        self.gh.remove_label(issue["number"], self.labels["in_progress"])
        self.gh.comment(
            issue["number"],
            f"🛑 {reason}，停止本 issue 的自动流程。\n\n"
            f"请人工处理；完成后**移除 `{self.labels['needs_human']}` 标签**即可恢复自动流程。",
        )
        state.note(state.phase, f"移交人工：{reason}")
        state.phase = Phase.DONE

    def _close_linked_bugs(
        self, state: BotState | None, issue_num: int, reason: str, extra: list | None = None
    ) -> None:
        """关闭跟踪卫星单（测试/红队开的 bug）：主线收尾或人工停止时联动。"""
        nums: list = []
        if state is not None:
            nums.extend(state.artifacts.get("linked_bug_issues") or [])
            state.artifacts.pop("linked_bug_issues", None)
        for n in extra or []:
            if n not in nums:
                nums.append(n)
        for n in nums:
            try:
                self.gh.close_issue(int(n), f"✅ {reason}（来源 #{issue_num}）")
            except Exception:  # noqa: BLE001, S110 - 关联 issue 关闭失败不影响主流程
                pass

    # ---------- 人工指令（issue 评论） ----------

    # ---------- /gitbot 指令（全阶段生效） ----------

    _AUTHORIZED_ASSOCIATIONS: ClassVar[set[str]] = {"OWNER", "MEMBER", "COLLABORATOR"}

    def _is_authorized(self, comment: dict[str, Any]) -> bool:
        """指令权限：只有仓库所有者/成员/协作者可驱动流水线。"""
        return comment.get("author_association") in self._AUTHORIZED_ASSOCIATIONS

    def _consume(self, state: BotState, issue_num: int, cid: int) -> None:
        key = f"{issue_num}:{cid}"
        if key not in state.consumed_comments:
            # 不做头部裁剪：裁掉旧 key 会让历史命令被重放误执行
            state.consumed_comments.append(key)
        save_state(state)  # 立即落盘，硬杀后不重放已执行指令

    def _status_report(self, state: BotState, issue: dict[str, Any] | None = None) -> str:
        num = state.issue_number or (issue or {}).get("number")
        lines = ["📊 **GitBot 状态**"]
        active = state.issue_number and (issue is None or state.issue_number == issue.get("number"))
        if active:
            open_findings = [f for f in state.review_findings if f.get("status") in ("open", "reopened")]
            lines += [
                f"- issue：#{num}　阶段：`{state.phase.value}`",
                f"- 审核：第 {state.review_round} 轮，未闭环问题单 {len(open_findings)} 条",
                f"- 修复：第 {state.fix_attempts} 轮（自愈 {state.heal_attempts.get(str(num), 0)}）",
                f"- 消耗：tokens {state.cost_tokens_in}+{state.cost_tokens_out}，估算 ${state.cost_usd}",
                f"- 过程文档：`gitbot/docs/issue-{num}/`",
            ]
        elif issue is not None:
            names = ", ".join(lbl["name"] for lbl in issue.get("labels", []))
            lines.append(f"- issue：#{issue['number']}　标签：{names or '（无）'}")
            lines.append("- 状态：非活动（被 needs-human 挂起或未接管）；`/gitbot retry` 可恢复")
        else:
            lines.append(f"- 当前无活动 issue（阶段 `{state.phase.value}`）")
        return "\n".join(lines)

    def _dispatch_commands(self, state: BotState) -> str | None:
        """处理活动 issue 上的 /gitbot 指令。返回 'handled' 表示状态已改写，跳过本步阶段逻辑。"""
        if not state.issue_number:
            return None
        num = state.issue_number
        changed = False
        for c in self.gh.get_comments(num):  # 正序（旧→新）：同批指令最新者生效
            cid = int(c.get("id", 0))
            if f"{num}:{cid}" in state.consumed_comments:
                continue
            body = (c.get("body") or "").strip()
            if not body.startswith("/gitbot"):
                continue
            if not self._is_authorized(c):
                self.gh.comment(num, "🔒 该指令仅限仓库所有者/成员/协作者执行，已忽略。")
                self._consume(state, num, cid)
                continue
            m = re.match(r"/gitbot\s+(\S+)\s*(.*)", body, re.DOTALL)
            cmd = (m.group(1).lower() if m else "")
            rest = (m.group(2) or "").strip()

            if cmd == "stop":
                self.gh.remove_label(num, self.labels["in_progress"])
                self.gh.add_labels(num, [self.labels["done"]])
                self.gh.close_issue(num, "🛑 人工停止本 issue 的自动流程（已标记完成并关闭）。")
                ck = state.checkpoints.pop(str(num), None)
                extra = list((ck.get("artifacts") or {}).get("linked_bug_issues") or []) if ck else []
                self._close_linked_bugs(state, num, "人工停止", extra)  # 卫星单联动关闭，不留孤儿
                state.note(state.phase, "人工 stop")
                state.phase = Phase.DONE  # 先置 DONE 再消费，崩溃窗口不留旧阶段
                self._consume(state, num, cid)
                return "handled"  # stop 终局，后续指令不再处理
            if cmd == "status":
                self.gh.comment(num, self._status_report(state))
                self._consume(state, num, cid)
                continue  # 非阻塞：继续处理同批其余指令
            if cmd == "retry":
                self.gh.remove_label(num, self.labels["needs_human"])
                state.fix_attempts = 0
                state.heal_attempts[str(num)] = 0
                self.gh.comment(num, "🔁 已清除 needs-human 并重置修复计数，自动流程恢复。")
                self._consume(state, num, cid)
                state.note(state.phase, "人工 retry")
                continue
            if cmd == "approve":
                if state.phase is Phase.REVIEW:
                    state.artifacts.pop("review_status", None)
                    self.gh.comment(num, "✅ 人工批准，进入**开发实施**。")
                    state.note(Phase.REVIEW, "人工 approve")
                    state.phase = Phase.IMPLEMENT  # 先改阶段再消费，崩溃窗口不留旧阶段
                    self._consume(state, num, cid)
                    changed = True
                    continue
                self.gh.comment(num, "ℹ️ `/gitbot approve` 仅在评审/计划门阶段有效（`/gitbot status` 查看当前阶段）。")
                self._consume(state, num, cid)
                continue
            if cmd == "revise":
                if state.phase is Phase.REVIEW and rest:
                    state.artifacts["human_feedback"] = rest
                    state.artifacts.pop("review_status", None)
                    state.review_round = 0
                    state.artifacts.pop("_stagnant_rounds", None)
                    bots.revise_design(self.llm, self.gh.get_issue(num), state)
                    self._sync_base(f"docs: human revision for #{num} [gitbot]")
                    self.gh.comment(num, "🔁 已按人工意见修订设计，进入新一轮审核。")
                    self._consume(state, num, cid)
                    state.note(Phase.REVIEW, "人工 revise")
                    changed = True
                    continue
                self.gh.comment(num, "ℹ️ `/gitbot revise <意见>` 需在评审阶段并附上意见。")
                self._consume(state, num, cid)
                continue
            self.gh.comment(
                num,
                f"❓ 无法识别指令：`{body[:80]}`（支持：`/gitbot status|approve|revise <意见>|retry|stop`）",
            )
            self._consume(state, num, cid)
        return "handled" if changed else None

    def _sweep_parked_commands(self, state: BotState) -> bool:
        """空闲时响应 needs-human（挂起）issue 上的指令；retry 会恢复其自动流程。"""
        try:
            parked = self.gh.list_issues(labels=[self.labels["needs_human"]])
        except Exception:  # noqa: BLE001
            return False
        acted = False
        for issue in parked:
            num = issue["number"]
            for c in self.gh.get_comments(num):  # 正序（旧→新）
                cid = int(c.get("id", 0))
                if f"{num}:{cid}" in state.consumed_comments:
                    continue
                body = (c.get("body") or "").strip()
                if not body.startswith("/gitbot"):
                    continue
                if not self._is_authorized(c):
                    self.gh.comment(num, "🔒 该指令仅限仓库所有者/成员/协作者执行，已忽略。")
                    self._consume(state, num, cid)
                    continue
                m = re.match(r"/gitbot\s+(\S+)\s*(.*)", body, re.DOTALL)
                cmd = (m.group(1).lower() if m else "")
                if cmd == "retry":
                    self.gh.remove_label(num, self.labels["needs_human"])
                    state.heal_attempts[str(num)] = 0
                    self.gh.comment(num, "🔁 已恢复自动流程（needs-human 已移除），将重新接管本 issue。")
                    self._consume(state, num, cid)
                    acted = True
                    continue
                if cmd == "status":
                    self.gh.comment(num, self._status_report(state, issue))
                    self._consume(state, num, cid)
                    continue
                if cmd == "stop":
                    self.gh.remove_label(num, self.labels["needs_human"])
                    self.gh.add_labels(num, [self.labels["done"]])
                    self.gh.close_issue(num, "🛑 已按指令停止并关闭。")
                    ck = state.checkpoints.pop(str(num), None)
                    # 挂起 issue 的卫星单清单在断点里：联动关闭，不留孤儿
                    extra = list((ck.get("artifacts") or {}).get("linked_bug_issues") or []) if ck else []
                    self._close_linked_bugs(None, num, "人工停止", extra)
                    self._consume(state, num, cid)
                    acted = True
                    continue
                if cmd in ("approve", "revise"):
                    # 计划门/评审指令挂起期不消费也不提示：留待恢复接管后由 _dispatch_commands 执行，
                    # 否则 approve 被吞掉，断点恢复后 review_status 已 approved 就死等一条不存在的指令
                    continue
                self.gh.comment(
                    num,
                    f"❓ 挂起中的 issue 支持：`/gitbot status|retry|stop`（收到：`{body[:60]}`）",
                )
                self._consume(state, num, cid)
        return acted

    def finish(self, state: BotState) -> None:
        if state.phase is Phase.DONE:
            state.phase = Phase.WAITING_ISSUE
            state.issue_number = None
            state.issue_title = ""
            state.artifacts = {}
            state.review_log = []
            state.review_findings = []
            state.review_round = 0
            state.redteam_metrics = {}
            state.implement_progress = ""
            state.fix_attempts = 0
            state.note(Phase.DONE, "回到等待新 issue")
