#!/usr/bin/env python3
"""agentflow: a generic runner that calls Claude Code agents headlessly."""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

HOME = Path(__file__).resolve().parent
NO_HOOKS = '{"disableAllHooks": true}'

DEFAULT_CONFIG = """\
test_cmd = ""
lint_cmd = ""
ci_check_name = "pytest"
max_parallel = 3
"""


class AgentError(Exception):
    pass


def load_pipeline(path):
    with open(path, "rb") as f:
        steps = tomllib.load(f).get("step", [])
    if not steps:
        raise ValueError(f"{path}: no [[step]] entries")
    for i, step in enumerate(steps):
        for key in ("role", "output"):
            if key not in step:
                raise ValueError(f"{path}: step {i} is missing '{key}'")
        step.setdefault("inputs", [])
        step.setdefault("critic", None)
        step.setdefault("cap", 2)
    return steps


def max_turns(role):
    """maxTurns from agents/af-<role>.md. Headless --agent ignores it, so we pass --max-turns."""
    path = HOME / "agents" / f"af-{role}.md"
    if not path.exists():
        return None
    m = re.search(r"^maxTurns:\s*(\d+)\s*$", path.read_text(), re.MULTILINE)
    return int(m.group(1)) if m else None


def init(target):
    af = Path(target) / ".agentflow"
    (af / "runs").mkdir(parents=True, exist_ok=True)
    files = {
        "config.toml": DEFAULT_CONFIG,
        "pipeline.toml": (HOME / "pipeline.toml").read_text(),
        "decisions.md": "# Decisions\n",
        ".gitignore": "runs/\n",
    }
    for name, text in files.items():
        path = af / name
        if not path.exists():
            path.write_text(text)
    return af


def call(role, prompt, run_dir, schema=None, cwd=None):
    """Run agent af-<role> on prompt. Returns text, or a dict when schema is given."""
    cmd = [
        os.environ.get("AGENTFLOW_CLAUDE", "claude"),
        "-p", "--agent", f"af-{role}",
        "--output-format", "json",
        "--settings", NO_HOOKS,
        "--no-session-persistence",
    ]
    turns = max_turns(role)
    if turns:
        cmd += ["--max-turns", str(turns)]
    if schema:
        cmd += ["--json-schema", Path(schema).read_text()]
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AgentError(f"af-{role}: no JSON output (exit {proc.returncode}): {proc.stderr.strip()[:500]}")

    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "role": role,
        "cost_usd": out.get("total_cost_usd", 0),
        "models": list(out.get("modelUsage", {})),
        "turns": out.get("num_turns"),
        "subtype": out.get("subtype"),
        "session_id": out.get("session_id"),
    }
    with open(run_dir / "cost.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")

    if out.get("is_error") or out.get("subtype") != "success":
        raise AgentError(f"af-{role}: {out.get('subtype')}: {str(out.get('result'))[:500]}")
    if schema:
        if out.get("structured_output") is None:
            raise AgentError(f"af-{role}: no structured output")
        return out["structured_output"]
    return out.get("result", "")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="set up .agentflow/ in the current repo")
    c = sub.add_parser("call", help="run one agent (prompt from stdin)")
    c.add_argument("role")
    c.add_argument("--schema", help="path to a JSON schema for structured output")
    c.add_argument("--run", default=None, help="run directory for cost.jsonl")
    args = parser.parse_args(argv)

    if args.cmd == "init":
        print(f"initialized {init(Path.cwd())}")
    elif args.cmd == "call":
        run = args.run or Path.cwd() / ".agentflow" / "runs" / f"{datetime.date.today()}-adhoc"
        try:
            result = call(args.role, sys.stdin.read(), run, args.schema)
        except AgentError as e:
            sys.exit(f"error: {e}")
        print(json.dumps(result, indent=2) if isinstance(result, dict) else result)


if __name__ == "__main__":
    main()
