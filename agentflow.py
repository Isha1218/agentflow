#!/usr/bin/env python3
"""agentflow: a generic runner that calls Claude Code agents headlessly."""

import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import uuid

# Coders and checks run in the worktree, and leftover files get committed.
# Without this, Python caches (__pycache__/*.pyc) end up in the PR.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

HOME = Path(__file__).resolve().parent
NO_HOOKS = '{"disableAllHooks": true}'

DEFAULT_CONFIG = """\
test_cmd = ""
lint_cmd = ""
ci_check_name = "pytest"
base_branch = "main"
max_parallel = 3
"""

STEP_KEYS = {"role", "output", "inputs", "critic", "cap", "check", "each", "gate", "deep"}

# Task threads share the run folder and the git repo.
STATE_LOCK = threading.RLock()  # state.json, spec decisions, escalation(s).md, cost.jsonl
GIT_LOCK = threading.Lock()     # every git command the script runs
MERGE_LOCK = threading.RLock()  # one task at a time syncs and merges, or pushes af/<run>


class AgentError(Exception):
    def __init__(self, message, subtype=None):
        super().__init__(message)
        self.subtype = subtype


class UsageLimit(Exception):
    """The Claude usage limit was hit. Not an AgentError: a fresh session would not help."""
    def __init__(self, resets):
        super().__init__(resets)
        self.resets = resets


def usage_limit(text):
    """The reset time named by a usage-limit message, or None if text is not one."""
    m = re.search(r"(?:usage limit reached|limit reached|hit your (?:[\w-]+ )?limit)([^\n\"]*)", text, re.IGNORECASE)
    if not m:
        return None
    rest, unknown = m.group(1), "at an unknown time"
    if rest.startswith("|"):
        try:
            return datetime.datetime.fromtimestamp(int(rest[1:].strip())).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OverflowError, OSError):
            return unknown
    when = re.search(r"\bresets\s+(.*)", rest, re.IGNORECASE)
    return (when.group(1).strip() if when else "") or unknown


def check_usage_limit(*texts):
    """Raise UsageLimit if any of a failed call's texts is a usage-limit message."""
    for text in texts:
        resets = usage_limit(text)
        if resets:
            raise UsageLimit(resets)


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
        step.setdefault("deep", False)
        if step["check"] not in (None, "overview", "spec", "notes", "code"):
            raise ValueError(f"{path}: step {i}: check must be 'overview', 'spec', 'notes' or 'code'")
        if step["each"] not in (None, "milestone"):
            raise ValueError(f"{path}: step {i}: each must be 'milestone'")
        if step["gate"] not in ("always", "auto"):
            raise ValueError(f"{path}: step {i}: gate must be 'always' or 'auto'")
        if not isinstance(step["deep"], bool):
            raise ValueError(f"{path}: step {i}: deep must be true or false")
        if step["deep"] and step["each"]:
            raise ValueError(f"{path}: step {i}: a deep step cannot have 'each'")
    return steps


def agent_setting(role, key):
    """One frontmatter value from agents/af-<role>.md, or None."""
    path = HOME / "agents" / f"af-{role}.md"
    if not path.exists():
        return None
    m = re.search(rf"^{key}:\s*(.+?)\s*$", path.read_text(), re.MULTILINE)
    return m.group(1) if m else None


def max_turns(role):
    """Headless --agent ignores maxTurns, so we pass --max-turns."""
    value = agent_setting(role, "maxTurns")
    return int(value) if value and value.isdigit() else None


def init(target):
    af = Path(target) / ".agentflow"
    (af / "runs").mkdir(parents=True, exist_ok=True)
    files = {
        "config.toml": DEFAULT_CONFIG,
        "pipeline.toml": (HOME / "pipeline.toml").read_text(),
        ".gitignore": "runs/\n",
    }
    for name, text in files.items():
        path = af / name
        if not path.exists():
            path.write_text(text)
    return af


def call(role, prompt, run_dir, schema=None, cwd=None, session=None, model=None):
    """Run agent af-<role> on prompt. Returns text, or a dict when schema is given.
    session: a dict. With "new": True its "id" starts a new session (--session-id);
    otherwise a set "id" is resumed. The id is updated from the result."""
    cmd = [
        os.environ.get("AGENTFLOW_CLAUDE", "claude"),
        "-p", "--agent", f"af-{role}",
        "--output-format", "json",
        "--settings", NO_HOOKS,
    ]
    if session is None:
        cmd.append("--no-session-persistence")
    elif session.get("new"):
        cmd += ["--session-id", session["id"]]
    elif session.get("id"):
        cmd += ["--resume", session["id"]]
    if model:
        cmd += ["--model", model]
    mode = agent_setting(role, "permissionMode")
    if mode:
        cmd += ["--permission-mode", mode, "--allowedTools", agent_setting(role, "tools").replace(" ", "")]
    turns = max_turns(role)
    if turns:
        cmd += ["--max-turns", str(turns)]
    if schema:
        cmd += ["--json-schema", Path(schema).read_text()]
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        check_usage_limit(proc.stdout, proc.stderr)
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
    with STATE_LOCK, open(run_dir / "cost.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")
    if session is not None and out.get("session_id"):
        session["id"] = out["session_id"]

    if out.get("is_error") or out.get("subtype") != "success":
        check_usage_limit(str(out.get("result", "")), proc.stdout, proc.stderr)
        raise AgentError(f"af-{role}: {out.get('subtype')}: {str(out.get('result'))[:500]}", out.get("subtype"))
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
LESSONS_WORDS = 300
LESSONS_SECTION_CHARS = 20_000

SPEC_HEADINGS = ["Behavior", "Interfaces", "Edge cases", "Test plan", "Out of scope",
                 "Decisions", "Overview changes", "Tasks"]
CHECKS = {
    "overview": {"json": "Milestones", "headings": ["Goals", "Architecture", "Milestones"], "max_words": 500},
    "spec": {"json": "Tasks", "headings": SPEC_HEADINGS, "max_words": 800},
    "notes": {"json": None, "headings": [], "max_words": 600},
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


# ---------- Run state ----------

def load_state(run_dir):
    path = run_dir / "state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(run_dir, **fields):
    """Merge fields into state.json (dict values merge one level) and write atomically."""
    with STATE_LOCK:
        state = load_state(run_dir)
        for key, value in fields.items():
            if isinstance(value, dict) and isinstance(state.get(key), dict):
                state[key] = {**state[key], **value}
            else:
                state[key] = value
        tmp = run_dir / "state.json.tmp"
        tmp.write_text(json.dumps(state, indent=1) + "\n")
        tmp.replace(run_dir / "state.json")
        return state


def read_config(target):
    path = Path(target) / ".agentflow" / "config.toml"
    config = tomllib.loads(DEFAULT_CONFIG)
    if path.exists():
        config.update(tomllib.loads(path.read_text()))
    return config


def task_key(mid, tid):
    return f"{mid}-{tid}"


def load_task(run_dir, key):
    """state['tasks'][key], or {} if the task has not started."""
    return load_state(run_dir).get("tasks", {}).get(key, {})


def save_task(run_dir, key, **fields):
    """Merge fields into state['tasks'][key] and write atomically."""
    with STATE_LOCK:
        save_state(run_dir, tasks={key: {**load_task(run_dir, key), **fields}})


def ready_tasks(tasks, state, mid, running):
    """Tasks in list order that are not merged, not in running (task ids) and whose deps are all merged."""
    saved = state.get("tasks", {})

    def merged(tid):
        return saved.get(task_key(mid, tid), {}).get("status") == "merged"

    return [t for t in tasks if not merged(t["id"]) and t["id"] not in running and all(map(merged, t["deps"]))]


def parallel(config):
    """How many tasks may run at once."""
    n = config.get("max_parallel")
    if type(n) is not int or n < 1:
        raise RuntimeError("max_parallel must be a whole number of 1 or more")
    return n


class Stop(Exception):
    """The run stopped and can be resumed (escalated)."""


STOP = threading.Event()  # set by the first stop; every task then stops at its next checkpoint
STOPPED = []              # the error of that first stop: it decides how the run ends


def stop_all(error):
    """Stop every task because of error. True if this is the first stop."""
    with STATE_LOCK:
        if STOP.is_set():
            return False
        STOPPED.append(error)
        STOP.set()
        return True


def reset_stop():
    STOPPED.clear()
    STOP.clear()


class Interrupted(Exception):
    """A task saw that the run is stopping. Its state is already saved."""


def checkpoint():
    """A safe place to stop: before an agent call, a check run or the next CI poll, and after the merge lock."""
    if STOP.is_set():
        raise Interrupted()


def pause(seconds):
    """Sleep, but wake at once on a stop."""
    STOP.wait(seconds)


# ---------- Phase 1: planning ----------
# A job is one document to write: {"step": step, "out": "specs/m1.md", "milestone": {...} or None}.
# `cwd` is where agents run: the target repo, or the worktree once coding has started.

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
    """Ctrl-C and closed input are not answers: they interrupt the run (see run/resume)."""
    return input(prompt).strip()


def repo_facts(cwd):
    files = []
    for root, dirs, names in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in (".git", ".agentflow")]
        files += [os.path.relpath(os.path.join(root, n), cwd) for n in names if n != ".git"]
    if not files:
        return section("Repo: empty", "No code exists yet.")
    top = sorted({f.split(os.sep)[0] for f in files})
    return section("Repo", f"{len(files)} files. Top level: {', '.join(top[:30])}")


def fill(name, job):
    return name.format(id=job["milestone"]["id"]) if job["milestone"] else name


def earlier_specs(job, run_dir):
    if not job["milestone"]:
        return ""
    coded = load_state(run_dir).get("milestones", {})
    built, planned = "", ""
    for m in json.loads((run_dir / "milestones.json").read_text()):
        if m["id"] == job["milestone"]["id"]:
            break
        path = run_dir / "specs" / f"{m['id']}.md"
        if path.exists():
            text = f"## Spec {m['id']}\n\n{path.read_text().strip()}\n\n"
            if coded.get(m["id"]) == "coded":
                built += text
            else:
                planned += text
    out = section("Earlier specs (built)", built) if built else ""
    return out + (section("Earlier specs (planned, not built)", planned) if planned else "")


def decisions_text(cwd):
    """Lessons in <cwd>/.agentflow/decisions.md. "" if missing, blank or only headings."""
    path = Path(cwd) / ".agentflow" / "decisions.md"
    text = path.read_text().strip() if path.exists() else ""
    has_text = any(line.strip() and not re.match(r"\s*#{1,6}(\s|$)", line) for line in text.splitlines())
    return text if has_text else ""


def lessons_section(cwd):
    """The decisions.md prompt section, or "" when there are no lessons."""
    lessons = decisions_text(cwd)
    return section("Lessons from earlier runs (decisions.md)", lessons) if lessons else ""


def context(job, run_dir, cwd):
    """What both the author and the critic see."""
    names = [fill(n, job) for n in job["step"]["inputs"]]
    text = "".join(section(n, (run_dir / n).read_text()) for n in names if (run_dir / n).exists())
    text += earlier_specs(job, run_dir)
    if job["milestone"]:
        text += section("Milestone", json.dumps(job["milestone"]))
    return text + lessons_section(cwd) + repo_facts(cwd)


def writing_rules():
    return section("Writing rules", WRITING_RULES.read_text()) if WRITING_RULES.exists() else ""


def critic_label(job):
    if job["milestone"]:
        return f"# Spec to review: {job['milestone']['id']}"
    if job["step"]["check"] == "notes":
        return f"# Notes to review: {job['out']}"
    return "# Overview to review"


def write_and_check(job, run_dir, text):
    """Save an author's output; return script-check issues (empty if fine)."""
    out = run_dir / job["out"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    kind = job["step"]["check"]
    if kind not in CHECKS:
        return []
    rules = CHECKS[kind]
    if kind == "notes":
        return writing_issues(text, rules["max_words"])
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
        if errors:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(data, indent=2))
    elif not errors:
        out.with_name(out.stem + ".tasks.json").write_text(json.dumps(data, indent=2))
    return found


def author_prompt(job, run_dir, cwd):
    return context(job, run_dir, cwd) + writing_rules()


def revise(job, run_dir, cwd, issues, note=None):
    prompt = author_prompt(job, run_dir, cwd)
    prompt += section("Your previous output", (run_dir / job["out"]).read_text())
    if issues:
        prompt += section("Blocking issues to fix", json.dumps(issues, indent=2))
    if note:
        prompt += section("Change requested by the human", note)
    prompt += "Return the full revised output.\n"
    return write_and_check(job, run_dir, call(job["step"]["role"], prompt, run_dir, cwd=cwd))


def verdict_path(job, run_dir):
    vdir = run_dir / "verdicts"
    vdir.mkdir(exist_ok=True)
    prefix = job["step"]["role"] + (f"-{job['milestone']['id']}" if job["milestone"] else "")
    n = len(list(vdir.glob(f"{prefix}-[0-9]*.json"))) + 1
    return vdir / f"{prefix}-{n}.json"


def critic_loop(job, run_dir, cwd, issues, rounds):
    """Loop rule: a round is one critic run; the author revises between rounds.
    Script-check issues are fixed (max 2) before the critic sees anything.
    Returns the last blocking list ([] means pass)."""
    step = job["step"]
    for r in range(1, rounds + 1):
        fixes = 0
        while issues and fixes < 2:
            issues = revise(job, run_dir, cwd, issues)
            fixes += 1
        if issues:
            return issues
        if not step["critic"]:
            return []
        prompt = context(job, run_dir, cwd) + critic_label(job) + "\n\n" + (run_dir / job["out"]).read_text()
        verdict = call(step["critic"], prompt, run_dir, schema=VERDICT_SCHEMA, cwd=cwd)
        verdict_path(job, run_dir).write_text(json.dumps(verdict, indent=2))
        print(f"  {step['critic']} round {r}: {verdict['verdict']} ({len(verdict['blocking'])} blocking)")
        if verdict["verdict"] == "pass" or not verdict["blocking"]:
            return []
        if r < rounds:
            issues = revise(job, run_dir, cwd, verdict["blocking"])
        else:
            return verdict["blocking"]


def run_step(job, run_dir, cwd):
    print(f"step {job['step']['role']} -> {job['out']}")
    prompt = author_prompt(job, run_dir, cwd) + f"Produce {job['out']} as your final message.\n"
    issues = write_and_check(job, run_dir, call(job["step"]["role"], prompt, run_dir, cwd=cwd))
    return critic_loop(job, run_dir, cwd, issues, job["step"]["cap"])


def escalate(run_dir, what, issues=None, report=None, stop=False):
    """Write escalation.md, add to escalations.md and beep. stop=True also marks the run stopped (resumable) and raises Stop.
    After another stop it writes nothing and raises Interrupted: the failure may be a side effect."""
    text = f"# Escalation\n\n{what}\n\n"
    for b in issues or []:
        text += f"- **{b['where']}**: {b['issue']}\n  - fix: {b['fix']}\n"
    if report:
        text += f"```\n{report.strip()[-4000:]}\n```\n"
    error = Stop()
    with STATE_LOCK:
        checkpoint()
        (run_dir / "escalation.md").write_text(text)
        body = text.removeprefix("# Escalation\n\n").rstrip()
        with open(run_dir / "escalations.md", "a") as f:
            f.write(f"## Escalation {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n{body}\n\n")
        if stop:
            save_state(run_dir, status="escalated", stopped="escalated")
            stop_all(error)  # under the same lock, so a second escalation writes nothing
    print("\a" + text)
    if stop:
        raise error


def total_cost(run_dir):
    path = run_dir / "cost.jsonl"
    if not path.exists():
        return 0.0
    return sum(json.loads(line)["cost_usd"] for line in path.read_text().splitlines() if line)


def show(job, run_dir):
    print(f"\n{'spec ' + job['milestone']['id'] if job['milestone'] else job['out']}: {run_dir / job['out']}")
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


def gate(job, run_dir, cwd, reasons=()):
    """Overview gate or spec gate. 'edit <note>' revises, then gets one fresh critic round."""
    for r in reasons:
        print(f"  why: {r}")
    while True:
        show(job, run_dir)
        answer = ask("approve / edit <note> / abort > ")
        if answer == "approve":
            if job["step"]["check"] == "overview" and not (run_dir / "milestones.json").exists():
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
            issues = revise(job, run_dir, cwd, [], note=answer[5:].strip())
            issues = critic_loop(job, run_dir, cwd, issues, 1)
            if issues:
                escalate(run_dir, f"`{job['out']}` still has blocking issues after its retry limit.", issues)
        else:
            print("type: approve, edit <what to change>, or abort")


def spec_milestone(step, m, run_dir, cwd, resumed=False):
    """Write (or re-show) one milestone spec. Returns "auto", "approved" or "aborted"."""
    job = {"step": step, "out": step["output"].format(id=m["id"]), "milestone": m}
    reasons = []
    if resumed and (run_dir / job["out"]).exists():
        reasons.append("resumed")
    else:
        issues = run_step(job, run_dir, cwd)
        if issues:
            escalate(run_dir, f"`{job['out']}` still has blocking issues after its retry limit.", issues)
            reasons.append("the critic still says no (see escalation.md)")
    change = overview_changes((run_dir / job["out"]).read_text())
    if change:
        reasons.append(f'changes the overview: "{change.splitlines()[0][:100]}"')
    if step["gate"] == "auto" and not reasons:
        print(f"spec {m['id']}: critic OK, no overview changes. Going ahead.")
        save_state(run_dir, specs={m["id"]: "auto"})
        return "auto"
    if gate(job, run_dir, cwd, reasons) == "aborted":
        return "aborted"
    save_state(run_dir, specs={m["id"]: "approved"})
    return "approved"


def slugify(text):
    words = re.findall(r"[a-z0-9]+", text.lower())[:5]
    return "-".join(words) or "run"


# ---------- Phase 2: coding ----------

def git_proc(cwd, *args):
    """Run git, one command at a time across threads. Returns the finished process."""
    with GIT_LOCK:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, errors="replace")


def git(cwd, *args, check=True):
    proc = git_proc(cwd, *args)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def gh(cwd, *args):
    """Run gh; returns (exit code, stdout, stderr)."""
    proc = subprocess.run([os.environ.get("AGENTFLOW_GH", "gh"), *args], cwd=cwd, capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def worktree_path(target, run_dir):
    target = Path(target).resolve()
    return target.parent / f"{target.name}-af" / run_dir.name


def task_branch(run_dir, key):
    return f"af/{run_dir.name}--{key}"


def task_worktree(wt, run_dir, key):
    """Next to the run worktree wt."""
    return Path(wt).parent / f"{run_dir.name}--{key}"


def preflight(target, run_dir, config):
    """Cheap checks before any agent call. Raises RuntimeError with a readable message."""
    parallel(config)
    branch, base = f"af/{run_dir.name}", config["base_branch"]
    if git_proc(target, "rev-parse", "--git-dir").returncode:
        raise RuntimeError(f"{target} is not a git repo")
    if git(target, "rev-parse", "--verify", "--quiet", base, check=False) == "":
        raise RuntimeError(f"no branch '{base}' (set base_branch in .agentflow/config.toml)")
    if git(target, "branch", "--list", branch):
        raise RuntimeError(f"{branch} exists")
    if worktree_path(target, run_dir).exists():
        raise RuntimeError(f"{worktree_path(target, run_dir)} exists")
    if not git(target, "remote", "get-url", "origin", check=False):
        raise RuntimeError("no git remote 'origin'")
    if gh(target, "auth", "status")[0] != 0:
        raise RuntimeError("gh is missing or not logged in (run: gh auth login)")
    if not git(target, "ls-remote", "--heads", "origin", base, check=False):
        raise RuntimeError(f"origin has no branch '{base}' (push it first)")
    if git(target, "ls-remote", "--heads", "origin", branch, check=False):
        raise RuntimeError(f"origin already has {branch}")


def make_worktree(target, run_dir, config):
    path = worktree_path(target, run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(target, "worktree", "add", "-b", f"af/{run_dir.name}", str(path), config["base_branch"])
    print(f"worktree: {path} (branch af/{run_dir.name})")
    carry_decisions(target, run_dir, path)
    return path


def carry_decisions(target, run_dir, wt):
    """Move an untracked decisions.md with text from target into a commit on the run branch."""
    name = ".agentflow/decisions.md"
    if not decisions_text(target) or not git_proc(target, "ls-files", "--error-unmatch", name).returncode:
        return
    original, copy = Path(target) / name, wt / name
    if copy.exists():
        print("decisions.md: base branch has its own copy; left yours in place")
        return
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(original, copy)
    git(wt, "add", "-f", name)  # -f: the target may ignore it, and task worktrees need it
    git(wt, "commit", "-q", "-m", f"{run_dir.name}: add {name}")
    original.unlink()  # only now that the commit holds it


def run_checks(cwd, config):
    """Run test_cmd then lint_cmd. Returns (ok, report)."""
    checkpoint()
    ok, report = True, ""
    cmds = [(k, config.get(k, "")) for k in ("test_cmd", "lint_cmd") if config.get(k, "").strip()]
    if not cmds:
        print("  no checks configured")
        return True, "no checks configured"
    for name, cmd in cmds:
        try:
            proc = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=600)
            code, output = proc.returncode, proc.stdout + proc.stderr
        except subprocess.TimeoutExpired:
            code, output = "timeout", "timed out after 600s"
        if code != 0:
            ok = False
        report += f"$ {cmd}\nexit {code}\n{output[-3000:]}\n"
    return ok, report


def commit_leftovers(wt, message):
    if git(wt, "status", "--porcelain"):
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", message)


def coder_decisions(text):
    parts = re.split(r"^## Decisions\s*$", text, flags=re.MULTILINE)
    if len(parts) < 2:
        return []
    body = re.split(r"^## ", parts[-1], flags=re.MULTILINE)[0]
    items = [l.strip()[2:].strip() for l in body.splitlines() if l.strip().startswith(("- ", "* "))]
    return [i for i in items if i.strip(" .`*").lower() != "none"]


def append_decisions(spec_path, items):
    """Insert '- (coder) ...' bullets at the end of the spec's Decisions section, skipping duplicates."""
    with STATE_LOCK:
        text = spec_path.read_text()
        new = [f"- (coder) {i}" for i in items if f"- (coder) {i}" not in text]
        if not new:
            return 0
        m = re.search(r"^## Overview changes", text, re.MULTILINE)
        at = m.start() if m else len(text)
        tmp = spec_path.with_name(spec_path.name + ".tmp")  # other tasks read the spec without the lock
        tmp.write_text(text[:at].rstrip() + "\n" + "\n".join(new) + "\n\n" + text[at:])
        tmp.replace(spec_path)
        return len(new)


def coder_call(run_dir, cwd, key, mid, prompt, full, model=None):
    """One coder call. Returns True if the coder finished its turn.
    With a task key, the session and `finished` live in state['tasks'][key]; with key=None (the final PR)
    in state['sessions']['final'] and state['coder_finished']. Decisions go into specs/<mid>.md at once.
    A lost session falls back to a fresh one, which gets `full` first."""
    def record(session_id, finished=None):
        if key:
            save_task(run_dir, key, session=session_id, **({} if finished is None else {"finished": finished}))
        else:
            save_state(run_dir, sessions={"final": session_id},
                       **({} if finished is None else {"coder_finished": finished}))

    checkpoint()
    saved = coder_session(run_dir, key)
    session = {"id": saved} if saved else {"id": str(uuid.uuid4()), "new": True}
    # Save the id and finished=False before the call, so an interrupt can resume it.
    record(session["id"], False)
    try:
        try:
            text = call("coder", prompt, run_dir, cwd=cwd, session=session, model=model)
        except AgentError as e:
            if session.get("new") or e.subtype or STOP.is_set():
                raise
            print("  saved coder session not found; starting a fresh one")
            session = {"id": str(uuid.uuid4()), "new": True}
            record(session["id"])
            checkpoint()
            text = call("coder", full + "\n" + prompt, run_dir, cwd=cwd, session=session, model=model)
    except AgentError as e:
        record(session["id"])
        checkpoint()  # a coder killed by the stop is not a failure
        if e.subtype == "error_max_turns":
            return False
        raise
    record(session["id"], True)
    n = append_decisions(run_dir / "specs" / f"{mid}.md", coder_decisions(text))
    if n:
        print(f"  {n} coder decision(s) added to specs/{mid}.md")
    return True


def coder_session(run_dir, key):
    """The saved coder session id of a task, or of the final PR when key is None."""
    if key:
        return load_task(run_dir, key).get("session")
    return load_state(run_dir).get("sessions", {}).get("final")


def resume_coder(run_dir, cwd, key, mid, message, full, model=None):
    """Send message to the saved session. A session that does not exist yet also gets `full`."""
    if not coder_session(run_dir, key):
        message = full + "\n" + message
    return coder_call(run_dir, cwd, key, mid, message, full, model)


def verify(run_dir, wt, config, base, label):
    commit_leftovers(wt, f"{label}: uncommitted coder changes")
    if git(wt, "rev-parse", "HEAD") == base:
        return False, "no commit since start"
    return run_checks(wt, config)


def fix_loop(run_dir, wt, config, mid, base, report, full_prompt, label, key=None):
    """Resume the coder until it finishes and checks pass: 3 tries, then 1 on Opus.
    The budget is the task's `retries`, or state['retries'] when key is None. Returns (ok, report)."""
    while True:
        checkpoint()  # a stop must not use up a try
        tries = (load_task(run_dir, key) if key else load_state(run_dir)).get("retries", 0)
        if tries >= 4:
            return False, report
        tries += 1
        if key:
            save_task(run_dir, key, retries=tries)
        else:
            save_state(run_dir, retries=tries)
        model = "opus" if tries == 4 else None
        print(f"  coder fix {tries}/3{' (opus)' if model else ''}")
        message = section("Checks failed or work is unfinished", report) + \
            "Fix it and finish the work. Commit. End with ## Decisions.\n"
        finished = resume_coder(run_dir, wt, key, mid, message, full_prompt, model)
        ok, report = verify(run_dir, wt, config, base, label)
        if not finished:
            report = "You ran out of turns before finishing. Continue the remaining tasks.\n\n" + report
        if ok and finished:
            print("  checks pass")
            return True, report


def task_prompt(job, task, run_dir, cwd, config):
    mid = job["milestone"]["id"]
    checks = "\n".join(f"- {k}: `{config[k]}`" for k in ("test_cmd", "lint_cmd") if config.get(k, "").strip())
    return context(job, run_dir, cwd) + section("Checks you must pass", checks or "none configured") + \
        task_sections(run_dir, mid, task) + \
        f"Implement task `{task['id']}` only. Commit as `{mid} {task['id']}: {task['title']}`.\n"


MAX_DIFF = 100_000


def task_diff(run_dir, twt):
    """The task's own changes: the three-dot diff against the latest af/<run>, cut when very long."""
    branch = f"af/{run_dir.name}"
    git(twt, "fetch", "-q", "origin", branch)
    proc = git_proc(twt, "diff", f"origin/{branch}...HEAD")
    if proc.returncode:
        raise RuntimeError(f"git diff origin/{branch}...HEAD: {proc.stderr.strip()}")
    if len(proc.stdout) <= MAX_DIFF:
        return proc.stdout
    return proc.stdout[:MAX_DIFF] + f"\n\n[diff cut at {MAX_DIFF:,} characters; read the files in the worktree]\n"


def task_sections(run_dir, mid, task):
    """The task and its spec section, as the coder and the code critic see them."""
    spec = (run_dir / "specs" / f"{mid}.md").read_text()
    return section("Your task", json.dumps(task, indent=2)) + \
        section("Spec section", f"## {task['section']}\n\n{spec_section_text(spec, task['section'])}")


def review_prompt(job, task, run_dir, twt):
    mid = job["milestone"]["id"]
    return context(job, run_dir, twt) + task_sections(run_dir, mid, task) + \
        f"# Task diff to review: {task_key(mid, task['id'])}\n\n{task_diff(run_dir, twt)}"


def start_task(run_dir, wt, key):
    """Return the task's worktree: a new one from af/<run>, or the saved one, re-added if missing."""
    branch, twt = task_branch(run_dir, key), task_worktree(wt, run_dir, key)
    saved = load_task(run_dir, key)
    if saved and twt.exists():
        return twt
    git(wt, "worktree", "prune")
    has_branch = bool(git(wt, "branch", "--list", branch))
    if not saved:
        for name, taken in ((branch, has_branch), (twt, twt.exists())):
            if taken:
                escalate(run_dir, f"{name} exists", stop=True)
    if saved and has_branch:
        git(wt, "worktree", "add", "-q", str(twt), branch)
        return twt
    # State first: an interrupt before the worktree exists lands here again.
    base = git(wt, "rev-parse", f"af/{run_dir.name}")  # read once: another task's merge can move it
    save_task(run_dir, key, status="coding", base=base, session=None, finished=False,
              retries=saved.get("retries", 0), conflicts=saved.get("conflicts", 0))
    git(wt, "worktree", "add", "-q", "-b", branch, str(twt), base)
    return twt


def local_gate(run_dir, twt, config, key, mid, full, label, ran_out=False):
    """Local checks on the task, with coder fixes within the task's budget. Escalates if they stay red."""
    base = load_task(run_dir, key)["base"]
    ok, report = verify(run_dir, twt, config, base, label)
    finished = load_task(run_dir, key).get("finished")
    if ran_out:
        report = "You ran out of turns before finishing. Continue the remaining tasks.\n\n" + report
    if ok and finished:
        print("  checks pass")
        return
    print("  checks failed" if finished else "  coder did not finish")
    ok, report = fix_loop(run_dir, twt, config, mid, base, report, full, label, key)
    if not ok:
        escalate(run_dir, f"Task {key}: checks still fail after 3 tries and 1 on Opus.", report=report, stop=True)


def push_run_branch(run_dir, wt):
    """Push af/<run> so a task PR has a base. First take in commits that origin already has."""
    with MERGE_LOCK:  # a push of a stale af/<run> would race a merge and be rejected
        checkpoint()
        if git(wt, "ls-remote", "--heads", "origin", f"af/{run_dir.name}"):
            ff_run_branch(run_dir, wt)
        push(run_dir, wt, f"af/{run_dir.name}", quiet=True)


def task_pr_body(run_dir, mid, task):
    spec = (run_dir / "specs" / f"{mid}.md").read_text()
    return (f"{task['title']}\n\n## Spec section: {task['section']}\n\n"
            f"{spec_section_text(spec, task['section'])[:50000]}\n\n## Test\n\n{task['test']}\n")


def open_task_pr(run_dir, twt, key, mid, task):
    """Open the task PR into af/<run>, or reuse the saved or existing one."""
    branch = task_branch(run_dir, key)
    pr = load_task(run_dir, key).get("pr")
    if not pr:
        code, out, _ = gh(twt, "pr", "list", "--head", branch, "--json", "url", "-q", ".[0].url")
        pr = out if code == 0 and out.startswith("http") else None
    if not pr:
        body = run_dir / f"pr_body_{key}.md"
        body.write_text(task_pr_body(run_dir, mid, task))
        code, out, err = gh(twt, "pr", "create", "--base", f"af/{run_dir.name}", "--head", branch,
                            "--title", f"{mid} {task['id']}: {task['title']}"[:250], "--body-file", str(body))
        if code:
            escalate(run_dir, f"Task {key}: gh pr create failed.", report=err or out, stop=True)
        pr = out.splitlines()[-1]
    save_task(run_dir, key, pr=pr)
    print(f"  task PR: {pr}")
    return pr


def task_ci(run_dir, wt, twt, config, key, mid, task, full, label):
    """Push, open the task PR and poll CI, fixing failures. Saves the SHA that passed."""
    name = config.get("ci_check_name", "").strip()
    while True:
        save_task(run_dir, key, status="ci")
        push_run_branch(run_dir, wt)
        # GitHub runs no CI on a PR that conflicts with its base, so take in af/<run> before each push.
        if take_upstream(run_dir, twt, key, mid, full):
            local_gate(run_dir, twt, config, key, mid, full, label)
        push(run_dir, twt, task_branch(run_dir, key))
        pr = open_task_pr(run_dir, twt, key, mid, task)
        if name:
            result, report = wait_ci(twt, pr, name)
            if result == "stuck":
                escalate(run_dir, f"Task {key}: CI did not reach pass.", report=report, stop=True)
            if result == "fail":
                print(f"  ci {name}: fail")
                head = git(twt, "rev-parse", "HEAD")
                ok, report = fix_loop(run_dir, twt, config, mid, head, "CI failed:\n" + report, full, label, key)
                if not ok:
                    escalate(run_dir, f"Task {key}: CI still fails after 3 tries and 1 on Opus.",
                             report=report, stop=True)
                continue
        save_task(run_dir, key, passed_sha=git(twt, "rev-parse", "HEAD"))
        return


def review_task(run_dir, job, twt, key, mid, task, full):
    """Run af-pr-critic on HEAD. True on a pass, which saves critic_sha. The first no resumes the coder
    and returns False; a second no escalates."""
    save_task(run_dir, key, status="review")
    head = git(twt, "rev-parse", "HEAD")
    if load_task(run_dir, key).get("critic_sha") == head:
        return True
    prompt = review_prompt(job, task, run_dir, twt)
    checkpoint()
    try:
        verdict = call("pr-critic", prompt, run_dir, schema=VERDICT_SCHEMA, cwd=twt)
    except AgentError as e:
        escalate(run_dir, f"Task {key}: af-pr-critic failed", report=str(e), stop=True)
    vdir = run_dir / "verdicts"
    vdir.mkdir(exist_ok=True)
    n = len(list(vdir.glob(f"{key}-r[0-9]*.json"))) + 1
    (vdir / f"{key}-r{n}.json").write_text(json.dumps(verdict, indent=2))
    blocking = verdict["blocking"]
    if verdict["verdict"] == "pass" or not blocking:
        print("  pr-critic: pass")
        save_task(run_dir, key, critic_sha=head)
        return True
    print(f"  pr-critic: no ({len(blocking)} blocking)")
    if load_task(run_dir, key).get("critic_rounds", 0) >= 1:
        escalate(run_dir, f"Task {key}: the code critic still says no after 2 rounds.", blocking, stop=True)
    print("  coder fixes critic issues")
    items = "".join(f"{b['where']}: {b['issue']} → {b['fix']}\n" for b in blocking)
    message = section("The code critic said no", items) + "Fix these. Commit. End with ## Decisions.\n"
    resume_coder(run_dir, twt, key, mid, message, full)
    # Counted after the call, so an interrupted fix does not use up the one try.
    save_task(run_dir, key, critic_rounds=1)
    return False


def task_gate(run_dir, wt, twt, config, key, mid, task, full, label, job, ran_out=False):
    """Local checks, then CI, then the code critic, until all three accept the same HEAD."""
    while True:
        local_gate(run_dir, twt, config, key, mid, full, label, ran_out)
        task_ci(run_dir, wt, twt, config, key, mid, task, full, label)
        if review_task(run_dir, job, twt, key, mid, task, full):
            return
        ran_out = not load_task(run_dir, key).get("finished")


def merging(cwd):
    return bool(git(cwd, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False))


def unresolved(cwd, files):
    """True if the index has unmerged entries or one of files still has conflict markers."""
    if git(cwd, "diff", "--name-only", "--diff-filter=U"):
        return True
    return any(re.search(r"^(<<<<<<<|>>>>>>>) ", (Path(cwd) / f).read_text(errors="ignore"), re.MULTILINE)
               for f in files if (Path(cwd) / f).is_file())


def finish_merge(cwd):
    """Commit a resolved merge that was left uncommitted."""
    if merging(cwd):
        git(cwd, "add", "-A")
        git(cwd, "commit", "-q", "--no-edit")


def settle_merge(run_dir, twt, key):
    """A merge left open in the task worktree: commit it if resolved. If the coder was interrupted,
    abort it so sync runs again. Otherwise it is a human's work: escalate and keep it."""
    if not merging(twt):
        return
    if not unresolved(twt, git(twt, "diff", "--name-only", "HEAD").splitlines()):
        finish_merge(twt)
    elif not load_task(run_dir, key).get("finished"):
        git(twt, "merge", "--abort")
        save_task(run_dir, key, finished=True)  # the task itself was finished before sync
    else:
        escalate(run_dir, f"Task {key}: finish the merge in {twt}, then resume.", stop=True)


def sync_task(run_dir, wt, twt, config, key, mid, task, full, label, job):
    """Merge the latest af/<run> into the task. A new commit means the gate runs again."""
    save_task(run_dir, key, status="sync")
    if take_upstream(run_dir, twt, key, mid, full):
        task_gate(run_dir, wt, twt, config, key, mid, task, full, label, job)


def take_upstream(run_dir, twt, key, mid, full):
    """Merge the latest af/<run> into the task branch. True if that made a new commit.
    A conflict resumes the coder once; after that it aborts the merge and escalates."""
    branch = f"af/{run_dir.name}"
    upstream = f"origin/{branch}"
    git(twt, "fetch", "-q", "origin", branch)
    before = git(twt, "rev-parse", "HEAD")
    proc = git_proc(twt, "merge", "-q", "--no-edit", upstream)

    def give_up(why):
        files_left = "\n".join(files)
        git(twt, "merge", "--abort", check=False)
        if git(twt, "rev-parse", "HEAD") != before:  # the coder committed a bad merge
            git(twt, "reset", "-q", "--hard", before)
        escalate(run_dir, f"Task {key}: {why}", report=files_left, stop=True)

    if proc.returncode:
        files = git(twt, "diff", "--name-only", "--diff-filter=U").splitlines()
        if not files:
            escalate(run_dir, f"Task {key}: git merge {upstream} failed.", report=proc.stderr or proc.stdout, stop=True)
        if load_task(run_dir, key).get("conflicts", 0) >= 1:
            give_up(f"merge conflict with {branch} again.")
        print(f"  conflict with {branch}: {', '.join(files)}")
        # If a stop lands before the coder finishes, settle_merge sees this and aborts the merge on resume.
        save_task(run_dir, key, finished=False)
        message = section("Merge conflict", f"Merging {upstream} into your branch conflicted in:\n" +
                          "".join(f"- {f}\n" for f in files)) + \
            "Resolve the conflicts, keeping the intent of both sides. git add the files and commit the merge. " \
            "End with ## Decisions.\n"
        resume_coder(run_dir, twt, key, mid, message, full)
        # Counted after the call, so an interrupted fix does not use up the one try.
        save_task(run_dir, key, conflicts=1)
        if not unresolved(twt, files):
            finish_merge(twt)
        if unresolved(twt, files) or git_proc(twt, "merge-base", "--is-ancestor", upstream, "HEAD").returncode:
            give_up(f"merge conflict with {branch} is not resolved.")
    changed = git(twt, "rev-parse", "HEAD") != before
    if changed:
        print(f"  synced with {branch}")
    return changed


def ff_run_branch(run_dir, wt):
    """Fetch af/<run> and fast-forward the run worktree to it."""
    branch = f"af/{run_dir.name}"
    for args in (("fetch", "-q", "origin", branch), ("merge", "-q", "--ff-only", f"origin/{branch}")):
        proc = git_proc(wt, *args)
        if proc.returncode:
            escalate(run_dir, f"{branch} has local commits: it cannot fast-forward.", report=proc.stderr, stop=True)


def cleanup_task(run_dir, wt, key):
    """After the PR merged: update the run worktree, drop the task's worktree and local branch."""
    branch, twt = task_branch(run_dir, key), task_worktree(wt, run_dir, key)
    ff_run_branch(run_dir, wt)
    if twt.exists():
        git(wt, "worktree", "remove", "--force", str(twt))
    git(wt, "worktree", "prune")
    if git(wt, "branch", "--list", branch):
        git(wt, "branch", "-q", "-D", branch)
    save_task(run_dir, key, status="merged")
    print(f"  merged {key}")


def merge_task(run_dir, wt, key):
    """Merge the task PR, only if CI and the critic passed the same SHA and its head is still that SHA."""
    task = load_task(run_dir, key)
    if task.get("passed_sha") != task.get("critic_sha"):
        escalate(run_dir, f"Task {key}: CI and critic passed different commits",
                 report=f"ci: {task.get('passed_sha')}\ncritic: {task.get('critic_sha')}", stop=True)
    git(wt, "fetch", "-q", "origin", f"af/{run_dir.name}")
    commits = git(wt, "rev-list", "--count", "--no-merges", f"origin/af/{run_dir.name}..{task['passed_sha']}")
    save_task(run_dir, key, status="merging", commits=int(commits))
    code, out, err = gh(wt, "pr", "merge", task["pr"], "--merge", "--match-head-commit", task["passed_sha"])
    if code:
        escalate(run_dir, f"Task {key}: gh pr merge failed.", report=err or out, stop=True)
    cleanup_task(run_dir, wt, key)


def pr_merged(wt, pr):
    return gh(wt, "pr", "view", pr, "--json", "state", "-q", ".state")[1] == "MERGED"


def run_task(step, m, task, run_dir, wt, config):
    """The whole flow of one task, starting from its saved state."""
    mid = m["id"]
    key, label = task_key(mid, task["id"]), f"{mid} {task['id']}"
    job = {"step": step, "out": step["output"].format(id=mid), "milestone": m}
    saved = load_task(run_dir, key)
    if saved.get("status") == "merging" and pr_merged(wt, saved["pr"]):
        with MERGE_LOCK:
            checkpoint()
            cleanup_task(run_dir, wt, key)  # stopped between the merge and the cleanup
        return
    resumed = bool(saved)
    print(f"task {key}: {saved.get('status', 'coding')}")
    twt = start_task(run_dir, wt, key)
    full = task_prompt(job, task, run_dir, twt, config)
    if resumed:
        settle_merge(run_dir, twt, key)
        commit_leftovers(twt, f"{label}: uncommitted changes before resume")
    ran_out = False
    if not load_task(run_dir, key).get("session"):
        ran_out = not coder_call(run_dir, twt, key, mid, full, full)
    task_gate(run_dir, wt, twt, config, key, mid, task, full, label, job, ran_out)
    with MERGE_LOCK:
        checkpoint()
        sync_task(run_dir, wt, twt, config, key, mid, task, full, label, job)
        merge_task(run_dir, wt, key)


TASK = threading.local()  # .key: the task this thread works on; .partial: its unfinished output line


class TaskOutput:
    """stdout while tasks run: each line a task thread prints starts with [key]."""
    def __init__(self, stream):
        self.stream, self.lock = stream, threading.Lock()

    def write(self, text):
        key, out = getattr(TASK, "key", None), text
        if key:  # whole lines only, so two tasks never share one
            *lines, TASK.partial = (TASK.partial + text).split("\n")
            out = "".join(f"[{key}] {line}\n" for line in lines)
        with self.lock:
            self.stream.write(out)
        return len(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def task_thread(step, m, task, run_dir, wt, config):
    """run_task in a pool thread. The first stop is kept for the main thread; later errors print one line."""
    TASK.key, TASK.partial = task_key(m["id"], task["id"]), ""
    try:
        checkpoint()
        run_task(step, m, task, run_dir, wt, config)
    except Interrupted:
        pass
    except BaseException as e:  # also a KeyboardInterrupt, which counts as Ctrl-C
        if not stop_all(e) and STOPPED[:1] != [e]:
            if isinstance(e, UsageLimit):
                why = "usage limit hit"  # the reset time is printed once, for the first stop
            else:
                why = " ".join(str(e).split()) or type(e).__name__
            print(f"stopped: {why}")
    finally:
        if TASK.partial:
            print()
        TASK.key = None


def run_tasks(step, m, tasks, run_dir, wt, config, workers):
    """Run each task in a thread once its deps are merged. After a stop, wait for the running ones,
    then raise the first stop's error. A second Ctrl-C exits without waiting."""
    pool = ThreadPoolExecutor(workers)
    running, interrupts = {}, 0  # future -> task id
    with contextlib.redirect_stdout(TaskOutput(sys.stdout)):
        while True:
            try:
                if not STOP.is_set():
                    ready = ready_tasks(tasks, load_state(run_dir), m["id"], set(running.values()))
                    for task in ready[:workers - len(running)]:
                        running[pool.submit(task_thread, step, m, task, run_dir, wt, config)] = task["id"]
                if not running:
                    pool.shutdown()
                    break
                # The timeout lets Ctrl-C reach the main thread.
                for done in wait(running, timeout=1, return_when=FIRST_COMPLETED).done:
                    del running[done]
            except KeyboardInterrupt:
                interrupts += 1
                if interrupts > 1:
                    sys.stdout.flush()
                    os._exit(130)  # state files are written atomically, so resume still works
                stop_all(KeyboardInterrupt())
    if STOPPED:
        raise STOPPED[0]


def code_milestone(step, m, run_dir, wt, config):
    """Run the milestone's tasks, up to max_parallel at once, each once its deps are merged."""
    mid = m["id"]
    workers = parallel(config)
    reset_stop()
    path = run_dir / "specs" / f"{mid}.tasks.json"
    save_state(run_dir, status="coding", phase="code", milestone=mid)
    if not path.exists():
        escalate(run_dir, f"specs/{mid}.tasks.json is missing: fix the Tasks block of specs/{mid}.md.", stop=True)
    tasks = json.loads(path.read_text())
    print(f"{mid}: coding ({len(tasks)} tasks, up to {workers} at once)")
    run_tasks(step, m, tasks, run_dir, wt, config, workers)
    saved = load_state(run_dir).get("tasks", {})
    left = [key for t in tasks if saved.get(key := task_key(mid, t["id"]), {}).get("status") != "merged"]
    if left:
        escalate(run_dir, f"tasks {', '.join(left)} cannot start: check the deps in specs/{mid}.tasks.json.",
                 stop=True)
    out = run_dir / step["output"].format(id=mid)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f"| {t['id']} {t['title'][:70]} | {saved[task_key(mid, t['id'])]['pr']} "
                   f"| {saved[task_key(mid, t['id'])]['commits']} |\n" for t in tasks)
    out.write_text(f"# {mid}\n\n| Task | PR | Commits |\n|---|---|---|\n{rows}")
    save_state(run_dir, milestones={mid: "coded"}, phase=None, milestone=None)


# ---------- Phase 3: pull request and CI ----------

def anchor(heading):
    return re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")


def spec_section_text(text, heading):
    m = re.search(rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def copy_specs(run_dir, wt):
    dest = wt / "docs" / "specs" / run_dir.name
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(run_dir / "overview.md", dest / "overview.md")
    for m in json.loads((run_dir / "milestones.json").read_text()):
        if (run_dir / "specs" / f"{m['id']}.md").exists():
            shutil.copy(run_dir / "specs" / f"{m['id']}.md", dest / f"{m['id']}.md")
    git(wt, "add", "-A", str(dest))
    if git(wt, "status", "--porcelain", str(dest)):
        git(wt, "commit", "-q", "-m", f"{run_dir.name}: specs")
        print(f"specs: copied to docs/specs/{run_dir.name}/ and committed")


def pr_body(run_dir, wt, repo_url, base_branch, short=False):
    name, branch = run_dir.name, f"af/{run_dir.name}"
    log = git(wt, "log", "--no-merges", "--format=%h %s", f"{base_branch}..HEAD")
    log = [l.split(" ", 1) for l in log.splitlines() if l]
    saved = load_state(run_dir).get("tasks", {})
    used = set()
    body = f"Made by agentflow. Specs: [docs/specs/{name}/]({repo_url}/tree/{branch}/docs/specs/{name})\n"
    for m in json.loads((run_dir / "milestones.json").read_text()):
        spec_path = run_dir / "specs" / f"{m['id']}.md"
        tasks_path = run_dir / "specs" / f"{m['id']}.tasks.json"
        url = f"{repo_url}/blob/{branch}/docs/specs/{name}/{m['id']}.md"
        body += f"\n## {m['id']}: {m['title']}\n\n| Task | Spec section | PR | Commits |\n|---|---|---|---|\n"
        for t in json.loads(tasks_path.read_text()) if tasks_path.exists() else []:
            mine = [h for h, s in log if s.startswith(f"{m['id']} {t['id']}:")]
            used.update(mine)
            pr = saved.get(task_key(m["id"], t["id"]), {}).get("pr", "-")
            body += (f"| {t['id']} {t['title'][:70]} | [{t['section']}]({url}#{anchor(t['section'])}) | {pr} "
                     f"| {' '.join(mine) or '-'} |\n")
        if short:
            body += f"\n[Decisions]({url}#decisions)\n"
        elif spec_path.exists():
            body += f"\n### Decisions\n\n{spec_section_text(spec_path.read_text(), 'Decisions')}\n"
    other = [(h, s) for h, s in log if h not in used]
    if other:
        body += "\n## Other commits\n\n" + "".join(f"- {h} {s}\n" for h, s in other)
    if not short and len(body) > 60000:
        return pr_body(run_dir, wt, repo_url, base_branch, short=True)
    return body


def push(run_dir, cwd, branch, quiet=False):
    proc = git_proc(cwd, "push", "-q", "-u", "origin", branch)
    if proc.returncode:
        escalate(run_dir, "git push was rejected.", report=proc.stderr, stop=True)
    if not quiet:
        print(f"pushed {branch}")


def write_body(run_dir, wt, config):
    _, url, _ = gh(wt, "repo", "view", "--json", "url", "-q", ".url")
    path = run_dir / "pr_body.md"
    path.write_text(pr_body(run_dir, wt, url, config["base_branch"]))
    return path


def open_pr(run_dir, wt, config):
    """Push and open the PR once. Reuses a saved or existing PR."""
    push(run_dir, wt, f"af/{run_dir.name}")
    pr = load_state(run_dir).get("pr_url")
    if not pr:
        code, out, _ = gh(wt, "pr", "list", "--head", f"af/{run_dir.name}", "--json", "url", "-q", ".[0].url")
        pr = out if code == 0 and out.startswith("http") else None
    body = write_body(run_dir, wt, config)
    if pr:
        gh(wt, "pr", "edit", pr, "--body-file", str(body))
    else:
        idea = (run_dir / "idea.md").read_text().strip().splitlines()[0]
        code, out, err = gh(wt, "pr", "create", "--base", config["base_branch"], "--head", f"af/{run_dir.name}",
                            "--title", ("agentflow: " + idea)[:70], "--body-file", str(body))
        if code:
            escalate(run_dir, "gh pr create failed.", report=err or out, stop=True)
        pr = out.splitlines()[-1]
    save_state(run_dir, pr_url=pr, status="pr")
    print(f"PR: {pr}")
    return pr


def ci_report(wt, failing):
    report = ""
    for c in failing:
        report += f"check {c['name']}: {c['bucket']} {c.get('link', '')}\n"
        m = re.search(r"github\.com/.+/actions/runs/(\d+)", c.get("link", ""))
        if m:
            code, out, _ = gh(wt, "run", "view", m.group(1), "--log-failed")
            if code == 0:
                report += out[-3000:] + "\n"
    return report


def wait_ci(wt, pr, name, timeout=900, interval=30, sleep=None, now=None):
    """Poll until every check called `name` on the PR head is exactly pass.
    Returns ("pass" | "fail" | "stuck", report)."""
    sleep, now = sleep or pause, now or time.monotonic
    start, seen, last_err = now(), set(), ""
    while now() - start < timeout:
        head = git(wt, "rev-parse", "HEAD")
        _, pr_head, _ = gh(wt, "pr", "view", pr, "--json", "headRefOid", "-q", ".headRefOid")
        code, out, err = gh(wt, "pr", "checks", pr, "--json", "name,bucket,link")
        try:
            checks = json.loads(out) if out else []
        except json.JSONDecodeError:
            checks, last_err = [], err or out
        seen.update(c["name"] for c in checks)
        mine = [c for c in checks if c["name"] == name]
        if pr_head == head and mine:
            if any(c["bucket"] == "fail" for c in mine):
                return "fail", ci_report(wt, [c for c in mine if c["bucket"] == "fail"])
            if any(c["bucket"] in ("cancel", "skipping") for c in mine):
                return "stuck", ci_report(wt, mine)
            if all(c["bucket"] == "pass" for c in mine):
                print(f"  ci {name}: pass")
                return "pass", ""
        sleep(interval)
        checkpoint()
    return "stuck", f"no '{name}' pass within {timeout // 60} minutes. checks seen: {sorted(seen) or 'none'}. {last_err}"


def sync_pr(run_dir, wt, config, pr, last, full):
    """Bring the PR up to date with the worktree, running local checks first if HEAD moved."""
    commit_leftovers(wt, f"{run_dir.name}: uncommitted changes before resume")
    _, pr_head, _ = gh(wt, "pr", "view", pr, "--json", "headRefOid", "-q", ".headRefOid")
    if pr_head != git(wt, "rev-parse", "HEAD"):
        ok, report = run_checks(wt, config)
        if not ok:
            ok, report = fix_loop(run_dir, wt, config, last, pr_head, report, full, run_dir.name)
            if not ok:
                escalate(run_dir, "CI fixes: local checks still fail after the retry budget.", report=report, stop=True)
        copy_specs(run_dir, wt)
        open_pr(run_dir, wt, config)


def ci_loop(run_dir, wt, config, pr, last, full):
    """Wait for CI to pass on the PR head, fixing failures within one shared budget."""
    name = config.get("ci_check_name", "").strip()
    if not name:
        print("no CI check configured; local checks are the gate")
    while name:
        result, report = wait_ci(wt, pr, name)
        if result == "pass":
            break
        if result == "stuck":
            escalate(run_dir, "CI did not reach pass.", report=report, stop=True)
        print(f"  ci {name}: fail")
        head = git(wt, "rev-parse", "HEAD")
        ok, report = fix_loop(run_dir, wt, config, last, head, "CI failed:\n" + report, full, run_dir.name)
        if not ok:
            escalate(run_dir, "CI still fails after 3 tries and 1 on Opus.", report=report, stop=True)
        copy_specs(run_dir, wt)
        open_pr(run_dir, wt, config)


def finish(run_dir, wt, config, resumed=False):
    """Copy specs, open the PR, wait for CI (fixing failures within one shared budget), then the lessons phase."""
    state = load_state(run_dir)
    last = json.loads((run_dir / "milestones.json").read_text())[-1]["id"]
    full = section("You are fixing CI for this run", f"Specs are in docs/specs/{run_dir.name}/.") + \
        lessons_section(wt)
    if resumed and state.get("phase") == "lessons":
        lessons_phase(run_dir, wt, config, state["pr_url"], last, full)
        return
    if not (resumed and state.get("phase") == "ci"):
        save_state(run_dir, status="coded", phase="pr")
        commit_leftovers(wt, f"{run_dir.name}: uncommitted changes")
        copy_specs(run_dir, wt)
        pr = open_pr(run_dir, wt, config)
        save_state(run_dir, phase="ci", retries=0)
    else:
        pr = state["pr_url"]
        sync_pr(run_dir, wt, config, pr, last, full)
    ci_loop(run_dir, wt, config, pr, last, full)
    lessons_phase(run_dir, wt, config, pr, last, full)


# ---------- Phase 3: lessons ----------

def lessons_prompt(run_dir, wt):
    """What af-lessons sees: the current file and what this run taught. Empty sources are left out."""
    def part(title, text):
        return section(title, text.strip()[-LESSONS_SECTION_CHARS:]) if text.strip() else ""

    current = Path(wt) / ".agentflow" / "decisions.md"
    text = current.read_text() if current.exists() else ""
    prompt = part("Current decisions.md", text if text.strip() else "(none yet)")

    escalations = run_dir / "escalations.md"
    if escalations.exists():
        prompt += part("escalations.md", escalations.read_text())

    said_no = ""
    for path in sorted((run_dir / "verdicts").glob("*.json")):
        raw = path.read_text()
        verdict = json.loads(raw)
        if verdict["verdict"] != "pass" and verdict["blocking"]:
            said_no += f"## {path.name}\n\n{raw.strip()}\n\n"
    prompt += part("Verdicts where a critic said no", said_no)

    decided = ""
    for path in sorted((run_dir / "specs").glob("*.md")):
        lines = [l for l in path.read_text().splitlines() if l.startswith("- (coder) ")]
        if lines:
            decided += f"## {path.stem}\n\n" + "\n".join(lines) + "\n\n"
    prompt += part("Coder decisions", decided)

    return prompt + writing_rules() + f"Return the full new decisions.md. At most {LESSONS_WORDS} words of prose.\n"


def lessons_issues(text):
    """Script-check issues for a new decisions.md. An empty one would lose every lesson."""
    found = writing_issues(text, LESSONS_WORDS)
    if not text.strip():
        found.append(issue("whole document", "the reply is empty", "return the full decisions.md"))
    return found


def draft_lessons(run_dir, wt):
    """Get a decisions.md that passes the checks, kept in <run>/lessons.md. A saved reply is reused."""
    save_state(run_dir, phase="lessons")
    path = run_dir / "lessons.md"

    def ask_lessons(prompt):
        try:
            reply = call("lessons", prompt, run_dir, cwd=wt)
        except AgentError as e:
            escalate(run_dir, "af-lessons failed", report=str(e), stop=True)
        path.write_text(reply)

    if not path.exists():
        print("step lessons -> lessons.md")
        ask_lessons(lessons_prompt(run_dir, wt))
    save_state(run_dir, lessons="drafted")
    while True:
        text = path.read_text()
        issues = lessons_issues(text)
        if not issues:
            return text
        fixes = load_state(run_dir).get("lessons_fixes", 0)
        if fixes >= 2:
            escalate(run_dir, "decisions.md still breaks the writing checks after 2 fixes.", issues, stop=True)
        print(f"  lessons fix {fixes + 1}/2")
        ask_lessons(lessons_prompt(run_dir, wt) + section("Your previous output", text) +
                    section("Blocking issues to fix", json.dumps(issues, indent=2)) +
                    "Return the full revised file.\n")
        save_state(run_dir, lessons_fixes=fixes + 1)


def lessons_phase(run_dir, wt, config, pr, last, full):
    """Commit the new decisions.md, then sync the PR. The run is done only after CI passes on it."""
    if load_state(run_dir).get("lessons") != "committed":
        text = draft_lessons(run_dir, wt)
        name = ".agentflow/decisions.md"
        path = Path(wt) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(wt, "add", "-f", name)  # -f: the target may ignore it
        if git(wt, "diff", "--cached", "--name-only", "--", name):
            git(wt, "commit", "-q", "-m", f"{run_dir.name}: update {name}", "--", name)
            print(f"lessons: committed {name}")
        save_state(run_dir, lessons="committed", retries=0)  # CI after the lessons gets a fresh budget
    sync_pr(run_dir, wt, config, pr, last, full)
    ci_loop(run_dir, wt, config, pr, last, full)
    save_state(run_dir, status="done", phase=None)
    print(f"done. PR {pr} is green. You merge.")


# ---------- Run and resume ----------

def code_group(steps):
    return [s for s in steps if s["each"] == "milestone"]


def milestone_loop(steps, run_dir, target, wt, config, resumed=False):
    """For each milestone not yet coded: its spec, then its code. Returns "done" or "aborted"."""
    group = code_group(steps)
    state = load_state(run_dir)
    for m in json.loads((run_dir / "milestones.json").read_text()):
        if state.get("milestones", {}).get(m["id"]) == "coded":
            continue
        here = resumed and state.get("milestone") == m["id"]
        for step in group:
            if step["check"] == "code":
                code_milestone(step, m, run_dir, wt, config)
            elif m["id"] not in load_state(run_dir).get("specs", {}):
                save_state(run_dir, phase="spec", milestone=m["id"])
                if spec_milestone(step, m, run_dir, wt or target, resumed=here) == "aborted":
                    return "aborted"
        state = load_state(run_dir)
    return "done"


def lock(run_dir):
    path = run_dir / "run.lock"
    if path.exists():
        try:
            pid = int(path.read_text())
            os.kill(pid, 0)
            if pid != os.getpid():
                raise RuntimeError(f"run is in use by pid {pid}")
        except (ValueError, ProcessLookupError):
            pass
    path.write_text(str(os.getpid()))


def stopped_run(run_dir, how, resets=None):
    if resets:
        print(f"usage limit hit. it resets {resets}.")
    if how == "interrupted":
        save_state(run_dir, stopped="interrupted")
        # The newline moves past a typed ^C; a usage limit has none.
        print(("" if resets else "\n") + f"interrupted. continue with: agentflow resume {run_dir.name}")
    else:
        print(f"stopped. fix the cause, then: agentflow resume {run_dir.name}")
    print(f"run cost so far: ${total_cost(run_dir):.2f}")


def run(idea, target, deep=False):
    target = Path(target)
    af = target / ".agentflow"
    if not af.exists():
        sys.exit("no .agentflow/ here: run `agentflow init` first")
    steps = load_pipeline(af / "pipeline.toml")
    if deep and not any(s["deep"] for s in steps):
        sys.exit("error: pipeline has no deep steps: delete .agentflow/pipeline.toml and run agentflow init")
    config = read_config(target)
    reset_stop()
    coding = any(s["check"] == "code" for s in steps)
    run_dir = new_run_dir(af, idea)
    if coding:
        try:
            preflight(target, run_dir, config)
        except RuntimeError as e:
            shutil.rmtree(run_dir)
            sys.exit(f"error: {e}")
    (run_dir / "idea.md").write_text(idea.strip() + "\n")
    save_state(run_dir, status="planning", specs={}, milestones={}, deep=deep)
    lock(run_dir)
    print(f"run: {run_dir}")
    try:
        return run_dir, plan_and_code(steps, run_dir, target, config, coding, deep)
    except (KeyboardInterrupt, EOFError):
        stopped_run(run_dir, "interrupted")
        raise SystemExit(130)
    except UsageLimit as e:
        stopped_run(run_dir, "interrupted", e.resets)
        raise SystemExit(130)
    except Stop:
        stopped_run(run_dir, "escalated")
        raise SystemExit(1)
    finally:
        (run_dir / "run.lock").unlink(missing_ok=True)


def plan_and_code(steps, run_dir, target, config, coding, deep=False):
    for step in [s for s in steps if not s["each"] and (deep or not s["deep"])]:
        if deep and step["check"] == "overview":
            step = {**step, "cap": 3}
        job = {"step": step, "out": step["output"], "milestone": None}
        issues = run_step(job, run_dir, target)
        if issues:
            escalate(run_dir, f"`{job['out']}` still has blocking issues after its retry limit.", issues)
        if step["gate"] == "always" or issues:
            if gate(job, run_dir, target) == "aborted":
                return finish_aborted(run_dir)
    wt = None
    if coding:
        wt = make_worktree(target, run_dir, config)
        save_state(run_dir, branch=f"af/{run_dir.name}", worktree=str(wt))
    save_state(run_dir, status="ready")
    if milestone_loop(steps, run_dir, target, wt, config) == "aborted":
        return finish_aborted(run_dir)
    if coding:
        finish(run_dir, wt, config)
        print(f"run cost so far: ${total_cost(run_dir):.2f}")
        return "done"
    print(f"ready. run cost so far: ${total_cost(run_dir):.2f}")
    return "ready"


def finish_aborted(run_dir):
    save_state(run_dir, status="aborted")
    print(f"aborted. run cost so far: ${total_cost(run_dir):.2f}")
    return "aborted"


def find_run(target, name):
    af = Path(target) / ".agentflow"
    run_dir = Path(name) if Path(name).is_dir() else af / "runs" / name
    try:
        state = json.loads((run_dir / "state.json").read_text())
    except (OSError, json.JSONDecodeError):
        raise RuntimeError(f"no run {name}")
    return run_dir.resolve(), state


def resume(name, target):
    target = Path(target)
    try:
        run_dir, state = find_run(target, name)
        status = state.get("status")
        if status == "planning":
            raise RuntimeError("planning did not finish; start a new run")
        if status == "aborted":
            raise RuntimeError("run was aborted")
        if status == "done":
            print(f"already done: {state.get('pr_url')}")
            return run_dir, "done"
        wt = Path(state.get("worktree") or "")
        if not state.get("worktree") or not wt.exists():
            raise RuntimeError(f"worktree missing: {wt}")
        if git(wt, "rev-parse", "--abbrev-ref", "HEAD", check=False) != state["branch"]:
            raise RuntimeError(f"worktree is not on {state['branch']}")
        lock(run_dir)
    except RuntimeError as e:
        sys.exit(f"error: {e}")
    reset_stop()
    if state.get("stopped") == "escalated":
        save_state(run_dir, retries=0, lessons_fixes=0)
        for key, task in state.get("tasks", {}).items():
            if task.get("status") != "merged":
                save_task(run_dir, key, retries=0, conflicts=0, critic_rounds=0)
    save_state(run_dir, stopped=None, status=state["status"] if status != "escalated" else "coding")
    steps = load_pipeline(target / ".agentflow" / "pipeline.toml")
    config = read_config(target)
    print(f"resume: phase {state.get('phase')}, milestone {state.get('milestone')} "
          f"({', '.join(k for k, v in state.get('milestones', {}).items() if v == 'coded') or 'none'} coded)")
    try:
        if state.get("phase") not in ("pr", "ci", "lessons"):
            if milestone_loop(steps, run_dir, target, wt, config, resumed=True) == "aborted":
                return run_dir, finish_aborted(run_dir)
        finish(run_dir, wt, config, resumed=True)
        print(f"run cost so far: ${total_cost(run_dir):.2f}")
        return run_dir, "done"
    except (KeyboardInterrupt, EOFError):
        stopped_run(run_dir, "interrupted")
        raise SystemExit(130)
    except UsageLimit as e:
        stopped_run(run_dir, "interrupted", e.resets)
        raise SystemExit(130)
    except Stop:
        stopped_run(run_dir, "escalated")
        raise SystemExit(1)
    finally:
        (run_dir / "run.lock").unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="set up .agentflow/ in the current repo")
    c = sub.add_parser("call", help="run one agent (prompt from stdin)")
    c.add_argument("role")
    c.add_argument("--schema", help="path to a JSON schema for structured output")
    c.add_argument("--run", default=None, help="run directory for cost.jsonl")
    r = sub.add_parser("run", help="plan an idea, then code it and open a PR")
    r.add_argument("idea")
    r.add_argument("--deep", action="store_true", help="research and design before planning")
    s = sub.add_parser("resume", help="continue a stopped run")
    s.add_argument("run")
    args = parser.parse_args(argv)

    if args.cmd == "init":
        print(f"initialized {init(Path.cwd())}")
    elif args.cmd == "call":
        run_dir = args.run or Path.cwd() / ".agentflow" / "runs" / f"{datetime.date.today()}-adhoc"
        try:
            result = call(args.role, sys.stdin.read(), run_dir, args.schema)
        except AgentError as e:
            sys.exit(f"error: {e}")
        except UsageLimit as e:
            sys.exit(f"error: usage limit hit. it resets {e.resets}.")
        print(json.dumps(result, indent=2) if isinstance(result, dict) else result)
    else:
        try:
            if args.cmd == "run":
                run(args.idea, Path.cwd(), deep=args.deep)
            else:
                resume(args.run, Path.cwd())
        except (AgentError, RuntimeError) as e:
            sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
