"""GitBot 入口：python -m gitbot.orchestrator"""
from __future__ import annotations

import os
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
    steps = int(os.environ.get("GITBOT_STEPS") or settings.get("workflow.steps_per_run", 1))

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
        try:
            gh.configure_git()
            gh.checkout_base()
            # 只提交状态与文档，防止 agent 半成品 WIP 混入基线
            gh.commit_and_push(
                "chore: gitbot state update [gitbot]",
                paths=["gitbot/state", "gitbot/docs"],
                role="orchestrator",
            )
        except Exception as exc:  # noqa: BLE001 - 状态推送失败仅上报
            print(f"[gitbot] state commit 失败: {exc}")
        print(f"[gitbot] done phase={state.phase.value}")

    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
