"""空闲路径的维护任务：父任务收尾、PR 自愈、周期报表、安全网回滚、自动分诊。

以 Mixin 形式并入 Machine：方法仍挂在 Machine 上（测试与调用方零改动）。
"""
from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from . import bots
from .github_ops import GithubAPIError
from .state import BotState, Phase, reset_for_new_issue, save_state


def _as_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n >= 0 else None


def _as_positive_int(value: Any) -> int | None:
    n = _as_nonneg_int(value)
    return n if n and n > 0 else None


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


class MaintenanceMixin:
    def _close_finished_parents(self, open_issues: list[dict[str, Any]] | None = None) -> None:
        """子任务全部关闭后自动关闭父任务（大任务分解的收尾）。"""
        try:
            if open_issues is not None:
                items = open_issues if isinstance(open_issues, (list, tuple)) else []
                parents = [
                    i for i in items
                    if isinstance(i, dict) and self.labels["parent"] in self._label_names(i)
                ]
            else:
                parents = self.gh.list_issues(labels=[self.labels["parent"]])
                if not isinstance(parents, (list, tuple)):
                    return
                parents = [i for i in parents if isinstance(i, dict)]
        except GithubAPIError:
            return
        if not parents:
            return
        try:
            all_subs = self.gh.list_issues(labels=[self.labels["subtask"]], state="all")
        except GithubAPIError:
            return  # 子任务列表读不到：本轮不收尾，下轮再试
        if not isinstance(all_subs, (list, tuple)):
            return
        for p in parents:
            num = _as_positive_int(p.get("number"))
            if num is None:
                continue
            mine = []
            for s in all_subs:
                if not isinstance(s, dict):
                    continue
                if re.search(rf"parent: #{num}\b", _as_text(s.get("body"))):
                    mine.append(s)

            def _finished(sub: dict[str, Any]) -> bool:
                labels = set(self._label_names(sub))
                return sub.get("state", "open") == "closed" or self.labels["done"] in labels

            if mine and all(_finished(s) for s in mine):
                try:
                    self.gh.close_issue(num, "🎉 所有子任务已完成，自动关闭父任务。")
                except GithubAPIError:
                    continue  # 单个父任务关闭失败不影响其余

    def _pr_self_heal(self, state: BotState) -> bool:
        """PR 阻塞自愈（Agent Merge 模式）：CI 失败的 gitbot PR 自动进修复循环。"""
        if not self.settings.get_bool("policy.pr_self_heal", True):
            return False
        max_cycles = self.settings.get_int("policy.max_fix_cycles", 25, minimum=1)
        try:
            prs = self.gh.list_open_prs()
        except GithubAPIError:
            return False
        if not isinstance(prs, (list, tuple)):
            return False
        for pr in prs:
            if not isinstance(pr, dict):
                continue
            head = pr.get("head")
            if not isinstance(head, dict):
                continue
            head_ref = head.get("ref")
            if not isinstance(head_ref, str):
                continue
            m = re.match(r"gitbot/issue-(\d+)$", head_ref)
            if not m:
                continue
            num = _as_positive_int(m.group(1))
            if num is None:
                continue
            sha = head.get("sha")
            sha = sha if isinstance(sha, str) else ""
            try:
                failures = self.gh.get_ci_failures(sha) if sha else []
            except GithubAPIError:  # CI 状态不可读（403/网络）时跳过本轮自愈
                continue
            if not failures:
                continue
            try:
                issue = self.gh.get_issue(num)
            except GithubAPIError:  # 单个 issue 读取失败跳过，不影响其余
                continue
            if not isinstance(issue, dict):
                continue
            names = set(self._label_names(issue))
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
            reset_for_new_issue(state, num, _as_text(issue.get("title")) or f"issue #{num}")
            if prior:
                # 自愈续跑：保留断点里的产物（快速通道标记、联动 bug 清单等）；损坏断点降级忽略
                prior_artifacts = prior.get("artifacts") if isinstance(prior, dict) else None
                if isinstance(prior_artifacts, dict):
                    state.artifacts.update(prior_artifacts)
            # _fix 入口会 +1，预置 N-1 使第 N 轮真正执行（否则第 max 轮宣告后即 park）
            state.fix_attempts = max(0, state.heal_attempts[key] - 1)
            state.artifacts["is_bug"] = self.labels["bug"] in names or bool(state.artifacts.get("is_bug"))
            state.artifacts["is_subtask"] = self.labels["subtask"] in names or bool(state.artifacts.get("is_subtask"))
            state.artifacts["fix_context"] = (
                f"PR #{pr.get('number')} CI 失败：{', '.join(failures)}\n请修复实现使 CI 通过。"
            )
            state.phase = Phase.FIX
            try:
                self.gh.comment(
                    num,
                    f"🔧 PR CI 失败（{', '.join(failures)}），启动自愈修复"
                    f"（第 {state.heal_attempts[key]}/{max_cycles} 轮）。",
                )
            except GithubAPIError:
                pass  # 状态已切到 FIX：留言失败不阻断本轮自愈
            state.note(Phase.FIX, f"PR 自愈触发: {failures}")
            return True
        return False

    def _maybe_post_digest(self, state: BotState) -> bool:
        """周期报表：到点把区间累计（吞吐/成本/迭代）出成一条汇总 issue，出完清零。"""
        if not self.settings.get_bool("digest.enabled", True):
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
        hours = self.settings.get_float("digest.interval_hours", 168)
        if hours <= 0:
            hours = 168.0  # 0/负数退化为默认周期，避免每次空闲都刷日报
        if (now - last).total_seconds() < hours * 3600:
            return False
        s = state.stats if isinstance(state.stats, dict) else {}
        days = max(1.0, (now - last).total_seconds() / 86400)

        def _stat_int(key: str) -> int:
            return _as_nonneg_int(s.get(key)) or 0

        usd_raw = s.get("usd")
        if isinstance(usd_raw, bool):
            usd = 0.0
        else:
            try:
                usd = float(usd_raw) if usd_raw is not None else 0.0
            except (TypeError, ValueError, OverflowError):
                usd = 0.0
            if not math.isfinite(usd) or usd < 0:
                usd = 0.0
        tokens_total = _stat_int("tokens_in") + _stat_int("tokens_out")
        body = (
            f"## 📊 GitBot 周期报表（{state.last_digest_at[:10]} ~ {stamp[:10]}，{days:.0f} 天）\n\n"
            f"| 指标 | 数值 |\n|------|------|\n"
            f"| 关闭 issue | {_stat_int('issues_closed')} |\n"
            f"| 合并 PR | {_stat_int('merged_prs')} |\n"
            f"| 拆分子任务 | {_stat_int('subtasks_opened')} |\n"
            f"| 脑洞点子 | {_stat_int('ideas')} |\n"
            f"| 评审轮次 | {_stat_int('review_rounds')} |\n"
            f"| 修复轮次 | {_stat_int('fix_rounds')} |\n"
            f"| tokens（入+出） | {tokens_total} |\n"
            f"| 成本估算 | ${usd:.2f} |\n\n"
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
        except GithubAPIError:  # 出报失败不得炸断链式续跑，累计并入下期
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
        if not self.settings.get_bool("policy.auto_revert_on_red_main", True):
            return False
        try:
            # 拉宽窗口：状态/文档提交会挤占回溯名额，候选上限只按 [gitbot] 合并计
            commits = self.gh.list_commits(self.gh.branch, limit=50)
        except GithubAPIError:
            return False
        if not isinstance(commits, (list, tuple)) or not commits:
            return False
        tip = commits[0]
        tip_sha = tip.get("sha") if isinstance(tip, dict) else None
        if not isinstance(tip_sha, str) or not tip_sha:
            return False
        try:
            if self.gh.get_ci_state(tip_sha) != "failing":
                return False  # 主干绿（或未终态）：无事可做
        except GithubAPIError:
            return False
        reverted = set(state.reverted_merges)
        budget = self.settings.get_int("policy.revert_lookback", 8, minimum=0)
        for c in commits:
            if budget <= 0:
                break
            if not isinstance(c, dict):
                continue
            sha = c.get("sha")
            if not isinstance(sha, str) or not sha:
                continue
            message = _as_text(c.get("message"))
            subject = message.splitlines()[0] if message else ""
            # 只回滚我们自己的 PR 合并（标题以 [gitbot] 开头），状态/文档提交绝不回滚
            if not subject.startswith("[gitbot]") or sha in reverted:
                continue
            try:
                ci = self.gh.get_ci_state(sha)
            except GithubAPIError:  # 读不到不消耗名额，跳过不误判
                continue
            if ci == "pending":
                continue  # CI 未终态无法归因，不占回溯名额，防止挤掉更早的真凶
            budget -= 1  # 只有确知终态的候选才占回溯名额，防止不可读/未终态 sha 挤掉真凶
            if ci != "failing":
                continue  # 该合并自身是绿的：红是别人弄的，不背锅
            # squash 标题形如 [gitbot] {标题} (#{issue}) (#{pr})：倒数第二个才是 issue 号
            nums = re.findall(r"\(#(\d+)\)", subject)
            issue_num = _as_positive_int(nums[-2]) if len(nums) >= 2 else None
            self._revert_merge(state, sha, subject, issue_num)
            return True  # 每次只处理一个，避免级联误伤
        return False

    def _revert_merge(self, state: BotState, sha: str, subject: str, issue_num: int | None) -> None:
        try:
            self.gh.configure_git()
            self.gh.checkout_base()
            ok = self.gh.revert_commit(sha)
        except (RuntimeError, OSError):  # git 冲突/子进程失败按「尝试过但失败」上报
            ok = False
        # 回滚动作完成（成功或已尝试）即记账：防硬杀后二次 revert 误报
        state.reverted_merges.append(sha)
        state.reverted_merges = state.reverted_merges[-50:]
        save_state(state)
        try:
            failures = self.gh.get_ci_failures(sha)
        except GithubAPIError:  # 失败名单只是佐证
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
        except GithubAPIError:
            # 开单失败降级到源 issue 留言：回滚已记账，绝不重放；跟踪单丢失但不静默
            num = None
            if issue_num:
                try:
                    self.gh.comment(issue_num, f"🚨 主干 CI 变红，已回滚 `{sha[:7]}`（跟踪单开失败，请人工补录）。")
                except GithubAPIError:
                    pass
        if issue_num and num is not None:
            try:
                self.gh.comment(issue_num, f"🚨 合并后主干 CI 变红，已{'自动回滚' if ok else '尝试回滚（失败，需人工）'}；跟踪 issue `#{num}`。")
            except GithubAPIError:
                pass
        state.note(Phase.WAITING_ISSUE, f"安全网：回滚 {'成功' if ok else '失败'} {sha[:7]}，开单 {f'#{num}' if num else '（失败降级）'}")

    def _mirror_labels(self, issue: dict[str, Any], labels: list[str]) -> None:
        """把刚加的标签同步进内存快照（快照模式下同轮选题要能看到新标签；已存在不重复加）。"""
        existing = issue.get("labels")
        if not isinstance(existing, list):
            existing = []
            issue["labels"] = existing
        names = set(self._label_names(issue))
        for label in labels:
            if label not in names:
                existing.append({"name": label})
                names.add(label)

    def _triage_new_issues(
        self, state: BotState, open_issues: list[dict[str, Any]] | None = None
    ) -> bool:
        """自动分诊：未打任何 gitbot 标签的新 issue 由 LLM 分类，高置信自动打标接管。"""
        if not self.settings.get_bool("policy.auto_triage", True):
            return False
        if open_issues is not None:
            issues = open_issues
        else:
            try:
                issues = self.gh.list_issues(state="open")
            except GithubAPIError:
                return False
        if not isinstance(issues, (list, tuple)):
            return False
        managed = set(self.labels.values())
        budget = self.settings.get_int("policy.triage_batch", 3, minimum=0) or 3
        acted = False
        for issue in issues:
            if budget <= 0:
                break
            if not isinstance(issue, dict):
                continue
            num = _as_positive_int(issue.get("number"))
            if num is None:
                continue
            names = set(self._label_names(issue))
            if names & managed:
                continue  # 已带 gitbot 标签（含 triaged/report）：分诊过或在流程内
            budget -= 1
            try:
                verdict = bots.triage_bot(self.llm, issue)
                if not isinstance(verdict, dict):
                    raise TypeError("分诊结论不是对象")
                kind = str(verdict.get("kind") or "").strip().lower()
                confidence = str(verdict.get("confidence") or "").strip().lower()
                reason = str(verdict.get("reason") or "")
                if kind not in {"bug", "feature", "question", "unclear"} or confidence not in {"high", "low"}:
                    raise ValueError("分诊结论缺少合法 kind/confidence")
            except Exception:  # noqa: BLE001, S112 - 单条分诊失败/返回畸形不打断整轮，下次再试
                continue
            try:
                if confidence == "high" and kind in ("bug", "feature"):
                    label = self.labels["bug"] if kind == "bug" else self.labels["target"]
                    self.gh.add_labels(num, [self.labels["triaged"], label])
                    self._mirror_labels(issue, [self.labels["triaged"], label])
                    self.gh.comment(
                        num,
                        f"🤖 **自动分诊**：判定为 `{kind}`，已打 `{label}` 接管流水线。\n\n"
                        f"依据：{reason or '（无）'}\n\n"
                        f"_误判请移除标签（或 `/gitbot stop`），人工指定请用 `{self.labels['target']}` / `{self.labels['bug']}`。_",
                    )
                else:
                    self.gh.add_labels(num, [self.labels["triaged"]])
                    self._mirror_labels(issue, [self.labels["triaged"]])
                    self.gh.comment(
                        num,
                        f"🤖 **自动分诊**：类型不确定（`{kind}`，置信 {confidence}），请人工打标："
                        f"`{self.labels['target']}`（需求）或 `{self.labels['bug']}`（缺陷）。\n\n"
                        f"依据：{reason or '（无）'}",
                    )
            except GithubAPIError:
                continue  # 打标/留言失败：跳过该单，下轮重试（不记 acted）
            state.note(state.phase, f"分诊 #{num} → {kind}/{confidence}")
            acted = True
        return acted
