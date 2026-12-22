---
name: gitbot
description: Set up and operate the GitBot issue-driven engineering pipeline in a GitHub repo — install the composite action or reusable workflow, configure secrets and AGENTS.md, create labeled issues, use /gitbot commands (status / approve / revise / retry / stop), and troubleshoot plan-gate, needs-human, and budget circuit breaks. Use when the user mentions "gitbot", "接入 gitbot", "add gitbot", "gitbot 流水线", "/gitbot status|approve|revise|retry|stop", "让 bot 做这个 issue", "bot 团队开发", or wants an issue-driven multi-agent dev pipeline that ships PRs. Not for building/modifying the GitBot template source itself, and not for general GitHub Actions help.
---

# GitBot — Pipeline Setup & Operations

GitBot turns a GitHub repo into a software factory: open an issue and a bot team runs
requirements → design → 3-person review → implementation (Codex CLI) → testing →
release prep → red team, then ships a PR. This skill helps a human **install and drive**
that pipeline. You are the operator assistant — you write the config, explain the states,
and send the right commands; the pipeline itself runs on GitHub Actions.

## Important

- GitBot is consumed as a **git workflow dependency** (`uses: OWNER/gitbot@v1`). Do not
  copy the orchestrator source into the user's repo unless they explicitly ask for
  self-hosting.
- Pin a **tag** (`@v1`), never a branch.
- Never print or write API keys into files; they belong in GitHub Secrets.

## Step 1 — Wire the pipeline (pick one form)

**Form A: composite action** (user's repo owns the schedule). Create
`.github/workflows/gitbot.yml`:

```yaml
name: gitbot
on:
  schedule: [{cron: "7,37 * * * *"}]
  issues: {types: [opened, labeled, unlabeled, reopened]}
  issue_comment: {types: [created]}
  check_suite: {types: [completed]}
  workflow_run: {workflows: ["ci"], types: [completed]}   # your repo's CI workflow name
  pull_request: {types: [closed]}
  workflow_dispatch: {}
permissions: {contents: write, issues: write, pull-requests: write, checks: read, statuses: read}
concurrency: {group: gitbot, cancel-in-progress: false}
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
    runs-on: ubuntu-latest
    timeout-minutes: 120
    steps:
      - uses: actions/checkout@v7
        with: {fetch-depth: 0}
      - uses: OWNER/gitbot@v1        # ← replace OWNER; pin a tag
        with:
          base_url: https://api.deepseek.com   # plaintext, edit as needed
          api_key: ${{ secrets.GITBOT_API_KEY }}
          model: deepseek-flash                # plaintext, optional
          # token: ${{ secrets.GITBOT_TOKEN }} # recommended PAT: github.token does not trigger repo CI
          # codex_version: "0.21.0"            # optional: pin the Codex CLI version
```

**Form B: reusable workflow** (shortest — keep Form A's `name:` / `on:` / `permissions:` /
`concurrency:` blocks and its job-level `if:` filter, then replace the job body with):

```yaml
jobs:
  gitbot:
    if: >-   # paste the same event filter as Form A
      github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'
    uses: OWNER/gitbot/.github/workflows/reusable.yml@v1
    with:
      gitbot_repo: OWNER/gitbot
      base_url: https://api.deepseek.com
      model: deepseek-flash
      # codex_version: "0.21.0"   # optional: pin the Codex CLI version
    secrets: inherit   # must include GITBOT_API_KEY; add GITBOT_TOKEN (PAT) so CI gates work
```

Then confirm all four:

1. **Actions configuration** (Settings → Secrets and variables → Actions):
   `GITBOT_API_KEY` as a Secret; `GITBOT_BASE_URL` (any OpenAI-compatible
   endpoint) and optional `GITBOT_MODEL` (default `deepseek-flash`) can be
   plaintext — inline in the workflow or stored as Variables.
2. **Permissions** (Settings → Actions → General): "Read and write permissions",
   and allow Actions to create PRs if offered.
3. **AGENTS.md** at repo root declaring the test/lint/build commands — the test bot
   treats the test command as hard acceptance criteria. If absent, ask the user for
   the commands and write the file.
4. **CI token (recommended)**: a `GITBOT_TOKEN` Secret (PAT/App token) passed as the
   `token` input (or inherited by the reusable workflow). GitHub suppresses workflow
   runs triggered by `GITHUB_TOKEN`, so with the default token the PR CI gate, PR
   self-heal, and post-merge safety net read zero checks and silently pass.

## Step 2 — Drive it with issues

| User intent | What to do |
|-------------|------------|
| Build a feature | Open an issue; label `gitbot:target`; title = outcome, body = constraints + acceptance hints |
| Report a bug | Open an issue; label `gitbot:bug` (skips multi-round review, goes straight to implementation) |
| No ideas | Do nothing — after idle runs the brainstorm team files `gitbot:idea` issues; add `gitbot:target` to accept one, or close to reject |
| Too big / new feature | Just open the issue; when the work needs it the analyst splits it into fine `gitbot:subtask` children (1-3 files each, up to 20) that fast-track to implementation |

Pipeline is event-driven (seconds) with a 30-minute cron fallback. Default autonomy is
**full**: the whole chain (design → review → code → tests → red team → auto-merge) runs
without human approval. Set `policy.autonomy: plan-gate` to require `/gitbot approve`
before coding, or `manual` to approve every issue.

## Step 3 — Commands (post as issue comments)

| Command | Effect | When |
|---------|--------|------|
| `/gitbot status` | Phase, review/fix progress, token cost (non-blocking) | anytime |
| `/gitbot approve` | Pass the plan gate → implementation | at review/plan gate |
| `/gitbot revise <feedback>` | Rework design with your feedback, new review round | at review |
| `/gitbot retry` | Clear `needs-human`, reset fix counters, resume | when parked |
| `/gitbot stop` | Halt automation and close this issue (marked done) | anytime |

Labels are the other control surface: remove `gitbot:target`/`gitbot:bug` to deselect,
remove `gitbot:needs-human` to resume a parked issue.

## Configuration (gitbot/config.yml in the user's repo, optional)

| Key | Default | Meaning |
|-----|---------|---------|
| `policy.fast_track_subtasks` | `true` | subtasks inherit parent requirements/acceptance context, skip to implement |
| `policy.autonomy` | `full` | `full` hands-off (default) · `plan-gate` human approves plan · `manual` approve everything |
| `policy.max_fix_cycles` | `25` | auto-fix attempts before parking |
| `budget.max_tokens_per_issue` | `2000000` | per-issue circuit breaker (0 = off) |
| `review.max_rounds` | `20` | review rounds before auto-resolving with dissent archived |
| `implementation.mode` | `codex` | `codex` \| `builtin` \| `cli` |

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| Issue tagged `gitbot:needs-human` | Review stalemate / fix-loop cap / budget trip | Read the last comments; fix or adjust config; then `/gitbot retry` |
| Pipeline stopped before coding | Plan gate (expected) | `/gitbot approve` or `/gitbot revise <意见>` |
| `预算超限` comment | Token/USD cap hit | Raise `budget.max_tokens_per_issue` / `max_usd_per_issue`, then `/gitbot retry` |
| Codex install warning in logs | Fallback to built-in agent | Harmless; to pin supply chain set repo variable `CODEX_VERSION` (template mode) or the `codex_version` input (action/reusable mode) |
| Nothing runs | Missing config / permissions | Check `GITBOT_BASE_URL` + `GITBOT_API_KEY` and workflow write permission |
| CI gate / self-heal / safety net never fires | Default `github.token` pushes do not trigger repo CI | Add a `GITBOT_TOKEN` PAT and pass it as `token` (see Step 1) |
| Wrong repo consumed | `OWNER/gitbot` placeholder not replaced | Fix `uses:` line, pin `@v1` |

## Examples

- **"把这个仓库接入 gitbot"** → write the Form A workflow file with the real owner,
  list the secrets to add (`GITBOT_API_KEY`, plus `GITBOT_TOKEN` for CI gates), check
  Actions permissions, ask for the test command and write AGENTS.md.
- **"发个 issue 让 bot 做一个签到功能"** → create issue titled `签到功能`, body with
  acceptance hints, label `gitbot:target`, then note the pipeline is fully autonomous
  by default (set plan-gate first if they want an approval stop).
- **"gitbot 卡住了"** → run `/gitbot status` logic: read the issue's latest comments,
  match the symptom table above, apply the fix (usually `/gitbot retry` or a budget
  raise), and confirm the next scheduled run resumes.
