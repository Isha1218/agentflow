# agentflow

You describe a change. agentflow plans it, writes the code, tests it, and hands you a pull request.

You step in twice: to approve the plan, and to merge the result.

**Status:** idea → plan → parallel coders → code critic → one green PR works (M0–M5).

## How it works

**1. Plan** (once)

```mermaid
flowchart LR
    A([Your idea]) --> B[Planner writes<br>an overview]
    B --> C{Critic OK?}
    C -- "no: retry" --> B
    C -- yes --> D[/You approve/]
    classDef you fill:#ffe8a3,stroke:#b58900,color:#000
    class A,D you
```

`--deep` adds a researcher and an architect before the planner.

**2. Build** (for each milestone, in order)

```mermaid
flowchart LR
    E[Spec writer<br>details it] --> F{Critic OK?<br>Overview same?}
    F -- no --> G[/You decide/]
    F -- yes --> H[Coders build<br>the tasks]
    G --> H
    H --> I{Tests, CI,<br>code critic OK?}
    I -- "no: retry" --> H
    I -- yes --> K[Merged]
    classDef you fill:#ffe8a3,stroke:#b58900,color:#000
    class G you
```

**3. Finish:** you review and merge one PR.

Yellow boxes are where you come in.

Up to 3 coders work at once (`max_parallel`). Each task gets its own worktree and PR. Merges happen one at a time.

## Memory

```mermaid
flowchart LR
    M[(decisions.md)] --> W[Planner<br>and coders]
    W --> L[af-lessons]
    L --> M
```

`.agentflow/decisions.md` holds short lessons that carry across runs. After the final CI passes, af-lessons rewrites it on the PR.

## The ideas behind it

- **Code proves it works.** Tests and CI must pass before any AI reviews the code.
- **A script enforces the rules, not an AI.** Retry limits and merge rules live in code, so they never drift.
- **Every PR traces back to a plan.** Overview → milestone spec → PR. Any decision made along the way is written in the spec.

## When it stops for you

| What happened | What you do |
|---|---|
| The overview is ready | approve, edit, or abort |
| A milestone spec would change the overview | approve, edit, or abort |
| Something still fails after its retry limit | you hear a beep; read `escalation.md` |
| All milestones are done | review and merge one PR |

## Try it

```sh
./install.sh                 # once
cd your-repo
agentflow init               # once per repo
agentflow run "add a --version flag"
agentflow run --deep "<idea>"   # research first
agentflow resume <run>       # after a stop, Ctrl-C or usage limit
```

## Milestones

| | What it adds | Status |
|---|---|---|
| M0 | Run one agent headless, log its cost | done |
| M1 | Planner, critic, your approval | done |
| M2 | Overview + a spec per milestone | done |
| M3 | One coder, tests must pass, one PR | done |
| M4 | Coders in parallel, code critic | done |
| M5 | Research and architect agents, memory | done |

## More

- [docs/design.md](docs/design.md): how it works in detail
- [docs/specs/](docs/specs/): the spec for each milestone
- [docs/writing.md](docs/writing.md): the writing rules every agent follows
