# agentflow

You describe a change. agentflow plans it, writes the code, tests it, and hands you a pull request.

You step in twice: to approve the plan, and to merge the result.

**Status:** the planning part works (M0, M1). Coding is next.

## How it works

```mermaid
flowchart TD
    A([You give an idea]) --> B[Planner writes an overview]
    B --> C{Critic happy?}
    C -- "no (max 2 tries)" --> B
    C -- yes --> D[/You approve the overview/]
    D --> E[Spec writer details the next milestone]
    E --> F{Critic happy, and<br>overview unchanged?}
    F -- no --> G[/You decide/]
    G --> H
    F -- yes --> H[Coders build the tasks]
    H --> I{Tests and CI pass?}
    I -- "no (max 3 tries)" --> H
    I -- yes --> J{Code critic happy?}
    J -- no --> H
    J -- yes --> K[Merged into the feature branch]
    K --> L{More milestones?}
    L -- yes --> E
    L -- no --> M[/You review one final PR/]
```

Boxes with slanted sides are where you come in.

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
```

## Milestones

| | What it adds | Status |
|---|---|---|
| M0 | Run one agent headless, log its cost | done |
| M1 | Planner, critic, your approval | done |
| M2 | Overview + a spec per milestone | next |
| M3 | One coder, tests must pass, one PR | |
| M4 | Coders in parallel, code critic | |
| M5 | Research and architect agents, memory | |

## More

- [docs/design.md](docs/design.md): how it works in detail
- [docs/specs/](docs/specs/): the spec for each milestone
- [docs/writing.md](docs/writing.md): the writing rules every agent follows
