"""The lessons phase after the final CI passes, with the fakes."""
import json
from pathlib import Path

import pytest

import agentflow
from conftest import answers, commit_file, gh_log, sh, state_of

NAME = ".agentflow/decisions.md"
REPLY = "- Keep tests fast."  # the fake's default lesson, as git shows it
LONG = "# A\n" + "- w w w w w w w w w\n" * 31


def full_run(proj, agents, monkeypatch, *ci_fixes):
    agents.coder = [commit_file("m1.txt", "m1 t1: make m1"), commit_file("m2.txt", "m2 t1: make m2"), *ci_fixes]
    answers(monkeypatch, "approve")
    return agentflow.run("make two files", proj)


def stopped_full_run(proj, agents, monkeypatch, code, *ci_fixes):
    with pytest.raises(SystemExit) as e:
        full_run(proj, agents, monkeypatch, *ci_fixes)
    assert e.value.code == code
    return state_of(proj)


def watch_final_ci(proj, monkeypatch):
    """Record (HEAD subject, saved status) at every CI wait on the final PR."""
    seen, real = [], agentflow.wait_ci

    def wait(wt, *a, **k):
        if "--" not in Path(wt).name:  # the run worktree, not a task's
            seen.append((sh(wt, "git", "log", "-1", "--format=%s"), state_of(proj)[1]["status"]))
        return real(wt, *a, **k)
    monkeypatch.setattr(agentflow, "wait_ci", wait)
    return seen


def watch_pushes(monkeypatch, agents):
    """Record the HEAD subject of every push made after af-lessons was first called."""
    seen, real = [], agentflow.push

    def push(run_dir, cwd, *a, **k):
        if "lessons" in agents.roles():
            seen.append(sh(cwd, "git", "log", "-1", "--format=%s"))
        return real(run_dir, cwd, *a, **k)
    monkeypatch.setattr(agentflow, "push", push)
    return seen


def set_checks(proj, *buckets):
    (proj.parent / "checks.json").write_text(json.dumps(buckets))


def checks_after_lessons(proj, agents, monkeypatch, *buckets):
    """Change what the fake CI reports from the moment af-lessons is called."""
    def call(role, *a, **k):
        if role == "lessons":
            set_checks(proj, *buckets)
        return agents(role, *a, **k)
    monkeypatch.setattr(agentflow, "call", call)


def subject_of(run_dir):
    return f"{run_dir.name}: update {NAME}"


def assert_done_and_pushed(proj, status):
    """Done, with the lessons commit in the worktree history and the PR branch at its HEAD."""
    run_dir, st = state_of(proj)
    wt = st["worktree"]
    assert status == "done" and st["status"] == "done" and st["lessons"] == "committed"
    assert sh(wt, "git", "log", "--format=%s").splitlines().count(subject_of(run_dir)) == 1
    remote = sh(proj, "git", "ls-remote", "origin", f"refs/heads/af/{run_dir.name}").split()[0]
    assert remote == sh(wt, "git", "rev-parse", "HEAD")


def test_lessons_are_committed_and_ci_passes_on_them_before_done(repo, agents, monkeypatch):
    seen = watch_final_ci(repo, monkeypatch)
    pushes = watch_pushes(monkeypatch, agents)
    run_dir, status = full_run(repo, agents, monkeypatch)
    wt = Path(state_of(repo)[1]["worktree"])
    subject = subject_of(run_dir)
    assert_done_and_pushed(repo, status)
    assert agents.roles()[-1] == "lessons" and agents.roles().count("lessons") == 1
    assert sh(wt, "git", "log", "-1", "--format=%s") == subject
    assert sh(wt, "git", "show", f"HEAD:{NAME}") == REPLY
    assert pushes == [subject]
    assert len(seen) == 2 and seen[-1][0] == subject and seen[-1][1] != "done"
    log = [a[:2] for a in gh_log(repo)]
    assert log.count(["pr", "edit"]) == 1
    assert ["pr", "checks"] in log[log.index(["pr", "edit"]):]


def test_a_long_reply_is_fixed_then_committed(repo, agents, monkeypatch):
    agents.lessons = [LONG, "- Be brief.\n"]
    _, status = full_run(repo, agents, monkeypatch)
    assert_done_and_pushed(repo, status)
    assert agents.roles()[-2:] == ["lessons", "lessons"] and agents.roles().count("lessons") == 2
    assert sh(state_of(repo)[1]["worktree"], "git", "show", f"HEAD:{NAME}") == "- Be brief."


def test_three_long_replies_escalate_and_commit_nothing(repo, agents, monkeypatch):
    agents.lessons = [LONG, LONG, LONG]
    pushes = watch_pushes(monkeypatch, agents)
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 1)
    assert agents.roles().count("lessons") == 3
    assert st["stopped"] == "escalated" and st["status"] == "escalated"
    block = (run_dir / "escalations.md").read_text()
    assert "## Escalation " in block and "decisions.md still breaks the writing checks after 2 fixes." in block
    assert subject_of(run_dir) not in sh(st["worktree"], "git", "log", "--format=%s")
    assert sh(st["worktree"], "git", "status", "--porcelain") == "" and pushes == []


def test_ci_failing_on_the_lessons_commit_gets_one_coder_fix(repo, agents, monkeypatch):
    checks_after_lessons(repo, agents, monkeypatch, "fail", "pass")
    _, status = full_run(repo, agents, monkeypatch, commit_file("fix.txt", "fix ci"))
    assert_done_and_pushed(repo, status)
    assert agents.roles()[-2:] == ["lessons", "coder"] and agents.coder == []
    assert "CI failed" in agents.calls[-1]["prompt"]
    assert sh(state_of(repo)[1]["worktree"], "git", "log", "-1", "--format=%s") == "fix ci"


def test_unchanged_reply_makes_no_commit_but_still_polls_ci(repo, agents, monkeypatch):
    (repo / NAME).write_text(REPLY + "\n")  # the same text the fake returns
    seen = watch_final_ci(repo, monkeypatch)
    pushes = watch_pushes(monkeypatch, agents)
    _, status = full_run(repo, agents, monkeypatch)
    _, st = state_of(repo)
    assert status == "done" and st["lessons"] == "committed"
    assert len(seen) == 2 and seen[0][0] == seen[1][0]
    assert f"update {NAME}" not in sh(st["worktree"], "git", "log", "--format=%s")
    assert pushes == []
    assert [a[:2] for a in gh_log(repo)].count(["pr", "edit"]) == 0


def test_resume_after_the_reply_commits_it_without_a_second_call(repo, agents, monkeypatch):
    real = agentflow.git

    def git(cwd, *args, **k):
        if args[0] == "commit" and any(f"update {NAME}" in a for a in args):
            raise KeyboardInterrupt
        return real(cwd, *args, **k)
    monkeypatch.setattr(agentflow, "git", git)
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 130)
    assert st["phase"] == "lessons" and st["lessons"] == "drafted" and st["status"] != "done"
    assert subject_of(run_dir) not in sh(st["worktree"], "git", "log", "--format=%s")
    monkeypatch.setattr(agentflow, "git", real)
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)
    assert_done_and_pushed(repo, status)
    assert agents.calls[n:] == [] and agents.roles().count("lessons") == 1
    assert sh(st["worktree"], "git", "show", f"HEAD:{NAME}") == REPLY


def test_resume_after_the_commit_pushes_and_polls_ci(repo, agents, monkeypatch):
    real = agentflow.push

    def push(run_dir, cwd, *a, **k):
        if "lessons" in agents.roles():
            raise KeyboardInterrupt
        return real(run_dir, cwd, *a, **k)
    monkeypatch.setattr(agentflow, "push", push)
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 130)
    assert st["lessons"] == "committed" and st["status"] != "done"
    remote = sh(repo, "git", "ls-remote", "origin", f"refs/heads/af/{run_dir.name}").split()[0]
    assert remote != sh(st["worktree"], "git", "rev-parse", "HEAD")
    monkeypatch.setattr(agentflow, "push", real)
    seen = watch_final_ci(repo, monkeypatch)
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)
    assert_done_and_pushed(repo, status)
    assert agents.calls[n:] == []
    assert [s for s, _ in seen] == [subject_of(run_dir)] and seen[0][1] != "done"


def test_not_done_while_ci_after_the_lessons_is_stuck_and_resume_only_waits(repo, agents, monkeypatch):
    checks_after_lessons(repo, agents, monkeypatch, "skipping")
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 1)
    assert st["status"] == "escalated" and st["phase"] == "lessons" and st["lessons"] == "committed"
    set_checks(repo, "pass")
    seen = watch_final_ci(repo, monkeypatch)
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)
    assert_done_and_pushed(repo, status)
    assert agents.calls[n:] == [] and [s for s, _ in seen] == [subject_of(run_dir)]


@pytest.mark.parametrize("edits", [True, False], ids=["edits", "no-edits"])
def test_resume_after_an_interrupted_ci_fix_coder(repo, agents, monkeypatch, edits):
    def interrupted(cwd):
        if edits:
            (Path(cwd) / "half.txt").write_text("x\n")
        return KeyboardInterrupt()
    checks_after_lessons(repo, agents, monkeypatch, "fail")
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 130, interrupted)
    assert st["status"] != "done" and st["lessons"] == "committed"
    set_checks(repo, "fail", "pass")
    agents.coder = [commit_file("fix.txt", "fix ci")]
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)
    assert_done_and_pushed(repo, status)
    assert agents.roles()[n:] == ["coder"] and agents.coder == []
    log = sh(st["worktree"], "git", "log", "--format=%s").splitlines()
    assert log[0] == "fix ci" and (f"{run_dir.name}: uncommitted changes before resume" in log) == edits


def test_resume_after_a_lessons_escalation_resets_the_fixes(repo, agents, monkeypatch):
    agents.lessons = [LONG, LONG, LONG]
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 1)
    assert st["phase"] == "lessons" and st["lessons_fixes"] == 2
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)  # the saved reply is still long: one fix, from a fresh count
    assert_done_and_pushed(repo, status)
    assert agents.roles()[n:] == ["lessons"] and state_of(repo)[1]["lessons_fixes"] == 1
    assert sh(st["worktree"], "git", "show", f"HEAD:{NAME}") == REPLY


def test_resume_after_a_hand_fixed_reply_makes_no_call(repo, agents, monkeypatch):
    agents.lessons = [LONG, LONG, LONG]
    run_dir, st = stopped_full_run(repo, agents, monkeypatch, 1)
    (run_dir / "lessons.md").write_text("- Fixed by hand.\n")
    n = len(agents.calls)
    _, status = agentflow.resume(run_dir.name, repo)
    assert_done_and_pushed(repo, status)
    assert agents.calls[n:] == []
    assert sh(st["worktree"], "git", "show", f"HEAD:{NAME}") == "- Fixed by hand."
