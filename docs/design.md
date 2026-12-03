# agentflow design

The details behind the [README](../README.md). Read the README first.

## The agents

Each agent is one file in `agents/`. Its settings (model, tools, turn limit) live at the top of that file.

| Agent | Model | Can | Gets | Returns |
|---|---|---|---|---|
| planner | Opus | read code | the idea | overview: goals, architecture, milestones |
| spec-writer | Opus | read code | overview, earlier specs, code so far | a spec for one milestone |
| critic | Sonnet | read only | the overview, a spec or a notes file, labelled so it knows which | yes, or no with a list of problems |
| coder | Sonnet (Opus on the last try) | edit, run commands, in its own worktree | one task and its spec section | commits, plus any decisions it made |
| code critic (`af-pr-critic`) | Sonnet | read only | the diff, the task, its spec section | yes, or no with a list of problems |
| researcher | Sonnet | read code, search the web | the idea | `research.md` (`--deep` only) |
| architect | Opus | read only | the idea, the research | `architecture.md` (`--deep` only) |
| lessons (`af-lessons`) | Sonnet | read only | `decisions.md`, what this run taught | the new `decisions.md` |

Agents never talk to each other directly. They read and write files in the run folder.

Critics answer in a fixed JSON shape: [schemas/verdict.json](../schemas/verdict.json). Only their list of problems triggers a retry.

## Two levels of planning

```mermaid
flowchart LR
    O[Overview<br>what and in what order] --> S1[Spec: milestone 1<br>exactly how]
    S1 --> C1[Code for milestone 1]
    C1 --> S2[Spec: milestone 2]
    S2 --> C2[Code for milestone 2]
```

A milestone's spec is written just before it is coded, so it can use what earlier milestones found.

`agentflow run --deep <idea>` adds two notes steps before the planner:

```mermaid
flowchart LR
    I[idea.md] --> R[researcher<br>research.md]
    R --> A[architect<br>architecture.md]
    A --> P[planner<br>overview.md]
```

These deep steps are marked `deep = true` in `pipeline.toml`. The critic reviews each notes file. If it passes, the run goes on without asking you.

Every spec has these sections:

| Section | Answers |
|---|---|
| Behavior | What does it do? Show examples. |
| Interfaces | What commands, functions, and files? |
| Edge cases | What can go wrong, and what happens then? |
| Test plan | How do we know it works? |
| Out of scope | What is it not doing? |
| Decisions | What did we choose that the overview did not say? Why? |
| Overview changes | Does this change the approved overview? (`None` = no) |
| Tasks | The work, as a JSON list. Each task names its spec section. |

A spec goes ahead without you if the critic says yes and Overview changes says `None`. Otherwise it waits for you.

If a coder makes a choice the spec did not cover, the script adds it to the spec's Decisions and to the PR. Nothing in a PR should surprise you.

## How code gets merged

Each task gets its own worktree, branch and PR into the feature branch, `af/<run>`.

```mermaid
flowchart LR
    A[Coder writes<br>or fixes code] --> B{Local checks<br>and CI pass?}
    B -- no --> A
    B -- yes --> E{Code critic<br>happy?}
    E -- no --> A
    E -- yes --> S[Sync with<br>af/run]
    S --> F[Merge task PR]
```

- The critic never sees code that fails tests.
- Before each push, a task merges in the latest feature branch. GitHub runs no CI on a PR that conflicts with its base.
- Sync merges the latest `af/<run>` into the task. A new commit means checks, CI and critic run again.
- A merge needs CI and the critic to approve the **same** commit. The script checks this.
- CI must report exactly `pass`. A check that merely exists does not count.
- If CI never reports within 15 minutes, the script stops and asks you.
- Each task has one retry budget for checks and CI. The final PR has its own.

## Parallel tasks

Up to `max_parallel` tasks of a milestone run at once, each in its own thread. A task starts once its deps are merged. Lines a task prints start with its name, like `[m1-t2]`.

Set `max_parallel = 1` if checks share a port or a file.

| Lock | Lets one thread at a time |
|---|---|
| merge | sync and merge a task, or push `af/<run>` |
| git | run a git command from the script |
| state | write `state.json`, spec decisions, `escalation.md`, `escalations.md` or `cost.jsonl` |

## Memory

`.agentflow/decisions.md` holds short lessons that carry across runs. If it has text beyond headings, these prompts include it:

- researcher, architect, planner and spec-writer
- coder, including the one that fixes CI for the final PR
- both critics

Coding happens in worktrees, which lack untracked files. So the script copies an untracked `decisions.md` onto `af/<run>`, commits it, then deletes your original. The final PR brings it back.

Every escalation is also added to the run's `escalations.md`, which keeps them all.

After the final PR's CI passes, the lessons phase runs:

| Step | What happens |
|---|---|
| 1. Draft | `af-lessons` rewrites `decisions.md`. The reply is saved as `lessons.md`. |
| 2. Learn from | The old file, `escalations.md`, verdicts where a critic said no, and coder decisions |
| 3. Check | Writing checks, with a 300-word limit |
| 4. Commit | The new file is committed on `af/<run>` and pushed |
| 5. Wait | CI must pass again, with the usual fix loop |

## Stopping and resuming

`agentflow resume <run>` continues a run that stopped. It skips finished milestones and merged tasks.

The first stop decides how the run ends. No new task starts. Running tasks stop before their next agent call, check run, CI poll or merge.

| First stop | What happens |
|---|---|
| Ctrl-C | The run is saved as interrupted. A second Ctrl-C exits at once. |
| Usage limit | Same, and it prints when the limit resets |
| Escalation | The run is saved as escalated |
| Other error | It prints the error and exits |

After an escalation or usage limit, agent calls already running finish first.

| How it stopped | What resume does |
|---|---|
| Ctrl-C or usage limit | Continues where it was. Retries used so far still count. |
| It escalated | You fix the cause first. Resume then gets a fresh retry budget. |
| You fixed the code yourself | If the checks now pass, no agent is called. |
| It stopped in the lessons phase | A saved `lessons.md` is reused. Resume never calls `af-lessons` twice for one draft. |

Each task's coder session id is saved before each call, so even an interrupted coder picks up where it was.

## Retry limits

When a limit is hit, the script beeps, writes `escalation.md`, and waits for you.

| What | Tries |
|---|---|
| Critic says no to the overview, a spec or notes | 2 (overview: 3 with `--deep`) |
| Task list is broken JSON | 2 fixes, before the critic sees it |
| Notes break a writing check | 2 fixes, before the critic sees them |
| `decisions.md` is over 300 words | 2 fixes, then escalate |
| Tests, lint, or CI fail | 3, then 1 more with a stronger model, per task |
| Code critic says no | 2 rounds: one fix, then escalate |
| Merge conflict | 1 |
| Coders running at once | `max_parallel`, default 3 |

## Writing quality

Agents tend to write long and dense. Three things push back:

1. **Rules.** Every writing agent gets [writing.md](writing.md) in its prompt.
2. **Script checks**, before any critic reads the text:
   - overview under 500 words; spec under 800 (tables and code don't count)
   - notes under 600; `decisions.md` under 300
   - no sentence over 30 words
   - no section over 150 words of prose
3. **The critic says no** if a reader cannot get the point in two minutes, or a term is used before it is explained.

## Files

```
your-repo/.agentflow/
  config.toml      test and lint commands, CI check name, base branch, max_parallel
  pipeline.toml    which agents run, in what order
  decisions.md     lessons shared across runs; committed with the repo, not made by init
  runs/<date>-<idea>/       not committed
    idea.md  research.md  architecture.md  overview.md  milestones.json
    specs/<id>.md  specs/<id>.tasks.json  verdicts/  code/<id>.md
    state.json  cost.jsonl  pr_body*.md
    lessons.md  escalation.md  escalations.md
your-repo-af/<run>/            the run's worktree, on branch af/<run>
your-repo-af/<run>--<task>/    a task's worktree, removed after its merge
your-repo/docs/specs/<run>/    copy of each spec, committed on the branch
```

## Why a Python script runs it

| Option | Problem |
|---|---|
| A skill inside a Claude session | An AI counting its own retries can drift |
| The Agent SDK | More to build, no gain yet |
| **Python calling `claude -p`** | Chosen: rules in code, cost per call, runs on your subscription |

Adding an agent means a new file in `agents/` and a line in `pipeline.toml`. No Python changes.

## Cost

- Every call is logged in `cost.jsonl` with its model and estimated cost.
- Planning a small idea costs about $0.40: overview plus two milestone specs (M2 real run).
- Each milestone spec adds about $0.15.
- Coding: a 2-milestone todo CLI cost $0.98 (M3). A 3-task milestone with parallel coders and the code critic cost $0.88 (M4).
- There is no spending cap. Retry limits stop runaway runs.

## What we learned about Claude Code (M0)

Some agent settings don't work when an agent runs headless:

| Setting | Works? | What we do |
|---|---|---|
| model, tools | yes | use them |
| maxTurns | no | the script passes `--max-turns` instead |
| omitClaudeMd | no | dropped; the project's CLAUDE.md always loads |
| JSON output | only if `StructuredOutput` is in the agent's tools | added to critics |
| permissionMode | no | the script passes `--permission-mode` and `--allowedTools` from the agent file |
| `--session-id` | yes | agentflow picks the coder's session id, so it can always resume it |

Also: `/code-review` works headless but costs about 7× our critic, so we don't use it.

## Milestones in detail

| | Done when |
|---|---|
| M0 | One agent call returns valid JSON and logs its cost. **Done.** |
| M1 | One command turns an idea into a spec you can approve. **Done.** |
| M2 | An approved overview leads to a milestone spec that goes ahead on its own when clean, and stops for you when it changes the overview. Writing checks run. **Done.** |
| M3 | All milestones become one green PR. Failing tests never count as done. Coder decisions land in the spec. `resume` continues a stopped run. **Done.** |
| M4 | A 3-task milestone ends as one PR. Merge conflicts are fixed or escalated, never left for you. **Done.** |
| M5 | `--deep` adds research and architecture. A second run uses what the first learned. **Done.** |

## How we build agentflow

The same way it builds things:

1. agentflow drafts `docs/specs/mN.md` first, on its own repo.
2. If the critic is happy and the overview is unchanged, coding starts. Otherwise you decide.
3. The PR maps each change to a spec section.
4. A decision made while coding goes into the spec, in the same PR.

## Defaults

Tell us if you disagree.

- Run from a terminal, not inside a Claude session.
- Coders use Sonnet, and Opus on the last try.
- Task PRs merge into a feature branch on their own. You review one final PR.
- Up to 3 coders at once.
- A beep when it needs you.
