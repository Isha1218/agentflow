# Project: agentflow

## Overview
Personal agentic coding workflow on Claude Code: plan with critic loops, human approval, parallel coders in worktrees, deterministic test/CI gates, PR critics, one final PR to review. M0–M4 are built. A run goes: overview, your approval, then a spec and code per milestone. Up to `max_parallel` tasks run at once, each with its own worktree and PR. Checks, CI and a code critic gate each merge. The run ends as one green PR. `resume` continues stopped runs. M5 (research, memory) is next.

## Tech Stack
Python 3.11+ stdlib runner around `claude -p --agent`; `gh`; git worktrees; pytest + pytest-xdist.

## Architecture
See docs/design.md. `agentflow.py` is a generic runner; agent behaviour lives in `agents/af-*.md`, steps in `pipeline.toml`.

## Key Files
- README.md — one-page overview
- docs/design.md — design, M0 findings, done-criteria
- docs/writing.md — writing rules for every doc and writing agent
- docs/specs/mN.md, docs/specs/m3/ — per-milestone specs
- agentflow.py — the whole runner:
  - agents and documents: `init`, `call()` (headless call, cost log, --max-turns), pipeline loading, document checks
  - planning: `run_step`, `gate`
  - tasks: `run_task`, `task_gate`, `sync_task`, `merge_task`
  - threads and stops: `code_milestone`, `run_tasks`, locks, `stop_all`, `checkpoint`
  - end of run: `finish`, `wait_ci`, `run`, `resume`
- agents/af-planner.md, af-spec-writer.md, af-plan-critic.md, af-coder.md, af-pr-critic.md — roles
- pipeline.toml — default steps; schemas/verdict.json — critic verdict
- install.sh — symlinks agents to ~/.claude/agents, CLI to ~/.local/bin/agentflow
- tests/ — pytest with a fake `claude`, a fake `gh` (tests/fake_gh.py) and real git in temp repos
  - run tests use `max_parallel` 1 and 3; test_parallel.py covers stops
  - `AGENTFLOW_SMOKE=1` runs a real coder call
- .github/workflows/test.yml — CI, job `pytest`

## How to Run
- `./install.sh` once
- `python3 -m pytest -q -n auto tests` (needs `pip install pytest-xdist`; about 1 minute)
- In a target repo: `agentflow init`, then `agentflow run "<idea>"`; or a single agent: `echo "<spec>" | agentflow call plan-critic --schema <agentflow>/schemas/verdict.json`
