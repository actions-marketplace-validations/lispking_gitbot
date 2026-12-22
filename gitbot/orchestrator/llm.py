"""OpenAI 兼容接口客户端：chat 补全 + 工具调用 + token 用量采集 + 上下文装箱。"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from openai import OpenAI

from .config import PROMPTS_DIR, TEMPLATES_DIR, Settings

# 工具历史压缩：只保留最近 N 条工具结果原文；更早的结果截短，防长会话撑爆上下文窗口
TOOL_HISTORY_KEEP = 12
TOOL_HISTORY_OLD_CAP = 400


def estimate_tokens(text: str) -> int:
    """token 估算：CJK/全角约 1 字符 1 token，其余（英文/符号/空白）约 4 字符 1 token。"""
    cjk = sum(1 for ch in text if ord(ch) >= 0x2E80)
    other = len(text) - cjk
    return max(1, cjk + (other + 3) // 4)


def _response_message(resp: Any) -> Any:
    """校验 chat/completions 响应形状，避免代理空响应触发 IndexError/AttributeError。"""
    choices = getattr(resp, "choices", None)
    if not isinstance(choices, (list, tuple)) or not choices:
        raise RuntimeError("LLM 响应缺少 choices")
    msg = getattr(choices[0], "message", None)
    if msg is None:
        raise RuntimeError("LLM 响应缺少 message")
    return msg


def _token_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, n)


def _compress_tool_history(messages: list[dict[str, Any]]) -> None:
    """就地压缩较早的 tool 结果（保留最近 TOOL_HISTORY_KEEP 条原文）。"""
    tool_idxs = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    for i in tool_idxs[:-TOOL_HISTORY_KEEP] if len(tool_idxs) > TOOL_HISTORY_KEEP else []:
        content = messages[i].get("content") or ""
        if not isinstance(content, str) or content.startswith("…（已压缩"):
            continue
        if len(content) > TOOL_HISTORY_OLD_CAP:
            messages[i]["content"] = (
                f"…（已压缩，原 {len(content)} 字符）\n{content[:TOOL_HISTORY_OLD_CAP]}"
            )


BOX_CLIP_NOTE = "\n…（已截断）"
BOX_MIN_CLIP_TOKENS = 32


def _clip_to_tokens(text: str, budget_tokens: int) -> str:
    """截取能装进预算的最长前缀并标注截断；预算连最小片段都装不下返回空串。"""
    avail = budget_tokens - estimate_tokens(BOX_CLIP_NOTE)
    if avail < BOX_MIN_CLIP_TOKENS:
        return ""
    if estimate_tokens(text) <= budget_tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= avail:
            lo = mid
        else:
            hi = mid - 1
    if lo <= 0:
        return ""
    return text[:lo].rstrip() + BOX_CLIP_NOTE


def box(items: list[tuple[str, int]], budget_tokens: int) -> str:
    """按优先级把多段文本装进 token 预算（PR-Agent 式装箱，替代硬截断）。

    items: (文本, 优先级) —— 优先级高者先装；整段装不下的截断保留前缀，
    剩余预算连最小片段都装不下才丢弃，末尾标注截断/丢弃段数。
    """
    ranked = sorted(enumerate(items), key=lambda x: (-x[1][1], x[0]))
    used = 0
    kept: list[tuple[int, str]] = []
    dropped = 0
    clipped = 0
    for idx, (text, _pri) in ranked:
        cost = estimate_tokens(text)
        if used + cost <= budget_tokens:
            kept.append((idx, text))
            used += cost
            continue
        piece = _clip_to_tokens(text, budget_tokens - used)
        if piece:
            kept.append((idx, piece))
            used += estimate_tokens(piece)
            clipped += 1
        else:
            dropped += 1
    kept.sort(key=lambda x: x[0])
    out = "\n\n".join(t for _, t in kept)
    notes: list[str] = []
    if clipped:
        notes.append(f"…（另有 {clipped} 段上下文超出预算 {budget_tokens} tokens 已截断）")
    if dropped:
        notes.append(f"…（另有 {dropped} 段上下文因预算 {budget_tokens} tokens 被丢弃）")
    if notes:
        out += "\n\n" + "\n".join(notes)
    return out


class LLM:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = OpenAI(base_url=settings.base_url, api_key=settings.api_key)
        self.model = settings.model
        self._usage = {"in": 0, "out": 0}
        self._duration = 0.0
        self._lock = threading.Lock()  # 评审人并行调用共享用量计数

    def load_prompt(self, name: str) -> str:
        if PROMPTS_DIR.is_symlink() or not PROMPTS_DIR.is_dir():
            raise FileNotFoundError(f"提示词目录不安全: {PROMPTS_DIR}")
        path = PROMPTS_DIR / f"{name}.md"
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"提示词不存在: {path}")
        base = PROMPTS_DIR.resolve()
        if not path.resolve().is_relative_to(base):
            raise FileNotFoundError(f"提示词路径越界: {path}")
        return path.read_text(encoding="utf-8")

    def drain_usage(self) -> dict[str, float]:
        """取走并清零本次累计用量（machine 按阶段入账 state）。"""
        with self._lock:
            usage = {"in": self._usage["in"], "out": self._usage["out"], "seconds": self._duration}
            self._usage = {"in": 0, "out": 0}
            self._duration = 0.0
        return usage

    def _record(self, resp: Any, started: float) -> None:
        u = getattr(resp, "usage", None)
        in_tokens = _token_count(getattr(u, "prompt_tokens", 0)) if u is not None else 0
        out_tokens = _token_count(getattr(u, "completion_tokens", 0)) if u is not None else 0
        with self._lock:
            self._duration += time.time() - started
            self._usage["in"] += in_tokens
            self._usage["out"] += out_tokens

    def chat(
        self,
        system: str,
        user: str,
        *,
        history: list[dict[str, str]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.4,
    ) -> str:
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user})

        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        started = time.time()
        resp = self.client.chat.completions.create(**kwargs)
        self._record(resp, started)
        msg = _response_message(resp)
        content = getattr(msg, "content", None)
        return content.strip() if isinstance(content, str) else ""

    def chat_json(self, system: str, user: str, **kw: Any) -> Any:
        text = self.chat(system, user, json_mode=True, **kw)
        # 容忍代码栅栏、前后杂文，以及正文里先出现的非 JSON 花括号（如 "{见附录}"）
        if "{" not in text:
            raise ValueError(f"模型未返回 JSON 对象: {text[:200]}")
        decoder = json.JSONDecoder()
        for m in re.finditer(r"\{", text):
            try:
                data, _ = decoder.raw_decode(text[m.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data
        raise ValueError(f"模型返回的 JSON 无法解析: {text[:200]}")

    def tool_loop(
        self,
        system: str,
        user: str,
        tools: list[dict[str, Any]],
        executor: dict[str, Any],
        *,
        max_turns: int = 40,
        temperature: float = 0.2,
    ) -> str:
        """多轮工具调用循环。executor: tool_name -> callable(**kwargs) -> str。"""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

        for _ in range(max_turns):
            started = time.time()
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=tools,
                temperature=temperature,
            )
            self._record(resp, started)
            msg = _response_message(resp)
            raw_content = getattr(msg, "content", None)
            content = raw_content.strip() if isinstance(raw_content, str) else ""
            raw_calls = getattr(msg, "tool_calls", None)
            tool_calls = raw_calls if isinstance(raw_calls, (list, tuple)) else []
            normalized: list[tuple[str, str, Any, str]] = []
            assistant_calls: list[dict[str, Any]] = []
            used_ids: set[str] = set()
            for idx, tc in enumerate(tool_calls):
                call_id = getattr(tc, "id", None)
                if not isinstance(call_id, str) or not call_id.strip() or call_id in used_ids:
                    call_id = f"call_missing_{idx}"
                    while call_id in used_ids:
                        call_id += "_"
                used_ids.add(call_id)
                fn_obj = getattr(tc, "function", None)
                name = getattr(fn_obj, "name", None)
                raw_args = getattr(fn_obj, "arguments", None)
                error = ""
                if not isinstance(name, str) or not name.strip():
                    name = "invalid_tool_call"
                    raw_args = "{}"
                    error = "错误: 工具调用格式非法"
                if isinstance(raw_args, dict):
                    arg_text = json.dumps(raw_args, ensure_ascii=False)
                elif isinstance(raw_args, str):
                    arg_text = raw_args
                elif raw_args is None:
                    arg_text = "{}"
                else:
                    arg_text = "{}"
                normalized.append((call_id, name, raw_args, error))
                assistant_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": arg_text},
                    }
                )
            assistant: dict[str, Any] = {"role": "assistant", "content": content}
            if assistant_calls:
                assistant["tool_calls"] = assistant_calls
            messages.append(assistant)

            if not normalized:
                return content.strip()

            for call_id, name, raw_args, error in normalized:
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    try:
                        args = json.loads(raw_args or "{}")
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                        error = error or "错误: 工具参数不是合法 JSON"
                    else:
                        if not isinstance(args, dict):
                            error = error or "错误: 工具参数必须是 JSON 对象"
                fn = executor.get(name)
                if error:
                    result = error
                elif fn is None:
                    result = f"错误: 未知工具 {name}"
                else:
                    try:
                        result = str(fn(**args))
                    except TimeoutError:
                        raise  # 会话超时守卫必须打断循环，不能当工具错误回喂
                    except Exception as exc:  # noqa: BLE001 - agent 需要看到错误继续
                        result = f"工具执行失败: {exc}"
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": result[:20000],
                    }
                )
            _compress_tool_history(messages)

        return "达到最大轮数，任务未显式结束。"


def read_template(name: str) -> str:
    if TEMPLATES_DIR.is_symlink() or not TEMPLATES_DIR.is_dir():
        return ""
    path = TEMPLATES_DIR / f"{name}.md"
    if path.is_symlink() or not path.is_file():
        return ""
    if not path.resolve().is_relative_to(TEMPLATES_DIR.resolve()):
        return ""
    return path.read_text(encoding="utf-8")
