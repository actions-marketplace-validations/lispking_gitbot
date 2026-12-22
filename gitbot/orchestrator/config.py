"""加载 GitBot 配置：config.yml + 环境变量（敏感项）。

两种部署形态共用本模块：
- 模板模式：代码与工作区同仓（CODE_ROOT == WORKSPACE）
- 依赖模式（composite action / reusable workflow）：代码在依赖包里
  （GITBOT_CODE_ROOT），状态/文档/配置落在调用方仓库（GITHUB_WORKSPACE）
"""
from __future__ import annotations

import math
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# 配置默认值唯一来源：与 config.example.yml 保持一致（测试校验两者不漂移）。
# 调用点不要再写一份字面量默认值；Settings.get 找不到键时回退到这里。
DEFAULTS: dict[str, Any] = {
    "workflow": {
        "steps_per_run": 1,
        "auto_chain": True,
        "chain_max_steps": 30,
        "brainstorm_every_n_runs": 4,
        "max_run_seconds": 5400,
        "error_park_threshold": 3,
    },
    "context": {"token_budget": 8000},
    "budget": {
        "max_tokens_per_issue": 2000000,
        "max_usd_per_issue": 25.0,
        "usd_per_1m_tokens": 2.0,
    },
    "digest": {"enabled": True, "interval_hours": 168},
    "review": {
        "max_rounds": 20,
        "stagnant_rounds": 2,
        "require_all_approvals": True,
        "skip_for_bugs": True,
        "auto_resolve_stalemate": True,
        "diff_review": True,
    },
    "policy": {
        "autonomy": "full",
        "auto_triage": True,
        "triage_batch": 3,
        "fast_track_subtasks": True,
        "auto_file_bugs": True,
        "redteam_auto_file": True,
        "redteam_file_cap": 10,
        "auto_create_pr": True,
        "auto_merge": True,
        "ci_wait_seconds": 600,
        "auto_revert_on_red_main": True,
        "revert_lookback": 8,
        "max_fix_cycles": 25,
        "pr_self_heal": True,
    },
    "implementation": {
        "mode": "codex",
        "codex_sandbox": "danger-full-access",
        "codex_wire_api": "chat",
        "codex_timeout_seconds": 3600,
        "codex_extra_flags": "",
        "cli_command": "",
        "cli_timeout_seconds": 3000,
        "max_agent_turns": 150,
        "turn_timeout": 120,
    },
    "quality": {
        "test_command": "",
        "lint_command": "",
        "timeout_seconds": 600,
        "commit_wip_on_failure": True,
    },
    "labels": {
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
    },
}

_MISSING = object()

# 模板代码所在位置：action 依赖模式下由 GITBOT_CODE_ROOT 指向 action 包目录
CODE_ROOT = Path(os.environ.get("GITBOT_CODE_ROOT") or Path(__file__).resolve().parents[2])
# 调用方仓库（业务代码、状态与文档的归属）：默认与代码同仓
WORKSPACE = Path(os.environ.get("GITHUB_WORKSPACE") or CODE_ROOT).resolve()


def _layered(name: str) -> Path:
    """调用方可覆盖提示词/模板/示例配置：工作区存在则优先，否则用模板自带。"""
    override = WORKSPACE / "gitbot" / name
    return override if override.exists() else CODE_ROOT / "gitbot" / name


CONFIG_PATH = WORKSPACE / "gitbot" / "config.yml"
EXAMPLE_PATH = _layered("config.example.yml")
PROMPTS_DIR = _layered("prompts")
TEMPLATES_DIR = _layered("templates")
STATE_DIR = WORKSPACE / "gitbot" / "state"
DOCS_DIR = WORKSPACE / "gitbot" / "docs"
AGENTS_MD = WORKSPACE / "AGENTS.md"


@dataclass
class Settings:
    base_url: str
    api_key: str
    model: str
    raw: dict[str, Any] = field(default_factory=dict)

    def get(self, dotted: str, default: Any = None) -> Any:
        node = _dig(self.raw, dotted)
        if node is _MISSING or node is None:
            node = _dig(DEFAULTS, dotted)  # 缺键/显式 null：回退集中默认值，避免调用点各写一份
        if node is _MISSING:
            return default
        return node

    def get_int(self, dotted: str, default: int = 0, *, minimum: int | None = None) -> int:
        """读取整数配置：脏值告警并回退默认值，避免运行中途 ValueError 崩掉。"""
        raw = self.get(dotted, default)
        try:
            if isinstance(raw, bool):
                raise TypeError("bool 不是数值")
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            print(
                f"[gitbot] 配置项 {dotted} 必须是整数，收到 {raw!r}，回退默认值 {default}",
                file=sys.stderr,
            )
            value = int(default)
        if minimum is not None:
            value = max(minimum, value)
        return value

    def get_bool(self, dotted: str, default: bool = False) -> bool:
        """读取布尔配置：兼容 YAML 中带引号的 "false"/"true"，脏值告警并回退默认值。"""
        raw = self.get(dotted, default)
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, int) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in {"true", "yes", "on", "1"}:
                return True
            if norm in {"false", "no", "off", "0"}:
                return False
        print(
            f"[gitbot] 配置项 {dotted} 必须是布尔值，收到 {raw!r}，回退默认值 {default}",
            file=sys.stderr,
        )
        return bool(default)

    def get_float(
        self, dotted: str, default: float = 0.0, *, minimum: float | None = None
    ) -> float:
        raw = self.get(dotted, default)
        try:
            if isinstance(raw, bool):
                raise TypeError("bool 不是数值")
            value = float(raw)
            if not math.isfinite(value):
                raise ValueError("非有限数")
        except (TypeError, ValueError, OverflowError):
            print(
                f"[gitbot] 配置项 {dotted} 必须是数字，收到 {raw!r}，回退默认值 {default}",
                file=sys.stderr,
            )
            value = float(default)
        if minimum is not None:
            value = max(minimum, value)
        return value


def _dig(node: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _flatten_keys(node: Any, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            dot = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict) and v:
                keys |= _flatten_keys(v, dot)
            else:
                keys.add(dot)
    return keys


# 非配置文件默认值、但 load_settings 认可的可选顶层键（config.yml 里写 model 不告警）
_EXTRA_KNOWN_KEYS = {"model"}


def _warn_unknown_keys(raw: dict[str, Any]) -> None:
    """配置写错 key（拼写错误）不再静默失效：对未识别的项打到 stderr。"""
    known = _flatten_keys(DEFAULTS) | _EXTRA_KNOWN_KEYS
    for key in sorted(_flatten_keys(raw) - known):
        print(f"[gitbot] 未识别的配置项（已忽略）：{key}", file=sys.stderr)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise SystemExit(f"读取配置 {path} 失败: {exc}") from None
    if not isinstance(data, dict):
        raise SystemExit(f"配置 {path} 顶层必须是映射")
    return data


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """用户配置覆盖默认值：缺键继承默认（避免部分 config.yml 静默丢默认值）。

    嵌套映射逐层复制：调用方后续修改返回值（如测试或运行时覆写 settings.raw）
    不得写回共享的 DEFAULTS。
    """
    out = {k: (_deep_merge(v, {}) if isinstance(v, dict) else v) for k, v in base.items()}
    for key, val in (overlay or {}).items():
        if val is None:
            continue  # 显式空值视为缺省，继承示例默认（避免 steps_per_run: 空导致启动崩溃）
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def load_settings() -> Settings:
    # 默认值唯一来源是 DEFAULTS；config.example.yml 只是文档（测试校验两者一致）
    raw = _deep_merge(DEFAULTS, _load_yaml(CONFIG_PATH))
    _warn_unknown_keys(raw)

    base_url = os.environ.get("GITBOT_BASE_URL", "").strip().rstrip("/")
    api_key = os.environ.get("GITBOT_API_KEY", "").strip()
    model = os.environ.get("GITBOT_MODEL", "").strip()

    if not base_url:
        raise SystemExit(
            "缺少 GITBOT_BASE_URL。请在 workflow 中以明文传入，或到仓库 Settings → Secrets and variables → Actions "
            "添加变量 GITBOT_BASE_URL（OpenAI 兼容接口地址，如 https://api.openai.com/v1）。"
        )
    if not api_key:
        raise SystemExit(
            "缺少 GITBOT_API_KEY。请到仓库 Settings → Secrets and variables → Actions "
            "添加 GITBOT_API_KEY。"
        )
    if not model:
        raw_model = raw.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            model = raw_model.strip()
        else:
            if raw_model not in (None, ""):
                print("⚠️ config 的 model 必须是字符串，已回退默认模型 deepseek-flash", file=sys.stderr)
            model = "deepseek-flash"
        os.environ.setdefault("GITBOT_MODEL", model)

    return Settings(base_url=base_url, api_key=api_key, model=model, raw=raw)


def _reset_non_dir(path: Path) -> None:
    """启动时清理被 agent 替换成符号链接/文件/FIFO 的 state、docs 路径，恢复为真实目录。"""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            pass


def ensure_workspace() -> None:
    for path in (STATE_DIR, DOCS_DIR):
        parent = path.parent
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            _reset_non_dir(parent)
            parent.mkdir(parents=True, exist_ok=True)
        _reset_non_dir(path)
        path.mkdir(parents=True, exist_ok=True)
