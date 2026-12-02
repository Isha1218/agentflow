# Project: agentflow

## Overview
Personal agentic coding workflow on Claude Code: plan with critic loops, human approval, parallel coders in worktrees, deterministic test/CI gates, PR critics, one final PR to review. M0–M3 are built: overview → approval → per milestone a spec then code in a worktree (tests must pass) → one PR with green CI; `resume` continues stopped runs; see README.md for the design and milestones.

## Tech Stack
Python 3.11+ stdlib runner around `claude -p --agent`; `gh`; git worktrees; pytest.

## Architecture
See docs/design.md. `agentflow.py` is a generic runner; agent behaviour lives in `agents/af-*.md`, steps in `pipeline.toml`.

## Key Files
- README.md — one-page overview with diagram
- docs/design.md — detailed design, M0 findings, milestone done-criteria
- docs/writing.md — writing rules for every doc and writing agent
- docs/specs/mN.md, docs/specs/m3/ — per-milestone specs
- agentflow.py — `init`, `call()` (headless agent call, cost log, --max-turns), pipeline loading, document checks, planning (`run_step`, `gate`), coding (`code_milestone`, `fix_loop`), PR/CI (`finish`, `wait_ci`), `run`/`resume`
- agents/af-planner.md, af-spec-writer.md, af-plan-critic.md, af-coder.md — roles
- pipeline.toml — default steps; schemas/verdict.json — critic verdict
- install.sh — symlinks agents to ~/.claude/agents, CLI to ~/.local/bin/agentflow
- tests/ — pytest; fake `claude` and fake `gh` (tests/fake_gh.py), real git in temp repos; `AGENTFLOW_SMOKE=1` runs a real coder call
- .github/workflows/test.yml — CI, job `pytest`

## How to Run
- `./install.sh` once
- `python3 -m pytest -q tests`
- In a target repo: `agentflow init`, then `agentflow run "<idea>"`; or a single agent: `echo "<spec>" | agentflow call plan-critic --schema <agentflow>/schemas/verdict.json`
