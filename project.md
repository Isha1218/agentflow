# Project: agentflow

## Overview
Personal agentic coding workflow on Claude Code: plan with critic loops, human approval, parallel coders in worktrees, deterministic test/CI gates, PR critics, one final PR to review. M0–M2 are built: overview → approval → a spec per milestone (auto unless the critic objects or the overview changes); see README.md for the design and milestones.

## Tech Stack
Python 3.11+ stdlib runner around `claude -p --agent`; `gh`; git worktrees; pytest.

## Architecture
See docs/design.md. `agentflow.py` is a generic runner; agent behaviour lives in `agents/af-*.md`, steps in `pipeline.toml`.

## Key Files
- README.md — one-page overview with diagram
- docs/design.md — detailed design, M0 findings, milestone done-criteria
- docs/writing.md — writing rules for every doc and writing agent
- docs/specs/mN.md — per-milestone specs
- agentflow.py — `init`, `call()` (headless agent call, cost log, --max-turns), pipeline loading, document checks (headings, JSON, writing limits), `run` (overview, spec per milestone, gates, escalation)
- agents/af-planner.md, af-spec-writer.md, af-plan-critic.md — roles
- pipeline.toml — default steps; schemas/verdict.json — critic verdict
- install.sh — symlinks agents to ~/.claude/agents, CLI to ~/.local/bin/agentflow
- tests/ — pytest; fake `claude` binary (runner) and scripted `call()` (planning loop)
- .github/workflows/test.yml — CI, job `pytest`

## How to Run
- `./install.sh` once
- `python3 -m pytest -q tests`
- In a target repo: `agentflow init`, then `agentflow run "<idea>"`; or a single agent: `echo "<spec>" | agentflow call plan-critic --schema <agentflow>/schemas/verdict.json`
