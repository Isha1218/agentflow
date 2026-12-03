import json
import os
from pathlib import Path

import pytest

import agentflow
from conftest import answers, commit_file, gh_log, set_config, sh, state_of


def start(proj, monkeypatch, code=None):
    answers(monkeypatch, "approve")
    with pytest.raises(SystemExit) as e:
        agentflow.run("make two files", proj)
    if code is not None:
        assert e.value.code == code
    return state_of(proj)


def interrupt(cwd):
    commit_file("half.txt", "m2 t1: half")(cwd)
    return KeyboardInterrupt()


def limit(cwd):
    return agentflow.UsageLimit("3pm")


def resume(proj, run_dir, monkeypatch, *replies):
    answers(monkeypatch, *replies)
    return agentflow.resume(run_dir.name, proj)


def test_save_state_merges_and_is_atomic(tmp_path):
    agentflow.save_state(tmp_path, status="a", specs={"m1": "auto"})
    agentflow.save_state(tmp_path, specs={"m2": "approved"}, retries=1)
    st = json.loads((tmp_path / "state.json").read_text())
    assert st == {"status": "a", "specs": {"m1": "auto", "m2": "approved"}, "retries": 1}
    assert not (tmp_path / "state.json.tmp").exists()


def test_interrupt_during_coder_then_resume_skips_m1_and_resumes_session(repo, agents, monkeypatch, capsys):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), interrupt]
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["stopped"] == "interrupted" and st["phase"] == "code" and st["milestone"] == "m2"
    assert "agentflow resume" in capsys.readouterr().out
    saved = st["tasks"]["m2"]["session"]
    n = len(agents.calls)
    agents.coder = [commit_file("rest.txt", "m2 t2: rest")]
    _, status = resume(repo, run_dir, monkeypatch)
    later = agents.calls[n:]
    assert status == "done"
    assert [c["role"] for c in later] == ["coder"]  # no m1 work, no new m2 spec
    assert later[0]["session"]["id"] == saved
    assert "finish the work" in later[0]["prompt"]


def test_half_built_milestone_with_passing_checks_still_resumes_coder(repo, agents, monkeypatch):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), interrupt]
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["tasks"]["m2"]["finished"] is False
    agents.coder = [commit_file("rest.txt", "m2 t2: rest")]
    resume(repo, run_dir, monkeypatch)
    assert agents.roles()[-1] == "coder"


def test_escalated_resume_gets_a_fresh_budget(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f good.txt")
    agents.coder = [commit_file(f"f{i}.txt", f"m1 t1: try {i}") for i in range(5)]
    run_dir, st = start(repo, monkeypatch, 1)
    assert st["tasks"]["m1"]["retries"] == 4
    agents.coder = [commit_file("x.txt", "m1 again"), commit_file("good.txt", "m1 fix"), commit_file("b.txt", "m2 t1: b")]
    _, status = resume(repo, run_dir, monkeypatch)
    assert status == "done"


def test_interrupted_resume_keeps_retries(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f good.txt")
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m1 try"), interrupt]
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["tasks"]["m1"]["retries"] == 2
    agents.coder = [commit_file("c.txt", "m1 try 3"), commit_file("d.txt", "m1 try opus")]
    with pytest.raises(SystemExit):
        resume(repo, run_dir, monkeypatch)
    _, st = state_of(repo)
    assert st["tasks"]["m1"]["retries"] == 4 and st["status"] == "escalated"


def test_human_fix_during_code_marks_coded_without_agent_call(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f good.txt")
    agents.coder = [commit_file(f"f{i}.txt", f"m1 t1: try {i}") for i in range(5)]
    run_dir, st = start(repo, monkeypatch, 1)
    wt = Path(st["worktree"])
    (wt / "good.txt").write_text("human fix\n")
    n = len(agents.calls)
    agents.coder = [commit_file("b.txt", "m2 t1: b")]
    _, status = resume(repo, run_dir, monkeypatch)
    later = [c["role"] for c in agents.calls[n:]]
    assert status == "done" and later == ["spec-writer", "plan-critic", "coder"]  # only m2 work
    assert "m1: uncommitted changes before resume" in sh(wt, "git", "log", "--format=%s")


def test_ctrl_c_at_spec_gate_is_resumable_and_shows_the_gate(repo, agents, monkeypatch, capsys):
    orig = agentflow.overview_changes
    monkeypatch.setattr(agentflow, "overview_changes", lambda t: "Big change." if "m2" in t and "make m2" in t else orig(t))
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    run_dir, st = start(repo, monkeypatch, 130)  # only "approve" for the overview; EOF at the m2 spec gate
    assert st["status"] != "aborted" and st["phase"] == "spec" and st["milestone"] == "m2"
    agents.coder = [commit_file("b.txt", "m2 t1: b")]
    n = len(agents.calls)
    _, status = resume(repo, run_dir, monkeypatch, "approve")
    assert status == "done" and "why: resumed" in capsys.readouterr().out
    assert [c["role"] for c in agents.calls[n:]] == ["coder"]  # spec not rewritten


def test_abort_typed_at_spec_gate_still_aborts(repo, agents, monkeypatch):
    monkeypatch.setattr(agentflow, "overview_changes", lambda t: "Big change.")
    answers(monkeypatch, "approve", "abort")
    _, status = agentflow.run("make two files", repo)
    assert status == "aborted"


def test_pr_phase_reuses_existing_pr(repo, agents, monkeypatch):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")]
    real_open = agentflow.open_pr
    monkeypatch.setattr(agentflow, "open_pr", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["phase"] == "pr"
    monkeypatch.setattr(agentflow, "open_pr", real_open)
    monkeypatch.setenv("FAKE_GH_EXISTING_PR", "https://github.com/me/proj/pull/9")
    _, status = resume(repo, run_dir, monkeypatch)
    assert status == "done" and not [a for a in gh_log(repo) if a[:2] == ["pr", "create"]]
    assert state_of(repo)[1]["pr_url"] == "https://github.com/me/proj/pull/9"


def test_ci_phase_pushes_unpushed_commit_then_polls(repo, agents, monkeypatch):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")]
    monkeypatch.setattr(agentflow, "wait_ci", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["phase"] == "ci"
    wt = Path(st["worktree"])
    (wt / "human.txt").write_text("x")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "commit", "-q", "-m", "human fix")
    monkeypatch.undo()
    monkeypatch.setattr(agentflow, "call", agents)
    import conftest
    for k, v in {"AGENTFLOW_GH": str(conftest.HERE / "fake_gh.py"), "FAKE_GH_LOG": str(repo.parent / "gh.log"),
                 "FAKE_GH_CHECKS": str(repo.parent / "checks.json"), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(agentflow.time, "sleep", lambda s: None)
    _, status = resume(repo, run_dir, monkeypatch)
    assert status == "done" and "human fix" in sh(wt, "git", "log", "--format=%s", "@{u}")


@pytest.mark.parametrize("status, msg", [
    ("planning", "planning did not finish"), ("aborted", "run was aborted"),
])
def test_resume_refuses_some_runs(repo, monkeypatch, status, msg):
    run_dir = repo / ".agentflow" / "runs" / "r1"
    run_dir.mkdir(parents=True)
    agentflow.save_state(run_dir, status=status)
    with pytest.raises(SystemExit) as e:
        agentflow.resume("r1", repo)
    assert msg in str(e.value)


def test_resume_unknown_run_and_missing_worktree(repo):
    with pytest.raises(SystemExit) as e:
        agentflow.resume("nope", repo)
    assert "no run nope" in str(e.value)
    run_dir = repo / ".agentflow" / "runs" / "r2"
    run_dir.mkdir(parents=True)
    agentflow.save_state(run_dir, status="coding", worktree="/nowhere", branch="af/r2")
    with pytest.raises(SystemExit) as e:
        agentflow.resume("r2", repo)
    assert "worktree missing" in str(e.value)


def test_resume_done_run_prints_pr(repo, capsys):
    run_dir = repo / ".agentflow" / "runs" / "r3"
    run_dir.mkdir(parents=True)
    agentflow.save_state(run_dir, status="done", pr_url="https://x/pull/1")
    _, status = agentflow.resume("r3", repo)
    assert status == "done" and "already done: https://x/pull/1" in capsys.readouterr().out


def test_live_lock_refused_stale_lock_replaced(tmp_path):
    (tmp_path / "run.lock").write_text(str(os.getppid()))
    with pytest.raises(RuntimeError, match="in use"):
        agentflow.lock(tmp_path)
    (tmp_path / "run.lock").write_text("999999")
    agentflow.lock(tmp_path)
    assert (tmp_path / "run.lock").read_text() == str(os.getpid())


def test_usage_limit_during_coder_stops_then_resume_finishes(repo, agents, monkeypatch, capsys):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), limit]
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["stopped"] == "interrupted" and st["milestone"] == "m2"
    out = capsys.readouterr().out
    assert "usage limit hit. it resets 3pm." in out and f"agentflow resume {run_dir.name}" in out
    assert not (run_dir / "run.lock").exists()
    n = len(agents.calls)
    agents.coder = [limit]  # hitting it again stops the same way
    with pytest.raises(SystemExit) as e:
        resume(repo, run_dir, monkeypatch)
    assert e.value.code == 130 and "resets 3pm" in capsys.readouterr().out
    assert state_of(repo)[1]["stopped"] == "interrupted"
    agents.coder = [commit_file("b.txt", "m2 t1: b")]
    _, status = resume(repo, run_dir, monkeypatch)
    later = agents.calls[n:]
    assert status == "done" and [c["role"] for c in later] == ["coder", "coder"]  # no m1 work
    assert {c["session"]["id"] for c in later} == {st["tasks"]["m2"]["session"]}
    assert state_of(repo)[1]["status"] == "done"


def test_usage_limit_during_check_retry_keeps_retries(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f good.txt")
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m1 try"), limit]
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["tasks"]["m1"]["retries"] == 2
    agents.coder = [limit]
    with pytest.raises(SystemExit):
        resume(repo, run_dir, monkeypatch)
    assert state_of(repo)[1]["tasks"]["m1"]["retries"] == 3  # counted on from 2, not reset


def test_usage_limit_during_plan_critic_resumes_at_the_gate(repo, agents, monkeypatch, capsys):
    def limited(role, prompt, *a, **k):
        result = agents(role, prompt, *a, **k)
        if role == "plan-critic" and "# Spec to review: m2" in prompt:
            raise agentflow.UsageLimit("3pm")
        return result
    monkeypatch.setattr(agentflow, "call", limited)
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    run_dir, st = start(repo, monkeypatch, 130)
    assert st["phase"] == "spec" and st["milestone"] == "m2" and st["stopped"] == "interrupted"
    n = len(agents.calls)
    agents.coder = [commit_file("b.txt", "m2 t1: b")]
    _, status = resume(repo, run_dir, monkeypatch, "approve")
    assert status == "done" and "why: resumed" in capsys.readouterr().out
    assert [c["role"] for c in agents.calls[n:]] == ["coder"]  # spec not rewritten, critic not rerun
