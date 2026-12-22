"""GitBot 入口：python -m gitbot.orchestrator"""
from __future__ import annotations

import os
import time
import traceback

from .config import ensure_workspace, load_settings
from .github_ops import Github
from .llm import LLM
from .machine import Machine
from .state import load_state, save_state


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
    else:
        steps = settings.get_int("workflow.steps_per_run", 1, minimum=0)
        if bool(settings.get("workflow.auto_chain", True)):
            # 链式续跑：一次运行连续推进直到停顿（等人/空转）或达到上限
            steps = max(steps, settings.get_int("workflow.chain_max_steps", 30, minimum=0) or 30)

    print(f"[gitbot] phase={state.phase.value} issue={state.issue_number} model={settings.model} steps={steps}")
    failed = False
    try:
        machine.run(state, steps=steps)
    except Exception:  # noqa: BLE001 - 顶层崩溃上报必须全捕获
        err = traceback.format_exc()
        print(err)
        failed = True
        if state.issue_number:
            try:
                gh.comment(state.issue_number, f"⚠️ GitBot 运行异常：\n```\n{err[-1500:]}\n```")
            except Exception:  # noqa: BLE001, S110 - 崩溃上报失败不掩盖原始异常
                pass
    finally:
        machine.finish(state)
        save_state(state)
        pushed = False
        for attempt in range(3):
            try:
                gh.configure_git()
                gh.checkout_base()
                # 只提交状态与文档，防止 agent 半成品 WIP 混入基线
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
