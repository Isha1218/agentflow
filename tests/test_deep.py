"""`run --deep` end to end, with the shipped pipeline.toml and the fakes."""
import json

import pytest

import agentflow
from conftest import PASS, answers, commit_file

BLOCK = {"verdict": "block", "blocking": [{"where": "Pitfalls", "issue": "none listed", "fix": "list some"}],
         "nits": []}
NOTES = ["researcher", "plan-critic", "architect", "plan-critic"]
PLANNING = ["planner", "plan-critic"]
BUILD = ["spec-writer", "plan-critic", "coder", "pr-critic"] * 2

# for tests that stop at the overview gate: max_parallel makes no difference there
planning_only = pytest.mark.parametrize("repo", [1], indirect=True, ids=["p1"])


def prompts(agents, role):
    return [c["prompt"] for c in agents.calls if c["role"] == role]


def state(run_dir):
    return json.loads((run_dir / "state.json").read_text())


def two_commits():
    return [commit_file("m1.txt", "m1 t1: make m1"), commit_file("m2.txt", "m2 t1: make m2")]


def test_deep_run_writes_notes_and_plans_from_them(repo, agents, monkeypatch):
    agents.coder = two_commits()
    answers(monkeypatch, "approve")  # the only gate is the overview's
    run_dir, status = agentflow.run("make two files", repo, deep=True)
    assert status == "done"
    assert agents.roles() == NOTES + PLANNING + BUILD + ["lessons"]
    assert state(run_dir)["deep"] is True
    research = (run_dir / "research.md").read_text()
    architecture = (run_dir / "architecture.md").read_text()
    assert "https://example.com/prior" in research and "one file" in architecture
    [architect] = prompts(agents, "architect")
    assert "\n# research.md\n" in architect and research.strip() in architect
    [planner] = prompts(agents, "planner")
    assert "\n# research.md\n" in planner and research.strip() in planner
    assert "\n# architecture.md\n" in planner and architecture.strip() in planner
    critics = prompts(agents, "plan-critic")
    assert "# Notes to review: research.md\n\n" + research in critics[0]
    assert "# Notes to review: architecture.md\n\n" + architecture in critics[1]
    assert "# Overview to review" in critics[2]


@planning_only
def test_notes_are_fixed_before_the_critic_sees_them(repo, agents, monkeypatch):
    long_sentence = " ".join(["word"] * 40) + ".\n"
    agents.researcher = [long_sentence, "Fixed: https://example.com/fixed\n"]
    answers(monkeypatch, "abort")
    run_dir, _ = agentflow.run("idea", repo, deep=True)
    assert agents.roles() == ["researcher"] + NOTES + PLANNING
    assert "Blocking issues to fix" in prompts(agents, "researcher")[1]
    assert long_sentence not in prompts(agents, "plan-critic")[0]
    assert (run_dir / "research.md").read_text() == "Fixed: https://example.com/fixed\n"


@planning_only
def test_approve_at_escalated_notes_gate_goes_on_to_the_architect(repo, agents, monkeypatch):
    agents.plan_critic = [BLOCK, BLOCK, PASS, PASS]
    answers(monkeypatch, "approve", "abort")  # the notes gate, then the overview gate
    run_dir, status = agentflow.run("idea", repo, deep=True)
    assert status == "aborted"
    assert agents.roles() == ["researcher", "plan-critic"] + NOTES + PLANNING
    assert "research.md" in (run_dir / "escalation.md").read_text()


def test_run_without_deep_is_unchanged(repo, agents, monkeypatch):
    agents.coder = two_commits()
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("make two files", repo)
    assert status == "done"
    assert agents.roles() == PLANNING + BUILD + ["lessons"]
    assert state(run_dir)["deep"] is False
    [planner] = prompts(agents, "planner")
    assert "\n# idea.md\n" in "\n" + planner
    assert "# research.md" not in planner and "# architecture.md" not in planner
    assert not (run_dir / "research.md").exists() and not (run_dir / "architecture.md").exists()
