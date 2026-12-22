![GitBot — automated software factory pipeline](docs/assets/gitbot-banner.svg)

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

**English** | [简体中文](README.zh-CN.md) | [Architecture Design](docs/DESIGN.md)

> **Turn a GitHub repository into a full software factory.**  
> Open an issue — a team of specialized bots takes it from requirements to a reviewed PR.

GitBot is an **open-source, GitHub-native multi-agent software engineering pipeline**. A GitHub Actions cron job drives a resumable state machine that runs a complete engineering workflow: requirements analysis → multi-option design → multi-round technical review → implementation → testing → release preparation → red-team security review — with human oversight at every gate.

---

## Table of Contents

- [Why GitBot](#why-gitbot)
- [Features](#features)
- [How It Works](#how-it-works)
- [The Bot Team](#the-bot-team)
- [Quick Start](#quick-start)
- [Agent Skills](#agent-skills)
- [Configuration](#configuration)
- [Workflow State Machine](#workflow-state-machine)
- [Quality Gates](#quality-gates--every-stage-earns-its-exit)
- [Human-in-the-Loop Commands](#human-in-the-loop-commands)
- [Directory Structure](#directory-structure)
- [Customization](#customization)
- [Security & Cost Considerations](#security--cost-considerations)
- [Architecture](#architecture)
- [Advanced: self-host the pipeline](#advanced-self-host-the-pipeline-template-mode)
- [Contributing](#contributing)

---

## Why GitBot

Most “AI coding” tools stop at generating a diff. Real software engineering is a **pipeline of accountable decisions**:

| Problem | GitBot’s answer |
|---------|-----------------|
| Single-shot generation has no design, no review, no tests | Full state machine with multi-role review and independent QA |
| Agent runs are opaque and hard to audit | Every artifact is a git document; every decision is an issue comment |
| “Vibe coding” drifts without constraints | Prompt + template + policy gates; humans keep the final say |
| Idle repos never improve themselves | Idle brainstorming produces `gitbot:idea` issues you can accept or reject |
| Vendor lock-in on model APIs | Any OpenAI-compatible endpoint works out of the box |

**Design goals**

1. Configure `base_url` + API key once, get a self-running engineering pipeline.
2. Issues are the unit of work; bots communicate through issue labels and comments.
3. No issue ≠ no progress: the brainstorm team keeps producing product ideas.
4. Fully auditable: process docs and state live in git, decisions land on issues.

**Non-goals**

- Not a replacement for human product judgment: fully autonomous by default, but `/gitbot` commands and the `plan-gate`/`manual` modes let humans take over any time.
- Not “one shot, ship everything” — each run has a time budget; the state machine is interruptible and resumable.
- Not bound to a single LLM vendor.

---

## Features

- **GitHub-native orchestration** — no external server, no daemon; Actions cron + `workflow_dispatch`.
- **Resumable state machine** — progress survives timeouts; concurrency group prevents overlapping runs.
- **Hybrid bot execution** — planning roles use prompt-driven LLM calls; implement/test roles run headless coding agents (Codex CLI, with built-in fallback).
- **Multi-reviewer design gate** — architecture, security, and DX reviewers debate across rounds with `approve / revise / reject` verdicts.
- **Independent testing** — a separate test agent verifies the PR, writes a test report, and returns PASS/FAIL.
- **Red-team security pass** — automated vulnerability and logic-flaw hunting; findings auto-file `gitbot:bug` issues.
- **Self-healing bugs** — test failures and red-team hits re-enter the fix → test loop (bounded by `max_fix_cycles`).
- **Auto-triage on open** — new unlabeled issues get classified; high-confidence bugs/features are labeled and taken over, the rest ask a human.
- **Diff-level merge gate** — the final diff is re-reviewed before merge (fail-closed), so approved designs cannot drift in implementation.
- **Post-merge safety net** — a gitbot merge that turns main red is reverted automatically and re-filed as a bug.
- **Dependency-aware subtasks** — splits declare `depends_on`; blocked subtasks wait for their prerequisites, independent ones run first.
- **Periodic digest** — a scheduled issue reports cost, throughput and iteration counts (`digest.interval_hours`).
- **Idea factory when idle** — multi-persona brainstorm team files product ideas as issues.
- **Human control plane** — `/gitbot approve | revise | stop` in issue comments; remove labels to pause; `needs-human` label when the pipeline stalls.
- **Pluggable executors** — `mode: codex | builtin | cli` with isolated `CODEX_HOME` so your local Codex config is never touched.

---

## How It Works

```mermaid
flowchart LR
    A[Monitor Issues] -->|has target issue| B[Requirements]
    B --> C[Design<br/>multi-option]
    C --> D[Technical Review<br/>multi-round]
    D -->|approve| E[Implement]
    D -->|revise| C
    E --> F[Test]
    F -->|FAIL| G[Fix]
    G --> F
    F -->|PASS| H[Release Ops]
    H --> I[Red Team]
    I -->|finding| J[Bug Issue]
    J --> G
    I -->|pass| K[Done]
    A -->|no issue| L[Brainstorm<br/>product ideas]
    L -->|idea issue| A
```

**What happens on each scheduled run**

1. Load `gitbot/state/state.json` (or start fresh).
2. Advance the state machine. By default (`workflow.auto_chain: true`) the run keeps stepping
   while it makes progress — a whole issue chain, or a batch of subtasks, finishes in one run —
   and stops as soon as the machine is waiting for a human or has nothing to do. Explicit
   `steps` input on manual dispatch advances exactly that many phases.
3. Write process docs under `gitbot/docs/issue-<n>/` and post progress comments on the issue.
4. Commit state + docs back to the base branch (`[gitbot]` suffix for easy filtering).

Every phase is idempotent: re-running the same step may re-emit documents or comments, but it does not advance the machine twice.

---

## The Bot Team

| Role | Responsibility | Execution |
|------|----------------|-----------|
| Requirements Analyst | Turn issues into testable acceptance criteria | LLM prompt |
| Solution Architect | ≥2 candidate designs, trade-offs, selected plan | LLM prompt |
| Technical Reviewers | Architecture / Security / DX multi-round review | LLM prompts |
| Developer | Real coding, tests, branch + PR | Codex CLI (built-in loop fallback) |
| Tester | Independent verification, extra cases, PASS/FAIL | Codex CLI (built-in loop fallback) |
| Ops | Release checklist, rollback plan, monitoring notes | LLM prompt |
| Red Team | Hunt security/logic flaws; file bug issues | LLM prompt |
| Brainstorm Team | Multi-persona product ideation when idle | LLM prompts |

> Planning roles produce documents and judgments.  
> Implement/test roles actually read, write, and execute code — that is why they run as agents with tools, not pure chat.

---

## Quick Start

### 1. Add the pipeline (git dependency)

GitBot is consumed as a **workflow dependency**: your repo keeps one workflow file (plus optional `AGENTS.md` and config) and the pipeline code ships from this repository. Copy [`examples/consumer-gitbot.yml`](examples/consumer-gitbot.yml) to `.github/workflows/gitbot.yml` and replace `OWNER/gitbot` with this repository's owner/name. Two equivalent forms:

**A. Composite action** — your repo owns the schedule and event filters:

```yaml
- uses: actions/checkout@v7
  with: {fetch-depth: 0}
- uses: OWNER/gitbot@v1        # pin a tag, not a branch
  with:
    base_url: https://api.deepseek.com   # plaintext config, edit as needed
    api_key: ${{ secrets.GITBOT_API_KEY }}
    model: deepseek-flash                # plaintext config, optional
```

(Steps fragment only — the full workflow with `permissions` (incl. `checks`/`statuses` read) and event filters lives in [`examples/consumer-gitbot.yml`](examples/consumer-gitbot.yml).)

**B. Reusable workflow** — shortest; the schedule lives in the dependency repo (same `on:` events and `if:` filter as setup A; the full copy-paste block is in the trailing comment of [`examples/consumer-gitbot.yml`](examples/consumer-gitbot.yml)):

```yaml
name: gitbot
on:
  schedule: [{cron: "7,37 * * * *"}]
  issues: {types: [opened, labeled, unlabeled, reopened]}
  issue_comment: {types: [created]}
  check_suite: {types: [completed]}
  workflow_run: {workflows: ["ci"], types: [completed]}   # change to your repo's CI workflow name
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
      # codex_version: "0.21.0"   # optional: pin the Codex CLI version
    secrets: inherit   # must include GITBOT_API_KEY
```

Upgrades are a tag bump (`@v1` → `@v2`). Your overrides live in **your** repo (`gitbot/prompts/`, `gitbot/templates/`, `gitbot/config.yml`), so upgrading never touches your customizations — and state (`gitbot/state/`) and process docs stay in your repo as your own audit trail.

### 2. Configure the model (OpenAI-compatible)

Repository **Settings → Secrets and variables → Actions**: only `GITBOT_API_KEY` needs to be a Secret; `base_url` and `model` can be plaintext (inline in the workflow's `with:` block, or stored as Variables):

| Name | Type | Required | Description | Example |
|------|------|----------|-------------|---------|
| `GITBOT_API_KEY` | Secret | ✅ | API key | `sk-...` |
| `GITBOT_BASE_URL` | plaintext / Variable | ✅ | OpenAI-compatible API base URL | `https://api.openai.com/v1` |
| `GITBOT_MODEL` | plaintext / Variable | optional | Model id (default `deepseek-flash`) | `deepseek-flash` |

Works with any OpenAI-compatible service: OpenAI, DeepSeek, Moonshot, Qwen, Xiaomi LLM, third-party gateways, vLLM/Ollama, etc.

Implementation and test bots use **Codex CLI** by default. Codex speaks the OpenAI protocol natively — same `base_url` + key, no protocol proxy. If configuration is missing, the workflow fails fast with a clear setup hint.

### 3. Enable Actions write permissions

**Settings → Actions → General → Workflow permissions** → **Read and write permissions**.  
Allow Actions to create pull requests if your repo exposes that option.

### 4. Configure a PAT for CI gates (strongly recommended)

GitHub does not start new workflow runs for pushes or pull requests created with `GITHUB_TOKEN`. With the default token your repository CI never runs on GitBot's PRs or merge commits, so the merge gate, PR self-heal, and post-merge safety net see zero checks, treat that as passing, and silently do nothing.

To enable them: add `GITBOT_TOKEN` (a PAT or GitHub App token with `contents`, `issues`, and `pull-requests` write) under **Settings → Secrets and variables → Actions** and pass it in — composite action: `token: ${{ secrets.GITBOT_TOKEN }}` (see `examples/consumer-gitbot.yml`); reusable workflow: pass it via `secrets: inherit` or explicit secrets, and the workflow prefers it automatically.

### 5. Start the pipeline

- **Have a clear requirement**: open an issue and add the `gitbot:target` label (bots can also infer intent from the description).
- **Every task is split fine (prompt-enforced)**: the analyst decomposes the issue into `gitbot:subtask` children sized for one agent session (1-3 files, independently testable, dependency-ordered) — fine granularity is what makes implementation fast. Trivial single-file fixes may declare "no split" with a reason. Subtasks fast-track straight to implementation, inheriting the parent requirements and acceptance context.
- **No ideas yet**: do nothing. After enough idle runs, the brainstorm team files `gitbot:idea` issues for you to pick.

The pipeline is **event-driven with a scheduled fallback**: opening/labelling a `gitbot:target` or `gitbot:bug` issue, or posting a `/gitbot …` comment, triggers a run in seconds; the cron (`7,37 * * * *`) keeps things moving for CI self-healing and idle brainstorming.
You can also trigger manually: **Actions → gitbot → Run workflow**, and choose how many steps to advance.

By default (`policy.autonomy: full`) the **entire chain runs without human approval**: design → review → code → tests → red team → auto-merge. Set `plan-gate` to require `/gitbot approve` before coding, or `manual` to approve every issue. `/gitbot` commands stay available as optional interventions.

---

## Agent Skills

Two skills ship in [`skills/`](skills/) so anyone with a skill-capable agent (MiMo Desktop, Claude Code, …) can use GitBot without memorizing the docs:

| Skill | What it does |
|-------|--------------|
| [`gitbot`](skills/gitbot/SKILL.md) | Wire the pipeline into a repo (dependency form), drive it with issues and `/gitbot` commands, troubleshoot needs-human / budget parks / autonomy modes |
| [`gitbot-review`](skills/gitbot-review/SKILL.md) | Run the three-person evidence-gated review panel on any design, plan, or diff — works standalone, no pipeline needed |

**Bot commits follow the bundled commit spec** ([`gitbot/prompts/commit-spec.md`](gitbot/prompts/commit-spec.md),
distilled from [lispking/git-skills](https://github.com/lispking/git-skills) and injected into every
developer/tester task): one-topic Conventional Commits with a mandatory multi-paragraph body. The
orchestrator finalizes each message — quality-checked, fallback template when the agent's message is
vague or single-line, then **role-signed**: the commit author is the acting bot (`GitBot Developer` /
`GitBot Tester` / `GitBot Orchestrator`) with a `Bot-Role` trailer. Agent self-attribution and vanity AI
signatures are stripped before `git commit`.

Install by copying the folder into your agent's skills directory (e.g. `~/.claude/skills/`, `~/.config/mimocode/skills/`, or the project's `.claude/skills/`), then say things like "把这个仓库接入 gitbot" or "用 gitbot 审核这个设计".

---

## Configuration

Non-sensitive settings live in `gitbot/config.yml` (copy from `gitbot/config.example.yml`; the example is used if `config.yml` is absent). **Never put API keys in YAML** — they come from Actions Secrets via environment variables.

```yaml
workflow:
  steps_per_run: 1            # steps per scheduled run when auto_chain is off (ignored otherwise)
  auto_chain: true            # keep stepping while making progress (stops at human gates)
  chain_max_steps: 30         # hard cap of chained steps per run (0 falls back to 30)
  brainstorm_every_n_runs: 4  # idle runs before brainstorming
  max_run_seconds: 5400       # soft time budget for the built-in loop
  error_park_threshold: 3     # park the active issue after N consecutive crashes

context:
  token_budget: 8000          # context boxing budget (est. tokens); overflow is clipped before drop

budget:
  max_tokens_per_issue: 2000000 # circuit breaker per issue (0 = off)
  max_usd_per_issue: 25.0        # estimated USD cap per issue (0 = off)
  usd_per_1m_tokens: 2.0        # rate used for the USD estimate

review:
  max_rounds: 20              # max debate rounds (findings tracked across rounds)
  stagnant_rounds: 2          # early-stop after N rounds with zero new findings
  require_all_approvals: true # true = unanimous; false = 2-of-3 is enough
  skip_for_bugs: true         # bug issues skip multi-round review
  auto_resolve_stalemate: true  # stalemate auto-proceeds, dissent archived
  diff_review: true           # pre-merge review of the actual diff (fail-closed)

policy:
  autonomy: full              # full=fully autonomous (default) | plan-gate | manual
  auto_triage: true           # classify unlabeled new issues; high-confidence auto-label
  triage_batch: 3             # max triaged per sweep (0 falls back to 3)
  fast_track_subtasks: true   # subtasks inherit parent requirements/acceptance context, skip to implement
  auto_file_bugs: true        # file bug issue on test FAIL (closed when fixed)
  redteam_auto_file: true     # file bug issue on red-team finding (once)
  auto_create_pr: true
  auto_merge: true            # merge PR after the full evaluation chain passes
  ci_wait_seconds: 600        # merge gate waits for CI to reach a terminal state
  auto_revert_on_red_main: true  # revert the gitbot merge that broke main + file a bug
  revert_lookback: 8          # max red gitbot merges to inspect (scan window: 50 commits)
  max_fix_cycles: 25          # then escalate to needs-human
  pr_self_heal: true          # failing CI on a gitbot PR auto-triggers the fix loop

digest:
  enabled: true               # periodic cost/throughput report issue
  interval_hours: 168         # one report per week

quality:
  test_command: ""            # hard gate before commit: e.g. "pytest -q" / "npm test"
  lint_command: ""            # hard gate before commit: e.g. "ruff check ." / "npm run lint"
  timeout_seconds: 600        # per gate command (0 falls back to 600)
  commit_wip_on_failure: true # keep WIP on the feature branch (never reaches main); false discards WIP

implementation:
  mode: codex                 # codex | builtin | cli
  codex_sandbox: danger-full-access  # safe in Actions; use workspace-write locally
  codex_wire_api: chat        # chat = Chat Completions; responses = Responses API
  codex_timeout_seconds: 3600
  codex_extra_flags: ""
  cli_command: ""             # mode=cli template; {task} = task file path
  max_agent_turns: 150         # built-in loop fallback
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

### Implementation executors

| `implementation.mode` | When to use |
|----------------------|-------------|
| `codex` (default) | Headless Codex CLI against any OpenAI-compatible endpoint |
| `builtin` | Zero-dependency fallback tool loop (`list_files` / `read_file` / `write_file` / `run_command` / `finish`) |
| `cli` | Any external agent command; `{task}` is replaced with the task file path |

Codex runs with an **isolated `CODEX_HOME`** under `gitbot/.run-cache/codex-home/`:

- Your machine’s `~/.codex` is never modified.
- API key is referenced via `env_key = "GITBOT_API_KEY"` — never written to disk.
- `approval_policy = "never"` keeps CI unattended.

Example generated `config.toml`:

```toml
model = "your-model-id"
model_provider = "gitbot"
approval_policy = "never"
sandbox_mode = "danger-full-access"

[model_providers.gitbot]
base_url = "https://your-endpoint/v1"
env_key = "GITBOT_API_KEY"
wire_api = "chat"
```

If your gateway only speaks the Responses API, set `codex_wire_api: responses`.

> **Why Codex, not Claude Code?**  
> This template targets any OpenAI-compatible endpoint. Codex natively supports custom `model_providers` (`base_url` + `env_key` + `wire_api`). Claude Code speaks the Anthropic Messages API only — integrating OpenAI-compatible backends requires an extra protocol proxy, adding a component and a failure mode.

---

## Workflow State Machine

Phases advance one step per run (configurable). State persists in `gitbot/state/state.json`; process documents land in `gitbot/docs/issue-<n>/`.

| Phase | What it does | Next |
|-------|--------------|------|
| `waiting_issue` | Pick next `gitbot:target` (or `gitbot:bug`) issue | issue found → `analyze`; idle threshold → `brainstorm` |
| `brainstorm` | Multi-persona ideation; file `gitbot:idea` issue | `waiting_issue` |
| `analyze` | Produce `01-requirements.md` | `design` |
| `design` | Candidate comparison + detailed design `02-design.md` | `review` |
| `review` | Three reviewers vote; each round writes `03-review-round-N.md` | all approve (or 2-of-3 with `require_all_approvals: false`) → `implement`; else revise design |
| `implement` | Developer agent codes; push branch + open PR | `test` |
| `test` | Tester verifies; writes `05-test-report.md` (fix rounds: `05-test-report-fix-N.md`) | PASS → `ops`; FAIL → `fix` |
| `ops` | Release checklist `06-release-checklist.md` | `redteam` |
| `redteam` | Security report `07-redteam-report.md` | clean → close issue; finding → file bug → `fix` |
| `fix` | Repair issues; each round writes `04-implementation-fix-N.md` | `test` (regression) |

**Concurrency & recovery**

- Job `timeout-minutes` bounds each run; `workflow.max_run_seconds` bounds one built-in-agent session inside it. State is saved before exit.
- `concurrency: group: gitbot` + `cancel-in-progress: false` — one orchestrator at a time, queue instead of stomping.
- If auto-fix exceeds `policy.max_fix_cycles`, the issue gets `gitbot:needs-human` and the pipeline releases for the next issue.

---

## Quality Gates — every stage earns its exit

Each hand-off has a hard exit criterion; work that misses it never flows downstream:

| Stage | Exit criterion (enforced) |
|-------|---------------------------|
| Requirements | Acceptance criteria are testable; ambiguities flagged with assumptions |
| Design | ≥2 real alternatives; test strategy covers every acceptance criterion |
| Review | Findings are evidence-gated (test / repro / file:line); stalemate after max rounds auto-proceeds with dissent archived |
| **Implementation** | **`quality.lint_command` + `quality.test_command` both green** (orchestrator re-runs them as a hard gate before commit; failures loop back to fix) |
| Testing | Every acceptance criterion PASS with evidence; final `VERDICT: PASS` line |
| Release prep | Checklist is executable (owner + verify method per item) |
| Red team | Quantified metrics (attempted/escaped/FRR) + parseable findings |
| Merge | Full chain green + PR CI clean; merge failure auto-loops into the fix stage |

The development bar is "self-tested and lint-clean **before** commit" — enforced by the
orchestrator, not by good intentions. Set `quality.test_command` and
`quality.lint_command` (mirror your `AGENTS.md`) to switch the gate on.

---

## Human-in-the-Loop Commands

Post as a **comment on the issue** being processed — these work at **any pipeline stage**, but only
**repository owners / members / collaborators** may issue them (other commenters are ignored):

| Command | Effect |
|---------|--------|
| `/gitbot status` | Report phase, review/fix progress, and token cost (non-blocking) |
| `/gitbot approve` | Force-approve the review/plan gate and enter implementation |
| `/gitbot revise <feedback>` | Revise the design with your feedback; next review round |
| `/gitbot retry` | Clear `needs-human`, reset fix counters, resume automation |
| `/gitbot stop` | Halt the pipeline and close this issue (marked done) |

**Label controls**

| Action | Result |
|--------|--------|
| Remove `gitbot:target` / `gitbot:bug` | Bot no longer selects this issue |
| Add `gitbot:done` | Mark finished; skipped by the picker |
| Remove `gitbot:needs-human` | Resume automation after manual intervention |

---

## Directory Structure

```text
.github/workflows/gitbot.yml   # Scheduled orchestration entry
.github/workflows/ci.yml       # Test suite CI for this repository
.github/workflows/reusable.yml # Reusable workflow for dependency adoption
action.yml                     # Composite action for dependency adoption
examples/consumer-gitbot.yml   # Ready-to-copy consumer workflow
scripts/release_notes.py       # Conventional-commit release notes generator
skills/gitbot/SKILL.md         # Agent skill: install & operate the pipeline
skills/gitbot-review/SKILL.md  # Agent skill: standalone review panel
tests/                         # pytest suite (state machine, commands, safety, git ops)
gitbot/
  config.example.yml           # Non-sensitive config template
  requirements.txt             # Python dependencies
  requirements-dev.txt         # Test dependencies (pytest)
  prompts/                     # Role prompts (edit freely)
    analyst.md  architect.md  brainstorm.md  developer.md
    ops.md  redteam.md  tester.md
    reviewer_arch.md  reviewer_security.md  reviewer_dx.md
    commit-spec.md             # Commit-message spec injected into dev/test tasks
  templates/                   # Output document templates
    requirements.md  design.md  review-round.md
    test-report.md  release-checklist.md  redteam-report.md
  orchestrator/                # State machine + LLM + agents + GitHub ops
    machine.py  maintenance.py  gates.py  commands.py     # 状态机 + 维护/门禁/指令 Mixin
    state.py  bots.py  llm.py  safety.py
    agent_loop.py  github_ops.py  config.py  __main__.py
  docs/issue-<n>/              # Per-issue process docs (auto-generated, committed)
  state/state.json             # Workflow state (auto-generated, committed)
  .run-cache/                  # Runtime cache (gitignored)
scripts/snapshot_state.sh      # Snapshot script shared by action & workflow
pyproject.toml                 # Project, ruff/pytest config
docs/DESIGN.md                 # Architecture deep-dive
docs/assets/gitbot-banner.svg  # README cover banner
LICENSE                        # MIT License
README.md / README.zh-CN.md    # This documentation (EN / 中文)
```

**What is committed vs. ignored**

| Path | Tracked? | Why |
|------|----------|-----|
| Source, prompts, templates, workflow | ✅ | The product |
| `gitbot/state/`, `gitbot/docs/` | ✅ | Audit trail; replayable history |
| `gitbot/config.yml` | ❌ | May contain local overrides; secrets live in Actions |
| `gitbot/.run-cache/` | ❌ | Isolated Codex HOME / runtime cache |

---

## Customization

| You want to… | Change |
|--------------|--------|
| Adjust bot personality or review standards | Edit `gitbot/prompts/*.md` |
| Change output document formats | Edit `gitbot/templates/*.md` |
| Add / remove reviewers | `REVIEWERS` dict in `gitbot/orchestrator/bots.py` |
| Add a new phase (e.g. perf test, dependency audit) | `state.Phase` + `machine` `_xxx` method + `bots` function |
| Swap the coding agent | `implementation.mode: cli` + `cli_command` (or tune `codex_*`) |
| Point at a custom model gateway | Set `GITBOT_BASE_URL` to the gateway |
| Run only part of the pipeline | manual `workflow_dispatch` with an explicit `steps` value |
| Change cadence | `cron` expression + `workflow.auto_chain`/`chain_max_steps` + `brainstorm_every_n_runs` |

---

## Security & Cost Considerations

**Cost**

- Each run issues several to dozens of LLM calls (more with multi-round review and agent turns).
- Set provider-side spend limits; tune `chain_max_steps`, `review.max_rounds`, `review.stagnant_rounds`, `implementation.max_agent_turns`, and `workflow.max_run_seconds`.

**Security**

- Implement/test bots run inside GitHub Actions isolation. Codex uses `danger-full-access` there (appropriate for the ephemeral runner); when running locally, prefer `workspace-write`.
- Model-generated commands **will execute** — do not run this in environments that hold production credentials.
- API keys live only in Actions Secrets and are injected as environment variables (`env_key` for Codex — never written to config files).
- Built-in fallback agent has a dangerous-command denylist (`rm -rf /`, `mkfs`, fork bombs, …) and command timeouts; path access is confined to `GITHUB_WORKSPACE`.
- **Prompt-injection defense**: issue titles/bodies are wrapped as untrusted data (any embedded "instructions" are ignored) and secret-looking strings (`sk-…`, `ghp_…`, AWS keys, JWTs, `Bearer …`) are redacted both inbound (into prompts) and outbound (issue comments/PR bodies).
- Red-team checks include accidental secret leakage in logs and documents; prompts forbid emitting real credentials.
- **Supply chain (Codex install)**: by default the workflow installs Codex with `curl … install.sh | sh` (unpinned). If that matters for your threat model, pin it: set the `CODEX_VERSION` repo variable (template mode) or the `codex_version` input (action/reusable mode), or drop `implementation.mode` to `builtin` and skip the install entirely.
- `auto_merge` merges only **after the full evaluation chain** (review → tests → red team) passes and PR CI reaches a green terminal state (the gate waits up to `ci_wait_seconds`, then retries on the next run or the CI-completion event without re-running the red team); a merge failure (conflicts) auto-loops into the fix stage until mergeable. Set `auto_merge: false` to merge deliberately: the same evaluation chain and PR CI check still run (CI failures route back to the fix stage, and the gate polls a single CI snapshot instead of blocking), then the green PR stays open for a human, and the issue closes only after that PR is merged (the `pull_request` closed event or the next run finishes it). (All of these CI paths assume your repository CI runs on GitBot's PRs and merge commits — see `GITBOT_TOKEN` in quick start step 4.)

**Minimal permissions**

The workflow requests `contents: write`, `issues: write`, `pull-requests: write` plus read-only `checks` and `statuses` (the PR self-heal and merge gates read CI state) — the minimum needed to commit docs/state, comment on issues, open PRs, and verify CI.

---

## Architecture

For layered design, state persistence rationale, review-round protocol, and decision records, see:

- **[docs/DESIGN.md](docs/DESIGN.md)** — architecture for engineers who will extend or audit GitBot.

Summary of the three layers:

| Layer | Responsibility | Does not contain |
|-------|----------------|------------------|
| Trigger (Actions) | *When* to run | Business logic |
| Orchestration (`gitbot/orchestrator/`) | *What* to do next | Role voice / prompts |
| Knowledge (`prompts/`, `templates/`, `docs/`) | *How* bots speak and what they emit | Execution logic |

Change personality → prompts. Change flow → state machine. They stay decoupled.

---

## Releasing (maintainers)

One click replaces the manual release form. **Actions → release → Run workflow**:

- pick `bump` (`patch`/`minor`/`major`) or type an explicit `version` — computed automatically otherwise; **for the first release type `1.0.0`** (a default patch bump would start at 0.0.1 and move `v0`, while the docs point consumers at `@v1`)
- release notes are generated from the Conventional Commit history since the last tag (grouped by type)
- the annotated tag, the GitHub Release ("Latest"), and the moving `vN` major tag (`uses: OWNER/gitbot@vN` consumers follow it) are all created for you
- empty releases are refused (`--fail-on-no-commits`)

The **Publish to the Marketplace** checkbox has no API — tick it once on the first release; every later release updates the Marketplace listing automatically.

## Advanced: self-host the pipeline (template mode)

The dependency form above is the recommended default. Copy the whole pipeline into your own repository only when you must **own and modify the orchestrator itself**, or your org forbids referencing external actions (supply-chain policy):

- **Use the GitHub template**: `Use this template` → `Create a new repository`, or
- **Copy manually**: bring `.github/`, `gitbot/`, `AGENTS.md`, and `examples/` into a new repo.

In this mode `GITBOT_CODE_ROOT` is unset and the orchestrator runs from your own checkout; issues, state, plan gate, and everything else behave identically. The trade-off: you maintain your copy — upstream fixes and features do not reach you automatically.

When publishing this repository on GitHub, tick **Template repository** in settings to enable the one-click start.

## Contributing

Issues and pull requests are welcome.

1. Fork and create a feature branch.
2. Keep prompts/templates self-contained; prefer editing `prompts/` over hard-coding strings in Python.
3. If you change state transitions, update `docs/DESIGN.md` and the phase table in this README.
4. Do not commit secrets, `config.yml` with credentials, or `.run-cache/`.

---

## License

Released under the [MIT License](LICENSE).

```
Copyright (c) 2026 lispking
```
