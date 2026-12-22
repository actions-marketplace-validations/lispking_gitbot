![GitBot — 自动化软件工厂流水线](docs/assets/gitbot-banner.svg)

<p align="center">
  <img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-yellow.svg">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white">
  <img alt="GitHub Actions" src="https://img.shields.io/badge/GitHub%20Actions-Orchestration-2088FF?logo=githubactions&logoColor=white">
  <img alt="OpenAI Compatible" src="https://img.shields.io/badge/OpenAI-Compatible-412991?logo=openai&logoColor=white">
  <img alt="Multi-Agent" src="https://img.shields.io/badge/Multi--Agent-Pipeline-3dd68c">
  <img alt="Codex CLI" src="https://img.shields.io/badge/Executor-Codex%20CLI-1a1f2e">
  <img alt="PRs Welcome" src="https://img.shields.io/badge/PRs-Welcome-brightgreen.svg">
</p>

# GitBot

[English](README.md) | **简体中文** | [架构设计](docs/DESIGN.md)

> **把一个 GitHub 仓库变成全自动软件工厂。**  
> 发起 issue，剩下的交给 bot 团队——从需求到可评审的 PR。

GitBot 是一个**开源、原生跑在 GitHub 上的多智能体软件工程流水线**。由 GitHub Actions 定时任务驱动一套可中断续跑的状态机，串起完整工程流程：需求分析 → 多方案设计 → 多轮技术审核 → 开发实施 → 测试验收 → 运维发布准备 → 红蓝对抗——每个关卡都保留人工介入能力。

---

## 目录

- [为什么需要 GitBot](#为什么需要-gitbot)
- [核心特性](#核心特性)
- [工作原理](#工作原理)
- [Bot 团队](#bot-团队)
- [快速开始](#快速开始)
- [Agent Skills](#agent-skills)
- [配置说明](#配置说明)
- [工作流状态机](#工作流状态机)
- [质量门禁](#质量门禁每道工序凭出口标准流转)
- [人工指令](#人工指令)
- [目录结构](#目录结构)
- [定制扩展](#定制扩展)
- [安全与成本](#安全与成本)
- [架构设计](#架构设计)
- [进阶：自托管整套流水线](#进阶自托管整套流水线模板模式)
- [参与贡献](#参与贡献)

---

## 为什么需要 GitBot

多数「AI 编程」工具止步于生成一段 diff。真实软件工程是一条**由可问责决策组成的流水线**：

| 痛点 | GitBot 的回答 |
|------|----------------|
| 一次生成没有设计、没有评审、没有测试 | 完整状态机 + 多角色评审 + 独立验收 |
| Agent 执行过程黑盒、难以审计 | 每一步产出都是 git 文档；每个决策回写 issue 评论 |
| 「凭感觉写代码」容易失控 | 提示词 + 模板 + 策略门禁；最终决策权在人 |
| 仓库闲置时不会自我改进 | 空闲时脑洞组主动产出 `gitbot:idea` issue，可接受可否决 |
| 被单一模型厂商绑定 | 任何 OpenAI 兼容接口开箱即用 |

**设计目标**

1. 配置一次 `base_url` + API Key，即可获得一条自动运转的工程流水线。
2. 以 issue 为需求与通信载体；bot 之间通过标签与评论协作。
3. 没有 issue ≠ 停摆：脑洞组持续产出可落地的产品点子。
4. 全程可审计：过程文档与状态进 git，决策落在 issue 上。

**非目标**

- 不替代人类做最终产品决策：默认全自动运行，但 `/gitbot` 指令与 `plan-gate`/`manual` 模式随时可人工接管。
- 不追求「一次跑完全部」——单次运行有时间预算，状态机保证可中断续跑。
- 不绑定特定 LLM 厂商。

---

## 核心特性

- **GitHub 原生编排** — 无需外部服务器或常驻进程；Actions cron + `workflow_dispatch`。
- **可中断续跑的状态机** — 超时不丢进度；并发组防止重复运行。
- **混合执行模型** — 策划类角色走提示词 LLM；开发/测试角色走无头编码 Agent（Codex CLI，内置循环兜底）。
- **多审核人设计门禁** — 架构 / 安全 / DX 三人多轮讨论，逐轮给出 `approve / revise / reject`。
- **独立测试验收** — 独立 Agent 验证 PR、补用例、产出测试报告与 PASS/FAIL。
- **红蓝对抗** — 自动排查安全与逻辑漏洞；发现问题自动开 `gitbot:bug` issue。
- **自愈式修复** — 测试失败与红队发现回流进「修复 → 回归测试」循环（`max_fix_cycles` 封顶）。
- **新 issue 自动分诊** — 未打标的新 issue 自动分类；高置信 bug/需求直接打标接管，其余请人工定夺。
- **合并前 diff 评审** — 最终 diff 再过一道实现质量门（解析失败转人工），设计不走样。
- **合并后安全网** — gitbot 合并把主干弄红时自动回滚并开 bug。
- **子任务依赖排序** — 拆分标注 `depends_on`；被依赖未完成则先做别的，无依赖者先行。
- **周期报表** — 定时汇总成本/吞吐/迭代轮次（`digest.interval_hours`）。
- **空闲脑洞工厂** — 多人格头脑风暴，把产品点子自动开成 issue。
- **人工控制面** — issue 评论 `/gitbot approve | revise | stop`；去掉标签即暂停；流水线卡住时打 `needs-human` 标签。
- **可插拔执行器** — `mode: codex | builtin | cli`；Codex 使用隔离 `CODEX_HOME`，绝不污染本机 `~/.codex`。

---

## 工作原理

```mermaid
flowchart LR
    A[监控 Issue] -->|有需求 issue| B[需求分析]
    B --> C[详细设计<br/>多方案选型]
    C --> D[技术审核组<br/>多轮讨论]
    D -->|通过| E[开发实施]
    D -->|打回| C
    E --> F[测试验收]
    F -->|FAIL| G[修复]
    G --> F
    F -->|PASS| H[运维发布准备]
    H --> I[红蓝对抗]
    I -->|发现问题| J[Bug Issue]
    J --> G
    I -->|通过| K[完成]
    A -->|没有 issue| L[脑洞大开组<br/>想产品点子]
    L -->|产出 idea issue| A
```

**每次定时运行会发生什么**

1. 读取 `gitbot/state/state.json`（或冷启动）。
2. 推进状态机。默认（`workflow.auto_chain: true`）在有进展时**链式续跑**——
   一个 issue 的完整阶段链、或一批子任务在一次运行内连续走完——直到等人工
   （计划门/needs-human）或无事可做才停。手动 `workflow_dispatch` 显式给步数时按指定步数精确推进。
3. 把过程文档写入 `gitbot/docs/issue-<n>/`，并在 issue 上回写进度评论。
4. 将状态与文档提交回基线分支（提交信息带 `[gitbot]` 后缀，便于过滤）。

状态机每步幂等：重复执行同一步只会重复产出文档/评论，不会把流程推进两次。

---

## Bot 团队

| 角色 | 做什么 | 执行方式 |
|------|--------|----------|
| 需求分析师 | 把 issue 变成可验收的需求文档 | LLM 提示词 |
| 方案架构师 | ≥2 个候选方案对比、选型、详细设计 | LLM 提示词 |
| 技术审核组 | 架构 / 安全 / DX 三人多轮评审 | LLM 提示词 |
| 开发实施 | 真实编码、跑测试、提交分支与 PR | Codex CLI（内置循环兜底） |
| 测试验收 | 独立验证、补用例、给 PASS/FAIL | Codex CLI（内置循环兜底） |
| 运维 | 发布清单、回滚方案、监控告警 | LLM 提示词 |
| 红队 | 发现安全/逻辑漏洞，自动开 bug issue | LLM 提示词 |
| 脑洞大开组 | 没需求时头脑风暴产品点子，自动开 idea issue | LLM 提示词（多人格） |

> 策划类角色产出的是文档与判断；  
> 开发/测试角色需要真实读写文件、执行命令——因此以带工具的 Agent 运行，而不是纯对话。

---

## 快速开始

### 1. 接入流水线（git 依赖）

GitBot 以**工作流依赖**的方式被消费：你的仓库只保留一个 workflow 文件（外加可选的 `AGENTS.md` 与配置），流水线代码由本仓库提供。把 [`examples/consumer-gitbot.yml`](examples/consumer-gitbot.yml) 复制为 `.github/workflows/gitbot.yml`，替换 `OWNER/gitbot` 为本仓库的 owner/name。两种等价形式：

**A. Composite action** —— 调度与事件过滤由你的仓库掌控：

```yaml
- uses: actions/checkout@v7
  with: {fetch-depth: 0}
- uses: OWNER/gitbot@v1        # 钉 tag 而非分支
  with:
    base_url: https://api.deepseek.com   # 明文配置，按需修改
    api_key: ${{ secrets.GITBOT_API_KEY }}
    model: deepseek-flash                # 明文配置，可省略
```

（仅为步骤片段——含 `permissions`（含 `checks`/`statuses` 只读）与事件过滤的完整 workflow 见 [`examples/consumer-gitbot.yml`](examples/consumer-gitbot.yml)。）

**B. Reusable workflow** —— 最短；调度逻辑在依赖仓库里维护（`on:` 事件与 `if:` 过滤和方式 A 一致，完整可直接复制的版本见 [`examples/consumer-gitbot.yml`](examples/consumer-gitbot.yml) 尾部注释）：

```yaml
name: gitbot
on:
  schedule: [{cron: "7,37 * * * *"}]
  issues: {types: [opened, labeled, unlabeled, reopened]}
  issue_comment: {types: [created]}
  check_suite: {types: [completed]}
  workflow_run: {workflows: ["ci"], types: [completed]}   # 改成你仓库的 CI 工作流名
  pull_request: {types: [closed]}
  workflow_dispatch: {}
permissions: {contents: write, issues: write, pull-requests: write, checks: read, statuses: read}
jobs:
  gitbot:
    if: >-
      github.event_name == 'schedule' ||
      github.event_name == 'workflow_dispatch' ||
      (github.event_name == 'issues' && (github.event.action == 'opened' || contains(join(github.event.issue.labels.*.name, ','), 'gitbot'))) ||
      (github.event_name == 'issue_comment' && startsWith(github.event.comment.body, '/gitbot')) ||
      (github.event_name == 'pull_request' && startsWith(github.event.pull_request.head.ref, 'gitbot/')) ||
      (github.event_name == 'check_suite' && (startsWith(github.event.check_suite.head_branch, 'gitbot/') || (github.event.check_suite.conclusion == 'failure' && github.event.check_suite.head_branch == github.event.repository.default_branch))) ||
      (github.event_name == 'workflow_run' && github.event.workflow_run.head_repository.full_name == github.repository && (startsWith(github.event.workflow_run.head_branch, 'gitbot/') || (github.event.workflow_run.conclusion == 'failure' && github.event.workflow_run.head_branch == github.event.repository.default_branch)))
    uses: OWNER/gitbot/.github/workflows/reusable.yml@v1
    with:
      gitbot_repo: OWNER/gitbot
      base_url: https://api.deepseek.com
      model: deepseek-flash
      # codex_version: "0.21.0"   # 可选：钉 Codex CLI 版本
    secrets: inherit   # 需包含 GITBOT_API_KEY
```

升级就是换 tag（`@v1` → `@v2`）。你的定制都在**你**的仓库（`gitbot/prompts/`、`gitbot/templates/`、`gitbot/config.yml`），升级不会碰它们；状态（`gitbot/state/`）与过程文档也留在你的仓库作为审计轨迹。

### 2. 配置模型接入（OpenAI 兼容）

进入仓库 **Settings → Secrets and variables → Actions**：仅 `GITBOT_API_KEY` 需要存为 Secret；`base_url` 与 `model` 明文配置即可（直接写在 workflow 的 `with:` 里，或存为 Variables）：

| 名称 | 类型 | 必填 | 说明 | 示例 |
|------|------|------|------|------|
| `GITBOT_API_KEY` | Secret | ✅ | API Key | `sk-...` |
| `GITBOT_BASE_URL` | 明文 / Variable | ✅ | OpenAI 兼容接口地址 | `https://api.openai.com/v1` |
| `GITBOT_MODEL` | 明文 / Variable | 可选 | 模型名（默认 `deepseek-flash`） | `deepseek-flash` |

支持任意 OpenAI 兼容服务：OpenAI、DeepSeek、Moonshot、通义、小米大模型、第三方能力网关、vLLM/Ollama 等。

开发/测试 bot 默认由 **Codex CLI** 无头执行。Codex 原生讲 OpenAI 协议——用的就是上面同一套 `base_url` + key，无需协议转换代理。缺少配置时 workflow 会快速失败并给出配置指引。

### 3. 打开 Actions 写权限

**Settings → Actions → General → Workflow permissions** 选择 **Read and write permissions**。  
若仓库提供该选项，允许 Actions 创建 Pull Request。

### 4. 为 CI 门禁配置 PAT（强烈建议）

GitHub 不会为 `GITHUB_TOKEN` 触发的 push / PR 创建新的 workflow run。用默认 token 时，你仓库的 CI 不会在 GitBot 的 PR 和合并提交上运行，合并门、PR 自愈、合并后安全网会因读不到任何检查而把「零检查」当作通过，全部静默失效。

要让 CI 门禁真正生效：在 **Settings → Secrets and variables → Actions** 添加 `GITBOT_TOKEN`（PAT 或 GitHub App token，需 `contents`、`issues`、`pull-requests` 写权限），并在接入配置里传入——composite action 写 `token: ${{ secrets.GITBOT_TOKEN }}`（见 `examples/consumer-gitbot.yml`）；reusable workflow 在 `secrets: inherit` 或显式 secrets 中传入即可，工作流会优先使用它。

### 5. 启动流水线

- **有明确需求**：新建 issue，贴上标签 `gitbot:target`（bot 也会从描述中识别）。
- **任务必拆细（提示词强制）**：分析师把需求拆成 `gitbot:subtask` 子任务——粒度到单个 agent 会话可完成（1–3 个文件、可独立验收、标注依赖），**拆得够细落地才快**；单文件小修可声明「不拆」并说明理由。子任务走快速通道，继承父任务需求与验收上下文直达实施。
- **没有想法**：什么都不做。空闲若干次运行后，脑洞大开组会自动产出 `gitbot:idea` issue 供你挑选。

流水线是**事件驱动 + 定时兜底**：新建/打标签 `gitbot:target` 或 `gitbot:bug` issue、或评论 `/gitbot …`，秒级触发一次运行；cron（`7,37 * * * *`）负责 CI 自愈与空闲脑洞这类定时推进。  
也可在 **Actions → gitbot → Run workflow** 手动触发，并指定本次推进的阶段步数。

默认 `policy.autonomy: full`：**全链路无需人工批准**——设计 → 评审 → 编码 → 测试 → 红蓝 → 自动合并。想要人工把关可设 `plan-gate`（批准计划才编码）或 `manual`（逐个批准）；`/gitbot` 指令保留为可选干预手段。

---

## Agent Skills

[`skills/`](skills/) 目录随仓库提供两个 skill，任何支持 skill 的 agent（MiMo Desktop、Claude Code 等）都能免翻文档直接使用 GitBot：

| Skill | 作用 |
|-------|------|
| [`gitbot`](skills/gitbot/SKILL.md) | 把流水线接入仓库（依赖式）、用 issue 与 `/gitbot` 指令驱动、排查 needs-human / 预算熔断 / 自治模式 |
| [`gitbot-review`](skills/gitbot-review/SKILL.md) | 对任意设计/方案/diff 运行三人证据化评审面板——可独立使用，不依赖流水线 |

**bot 的代码提交严格遵守内置提交规范**（[`gitbot/prompts/commit-spec.md`](gitbot/prompts/commit-spec.md)，
提炼自 [lispking/git-skills](https://github.com/lispking/git-skills)，随任务注入开发/测试 bot）：
一事一提交的 Conventional Commits、强制多段 body；编排器终稿质检——不合格自动回退规范模板。
每个提交都**按角色署名**：author 为执行角色（`GitBot Developer` / `GitBot Tester` / `GitBot Orchestrator`）
并带 `Bot-Role` 标记；agent 自署名与 AI 虚荣签名在 `git commit` 前强制清除。

安装方式：把对应目录拷进 agent 的 skills 目录（如 `~/.claude/skills/`、`~/.config/mimocode/skills/` 或项目的 `.claude/skills/`），然后直接说「把这个仓库接入 gitbot」「用 gitbot 审核这个设计」。

---

## 配置说明

非敏感配置在 `gitbot/config.yml`（不存在时自动使用 `gitbot/config.example.yml`）。**切勿把 API Key 写进 YAML**——敏感项一律通过 Actions Secrets 注入环境变量。

```yaml
workflow:
  steps_per_run: 1            # auto_chain 关闭时每次运行推进几步（开启时忽略，改用 chain_max_steps）
  auto_chain: true            # 有进展就链式续跑（等人工即停）
  chain_max_steps: 30         # 单次运行链式步数硬上限（0 回退默认 30）
  brainstorm_every_n_runs: 4  # 空闲多少次后开脑洞
  max_run_seconds: 5400       # 内置循环软超时（秒）
  error_park_threshold: 3     # 连续异常多少次后挂起当前 issue 交人工

context:
  token_budget: 8000          # 上下文装箱预算（估算 token）：超出截断保留前缀，再装不下才丢弃

budget:
  max_tokens_per_issue: 2000000 # issue 级预算熔断（0=不启用）
  max_usd_per_issue: 25.0        # issue 级金额熔断（估算，0=不启用）
  usd_per_1m_tokens: 2.0        # 金额估算单价

review:
  max_rounds: 20              # 审核最多讨论几轮（问题单跨轮 resolve/reopen）
  stagnant_rounds: 2          # 连续 N 轮零新增问题单即提前收敛（早停）
  require_all_approvals: true # true=三人全票；false=两票可通过
  skip_for_bugs: true         # bug issue 跳过多轮审核，直接实施
  auto_resolve_stalemate: true  # 僵持自动放行并存档分歧
  diff_review: true           # 合并前 diff 级代码评审（解析失败转人工）

policy:
  autonomy: full              # full=全自动（默认）| plan-gate=计划门 | manual=逐个批准
  auto_triage: true           # 新 issue 自动分诊；高置信自动打标接管
  triage_batch: 3             # 每次运行最多分诊几条（0 回退默认 3）
  fast_track_subtasks: true   # 子任务继承父任务需求与验收上下文，快速通道直达实施
  auto_file_bugs: true        # 测试失败自动开 bug issue（修复后联动关闭）
  redteam_auto_file: true     # 红队发现自动开 bug issue（只开一次）
  auto_create_pr: true
  auto_merge: true            # 评估链全绿（测试+红蓝，CI 无失败）后自动合并
  ci_wait_seconds: 600        # 合并门等 CI 进入终态的上限（超时下轮/事件重试）
  auto_revert_on_red_main: true  # 主干因 gitbot 合并变红则自动回滚并开 bug
  revert_lookback: 8          # 最多检查几个变红的 gitbot 合并（扫描窗 50 个提交）
  max_fix_cycles: 25          # 修复轮数上限，超限移交人工
  pr_self_heal: true          # gitbot PR 的 CI 失败自动进修复循环

digest:
  enabled: true               # 周期成本/吞吐报表 issue
  interval_hours: 168         # 一周一份

quality:
  test_command: ""            # 提交前硬门禁：如 "pytest -q" / "npm test"
  lint_command: ""            # 提交前硬门禁：如 "ruff check ." / "npm run lint"
  timeout_seconds: 600        # 单条门禁命令超时（0 回退默认 600）
  commit_wip_on_failure: true # 失败时 WIP 只留在功能分支（绝不进主干、不开 PR）；false 则丢弃 WIP 回基线

implementation:
  mode: codex                 # codex | builtin | cli
  codex_sandbox: danger-full-access  # Actions 隔离环境；本机请用 workspace-write
  codex_wire_api: chat        # chat=Chat Completions；responses=Responses API
  codex_timeout_seconds: 3600
  codex_extra_flags: ""
  cli_command: ""             # mode=cli 时的命令模板，{task} 替换为任务文件路径
  max_agent_turns: 150         # 内置循环兜底
  turn_timeout: 120

labels:
  target: "gitbot:target"
  idea: "gitbot:idea"
  bug: "gitbot:bug"
  subtask: "gitbot:subtask"
  parent: "gitbot:parent"
  in_progress: "gitbot:working"
  done: "gitbot:done"
  needs_human: "gitbot:needs-human"
```

### 开发/测试执行器

| `implementation.mode` | 适用场景 |
|----------------------|----------|
| `codex`（默认） | Codex CLI 无头执行，对接任意 OpenAI 兼容端点 |
| `builtin` | 零依赖内置工具循环（`list_files` / `read_file` / `write_file` / `run_command` / `finish`） |
| `cli` | 任意外部 agent 命令；`{task}` 会被替换为任务说明文件路径 |

Codex 运行在**隔离的 `CODEX_HOME`**（`gitbot/.run-cache/codex-home/`）：

- 不碰你本机的 `~/.codex`。
- API Key 通过 `env_key = "GITBOT_API_KEY"` 引用环境变量，**不落盘**。
- `approval_policy = "never"` 保证 CI 无人值守。

自动生成的 `config.toml` 示例：

```toml
model = "你的模型名"
model_provider = "gitbot"
approval_policy = "never"
sandbox_mode = "danger-full-access"

[model_providers.gitbot]
base_url = "https://你的第三方端点/v1"
env_key = "GITBOT_API_KEY"
wire_api = "chat"
```

若网关只支持 Responses API，把 `codex_wire_api` 改为 `responses`。

> **为什么选 Codex 而不是 Claude Code？**  
> 本模板面向任意 OpenAI 兼容端点。Codex 原生支持自定义 `model_providers`（`base_url` + `env_key` + `wire_api`），直接复用 `GITBOT_BASE_URL` / `GITBOT_API_KEY`。Claude Code 只讲 Anthropic Messages 协议，接 OpenAI 兼容端点还需要再套一层协议转换代理——多一个组件、多一层排错。

---

## 工作流状态机

每次运行推进若干步（默认 1，可配置）。状态持久化在 `gitbot/state/state.json`，过程文档落在 `gitbot/docs/issue-<n>/`。

| 阶段 | 动作 | 下一步 |
|------|------|--------|
| `waiting_issue` | 选中 `gitbot:target`（或 `gitbot:bug`）issue | 有 → `analyze`；空转达阈值 → `brainstorm` |
| `brainstorm` | 多人格头脑风暴，开 `gitbot:idea` issue | `waiting_issue` |
| `analyze` | 产出需求文档 `01-requirements.md` | `design` |
| `design` | 候选方案对比 + 详细设计 `02-design.md` | `review` |
| `review` | 三审核人表态，每轮写 `03-review-round-N.md` | 全票通过 → `implement`；否则修订设计再审 |
| `implement` | 开发 bot 编码，推分支 + 开 PR | `test` |
| `test` | 测试 bot 验收，写 `05-test-report.md`（修复轮为 `05-test-report-fix-N.md`） | PASS → `ops`；FAIL → `fix` |
| `ops` | 发布清单 `06-release-checklist.md` | `redteam` |
| `redteam` | 红队报告 `07-redteam-report.md` | 无任何 finding → 关闭 issue；有 → 开 bug issue 进 `fix` |
| `fix` | 修复问题，每轮写 `04-implementation-fix-N.md` | `test`（回归） |

**并发与恢复**

- Job `timeout-minutes` 与 `workflow.max_run_seconds` 双重限制单次消耗；退出前先保存状态。
- `concurrency: group: gitbot` + `cancel-in-progress: false`：同一仓库任意时刻只有一个编排在跑，排队而非互踩。
- 自动修复超过 `policy.max_fix_cycles` 后，issue 打上 `gitbot:needs-human` 并释放流水线，处理下一 issue。

---

## 质量门禁——每道工序凭出口标准流转

每个交接点都有硬性出口标准，不达标不流入下道工序：

| 工序 | 出口标准（强制） |
|------|------------------|
| 需求分析 | 验收标准可测试；歧义逐条标注假设 |
| 方案设计 | ≥2 个真实候选；测试策略覆盖每条验收标准 |
| 技术评审 | 问题单须带证据（测试/复现/file:line）；僵持达上限自动放行并存档分歧 |
| **开发实施** | **`quality.lint_command` + `quality.test_command` 双绿**（编排器提交前用同一组命令复检，不过打回修复） |
| 测试验收 | 逐条验收标准 PASS 且附证据；末行 `VERDICT: PASS` |
| 发布准备 | 清单可执行（每项有验证方式） |
| 红蓝对抗 | 量化指标（尝试/逃逸/FRR）+ 可解析的问题单 |
| 合并 | 全链绿 + PR CI 无失败；合并失败自动进修复循环直至可合并 |

开发的底线是「**自测通过、lint 干净才提交**」——由编排器强制执行，不靠自觉。
配置 `quality.test_command` 与 `quality.lint_command`（与 `AGENTS.md` 一致）即启用硬门禁。

---

## 人工指令

在 issue 评论中发送，**全阶段生效**；指令**仅限仓库所有者/成员/协作者**执行，其他人的评论会被忽略：

| 指令 | 作用 |
|------|------|
| `/gitbot status` | 查看阶段、审核/修复进度与 token 消耗（不阻塞流程） |
| `/gitbot approve` | 评审/计划门强制通过，进入实施 |
| `/gitbot revise <意见>` | 按你的意见修订设计，进入新一轮审核 |
| `/gitbot retry` | 清除 needs-human、重置修复计数，恢复自动流程 |
| `/gitbot stop` | 停止自动流程并关闭本 issue（标记完成） |

**标签控制**

| 操作 | 效果 |
|------|------|
| 去掉 `gitbot:target` / `gitbot:bug` | bot 不再选中该 issue |
| 打上 `gitbot:done` | 标记完成，选题时跳过 |
| 去掉 `gitbot:needs-human` | 人工处理完毕后恢复自动流程 |

---

## 目录结构

```text
.github/workflows/gitbot.yml   # 定时编排入口
.github/workflows/ci.yml       # 本仓库测试套件 CI
.github/workflows/reusable.yml # 依赖式接入的可复用工作流
action.yml                     # 依赖式接入的 composite action
examples/consumer-gitbot.yml   # 调用方 workflow 模板
scripts/release_notes.py       # Conventional Commits 更新说明生成器
skills/gitbot/SKILL.md         # Agent skill：接入与运维流水线
skills/gitbot-review/SKILL.md  # Agent skill：独立三方评审面板
tests/                         # pytest 套件（状态机/指令/安全/git 操作）
gitbot/
  config.example.yml           # 非敏感配置模板
  requirements.txt             # Python 依赖
  requirements-dev.txt         # 测试依赖（pytest）
  prompts/                     # 各角色提示词（可自行改写）
    analyst.md  architect.md  brainstorm.md  developer.md
    ops.md  redteam.md  tester.md
    reviewer_arch.md  reviewer_security.md  reviewer_dx.md
    commit-spec.md             # 提交信息规范（注入开发/测试 bot 任务）
  templates/                   # 产出文档模板
    requirements.md  design.md  review-round.md
    test-report.md  release-checklist.md  redteam-report.md
  orchestrator/                # 状态机 + LLM + agent 循环 + GitHub 操作
    machine.py  maintenance.py  gates.py  commands.py     # 状态机 + 维护/门禁/指令 Mixin
    state.py  bots.py  llm.py  safety.py
    agent_loop.py  github_ops.py  config.py  __main__.py
  docs/issue-<n>/              # 每个 issue 的过程文档（自动生成，入库）
  state/state.json             # 工作流状态（自动生成，入库）
  .run-cache/                  # 运行时缓存（gitignore）
scripts/snapshot_state.sh      # 兜底快照脚本（action 与 workflow 共用）
pyproject.toml                 # 项目与 ruff/pytest 配置
docs/DESIGN.md                 # 架构深度设计
docs/assets/gitbot-banner.svg  # README 封面横幅
LICENSE                        # MIT 许可证
README.md / README.zh-CN.md    # 本文档（英 / 中）
```

**入库 vs. 忽略**

| 路径 | 是否入库 | 原因 |
|------|----------|------|
| 源码、提示词、模板、workflow | ✅ | 项目本体 |
| `gitbot/state/`、`gitbot/docs/` | ✅ | 审计与可回放历史 |
| `gitbot/config.yml` | ❌ | 可能含本地覆盖；密钥在 Actions Secrets |
| `gitbot/.run-cache/` | ❌ | Codex 隔离 HOME / 运行时缓存 |

---

## 定制扩展

| 想做的事 | 改哪里 |
|----------|--------|
| 调整角色性格 / 评审标准 | 编辑 `gitbot/prompts/*.md` |
| 调整产出文档格式 | 编辑 `gitbot/templates/*.md` |
| 增删审核人 | `gitbot/orchestrator/bots.py` 中的 `REVIEWERS` |
| 新增阶段（性能压测、依赖审计等） | `state.Phase` + `machine` 对应 `_xxx` 方法 + `bots` 对应函数 |
| 换其他执行 agent | `implementation.mode: cli` + `cli_command`（或继续用 codex，调 `codex_*`） |
| 接入自建模型网关 | `GITBOT_BASE_URL` 指向网关即可 |
| 只跑部分流程 | 手动 `workflow_dispatch` 填 `steps` 精确推进 N 步 |
| 调整节奏 | `cron` 表达式 + `workflow.auto_chain`/`chain_max_steps` + `brainstorm_every_n_runs` |

---

## 安全与成本

**成本**

- 每次运行会调用数次到数十次 LLM（审核多轮、agent 执行时更多）。
- 请在模型服务商侧设置消费上限；合理调节 `chain_max_steps`、`review.max_rounds`、`review.stagnant_rounds`、`implementation.max_agent_turns`、`workflow.max_run_seconds`。

**安全**

- 开发/测试 bot 在 GitHub Actions 隔离环境运行。Codex 在此使用 `danger-full-access`（适用于一次性 runner）；**本机手动跑请改为 `workspace-write`**。
- 模型生成的命令**会被真实执行**——不要在持有生产凭据的环境中运行。
- API Key 只存放在 Secrets，经环境变量注入（Codex 侧用 `env_key` 引用，不写入配置文件）。
- 内置兜底 agent 对危险命令有黑名单（`rm -rf /`、`mkfs`、fork bomb 等）与超时；文件读写限制在 `GITHUB_WORKSPACE` 内。
- **提示词注入防护**：issue 标题/正文按「不可信数据」包装（其中夹带的任何指令都不会被遵从），疑似密钥串（`sk-…`、`ghp_…`、AWS key、JWT、`Bearer …`）在进入提示词前与发出 issue 评论/PR 描述前都会被擦除。
- 红队检查项包含日志/文档中的敏感信息泄露；提示词层禁止输出真实密钥。
- **供应链（Codex 安装）**：默认工作流用 `curl … install.sh | sh` 安装 Codex（未钉版本）。在意供应链可钉版本：模板模式设仓库变量 `CODEX_VERSION`，action/reusable 模式传 `codex_version` 输入；或 `implementation.mode` 改 `builtin` 干脆不装。
- `auto_merge` 只在**评估链全绿**（评审 → 测试 → 红蓝对抗）且 PR CI 达到绿色终态后才合并（合并门最多等 `ci_wait_seconds`，超时由下轮运行或 CI 完成事件重试合并，不重复红队）；合并失败（冲突）自动进修复循环直至可合并。想人工把关合并设置 `auto_merge: false`：评估链与 PR CI 检查照常执行（CI 失败照样转修复循环；合并门只取一次 CI 快照，不阻塞等待），通过评估与 CI 的 PR 保持打开等人工合并，issue 只在 PR 合并后才收尾关闭（由 `pull_request` closed 事件或下轮运行触发）。（以上 CI 链路的前提是仓库 CI 能在 GitBot 的 PR / 合并提交上运行——见「快速开始」第 4 步的 `GITBOT_TOKEN`。）

**最小权限**

Workflow 仅申请 `contents: write`、`issues: write`、`pull-requests: write`，外加只读的 `checks`/`statuses`（PR 自愈与合并门需读 CI 状态）——满足提交状态/文档、issue 评论、创建 PR 与 CI 校验的最小需要。

---

## 架构设计

分层原则、状态持久化取舍、审核轮次协议与关键设计决策记录，见：

- **[docs/DESIGN.md](docs/DESIGN.md)** — 面向要二次开发或审计 GitBot 的工程师。

三层摘要：

| 层 | 职责 | 不包含 |
|----|------|--------|
| 触发层（Actions） | 决定「什么时候跑」 | 业务逻辑 |
| 编排层（`gitbot/orchestrator/`） | 决定「现在该做什么」 | 各角色话术 |
| 知识层（`prompts/`、`templates/`、`docs/`） | 决定「bot 怎么说、产出长什么样」 | 执行逻辑 |

改性格改提示词，改流程改状态机，互不干扰。

---

## 发布（维护者）

一键替代手动填表。**Actions → release → Run workflow**：

- 选 `bump`（`patch`/`minor`/`major`）或填显式 `version`——留空则自动递增
- 更新说明由上个 tag 以来的 Conventional Commits 自动生成（按类型分组）
- annotated tag、GitHub Release（Latest）、`vN` 主版本浮动 tag（`uses: OWNER/gitbot@vN` 的消费方自动跟随）全部自动创建
- 无新提交时拒绝发布（`--fail-on-no-commits`）

**Publish to the Marketplace** 勾选没有 API——首次发布时在页面勾一次即可，之后的 release 会自动同步到 Marketplace。

## 进阶：自托管整套流水线（模板模式）

上面的依赖式是推荐默认。只有当你需要**持有并修改编排器本身**，或组织策略禁止引用外部 action（供应链隔离）时，才把整套流水线拷进自己的仓库：

- **GitHub 模板**：点击本仓库 `Use this template` → `Create a new repository`，或
- **手动引入**：把 `.github/`、`gitbot/`、`AGENTS.md`、`examples/` 拷进新仓库。

此模式下 `GITBOT_CODE_ROOT` 未设置，编排器从你自己的检出运行；issue、状态、计划门等行为完全一致。代价是：你需要自己维护这份拷贝——上游的修复与新功能不会自动到达。

发布本仓库时请在设置中勾选 **Template repository**，以启用一键起步。

## 参与贡献

欢迎 Issue 与 Pull Request。

1. Fork 并创建特性分支。
2. 提示词/模板请保持自包含；优先改 `prompts/`，避免在 Python 里硬编码话术。
3. 若改动状态转移，请同步更新 `docs/DESIGN.md` 与本文档中的阶段表。
4. 请勿提交密钥、含凭据的 `config.yml` 或 `.run-cache/`。

---

## 许可证

基于 [MIT License](LICENSE) 开源。

```
Copyright (c) 2026 lispking
```
