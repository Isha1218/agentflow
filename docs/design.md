# agentflow design

The details behind the [README](../README.md). Read the README first.

## The agents

Each agent is one file in `agents/`. Its settings (model, tools, turn limit) live at the top of that file.

| Agent | Model | Can | Gets | Returns |
|---|---|---|---|---|
| planner | Opus | read code | the idea | overview: goals, architecture, milestones |
| spec-writer | Opus | read code | overview, earlier specs, code so far | a spec for one milestone |
| critic | Sonnet | read only | the overview or a spec, labelled so it knows which | yes, or no with a list of problems |
| coder | Sonnet (Opus on the last try) | edit, run commands, in its own worktree | the milestone's spec and tasks | commits, plus any decisions it made |
| code critic | Sonnet | read, see the diff | the diff, the task, its spec | yes, or no with a list of problems |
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

```mermaid
flowchart LR
    A[Coder writes<br>or fixes code] --> B{Local tests<br>and lint pass?}
    B -- no --> A
    B -- yes --> C[Push and open PR]
    C --> D{CI passes?}
    D -- no --> A
    D -- yes --> E{Code critic happy?}
    E -- no --> A
    E -- yes --> F[Merge into feature branch]
```

- The critic never sees code that fails tests.
- A merge needs CI and the critic to approve the **same** commit. The script checks this.
- CI must report exactly `pass`. A check that merely exists does not count.
- If CI never reports within 15 minutes, the script stops and asks you.
- The whole CI phase shares one retry budget, so CI can never loop forever.

Branch names, worktree order, and how `resume` works are decided in each milestone's spec.

## Stopping and resuming

`agentflow resume <run>` continues a run that stopped. It skips finished milestones.

| How it stopped | What resume does |
|---|---|
| You pressed Ctrl-C | Continues where it was. Retries used so far still count. |
| It escalated | You fix the cause first. Resume then gets a fresh retry budget. |
| You fixed the code yourself | If the checks now pass, no agent is called. |

The coder's session id is saved before each call, so even an interrupted coder picks up where it was.

## Retry limits

When a limit is hit, the script beeps, writes `escalation.md`, and waits for you.

| What | Tries |
|---|---|
| Critic says no to the overview or a spec | 2 (3 with `--deep`) |
| Task list is broken JSON | 2 fixes, before the critic sees it |
| Tests, lint, or CI fail | 3, then 1 more with a stronger model |
| Code critic says no | 2 |
| Merge conflict | 1 |
| Coders running at once | 3 |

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
  config.toml      test command, lint command, CI check name, base branch
  pipeline.toml    which agents run, in what order
  decisions.md     choices and lessons, shared across runs
  runs/<date>-<idea>/       not committed
    idea.md  overview.md  milestones.json
    specs/<id>.md  specs/<id>.tasks.json  verdicts/  code/<id>.md
    state.json  cost.jsonl  escalation.md  pr_body.md
your-repo-af/<run>/            the worktree, on branch af/<run>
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

Also: `/code-review` works headless but costs about 7× our critic. We decide on it in M4.

## Milestones in detail

| | Done when |
|---|---|
| M0 | One agent call returns valid JSON and logs its cost. **Done.** |
| M1 | One command turns an idea into a spec you can approve. **Done.** |
| M2 | An approved overview leads to a milestone spec that goes ahead on its own when clean, and stops for you when it changes the overview. Writing checks run. **Done.** |
| M3 | All milestones become one green PR. Failing tests never count as done. Coder decisions land in the spec. `resume` continues a stopped run. **Done.** |
| M4 | A 3-task milestone ends as one PR. Merge conflicts are fixed or escalated, never left for you. |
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
- Coders use Sonnet unless a task is marked hard.
- Task PRs merge into a feature branch on their own. You review one final PR.
- Up to 3 coders at once.
- A beep when it needs you.
