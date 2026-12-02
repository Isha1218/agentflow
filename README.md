# agentflow

**Status: M0 and M1 built; the rest is design.** This document is the plan and architecture. The build plan says what gets built, in what order. The target design is the full pipeline; the build order is leaner and reaches it in M5. Each milestone also gets a detailed spec in `docs/specs/` before it is built (see How we build agentflow).

## What it is and why

agentflow is a personal agentic coding workflow built on Claude Code. You give it an idea (a new project or a feature on an existing repo). It writes an overview, gets your approval, then for each milestone writes a detailed spec, codes it in git worktrees, checks the work, and hands you a pull request you can trace back to the spec.

Goals:
- Little human intervention: two gates, plus escalations at loop caps and when a milestone spec would change the approved overview.
- Reviewable output: every PR links to the spec section it implements, and every decision the overview did not settle is written in the spec, not only in code.
- Code that works: tests, lint and CI run before any AI critic.
- Code that stays extensible: critics judge structure against the architecture.
- Low token cost: cap every loop, log every call's cost.
- Reuse what is installed: `claude -p`, `gh`, git worktrees, maybe review skills.

Non-goals (for now): a spend budget, agent teams, direct agent-to-agent questions, an SDK orchestrator, auto-merge to main, multi-user use.

## How it works

Two phases, two human gates. One Python script, `agentflow.py`, orchestrates both. It is a generic runner: the pipeline is data (see Pipeline config), and agent behaviour lives in markdown files.

```
agentflow run "idea" [--deep]

PHASE 1: OVERVIEW   (full team shown; the default flow is planner + critic)
  [research] -> research.md                    (--deep only)
      |-> [planner]   -> plan.md          \  parallel, each reads the
      '-> [architect] -> arch.md          /  other's draft, revises once
  [writer] -> overview.md  (goals + architecture + ## Milestones JSON)
  [plan-critic] -> verdict JSON
        block -> revise (round cap) -> last verdict still block -> escalate
  === HUMAN GATE 1 (terminal): approve / edit <note> / abort ===

PHASE 2: PER MILESTONE, in order
  [spec-writer] -> specs/<m>.md  (reads overview, earlier specs, code built so far)
  [plan-critic] checks it against the overview (same loop rule)
  auto-proceed if: critic pass AND "## Overview changes" says None
  otherwise  === GATE 1b: you approve / edit / abort this spec ===
  spec committed to docs/specs/<run>/<m>.md on af/<run>

  per task in the spec (max 3 parallel), branch af/<run>/<task>:
    [coder] in its worktree, given the task + its spec + overview architecture
    script: test_cmd + lint_cmd -> fail: resume coder (cap) -> escalate
    push, open PR (description links the spec section), poll CI until ci_check_name == "pass"
    [pr-critic] on diff + spec section + task
        block -> resume coder, back through test/lint/push/CI/critic
    merge into af/<run> only if the latest SHA has CI pass AND critic pass

final PR af/<run> -> main, listing each milestone's spec and task PRs
=== HUMAN GATE 2: you review and merge ===
```

**Loop rule, used everywhere.** A round is one critic run. Between rounds the author revises. If the last verdict is still `block`, the script escalates. Each step has one critic unless the config adds more.

**Gate 1.** The terminal lists the milestones, then asks `approve`, `edit <note>` (planner revises, then one fresh critic round; a block escalates and asks again), or `abort`.

**Two levels of planning.** The overview says *what* and *in what order*: goals, architecture, milestones. A milestone spec says *exactly how*, and is written just before that milestone is coded so it can use what earlier milestones found. A spec has these sections:

- **Behavior:** commands, inputs, outputs, files, as concrete examples.
- **Interfaces:** CLI flags, functions, file formats.
- **Edge cases:** each failure path and what happens.
- **Test plan:** unit tests and the real end-to-end check.
- **Out of scope.**
- **Decisions:** every choice the overview did not settle, each with a one-line reason.
- **Overview changes:** `None`, or what this spec would change in the approved overview. Anything but `None` stops for gate 1b.
- **Tasks:** JSON; each task names the spec section it implements.

**Decisions go into the spec.** If a coder has to make a choice the spec did not cover, it reports it in its summary; the script appends it to the spec's Decisions section and to the PR description. A PR never introduces a decision you cannot find in a spec.

## Approaches considered

| | A. Skill-only | B. Agent SDK program | C. Python runner around `claude -p` |
|---|---|---|---|
| Orchestrator | skill in the main session | SDK program | `agentflow.py` calling `claude -p --agent` |
| Caps and merge rules | enforced by an LLM | code | code |
| Per-agent cost | `/cost` only | yes | yes, per call |

**Chosen: C.** Caps, gates and the cost log must behave the same every run, and an LLM counting its own rounds can drift or merge on a check that is not `pass`. One script runs both phases, so there is one place for caps, one cost log and one run directory. The agent files map 1:1 onto SDK `AgentDefinition` if we ever move to B.

## Agents and harness config

Each role is a file `agents/af-<role>.md` with frontmatter: `name, description, model, effort, tools, maxTurns`. Headless `--agent` ignores `maxTurns`, so the script reads it and passes `--max-turns` (works, though not in `--help`). Any agent called with a schema must list `StructuredOutput` in `tools`.

| Agent | Model / effort | Tools | Context in | Output |
|---|---|---|---|---|
| research | sonnet / medium | Read, Grep, Glob, WebSearch, WebFetch | idea, project.md, decisions.md | research.md, 600 words max |
| planner | opus / high | Read, Grep, Glob | idea, research.md, decisions.md | overview: goals, architecture, milestones |
| architect | opus / high | Read, Grep, Glob | idea, research.md, code paths; then plan | arch.md, 900 words max |
| writer | sonnet / medium | Read | plan, arch, critic blocking list | overview.md |
| spec-writer | opus / high | Read, Grep, Glob | overview, earlier specs, code on af/<run>, decisions.md | specs/<m>.md |
| plan-critic | sonnet / medium | Read, Grep, Glob, StructuredOutput | overview or milestone spec (+ overview), decisions.md | verdict JSON |
| coder | sonnet; opus if task marked `hard` | full, own worktree | one task, its spec, overview architecture | commits + summary with a Decisions list |
| pr-critic | sonnet / medium | Read, Grep, Glob, Bash(git diff:*), StructuredOutput | diff, task, its spec section | verdict JSON |

**Headless rules.** Agents run under `claude -p` with `--permission-mode` and per-role `--allowedTools`. Planning agents do not write files: the script writes whiteboard files from their returned text, so no path-scoped Write is needed. Per-agent `memory:` is off, and no role gets the Agent tool, so agents cannot spawn agents. Critics are read-only.

**Skills.** Interactive skills (plan-eng-review, writing-plans) are not preloaded into headless agents. Short rubrics go in the prompts instead. Reusing superpowers or gstack skills, or `/code-review` / gstack `review` as the PR-critic body, is marked "verify headless in M0".

**Pipeline config.** `pipeline.toml` lists ordered steps: role, inputs, output, critic, cap, and `phase` (`overview` runs once, `milestone` runs per milestone). Adding a role or critic means a new agent file and a config entry, with no Python change. Split `agentflow.py` into modules when it grows.

## Communication and memory

Agents talk through files, not transcripts. The script hands each agent file paths and stores their output. Each run has a whiteboard in the target repo:

```
<target>/.agentflow/
  config.toml          test_cmd, lint_cmd, ci_check_name, max_parallel=3
  pipeline.toml        steps
  decisions.md         committed; choices and lessons
  runs/<date>-<slug>/  gitignored
    idea.md research.md plan.md arch.md overview.md milestones.json
    specs/<m>.md  tasks/<m>.json
    verdicts/ state.json cost.jsonl escalation.md
<target>/docs/specs/<run>/<m>.md   committed copy of each spec, on af/<run>
```

- Research writes first. In the full team, planner and architect read it, draft, read each other's draft, and revise once. Coders do not chat; they share the architecture section and decisions.md.
- **decisions.md** holds architecture choices and lessons. Only the script writes it (choices after gate 1, up to 5 lessons at run end). Agents get a size-capped, recent window of it.
- Direct agent-to-agent questions are deferred.

## Gates and loop caps

**Verdict schema.** Both critics return this, enforced with `--json-schema schemas/verdict.json`:

```json
{"verdict": "pass" | "block",
 "blocking": [{"where": "str", "issue": "str", "fix": "str"}],
 "nits": ["str"]}
```

Only `blocking` items cause a loop. Nits are logged and ignored.

**Deterministic gate first.** After the coder exits, the script runs `test_cmd` and `lint_cmd`. Then CI must report `ci_check_name` exactly `pass`; a check that merely exists does not count. No critic sees a red PR.

**CI poll.** Fixed interval with a timeout (for example 15 minutes). A failure resumes the coder and counts against the test cap. If no check ever appears, escalate. Repos without CI rely on local tests only. CI must run on PRs into `af/*`.

**After any coder fix** (critic- or CI-driven), the work goes back through test, lint, push, CI pass and critic. Merge happens only if the latest SHA has CI pass and critic pass; the script checks the SHA.

| Loop | Cap |
|---|---|
| Plan critic rounds | 2 default, 3 with `--deep` |
| Format fixes (bad `## Milestones` / `## Tasks` JSON, missing spec section) | 2 per round, before the critic sees it |
| Milestone spec critic rounds | 2, then gate 1b |
| Test/lint/CI fix | 3, then one automatic retry with a stronger model |
| PR critic fix | 2 |
| Conflict on merge | resume coder once, then escalate |
| Parallel coders | 3 |

**Escalation (v1).** The script prints a terminal message, rings the bell, and writes `escalation.md` (issue, each side's position, options). Run state is persisted in `tasks.json`, and `agentflow resume <run>` continues after you act. Other tasks keep going.

## Token cost controls

- Default flow is planner + critic; the full team runs only with `--deep`.
- One spec-writer call plus critic per milestone (about $0.15 each, from M1 numbers). A one-milestone idea still gets a spec; skipping it for tiny ideas can come later.
- Deterministic checks before any AI critic; Sonnet by default.
- File paths and short summaries, never transcripts.
- Hard caps on loops and parallelism. No spend budget for now; loop caps already stop runaway runs, and cost is logged so a budget can be added later.
- Every call appends to `cost.jsonl` (`total_cost_usd`, `modelUsage`); `agentflow cost <run>` totals per role. These are estimates, not billing. Measure before tuning.

## Repo layout

```
~/projects/agentflow/main/
  README.md  project.md
  agentflow.py          generic runner (stdlib + git + gh + claude)
  agents/af-*.md        roles; frontmatter is the harness
  pipeline.toml         default pipeline
  schemas/verdict.json
  tests/                pytest; a fake `claude` stands in for real calls
  install.sh            symlinks agents into ~/.claude/agents/, puts agentflow on PATH
```

## Build plan

**M0: Runner and spike.**
- Build: `agentflow.py` with `init` and `call(role, prompt, schema=None)` wrapping `claude -p`. It returns text or `structured_output`, and logs cost. Add `pipeline.toml` loading, `install.sh`, and two agent files (planner, critic).
- Hard gate: verify headless `--agent` honours model, tools, `maxTurns` and `omitClaudeMd`. If not, generate `--agents <json>` from the same files.
- Spike: try `/code-review` or gstack `review` as the PR-critic body; check which skills work headless.
- **Findings (done, 2026-12-02):**
  - `model` and `tools` are honoured. A read-only critic cannot Write or Bash.
  - `maxTurns` is ignored by both `--agent` and `--agents <json>`; the hidden `--max-turns` flag works, so `call()` passes it.
  - `omitClaudeMd` is ignored by both (it only applies to subagents). Dropped; project CLAUDE.md always loads. CLAUDE.md in folders under `/private/tmp` is never loaded, so test in a repo under `~`.
  - `--json-schema` returns nothing unless `StructuredOutput` is in the agent's `tools`.
  - `/code-review low` runs headless and found a planted bug, but costs ~$0.14 (Opus) vs ~$0.02 for af-plan-critic, and returns prose, not a verdict. Decide in M4.
- Done when: `agentflow init` works in a scratch repo, and a critic call returns valid verdict JSON and logs its cost.

**M1: Plan, critic, gate 1.**
- Build: a single planner produces `spec.md` (plan + architecture + `## Tasks` JSON; the script extracts and validates it). Critic loop per the loop rule. Gate 1 in the terminal.
- Done when: one command yields an approvable spec with blocking issues visibly addressed.
- **Done (2026-12-02):** `agentflow run "<idea>"` runs the steps in `pipeline.toml`. A step with `extract_tasks = true` has its Tasks JSON checked in code (shape, unique ids, known deps, no cycles, non-empty tests) and fixed by the planner before any critic call. Output: `spec.md`, `tasks.json`, `verdicts/`, `state.json`, `cost.jsonl`, and `escalation.md` if the cap is hit. Real run, idea → spec → edit → re-check → approve: $0.26.

**M2: Two-level planning.**
- Build: planner writes `overview.md` with `## Milestones` JSON (checked in code like Tasks). Gate 1 lists milestones. `af-spec-writer.md` writes the spec for the first milestone; the script checks required sections and Tasks JSON, the critic checks it against the overview, and the auto-proceed rule decides between continuing and gate 1b. Pipeline steps get `phase`.
- Done when: idea → approved overview → milestone 1 spec that proceeds on its own when clean, and stops at gate 1b when its Overview changes section is not `None`.
- Test: scripted agents for both paths; one real run on a small idea.

**M3: One coder, one PR.**
- Build: `af-coder.md`, one branch, the local test/lint loop, one PR to main whose description links the spec section and lists Decisions, CI poll on that PR, escalation and `agentflow resume`. Specs committed to `docs/specs/<run>/`. Milestones run in order: the next spec is written after the previous milestone's code exists.
- Done when: an approved overview becomes green PRs milestone by milestone, red tests never reach "done", and every coder decision shows up in the spec.
- Test: plant a failing test; the script must loop, retry once with a stronger model, then escalate.

**M4: Parallel coders and PR critic.**
- Build: `tasks.json` with dependencies; up to 3 coders in worktrees in a fixed directory, branches `af/<run>/<task>`. Push `af/<run>` first. Create a task's worktree only after its dependencies merge, branched from the current `af/<run>`. Task PRs go into `af/<run>`. Before merging, update from `af/<run>` and re-run the gate; on conflict, resume the coder once, then escalate. `af-pr-critic.md` runs only after tests and CI pass. Auto-merge per the SHA rule. One final PR to main for you.
- Done when: a 3-task feature ends as one final PR; any merge conflict was either resolved by a coder or escalated, never left for you to find.
- Test: 3 independent tasks; logs show no critic ran while CI was red.

**M5: Full planning team and memory.**
- Build: research, architect and writer agents with whiteboard cross-revision, behind `--deep` (default for new projects); `decisions.md` updates; `agentflow cost <run>`.
- Done when: the same feature on the default flow and with `--deep` shows a clear cost difference, and a second run cites decisions.md.

Deferred: agentbar escalation notifications, direct agent questions, agent teams, SDK orchestrator, per-agent `memory:`.

## How we build agentflow

The same two levels apply to building agentflow itself:

1. Before each milestone, write `docs/specs/mN.md` with the sections above. From M2 on, agentflow drafts it on its own repo and you approve it at the gate.
2. Code only after the spec is approved.
3. The PR description maps each change to a spec section.
4. A decision made while building that the spec did not cover goes into the spec in the same PR.

M0 predates this; its findings are in the build plan above. M1 gets an as-built spec.

## Defaults (object if you disagree)

- Run agentflow from a terminal, not inside a Claude session.
- Sonnet coder unless the task is marked `hard` (then Opus).
- Task PRs auto-merge into `af/<run>`; you review one final PR.
- Milestone specs proceed without you when the critic passes and the overview is unchanged.
- 3 parallel coders.
- Terminal bell on escalation (agentbar notification can come later).
