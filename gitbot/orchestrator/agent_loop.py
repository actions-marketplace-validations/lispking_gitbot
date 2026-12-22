"""内置 agent 执行循环：让 dev/test bot 真正读写文件、跑命令。

外部 agent CLI（claude code 等）可通过 config `implementation.mode: cli` 接管。
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import WORKSPACE, Settings
from .llm import LLM, estimate_tokens

# codex/CLI 执行器的用量代理（无法读到精确 token，按时长+文本规模折算）
_EXT_USAGE = {"in": 0, "out": 0, "seconds": 0.0}


def drain_external_usage() -> dict[str, float]:
    usage = {"in": _EXT_USAGE["in"], "out": _EXT_USAGE["out"], "seconds": _EXT_USAGE["seconds"]}
    _EXT_USAGE.update({"in": 0, "out": 0, "seconds": 0.0})
    return usage


def _record_external(task: str, result: str, seconds: float) -> None:
    _EXT_USAGE["in"] += estimate_tokens(task)
    # 代理估算：结果文本 + 时长折算（agentic 会话每秒约 20 token 的产出当量）
    _EXT_USAGE["out"] += estimate_tokens(result) + int(seconds * 20)
    _EXT_USAGE["seconds"] += seconds

# 在调用方仓库根（GITHUB_WORKSPACE）内执行，避免 agent 越权；
# 依赖模式下 WORKSPACE 是业务仓库，模板代码在 GITBOT_CODE_ROOT
WORKSPACE = Path(WORKSPACE).resolve()

BLOCKED_PATTERNS = (
    "rm -rf /",
    "rm -fr /",
    "rm -r -f /",
    "rm --recursive --force /",
    "rm --no-preserve-root",
    "mkfs",
    ":(){",
    "dd if=",
    "shutdown",
    "reboot",
    "chmod -r 777 /",
)
# list_files 直接剪枝的目录：递归遍历 node_modules/.venv 等会拖慢 agent 每轮工具调用
LIST_SKIP_DIRS = frozenset({"__pycache__", ".git", "node_modules", ".venv", ".gitbot-deps"})
# 擦除面宁宽勿漏：凭证/口令/授权类环境变量一律不进 agent 进程
SENSITIVE_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "ASKPASS", "PASSPHRASE", "NETRC", "AUTH")
# GitHub Actions runner 控制文件/注入装载变量：名字不含 KEY/TOKEN 等关键词，但泄漏给 agent 后，
# 子进程可向 GITHUB_ENV/GITHUB_PATH 追加内容污染后续步骤环境，或借 shell/动态库预加载注入
RUNNER_CONTROL_ENV = frozenset({
    "GITHUB_ENV",
    "GITHUB_OUTPUT",
    "GITHUB_PATH",
    "GITHUB_STEP_SUMMARY",
    "GITHUB_STATE",
    "BASH_ENV",
    "ENV",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
    "NODE_OPTIONS",
    "PYTHONSTARTUP",
})


def _scrub_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """给执行 agent 的命令一个擦除密钥与 runner 控制变量的环境（工具进程拿不到凭据/注入面）。"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in RUNNER_CONTROL_ENV
        and not any(s in k.upper() for s in SENSITIVE_ENV)
    }
    if extra:
        env.update(extra)
    return env

AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出目录下的文件（相对仓库根目录）。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "目录路径，默认 '.'"}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件内容。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入文件（覆盖）。父目录会自动创建。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "在仓库根目录执行 shell 命令（如跑测试、安装依赖）。返回 stdout/stderr。",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "任务完成时调用，给出总结。之后不要再调用其他工具。",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
]


def _safe_path(rel: str) -> Path:
    p = (WORKSPACE / rel).resolve()
    if not p.is_relative_to(WORKSPACE):
        raise ValueError(f"路径越界: {rel}")
    # .git 内部（hooks/config 等）绝不给 agent 读写：否则可植入 hook 等编排器 push 时窃取 token
    # （大小写不敏感文件系统下 .GIT 也是 .git）
    if any(part.lower() == ".git" for part in p.relative_to(WORKSPACE).parts):
        raise ValueError(f"禁止访问 .git 内部: {rel}")
    return p


def _run_guarded(cmd: Any, *, timeout: int, input_text: str | None = None, **popen_kw: Any) -> Any:
    """独立进程组执行：超时杀整个组，防 `cmd &` 孙进程存活到后续 commit/push。"""
    if popen_kw.get("text"):
        # 命令输出可能含日志/二进制乱码：严格解码会抛 UnicodeDecodeError 打断整轮
        popen_kw.setdefault("encoding", "utf-8")
        popen_kw.setdefault("errors", "replace")
    proc = subprocess.Popen(
        cmd,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **popen_kw,
    )
    try:
        out, err = proc.communicate(timeout=timeout, input=input_text)
    except subprocess.TimeoutExpired:
        try:
            # 组长（shell）可能已退出：start_new_session 下 pgid==pid，组内仍有成员即可杀
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
        try:
            proc.communicate(timeout=5)  # 排空并关闭管道：否则 stdout/stderr fd 泄漏到 GC
        except subprocess.TimeoutExpired:
            # 逃逸进程组仍持有管道：再杀并关闭句柄，超时必须能返回而不是无限阻塞
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
            for stream_name in ("stdin", "stdout", "stderr"):
                stream = getattr(proc, stream_name, None)
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        except Exception:  # noqa: BLE001, S110
            pass
        raise
    from types import SimpleNamespace

    return SimpleNamespace(returncode=proc.returncode, stdout=out, stderr=err)


def _int_setting(settings: Settings, key: str, default: int) -> int:
    getter = getattr(settings, "get_int", None)
    if callable(getter):
        return getter(key, default)
    try:
        return int(settings.get(key, default))
    except (TypeError, ValueError, OverflowError):
        return default


class AgentRunner:
    def __init__(self, llm: LLM, settings: Settings):
        self.llm = llm
        self.settings = settings
        self.finished = False
        self.finish_summary = ""
        self.started = time.time()
        self.max_seconds = max(1, _int_setting(settings, "workflow.max_run_seconds", 5400))

    def _timeout_guard(self) -> None:
        if time.time() - self.started > self.max_seconds:
            raise TimeoutError("本次运行时间已用尽")

    # ---- tools ----

    def list_files(self, path: str = ".") -> str:
        self._timeout_guard()
        base = _safe_path(path)
        if not base.exists():
            return f"目录不存在: {path}"
        if base.is_file():
            return str(base.relative_to(WORKSPACE))
        entries: list[str] = []
        full = False
        # os.walk 在进入目录前剪枝：不再先递归整个 node_modules/.venv 再过滤
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in LIST_SKIP_DIRS)
            for name in sorted(files):
                rel = Path(root, name).relative_to(WORKSPACE)
                if any(part in LIST_SKIP_DIRS for part in rel.parts):
                    continue
                entries.append(str(rel))
                if len(entries) >= 500:
                    entries.append("... (截断)")
                    full = True
                    break
            if full:
                break
        return "\n".join(entries) or "(空目录)"

    def read_file(self, path: str) -> str:
        self._timeout_guard()
        p = _safe_path(path)
        if not p.is_file():
            return f"文件不存在: {path}"
        # 只读前 30000 字符：大文件不再整读进内存再切片
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(30000)

    def write_file(self, path: str, content: str) -> str:
        self._timeout_guard()
        p = _safe_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"已写入 {path}（{len(content)} 字符）"

    def run_command(self, cmd: str) -> str:
        self._timeout_guard()
        low = re.sub(r"\s+", " ", cmd.lower())
        for pat in BLOCKED_PATTERNS:
            if pat in low:
                return f"命令被拒绝（危险模式 {pat}）"
        cmd_timeout = max(1, _int_setting(self.settings, "implementation.turn_timeout", 120))
        remaining = self.max_seconds - (time.time() - self.started)
        if remaining <= 0:
            raise TimeoutError("本次运行时间已用尽")
        cmd_timeout = max(1, min(cmd_timeout, int(remaining)))
        try:
            proc = _run_guarded(
                cmd,
                timeout=cmd_timeout,
                shell=True,
                cwd=WORKSPACE,
                text=True,
                env=_scrub_env(),
            )
        except subprocess.TimeoutExpired:
            return f"命令超时（{cmd_timeout}s）"
        out = (proc.stdout or "")[-8000:]
        err = (proc.stderr or "")[-4000:]
        return f"exit={proc.returncode}\nstdout:\n{out}\nstderr:\n{err}"

    def finish(self, summary: str) -> str:
        self.finished = True
        self.finish_summary = summary
        return "OK"

    def executor(self) -> dict[str, Callable[..., str]]:
        return {
            "list_files": self.list_files,
            "read_file": self.read_file,
            "write_file": self.write_file,
            "run_command": self.run_command,
            "finish": self.finish,
        }


def run_builtin_agent(llm: LLM, settings: Settings, system_prompt: str, task: str) -> str:
    """跑一个完整的 agent 会话，返回 finish 的 summary（或超时说明）。"""
    runner = AgentRunner(llm, settings)
    max_turns = max(1, _int_setting(settings, "implementation.max_agent_turns", 150))
    try:
        result = llm.tool_loop(
            system_prompt,
            task,
            AGENT_TOOLS,
            runner.executor(),
            max_turns=max_turns,
        )
    except TimeoutError as exc:
        return f"（中断）{exc}；已完成进度请查看工作区改动。"
    return runner.finish_summary or result


# ---- Codex CLI（默认执行器：OpenAI 原生协议，任意兼容端点可直连）----

def _codex_home() -> Path:
    """隔离的 CODEX_HOME：不覆盖用户本机的 ~/.codex 配置。"""
    cur = WORKSPACE.resolve()
    for part in ("gitbot", ".run-cache", "codex-home"):
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"拒绝使用符号链接运行缓存: {cur}")
        if cur.exists() and not cur.is_dir():
            raise ValueError(f"运行缓存路径不是目录: {cur}")
        cur.mkdir(exist_ok=True)
    return cur


def _reset_path(path: Path) -> None:
    """写入/读取前清理运行缓存目标，避免 agent 留下的符号链接或目录导向任意路径。"""
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _read_bounded(path: Path, limit: int) -> str | None:
    """有界读取普通文件；拒绝符号链接/目录，防止读取工作区外的任意文件。"""
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return fh.read(limit)


def _toml_str(value: Any) -> str:
    """TOML 基本字符串字面量：转义反斜杠/引号/换行等控制字符，防配置注入/写坏。"""
    out: list[str] = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20:
            continue  # 其余控制字符直接丢弃
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def ensure_codex_config(settings: Settings) -> Path:
    """生成 Codex 用户级配置（model_providers 只能放用户级 config.toml）。

    base_url / api_key 直接复用 GITBOT_BASE_URL / GITBOT_API_KEY：
    api_key 通过 env_key 引用环境变量，不写入配置文件。
    """
    home = _codex_home()
    provider = "gitbot"
    sandbox = settings.get("implementation.codex_sandbox", "danger-full-access")
    wire_api = settings.get("implementation.codex_wire_api", "chat")
    cfg = home / "config.toml"
    _reset_path(cfg)
    cfg.write_text(
        "# 由 GitBot 自动生成，勿手改（每次运行覆盖）\n"
        f"model = {_toml_str(settings.model)}\n"
        f"model_provider = {_toml_str(provider)}\n"
        'approval_policy = "never"\n'
        f"sandbox_mode = {_toml_str(sandbox)}\n"
        "\n"
        f"[model_providers.{provider}]\n"
        'name = "GitBot gateway"\n'
        f"base_url = {_toml_str(settings.base_url)}\n"
        'env_key = "GITBOT_API_KEY"\n'
        f"wire_api = {_toml_str(wire_api)}\n"
        "\n"
        "# 密钥生命周期：codex 的 shell 工具拿不到任何凭据（API 层单独经 env_key 取 key）\n"
        "[shell_environment_policy]\n"
        'inherit = "core"\n'
        "ignore_default_excludes = false\n"
        "[shell_environment_policy.filters]\n"
        '"GITHUB_*" = "exclude"\n'
        '"GITBOT_*" = "exclude"\n'
        '"*KEY*" = "exclude"\n'
        '"*TOKEN*" = "exclude"\n'
        '"*SECRET*" = "exclude"\n'
        '"*ASKPASS*" = "exclude"\n'
        '"*PASSWORD*" = "exclude"\n'
        '"*CREDENTIAL*" = "exclude"\n'
        '"*PASSPHRASE*" = "exclude"\n'
        '"*NETRC*" = "exclude"\n'
        '"*AUTH*" = "exclude"\n',
        encoding="utf-8",
    )
    return cfg


def run_codex_agent(settings: Settings, task: str) -> str:
    """以 codex exec 无头执行一个开发/测试会话，返回最终总结。

    任务经 stdin 传入（避免参数转义问题），最终消息写入 -o 文件。
    codex 不存在时抛 FileNotFoundError，由调用方回退内置循环。
    """
    home = _codex_home()
    ensure_codex_config(settings)
    task_file = home / "task.md"
    out_file = home / "last-message.md"
    _reset_path(task_file)
    task_file.write_text(task, encoding="utf-8")
    _reset_path(out_file)

    timeout = max(1, _int_setting(settings, "implementation.codex_timeout_seconds", 3600))
    extra = settings.get("implementation.codex_extra_flags", "") or ""
    flags: list[str] = []
    if isinstance(extra, str) and extra.strip():
        try:
            flags = shlex.split(extra)
        except ValueError:
            flags = []
    cmd = ["codex", "exec", "--ephemeral", "-o", str(out_file)] + flags

    # 只给 codex 进程 API 凭据（env_key 引用），GITHUB_TOKEN 等不进它的环境
    env = _scrub_env({"GITBOT_API_KEY": os.environ.get("GITBOT_API_KEY", "")})
    env["CODEX_HOME"] = str(home)
    started = time.time()

    try:
        proc = _run_guarded(
            cmd,
            timeout=timeout,
            input_text=task,
            cwd=WORKSPACE,
            env=env,
            text=True,
        )
    except subprocess.TimeoutExpired:
        _record_external(task, "（超时中断）", time.time() - started)  # 超时成本也入账
        raise

    output = _read_bounded(out_file, 200_000)
    summary = output if output is not None else (proc.stdout or "").strip()
    _record_external(task, summary, time.time() - started)
    if proc.returncode != 0:
        err = (proc.stderr or "")[-3000:]
        return f"codex exec 退出码 {proc.returncode}\n{summary}\n--- stderr ---\n{err}"
    return summary or "（codex 无输出）"


def run_external_cli(settings: Settings, task_file: Path) -> str:
    """调用外部 agent CLI。命令模板中的 {task} 替换为任务文件路径。"""
    tmpl = settings.get("implementation.cli_command", "") or ""
    if not isinstance(tmpl, str) or not tmpl.strip():
        return "未配置 implementation.cli_command"
    cmd = tmpl.replace("{task}", shlex.quote(str(task_file)))
    env = _scrub_env({"GITBOT_API_KEY": os.environ.get("GITBOT_API_KEY", "")})
    started = time.time()
    task_text = (_read_bounded(task_file, 2000) or "")[:2000]
    timeout = max(1, _int_setting(settings, "implementation.cli_timeout_seconds", 3000) or 3000)
    try:
        proc = _run_guarded(cmd, timeout=timeout, shell=True, cwd=WORKSPACE, text=True, env=env)
    except subprocess.TimeoutExpired:
        _record_external(task_text, "（超时中断）", time.time() - started)
        return f"外部 CLI 执行超时（{timeout}s），任务未完成。"
    out = (proc.stdout or "")[-8000:]
    err = (proc.stderr or "")[-4000:]
    result = f"exit={proc.returncode}\n{out}\n{err}"
    _record_external(task_text, result, time.time() - started)
    return result
