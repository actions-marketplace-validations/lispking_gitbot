"""状态机：每次运行推进当前阶段一步。

维护任务（PR 自愈/周期报表/安全网/分诊）在 maintenance.py，
质量门禁与合并门在 gates.py，/gitbot 指令在 commands.py——均以 Mixin 并入本类。
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any

from . import bots
from .agent_loop import drain_external_usage
from .commands import CommandsMixin
from .config import DEFAULTS, Settings
from .gates import GatesMixin
from .github_ops import Github, GithubAPIError
from .llm import LLM
from .maintenance import MaintenanceMixin
from .state import (
    BotState,
    Phase,
    _state_bool,
    prune_issue_progress,
    reset_for_new_issue,
    save_state,
)


def _write_doc(issue_num: int, name: str, content: str) -> None:
    # 重名自动加序号（如人工 retry 后修复计数归零）：不覆盖此前同名的过程文档
    bots.save_doc(issue_num, bots.unique_doc_name(issue_num, name), content)


def _parse_nonneg_int(value: Any) -> int | None:
    """安全解析非负整数；bool、非数字、无穷与超长数字串返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n >= 0 else None


def _issue_number(value: Any) -> int | None:
    n = _parse_nonneg_int(value)
    return n if n and n > 0 else None


def _parse_dep_indices(raw: Any) -> list[int]:
    """归一化 depends_on（[0,2] / ["0"] / 0 / "0,2" / "无"）为下标列表；坏值静默忽略。"""
    if raw is None or isinstance(raw, bool):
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
                n = _parse_nonneg_int(part)
                if n is not None:
                    out.append(n)
        return out
    if isinstance(raw, (list, tuple)):
        out = []
        for item in raw:
            if isinstance(item, bool):
                continue
            if isinstance(item, int) and item >= 0:
                out.append(item)
            elif isinstance(item, str) and item.strip().isdigit():
                n = _parse_nonneg_int(item.strip())
                if n is not None:
                    out.append(n)
        return out
    return []


class Machine(MaintenanceMixin, GatesMixin, CommandsMixin):
    def __init__(self, settings: Settings, gh: Github, llm: LLM):
        self.settings = settings
        self.gh = gh
        self.llm = llm
        # 用户只覆盖部分标签键时不会丢默认值（默认值统一来自 config.DEFAULTS）
        self.labels = dict(DEFAULTS["labels"])
        raw_labels = settings.raw.get("labels")
        if isinstance(raw_labels, dict):
            for key, value in raw_labels.items():
                if isinstance(key, str) and key.strip() and isinstance(value, str) and value.strip():
                    self.labels[key.strip()] = value.strip()

    # ---------- 入口 ----------

    def run(self, state: BotState, steps: int | None = None) -> None:
        if steps is None:
            steps = self.settings.get_int("workflow.steps_per_run", 1)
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
                # _account 熔断路径会调 GitHub API：它抛错只留痕，不得吞掉 _step 的原始异常，也不得跳过落盘
                try:
                    self._account(state)
                except Exception as exc:  # noqa: BLE001 - 记账失败只留痕，原始异常继续上抛
                    state.note(state.phase, f"用量入账/预算检查失败: {exc}")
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
        rate = self.settings.get_float("budget.usd_per_1m_tokens", 2.0, minimum=0.0)
        total = state.cost_tokens_in + state.cost_tokens_out
        state.cost_usd = round(total / 1_000_000 * rate, 4)
        if add_in or add_out:
            state.stats["tokens_in"] = state.stats.get("tokens_in", 0) + add_in
            state.stats["tokens_out"] = state.stats.get("tokens_out", 0) + add_out
            state.stats["usd"] = state.stats.get("usd", 0) + (add_in + add_out) / 1_000_000 * rate
        if state.phase in (Phase.DONE, Phase.WAITING_ISSUE) or not state.issue_number:
            return
        max_tokens = self.settings.get_int("budget.max_tokens_per_issue", 0, minimum=0)
        max_usd = self.settings.get_float("budget.max_usd_per_issue", 0.0, minimum=0.0)
        over = (max_tokens and total > max_tokens) or (max_usd and state.cost_usd > max_usd)
        if over:
            issue = self.gh.get_issue(state.issue_number)
            self._park(
                state,
                issue,
                f"预算超限（tokens={total}，估算 ${state.cost_usd}），已熔断自动流程",
            )

    # ---------- 阶段 ----------

    def _sync_base(self, message: str) -> None:
        """把状态与过程文档提交到基线分支；只暂存 gitbot/ 产物，避免 WIP 混入。"""
        self.gh.configure_git()
        self.gh.checkout_base()
        self.gh.commit_and_push(message, paths=["gitbot/state", "gitbot/docs"], role="orchestrator")

    def _pick_issue(
        self, state: BotState, open_issues: list[dict[str, Any]] | None = None
    ) -> dict[str, Any] | None:
        """选中下一个待处理 issue：目标标签优先，其次 bug；跳过完成/待人工/父任务/依赖未就绪。

        open_issues 给定时在快照上按标签过滤（省两次分页列表请求）；None 时自行拉取。
        """
        skip = {self.labels["done"], self.labels["needs_human"], self.labels["parent"]}
        for label in (self.labels["target"], self.labels["bug"]):
            pool = open_issues if open_issues is not None else self.gh.list_issues(labels=[label])
            for issue in pool:
                if not isinstance(issue, dict) or _issue_number(issue.get("number")) is None:
                    continue
                names = set(self._label_names(issue))
                if label not in names:
                    continue  # 快照模式：按标签过滤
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
        names = set(self._label_names(issue))
        if self.labels["subtask"] not in names:
            return True
        body = issue.get("body")
        body = body if isinstance(body, str) else ""
        m = re.search(r"\*\*依赖\*\*:([^\n]*)", body)
        if not m:
            return True
        for dep in re.findall(r"#(\d+)", m.group(1)):
            dep_num = _issue_number(dep)
            if dep_num is None:
                continue  # 畸形/超长编号不阻塞流水线
            try:
                d = self.gh.get_issue(dep_num)
            except GithubAPIError as exc:
                if exc.status == 404:
                    continue  # 依赖单已删除：不再阻塞
                return False  # 瞬时故障（5xx/网络）：保守当未完成，宁可晚开工
            except Exception:  # noqa: BLE001 - 测试替身等非 API 异常同样保守
                return False
            d_labels = set(self._label_names(d))
            if d.get("state", "open") != "closed" and self.labels["done"] not in d_labels:
                return False
        return True

    def _satellite_ready(self, issue: dict[str, Any]) -> bool:
        """卫星单门：自动开的跟踪 bug（正文带「来源 #N」）在父任务收尾前不单独开工。"""
        body = issue.get("body")
        body = body if isinstance(body, str) else ""
        m = re.search(r"来源[:：]?\s*#(\d+)", body)
        if not m:
            return True
        parent_num = _issue_number(m.group(1))
        if parent_num is None:
            return True
        try:
            parent = self.gh.get_issue(parent_num)
        except GithubAPIError as exc:
            # 父单已删除：放行卫星单；瞬时故障（5xx/网络）保守等待，防父任务还在跑时重复实施
            return exc.status == 404
        except Exception:  # noqa: BLE001 - 未知读取异常同样保守等待，不得炸断整轮选题
            return False
        if not isinstance(parent, dict):
            return False
        names = set(self._label_names(parent))
        parent_open = parent.get("state", "open") != "closed" and self.labels["done"] not in names
        # 父任务仍 open（含挂起）：等联动关单或人工收掉父任务
        return not parent_open

    @staticmethod
    def _restore_checkpoint(state: BotState, ck: Any) -> None:
        """恢复断点：旧版/手改/损坏字段安全降级，不因 null/类型错让续跑崩溃。"""
        data = ck if isinstance(ck, dict) else {}
        try:
            phase = Phase(data.get("phase") or Phase.ANALYZE.value)
        except (ValueError, TypeError):
            phase = Phase.ANALYZE
        artifacts = data.get("artifacts")
        findings = data.get("review_findings")
        logs = data.get("review_log")
        metrics = data.get("redteam_metrics")
        review_round = _parse_nonneg_int(data.get("review_round")) or 0
        stagnant = _parse_nonneg_int(data.get("stagnant_rounds")) or 0
        state.phase = phase
        state.artifacts = dict(artifacts) if isinstance(artifacts, dict) else {}
        state.review_round = review_round
        state.review_findings = (
            [f for f in findings if isinstance(f, dict)] if isinstance(findings, list) else []
        )
        state.review_log = [r for r in logs if isinstance(r, dict)] if isinstance(logs, list) else []
        state.stagnant_rounds = stagnant
        state.require_all_approvals = _state_bool(data.get("require_all_approvals"), True)
        state.redteam_metrics = dict(metrics) if isinstance(metrics, dict) else {}
        state.fix_attempts = 0
        # 断点续跑视为人工接受继续：清零成本与修复计数，挂起期空转不得提前触发脑洞
        state.cost_tokens_in = state.cost_tokens_out = 0
        state.cost_usd = 0.0
        state.idle_runs = 0
        state.error_streak = 0

    def _waiting(self, state: BotState) -> bool:
        # 一次拉全 open issue，供父任务收尾/挂起指令/分诊/选题共用（省多次分页请求）；
        # 列表不可读时传 None，各子流程回退自己的容错拉取
        try:
            open_issues: list[dict[str, Any]] | None = self.gh.list_issues(state="open")
        except GithubAPIError:  # 读不到就退化为各子流程自行拉取
            open_issues = None
        self._prune_stale_checkpoints(state, open_issues)
        self._close_finished_parents(open_issues)
        if self._sweep_parked_commands(state, open_issues):
            return True
        safety = self._safety_net_check(state)
        digest = self._maybe_post_digest(state)
        triaged = self._triage_new_issues(state, open_issues)
        issue = self._pick_issue(state, open_issues)
        if issue:
            num = _issue_number(issue.get("number"))
            if num is None:
                return triaged or safety or digest
            raw_title = issue.get("title")
            title = raw_title if isinstance(raw_title, str) else ""
            ck = state.checkpoints.pop(str(num), None)
            if ck:
                # 断点续跑：恢复阶段与产物（retry 视为人工接受继续，清零成本与修复计数）
                state.issue_number = num
                state.issue_title = title
                self._restore_checkpoint(state, ck)
                state.heal_attempts[str(num)] = 0  # 续跑视为重新开始自愈预算
                if state.phase is Phase.DONE:
                    # 终局断点不再重新占用 working 标签，避免遗留 stale label
                    self.gh.remove_label(num, self.labels["in_progress"])
                    state.note(Phase.DONE, "断点已完成，清理残留标签")
                    return True
                self.gh.add_labels(num, [self.labels["in_progress"]])
                self.gh.comment(
                    num,
                    f"🔁 已从断点恢复自动流程（阶段 `{state.phase.value}`），成本/修复计数已重置。",
                )
                state.note(state.phase, "断点续跑")
                return True
            reset_for_new_issue(state, num, title)
            names = set(self._label_names(issue))
            if self.labels["bug"] in names:
                state.artifacts["is_bug"] = True
            self.gh.add_labels(num, [self.labels["in_progress"]])
            if self.labels["subtask"] in names and self.settings.get_bool("policy.fast_track_subtasks", True):
                # 子任务快速通道：拆分时已带目标+验收，继承父任务需求文档上下文后直接落地
                state.artifacts["is_subtask"] = True
                self._inherit_parent_context(state, issue)
                if not self._gate_allows_autobuild(state):
                    state.phase = Phase.REVIEW
                    self._wait_plan_gate(state, "子任务快速通道已就绪")
                    state.note(Phase.REVIEW, "子任务等待人工批准")
                    return True
                state.phase = Phase.IMPLEMENT
                self.gh.comment(
                    num,
                    "🤖 GitBot 已接管本子任务，⚡ **快速通道**：继承父任务需求与验收上下文，直接进入实施"
                    "（跳过需求分析/设计/评审/发布准备，保留测试与红蓝对抗）。",
                )
                state.note(Phase.IMPLEMENT, "子任务快速通道：直接实施")
                return True
            self.gh.comment(
                num,
                f"🤖 GitBot 已接管本 issue，进入**需求分析**阶段。\n\n"
                f"（状态机 → `{state.phase.value}`）",
            )
            return True

        if self._pr_self_heal(state):
            return True

        state.idle_runs += 1
        every = self.settings.get_int("workflow.brainstorm_every_n_runs", 4, minimum=1)
        if state.idle_runs >= every:
            state.phase = Phase.BRAINSTORM
            state.note(Phase.BRAINSTORM, "空闲触发脑洞讨论")
            return True
        state.note(Phase.WAITING_ISSUE, f"暂无待处理 issue（第 {state.idle_runs} 次空转）")
        return triaged or safety or digest

    @staticmethod
    def _prune_stale_checkpoints(
        state: BotState, open_issues: list[dict[str, Any]] | None
    ) -> None:
        """清掉不在 open 列表里的 issue 断点：断点只对还能被重新接管的 open issue 有意义。

        每个断点含 artifacts 深拷贝（可达数 KB），人工关闭的挂起单不清理会永久
        占用状态体积；列表不可读（None/畸形）时本轮不删，避免误清。
        """
        if not isinstance(open_issues, (list, tuple)):
            return
        open_keys: set[str] = set()
        for item in open_issues:
            if not isinstance(item, dict):
                continue
            num = _issue_number(item.get("number"))
            if num is not None:
                open_keys.add(str(num))
        for key in list(state.checkpoints):
            if key not in open_keys:
                state.checkpoints.pop(key, None)

    def _inherit_parent_context(self, state: BotState, issue: dict[str, Any]) -> None:
        """子任务快速通道：读取父任务需求/设计文档摘要注入 artifacts（缺失则静默跳过）。"""
        body = issue.get("body")
        m = re.search(r"parent:\s*#(\d+)", body if isinstance(body, str) else "")
        parent = _issue_number(m.group(1)) if m else None
        if parent is None:
            return
        state.artifacts["parent_issue"] = parent
        requirements_name, requirements = bots.latest_requirements_doc(parent)
        if requirements.strip():
            state.artifacts["requirements_path"] = f"gitbot/docs/issue-{parent}/{requirements_name}"
            state.artifacts["requirements_summary"] = requirements[:2000]
        # 审核可能多轮修订设计：必须继承最新修订稿，而不是最初的 02-design.md
        design_name, design = bots.latest_design_doc(parent)
        if design.strip():
            state.artifacts["design_path"] = f"gitbot/docs/issue-{parent}/{design_name}"
            state.artifacts["design_summary"] = design[:2000]

    def _brainstorm(self, state: BotState) -> None:
        ideas = [i for i in bots.brainstorm_bot(self.llm, state) if isinstance(i, dict)]
        self._sync_base("docs: brainstorm [gitbot]")
        state.idle_runs = 0
        state.phase = Phase.WAITING_ISSUE
        if not ideas:
            state.note(Phase.BRAINSTORM, "脑洞讨论未产出可落点子")
            return
        created = []
        failed = 0
        for idea in ideas[:3]:
            body = (
                f"{idea.get('issue_body') or idea.get('mvp', '')}\n\n"
                f"---\n**目标用户**: {idea.get('audience', '')}\n"
                f"**痛点**: {idea.get('pain', '')}\n"
                f"**为什么现在**: {idea.get('why_now', '')}\n\n"
                f"_由脑洞大开 bot 组产出。想推进请打 `{self.labels['target']}` 标签接管流水线；"
                f"不想做请关闭本 issue（不会自动开工）。_"
            )
            try:
                num = self.gh.create_issue(
                    title=f"💡 {idea.get('title', '新产品点子')}",
                    body=body,
                    labels=[self.labels["idea"], self.labels["triaged"]],
                )
            except GithubAPIError:
                failed += 1
                continue  # 单条创建失败不影响其余点子落单
            created.append(f"#{num} {idea.get('title')}")
        state.stats["ideas"] = state.stats.get("ideas", 0) + len(created)
        note = f"脑洞产出: {', '.join(created)}" if created else "脑洞点子均创建失败"
        if failed:
            note += f"（{failed} 条创建失败）"
        state.note(Phase.BRAINSTORM, note)

    def _analyze(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        if state.artifacts.get("subtasks_created"):
            # 崩溃恢复：拆分已落盘的父任务直接转跟踪，避免与子任务重复实施
            self.gh.add_labels(issue["number"], [self.labels["parent"]])
            self.gh.remove_label(issue["number"], self.labels["in_progress"])
            recent = self.gh.get_comments(issue["number"])[-10:]
            if not any(
                isinstance(c, dict) and isinstance(c.get("body"), str) and "拆分已完成" in c["body"]
                for c in recent
            ):
                self.gh.comment(issue["number"], "🧩 拆分已完成，父任务转跟踪（子任务逐个自动处理）。")
            state.note(Phase.ANALYZE, "拆分已完成，转跟踪")
            state.phase = Phase.DONE
            return
        raw_subtasks = state.artifacts.get("subtasks")
        planned = [s for s in raw_subtasks if isinstance(s, dict)] if isinstance(raw_subtasks, (list, tuple)) else []
        if not planned:
            bots.analyst_bot(self.llm, issue, state)  # 已有拆分计划则续拆，不重新分析
            raw_subtasks = state.artifacts.get("subtasks")
            planned = [s for s in raw_subtasks if isinstance(s, dict)] if isinstance(raw_subtasks, (list, tuple)) else []
        self._sync_base(f"docs: requirements for #{state.issue_number} [gitbot]")
        state.note(Phase.ANALYZE, "需求分析完成")

        # 大任务分解（Factory/OpenHands 模式）：拆出子任务 issue，父任务转跟踪
        subtasks = planned
        if subtasks and not state.artifacts.get("subtasks_created"):
            # 幂等续拆：崩溃/重试后按已建数量只补尾部，不重复建树
            linked_pairs: list[tuple[int, str]] = []
            for s in self.gh.list_issues(labels=[self.labels["subtask"]], state="all"):
                if not isinstance(s, dict):
                    continue
                num = _issue_number(s.get("number"))
                body = s.get("body")
                body = body if isinstance(body, str) else ""
                if num is not None and re.search(rf"parent: #{state.issue_number}\b", body):
                    linked_pairs.append((num, body))
            linked_nums = [num for num, _ in linked_pairs]
            nums = [f"#{num}" for num in linked_nums]
            # 下标 → issue 号映射（depends_on 解析用）：续拆时前缀即已建子任务，与创建顺序一致
            num_by_index: list[int] = list(linked_nums)
            req_ref = state.artifacts.get("requirements_path") or (
                f"gitbot/docs/issue-{state.issue_number}/01-requirements.md"
            )
            for abs_idx in range(len(linked_pairs), min(len(subtasks), 20)):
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
                        f"parent: #{state.issue_number}（父任务）\n\n"
                        f"父任务需求文档：`{req_ref}`"
                    ),
                    labels=[self.labels["target"], self.labels["subtask"]],
                )
                num_by_index.append(int(num))
                nums.append(f"#{num}")
                save_state(state)  # 每建一个即落盘，硬杀也不丢计划
            state.stats["subtasks_opened"] = state.stats.get("subtasks_opened", 0) + max(0, len(nums) - len(linked_pairs))
            state.artifacts["subtasks_created"] = True
            save_state(state)  # 标志立即落盘，防止崩溃后重拆
            self.gh.add_labels(issue["number"], [self.labels["parent"]])
            self.gh.remove_label(issue["number"], self.labels["in_progress"])
            dropped = max(0, len(subtasks) - 20)
            trunc_note = f"\n\n⚠️ 拆分共 {len(subtasks)} 条，超出上限 20 的 {dropped} 条已忽略（合并为子任务或另开 issue 处理）。" if dropped else ""
            self.gh.comment(
                issue["number"],
                f"🧩 **已拆分为 {len(nums)} 个细粒度子任务**：{', '.join(nums)}。{trunc_note}\n\n"
                f"子任务走快速通道（继承本任务的需求与验收上下文直接实施），逐个自动处理；全部完成后自动关闭本父任务。",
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
        choice = state.artifacts.get("design_choice")
        if not isinstance(choice, dict):
            choice = {}
        state.review_round = 0
        state.stagnant_rounds = 0
        state.require_all_approvals = self.settings.get_bool("review.require_all_approvals", True)
        state.note(Phase.DESIGN, f"设计完成，选定 {choice.get('selected')}")
        self.gh.comment(
            state.issue_number,
            "📐 **详细设计完成**，进入技术审核组多轮评审。\n\n"
            f"**选定方案**: {choice.get('selected')}\n**理由**: {choice.get('rationale', '')}",
        )
        if state.artifacts.get("is_bug") and self.settings.get_bool("review.skip_for_bugs", True):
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
        max_rounds = self.settings.get_int("review.max_rounds", 20, minimum=1)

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
            stagnant = state.stagnant_rounds + 1
        state.stagnant_rounds = stagnant
        threshold = self.settings.get_int("review.stagnant_rounds", 2, minimum=1)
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
        if self.settings.get_bool("review.auto_resolve_stalemate", True):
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
        self.gh.ensure_branch(branch)

        result = bots.developer_bot(self.llm, self.settings, issue, state)
        # agent 跑完后重钉 git 身份/远端/凭据：防 .git/config 被改后再做网络操作
        self.gh.configure_git()
        if not self._gate_or_route_to_fix(state, issue, branch, "实施"):
            return
        commit_msg = bots.finalize_commit_message(bots.parse_commit_message(result), "feat", issue["number"], result)
        if not self.gh.commit_and_push(commit_msg, branch, role="developer"):
            # 开发 agent 超时/失败/空实现：分支没有任何可提交改动，不能进测试或建 PR
            self.gh.checkout_base()
            state.artifacts["fix_context"] = (
                "开发 agent 未产生任何可提交的改动（可能超时或执行失败），请重新实现本 issue。\n\n"
                f"{result[:2000]}"
            )
            self.gh.comment(
                issue["number"],
                "⚠️ 开发 agent 未产生任何可提交的改动（可能超时或执行失败），不进入测试/PR，转修复循环。",
            )
            state.note(Phase.IMPLEMENT, "开发无改动，转修复")
            state.phase = Phase.FIX
            return
        self.gh.checkout_base()
        _write_doc(issue["number"], "04-implementation.md", result)
        self._sync_base(f"docs: implementation notes for #{issue['number']} [gitbot]")

        if self.settings.get_bool("policy.auto_create_pr", True):
            pr = self.gh.find_pr(f"{self.gh.repo.split('/')[0]}:{branch}", self.gh.branch)
            auto_merge = self.settings.get_bool("policy.auto_merge", True)
            merge_note = "评估（测试 + 红蓝对抗）全绿后将自动合并。" if auto_merge else "请人工评审合并。"
            if not pr:
                try:
                    pr = self.gh.create_pr(
                        title=f"[gitbot] {issue['title']} (#{issue['number']})",
                        body=f"Closes #{issue['number']}\n\n## 实施总结\n{result[:3000]}",
                        head=branch,
                        base=self.gh.branch,
                    )
                except GithubAPIError as exc:
                    # 如 422「No commits between base and branch」等确定性错误：挂起交人工，不进崩溃循环
                    self._park(state, issue, f"创建 PR 失败（{exc}），无法继续自动流程")
                    return
                self.gh.comment(issue["number"], f"🔨 **开发实施完成**，PR: {pr.get('html_url', '')}\n\n🔀 {merge_note}")
            else:
                self.gh.comment(issue["number"], f"🔨 **开发实施完成**，已推送到 `{branch}`。\n\n🔀 {merge_note}")
        else:
            self.gh.comment(
                issue["number"],
                f"🔨 **开发实施完成**，已推送到 `{branch}`"
                "（`policy.auto_create_pr: false`，未创建 PR）。",
            )

        state.note(Phase.IMPLEMENT, "实施完成")
        state.phase = Phase.TEST

    def _test(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        branch = f"gitbot/issue-{issue['number']}"
        self._sync_base(f"docs: pre-test sync for #{issue['number']} [gitbot]")
        self.gh.ensure_branch(branch)

        report, passed = bots.tester_bot(self.llm, self.settings, issue, state)
        # agent 跑完后重钉 git 身份/远端/凭据：防 .git/config 被改后再做网络操作
        self.gh.configure_git()
        commit_msg = bots.finalize_commit_message(bots.parse_commit_message(report), "test", issue["number"], report)
        self.gh.commit_and_push(commit_msg, branch, role="tester")
        self.gh.checkout_base()
        report_name = "05-test-report.md" if state.fix_attempts == 0 else f"05-test-report-fix-{state.fix_attempts}.md"
        _write_doc(issue["number"], report_name, report)
        self._sync_base(f"docs: test report for #{issue['number']} [gitbot]")

        self.gh.comment(
            issue["number"],
            f"🧪 **测试验收** → `{'PASS' if passed else 'FAIL'}`\n\n{report[:1500]}",
        )
        state.note(Phase.TEST, f"测试 {'通过' if passed else '不通过'}")

        if passed:
            state.artifacts.pop("fix_context", None)
            if state.artifacts.get("is_subtask") and self.settings.get_bool("policy.fast_track_subtasks", True):
                state.phase = Phase.REDTEAM  # 发布准备属于整体交付，子任务跳过
            else:
                state.phase = Phase.OPS
        else:
            state.artifacts["fix_context"] = report[:3000]
            if self.settings.get_bool("policy.auto_file_bugs", True) and not state.artifacts.get("bug_filed"):
                # 先认领去重标志再开单：硬杀/重放不得重复开单（跟踪单丢失可补，重复单会双重实施）
                state.artifacts["bug_filed"] = True
                save_state(state)
                try:
                    num = self.gh.create_issue(
                        title=f"🐞 测试未通过：{issue['title']}",
                        body=f"来源 #{issue['number']} 测试验收未通过。\n\n{report[:2000]}",
                        labels=[self.labels["bug"]],
                    )
                except GithubAPIError:
                    state.note(state.phase, "测试 bug 单开失败（内容在 fix_context/报告中）")
                else:
                    self._append_linked_bug(state, num)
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
            if self.settings.get_bool("policy.redteam_auto_file", True) and not state.artifacts.get("redteam_filed"):
                # 先认领批次再逐单开：循环中途崩溃/重放不得整批重复开单
                state.artifacts["redteam_filed"] = True
                save_state(state)
                cap = self.settings.get_int("policy.redteam_file_cap", 10, minimum=1)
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
                    except GithubAPIError:  # 单条开失败跳过，其余照开
                        continue
                    self._append_linked_bug(state, num)
                    save_state(state)  # 每单即时落盘，记录已开清单
                if len(findings) > cap:
                    report_ref = state.artifacts.get("redteam_report_path") or "红队报告"
                    self.gh.comment(
                        issue["number"],
                        f"ℹ️ 红队共 {len(findings)} 条发现，自动开单上限 {cap} 条；"
                        f"其余见 {report_ref}，修复循环按 fix_context 全量处理。",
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
        prune_issue_progress(state, issue["number"])
        self.gh.remove_label(issue["number"], self.labels["in_progress"])
        self.gh.add_labels(issue["number"], [self.labels["done"]])
        self.gh.close_issue(issue["number"], "🎉 全流程完成：需求 → 设计 → 审核 → 实施 → 测试 → 发布准备 → 红蓝对抗通过。")
        state.stats["issues_closed"] = state.stats.get("issues_closed", 0) + 1
        state.note(Phase.REDTEAM, "通过，issue 关闭")
        state.phase = Phase.DONE

    def _fix(self, state: BotState) -> None:
        issue = self.gh.get_issue(state.issue_number)
        # 任何修复都使红队/diff 评审结论失效，须重新评估
        state.artifacts.pop("redteam_passed", None)
        state.artifacts.pop("diff_review_passed", None)
        state.artifacts.pop("awaiting_manual_merge", None)
        state.artifacts.pop("awaiting_ci", None)
        state.fix_attempts += 1
        max_cycles = self.settings.get_int("policy.max_fix_cycles", 25, minimum=1)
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
        branch = f"gitbot/issue-{issue['number']}"
        self.gh.ensure_branch(branch)
        result = bots.developer_bot(self.llm, self.settings, issue, state)
        # agent 跑完后重钉 git 身份/远端/凭据：防 .git/config 被改后再做网络操作
        self.gh.configure_git()
        if not self._gate_or_route_to_fix(state, issue, branch, f"修复第 {state.fix_attempts} 轮"):
            return
        commit_msg = bots.finalize_commit_message(bots.parse_commit_message(result), "fix", issue["number"], result)
        if not self.gh.commit_and_push(commit_msg, branch, role="developer"):
            # 修复 agent 未产生改动：留在修复循环重试（受 max_fix_cycles 约束），不假装修复完成去跑测试
            self.gh.checkout_base()
            self.gh.comment(
                issue["number"],
                f"⚠️ 修复第 {state.fix_attempts}/{max_cycles} 轮未产生任何可提交的改动"
                "（可能超时或执行失败），稍后重试修复。",
            )
            state.note(Phase.FIX, f"第 {state.fix_attempts} 轮修复无改动")
            return
        self.gh.checkout_base()
        # 每轮修复单独落盘：不覆盖首轮 04-implementation.md（审计需保留各轮轨迹）
        _write_doc(issue["number"], f"04-implementation-fix-{state.fix_attempts}.md", result)
        self._sync_base(f"docs: fix notes for #{issue['number']} [gitbot]")
        self.gh.comment(
            issue["number"],
            f"🔧 **修复完成**（第 {state.fix_attempts}/{max_cycles} 轮），回到测试验收。\n\n{result[:800]}",
        )
        state.note(Phase.FIX, f"第 {state.fix_attempts} 轮修复完成")
        state.phase = Phase.TEST

    # ---------- 移交人工 ----------

    def _park(self, state: BotState, issue: dict[str, Any], reason: str) -> None:
        """自动流程卡住：打 needs-human 标签并释放流水线，移除标签即可恢复。"""
        if state.phase is Phase.DONE:
            return
        state.checkpoints[str(issue["number"])] = {
            "phase": state.phase.value,
            # 深拷贝：挂起后状态还会继续演进，断点必须是不可变快照
            "artifacts": copy.deepcopy(state.artifacts),
            "review_round": state.review_round,
            "review_findings": copy.deepcopy(state.review_findings),
            "review_log": copy.deepcopy(state.review_log),
            "stagnant_rounds": state.stagnant_rounds,
            "require_all_approvals": state.require_all_approvals,
            "redteam_metrics": copy.deepcopy(state.redteam_metrics),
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

    @staticmethod
    def _append_linked_bug(state: BotState, num: int) -> None:
        """追加跟踪卫星单：坏/旧版 artifacts 中的非列表值先重置，避免 append 崩溃。"""
        linked = state.artifacts.get("linked_bug_issues")
        if not isinstance(linked, list):
            linked = []
            state.artifacts["linked_bug_issues"] = linked
        linked.append(num)

    def _close_linked_bugs(
        self, state: BotState | None, issue_num: int, reason: str, extra: list | None = None
    ) -> None:
        """关闭跟踪卫星单（测试/红队开的 bug）：主线收尾或人工停止时联动。"""
        nums: list = []
        if state is not None:
            linked = state.artifacts.get("linked_bug_issues")
            if isinstance(linked, list):
                nums.extend(linked)
            state.artifacts.pop("linked_bug_issues", None)
        for n in extra or []:
            if n not in nums:
                nums.append(n)
        for n in nums:
            target = _issue_number(n)
            if target is None:
                if state is not None:
                    state.note(state.phase, f"关联 issue 编号无效（已跳过）: {n!r}")
                continue
            if state is not None:
                prune_issue_progress(state, target)
            try:
                self.gh.close_issue(target, f"✅ {reason}（来源 #{issue_num}）")
            except Exception as exc:  # noqa: BLE001 - 关联 issue 关闭失败不影响主流程，但留痕
                if state is not None:
                    state.note(state.phase, f"关联 issue #{target} 关闭失败: {exc}")

    def finish(self, state: BotState) -> None:
        if state.phase is Phase.DONE:
            state.phase = Phase.WAITING_ISSUE
            state.issue_number = None
            state.issue_title = ""
            state.artifacts = {}
            state.review_log = []
            state.review_findings = []
            state.review_round = 0
            state.stagnant_rounds = 0
            state.require_all_approvals = True
            state.redteam_metrics = {}
            state.implement_progress = ""
            state.fix_attempts = 0
            state.note(Phase.DONE, "回到等待新 issue")
