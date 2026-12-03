import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentflow

MS = [{"id": "m1", "title": "first", "done": "it works"}, {"id": "m2", "title": "second", "done": "it works"}]
TASKS = [{"id": "t1", "title": "a", "deps": [], "hard": False, "section": "Behavior", "test": "run it"}]
PASS = {"verdict": "pass", "blocking": [], "nits": []}
BLOCK = {"verdict": "block", "blocking": [{"where": "Goals", "issue": "missing", "fix": "add"}], "nits": []}


def overview(ms=MS, raw=None):
    body = raw if raw is not None else json.dumps(ms)
    return f"## Goals\nBuild it.\n\n## Architecture\nOne file.\n\n## Milestones\n```json\n{body}\n```\n"


def spec(changes="None", tasks=TASKS):
    parts = "".join(f"## {h}\nShort.\n\n" for h in agentflow.SPEC_HEADINGS if h not in ("Overview changes", "Tasks"))
    return parts + f"## Overview changes\n{changes}\n\n## Tasks\n```json\n{json.dumps(tasks)}\n```\n"


@pytest.fixture
def agents(monkeypatch):
    """Script agent replies per role; record every call."""
    script = {"planner": [], "spec-writer": [], "plan-critic": []}
    calls = []

    def fake_call(role, prompt, run_dir, schema=None, cwd=None):
        calls.append((role, prompt))
        return script[role].pop(0)

    monkeypatch.setattr(agentflow, "call", fake_call)
    return script, calls


PLANNING_ONLY = """
[[step]]
role = "planner"
inputs = ["idea.md"]
output = "overview.md"
critic = "plan-critic"
check = "overview"

[[step]]
role = "spec-writer"
inputs = ["idea.md", "overview.md"]
output = "specs/{id}.md"
critic = "plan-critic"
check = "spec"
each = "milestone"
gate = "auto"
"""


@pytest.fixture
def target(tmp_path):
    agentflow.init(tmp_path)
    (tmp_path / ".agentflow" / "pipeline.toml").write_text(PLANNING_ONLY)
    return tmp_path


def answers(monkeypatch, *replies):
    it = iter(replies)

    def fake_input(_):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    monkeypatch.setattr("builtins.input", fake_input)


def roles(calls):
    return [c[0] for c in calls]


def state(run_dir):
    return json.loads((run_dir / "state.json").read_text())


def happy(script, n_specs=2):
    script["planner"] = [overview()]
    script["spec-writer"] = [spec() for _ in range(n_specs)]
    script["plan-critic"] = [PASS] * (1 + n_specs)


# ----- the main flow -----

def test_overview_then_clean_specs_go_ahead(target, agents, monkeypatch, capsys):
    script, calls = agents
    happy(script)
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("build a thing", target)
    assert status == "ready"
    assert roles(calls) == ["planner", "plan-critic", "spec-writer", "plan-critic", "spec-writer", "plan-critic"]
    assert state(run_dir)["status"] == "ready"
    assert state(run_dir)["specs"] == {"m1": "auto", "m2": "auto"}
    assert json.loads((run_dir / "milestones.json").read_text()) == MS
    assert json.loads((run_dir / "specs" / "m1.tasks.json").read_text()) == TASKS
    out = capsys.readouterr().out
    assert "m1: first" in out and "spec m2: critic OK, no overview changes. Going ahead." in out


def test_spec_with_overview_change_stops_at_spec_gate(target, agents, monkeypatch, capsys):
    script, calls = agents
    happy(script, 1)
    script["planner"] = [overview(MS[:1])]
    script["spec-writer"] = [spec("Version moves to pyproject.toml.")]
    answers(monkeypatch, "approve", "approve")
    run_dir, status = agentflow.run("idea", target)
    assert status == "ready"
    assert state(run_dir)["specs"] == {"m1": "approved"}
    assert "changes the overview" in capsys.readouterr().out
    text = (run_dir / "overview.md").read_text()
    assert "## Approved changes" in text and "Version moves to pyproject.toml." in text


def test_spec_critic_still_no_escalates_then_spec_gate(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [overview(MS[:1])]
    script["spec-writer"] = [spec(), spec()]
    script["plan-critic"] = [PASS, BLOCK, BLOCK]
    answers(monkeypatch, "approve", "approve")
    run_dir, status = agentflow.run("idea", target)
    assert (run_dir / "escalation.md").exists()
    assert state(run_dir)["specs"] == {"m1": "approved"}


def test_abort_at_spec_gate_stops_later_specs(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [overview()]
    script["spec-writer"] = [spec("Big change.")]
    script["plan-critic"] = [PASS, PASS]
    answers(monkeypatch, "approve", "abort")
    run_dir, status = agentflow.run("idea", target)
    assert status == "aborted" and state(run_dir)["status"] == "aborted"
    assert roles(calls).count("spec-writer") == 1


def test_abort_at_overview_gate(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [overview()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "abort")
    _, status = agentflow.run("idea", target)
    assert status == "aborted" and "spec-writer" not in roles(calls)


# ----- broken milestones -----

def test_invalid_milestones_refuse_approve_until_edit_fixes_them(target, agents, monkeypatch, capsys):
    script, calls = agents
    script["planner"] = [overview(raw="{nope")] * 3 + [overview(MS[:1])]
    script["plan-critic"] = [PASS, PASS]
    script["spec-writer"] = [spec()]
    answers(monkeypatch, "approve", "edit fix the json", "approve")
    run_dir, status = agentflow.run("idea", target)
    out = capsys.readouterr().out
    assert "cannot approve: milestones are invalid" in out
    assert status == "ready"
    assert roles(calls)[:3] == ["planner"] * 3  # no critic while the JSON is broken


def test_edit_that_breaks_milestones_deletes_the_list(target, agents, monkeypatch, capsys):
    script, calls = agents
    script["planner"] = [overview(), overview(raw="[]"), overview(raw="[]"), overview(raw="[]")]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "edit drop milestones", "approve", "abort")
    run_dir, status = agentflow.run("idea", target)
    assert not (run_dir / "milestones.json").exists()
    assert "cannot approve" in capsys.readouterr().out
    assert status == "aborted"


# ----- what agents see -----

def test_later_spec_sees_earlier_spec_overview_and_milestone(target, agents, monkeypatch):
    script, calls = agents
    happy(script)
    answers(monkeypatch, "approve")
    agentflow.run("idea", target)
    m2_prompt = [p for r, p in calls if r == "spec-writer"][1]
    assert "# Earlier specs (planned, not built)" in m2_prompt and "## Spec m1" in m2_prompt
    assert "## Goals" in m2_prompt and '"id": "m2"' in m2_prompt
    m1_prompt = [p for r, p in calls if r == "spec-writer"][0]
    assert "Earlier specs" not in m1_prompt


def test_prompts_get_writing_rules_and_critic_labels(target, agents, monkeypatch):
    script, calls = agents
    happy(script, 1)
    script["planner"] = [overview(MS[:1])]
    answers(monkeypatch, "approve")
    agentflow.run("idea", target)
    critic_prompts = [p for r, p in calls if r == "plan-critic"]
    assert "# Overview to review" in critic_prompts[0]
    assert "# Spec to review: m1" in critic_prompts[1] and "## Goals" in critic_prompts[1]
    assert "# Writing rules" in calls[0][1]
    assert "# Writing rules" not in critic_prompts[0]


def test_empty_repo_is_stated(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [overview()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "abort")
    agentflow.run("idea", target)
    assert all("# Repo: empty" in p for _, p in calls)


def test_non_empty_repo_lists_files(target, agents, monkeypatch):
    (target / "app.py").write_text("x")
    script, calls = agents
    script["planner"] = [overview()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "abort")
    agentflow.run("idea", target)
    assert "1 files. Top level: app.py" in calls[0][1]


# ----- notes files -----

def notes_job(name="research.md", inputs=("idea.md",)):
    step = {"role": "planner", "inputs": list(inputs), "output": name, "critic": "plan-critic",
            "check": "notes", "gate": "auto", "cap": 2, "each": None}
    return {"step": step, "out": name, "milestone": None}


def test_context_skips_missing_inputs(tmp_path):
    (tmp_path / "idea.md").write_text("the idea")
    text = agentflow.context(notes_job(inputs=["idea.md", "research.md"]), tmp_path, tmp_path)
    assert "# idea.md" in text and "the idea" in text
    assert "research.md" not in text


def test_critic_label_for_notes():
    assert agentflow.critic_label(notes_job()) == "# Notes to review: research.md"
    assert agentflow.critic_label(notes_job("architecture.md")) == "# Notes to review: architecture.md"


def test_approve_at_escalated_notes_gate_needs_no_milestones(tmp_path, agents, monkeypatch, capsys):
    script, calls = agents
    script["planner"] = ["Some notes.\n", "Some notes.\n"]
    script["plan-critic"] = [BLOCK, BLOCK]
    (tmp_path / "idea.md").write_text("idea")
    job = notes_job()
    assert agentflow.run_step(job, tmp_path, tmp_path) == BLOCK["blocking"]
    answers(monkeypatch, "approve")
    assert agentflow.gate(job, tmp_path, tmp_path) == "approved"
    assert not (tmp_path / "milestones.json").exists()
    out = capsys.readouterr().out
    assert f"research.md: {tmp_path / 'research.md'}" in out and "cannot approve" not in out


# ----- script checks before the critic -----

def test_long_overview_is_fixed_before_critic(target, agents, monkeypatch):
    script, calls = agents
    wordy = overview().replace("Build it.", "Build it. " * 300)
    script["planner"] = [wordy, overview()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch, "abort")
    agentflow.run("idea", target)
    assert roles(calls) == ["planner", "planner", "plan-critic"]
    assert "words of prose" in calls[1][1]


def test_missing_spec_heading_is_fixed_before_critic(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [overview(MS[:1])]
    script["spec-writer"] = [spec().replace("## Edge cases", "## Edgy"), spec()]
    script["plan-critic"] = [PASS, PASS]
    answers(monkeypatch, "approve")
    agentflow.run("idea", target)
    assert roles(calls) == ["planner", "plan-critic", "spec-writer", "spec-writer", "plan-critic"]
    assert "missing required heading '## Edge cases'" in calls[3][1]


# ----- M1 known gaps -----

def test_same_minute_run_gets_suffix(target, agents, monkeypatch):
    script, calls = agents
    script["planner"] = [overview(), overview()]
    script["plan-critic"] = [PASS, PASS]
    answers(monkeypatch, "abort", "abort")
    fixed = agentflow.datetime.datetime(2026, 1, 1, 9, 0)
    monkeypatch.setattr(agentflow.datetime, "datetime", type("D", (), {"now": staticmethod(lambda: fixed)}))
    a, _ = agentflow.run("same idea", target)
    b, _ = agentflow.run("same idea", target)
    assert b.name == a.name + "-2"


def test_eof_at_gate_interrupts_not_aborts(target, agents, monkeypatch, capsys):
    script, calls = agents
    script["planner"] = [overview()]
    script["plan-critic"] = [PASS]
    answers(monkeypatch)
    with pytest.raises(SystemExit) as e:
        agentflow.run("idea", target)
    assert e.value.code == 130
    run_dir = next((target / ".agentflow" / "runs").iterdir())
    assert state(run_dir)["stopped"] == "interrupted" and state(run_dir)["status"] != "aborted"
    assert "agentflow resume" in capsys.readouterr().out


def test_run_requires_init(tmp_path):
    with pytest.raises(SystemExit):
        agentflow.run("idea", tmp_path)


def test_cli_run(target, agents, monkeypatch):
    script, calls = agents
    happy(script)
    answers(monkeypatch, "approve")
    monkeypatch.chdir(target)
    agentflow.main(["run", "an idea"])
    assert roles(calls)[0] == "planner"


# ----- --deep -----

DEEP_STEPS = """
[[step]]
role = "researcher"
inputs = ["idea.md"]
output = "research.md"
critic = "plan-critic"
check = "notes"
deep = true
gate = "auto"

[[step]]
role = "architect"
inputs = ["idea.md", "research.md"]
output = "architecture.md"
critic = "plan-critic"
check = "notes"
deep = true
gate = "auto"
"""


@pytest.fixture
def deep_target(target):
    (target / ".agentflow" / "pipeline.toml").write_text(DEEP_STEPS + PLANNING_ONLY)
    return target


def deep_script(script):
    happy(script, 1)
    script["planner"] = [overview(MS[:1])]
    script["researcher"] = ["Notes on prior art.\n"]
    script["architect"] = ["Notes on design.\n"]
    script["plan-critic"] = [PASS] * 4


def test_run_without_deep_skips_deep_steps(deep_target, agents, monkeypatch):
    script, calls = agents
    happy(script)
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("idea", deep_target)
    assert status == "ready"
    assert roles(calls) == ["planner", "plan-critic", "spec-writer", "plan-critic", "spec-writer", "plan-critic"]
    assert state(run_dir)["deep"] is False
    assert not (run_dir / "research.md").exists() and not (run_dir / "architecture.md").exists()


def test_deep_run_does_notes_steps_first_without_asking(deep_target, agents, monkeypatch):
    script, calls = agents
    deep_script(script)
    answers(monkeypatch, "approve")  # the only gate is the overview's
    run_dir, status = agentflow.run("idea", deep_target, deep=True)
    assert status == "ready"
    assert roles(calls) == ["researcher", "plan-critic", "architect", "plan-critic", "planner", "plan-critic",
                            "spec-writer", "plan-critic"]
    assert state(run_dir)["deep"] is True
    assert (run_dir / "research.md").exists() and (run_dir / "architecture.md").exists()


@pytest.mark.parametrize("deep", [True, False])
def test_overview_gets_a_third_critic_round_only_with_deep(deep_target, agents, monkeypatch, deep):
    script, calls = agents
    deep_script(script)
    script["planner"] = [overview(MS[:1])] * 3
    notes = [PASS, PASS] if deep else []
    script["plan-critic"] = notes + [BLOCK, BLOCK] + ([PASS] if deep else []) + [PASS]
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("idea", deep_target, deep=deep)
    assert status == "ready"
    assert roles(calls).count("planner") == (3 if deep else 2)
    assert (run_dir / "escalation.md").exists() is not deep


def test_deep_with_no_deep_steps_exits_before_any_call(target, agents):
    _, calls = agents
    with pytest.raises(SystemExit) as e:
        agentflow.run("idea", target, deep=True)
    assert e.value.code == ("error: pipeline has no deep steps: "
                            "delete .agentflow/pipeline.toml and run agentflow init")
    assert not calls
    assert not list((target / ".agentflow" / "runs").iterdir())


def test_cli_run_deep(deep_target, agents, monkeypatch):
    script, calls = agents
    deep_script(script)
    answers(monkeypatch, "approve")
    monkeypatch.chdir(deep_target)
    agentflow.main(["run", "--deep", "an idea"])
    assert roles(calls)[0] == "researcher"


def test_slugify():
    assert agentflow.slugify("Add a Dark-mode toggle to settings page!") == "add-a-dark-mode-toggle"
    assert agentflow.slugify("!!!") == "run"
