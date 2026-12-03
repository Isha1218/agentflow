"""make_worktree carries an untracked decisions.md onto the run branch."""
import pytest

import agentflow
from conftest import sh

NAME = ".agentflow/decisions.md"
LESSONS = "# Decisions\n- keep it small\n"
SKIPPED = "decisions.md: base branch has its own copy; left yours in place"


def make(proj):
    run_dir = proj / ".agentflow" / "runs" / "r1"
    run_dir.mkdir(parents=True)
    return agentflow.make_worktree(proj, run_dir, agentflow.read_config(proj))


def new_commits(proj):
    return sh(proj, "git", "log", "--format=%s", "main..af/r1").splitlines()


def commit_decisions(proj, text):
    (proj / NAME).write_text(text)
    sh(proj, "git", "add", "-f", NAME)
    sh(proj, "git", "commit", "-q", "-m", "lessons")


@pytest.mark.parametrize("ignored", [False, True], ids=["plain", "ignored"])
def test_untracked_file_is_committed_then_removed(repo, ignored):
    if ignored:
        (repo / ".git" / "info" / "exclude").write_text(NAME + "\n")
    (repo / NAME).write_text(LESSONS)
    wt = make(repo)
    assert new_commits(repo) == [f"r1: add {NAME}"]
    assert sh(repo, "git", "show", f"af/r1:{NAME}") == LESSONS.strip()
    assert (wt / NAME).read_text() == LESSONS
    assert sh(wt, "git", "status", "--porcelain") == ""
    assert not (repo / NAME).exists()


@pytest.mark.parametrize("text", [None, "", "# Decisions\n"], ids=["missing", "empty", "headings"])
def test_file_without_text_is_left_alone(repo, text):
    if text is not None:
        (repo / NAME).write_text(text)
    wt = make(repo)
    assert new_commits(repo) == []
    assert not (wt / NAME).exists()
    if text is not None:
        assert (repo / NAME).read_text() == text


def test_tracked_file_is_left_alone(repo, capsys):
    commit_decisions(repo, LESSONS)
    (repo / NAME).write_text(LESSONS + "- not committed\n")
    wt = make(repo)
    assert new_commits(repo) == []
    assert (wt / NAME).read_text() == LESSONS
    assert (repo / NAME).read_text() == LESSONS + "- not committed\n"
    assert SKIPPED not in capsys.readouterr().out


def test_base_branch_copy_wins_over_an_untracked_file(repo, capsys):
    sh(repo, "git", "checkout", "-q", "-b", "other")
    sh(repo, "git", "checkout", "-q", "main")
    commit_decisions(repo, "- from base\n")
    sh(repo, "git", "checkout", "-q", "other")
    (repo / NAME).write_text(LESSONS)
    wt = make(repo)
    assert sh(repo, "git", "log", "--format=%s", "main..af/r1") == ""
    assert (wt / NAME).read_text() == "- from base\n"
    assert (repo / NAME).read_text() == LESSONS
    assert SKIPPED in capsys.readouterr().out


@pytest.mark.parametrize("step", ["add", "commit"])
def test_failed_git_step_keeps_the_original(repo, monkeypatch, step):
    (repo / NAME).write_text(LESSONS)
    real = agentflow.git

    def fail(cwd, *args, **kw):
        if args[0] == step:
            raise RuntimeError(f"git {step}: boom")
        return real(cwd, *args, **kw)

    monkeypatch.setattr(agentflow, "git", fail)
    with pytest.raises(RuntimeError, match="boom"):
        make(repo)
    assert (repo / NAME).read_text() == LESSONS
