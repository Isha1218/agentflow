## Goals

M3 turns an approved plan into one pull request. Each milestone gets coded in order and must pass local tests. Then the human merges.

| Step | Who |
|---|---|
| Write the spec for milestone N | spec-writer (from M2), working in the worktree |
| Code milestone N and commit | new `af-coder` |
| Run `test_cmd` and `lint_cmd` | script |
| Repeat for the next milestone | script |
| Push, open one PR, wait for CI | script |
| Merge | human |

What M3 adds:

- **Specs between code.** Each spec is written after the previous milestone's code is committed. The spec-writer reads real code.
- **Retries.** When tests, lint or CI fail, the script resumes the coder with the output. The coder gets 3 tries, then 1 on Opus. Then the script escalates.
- **Coder decisions.** The coder lists choices the spec did not cover. The script adds them to the spec's Decisions section and the PR.
- **One PR to main.** It links the spec section behind each change and lists every decision.
- **Resume.** `agentflow resume <run>` continues an interrupted or escalated run.

Non-goals: parallel coders, a code critic and merge-conflict handling. All three are M4. agentflow never merges to main.

## Architecture

All logic stays in `agentflow.py`. Each milestone runs this loop:

```mermaid
flowchart LR
    S[Spec N,<br>in worktree] --> C[Coder in<br>worktree]
    C --> T{Tests and<br>lint pass?}
    T -- "no: resume" --> C
    T -- yes --> N[Next milestone]
```

After the last milestone, this runs:

```mermaid
flowchart LR
    O[Push, open PR] --> CI{CI check<br>is pass?}
    CI -- no --> C[Resume coder]
    C --> T{Tests and<br>lint pass?}
    T -- no --> C
    T -- yes --> U[Push again] --> CI
    CI -- yes --> H[/You merge/]
    classDef you fill:#ffe8a3,stroke:#b58900,color:#000
    class H you
```

| Part | Change |
|---|---|
| `pipeline.toml` | Adds a coder step with `each = "milestone"`. Consecutive `each` steps run together for each milestone: spec first, then code. |
| `agents/af-coder.md` | New agent. Sonnet, with edit and Bash tools. It gets the spec, its tasks and the overview, and commits as it goes. Its final message ends with a Decisions list. |
| Worktree | Made with `git worktree add` on branch `af/<run>`. It sits in a sibling folder outside the target repo. It is created before the first spec. |
| Working folder | From then on, the spec-writer, plan-critic, coder and `repo_facts` all use the worktree, not the target checkout. |
| `earlier_specs` | Specs for milestones that are already committed lose the "planned, not built" label. |
| `call()` | Coder calls keep their session id, so the script can resume them with `--resume`. They accept `--model` for the Opus try. |
| Checks | `test_cmd` and `lint_cmd` come from `.agentflow/config.toml`. An empty command is skipped. |
| PR | Specs are copied to `docs/specs/<run>/` and committed. The first pass runs `git push` and `gh pr create --base main`. Later fixes only push to the same branch. |
| CI | `gh pr checks` polls the check named `ci_check_name` until it says exactly `pass`. After 15 minutes the script escalates. If `ci_check_name` is empty, local tests are the only gate. |
| Fix budget | The whole CI phase shares one budget of 3 tries plus 1 on Opus. Every CI or local failure during a CI fix uses it. |
| `state.json` | Records the milestone, phase (spec, code, pr, ci), retry count, session id, branch and PR URL. |
| `resume` | A new subcommand. It reads `state.json` and continues from the saved phase. |

**Permissions.** By default, headless agents cannot edit files or run commands. Coder calls pass `--permission-mode acceptEdits` and allow Bash through the agent's tools. Planning agents stay read-only. Two checks show this works:

1. A unit test checks that the coder's command has these flags and that planning commands do not.
2. A smoke run with the real model in a temp repo must create a file, run a command and leave a commit.

If Bash is still blocked headless, m1's spec switches the coder to `bypassPermissions` and records that as a decision. The worktree keeps the coder out of the target repo folder.

Tests use `tests/fake_claude.py` plus fake `git` and `gh` stand-ins. CI never calls a real model.

## Milestones

```json
[
  {"id": "m1", "title": "Code each milestone locally", "done": "After 'ready', the worktree on af/<run> is created outside the repo; the spec-writer, plan-critic, repo_facts and af-coder all run in it, so each spec sees the previous milestone's commits, and committed specs are no longer labelled 'planned, not built'; a failing test_cmd or lint_cmd resumes the coder 3 times, then once on Opus, then escalates; coder decisions are appended to the spec; a unit test and a real smoke run confirm the permission flags"},
  {"id": "m2", "title": "One PR, green CI", "done": "After the last milestone, specs are committed under docs/specs/<run>/, the branch is pushed, and gh pr create runs once; the PR lists spec sections and every decision; CI is polled until ci_check_name is exactly pass, with a 15 minute timeout; a failing check resumes the coder, reruns test_cmd and lint_cmd, and pushes to the same branch only when both pass, with local and CI retries sharing one 3+1 budget per CI failure; an empty ci_check_name skips CI"},
  {"id": "m3", "title": "Resume a run", "done": "state.json records phase, milestone, retries, session id, branch and PR URL; 'agentflow resume <run>' continues an interrupted or escalated run and skips finished milestones; README, design.md and project.md describe M3"}
]
```

## Approved changes

### From spec m1

- Tests use real `git` in temp repos instead of a fake `git`. `gh` is still faked, in m2.
- `pipeline.toml` gets `check = "code"` and `{id}` in `inputs`.
- `state.json` status values change: `ready` now comes before coding, and `specs` is removed.

### From spec m2

- Only the first CI failure starts a 3+1 budget. Later CI failures in the same fix use that budget instead of starting a new one. Reason: a fresh budget per failure would never stop.
- `gh` is faked with `tests/fake_gh.py` and `git` is real, so no fake `git` exists.
- `state.json` gains status values `pr` and `done`.
