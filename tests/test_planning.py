import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentflow

GOOD_TASKS = [{"id": "t1", "title": "a", "deps": [], "hard": False, "test": "run it"},
              {"id": "t2", "title": "b", "deps": ["t1"], "hard": True, "test": "run it"}]


def spec(tasks=GOOD_TASKS, raw=None):
    body = raw if raw is not None else json.dumps(tasks)
    return f"## Plan\nx\n\n## Architecture\ny\n\n## Tasks\n```json\n{body}\n```\n"


PASS = {"verdict": "pass", "blocking": [], "nits": []}
BLOCK = {"verdict": "block", "blocking": [{"where": "Plan", "issue": "missing", "fix": "add"}], "nits": []}


@pytest.fixture
def agents(monkeypatch):
    """Script agent replies per role; record every call."""
    script = {"planner": [], "plan-critic": []}
    calls = []

    def fake_call(role, prompt, run_dir, schema=None, cwd=None):
        calls.append((role, prompt))
        return script[role].pop(0)

    monkeypatch.setattr(agentflow, "call", fake_call)
    return script, calls


@pytest.fixture
def target(tmp_path):
    agentflow.init(tmp_path)
    return tmp_path


def answers(monkeypatch, *replies):
    it = iter(replies)
    monkeypatch.setattr("builtins.input", lambda _: next(it))


def roles(calls):
    return [c[0] for c in calls]


# ----- extract_tasks -----

def test_extract_tasks_ok():
    assert agentflow.extract_tasks(spec()) == (GOOD_TASKS, [])


@pytest.mark.parametrize("text, msg", [
    ("## Plan\nno tasks", "no '## Tasks'"),
    (spec(raw="{nope"), "does not parse"),
    (spec(raw="[]"), "non-empty"),
    (spec([{**GOOD_TASKS[0], "test": " "}]), "'test' is empty"),
    (spec([{**GOOD_TASKS[0], "deps": ["zz"]}]), "unknown dep"),
    (spec([GOOD_TASKS[0], GOOD_TASKS[0]]), "unique"),
    (spec([{**GOOD_TASKS[0], "hard": "no"}]), "'hard' must be a bool"),
    (spec([{**GOOD_TASKS[0], "deps": ["t2"]}, GOOD_TASKS[1]]), "cycle"),
    (spec([{**GOOD_TASKS[0], "deps": ["t1"]}]), "cycle"),
])
def test_extract_tasks_errors(text, msg):
    tasks, errors = agentflow.extract_tasks(text)
    assert tasks is None and any(msg in e for e in errors), errors


# ----- critic loop -----

def test_pass_first_round_then_approve(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("build a thing", target)
    assert status == "approved"
    assert roles(calls) == ["planner", "plan-critic"]
    assert json.loads((run_dir / "tasks.json").read_text()) == GOOD_TASKS
    assert json.loads((run_dir / "state.json").read_text()) == {"status": "approved"}
    assert "build a thing" in calls[0][1]
    assert not (run_dir / "escalation.md").exists()


def test_block_then_revise_then_pass(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec(), spec()]
    script["plan-critic"] = [BLOCK, PASS]
    answers(monkeypatch, "approve")
    run_dir, _ = agentflow.run("idea", target)
    assert roles(calls) == ["planner", "plan-critic", "planner", "plan-critic"]
    assert '"missing"' in calls[2][1]  # blocking list reaches the planner
    assert len(list((run_dir / "verdicts").iterdir())) == 2
    assert not (run_dir / "escalation.md").exists()


def test_cap_reached_escalates_before_gate(target, agents, monkeypatch, capsys):
    script, calls = agents
    script["planner"] = [spec(), spec()]
    script["plan-critic"] = [BLOCK, BLOCK]
    answers(monkeypatch, "abort")
    run_dir, status = agentflow.run("idea", target)
    assert roles(calls) == ["planner", "plan-critic", "planner", "plan-critic"]  # cap 2: no 3rd critic
    assert "missing" in (run_dir / "escalation.md").read_text()
    assert "\a" in capsys.readouterr().out
    assert status == "aborted"


def test_bad_tasks_fixed_before_critic_sees_spec(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec(raw="{nope"), spec()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "approve")
    agentflow.run("idea", target)
    assert roles(calls) == ["planner", "planner", "plan-critic"]
    assert "does not parse" in calls[1][1]


def test_tasks_never_valid_escalates_without_critic(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec(raw="{nope")] * 3
    answers(monkeypatch, "abort")
    run_dir, _ = agentflow.run("idea", target)
    assert "plan-critic" not in roles(calls)
    assert "does not parse" in (run_dir / "escalation.md").read_text()


# ----- gate -----

def test_gate_edit_revises_and_rechecks(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec(), spec()]
    script["plan-critic"] = [PASS, PASS]
    answers(monkeypatch, "hmm", "edit use sqlite", "approve")
    _, status = agentflow.run("idea", target)
    assert status == "approved"
    assert roles(calls) == ["planner", "plan-critic", "planner", "plan-critic"]
    assert "use sqlite" in calls[2][1]


def test_gate_edit_blocked_escalates_and_asks_again(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec(), spec()]
    script["plan-critic"] = [PASS, BLOCK]
    answers(monkeypatch, "edit drop tests", "approve")
    run_dir, status = agentflow.run("idea", target)
    assert (run_dir / "escalation.md").exists()
    assert status == "approved"


def test_run_requires_init(tmp_path):
    with pytest.raises(SystemExit):
        agentflow.run("idea", tmp_path)


def test_slugify():
    assert agentflow.slugify("Add a Dark-mode toggle to settings page!") == "add-a-dark-mode-toggle"
    assert agentflow.slugify("!!!") == "run"


def test_cli_run(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [spec()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "approve")
    monkeypatch.chdir(target)
    agentflow.main(["run", "an idea"])
    assert roles(calls) == ["planner", "plan-critic"]


def test_gate_lists_tasks(target, agents, monkeypatch, capsys):
    script, _ = agents
    script["planner"] = [spec()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "approve")
    agentflow.run("idea", target)
    out = capsys.readouterr().out
    assert "t1: a" in out and "t2 [hard]: b (after t1)" in out
