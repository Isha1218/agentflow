# agentflow design

The details behind the [README](../README.md). Read the README first.

## The agents

Each agent is one file in `agents/`. Its settings (model, tools, turn limit) live at the top of that file.

| Agent | Model | Can | Gets | Returns |
|---|---|---|---|---|
| planner | Opus | read code | the idea | overview: goals, architecture, milestones |
| spec-writer | Opus | read code | overview, earlier specs, code so far | a spec for one milestone |
| critic | Sonnet | read only | the overview or a spec, labelled so it knows which | yes, or no with a list of problems |
| coder | Sonnet (Opus on the last try) | edit, run commands, in its own worktree | one task and its spec section | commits, plus any decisions it made |
| code critic (`af-pr-critic`) | Sonnet | read only | the diff, the task, its spec section | yes, or no with a list of problems |
| research, architect, writer | Sonnet / Opus | read, search the web | the idea | notes merged into the overview (M5, `--deep` only) |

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
| state | write `state.json`, spec decisions, `escalation.md` or `cost.jsonl` |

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

Each task's coder session id is saved before each call, so even an interrupted coder picks up where it was.

## Retry limits

When a limit is hit, the script beeps, writes `escalation.md`, and waits for you.

| What | Tries |
|---|---|
| Critic says no to the overview or a spec | 2 (3 with `--deep`) |
| Task list is broken JSON | 2 fixes, before the critic sees it |
| Tests, lint, or CI fail | 3, then 1 more with a stronger model, per task |
| Code critic says no | 2 rounds: one fix, then escalate |
| Merge conflict | 1 |
| Coders running at once | `max_parallel`, default 3 |

## Writing quality

Agents tend to write long and dense. Three things push back:

1. **Rules.** Every writing agent gets [writing.md](writing.md) in its prompt.
2. **Script checks**, before any critic reads the text:
   - overview under 500 words; spec under 800 (tables and code don't count)
   - no sentence over 30 words
   - no section over 150 words of prose
3. **The critic says no** if a reader cannot get the point in two minutes, or a term is used before it is explained.

These arrive with the overview and spec writers in M2.

## Files

```
your-repo/.agentflow/
  config.toml      test and lint commands, CI check name, base branch, max_parallel
  pipeline.toml    which agents run, in what order
  decisions.md     choices and lessons, shared across runs
  runs/<date>-<idea>/       not committed
    idea.md  overview.md  milestones.json
    specs/<id>.md  specs/<id>.tasks.json  verdicts/  code/<id>.md
    state.json  cost.jsonl  escalation.md  pr_body*.md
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
| M5 | `--deep` adds research and architecture. A second run uses what the first learned. |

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
