"""GitBot 入口：python -m gitbot.orchestrator"""
from __future__ import annotations

import os
import time
import traceback

from .config import ensure_workspace, load_settings
from .github_ops import Github
from .llm import LLM
from .machine import Machine
from .state import Phase, load_state, save_state


def main() -> None:
    settings = load_settings()
    ensure_workspace()
    gh = Github()
    llm = LLM(settings)
    state = load_state()
    machine = Machine(settings, gh, llm)
    explicit_steps = (os.environ.get("GITBOT_STEPS") or "").strip()
    if explicit_steps:
        try:
            steps = int(explicit_steps)  # 手动精确推进：严格按指定步数
        except ValueError:
            raise SystemExit(f"GITBOT_STEPS 必须是整数，收到: {explicit_steps!r}") from None
        if steps < 0:
            raise SystemExit(f"GITBOT_STEPS 必须是非负整数，收到: {explicit_steps!r}")
    elif settings.get_bool("workflow.auto_chain", True):
        # 链式续跑：一次运行连续推进直到停顿（等人/空转）或达到 chain_max_steps 硬上限
        steps = settings.get_int("workflow.chain_max_steps", 30, minimum=0) or 30
    else:
        steps = settings.get_int("workflow.steps_per_run", 1, minimum=0)

    print(f"[gitbot] phase={state.phase.value} issue={state.issue_number} model={settings.model} steps={steps}")
    failed = False
    try:
        machine.run(state, steps=steps)
        state.error_streak = 0
    except Exception:  # noqa: BLE001 - 顶层崩溃上报必须全捕获
        err = traceback.format_exc()
        print(err)
        failed = True
        state.error_streak += 1
        if state.issue_number:
            try:
                gh.comment(state.issue_number, f"⚠️ GitBot 运行异常：\n```\n{err[-1500:]}\n```")
            except Exception:  # noqa: BLE001, S110 - 崩溃上报失败不掩盖原始异常
                pass
            threshold = settings.get_int("workflow.error_park_threshold", 3, minimum=1) or 3
            if state.error_streak >= threshold:
                # 确定性错误会在事件/cron 下反复命中同一阶段：连续失败达阈值即挂起交人工，阻止刷屏
                if state.phase is Phase.DONE:
                    state.error_streak = 0
                else:
                    tail = err.strip().splitlines()[-1][:200] if err.strip() else "unknown error"
                    try:
                        machine._park(
                            state,
                            {"number": state.issue_number},
                            f"连续 {state.error_streak} 次运行异常，最近错误：{tail}",
                        )
                    except Exception as exc:  # noqa: BLE001 - 挂起失败保留计数，下轮继续尝试
                        print(f"[gitbot] 连续异常挂起失败: {exc}")
                    else:
                        state.error_streak = 0
    finally:
        machine.finish(state)
        save_state(state)  # 先落盘：后续 git 全失败时，快照脚本仍能抢救最新状态
        pushed = False
        for attempt in range(3):
            try:
                gh.configure_git()
                # 崩溃时工作区可能停在功能分支且带脏文件（agent 半成品/状态文件都会阻塞普通
                # checkout）：强制切回基线，再从内存重写最新状态并只提交状态与文档
                gh.checkout_base(force=True)
                save_state(state)  # 强制切换会用基线版本覆盖 state.json，切回后须重写
                gh.commit_and_push(
                    "chore: gitbot state update [gitbot]",
                    paths=["gitbot/state", "gitbot/docs"],
                    role="orchestrator",
                )
                pushed = True
                break
            except Exception as exc:  # noqa: BLE001 - 状态推送失败重试后上报
                print(f"[gitbot] state commit 失败（第 {attempt + 1} 次）: {exc}")
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        if not pushed:
            # 状态丢失会导致指令重放/阶段回退，必须显式报错给 Actions
            print("::error::gitbot 状态推送失败（已重试 3 次），consumed/checkpoints/phase 可能回退")
            failed = True
        print(f"[gitbot] done phase={state.phase.value}")

    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
