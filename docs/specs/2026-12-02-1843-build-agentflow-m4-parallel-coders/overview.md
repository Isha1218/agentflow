## Goals

M4 changes how each milestone is coded. Each task in the milestone's task list gets its own coder, worktree, branch and pull request (PR). Up to `max_parallel` coders run at once. A new code critic reviews each task PR before it merges.

| Step for each task | Who |
|---|---|
| Code the task in its own worktree | `af-coder` |
| Local checks: 3 tries, then 1 on Opus | script |
| Push, open a task PR into `af/<run>`, wait for CI | script |
| Review the diff against the task and its spec section | new `af-pr-critic` |
| Merge the latest `af/<run>` into the task, run the gate again | script |
| Merge the task PR, remove the worktree | script |

The gate is the full check: local checks, then CI, then the critic. When it is done, the run works as in M3. One final PR goes from `af/<run>` into the base branch, and its body links every task PR.

If a call hits the Claude usage limit, the run stops as if interrupted. The message says when the limit resets. `agentflow resume` continues the run later.

Non-goals:

- processes or a job queue
- tasks that depend on tasks in other milestones
- `/code-review`, which costs about 7× our critic
- agentflow merging into the base branch

## Architecture

All logic stays in `agentflow.py`. Workers are threads. Coders, checks and `gh` run as subprocesses, so threads are enough.

```mermaid
flowchart LR
    S[Scheduler] --> C[Coder in<br>task worktree]
    C --> G{Checks, CI,<br>critic OK?}
    G -- no --> C
    G -- yes --> Y{Synced with<br>af/run, gate OK?}
    Y -- no --> C
    Y -- yes --> M[Merge task PR]
```

| Part | Change |
|---|---|
| Scheduler | `code_milestone` runs a `ThreadPoolExecutor` with `max_parallel` workers. A task starts once all its deps are merged. `max_parallel = 1` uses the same code. |
| Task worktree | Sibling folder `<repo>-af/<run>--<mid>-<tid>`, on branch `af/<run>--<mid>-<tid>`. It is branched from the current `af/<run>`. `af/<run>` is pushed before the first task PR. |
| Gate | Each task has one 3 + 1 budget for local checks and CI, as in M3. The critic runs only after both pass. It gets 2 rounds, then the script escalates. |
| Sync | One lock lets one task merge at a time. Under the lock, the task merges the latest `af/<run>` and runs the gate again. A merge conflict resumes the coder once, then escalates. |
| Merge | `gh pr merge --match-head-commit <sha>` runs only when CI and the critic both passed that SHA. Then the run worktree pulls `af/<run>`, and the task worktree is removed. |
| `af-pr-critic` | New agent: Sonnet, read-only, `StructuredOutput`. It uses the schema in `schemas/verdict.json`. It gets the diff, the task and its spec section. |
| `af-coder` | Its prompt covers one task, not the whole milestone. It runs in the task's worktree and session. |
| `state.json` | Gains `tasks`, keyed `<mid>-<tid>`. Each holds a status, session, retries, critic rounds, PR URL and the SHA that passed. One lock serializes writes. |
| Stops | Ctrl-C, an escalation or the usage limit stops new tasks. Each running task saves its state. `resume` continues unmerged tasks and skips merged ones. |
| Usage limit | `call()` spots the limit message and raises `UsageLimit` with the reset time. `main` handles it like Ctrl-C. |
| Final PR | `finish()` works as in M3. `pr_body` adds a link to each task PR. |

Tests use `tests/fake_claude.py`, `tests/fake_gh.py` and real `git` in temp repos, as in M3. `fake_gh` learns `pr merge` and the base branch of a PR.

## Milestones

```json
[
  {"id": "m1", "title": "Stop on the usage limit", "done": "When a claude call reports the usage limit, the run saves stopped=interrupted, prints when the limit resets and the resume hint, and exits; agentflow resume continues it; tested with fake_claude"},
  {"id": "m2", "title": "One PR per task, one at a time", "done": "Each task runs in its own worktree on af/<run>--<mid>-<tid>; it gets local checks with its own 3+1 budget, a task PR into af/<run> and CI polling; before merging, the task merges the latest af/<run> and reruns the gate, and a conflict resumes the coder once, then escalates; gh pr merge --match-head-commit merges it; the worktree is removed; state.json tracks each task and resume continues unmerged tasks; the final PR links every task PR"},
  {"id": "m3", "title": "Code critic", "done": "af-pr-critic reviews each task diff against the task and its spec section, only after checks and CI pass; when it says no, the coder fixes and the work goes back through checks, CI and the critic; after 2 rounds it escalates; a merge needs CI and critic passes on the same SHA"},
  {"id": "m4", "title": "Parallel coders", "done": "Up to max_parallel task threads run at once; a task starts only after its deps merge; merges happen one at a time; Ctrl-C, escalation or the usage limit stop new tasks and resume continues them; max_parallel = 1 still passes every test; a real run turns a 3-task milestone into one final PR; README, design.md and project.md describe M4"}
]
```

I only read the repo, and the plan fits current code. `max_parallel = 3` is already in the default config but unused, and `call()` has no usage-limit check yet. The exact usage-limit message and how to read its reset time are left to the m1 spec.