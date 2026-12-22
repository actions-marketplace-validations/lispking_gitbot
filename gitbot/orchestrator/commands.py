"""/gitbot 人工指令：全阶段分发、挂起 issue 扫描、评论增量游标。

以 Mixin 形式并入 Machine：方法仍挂在 Machine 上（测试与调用方零改动）。
"""
from __future__ import annotations

import re
from typing import Any, ClassVar

from . import bots
from .github_ops import GithubAPIError
from .state import BotState, Phase, prune_issue_progress, save_state


class CommandsMixin:
    _AUTHORIZED_ASSOCIATIONS: ClassVar[set[str]] = {"OWNER", "MEMBER", "COLLABORATOR"}

    def _is_authorized(self, comment: dict[str, Any]) -> bool:
        """指令权限：只有仓库所有者/成员/协作者可驱动流水线。"""
        assoc = comment.get("author_association")
        return isinstance(assoc, str) and assoc in self._AUTHORIZED_ASSOCIATIONS

    @staticmethod
    def _comment_id(comment: dict[str, Any]) -> int | None:
        """安全解析评论 id；缺失、非正整数或超长非数字一律视为无效。"""
        raw = comment.get("id")
        if isinstance(raw, bool):
            return None
        try:
            cid = int(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        return cid if cid > 0 else None

    @staticmethod
    def _issue_number(value: Any) -> int | None:
        """容错解析 issue 编号：拒绝布尔/非正数，接受数字字符串。"""
        if isinstance(value, bool):
            return None
        try:
            n = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return n if n > 0 else None

    @staticmethod
    def _comment_body(comment: dict[str, Any]) -> str:
        body = comment.get("body")
        return body.strip() if isinstance(body, str) else ""

    @staticmethod
    def _is_command_body(body: str) -> bool:
        """是否为 /gitbot 指令：要求精确前缀，`/gitbotfoo` 等普通文本不得被当成指令消费。"""
        return body == "/gitbot" or (body.startswith("/gitbot") and body[7].isspace())

    @staticmethod
    def _label_names(issue: Any) -> list[str]:
        """容错提取 label 名称，忽略非列表/畸形条目。"""
        if not isinstance(issue, dict):
            return []
        labels = issue.get("labels")
        if not isinstance(labels, (list, tuple)):
            return []
        names: list[str] = []
        for lbl in labels:
            if isinstance(lbl, dict) and isinstance(lbl.get("name"), str):
                names.append(lbl["name"])
            elif isinstance(lbl, str):
                names.append(lbl)
        return names

    def _consume(self, state: BotState, issue_num: int, cid: int) -> None:
        key = f"{issue_num}:{cid}"
        if key not in state.consumed_comments:
            # 只按游标增量裁剪（见 _prune_consumed_before）：乱裁旧 key 会让历史命令被重放
            state.consumed_comments.append(key)
        save_state(state)  # 立即落盘，硬杀后不重放已执行指令

    # ---------- 评论增量游标 ----------

    def _fetch_comments_since(self, state: BotState, num: int) -> list[dict[str, Any]]:
        key = str(num)
        since = state.comments_since.get(key)
        return self.gh.get_comments(num, since=since)

    def _advance_cursor(self, state: BotState, num: int, comments: list[dict[str, Any]]) -> None:
        """结算后推进评论游标：遇到仍未消费的 /gitbot 指令即停（绝不跳过待执行指令）。

        游标取评论的 updated_at/created_at（ISO UTC 字符串可直接比较大小）。
        GitHub 的 since 是闭区间（updated_at >= since，已实测）：游标可以等于边界评论
        的时间戳，边界评论会被再次返回并由 consumed_comments 去重；与游标同秒的新评论
        同样会被带回来，不会漏指令。没有时间戳的替身/旧数据不推进——退化为全量扫描
        但不丢指令。
        """
        key = str(num)
        cursor = state.comments_since.get(key)
        if not isinstance(cursor, str):
            cursor = None
        initial = cursor
        for c in comments:
            if not isinstance(c, dict):
                continue
            cid = self._comment_id(c)
            body = self._comment_body(c)
            ts = c.get("updated_at") or c.get("created_at")
            if self._is_command_body(body) and (
                cid is None or f"{num}:{cid}" not in state.consumed_comments
            ):
                # 旧评论被编辑后 updated_at 可能晚于后面的指令：游标不得越过未消费指令，
                # 否则 since 过滤会永久跳过它；无法取得指令时间时保持原游标不变。
                if isinstance(ts, str):
                    cursor = ts if cursor is None else min(cursor, ts)
                else:
                    cursor = initial
                break
            if isinstance(ts, str) and (cursor is None or ts > cursor):
                cursor = ts
        if cursor:
            state.comments_since[key] = cursor
            self._prune_consumed_before(state, num, comments, cursor)

    def _prune_consumed_before(
        self, state: BotState, num: int, comments: list[dict[str, Any]], cursor: str
    ) -> None:
        """裁掉游标之前的已消费键：since 为闭区间，时间戳早于游标的评论不会再被返回。

        只保留本批评论里时间戳 >= 游标的已消费键——含与游标同秒的边界评论（闭区间
        会再次返回它，必须继续靠 consumed_comments 去重）；无时间戳的键不参与裁剪。
        """
        keep: set[str] = set()
        for c in comments:
            if not isinstance(c, dict):
                continue
            cid = self._comment_id(c)
            ts = c.get("updated_at") or c.get("created_at")
            if cid is not None and isinstance(ts, str) and ts >= cursor:
                keep.add(f"{num}:{cid}")
        prefix = f"{num}:"
        state.consumed_comments = [
            k for k in state.consumed_comments if not k.startswith(prefix) or k in keep
        ]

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
            if not isinstance(c, dict):
                continue
            cid = self._comment_id(c)
            if cid is None:
                continue
            if f"{num}:{cid}" in state.consumed_comments:
                continue
            body = self._comment_body(c)
            if not self._is_command_body(body):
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
        active_num = self._issue_number(state.issue_number)
        raw_num = issue.get("number") if isinstance(issue, dict) else None
        issue_num = self._issue_number(raw_num)
        active = active_num is not None and (issue is None or issue_num == active_num)
        num = active_num if active else (issue_num if issue_num is not None else raw_num)
        if num is None:
            num = active_num
        lines = ["📊 **GitBot 状态**"]
        if active:
            open_findings = [f for f in state.review_findings if f.get("status") in ("open", "reopened")]
            lines += [
                f"- issue：#{num}　阶段：`{state.phase.value}`",
                f"- 审核：第 {state.review_round} 轮，未闭环问题单 {len(open_findings)} 条",
                f"- 修复：第 {state.fix_attempts} 轮（自愈 {state.heal_attempts.get(str(num), 0)}）",
                f"- 消耗：tokens {state.cost_tokens_in}+{state.cost_tokens_out}，估算 ${state.cost_usd}",
                f"- 过程文档：`gitbot/docs/issue-{num}/`",
            ]
        elif isinstance(issue, dict):
            names = ", ".join(self._label_names(issue))
            lines.append(f"- issue：#{num}　标签：{names or '（无）'}")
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
                    prune_issue_progress(state, num)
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
                    hint = ""
                    if state.phase is Phase.REVIEW:
                        review_status = state.artifacts.get("review_status")
                        if review_status == "stuck":
                            hint = (
                                "ℹ️ 当前处于审核僵持（stuck），`/gitbot retry` 不改变评审结论；"
                                "请用 `/gitbot approve` 放行、`/gitbot revise <意见>` 打回修订，或 `/gitbot stop` 停止。"
                            )
                        elif review_status == "approved":
                            hint = (
                                "ℹ️ 当前在计划门等待人工批准，`/gitbot retry` 不会推进；"
                                "请用 `/gitbot approve` 进入实施、`/gitbot revise <意见>` 返工，或 `/gitbot stop` 停止。"
                            )
                    if hint:
                        self.gh.comment(num, hint)
                        state.note(state.phase, "人工 retry（评审门等待中未推进，已提示）")
                    else:
                        self.gh.comment(num, "🔁 已清除 needs-human 并重置修复计数，自动流程恢复。")
                        state.note(state.phase, "人工 retry")
                    self._consume(state, num, cid)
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
                items = open_issues if isinstance(open_issues, (list, tuple)) else []
                parked = [
                    i for i in items
                    if self.labels["needs_human"] in self._label_names(i)
                ]
            else:
                parked = self.gh.list_issues(labels=[self.labels["needs_human"]])
        except GithubAPIError:
            return False
        acted = False
        for issue in parked:
            num = self._issue_number(issue.get("number")) if isinstance(issue, dict) else None
            if num is None:
                continue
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
                        prune_issue_progress(state, num)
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