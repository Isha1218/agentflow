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

STEP_KEYS = {"role", "output", "inputs", "critic", "cap", "check", "each", "gate"}


class AgentError(Exception):
    pass


def load_pipeline(path):
    with open(path, "rb") as f:
        steps = tomllib.load(f).get("step", [])
    if not steps:
        raise ValueError(f"{path}: no [[step]] entries")
    for i, step in enumerate(steps):
        for key in step:
            if key not in STEP_KEYS:
                raise ValueError(f"unknown key '{key}': delete .agentflow/pipeline.toml and run agentflow init")
        for key in ("role", "output"):
            if key not in step:
                raise ValueError(f"{path}: step {i} is missing '{key}'")
        step.setdefault("inputs", [])
        step.setdefault("critic", None)
        step.setdefault("cap", 2)
        step.setdefault("check", None)
        step.setdefault("each", None)
        step.setdefault("gate", "always")
        if step["check"] not in (None, "overview", "spec"):
            raise ValueError(f"{path}: step {i}: check must be 'overview' or 'spec'")
        if step["each"] not in (None, "milestone"):
            raise ValueError(f"{path}: step {i}: each must be 'milestone'")
        if step["gate"] not in ("always", "auto"):
            raise ValueError(f"{path}: step {i}: gate must be 'always' or 'auto'")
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



# ---------- Document checks ----------

VERDICT_SCHEMA = HOME / "schemas" / "verdict.json"
WRITING_RULES = HOME / "docs" / "writing.md"
MAX_SENTENCE = 30
MAX_SECTION = 150

SPEC_HEADINGS = ["Behavior", "Interfaces", "Edge cases", "Test plan", "Out of scope",
                 "Decisions", "Overview changes", "Tasks"]
CHECKS = {
    "overview": {"json": "Milestones", "headings": ["Goals", "Architecture", "Milestones"], "max_words": 500},
    "spec": {"json": "Tasks", "headings": SPEC_HEADINGS, "max_words": 800},
}


def issue(where, text, fix):
    return {"where": where, "issue": text, "fix": fix}


def strip_non_prose(text):
    """Drop fenced code, table rows and headings; keep prose."""
    text = re.sub(r"^```.*?^```[^\n]*$", "", text, flags=re.MULTILINE | re.DOTALL)
    keep = [l for l in text.splitlines() if not l.lstrip().startswith(("|", "#"))]
    return "\n".join(keep)


def word_count(text):
    return len(re.findall(r"\S+", text))


def writing_issues(text, max_words):
    found = []
    prose = strip_non_prose(text)
    words = word_count(prose)
    if words > max_words:
        found.append(issue("whole document", f"{words} words of prose; the limit is {max_words}",
                           "cut words; move detail into tables or code blocks"))
    for sentence in re.split(r"[.!?](?:\s|$)|\n", prose):
        n = word_count(sentence)
        if n > MAX_SENTENCE:
            found.append(issue("sentence", f"{n} words: '{sentence.strip()[:60]}...'",
                               f"split it; keep sentences under {MAX_SENTENCE} words"))
    for part in re.split(r"^#{2,3} ", text, flags=re.MULTILINE)[1:]:
        title = part.splitlines()[0].strip()
        n = word_count(strip_non_prose(part.split("\n", 1)[1] if "\n" in part else ""))
        if n > MAX_SECTION:
            found.append(issue(f"section '{title}'", f"{n} words of prose; the limit is {MAX_SECTION}",
                               "cut it or turn it into a table"))
    return found


def headings(text):
    return [h.strip() for h in re.findall(r"^## (.+)$", text, re.MULTILINE)]


def extract_json(text, heading):
    """Return (data, error) from the first ```json block under '## <heading>'."""
    m = re.search(rf"^## {re.escape(heading)}\s*$.*?^```json\s*$(.*?)^```", text, re.MULTILINE | re.DOTALL)
    if not m:
        return None, f"no '## {heading}' section with a ```json block"
    try:
        return json.loads(m.group(1)), None
    except json.JSONDecodeError as e:
        return None, f"{heading} JSON does not parse: {e}"


def check_tasks(tasks, sections=None):
    """Errors in a task list. With sections, each task's 'section' must be one of them."""
    if not isinstance(tasks, list) or not tasks:
        return ["Tasks must be a non-empty JSON list"]
    if not all(isinstance(t, dict) for t in tasks):
        return ["every task must be a JSON object"]
    errors = []
    ids = [t.get("id") for t in tasks]
    if len(set(map(str, ids))) != len(ids):
        errors.append("task ids must be unique")
    fields = [("id", str), ("title", str), ("deps", list), ("hard", bool), ("test", str)]
    if sections is not None:
        fields.append(("section", str))
    for t in tasks:
        tid = t.get("id")
        for key, kind in fields:
            if not isinstance(t.get(key), kind):
                errors.append(f"task {tid}: '{key}' must be a {kind.__name__}")
        if isinstance(t.get("test"), str) and not t["test"].strip():
            errors.append(f"task {tid}: 'test' is empty")
        for dep in t.get("deps") or []:
            if dep not in ids:
                errors.append(f"task {tid}: unknown dep '{dep}'")
        if sections is not None and isinstance(t.get("section"), str) and t["section"] not in sections:
            errors.append(f"task {tid}: section '{t['section']}' is not a heading in this spec")
    if not errors and has_cycle(tasks):
        errors.append("task deps contain a cycle")
    return errors


def extract_tasks(text, sections=None):
    """Return (tasks, errors) from a '## Tasks' JSON block."""
    tasks, err = extract_json(text, "Tasks")
    if err:
        return None, [err]
    errors = check_tasks(tasks, sections)
    return (None, errors) if errors else (tasks, [])


def check_milestones(ms):
    if not isinstance(ms, list) or not ms:
        return ["Milestones must be a non-empty JSON list"]
    if not all(isinstance(m, dict) for m in ms):
        return ["every milestone must be a JSON object"]
    errors = []
    ids = [m.get("id") for m in ms]
    if len(set(map(str, ids))) != len(ids):
        errors.append("milestone ids must be unique")
    for m in ms:
        for key in ("id", "title", "done"):
            if not isinstance(m.get(key), str) or not m[key].strip():
                errors.append(f"milestone {m.get('id')}: '{key}' must be a non-empty string")
    return errors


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


def overview_changes(text):
    """None if the spec's '## Overview changes' says None; otherwise its text."""
    m = re.search(r"^## Overview changes\s*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    body = m.group(1).strip() if m else ""
    if body.strip(" .`*").lower() == "none":
        return None
    return body or "(missing Overview changes section)"


# ---------- Phase 1: planning ----------
# A job is one document to write: {"step": step, "out": "specs/m1.md", "milestone": {...} or None}.

def section(title, text):
    return f"# {title}\n\n{text.strip()}\n\n"


def new_run_dir(af, idea):
    base = af / "runs" / f"{datetime.datetime.now():%Y-%m-%d-%H%M}-{slugify(idea)}"
    run_dir, n = base, 2
    while run_dir.exists():
        run_dir = base.with_name(f"{base.name}-{n}")
        n += 1
    run_dir.mkdir(parents=True)
    return run_dir


def ask(prompt):
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("abort (no input)")
        return "abort"


def repo_facts(target):
    files = []
    for root, dirs, names in os.walk(target):
        dirs[:] = [d for d in dirs if d not in (".git", ".agentflow")]
        files += [os.path.relpath(os.path.join(root, n), target) for n in names]
    if not files:
        return section("Repo: empty", "No code exists yet.")
    top = sorted({f.split(os.sep)[0] for f in files})
    return section("Repo", f"{len(files)} files. Top level: {', '.join(top[:30])}")


def earlier_specs(job, run_dir):
    if not job["milestone"]:
        return ""
    ms = json.loads((run_dir / "milestones.json").read_text())
    text = ""
    for m in ms:
        if m["id"] == job["milestone"]["id"]:
            break
        path = run_dir / "specs" / f"{m['id']}.md"
        if path.exists():
            text += f"## Spec {m['id']}\n\n{path.read_text().strip()}\n\n"
    return section("Earlier specs (planned, not built)", text) if text else ""


def context(job, run_dir, target):
    """What both the author and the critic see."""
    text = "".join(section(name, (run_dir / name).read_text()) for name in job["step"]["inputs"])
    text += earlier_specs(job, run_dir)
    if job["milestone"]:
        text += section("Milestone", json.dumps(job["milestone"]))
    return text + repo_facts(target)


def writing_rules():
    return section("Writing rules", WRITING_RULES.read_text()) if WRITING_RULES.exists() else ""


def critic_label(job):
    if job["milestone"]:
        return f"# Spec to review: {job['milestone']['id']}"
    return "# Overview to review"


def write_and_check(job, run_dir, text):
    """Save an author's output; return script-check issues (empty if fine)."""
    out = run_dir / job["out"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    kind = job["step"]["check"]
    if not kind:
        return []
    rules = CHECKS[kind]
    found = [issue(f"## {h}", f"missing required heading '## {h}'", f"add a '## {h}' section")
             for h in rules["headings"] if h not in headings(text)]
    data, err = extract_json(text, rules["json"])
    errors = [err] if err else []
    if not err:
        if kind == "overview":
            errors = check_milestones(data)
        else:
            errors = check_tasks(data, [h for h in headings(text) if h != "Tasks"])
    found += [issue(f"## {rules['json']}", e, f"fix the {rules['json']} JSON block") for e in errors]
    found += writing_issues(text, rules["max_words"])

    if kind == "overview":
        path = run_dir / "milestones.json"
        if errors or err:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(data, indent=2))
    elif not errors and not err:
        out.with_name(out.stem + ".tasks.json").write_text(json.dumps(data, indent=2))
    return found


def author_prompt(job, run_dir, target):
    return context(job, run_dir, target) + writing_rules()


def revise(job, run_dir, target, issues, note=None):
    prompt = author_prompt(job, run_dir, target)
    prompt += section("Your previous output", (run_dir / job["out"]).read_text())
    if issues:
        prompt += section("Blocking issues to fix", json.dumps(issues, indent=2))
    if note:
        prompt += section("Change requested by the human", note)
    prompt += "Return the full revised output.\n"
    return write_and_check(job, run_dir, call(job["step"]["role"], prompt, run_dir, cwd=target))


def verdict_path(job, run_dir):
    vdir = run_dir / "verdicts"
    vdir.mkdir(exist_ok=True)
    prefix = job["step"]["role"] + (f"-{job['milestone']['id']}" if job["milestone"] else "")
    n = len(list(vdir.glob(f"{prefix}-[0-9]*.json"))) + 1
    return vdir / f"{prefix}-{n}.json"


def critic_loop(job, run_dir, target, issues, rounds):
    """Loop rule: a round is one critic run; the author revises between rounds.
    Script-check issues are fixed (max 2) before the critic sees anything.
    Returns the last blocking list ([] means pass)."""
    step = job["step"]
    for r in range(1, rounds + 1):
        fixes = 0
        while issues and fixes < 2:
            issues = revise(job, run_dir, target, issues)
            fixes += 1
        if issues:
            return issues
        if not step["critic"]:
            return []
        prompt = context(job, run_dir, target) + critic_label(job) + "\n\n" + (run_dir / job["out"]).read_text()
        verdict = call(step["critic"], prompt, run_dir, schema=VERDICT_SCHEMA, cwd=target)
        verdict_path(job, run_dir).write_text(json.dumps(verdict, indent=2))
        print(f"  {step['critic']} round {r}: {verdict['verdict']} ({len(verdict['blocking'])} blocking)")
        if verdict["verdict"] == "pass" or not verdict["blocking"]:
            return []
        if r < rounds:
            issues = revise(job, run_dir, target, verdict["blocking"])
        else:
            return verdict["blocking"]


def run_step(job, run_dir, target):
    print(f"step {job['step']['role']} -> {job['out']}")
    prompt = author_prompt(job, run_dir, target) + f"Produce {job['out']} as your final message.\n"
    issues = write_and_check(job, run_dir, call(job["step"]["role"], prompt, run_dir, cwd=target))
    return critic_loop(job, run_dir, target, issues, job["step"]["cap"])


def escalate(run_dir, job, issues):
    text = f"# Escalation\n\n`{job['out']}` still has blocking issues after its retry limit.\n\n"
    for b in issues:
        text += f"- **{b['where']}**: {b['issue']}\n  - fix: {b['fix']}\n"
    (run_dir / "escalation.md").write_text(text)
    print("\a" + text)


def total_cost(run_dir):
    path = run_dir / "cost.jsonl"
    if not path.exists():
        return 0.0
    return sum(json.loads(line)["cost_usd"] for line in path.read_text().splitlines() if line)


def set_status(run_dir, status=None, spec=None):
    """Merge into state.json. spec=(id, "auto" | "approved")."""
    path = run_dir / "state.json"
    state = json.loads(path.read_text()) if path.exists() else {"status": None, "specs": {}}
    if status:
        state["status"] = status
    if spec:
        state["specs"][spec[0]] = spec[1]
    path.write_text(json.dumps(state) + "\n")


def show(job, run_dir):
    print(f"\n{'spec ' + job['milestone']['id'] if job['milestone'] else 'overview'}: {run_dir / job['out']}")
    if job["milestone"]:
        path = (run_dir / job["out"]).with_name(Path(job["out"]).stem + ".tasks.json")
        for t in json.loads(path.read_text()) if path.exists() else []:
            deps = f" (after {', '.join(t['deps'])})" if t["deps"] else ""
            print(f"  {t['id']}{' [hard]' if t['hard'] else ''}: {t['title'][:90]}{deps}")
    elif (run_dir / "milestones.json").exists():
        for m in json.loads((run_dir / "milestones.json").read_text()):
            print(f"  {m['id']}: {m['title'][:90]}")


def add_approved_change(run_dir, job, change):
    path = run_dir / "overview.md"
    text = path.read_text().rstrip() + "\n"
    if "## Approved changes" not in text:
        text += "\n## Approved changes\n"
    path.write_text(text + f"\n### From spec {job['milestone']['id']}\n\n{change.strip()}\n")


def gate(job, run_dir, target, reasons=()):
    """Overview gate or spec gate. 'edit <note>' revises, then gets one fresh critic round."""
    for r in reasons:
        print(f"  why: {r}")
    while True:
        show(job, run_dir)
        answer = ask("approve / edit <note> / abort > ")
        if answer == "approve":
            if not job["milestone"] and not (run_dir / "milestones.json").exists():
                _, err = extract_json((run_dir / job["out"]).read_text(), "Milestones")
                print(f"cannot approve: milestones are invalid ({err or 'see escalation.md'}). Use edit <note> or abort.")
                continue
            if job["milestone"]:
                change = overview_changes((run_dir / job["out"]).read_text())
                if change:
                    add_approved_change(run_dir, job, change)
            return "approved"
        if answer == "abort":
            return "aborted"
        if answer.startswith("edit ") and answer[5:].strip():
            issues = revise(job, run_dir, target, [], note=answer[5:].strip())
            issues = critic_loop(job, run_dir, target, issues, 1)
            if issues:
                escalate(run_dir, job, issues)
        else:
            print("type: approve, edit <what to change>, or abort")


def run_milestones(step, run_dir, target):
    ms = json.loads((run_dir / "milestones.json").read_text())
    for m in ms:
        job = {"step": step, "out": step["output"].format(id=m["id"]), "milestone": m}
        issues = run_step(job, run_dir, target)
        reasons = []
        if issues:
            escalate(run_dir, job, issues)
            reasons.append("the critic still says no (see escalation.md)")
        change = overview_changes((run_dir / job["out"]).read_text())
        if change:
            reasons.append(f'changes the overview: "{change.splitlines()[0][:100]}"')
        if step["gate"] == "auto" and not reasons:
            print(f"spec {m['id']}: critic OK, no overview changes. Going ahead.")
            set_status(run_dir, spec=(m["id"], "auto"))
            continue
        if gate(job, run_dir, target, reasons) == "aborted":
            return "aborted"
        set_status(run_dir, spec=(m["id"], "approved"))
    return "done"


def slugify(text):
    words = re.findall(r"[a-z0-9]+", text.lower())[:5]
    return "-".join(words) or "run"


def run(idea, target):
    af = Path(target) / ".agentflow"
    if not af.exists():
        sys.exit("no .agentflow/ here: run `agentflow init` first")
    steps = load_pipeline(af / "pipeline.toml")
    run_dir = new_run_dir(af, idea)
    (run_dir / "idea.md").write_text(idea.strip() + "\n")
    set_status(run_dir, "planning")
    print(f"run: {run_dir}")

    for step in steps:
        if step["each"] == "milestone":
            result = run_milestones(step, run_dir, target)
        else:
            job = {"step": step, "out": step["output"], "milestone": None}
            issues = run_step(job, run_dir, target)
            if issues:
                escalate(run_dir, job, issues)
            result = "done"
            if step["gate"] == "always" or issues:
                result = gate(job, run_dir, target)
            if result != "aborted":
                set_status(run_dir, "specs")
        if result == "aborted":
            set_status(run_dir, "aborted")
            print(f"aborted. run cost so far: ${total_cost(run_dir):.2f}")
            return run_dir, "aborted"
    set_status(run_dir, "ready")
    print(f"ready. run cost so far: ${total_cost(run_dir):.2f}")
    return run_dir, "ready"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="set up .agentflow/ in the current repo")
    c = sub.add_parser("call", help="run one agent (prompt from stdin)")
    c.add_argument("role")
    c.add_argument("--schema", help="path to a JSON schema for structured output")
    c.add_argument("--run", default=None, help="run directory for cost.jsonl")
    r = sub.add_parser("run", help="plan an idea: overview, then a spec per milestone")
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
