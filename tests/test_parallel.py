"""Tasks of a milestone run at once, merge one at a time, and stop together."""
import _thread
import json
import signal as signals
import threading
from pathlib import Path

import pytest

import agentflow
from conftest import PASS, answers, commit_file, gh_log, set_config, state_of
from test_tasks import (coder_calls, conflicting, merges, one_milestone, resolve, resume, run, stop_run,
                        task)

# These need tasks that really overlap, so they run with max_parallel = 3 only.
three = pytest.mark.parametrize("repo", [3], ids=["p3"], indirect=True)

DIAMOND = [task("t1"), task("t2"), task("t3", "t1", "t2")]


@pytest.fixture
def ctrl_c_works():
    """A background shell starts us with SIGINT ignored, which makes interrupt_main() do nothing."""
    old = signals.signal(signals.SIGINT, signals.default_int_handler)
    yield
    signals.signal(signals.SIGINT, old)


def file_for(tid):
    return commit_file(f"{tid}.txt", f"m1 {tid}: {tid}")


def after(wait, then):
    """A coder action: wait (a barrier, an event or STOP), then act."""
    def act(cwd):
        assert wait() is not False, "timed out"
        return then(cwd)
    return act


def signal(event, then):
    def act(cwd):
        event.set()
        return then(cwd)
    return act


def stopped():
    return agentflow.STOP.wait(10)


def fail_with(error):
    return lambda cwd: error


def pair():
    return threading.Barrier(2, timeout=5).wait


def checked(proj, tmp_path):
    """test_cmd logs which worktree it ran in; the result lists the task worktrees only."""
    log = tmp_path / "checked"
    set_config(proj, test_cmd=f"basename $PWD >> {log}")
    return lambda: [line.split("--")[1] for line in log.read_text().split() if "--" in line] if log.exists() else []


def creates(proj, key):
    return [i for i, a in enumerate(gh_log(proj))
            if a[:2] == ["pr", "create"] and a[a.index("--head") + 1].endswith(f"--{key}")]


def all_merged_once(proj, n=3):
    _, st = state_of(proj)
    assert sorted(merges(proj)) == sorted(t["pr"] for t in st["tasks"].values())
    assert len(merges(proj)) == n and {t["status"] for t in st["tasks"].values()} == {"merged"}


@three
def test_independent_tasks_run_at_once_and_a_dependent_waits(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, DIAMOND)
    meet = pair()

    def t3(cwd):
        assert (Path(cwd) / "t1.txt").exists() and (Path(cwd) / "t2.txt").exists()
        return file_for("t3")(cwd)
    agents.coder_by_task = {"m1-t1": [after(meet, file_for("t1"))], "m1-t2": [after(meet, file_for("t2"))],
                            "m1-t3": [t3]}
    run_dir, status = run(repo, monkeypatch)
    assert status == "done"
    all_merged_once(repo)
    merged_at = [i for i, a in enumerate(gh_log(repo)) if a[:2] == ["pr", "merge"]]
    assert creates(repo, "m1-t3")[0] > merged_at[1]
    out = capsys.readouterr().out
    assert "m1: coding (3 tasks, up to 3 at once)\n" in out
    assert "[m1-t1] task m1-t1: coding\n" in out and "[m1-t2]   merged m1-t2\n" in out
    assert "\ndone. PR" in out  # the main thread's lines have no prefix
    wt = Path(state_of(repo)[1]["worktree"])
    assert sorted(p.name for p in wt.parent.iterdir()) == [run_dir.name]


@three
def test_one_task_syncs_and_merges_at_a_time(repo, agents, monkeypatch, tmp_path):
    ran = checked(repo, tmp_path)
    one_milestone(agents, monkeypatch, DIAMOND[:2])
    meet = pair()
    agents.coder_by_task = {"m1-t1": [after(meet, file_for("t1"))], "m1-t2": [after(meet, file_for("t2"))]}
    inside, overlaps = set(), []

    def watched(real):
        def wrapper(*a):
            me = threading.get_ident()
            overlaps.extend(inside - {me})
            inside.add(me)
            try:
                threading.Event().wait(0.5)  # time.sleep is patched
                return real(*a)
            finally:
                inside.discard(me)
        return wrapper
    monkeypatch.setattr(agentflow, "sync_task", watched(agentflow.sync_task))
    monkeypatch.setattr(agentflow, "merge_task", watched(agentflow.merge_task))
    assert run(repo, monkeypatch)[1] == "done" and overlaps == []
    all_merged_once(repo, 2)
    assert len(ran()) == 3  # the second to merge synced onto the first and ran the gate again


@pytest.mark.parametrize("repo", [2], ids=["p2"], indirect=True)
def test_no_more_than_max_parallel_tasks_run(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1"), task("t2"), task("t3")])
    meet, merged_before_t3 = pair(), []

    def t3(cwd):
        run_dir = repo / ".agentflow" / "runs" / Path(cwd).name.split("--")[0]
        saved = agentflow.load_state(run_dir)["tasks"]
        merged_before_t3.extend(k for k, v in saved.items() if v["status"] == "merged")
        return file_for("t3")(cwd)
    agents.coder_by_task = {"m1-t1": [after(meet, file_for("t1"))], "m1-t2": [after(meet, file_for("t2"))],
                            "m1-t3": [t3]}
    assert run(repo, monkeypatch)[1] == "done" and merged_before_t3
    all_merged_once(repo)


@three
def test_escalation_stops_the_other_tasks_and_resume_finishes(repo, agents, monkeypatch, tmp_path):
    ran = checked(repo, tmp_path)
    one_milestone(agents, monkeypatch, DIAMOND)
    coding = threading.Event()
    agents.coder_by_task = {"m1-t1": [after(lambda: coding.wait(10), file_for("t1"))],
                            "m1-t2": [signal(coding, after(stopped, file_for("t2")))]}
    agents.pr_critic = [agentflow.AgentError("boom")]  # only t1 gets as far as the critic
    run_dir, st = stop_run(repo, monkeypatch, 1)
    assert st["stopped"] == "escalated" and "Task m1-t1" in (run_dir / "escalation.md").read_text()
    assert st["tasks"]["m1-t2"]["finished"] is True and "m1-t3" not in st["tasks"]
    assert ran() == ["m1-t1"] and not creates(repo, "m1-t2")
    assert len([a for a in gh_log(repo) if a[:2] == ["pr", "checks"]]) == 1
    agents.coder_by_task = {"m1-t1": [], "m1-t2": [], "m1-t3": [file_for("t3")]}  # [] fails on any call
    assert resume(repo, run_dir) == "done"
    all_merged_once(repo)


@three
@pytest.mark.usefixtures("ctrl_c_works")
def test_ctrl_c_stops_the_tasks_and_resume_finishes(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, DIAMOND)
    meet = pair()

    def ctrl_c(cwd):
        _thread.interrupt_main()
        assert stopped()
        return file_for("t1")(cwd)
    agents.coder_by_task = {"m1-t1": [after(meet, ctrl_c)],
                            "m1-t2": [after(meet, after(stopped, file_for("t2")))]}
    run_dir, st = stop_run(repo, monkeypatch, 130)
    assert st["stopped"] == "interrupted" and "m1-t3" not in st["tasks"] and not merges(repo)
    assert f"interrupted. continue with: agentflow resume {run_dir.name}" in capsys.readouterr().out
    agents.coder_by_task = {"m1-t1": [], "m1-t2": [], "m1-t3": [file_for("t3")]}
    assert resume(repo, run_dir) == "done"
    all_merged_once(repo)


@three
@pytest.mark.usefixtures("ctrl_c_works")
def test_second_ctrl_c_exits_without_waiting(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    exited = threading.Event()

    def hard_exit(code):
        exited.set()
        raise SystemExit(code)
    monkeypatch.setattr(agentflow.os, "_exit", hard_exit)

    pools = []

    class Pool(agentflow.ThreadPoolExecutor):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            pools.append(self)
    monkeypatch.setattr(agentflow, "ThreadPoolExecutor", Pool)

    def twice(cwd):
        _thread.interrupt_main()
        assert stopped()
        _thread.interrupt_main()
        assert exited.wait(10)  # still running when the process "exits"
        return file_for("t1")(cwd)
    agents.coder_by_task = {"m1-t1": [twice]}
    try:
        stop_run(repo, monkeypatch, 130)
        assert exited.is_set()
    finally:
        for pool in pools:  # the hard exit skipped shutdown: finish the task before the test ends
            pool.shutdown(wait=True)


@three
def test_usage_limit_stops_the_tasks_and_resume_continues_the_session(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, DIAMOND)
    coding = threading.Event()
    agents.coder_by_task = {
        "m1-t1": [signal(coding, after(stopped, file_for("t1")))],
        "m1-t2": [after(lambda: coding.wait(10), fail_with(agentflow.UsageLimit("3pm")))]}
    run_dir, st = stop_run(repo, monkeypatch, 130)
    assert st["stopped"] == "interrupted" and capsys.readouterr().out.count("resets 3pm") == 1
    session = st["tasks"]["m1-t2"]["session"]
    n = len(agents.calls)
    agents.coder_by_task = {"m1-t1": [], "m1-t2": [file_for("t2")], "m1-t3": [file_for("t3")]}
    assert resume(repo, run_dir) == "done"
    t2 = [c for c in agents.calls[n:] if c["role"] == "coder" and c["cwd"].name.endswith("m1-t2")]
    assert [c["session"]["id"] for c in t2] == [session]
    all_merged_once(repo)


@three
def test_usage_limit_in_two_tasks_prints_the_reset_time_once(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, DIAMOND[:2])
    meet = pair()
    agents.coder_by_task = {key: [after(meet, fail_with(agentflow.UsageLimit("3pm")))] for key in ("m1-t1", "m1-t2")}
    stop_run(repo, monkeypatch, 130)
    out = capsys.readouterr().out
    assert out.count("resets 3pm") == 1 and out.count("] stopped: usage limit hit\n") == 1


@three
def test_error_in_one_task_stops_the_others_and_the_cli_prints_it(repo, agents, monkeypatch, tmp_path):
    ran = checked(repo, tmp_path)
    one_milestone(agents, monkeypatch, DIAMOND)
    coding = threading.Event()
    agents.coder_by_task = {"m1-t1": [after(lambda: coding.wait(10), fail_with(RuntimeError("boom")))],
                            "m1-t2": [signal(coding, after(stopped, file_for("t2")))]}
    monkeypatch.chdir(repo)
    answers(monkeypatch, "approve")
    with pytest.raises(SystemExit) as e:
        agentflow.main(["run", "make two files"])
    assert e.value.code == "error: boom" and ran() == []
    _, st = state_of(repo)
    assert st["status"] == "coding" and st["tasks"]["m1-t2"]["finished"] is True and "m1-t3" not in st["tasks"]


@three
def test_later_errors_print_one_line(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, DIAMOND[:2])
    coding = threading.Event()
    agents.coder_by_task = {
        "m1-t1": [after(lambda: coding.wait(10), fail_with(agentflow.UsageLimit("3pm")))],
        "m1-t2": [signal(coding, after(stopped, fail_with(RuntimeError("also\nbroken"))))]}
    stop_run(repo, monkeypatch, 130)
    assert "[m1-t2] stopped: also broken\n" in capsys.readouterr().out


def test_gate_passed_after_a_stop_waits_for_resume_to_merge(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [file_for("t1")]

    def stop_then_pass(cwd):
        agentflow.stop_all(KeyboardInterrupt())
        return PASS
    agents.pr_critic = [stop_then_pass]
    run_dir, st = stop_run(repo, monkeypatch, 130)
    assert st["tasks"]["m1-t1"]["critic_sha"] and not merges(repo)
    n = len(agents.calls)
    assert resume(repo, run_dir) == "done" and agents.roles()[n:] == ["lessons"]
    all_merged_once(repo, 1)


def test_stop_before_a_conflict_fix_is_retried_on_resume(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting()]
    real = agentflow.resume_coder

    def stop_first(*a, **k):
        agentflow.stop_all(KeyboardInterrupt())
        return real(*a, **k)
    monkeypatch.setattr(agentflow, "resume_coder", stop_first)
    run_dir, st = stop_run(repo, monkeypatch, 130)
    assert st["tasks"]["m1-t1"]["conflicts"] == 0 and len(coder_calls(agents)) == 1
    monkeypatch.setattr(agentflow, "resume_coder", real)
    agents.coder = [resolve("both\n")]
    assert resume(repo, run_dir) == "done"


@pytest.mark.parametrize("value", [0, -2, 1.5, "2"])
def test_bad_max_parallel_fails_before_any_agent_call(repo, agents, monkeypatch, value):
    config = repo / ".agentflow" / "config.toml"
    lines = [f"max_parallel = {json.dumps(value)}" if l.startswith("max_parallel") else l
             for l in config.read_text().splitlines()]
    config.write_text("\n".join(lines) + "\n")
    with pytest.raises(SystemExit) as e:
        run(repo, monkeypatch)
    assert "max_parallel must be a whole number of 1 or more" in str(e.value) and agents.calls == []


def test_bad_max_parallel_on_resume_exits_with_the_error(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [fail_with(KeyboardInterrupt())]
    run_dir, _ = stop_run(repo, monkeypatch, 130)
    set_config(repo, max_parallel=0)
    monkeypatch.chdir(repo)
    with pytest.raises(SystemExit) as e:
        agentflow.main(["resume", run_dir.name])
    assert e.value.code == "error: max_parallel must be a whole number of 1 or more"
