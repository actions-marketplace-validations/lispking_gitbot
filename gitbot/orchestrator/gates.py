"""质量门禁、计划门与合并门（diff 评审 → CI 终态 → 合并）。

以 Mixin 形式并入 Machine：方法仍挂在 Machine 上（测试与调用方零改动）。
"""
from __future__ import annotations

import json
import subprocess
from typing import Any

from . import bots
from .agent_loop import _run_guarded, _scrub_env
from .config import WORKSPACE
from .github_ops import GithubAPIError
from .state import BotState, Phase


def _pr_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


class GatesMixin:
    def _gate_allows_autobuild(self, state: BotState) -> bool:
        """计划门（分级自治）：是否允许不经人工批准直接实施。"""
        autonomy = str(self.settings.get("policy.autonomy", "full")).strip().lower()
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

    def _run_quality_gates(self) -> tuple[bool, str]:
        """开发/修复提交前的硬门禁：lint + test 不绿不流转（quality.* 配置，未配置则放行）。"""
        gates = [
            ("lint", str(self.settings.get("quality.lint_command", "") or "").strip()),
            ("test", str(self.settings.get("quality.test_command", "") or "").strip()),
        ]
        gates = [(n, c) for n, c in gates if c]
        if not gates:
            return True, "（未配置 quality.lint_command / quality.test_command，跳过硬门禁）"
        timeout = self.settings.get_int("quality.timeout_seconds", 600, minimum=0) or 600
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
            except OSError as exc:
                report.append(f"### {name}：`{cmd}` → ❌ 无法执行（{exc}）")
                passed = False
        return passed, "\n".join(report)

    def _gate_or_route_to_fix(self, state: BotState, issue: dict[str, Any], branch: str, verb: str) -> bool:
        """质量门禁：通过返回 True 继续提交流转；失败则保存 WIP 并转修复。"""
        ok, gate_report = self._run_quality_gates()
        if ok:
            return True
        if self.settings.get_bool("quality.commit_wip_on_failure", True):
            self.gh.commit_and_push(f"wip: quality gate failed for #{issue['number']} [gitbot]", branch, role="developer")
        else:
            # 不保存 WIP 时必须清掉脏工作区，否则 checkout 基线会带着改动甚至混进后续提交
            self.gh.discard_worktree()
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
        if not self.settings.get_bool("policy.auto_create_pr", True):
            return True  # 无 PR 可合
        branch = f"gitbot/issue-{issue['number']}"
        pr = self.gh.find_pr(f"{self.gh.repo.split('/')[0]}:{branch}", self.gh.branch)
        if not pr:
            # 区分「已合并/只推分支」与「人工关掉 PR 未合并」：后者不得宣告全流程完成
            closed = self.gh.find_pr(f"{self.gh.repo.split('/')[0]}:{branch}", self.gh.branch, state="all")
            if isinstance(closed, dict):
                if closed.get("merged_at"):
                    # 人工合并完成：直接收尾，不发“未找到可合并的 PR”的误导性评论
                    state.note(Phase.REDTEAM, f"PR #{closed.get('number')} 已合并，进入收尾")
                    return True
                if closed.get("state") == "closed":
                    self._park(state, issue, "PR 被人工关闭且未合并，不能宣告完成")
                    return False
            self.gh.comment(issue["number"], "ℹ️ 未找到可合并的 PR（可能已合并或仅推了分支）。")
            return True
        pr_num = _pr_number(pr.get("number"))
        if pr_num is None:
            self._park(state, issue, "PR 响应缺少有效编号，无法完成合并前检查")
            return False
        # diff 级代码评审：设计已过不等于实现没走样；有问题/解析失败都不进合并。
        # 无论是否自动合并都要跑——人工合并者同样需要这道「实现不走样」的硬校验
        if self.settings.get_bool("review.diff_review", True) and not state.artifacts.get("diff_review_passed"):
            try:
                diff = self.gh.get_pr_diff(pr_num)
            except GithubAPIError:  # 重试耗尽/权限类 API 错误：diff 拉不到就无从审起：fail-closed 转人工，绝不能当空评审放行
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
        auto_merge = self.settings.get_bool("policy.auto_merge", True)
        head = pr.get("head")
        sha = head.get("sha") if isinstance(head, dict) else ""
        if not isinstance(sha, str):
            sha = ""
        # 配置解析放 try 外：笔误不得混进「CI 不可读降级放行」语义
        ci_wait = self.settings.get_int("policy.ci_wait_seconds", 600, minimum=0)
        try:
            if auto_merge:
                # 先等 CI 进终态再裁决：只看瞬间快照会把「还在跑」误当绿灯放行
                ci_state = self.gh.wait_for_ci(sha, ci_wait) if sha else "passing"
            else:
                # 人工合并模式不阻塞等 CI（每轮 cron 时间有限）：只取一次快照，
                # 未终态留待 check_suite 事件或下轮再看；但 CI 失败绝不能交给人合并
                ci_state = self.gh.get_ci_state(sha) if sha else "passing"
        except GithubAPIError:  # CI 状态整体不可读（权限/网络）时降级放行并留痕
            self.gh.comment(issue["number"], "ℹ️ 无法读取 PR CI 状态（权限或网络），本次跳过 CI 门。")
            ci_state, failures = "passing", []
        else:
            # 失败名单只是佐证：读不到不得把已确知的 failing 改写成放行
            try:
                failures = self.gh.get_ci_failures(sha) if sha else []
            except GithubAPIError:
                failures = []
        if ci_state == "pending":
            if auto_merge and not state.artifacts.get("awaiting_ci"):
                state.artifacts["awaiting_ci"] = True
                self.gh.comment(
                    issue["number"],
                    "⏳ PR CI 仍在运行，暂不合并；CI 出结果后（check_suite 事件）或下轮运行将直接重试合并，不重复红队。",
                )
            state.note(Phase.REDTEAM, "等待 CI 终态")
            return False
        if failures or ci_state == "failing":
            names = ", ".join(failures) or "（未知检查）"
            state.artifacts["fix_context"] = (
                f"PR #{pr_num} CI 失败：{names}\n请修复实现使 CI 通过。"
            )
            self.gh.comment(
                issue["number"],
                f"⚠️ 评估已通过，但 PR CI 仍有失败（{names}），暂不{'合并' if auto_merge else '交付人工合并'}；转修复循环。",
            )
            state.note(Phase.REDTEAM, "PR CI 失败，转修复")
            state.phase = Phase.FIX
            return False
        if not auto_merge:
            # 人工合并模式：PR 仍开 → 保持 issue 打开等待人工合并（diff 评审与 CI 已把关），
            # 合并后由 pull_request closed 事件或下轮运行收尾，未合并绝不关闭 issue
            if not state.artifacts.get("awaiting_manual_merge"):
                state.artifacts["awaiting_manual_merge"] = True
                self.gh.comment(
                    issue["number"],
                    f"⏳ PR #{pr_num} 已通过评估（diff 评审与 CI 均通过），等待人工合并；"
                    f"合并后自动收尾并关闭 issue。",
                )
                state.note(Phase.REDTEAM, "等待人工合并 PR")
            return False
        raw_title = pr.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        merged = self.gh.merge_pr(pr_num, commit_title=f"{title or '[gitbot]'} (#{pr_num})")
        if not merged:
            # 全自动：合并失败（冲突等）不等人，进修复循环解决；分支保护类问题最终由 fix 上限兜底
            state.artifacts["fix_context"] = (
                f"PR #{pr_num} 自动合并失败（冲突或分支保护）。"
                f"请把 {self.gh.branch} 合并进功能分支解决冲突，并确保满足合并条件后重新交付。"
            )
            self.gh.comment(
                issue["number"],
                "⚠️ 评估已通过，但 PR 自动合并失败；按全自动策略转修复循环解决冲突/合并条件。",
            )
            state.note(Phase.REDTEAM, "合并失败，转修复")
            state.phase = Phase.FIX
            return False
        state.stats["merged_prs"] = state.stats.get("merged_prs", 0) + 1
        state.note(Phase.REDTEAM, f"PR #{pr_num} 自动合并")
        try:
            self.gh.comment(issue["number"], "🔀 评估全绿（测试 + 红蓝对抗），PR 已自动合并。")
        except GithubAPIError:
            # 合并已发生，不能因通知失败把成功合并变成失败重试/重复计数
            state.note(Phase.REDTEAM, "PR 已合并但评论通知失败")
        return True
