# agentflow

**Status: design only. Nothing is built yet.** This document is the plan and architecture. The build plan says what gets built, in what order. The target design is the full pipeline; the build order is leaner and reaches it in M4.

## What it is and why

agentflow is a personal agentic coding workflow built on Claude Code. You give it an idea (a new project or a feature on an existing repo). It plans, gets your approval, codes in git worktrees, checks the work, and hands you a pull request.

Goals:
- Little human intervention: two gates, plus escalations at loop caps.
- Code that works: tests, lint and CI run before any AI critic.
- Code that stays extensible: critics judge structure against the architecture.
- Low token cost: cap every loop, log every call's cost.
- Reuse what is installed: `claude -p`, `gh`, git worktrees, maybe review skills.

Non-goals (for now): a spend budget, agent teams, direct agent-to-agent questions, an SDK orchestrator, auto-merge to main, multi-user use.

## How it works

Two phases, two human gates. One Python script, `agentflow.py`, orchestrates both. It is a generic runner: the pipeline is data (see Pipeline config), and agent behaviour lives in markdown files.

```
agentflow run "idea" [--deep]

PHASE 1: PLANNING   (full team shown; the default flow is planner + critic)
  [research] -> research.md                    (--deep only)
      |-> [planner]   -> plan.md          \  parallel, each reads the
      '-> [architect] -> arch.md          /  other's draft, revises once
  [writer] -> spec.md  (plan + architecture + ## Tasks JSON)
  [plan-critic] -> verdict JSON
        block -> revise (round cap) -> last verdict still block -> escalate
        pass
  === HUMAN GATE 1 (terminal): approve / edit <note> / abort ===

PHASE 2: CODING
  per task (max 3 parallel), branch af/<run>/<task>:
    [coder] in its worktree
    script: test_cmd + lint_cmd -> fail: resume coder (cap) -> escalate
    push, open PR, poll CI until ci_check_name == "pass"
    [pr-critic] on diff + architecture section + task
        block -> resume coder, back through test/lint/push/CI/critic
    merge into af/<run> only if the latest SHA has CI pass AND critic pass
  final PR af/<run> -> main
  === HUMAN GATE 2: you review and merge ===
```

**Loop rule, used everywhere.** A round is one critic run. Between rounds the author revises. If the last verdict is still `block`, the script escalates. Each step has one critic unless the config adds more.

**Gate 1.** The terminal lists the tasks, then asks `approve`, `edit <note>` (planner revises, then one fresh critic round; a block escalates and asks again), or `abort`.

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
| planner | opus / high | Read, Grep, Glob | idea, research.md, decisions.md | plan with tasks, deps, tests |
| architect | opus / high | Read, Grep, Glob | idea, research.md, code paths; then plan | arch.md, 900 words max |
| writer | sonnet / medium | Read | plan, arch, critic blocking list | spec.md |
| plan-critic | sonnet / medium | Read, Grep, Glob, StructuredOutput | spec.md, decisions.md | verdict JSON |
| coder | sonnet; opus if task marked `hard` | full, own worktree | one task, architecture section | commits + 5-line summary |
| pr-critic | sonnet / medium | Read, Grep, Glob, Bash(git diff:*), StructuredOutput | diff, architecture section, task | verdict JSON |

**Headless rules.** Agents run under `claude -p` with `--permission-mode` and per-role `--allowedTools`. Planning agents do not write files: the script writes whiteboard files from their returned text, so no path-scoped Write is needed. Per-agent `memory:` is off, and no role gets the Agent tool, so agents cannot spawn agents. Critics are read-only.

**Skills.** Interactive skills (plan-eng-review, writing-plans) are not preloaded into headless agents. Short rubrics go in the prompts instead. Reusing superpowers or gstack skills, or `/code-review` / gstack `review` as the PR-critic body, is marked "verify headless in M0".

**Pipeline config.** `pipeline.toml` lists ordered steps: role, inputs, output, critic, cap. Adding a role or critic means a new agent file and a config entry, with no Python change. Split `agentflow.py` into modules when it grows.

## Communication and memory

Agents talk through files, not transcripts. The script hands each agent file paths and stores their output. Each run has a whiteboard in the target repo:

```
<target>/.agentflow/
  config.toml          test_cmd, lint_cmd, ci_check_name, max_parallel=3
  pipeline.toml        steps
  decisions.md         committed; choices and lessons
  runs/<date>-<slug>/  gitignored
    idea.md research.md plan.md arch.md spec.md
    verdicts/ tasks.json cost.jsonl escalation.md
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
| Spec-format fixes (bad `## Tasks` JSON) | 2 per round, before the critic sees the spec |
| Test/lint/CI fix | 3, then one automatic retry with a stronger model |
| PR critic fix | 2 |
| Conflict on merge | resume coder once, then escalate |
| Parallel coders | 3 |

**Escalation (v1).** The script prints a terminal message, rings the bell, and writes `escalation.md` (issue, each side's position, options). Run state is persisted in `tasks.json`, and `agentflow resume <run>` continues after you act. Other tasks keep going.

## Token cost controls

- Default flow is planner + critic; the full team runs only with `--deep`.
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
  - `/code-review low` runs headless and found a planted bug, but costs ~$0.14 (Opus) vs ~$0.02 for af-plan-critic, and returns prose, not a verdict. Decide in M3.
- Done when: `agentflow init` works in a scratch repo, and a critic call returns valid verdict JSON and logs its cost.

**M1: Plan, critic, gate 1.**
- Build: a single planner produces `spec.md` (plan + architecture + `## Tasks` JSON; the script extracts and validates it). Critic loop per the loop rule. Gate 1 in the terminal.
- Done when: one command yields an approvable spec with blocking issues visibly addressed.
- **Done (2026-12-02):** `agentflow run "<idea>"` runs the steps in `pipeline.toml`. A step with `extract_tasks = true` has its Tasks JSON checked in code (shape, unique ids, known deps, no cycles, non-empty tests) and fixed by the planner before any critic call. Output: `spec.md`, `tasks.json`, `verdicts/`, `state.json`, `cost.jsonl`, and `escalation.md` if the cap is hit. Real run, idea → spec → edit → re-check → approve: $0.26.

**M2: One coder, one PR.**
- Build: `af-coder.md`, one branch, the local test/lint loop, one PR to main, CI poll on that PR, escalation and `agentflow resume`.
- Done when: an approved spec becomes one green PR, and red tests never reach "done".
- Test: plant a failing test; the script must loop, retry once with a stronger model, then escalate.

**M3: Parallel coders and PR critic.**
- Build: `tasks.json` with dependencies; up to 3 coders in worktrees in a fixed directory, branches `af/<run>/<task>`. Push `af/<run>` first. Create a task's worktree only after its dependencies merge, branched from the current `af/<run>`. Task PRs go into `af/<run>`. Before merging, update from `af/<run>` and re-run the gate; on conflict, resume the coder once, then escalate. `af-pr-critic.md` runs only after tests and CI pass. Auto-merge per the SHA rule. One final PR to main for you.
- Done when: a 3-task feature ends as one final PR; any merge conflict was either resolved by a coder or escalated, never left for you to find.
- Test: 3 independent tasks; logs show no critic ran while CI was red.

**M4: Full planning team and memory.**
- Build: research, architect and writer agents with whiteboard cross-revision, behind `--deep` (default for new projects); `decisions.md` updates; `agentflow cost <run>`.
- Done when: the same feature on the default flow and with `--deep` shows a clear cost difference, and a second run cites decisions.md.

Deferred: agentbar escalation notifications, direct agent questions, agent teams, SDK orchestrator, per-agent `memory:`.

## Defaults (object if you disagree)

- Run agentflow from a terminal, not inside a Claude session.
- Sonnet coder unless the task is marked `hard` (then Opus).
- Task PRs auto-merge into `af/<run>`; you review one final PR.
- 3 parallel coders.
- Terminal bell on escalation (agentbar notification can come later).
