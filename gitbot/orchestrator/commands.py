"""/gitbot 人工指令：全阶段分发、挂起 issue 扫描、评论增量游标。

以 Mixin 形式并入 Machine：方法仍挂在 Machine 上（测试与调用方零改动）。
"""
from __future__ import annotations

import re
from typing import Any, ClassVar

from . import bots
from .github_ops import GithubAPIError
from .state import BotState, Phase, save_state


class CommandsMixin:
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

    # ---------- 评论增量游标 ----------

    def _fetch_comments_since(self, state: BotState, num: int) -> list[dict[str, Any]]:
        key = str(num)
        since = state.comments_since.get(key)
        return self.gh.get_comments(num, since=since)

    def _advance_cursor(self, state: BotState, num: int, comments: list[dict[str, Any]]) -> None:
        """结算后推进评论游标：遇到仍未消费的 /gitbot 指令即停（绝不跳过待执行指令）。

        游标取评论的 updated_at/created_at（ISO UTC 字符串可直接比较大小）；
        没有时间戳的替身/旧数据不推进——退化为全量扫描但不丢指令。
        """
        key = str(num)
        cursor = state.comments_since.get(key)
        for c in comments:
            cid = int(c.get("id", 0))
            body = (c.get("body") or "").strip()
            if body.startswith("/gitbot") and f"{num}:{cid}" not in state.consumed_comments:
                break
            ts = c.get("updated_at") or c.get("created_at")
            if isinstance(ts, str) and ts > (cursor or ""):
                cursor = ts
        if cursor:
            state.comments_since[key] = cursor

    def _pending_commands(
        self, state: BotState, num: int
    ) -> tuple[list[tuple[int, str, str, str]], list[dict[str, Any]]]:
        """扫描 issue 上待处理的已授权 /gitbot 指令。

        返回 (pending, comments)：pending 为 (cid, cmd, rest, body)，按评论正序（旧→新）。
        非指令评论忽略；未授权指令就地回复并消费。调用方处理完后必须调用 _advance_cursor。
        """
        comments = self._fetch_comments_since(state, num)
        pending: list[tuple[int, str, str, str]] = []
        for c in comments:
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
            rest = (m.group(2) or "").strip() if m else ""
            pending.append((cid, cmd, rest, body))
        return pending, comments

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

    @staticmethod
    def _checkpoint_linked_bugs(ck: Any) -> list:
        """从断点安全提取待联动关闭的卫星单清单（兼容损坏/旧版断点）。"""
        if not isinstance(ck, dict):
            return []
        artifacts = ck.get("artifacts")
        if not isinstance(artifacts, dict):
            return []
        raw = artifacts.get("linked_bug_issues")
        return list(raw) if isinstance(raw, list) else []

    def _dispatch_commands(self, state: BotState) -> str | None:
        """处理活动 issue 上的 /gitbot 指令。返回 'handled' 表示状态已改写，跳过本步阶段逻辑。"""
        if not state.issue_number:
            return None
        num = state.issue_number
        changed = False
        pending, comments = self._pending_commands(state, num)
        try:
            for cid, cmd, rest, body in pending:
                if cmd == "stop":
                    self.gh.remove_label(num, self.labels["in_progress"])
                    self.gh.add_labels(num, [self.labels["done"]])
                    self.gh.close_issue(num, "🛑 人工停止本 issue 的自动流程（已标记完成并关闭）。")
                    ck = state.checkpoints.pop(str(num), None)
                    extra = self._checkpoint_linked_bugs(ck)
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
                        state.stagnant_rounds = 0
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
        finally:
            self._advance_cursor(state, num, comments)
        return "handled" if changed else None

    def _sweep_parked_commands(
        self, state: BotState, open_issues: list[dict[str, Any]] | None = None
    ) -> bool:
        """空闲时响应 needs-human（挂起）issue 上的指令；retry 会恢复其自动流程。"""
        try:
            if open_issues is not None:
                parked = [
                    i for i in open_issues
                    if self.labels["needs_human"] in {lbl["name"] for lbl in i.get("labels", [])}
                ]
            else:
                parked = self.gh.list_issues(labels=[self.labels["needs_human"]])
        except GithubAPIError:
            return False
        acted = False
        for issue in parked:
            num = issue["number"]
            try:
                pending, comments = self._pending_commands(state, num)
            except GithubAPIError:
                continue  # 单个 issue 评论读不到不影响其余挂起单
            try:
                for cid, cmd, _rest, body in pending:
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
                        extra = self._checkpoint_linked_bugs(ck)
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
            except GithubAPIError:
                continue  # 中途 API 失败：已消费的已落盘，未消费指令游标不会越过
            finally:
                self._advance_cursor(state, num, comments)
        return acted