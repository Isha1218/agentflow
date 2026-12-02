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


# ---------- Phase 1: planning ----------

VERDICT_SCHEMA = HOME / "schemas" / "verdict.json"
TASKS_RE = re.compile(r"^## Tasks\s*$.*?^```json\s*$(.*?)^```", re.MULTILINE | re.DOTALL)


def extract_tasks(spec):
    """Return (tasks, errors) from the spec's '## Tasks' JSON block."""
    m = TASKS_RE.search(spec)
    if not m:
        return None, ["no '## Tasks' section with a ```json block"]
    try:
        tasks = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        return None, [f"Tasks JSON does not parse: {e}"]
    if not isinstance(tasks, list) or not tasks:
        return None, ["Tasks must be a non-empty JSON list"]

    errors = []
    ids = [t.get("id") for t in tasks if isinstance(t, dict)]
    if len(ids) != len(tasks):
        return None, ["every task must be a JSON object"]
    if len(set(ids)) != len(ids):
        errors.append("task ids must be unique")
    for t in tasks:
        tid = t.get("id")
        for key, kind in (("id", str), ("title", str), ("deps", list), ("hard", bool), ("test", str)):
            if not isinstance(t.get(key), kind):
                errors.append(f"task {tid}: '{key}' must be a {kind.__name__}")
        if isinstance(t.get("test"), str) and not t["test"].strip():
            errors.append(f"task {tid}: 'test' is empty")
        for dep in t.get("deps") or []:
            if dep not in ids:
                errors.append(f"task {tid}: unknown dep '{dep}'")
    if not errors and has_cycle(tasks):
        errors.append("task deps contain a cycle")
    return (None, errors) if errors else (tasks, [])


def has_cycle(tasks):
    deps = {t["id"]: t["deps"] for t in tasks}
    state = {}  # id -> "visiting" | "done"

    def visit(tid):
        if state.get(tid) == "visiting":
            return True
        if state.get(tid) == "done":
            return False
        state[tid] = "visiting"
        if any(visit(d) for d in deps[tid]):
            return True
        state[tid] = "done"
        return False

    return any(visit(t) for t in deps)


def section(title, text):
    return f"# {title}\n\n{text.strip()}\n\n"


def write_and_check(step, run_dir, text):
    """Save an author's output; return deterministic-check issues (empty if fine)."""
    (run_dir / step["output"]).write_text(text)
    if not step.get("extract_tasks"):
        return []
    tasks, errors = extract_tasks(text)
    if tasks:
        (run_dir / "tasks.json").write_text(json.dumps(tasks, indent=2))
    return [{"where": "## Tasks", "issue": e, "fix": "fix the Tasks JSON block"} for e in errors]


def revise(step, run_dir, target, issues, note=None):
    idea = (run_dir / "idea.md").read_text()
    prompt = section("Idea", idea) + section("Your previous output", (run_dir / step["output"]).read_text())
    if issues:
        prompt += section("Blocking issues to fix", json.dumps(issues, indent=2))
    if note:
        prompt += section("Change requested by the human", note)
    prompt += "Return the full revised output.\n"
    return write_and_check(step, run_dir, call(step["role"], prompt, run_dir, cwd=target))


def critic_loop(step, run_dir, target, issues, rounds):
    """Loop rule: a round is one critic run; the author revises between rounds.
    Deterministic issues are fixed before the critic sees anything. Returns the last
    blocking list ([] means pass)."""
    idea = (run_dir / "idea.md").read_text()
    for r in range(1, rounds + 1):
        fixes = 0
        while issues and fixes < 2:  # deterministic gate: bad Tasks JSON never reaches the critic
            issues = revise(step, run_dir, target, issues)
            fixes += 1
        if issues:
            return issues
        if not step["critic"]:
            return []
        prompt = section("Idea", idea) + section("Spec to review", (run_dir / step["output"]).read_text())
        verdict = call(step["critic"], prompt, run_dir, schema=VERDICT_SCHEMA, cwd=target)
        (run_dir / "verdicts").mkdir(exist_ok=True)
        n = len(list((run_dir / "verdicts").glob(f"{step['role']}-*.json"))) + 1
        (run_dir / "verdicts" / f"{step['role']}-{n}.json").write_text(json.dumps(verdict, indent=2))
        print(f"  {step['critic']} round {r}: {verdict['verdict']} ({len(verdict['blocking'])} blocking)")
        if verdict["verdict"] == "pass" or not verdict["blocking"]:
            return []
        if r < rounds:
            issues = revise(step, run_dir, target, verdict["blocking"])
        else:
            return verdict["blocking"]


def run_step(step, run_dir, target):
    print(f"step {step['role']} -> {step['output']}")
    prompt = "".join(section(name, (run_dir / name).read_text()) for name in step["inputs"])
    prompt += f"Produce {step['output']} as your final message.\n"
    issues = write_and_check(step, run_dir, call(step["role"], prompt, run_dir, cwd=target))
    return critic_loop(step, run_dir, target, issues, step["cap"])


def escalate(run_dir, step, issues):
    text = f"# Escalation\n\nStep `{step['role']}` still has blocking issues after its loop cap.\n\n"
    for b in issues:
        text += f"- **{b['where']}**: {b['issue']}\n  - fix: {b['fix']}\n"
    (run_dir / "escalation.md").write_text(text)
    print("\a" + text)


def total_cost(run_dir):
    path = run_dir / "cost.jsonl"
    if not path.exists():
        return 0.0
    return sum(json.loads(line)["cost_usd"] for line in path.read_text().splitlines() if line)


def set_status(run_dir, status):
    (run_dir / "state.json").write_text(json.dumps({"status": status}) + "\n")


def gate(step, run_dir, target):
    """Human gate 1. 'edit <note>' revises, then gets one fresh critic round."""
    while True:
        print(f"\nspec: {run_dir / step['output']}")
        tasks_file = run_dir / "tasks.json"
        if tasks_file.exists():
            for t in json.loads(tasks_file.read_text()):
                deps = f" (after {', '.join(t['deps'])})" if t["deps"] else ""
                print(f"  {t['id']}{' [hard]' if t['hard'] else ''}: {t['title'][:90]}{deps}")
        answer = input("approve / edit <note> / abort > ").strip()
        if answer == "approve":
            set_status(run_dir, "approved")
            return "approved"
        if answer == "abort":
            set_status(run_dir, "aborted")
            return "aborted"
        if answer.startswith("edit ") and answer[5:].strip():
            issues = revise(step, run_dir, target, [], note=answer[5:].strip())
            issues = critic_loop(step, run_dir, target, issues, 1)
            if issues:
                escalate(run_dir, step, issues)
        else:
            print("type: approve, edit <what to change>, or abort")


def slugify(text):
    words = re.findall(r"[a-z0-9]+", text.lower())[:5]
    return "-".join(words) or "run"


def run(idea, target):
    af = Path(target) / ".agentflow"
    if not af.exists():
        sys.exit("no .agentflow/ here: run `agentflow init` first")
    run_dir = af / "runs" / f"{datetime.datetime.now():%Y-%m-%d-%H%M}-{slugify(idea)}"
    run_dir.mkdir(parents=True)
    (run_dir / "idea.md").write_text(idea.strip() + "\n")
    set_status(run_dir, "planning")
    print(f"run: {run_dir}")

    steps = load_pipeline(af / "pipeline.toml")
    for step in steps:
        issues = run_step(step, run_dir, target)
        if issues:
            escalate(run_dir, step, issues)
    status = gate(steps[-1], run_dir, target)
    print(f"{status}. run cost so far: ${total_cost(run_dir):.2f}")
    return run_dir, status


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="set up .agentflow/ in the current repo")
    c = sub.add_parser("call", help="run one agent (prompt from stdin)")
    c.add_argument("role")
    c.add_argument("--schema", help="path to a JSON schema for structured output")
    c.add_argument("--run", default=None, help="run directory for cost.jsonl")
    r = sub.add_parser("run", help="plan an idea: planner, critic loop, approval gate")
    r.add_argument("idea")
    args = parser.parse_args(argv)

    if args.cmd == "init":
        print(f"initialized {init(Path.cwd())}")
    elif args.cmd == "call":
        run_dir = args.run or Path.cwd() / ".agentflow" / "runs" / f"{datetime.date.today()}-adhoc"
        try:
            result = call(args.role, sys.stdin.read(), run_dir, args.schema)
        except AgentError as e:
            sys.exit(f"error: {e}")
        print(json.dumps(result, indent=2) if isinstance(result, dict) else result)
    elif args.cmd == "run":
        try:
            run(args.idea, Path.cwd())
        except AgentError as e:
            sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
