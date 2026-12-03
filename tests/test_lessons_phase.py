"""The lessons phase after the final CI passes, with the fakes."""
from pathlib import Path

import pytest

import agentflow
from conftest import answers, commit_file, gh_log, sh, state_of

NAME = ".agentflow/decisions.md"


def full_run(proj, agents, monkeypatch):
    agents.coder = [commit_file("m1.txt", "m1 t1: make m1"), commit_file("m2.txt", "m2 t1: make m2")]
    answers(monkeypatch, "approve")
    return agentflow.run("make two files", proj)


def watch_final_ci(proj, monkeypatch):
    """Record (HEAD subject, saved status) at every CI wait on the final PR."""
    seen, real = [], agentflow.wait_ci

    def wait(wt, *a, **k):
        if "--" not in Path(wt).name:  # the run worktree, not a task's
            seen.append((sh(wt, "git", "log", "-1", "--format=%s"), state_of(proj)[1]["status"]))
        return real(wt, *a, **k)
    monkeypatch.setattr(agentflow, "wait_ci", wait)
    return seen


def test_lessons_are_committed_and_ci_passes_on_them_before_done(repo, agents, monkeypatch):
    seen = watch_final_ci(repo, monkeypatch)
    run_dir, status = full_run(repo, agents, monkeypatch)
    _, st = state_of(repo)
    wt = Path(st["worktree"])
    subject = f"{run_dir.name}: update {NAME}"
    assert status == "done" and st["status"] == "done" and st["lessons"] == "committed"
    assert sh(wt, "git", "log", "-1", "--format=%s") == subject
    assert sh(wt, "git", "show", f"HEAD:{NAME}") == "- Keep tests fast."
    assert sh(wt, "git", "rev-parse", "HEAD") == sh(wt, "git", "rev-parse", "@{u}")
    assert len(seen) == 2 and seen[-1][0] == subject and seen[-1][1] != "done"
    assert [a[:2] for a in gh_log(repo)].count(["pr", "edit"]) == 1


def test_unchanged_reply_makes_no_commit_but_still_polls_ci(repo, agents, monkeypatch):
    (repo / NAME).write_text("- Keep tests fast.\n")  # the same text the fake returns
    seen = watch_final_ci(repo, monkeypatch)
    run_dir, status = full_run(repo, agents, monkeypatch)
    _, st = state_of(repo)
    assert status == "done" and st["lessons"] == "committed"
    assert len(seen) == 2 and seen[0][0] == seen[1][0]
    assert f"update {NAME}" not in sh(st["worktree"], "git", "log", "--format=%s")
    assert [a[:2] for a in gh_log(repo)].count(["pr", "edit"]) == 0


def test_not_done_while_ci_after_the_lessons_is_stuck_and_resume_only_waits(repo, agents, monkeypatch):
    real = agentflow.wait_ci

    def stuck(wt, *a, **k):
        if "update" in sh(wt, "git", "log", "-1", "--format=%s"):
            return "stuck", "no checks"
        return real(wt, *a, **k)
    monkeypatch.setattr(agentflow, "wait_ci", stuck)
    with pytest.raises(SystemExit):
        full_run(repo, agents, monkeypatch)
    run_dir, st = state_of(repo)
    assert st["status"] == "escalated" and st["phase"] == "lessons" and st["lessons"] == "committed"
    monkeypatch.setattr(agentflow, "wait_ci", real)
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)
    assert status == "done" and state_of(repo)[1]["status"] == "done" and agents.calls[n:] == []


def test_resume_after_a_lessons_escalation_resets_the_fixes(repo, agents, monkeypatch):
    long = "# A\n" + "- w w w w w w w w w\n" * 31
    agents.lessons = [long, long, long]
    with pytest.raises(SystemExit):
        full_run(repo, agents, monkeypatch)
    run_dir, st = state_of(repo)
    assert st["phase"] == "lessons" and st["lessons_fixes"] == 2
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)  # the saved reply is still long: one fix, from a fresh count
    _, st = state_of(repo)
    assert status == "done" and agents.roles()[n:] == ["lessons"] and st["lessons_fixes"] == 1
    assert sh(st["worktree"], "git", "show", f"HEAD:{NAME}") == "- Keep tests fast."
