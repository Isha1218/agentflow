## Goals

M5 adds deep planning and memory, so agentflow plans better.

1. **Deep planning.** `agentflow run --deep <idea>` adds two notes steps before the planner. af-researcher writes `research.md`. It covers prior art, libraries and pitfalls, with links. af-architect writes `architecture.md` from the idea, the research and the repo. The planner reads both files.
2. **Memory.** `.agentflow/decisions.md` holds short lessons that carry across runs. Agents read it. When a run ends, af-lessons rewrites it.
3. **Docs.** README, design.md and project.md describe M5.

Non-goals:
- No new modules. All logic stays in `agentflow.py`.
- Runs without `--deep` work as before, except for memory.
- Coders never start real agentflow runs. The human does two real runs after the PR is built.

## Architecture

```mermaid
flowchart LR
    I[idea.md] --> R[researcher]
    R --> A[architect]
    A --> P[planner]
    D[decisions.md] --> P
    P --> S[specs and code]
    S --> L[af-lessons]
    L --> D
```

| Piece | Where | Change |
|---|---|---|
| Deep steps | `pipeline.toml` | Two steps with `deep = true`, `gate = "auto"`, `check = "notes"` |
| New agents | `agents/af-researcher.md`, `af-architect.md`, `af-lessons.md` | Models and tools as the idea says |
| Notes review | `agents/af-plan-critic.md` | Label `# Notes to review: <file>` with its own short rules |
| `load_pipeline` | `agentflow.py` | Accepts `deep` and `check = "notes"` |
| `write_and_check` | `agentflow.py` | Runs the writing checks for check kind `notes`, with 2 fixes before the critic |
| `plan_and_code` | `agentflow.py` | Skips deep steps without `--deep`. With it, the overview critic cap is 3 |
| `context()` | `agentflow.py` | Skips missing inputs. Adds `decisions.md` when it has text |
| `critic_label()` | `agentflow.py` | Returns the notes label for check kind `notes` |
| `gate()` | `agentflow.py` | Requires `milestones.json` only for check `overview` |
| `state.json` | `agentflow.py` | Records `deep` |
| `init` | `agentflow.py` | No longer writes an empty `decisions.md` |
| `make_worktree` | `agentflow.py` | Copies an untracked `decisions.md` that has text, commits it on `af/<run>`, then deletes the original |
| `escalate()` | `agentflow.py` | Also appends to `<run>/escalations.md` |
| `finish()` | `agentflow.py` | Adds `decisions.md` from the run worktree to the CI-fix coder prompt. Runs the lessons phase after the final CI passes |

Most prompts go through `context()`, so the planner, spec-writer, coder and both critics get `decisions.md`. The one exception is the CI-fix coder prompt in `finish()`, which is built by hand. It adds `decisions.md` itself.

**Lessons phase steps**

| Step | What happens |
|---|---|
| 1 | Call af-lessons once and save its reply. On resume, reuse the saved reply. |
| 2 | Inputs: `decisions.md`, `escalations.md`, verdicts where a critic said no, coder decisions |
| 3 | Check the 300-word limit and writing rules. Allow 2 fixes, then escalate. |
| 4 | Commit on `af/<run>`, push, wait for CI with the usual fix loop |

Tests use the fakes already in `tests/`. They stand in for Claude and the GitHub CLI.

## Milestones

```json
[
  {"id": "m1", "title": "Deep planning: --deep, researcher and architect steps, notes check and critic label", "done": "With fakes, run --deep writes research.md and architecture.md; a notes file that breaks a writing rule is sent back for a fix before the critic sees it; both pass the notes critic; the planner prompt includes them; the overview cap is 3; state.json has deep; a run without --deep makes the same calls as before"},
  {"id": "m2", "title": "Memory inputs: decisions.md in prompts, worktree copy, escalations.md", "done": "Tests show decisions.md with text reaches planner, spec-writer, coder, both critics and the finish() CI-fix coder; an empty or missing one adds nothing; an untracked one is committed on af/<run> before the original is deleted; init no longer creates it; every escalation appends to escalations.md"},
  {"id": "m3", "title": "Lessons phase after the final CI passes", "done": "With fakes, af-lessons rewrites decisions.md; a file over 300 words gets 2 fixes, then escalates; the result is committed, pushed and CI passes again; resume during lessons never calls af-lessons twice"},
  {"id": "m4", "title": "Docs for M5", "done": "README, docs/design.md and project.md describe --deep and memory, and pass the script's writing checks"}
]
```