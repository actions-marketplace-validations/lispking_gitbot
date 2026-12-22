"""工作流状态：持久化到 gitbot/state/state.json + append-only 事件日志 events.jsonl。"""
from __future__ import annotations

import json
import math
import os
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from .config import STATE_DIR
from .safety import redact_secrets

STATE_PATH = STATE_DIR / "state.json"
EVENTS_PATH = STATE_DIR / "events.jsonl"

# review_log 只保留最近若干条（3 位审核人 × 4 轮 = 12 条）：上下文取用只回看最近 3 轮，
# 更早的发言在 03-review-round-*.md 文档里可查；不截断会让 state.json 随轮次无限膨胀。
REVIEW_LOG_MAX_ENTRIES = 12
STATE_MAX_BYTES = 5 * 1024 * 1024  # 状态文件硬上限：异常/恶意超大文件不得整读入内存
EVENTS_HARD_MAX_BYTES = 8 * 1024 * 1024  # 事件日志硬上限：超大文件直接丢弃，不再整读做轮转


def _remove_path(path: Path) -> None:
    """删除任意路径条目（含符号链接/目录），用于清理被 agent 植入的异常状态路径。"""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    elif path.is_dir():
        shutil.rmtree(path)


def _prepare_parent(path: Path) -> None:
    parent = path.parent
    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
        _remove_path(parent)
    parent.mkdir(parents=True, exist_ok=True)


def _prepare_file(path: Path) -> None:
    """目标为符号链接/目录时先移除，真实文件保留（供追加/原子替换）。"""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        _remove_path(path)


def trim_review_log(state: BotState) -> None:
    if len(state.review_log) > REVIEW_LOG_MAX_ENTRIES:
        state.review_log = state.review_log[-REVIEW_LOG_MAX_ENTRIES:]


class Phase(str, Enum):
    WAITING_ISSUE = "waiting_issue"
    BRAINSTORM = "brainstorm"
    ANALYZE = "analyze"
    DESIGN = "design"
    REVIEW = "review"
    IMPLEMENT = "implement"
    TEST = "test"
    OPS = "ops"
    REDTEAM = "redteam"
    FIX = "fix"
    DONE = "done"


@dataclass
class BotState:
    phase: Phase = Phase.WAITING_ISSUE
    issue_number: int | None = None
    issue_title: str = ""
    # 阶段间共享的工作记忆（各 bot 的产出摘要）
    artifacts: dict[str, Any] = field(default_factory=dict)
    review_round: int = 0
    review_log: list[dict[str, Any]] = field(default_factory=list)
    # 评审早停/通过规则（显式字段，不再塞进 artifacts 魔法键）
    stagnant_rounds: int = 0
    require_all_approvals: bool = True
    # 评审 finding 持久化（跨轮 resolve/reopen，PR-Agent 模式）
    review_findings: list[dict[str, Any]] = field(default_factory=list)
    # 红队量化指标（逃逸率/误拒率）
    redteam_metrics: dict[str, Any] = field(default_factory=dict)
    implement_progress: str = ""
    fix_attempts: int = 0
    idle_runs: int = 0
    # 连续顶层运行异常次数（跨运行持久化）：达到阈值后自动挂起当前 issue，防确定性错误反复刷屏
    error_streak: int = 0
    consumed_comments: list[str] = field(default_factory=list)
    # 评论增量游标（issue号 → 最后已结算评论的 updated_at）：只拉新评论，省 GitHub API 配额
    comments_since: dict[str, str] = field(default_factory=dict)
    # 成本三元组（每 issue 重置，预算熔断依据）
    cost_tokens_in: int = 0
    cost_tokens_out: int = 0
    cost_usd: float = 0.0
    # PR 自愈轮数（按 issue 号累计，跨运行生效，防止无限自愈）
    heal_attempts: dict[str, int] = field(default_factory=dict)
    # 已被安全网回滚的合并提交 sha（幂等：同一合并只回滚一次）
    reverted_merges: list[str] = field(default_factory=list)
    # 周期报表累计（tokens/轮次/吞吐），出报后清零
    stats: dict[str, float] = field(default_factory=dict)
    # 上次周报时间（ISO UTC；空 = 起算观察期，不出零数据报）
    last_digest_at: str = ""
    # park 时的断点快照（issue号 → phase/artifacts 等），供 retry 续跑而非全流程重来
    checkpoints: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)

    def note(self, phase: Phase | str, message: str) -> None:
        event = {
            "at": _now(),
            "phase": getattr(phase, "value", phase),
            "message": redact_secrets(str(message)),
        }
        self.history.append(event)
        if len(self.history) > 200:
            self.history = self.history[-200:]
        # 全量事件轨迹（append-only，支持重放审计；随 state 一起提交）
        try:
            _prepare_parent(EVENTS_PATH)
            _prepare_file(EVENTS_PATH)
            payload = dict(event)
            payload["issue"] = self.issue_number
            self._rotate_events()
            with EVENTS_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _rotate_events(self, max_bytes: int = 512 * 1024, keep_min: int = 100) -> None:
        """事件日志轮转：超体积上限按字节从头裁剪（保底 keep_min 行），防止无限增长入库。"""
        try:
            if not EVENTS_PATH.exists():
                return
            size = EVENTS_PATH.stat().st_size
            if size > EVENTS_HARD_MAX_BYTES:
                EVENTS_PATH.unlink(missing_ok=True)  # 异常/恶意超大日志直接丢弃，避免整读 OOM
                return
            if size <= max_bytes:
                return
            # errors="replace"：损坏/半截字节不得让每次 note 都抛 UnicodeDecodeError
            lines = EVENTS_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            total = sum(len(ln.encode("utf-8")) + 1 for ln in lines)
            # 轮转到 75% 低水位：只裁到刚好贴着上限，会让之后每条 note 都重写整份日志
            target = max(1, max_bytes * 3 // 4)
            drop = 0
            while total > target and len(lines) - drop > keep_min:
                total -= len(lines[drop].encode("utf-8")) + 1
                drop += 1
            tmp = EVENTS_PATH.with_name(EVENTS_PATH.name + ".tmp")
            _prepare_file(tmp)
            tmp.write_text("\n".join(lines[drop:]) + "\n", encoding="utf-8")
            os.replace(tmp, EVENTS_PATH)
        except OSError:
            pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_stats(raw: Any) -> dict[str, float]:
    """统计值只接受有限数字：手改/损坏的字符串会让周期报表格式化崩溃。"""
    out: dict[str, float] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if isinstance(v, float) and not math.isfinite(v):
            continue
        out[str(k)] = v
    return out


def _state_bool(value: Any, default: bool) -> bool:
    """状态中的布尔字段容错解析：兼容字符串 "false"/"true" 等旧值/手改值。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "yes", "on", "1"}:
            return True
        if norm in {"false", "no", "off", "0"}:
            return False
    return default


def _clean_attempts(raw: Any) -> dict[str, int]:
    """自愈轮数必须是正整数：字符串/布尔等脏值会让自愈计数加法崩溃。"""
    out: dict[str, int] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if isinstance(v, bool):
            continue
        try:
            n = int(v)
        except (TypeError, ValueError, OverflowError):
            continue
        if n > 0:
            out[str(k)] = n
    return out


def load_state() -> BotState:
    parent = STATE_PATH.parent
    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
        _prepare_parent(STATE_PATH)
        return BotState()
    if STATE_PATH.is_symlink() or (STATE_PATH.exists() and not STATE_PATH.is_file()):
        _prepare_file(STATE_PATH)
        return BotState()
    if not STATE_PATH.exists():
        return BotState()
    try:
        if STATE_PATH.stat().st_size > STATE_MAX_BYTES:
            STATE_PATH.unlink(missing_ok=True)  # 超大文件不入库、不整读，直接安全重建
            return BotState()
    except OSError:
        return BotState()
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError(f"state 顶层必须是对象，实际: {type(data).__name__}")
        phase = Phase(data.get("phase") or Phase.WAITING_ISSUE.value)
        # 语义校验：类型失配（如 artifacts 为数组）同样按损坏处理
        for key, typ in (("artifacts", dict), ("review_log", list), ("review_findings", list),
                         ("redteam_metrics", dict), ("consumed_comments", list),
                         ("comments_since", dict),
                         ("heal_attempts", dict), ("checkpoints", dict), ("history", list),
                         ("reverted_merges", list), ("stats", dict)):
            val = data.get(key)
            if val is not None and not isinstance(val, typ):
                raise TypeError(f"state 字段 {key} 类型错误: {type(val).__name__}")
        cost_usd = float(data.get("cost_usd") or 0.0)
        if not math.isfinite(cost_usd):
            raise ValueError(f"state 字段 cost_usd 必须为有限数: {cost_usd!r}")
        cost_usd = max(0.0, cost_usd)

        def _nonneg_int(value: Any) -> int:
            if isinstance(value, bool):
                return 0  # JSON 布尔不是计数：true 不能变成 1
            return max(0, int(value or 0))

        issue_num = _nonneg_int(data.get("issue_number"))
        return BotState(
            phase=phase,
            issue_number=issue_num or None,
            issue_title=str(data.get("issue_title", "") or ""),
            artifacts=dict(data.get("artifacts") or {}),
            review_round=_nonneg_int(data.get("review_round")),
            review_log=[r for r in (data.get("review_log") or []) if isinstance(r, dict)],
            stagnant_rounds=_nonneg_int(data.get("stagnant_rounds")),
            require_all_approvals=_state_bool(data.get("require_all_approvals"), True),
            review_findings=[f for f in (data.get("review_findings") or []) if isinstance(f, dict)],
            redteam_metrics=dict(data.get("redteam_metrics") or {}),
            implement_progress=str(data.get("implement_progress", "") or ""),
            fix_attempts=_nonneg_int(data.get("fix_attempts")),
            idle_runs=_nonneg_int(data.get("idle_runs")),
            error_streak=_nonneg_int(data.get("error_streak")),
            consumed_comments=[x for x in (data.get("consumed_comments") or []) if isinstance(x, str)],
            comments_since={
                str(k): v for k, v in dict(data.get("comments_since") or {}).items() if isinstance(v, str)
            },
            cost_tokens_in=_nonneg_int(data.get("cost_tokens_in")),
            cost_tokens_out=_nonneg_int(data.get("cost_tokens_out")),
            cost_usd=cost_usd,
            heal_attempts=_clean_attempts(data.get("heal_attempts")),
            reverted_merges=[x for x in (data.get("reverted_merges") or []) if isinstance(x, str)],
            stats=_clean_stats(data.get("stats")),
            last_digest_at=str(data.get("last_digest_at", "") or ""),
            checkpoints=dict(data.get("checkpoints") or {}),
            history=[h for h in (data.get("history") or []) if isinstance(h, dict)],
        )
    except (json.JSONDecodeError, OSError, ValueError, TypeError, KeyError, OverflowError):
        # 半截 JSON 或语义损坏（非法 phase/类型错）：移开留证并安全重建，避免死循环
        backup = STATE_PATH.with_name(f"state.json.corrupt-{int(time.time())}")
        try:
            STATE_PATH.replace(backup)
        except OSError:
            pass
        return BotState()


def _sanitize_value(value: Any) -> Any:
    """递归擦除落盘状态中的疑似密钥，并把非有限数收敛为 0.0。"""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, float) and not math.isfinite(value):
        return 0.0
    if isinstance(value, dict):
        return {
            (redact_secrets(k) if isinstance(k, str) else k): _sanitize_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value]
    return value


def save_state(state: BotState) -> None:
    _prepare_parent(STATE_PATH)
    _prepare_file(STATE_PATH)
    data = asdict(state)
    data["phase"] = state.phase.value
    data["saved_at"] = _now()
    data = _sanitize_value(data)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    _prepare_file(tmp)
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_PATH)  # 原子替换，硬杀不留半截 JSON


def prune_issue_progress(state: BotState, issue_number: Any) -> None:
    """终局 issue 清理：删掉断点与自愈计数（体积大，终局后不再有恢复语义）。

    comments_since 与 consumed_comments 不在此清理：issue 被 reopen 且去掉 done
    标签时，靠它们避免历史 /gitbot 指令重放；consumed_comments 的旧键由
    _advance_cursor 随游标推进增量裁剪，游标本身每 issue 仅几十字节。
    """
    if isinstance(issue_number, bool):
        return
    try:
        n = int(issue_number)
    except (TypeError, ValueError, OverflowError):
        return
    if n <= 0:
        return
    key = str(n)
    state.checkpoints.pop(key, None)
    state.heal_attempts.pop(key, None)


def reset_for_new_issue(state: BotState, issue_number: int, issue_title: str) -> None:
    state.phase = Phase.ANALYZE
    state.issue_number = issue_number
    state.issue_title = issue_title
    state.artifacts = {}
    state.review_round = 0
    state.review_log = []
    state.stagnant_rounds = 0
    state.require_all_approvals = True
    state.review_findings = []
    state.redteam_metrics = {}
    state.implement_progress = ""
    state.fix_attempts = 0
    state.idle_runs = 0
    state.error_streak = 0
    state.cost_tokens_in = 0
    state.cost_tokens_out = 0
    state.cost_usd = 0.0
    state.note(Phase.ANALYZE, f"开始处理 issue #{issue_number}: {issue_title}")
