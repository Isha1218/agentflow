# Project: agentflow

## Overview
Personal agentic coding workflow on Claude Code: plan with critic loops, human approval, parallel coders in worktrees, deterministic test/CI gates, PR critics, one final PR to review. M0 (runner) is built; see README.md for the design and milestones.

## Tech Stack
Python 3.11+ stdlib runner around `claude -p --agent`; `gh`; git worktrees; pytest.

## Architecture
See README.md. `agentflow.py` is a generic runner; agent behaviour lives in `agents/af-*.md`, steps in `pipeline.toml`.

## Key Files
- README.md — plan + architecture + M0 findings
- agentflow.py — `init`, `call()` (headless agent call, cost log, --max-turns), pipeline loading
- agents/af-planner.md, agents/af-plan-critic.md — roles
- pipeline.toml — default steps; schemas/verdict.json — critic verdict
- install.sh — symlinks agents to ~/.claude/agents, CLI to ~/.local/bin/agentflow
- tests/ — pytest with a fake `claude`

## How to Run
- `./install.sh` once
- `python3 -m pytest -q tests`
- In a target repo: `agentflow init`, then `echo "<spec>" | agentflow call plan-critic --schema <agentflow>/schemas/verdict.json`
