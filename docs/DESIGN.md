# GitBot 架构设计

> 目标读者：想理解、二次开发或审计 GitBot 的工程师。
> 使用者文档见 [README.md](../README.md)。

## 1. 设计目标

**目标**

1. 用户新建 git 仓库后，只需配置 OpenAI 兼容的 `base_url` + `key`，即可获得一条自动运转的软件工程流水线。
2. 以 issue 为需求载体，自动串起：需求分析 → 方案设计 → 技术审核 → 实施 → 测试 → 发布准备 → 红蓝对抗。
3. 没有 issue 时不停摆：脑洞组主动产出市场上缺失但有价值的产品点子。
4. 全程可审计：每一步的产出都是 git 里的文档，每个决策都回写 issue 评论。

**非目标**

- 不替代人类做最终产品决策（发布、合并 PR 可配置为人工把关）。
- 不追求一次运行跑完全部流程——单次运行有超时预算，状态机保证可中断续跑。
- 不绑定特定 LLM 厂商，任何 OpenAI 兼容接口均可。

## 2. 总体架构

```mermaid
flowchart TB
    subgraph 触发层
        CRON[GitHub Actions<br/>schedule + workflow_dispatch]
    end

    subgraph 编排层["gitbot/orchestrator/"]
        MAIN[__main__.py<br/>运行入口]
        SM[machine.py<br/>状态机]
        MX[machine mixins<br/>maintenance / gates / commands]
        BOTS[bots.py<br/>八类角色 bot]
        AG[agent_loop.py<br/>开发/测试 agent]
        LLM[llm.py<br/>OpenAI 兼容客户端]
        GH[github_ops.py<br/>Issue/PR/git 操作]
        ST[state.py<br/>状态持久化]
    end

    subgraph 知识层
        PROMPTS["prompts/*.md<br/>角色提示词"]
        TPL["templates/*.md<br/>文档模板"]
        DOCS["docs/issue-n/*.md<br/>过程文档"]
        STATEJSON["state/state.json"]
    end

    subgraph 外部
        API[OpenAI 兼容 API]
        GITHUB[GitHub Issues / PRs]
    end

    CRON --> MAIN --> SM
    SM --> MX
    SM --> BOTS
    BOTS --> LLM --> API
    BOTS --> AG
    AG --> LLM
    SM --> GH --> GITHUB
    SM --> ST --> STATEJSON
    BOTS --> PROMPTS
    BOTS --> TPL
    BOTS --> DOCS
```

三条分层原则：

| 层 | 职责 | 不做什么 |
|----|------|----------|
| 触发层 | 决定「什么时候跑」 | 不含业务逻辑 |
| 编排层 | 决定「现在该做什么、下一步是什么」 | 不含各角色的具体话术 |
| 知识层 | 决定「bot 怎么说、产出长什么样」 | 不含执行逻辑 |

改性格改提示词，改流程改状态机，互不干扰。

## 3. 状态机

### 3.1 状态与转移

```mermaid
stateDiagram-v2
    [*] --> waiting_issue
    waiting_issue --> analyze: 选中 issue
    waiting_issue --> brainstorm: 空转 N 次
    brainstorm --> waiting_issue: 开出 idea issue
    analyze --> design
    design --> review
    review --> implement: 通过 / 僵持放行（或 /gitbot approve）
    review --> review: 未通过 → 原地修订设计，进入下一轮（≤ max_rounds；僵持时等人工）
    implement --> test
    test --> ops: PASS
    test --> fix: FAIL
    ops --> redteam
    redteam --> [*]: 通过，关 issue
    redteam --> fix: 发现问题
    fix --> test: 回归
```

> 注：`redteam → [*]` 之间还有合并门（diff 级评审 → 等 CI 终态 → 合并 PR）；评审发现问题/CI 红/合并冲突均回 `fix`，CI 未终态则留待下轮或事件重试。`auto_merge: false` 时评估链与 PR CI 检查照常执行（CI 失败照样回 `fix`，CI 未终态留待下轮/事件重试，只取单次快照不阻塞），通过后 PR 留给人工合并，合并后才收尾关闭 issue。  
> 快速路径：子任务（`gitbot:subtask` 且 `fast_track_subtasks`）从 `implement` 直接开始（跳过需求/设计/评审/发布准备）；bug（`skip_for_bugs`）跳过 `review`。

### 3.2 状态持久化

`gitbot/state/state.json` 记录：

- `phase`：当前阶段
- `issue_number` / `issue_title`：在处理的 issue
- `artifacts`：阶段间共享的工作记忆（需求摘要、设计选型结论等）
- `review_round` / `review_log`：审核轮次与最近若干轮发言（最多 12 条；完整发言见 `docs/issue-n/03-review-round-*.md`）
- `comments_since`：各 issue 的评论增量游标（只拉新评论，省 API 配额）；`consumed_comments` 去重键随游标推进增量裁剪
- `checkpoints` / `heal_attempts`：挂起断点与 PR 自愈计数——issue 收尾、人工停止、关闭，或断点所属 issue 不再 open 时清理（断点含 artifacts 深拷贝，不清理会让状态无界增长）
- `implement_progress`：开发 agent 的最近一次总结
- `idle_runs`：空转计数（触发脑洞）
- `history`：最近 200 条阶段事件（审计日志）

**为什么落 git 而不是 Actions cache**：cache 会被驱逐、不可审计；状态进 git 后可回放整个流程演进，且天然与仓库同生命周期。代价是每次运行多几个 `chore: gitbot state update` 提交——用 `[gitbot]` 后缀便于过滤。

### 3.3 中断与并发

- 单次运行受 job `timeout-minutes` 限制；`workflow.max_run_seconds` 限制的是其中内置 agent 单次会话（codex 模式由 `codex_timeout_seconds` 限制）。超时后状态已保存，下次续跑。
- `concurrency: group: gitbot` + `cancel-in-progress: false` 保证同一仓库任意时刻只有一个编排在跑，排队而非互踩。
- 状态机每步幂等：重复执行同一步只会重复产出文档/评论，不会把流程推进两次（推进发生在步骤收尾）。
- **人工接管（park，安全兜底）**：自动修复超过 `max_fix_cycles`、红队报告解析失败、预算超限时，给 issue 打 `gitbot:needs-human` 标签并释放流水线，移除该标签即恢复。审核僵持默认**自动放行并存档分歧**（`auto_resolve_stalemate=false` 才 park）；等 approve/僵持期间**不再消耗 LLM**。
- **修复轮次上限**：`fix_attempts` 按 issue 生命周期累计（覆盖 test↔fix 与 redteam 回流两种循环），超限 park，杜绝无限烧钱。

## 4. 角色 Bot 设计

### 4.1 混合执行模型

| 类型 | 角色 | 为什么 |
|------|------|--------|
| 提示词型 | 分析师、架构师、审核组、运维、红队、脑洞组 | 产出是文档与判断，无需写代码 |
| Agent 型 | 开发、测试 | 需要真实读写文件、跑测试、改代码 |

提示词型走 `llm.chat()` 单轮或数轮对话。Agent 型默认走 **Codex CLI** 无头执行（`codex exec`）：

- **选 Codex 而非 Claude Code**：本模板面向任意 OpenAI 兼容端点（第三方能力网关、小米大模型等）。Codex 原生支持自定义 provider（`model_providers` + `base_url` + `env_key` + `wire_api`），直接复用 `GITBOT_BASE_URL` / `GITBOT_API_KEY`；Claude Code 只讲 Anthropic Messages 协议，接 OpenAI 兼容端点需要再套一层协议转换代理，多一个组件、多一层排错。
- **凭据与配置隔离**：编排器生成独立的 `CODEX_HOME`（`gitbot/.run-cache/codex-home/`），config.toml 里 `env_key = "GITBOT_API_KEY"` 只引用环境变量，key 不落盘，也不覆盖用户本机的 `~/.codex`。
- **无头执行契约**：任务经 stdin 传入，最终总结经 `--output-last-message` 落文件；`approval_policy = "never"` 保证 CI 无人值守。
- **兜底**：codex 未安装（或 `mode: builtin`）时回退内置 `llm.tool_loop()` 多轮工具调用（`list_files / read_file / write_file / run_command / finish`），能力较弱但零依赖。
- **可插拔**：`implementation.mode: cli` 可换成任意外部 CLI，编排层契约不变：输入是任务说明文本，输出是工作区改动 + 一段总结文本。

### 4.2 技术审核组的多轮讨论

三位审核人（架构 / 安全 / DX）各自独立发言，**能看到前几轮所有人的意见**：

- 每轮每人给出 `verdict: approve / revise / reject` + 具体意见
- 汇总规则：有 reject → 修订（reject 必须附证据级 finding，无证据的 reject 降级为普通意见，不阻塞早停）；全 approve → 通过；其余 → 修订（`require_all_approvals: false` 时两票可通过）
- 达到 `review.max_rounds` 仍未通过 → 默认自动放行、分歧存档（`auto_resolve_stalemate=false` 时交人工）
- 架构师根据意见修订设计，进入下一轮

这模拟了真实技术评审的「多视角 + 杠精收敛」，比单角色自审更能拦住结构性问题。

### 4.3 脑洞组的多人格收敛

四个视角（技术极客 / 产品经理 / 独立开发者 / 行业老兵）顺序发言，后发言者能看到前面讨论，最后由主持人收敛成 1–3 个可开工的点子，自动落成带 `gitbot:idea` + `gitbot:triaged` 标签的 issue。点子需人工加 `gitbot:target` 才会进入流水线；删标签或关 issue 即否决。

## 5. 与 GitHub 的协作方式

### 5.1 Issue 作为需求与通信总线

- **需求载体**：`gitbot:target` 标签的 open issue 是工作来源。
- **进度广播**：每阶段结束回写 issue 评论（需求/设计/审核/测试/红蓝报告摘要 + 文档路径）。
- **人工指令**：`/gitbot status|retry|stop` 全阶段解析执行；`/gitbot approve|revise` 限评审/计划门阶段；指令仅限 `OWNER/MEMBER/COLLABORATOR` 执行（`machine._is_authorized`）。
- **问题回流**：测试 FAIL、红队发现 → 自动开 `gitbot:bug` issue（各来源**只开一次**），与源 issue 联动；源 issue 全流程通过时自动关闭这些关联 issue。`_pick_issue` 跳过 `done` 与 `needs-human` 标签。
- **bug 快速路径**：带 `gitbot:bug` 标签的 issue 跳过多轮技术审核（`review.skip_for_bugs`），直接设计→实施，避免修复一个小缺陷走完整评审。

### 5.2 分支与文档的分离

| 产物 | 落点 | 原因 |
|------|------|------|
| 过程文档（需求/设计/审核/测试/发布/红队） | `gitbot/docs/`，提交到基线分支 | 审计需要长期可见，与代码解耦 |
| 产品代码与测试 | `gitbot/issue-<n>` 功能分支 + PR | 走正常代码评审/合并流程 |
| 状态 | `gitbot/state/state.json`，基线分支 | 与文档同级 |

`machine._sync_base()` 保证：**切功能分支之前**，先把文档提交到基线；功能分支只含代码改动。开发/测试 bot 被明确禁止写 `gitbot/` 目录。

### 5.3 权限边界

workflow 申明 `contents: write` + `issues: write` + `pull-requests: write`，外加只读 `checks`/`statuses`（PR 自愈与合并门读 CI 状态）——显式 permissions 块中未列的 scope 均为 none。API Key 只存在于 Actions Secrets，通过环境变量注入，不落盘到仓库。

## 6. 安全与风控

1. **命令执行**：Codex 侧靠沙箱与 `approval_policy = "never"` 受控（Actions 隔离环境用 `danger-full-access`，本机手动跑建议 `workspace-write`）；内置兜底 agent 的 `run_command` 有危险模式黑名单（`rm -rf /`、`mkfs`、fork bomb 等）与 `turn_timeout` 超时；文件读写经 `is_relative_to` 限制在工作区内。执行环境本身是 Actions 隔离沙箱。
2. **路径越界**：`_safe_path()` 用 `is_relative_to` 限制所有文件读写在 `GITHUB_WORKSPACE` 内（防 `../` 与同前缀绕过）。
3. **密钥泄露**：红队 bot 的检查项包含敏感信息在日志/错误中暴露；提示词层禁止 bot 在文档中输出真实密钥；Codex 配置用 `env_key` 引用环境变量，key 不落盘。
4. **成本失控**：`max_run_seconds`、`max_agent_turns`、`codex_timeout_seconds`、`timeout-minutes` 多层限制单次消耗；`chain_max_steps` 限制链式续跑步数；审核僵持/通过等人工期间零 LLM 消耗，评审早停（`stagnant_rounds`）砍掉尾部重复讨论；`max_fix_cycles` 杜绝修复循环。
5. **误伤生产**：`auto_merge` 只在评估链全绿（测试 + 红蓝对抗，且 PR CI 无失败）后执行合并；合并失败（冲突）自动转修复循环直至可合并（fix 上限后 park）；`auto_merge: false` 可退回人工合并：评估链与 PR CI 检查照常执行（CI 失败照样转修复循环），PR 评估与 CI 通过后保持打开等待人工合并，合并后才收尾关闭 issue。bot 写的代码永不绕过评估直接进主干。
6. **WIP 隔离**：崩溃兜底提交只暂存 `gitbot/state` 与 `gitbot/docs`，agent 半成品不会混入基线分支。
7. **裁决从严**：测试结论解析末行 `VERDICT`（缺行按 FAIL）；红队 findings 解析失败**不放行**，转人工，避免「解析坏了 → 误判通过 → 关 issue」。
8. **出口标准硬门禁**：开发/修复提交前编排器复检 `quality.lint_command` + `quality.test_command`（与 AGENTS.md 一致），失败仅把 WIP 留在功能分支并转修复循环——「自测通过、符合规范」由机器强制，不靠 agent 自觉。

## 7. 扩展点

| 想做的事 | 改哪里 |
|----------|--------|
| 调整角色性格/评审标准 | `gitbot/prompts/*.md` |
| 调整产出文档格式 | `gitbot/templates/*.md` |
| 增加/删除审核人 | `bots.REVIEWERS` |
| 增加新阶段（如安全扫描、性能压测） | `state.Phase` + `machine` 对应 `_xxx` 方法 + `bots` 对应函数 |
| 换其他执行 agent | `implementation.mode: cli` + `cli_command`（或继续用 codex，调 `codex_*` 配置） |
| 接入自建模型网关 | `GITBOT_BASE_URL` 指向网关即可 |
| 只跑部分流程 | `steps_per_run: 1` + 手动 `workflow_dispatch` 精确推进 |

## 8. 关键设计决策记录

| 决策 | 选择 | 备选 | 理由 |
|------|------|------|------|
| 触发方式 | GitHub Actions cron | 本地 daemon / webhook | 零运维、天然与仓库同生命周期；webhook 可后加为加速器 |
| 状态存储 | git 内 `state.json` | Actions cache / 外部 DB | 可审计、可回放、零依赖 |
| Bot 智能 | 混合：提示词 + agent 执行 | 纯 API / 纯 agent CLI | 策划类成本低，执行类可落地；且可插拔外部 CLI |
| 开发/测试执行器 | Codex CLI（OpenAI 原生协议），内置循环兜底 | Claude Code（需协议转换代理） | 第三方/小米 OpenAI 兼容端点直连，key 复用；兜底保证任何环境可跑 |
| Codex 配置 | 独立 CODEX_HOME 运行时生成 | 复用 ~/.codex | 不污染用户本机配置；key 经 env_key 引用不落盘 |
| 流程粒度 | 每次运行推进一步 | 一次跑完 | 单次超时预算友好，失败面小，可观察 |
| 审核机制 | 三人多轮 + 人工指令 | 单人自审 | 多视角拦结构性问题；人工指令保最终控制权 |
| 无需求行为 | 脑洞组开 idea issue | 空转等待 | 保持仓库「一直在产出」，且用户可否决 |
| 卡死处理 | park 到 `needs-human` 并释放流水线 | 状态机原地阻塞 | 单 issue 卡住不拖死整个流水线；移除标签即恢复 |

## 9. 业界对齐的关键机制

对标业界（Copilot/Codex/Jules、OpenHands/SWE-agent/PR-Agent、MetaGPT/AgentCoder、MAST/Terminal-Bench）后落地的机制：

| 机制 | 借鉴自 | 实现位置 |
|------|--------|----------|
| 分级自治（`full / plan-gate / manual`） | Factory autonomy、Jules 计划门（可选） | `machine._gate_allows_autobuild`，**默认 full 全自动**；plan-gate 保留为可选人工闸门 |
| 评审证据化 + 问题单跨轮 resolve/reopen | AgentCoder 独立验证、PR-Agent persistent findings | `bots.parse_review_response` / `_register_findings`，`state.review_findings` |
| 成本三元组 + issue 级预算熔断 | Terminal-Bench（解决率/成本/token）、Langfuse | `machine._account`，`state.cost_*`，`budget.*` |
| 上下文装箱（优先级装包） | PR-Agent PR Compression、aider repo-map | `llm.box` / `estimate_tokens`，`context.token_budget` |
| 事件驱动 + 定时兜底 | 业界全量事件触发（issue/PR webhook） | workflow `issues` / `issue_comment` 触发 + cron 兜底 |
| PR 阻塞自愈 | GitHub Agent Merge | `machine._pr_self_heal` + `github_ops.get_ci_failures` |
| 密钥生命周期（工具进程零凭据） | Codex Cloud secret 抹除 + 默认断网 | `agent_loop._scrub_env`、codex `shell_environment_policy`、git askpass |
| append-only 事件轨迹 | OpenHands 事件流 | `state.note` → `state/events.jsonl` |
| 任务精细拆分 + 子任务快速通道 | Factory Workstreams、OpenHands TaskTracker；「拆到单会话可落地」保障实施速度 | 分析师按粒度标准拆分（提示词强制；单文件小修可声明不拆）；`fast_track_subtasks` 让子任务继承父任务需求与验收上下文，跳过需求/设计/评审/发布准备直抵实施 |
| 红队量化（逃逸率/FRR） | CyberSecEval | `bots.redteam_bot` metrics JSON → `state.redteam_metrics` |
| 项目约定文件 `AGENTS.md` | Codex / Jules 惯例 | 根目录 `AGENTS.md`，分析/开发/测试 bot 共同引用 |
| 供应链防护（Codex 钉版本） | GPT-Pilot 投毒事件教训 | workflow `vars.CODEX_VERSION` → npm 钉版本 |
| 开发提交硬门禁（lint+test 复检） | 「自测+规范才提交」的工程底线；独立验证优于自觉 | `machine._run_quality_gates`，失败留 WIP 于功能分支并转修复，不进测试/合并 |
| 提交信息规范（bot 注入执行） | lispking/git-skills 的 Conventional Commits 专家级规范 | `gitbot/prompts/commit-spec.md` 注入开发/测试任务，`bots.finalize_commit_message` 质检+回退，`clean_commit_message` 清伪造署名并附 `Bot-Role`，`git commit --author` 角色署名 |

**刻意不学的**：多轮辩论（MAD 消融实验显示不稳定优于采样集成，[arXiv:2311.17371](https://arxiv.org/abs/2311.17371)）——本项目多角色的价值在可问责决策记录与跨视角否决，而非辩论轮数；MAST 的失败模式研究（[arXiv:2503.13657](https://arxiv.org/abs/2503.13657)）同样指向「验证缺失」是主要失败源，故优先投资证据化验证而非更多评审角色。
