"""A full run with and without decisions.md, with the fakes."""
import pytest

import agentflow
from conftest import answers, commit_file, sh

NAME = ".agentflow/decisions.md"
TITLE = "# Lessons from earlier runs (decisions.md)"
LESSONS = "- keep fakes in tests/\n- one file per store\n"


def full_run(repo, agents, monkeypatch):
    """Two milestones with one task each. Returns the run dir and the prompts by kind, without af-lessons'."""
    agents.coder = [commit_file("m1.txt", "m1 t1: make m1"), commit_file("m2.txt", "m2 t1: make m2")]
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("make two files", repo)
    assert status == "done"
    prompts = {}
    for c in agents.calls:
        kind = c["role"]
        if kind == "plan-critic":
            kind = "spec critic" if "# Spec to review:" in c["prompt"] else "plan-critic"
        prompts.setdefault(kind, []).append(c["prompt"])
    assert len(prompts.pop("lessons")) == 1  # it gets the file under its own title, not this section
    assert {k: len(v) for k, v in prompts.items()} == {
        "planner": 1, "plan-critic": 1, "spec-writer": 2, "spec critic": 2, "coder": 2, "pr-critic": 2}
    return run_dir, prompts


def test_every_prompt_gets_the_lessons(repo, agents, monkeypatch):
    (repo / NAME).write_text(LESSONS)  # untracked, so it has to travel through the run branch
    run_dir, prompts = full_run(repo, agents, monkeypatch)
    for kind, texts in prompts.items():
        for text in texts:
            assert f"{TITLE}\n\n{LESSONS}" in text, kind
            assert text.count(TITLE) == 1 and text.index(TITLE) < text.index("# Repo"), kind
    [added] = sh(repo, "git", "log", "--format=%H", f"--grep=: add {NAME}", f"af/{run_dir.name}").split()
    assert sh(repo, "git", "show", f"{added}:{NAME}") == LESSONS.strip()
    assert not (repo / NAME).exists()


@pytest.mark.parametrize("text", [None, "# Decisions\n"], ids=["missing", "headings"])
def test_no_prompt_mentions_lessons_without_them(repo, agents, monkeypatch, text):
    if text:
        (repo / NAME).write_text(text)
    run_dir, prompts = full_run(repo, agents, monkeypatch)
    for kind, texts in prompts.items():
        for prompt in texts:
            assert TITLE not in prompt and "decisions.md" not in prompt, kind
    assert sh(repo, "git", "log", "--format=%s", f"--grep=: add {NAME}", f"af/{run_dir.name}") == ""
    assert (repo / NAME).exists() == bool(text)
