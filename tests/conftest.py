import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentflow

HERE = Path(__file__).resolve().parent
PASS = {"verdict": "pass", "blocking": [], "nits": []}
SPEC_HEADS = [h for h in agentflow.SPEC_HEADINGS if h not in ("Overview changes", "Tasks")]


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def overview(ids=("m1", "m2")):
    ms = [{"id": i, "title": f"part {i}", "done": "works"} for i in ids]
    return f"## Goals\nBuild it.\n\n## Architecture\nOne file.\n\n## Milestones\n```json\n{json.dumps(ms)}\n```\n"


def spec(mid):
    tasks = [{"id": "t1", "title": f"make {mid}", "deps": [], "hard": False, "section": "Behavior", "test": "file exists"}]
    body = "".join(f"## {h}\nShort.\n\n" for h in SPEC_HEADS)
    return body + f"## Overview changes\nNone\n\n## Tasks\n```json\n{json.dumps(tasks)}\n```\n"


def commit_file(name, message=None, decisions="None"):
    """A coder action: write a file in cwd and commit it."""
    def act(cwd):
        (Path(cwd) / name).write_text("x\n")
        if message:
            sh(cwd, "git", "add", "-A")
            sh(cwd, "git", "commit", "-q", "-m", message)
        return f"done\n\n## Decisions\n- {decisions}\n" if decisions != "None" else "done\n\n## Decisions\nNone\n"
    return act


class Agents:
    """Scripted agents. Coder entries are callables run in the coder's cwd.
    coder_by_task maps a task key to its own list; other coder calls pop `coder` in order.
    pr_critic entries are verdicts, exceptions or callables of cwd that return one; when empty it passes.
    researcher, architect and plan_critic entries are popped in order; when empty they give notes or pass.
    lessons entries are replies or exceptions, popped in order; when empty it gives one short lesson."""

    def __init__(self):
        self.calls = []
        self.coder = []
        self.coder_by_task = {}
        self.pr_critic = []
        self.plan_critic = []
        self.researcher = []
        self.architect = []
        self.lessons = []
        self.ids = {"m1": ["m1"], "m2": ["m2"]}

    def __call__(self, role, prompt, run_dir, schema=None, cwd=None, session=None, model=None):
        self.calls.append({"role": role, "prompt": prompt, "cwd": cwd, "model": model,
                           "session": dict(session) if session is not None else None})
        if role == "researcher":
            return self.researcher.pop(0) if self.researcher else "Prior art: https://example.com/prior\n"
        if role == "architect":
            return self.architect.pop(0) if self.architect else "Design: keep it in one file.\n"
        if role == "lessons":
            reply = self.lessons.pop(0) if self.lessons else "- Keep tests fast.\n"
            if isinstance(reply, BaseException):
                raise reply
            return reply
        if role == "planner":
            return overview()
        if role == "plan-critic":
            return self.plan_critic.pop(0) if self.plan_critic else PASS
        if role == "spec-writer":
            mid = re.search(r'"id": "(m\d)"', prompt.split("# Milestone")[-1]).group(1)
            return spec(mid)
        if role == "pr-critic":
            reply = self.pr_critic.pop(0) if self.pr_critic else PASS
            reply = reply(cwd) if callable(reply) else reply
            if isinstance(reply, BaseException):
                raise reply
            return reply
        queue = next((q for key, q in self.coder_by_task.items() if Path(cwd).name.endswith(f"--{key}")),
                     self.coder)
        action = queue.pop(0)
        result = action(cwd)
        if isinstance(result, BaseException):
            raise result
        return result

    def roles(self):
        return [c["role"] for c in self.calls]


import re  # noqa: E402


@pytest.fixture(autouse=True)
def no_leftover_stop():
    """STOP is global: a test that stops a run must not stop the next test."""
    agentflow.reset_stop()
    yield
    agentflow.reset_stop()


@pytest.fixture
def agents(monkeypatch):
    a = Agents()
    monkeypatch.setattr(agentflow, "call", a)
    return a


@pytest.fixture(params=[1, 3], ids=["p1", "p3"])
def repo(tmp_path, monkeypatch, request):
    """A project with an origin and a fake gh, run once with each max_parallel."""
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    proj = tmp_path / "proj"
    proj.mkdir()
    sh(proj, "git", "init", "-q", "-b", "main")
    (proj / "README.md").write_text("hi\n")
    agentflow.init(proj)
    set_config(proj, max_parallel=request.param)
    sh(proj, "git", "add", "-A")
    sh(proj, "git", "commit", "-q", "-m", "init")
    sh(proj, "git", "remote", "add", "origin", str(origin))
    sh(proj, "git", "push", "-q", "-u", "origin", "main")
    log, checks = tmp_path / "gh.log", tmp_path / "checks.json"
    checks.write_text('["pass"]')
    monkeypatch.setenv("AGENTFLOW_GH", str(HERE / "fake_gh.py"))
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.setenv("FAKE_GH_CHECKS", str(checks))
    monkeypatch.setattr(agentflow.time, "sleep", lambda s: None)
    monkeypatch.setattr(agentflow, "pause", lambda s: None)
    return proj


def set_config(proj, **kw):
    path = proj / ".agentflow" / "config.toml"
    text = path.read_text()
    for k, v in kw.items():
        value = v if isinstance(v, (int, float)) else f'"{v}"'
        text = re.sub(rf'^{k} = .*$', f'{k} = {value}', text, flags=re.M)
    path.write_text(text)


def gh_log(proj):
    path = proj.parent / "gh.log"
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def answers(monkeypatch, *replies):
    it = iter(replies)

    def fake_input(_):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    monkeypatch.setattr("builtins.input", fake_input)


def state_of(proj):
    run_dir = sorted((proj / ".agentflow" / "runs").iterdir())[-1]
    return run_dir, json.loads((run_dir / "state.json").read_text())
