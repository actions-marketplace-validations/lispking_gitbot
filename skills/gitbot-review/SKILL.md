---
name: gitbot-review
description: Run the GitBot three-person technical review panel (architecture / security / developer experience) on a design doc, plan, or diff, with evidence-gated findings and resolve/reopen tracking. Use when the user mentions "gitbot review", "gitbot 审核", "用技术审核组评审", "三方评审这个方案", "让审核 bot 看看", or wants a rigorous multi-personer design review where every objection must cite a test, repro step, or file:line. Not for general code review comments or for running the full GitBot pipeline.
---

# GitBot Review — Three-Person Evidence-Gated Review Panel

Reproduces GitBot's technical review gate locally: three reviewers independently judge
a design/plan/diff, every objection must carry **executable evidence**, and repeated
objections track across rounds (resolve/reopen) instead of being re-argued. Output is a
decision artifact a human can act on.

## Important

- **Evidence gate**: an objection without a test name, repro steps, or `file:line` is an
  opinion — record it as an improvement note, never as a blocking finding.
- The panel's value is the **accountable decision record**, not debate length. Cap at
  2 rounds unless the user asks for more.

## Step 1 — Collect the material

Ask for (or locate) the review target: design doc, plan, PR diff, or a feature branch.
Also read the repo's `AGENTS.md` / README for conventions — reviewers judge consistency
with declared project rules.

## Step 2 — Review as three personas (independent passes)

Run each pass separately (do not let one persona's opinion anchor another's):

**架构师** — Are ≥2 real alternatives considered? Module boundaries clear? Over- or
under-engineered? Consistent with the existing architecture?

**安全工程师** — Trust boundaries, input validation, secret handling, injection/越权
surface, dependency risk, fail-open behavior?

**开发体验负责人** — Is the spec implementable from the doc alone? Testable? Naming and
error-handling match repo conventions? Simpler path available?

Each pass ends with exactly one verdict line and, when not approving, a findings block:

~~~
verdict: approve | revise | reject

{"findings": [{"issue": "…", "evidence": "tests/t.py::case 或 复现步骤 或 file:line", "severity": "high|medium|low"}]}
~~~

## Step 3 — Decide and record

Aggregate rule (mirrors the pipeline):
- any `reject` **with an evidence-backed finding** → revise (an evidence-less reject is
  downgraded to a non-blocking opinion)
- any **open high-severity finding** → revise (even if 2 of 3 approve)
- all `approve` → approve; each reviewer's own findings auto-resolve on their approve

Emit a single report:

1. **结论** — approve / revise / reject, with the counts
2. **问题单表** — id · 提出人 · 问题 · 证据 · severity · status (`open`/`resolved`/`reopened`)
3. **改进点（非阻塞）** — evidence-less opinions live here
4. **下一步** — what to change, or who must approve

## Step 4 — Multi-round (when the user revises)

Feed the revised design back through the panel with the open findings visible and
explicitly require each to be addressed. If a resolved finding reappears, flip it to
`reopened` instead of creating a duplicate. Stop when approved or the user ends it.

## Examples

- **"用 gitbot 审核这个设计文档"** → three independent passes on `docs/design.md`,
  collect verdicts + findings, output the report with the evidence table.
- **"这个方案安全吗"** → same panel; lead the summary with the 安全工程师 findings.
- **"设计改完了再看一轮"** → re-run with the open findings list, mark resolved/reopened,
  recompute the verdict.
