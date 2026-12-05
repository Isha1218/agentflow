"""One worktree, branch and PR per task."""
import io
import json
import threading
import time
from pathlib import Path

import pytest

import agentflow
from conftest import PASS, answers, commit_file, gh_log, overview, set_config, sh, spec, state_of


def fake_gh(proj, *args):
    return agentflow.gh(proj, *args)


def test_fake_gh_merge_needs_the_remote_head(repo):
    sh(repo, "git", "push", "-q", "origin", "main:base")
    sh(repo, "git", "checkout", "-q", "-b", "topic")
    (repo / "a.txt").write_text("x\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "a")
    sh(repo, "git", "push", "-q", "-u", "origin", "topic")
    head = sh(repo, "git", "rev-parse", "HEAD")
    code, url, _ = fake_gh(repo, "pr", "create", "--base", "base", "--head", "topic")
    assert code == 0 and url.endswith("/pull/1")
    assert fake_gh(repo, "pr", "list", "--head", "topic", "--json", "url")[1] == url
    assert fake_gh(repo, "pr", "view", url, "--json", "state")[1] == "OPEN"

    old = sh(repo, "git", "rev-parse", "main")
    assert fake_gh(repo, "pr", "merge", url, "--merge", "--match-head-commit", old)[0] == 1
    assert fake_gh(repo, "pr", "view", url, "--json", "state")[1] == "OPEN"

    assert fake_gh(repo, "pr", "merge", url, "--merge", "--match-head-commit", head)[0] == 0
    assert sh(repo, "git", "ls-remote", "origin", "refs/heads/base").startswith(head)
    assert fake_gh(repo, "pr", "view", url, "--json", "state")[1] == "MERGED"
    assert fake_gh(repo, "pr", "list", "--head", "topic", "--json", "url")[1] == ""


def task(tid, *deps):
    return {"id": tid, "title": f"task {tid}", "deps": list(deps), "hard": False, "section": "Behavior",
            "test": "file exists"}


def merged(*keys, **other):
    return {"tasks": {**{k: {"status": "merged"} for k in keys}, **other}}


def ready(tasks, state, running=()):
    return [t["id"] for t in agentflow.ready_tasks(tasks, state, "m1", set(running))]


def test_ready_tasks_take_list_order_and_wait_for_deps():
    tasks = [task("t1", "t2"), task("t2"), task("t3"), task("t4", "t2", "t3")]
    assert ready(tasks, {}) == ["t2", "t3"]
    assert ready(tasks, {}, ["t2"]) == ["t3"]
    assert ready(tasks, merged("m1-t2")) == ["t1", "t3"]
    assert ready(tasks, merged("m1-t2", "m1-t3"), ["t1"]) == ["t4"]
    assert ready(tasks, merged("m1-t1", "m1-t2", "m1-t3", "m1-t4")) == []
    # another milestone's merged tasks and unfinished ones do not count
    assert ready(tasks, merged("m2-t2", **{"m1-t2": {"status": "ci"}})) == ["t2", "t3"]


@pytest.mark.parametrize("n", [1, 3])
def test_parallel_accepts_whole_numbers(n):
    assert agentflow.parallel({"max_parallel": n}) == n


@pytest.mark.parametrize("n", [0, -1, "2", 1.5, True, None])
def test_parallel_rejects_other_values(n):
    with pytest.raises(RuntimeError, match="max_parallel must be a whole number of 1 or more"):
        agentflow.parallel({"max_parallel": n})


def test_task_output_prefixes_task_thread_lines_only():
    stream = io.StringIO()
    out = agentflow.TaskOutput(stream)

    def work():
        agentflow.TASK.key, agentflow.TASK.partial = "m1-t1", ""
        print("a", "b", file=out)
        print("two\nlines", file=out)
    print("main", file=out)
    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    print("  indented", file=out)
    assert stream.getvalue() == "main\n[m1-t1] a b\n[m1-t1] two\n[m1-t1] lines\n  indented\n"


def test_tasks_that_cannot_start_escalate(tmp_path, capsys):
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "m1.tasks.json").write_text(json.dumps([task("t1", "t2"), task("t2", "t1")]))
    with pytest.raises(agentflow.Stop):
        agentflow.code_milestone({}, {"id": "m1"}, tmp_path, tmp_path, {"max_parallel": 2})
    assert "tasks m1-t1, m1-t2 cannot start" in (tmp_path / "escalation.md").read_text()


def test_save_task_merges_into_one_task_only(tmp_path):
    agentflow.save_task(tmp_path, "m1-t1", status="coding", retries=0)
    agentflow.save_task(tmp_path, "m1-t2", status="ci")
    agentflow.save_task(tmp_path, "m1-t1", retries=2)
    assert agentflow.load_state(tmp_path)["tasks"] == {"m1-t1": {"status": "coding", "retries": 2},
                                                       "m1-t2": {"status": "ci"}}


def test_save_task_from_many_threads_keeps_every_write(tmp_path):
    def write(n):
        for i in range(50):
            agentflow.save_task(tmp_path, f"m1-t{n}-{i}", status="ci")
    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(agentflow.load_state(tmp_path)["tasks"]) == 400


PAUSE = agentflow.pause  # the repo fixture patches it


def test_checkpoint_raises_only_after_a_stop():
    agentflow.checkpoint()
    agentflow.STOP.set()
    with pytest.raises(agentflow.Interrupted):
        agentflow.checkpoint()


@pytest.mark.parametrize("stop", [True, False])
def test_escalate_after_a_stop_writes_nothing(tmp_path, capsys, stop):
    agentflow.STOP.set()
    with pytest.raises(agentflow.Interrupted):
        agentflow.escalate(tmp_path, "boom", stop=stop)
    assert list(tmp_path.iterdir()) == [] and capsys.readouterr().out == ""


def test_every_escalation_is_added_to_escalations_md(tmp_path, monkeypatch):
    times = iter([agentflow.datetime.datetime(2026, 12, 3, 14, m, 59) for m in (2, 7)])
    monkeypatch.setattr(agentflow.datetime, "datetime", type("D", (), {"now": staticmethod(lambda: next(times))}))
    agentflow.escalate(tmp_path, "first", [{"where": "## Goals", "issue": "vague", "fix": "say more"}])
    agentflow.escalate(tmp_path, "second", report="trace\n")
    assert (tmp_path / "escalation.md").read_text() == "# Escalation\n\nsecond\n\n```\ntrace\n```\n"
    assert (tmp_path / "escalations.md").read_text() == (
        "## Escalation 2026-12-03 14:02\n\nfirst\n\n- **## Goals**: vague\n  - fix: say more\n\n"
        "## Escalation 2026-12-03 14:07\n\nsecond\n\n```\ntrace\n```\n\n")


def test_wait_ci_stops_at_once(repo):
    sh(repo, "git", "push", "-q", "-u", "origin", "main")
    (repo.parent / "checks.json").write_text('["pending"]')
    agentflow.STOP.set()
    start = time.monotonic()
    with pytest.raises(agentflow.Interrupted):
        agentflow.wait_ci(repo, "pr", "pytest", sleep=PAUSE)
    assert time.monotonic() - start < 10  # one poll interval is 30 seconds


def test_task_names(tmp_path):
    run_dir = tmp_path / "2026-12-02-1843-x"
    key = agentflow.task_key("m1", "t2")
    assert key == "m1-t2"
    assert agentflow.task_branch(run_dir, key) == "af/2026-12-02-1843-x--m1-t2"
    wt = Path("/p/proj-af/2026-12-02-1843-x")
    assert agentflow.task_worktree(wt, run_dir, key) == Path("/p/proj-af/2026-12-02-1843-x--m1-t2")


def test_final_pr_ci_fixes_use_their_own_session(repo, agents, monkeypatch):
    # one CI poll per task passes; the final PR fails twice, then passes
    (repo.parent / "checks.json").write_text('["pass", "pass", "fail", "fail", "pass"]')
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b"),
                    commit_file("ci1.txt", "ci fix 1"), commit_file("ci2.txt", "ci fix 2")]
    answers(monkeypatch, "approve")
    run_dir, status = agentflow.run("make two files", repo)
    assert status == "done"
    first, second = [c for c in agents.calls if c["role"] == "coder"][-2:]
    st = json.loads((run_dir / "state.json").read_text())
    assert first["session"].get("new") and "You are fixing CI for this run" in first["prompt"]
    assert "FAILED test_x.py::test_ci" in first["prompt"]
    assert not second["session"].get("new") and second["session"]["id"] == st["sessions"]["final"]
    assert first["session"]["id"] == st["sessions"]["final"]
    assert "You are fixing CI for this run" not in second["prompt"]


@pytest.mark.parametrize("lessons", ["- pin the CI python\n", None], ids=["lessons", "none"])
def test_final_pr_ci_fix_prompt_has_decisions(repo, agents, monkeypatch, lessons):
    if lessons:  # tracked, so the run worktree has it
        (repo / ".agentflow" / "decisions.md").write_text(lessons)
        sh(repo, "git", "add", "-f", ".agentflow/decisions.md")
        sh(repo, "git", "commit", "-q", "-m", "lessons")
        sh(repo, "git", "push", "-q", "origin", "main")
    (repo.parent / "checks.json").write_text('["pass", "pass", "fail", "pass"]')  # the final PR fails once
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b"),
                    commit_file("ci.txt", "ci fix")]
    answers(monkeypatch, "approve")
    assert agentflow.run("make two files", repo)[1] == "done"
    fix = [c for c in agents.calls if c["role"] == "coder"][-1]["prompt"]
    assert "You are fixing CI for this run" in fix
    section = "# Lessons from earlier runs (decisions.md)\n\n- pin the CI python\n"
    assert (section in fix) if lessons else ("decisions.md" not in fix)


# ----- code critic: inputs -----

def task_branch_repo(proj, tmp_path):
    """proj on a task branch, with af/r1 on origin moved on and merged into it."""
    run_dir = tmp_path / "r1"
    sh(proj, "git", "push", "-q", "origin", "main:af/r1")
    sh(proj, "git", "checkout", "-q", "-b", "upstream")
    commit_file("upstream.txt", "other task")(proj)
    sh(proj, "git", "push", "-q", "origin", "upstream:af/r1")
    sh(proj, "git", "checkout", "-q", "-b", "task", "main")
    commit_file("mine.txt", "m1 t1: mine")(proj)
    sh(proj, "git", "merge", "-q", "--no-edit", "upstream")
    return run_dir


def test_task_diff_leaves_out_commits_from_the_run_branch(repo, tmp_path):
    diff = agentflow.task_diff(task_branch_repo(repo, tmp_path), repo)
    assert "mine.txt" in diff and "upstream.txt" not in diff and "diff cut" not in diff


def test_task_diff_cuts_a_long_diff(repo, tmp_path):
    run_dir = task_branch_repo(repo, tmp_path)
    (repo / "big.txt").write_bytes(b"\xff\n" + b"y\n" * 100_000)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "big")
    diff = agentflow.task_diff(run_dir, repo)
    body, note = diff.split("\n\n[diff cut")
    assert len(body) == 100_000 and "100,000 characters" in note


def test_review_prompt_has_label_task_spec_section_and_diff(repo, tmp_path):
    run_dir = task_branch_repo(repo, tmp_path)
    (run_dir / "specs").mkdir(parents=True)
    (run_dir / "overview.md").write_text("THE OVERVIEW\n")
    (run_dir / "milestones.json").write_text(json.dumps([{"id": "m1", "title": "first"}]))
    (run_dir / "specs" / "m1.md").write_text("## Behavior\nIt makes mine.txt.\n")
    job = {"step": {"inputs": ["overview.md", "specs/{id}.md"]}, "milestone": {"id": "m1"}}
    prompt = agentflow.review_prompt(job, task("t1"), run_dir, repo)
    assert "THE OVERVIEW" in prompt
    assert '# Your task\n\n{\n  "id": "t1"' in prompt
    assert "# Spec section\n\n## Behavior\n\nIt makes mine.txt." in prompt
    assert "# Task diff to review: m1-t1\n\ndiff --git a/mine.txt" in prompt


def test_pr_critic_agent_is_read_only():
    text = (agentflow.HOME / "agents" / "af-pr-critic.md").read_text()
    assert "tools: Read, Grep, Glob, StructuredOutput\n" in text and "model: sonnet\n" in text
    assert agentflow.max_turns("pr-critic") == 15 and "permissionMode" not in text


# ----- run tests -----

def one_milestone(agents, monkeypatch, tasks):
    """The plan has only m1, with these tasks."""
    def scripted(role, prompt, *a, **k):
        result = agents(role, prompt, *a, **k)
        if role == "planner":
            return overview(("m1",))
        if role == "spec-writer":
            head = spec("m1").split("## Tasks")[0]
            return head + f"## Tasks\n```json\n{json.dumps(tasks)}\n```\n"
        return result
    monkeypatch.setattr(agentflow, "call", scripted)


def run(proj, monkeypatch):
    answers(monkeypatch, "approve")
    return agentflow.run("make two files", proj)


def needs(name, action):
    """A coder action that first checks an earlier task's file is in its worktree."""
    def act(cwd):
        assert (Path(cwd) / name).exists(), f"{name} missing in {cwd}"
        return action(cwd)
    return act


def test_dependent_task_sees_the_merged_work_of_its_dep(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, [task("t1", "t2"), task("t2")])
    agents.coder = [commit_file("two.txt", "m1 t2: two"), needs("two.txt", commit_file("one.txt", "m1 t1: one"))]
    run_dir, status = run(repo, monkeypatch)
    assert status == "done"
    prompts = [c["prompt"] for c in agents.calls if c["role"] == "coder"]
    assert "Implement task `t2` only. Commit as `m1 t2: task t2`." in prompts[0]
    assert "# Your task" in prompts[0] and "# Spec section\n\n## Behavior" in prompts[0]
    out = capsys.readouterr().out
    assert out.index("merged m1-t2") < out.index("task m1-t1: coding") < out.index("merged m1-t1")


def test_each_task_has_its_own_retry_budget(repo, agents, monkeypatch):
    set_config(repo, test_cmd="case $PWD in *-t2) ;; *) test -f ok1.txt ;; esac")  # only t1 has to retry
    one_milestone(agents, monkeypatch, [task("t1"), task("t2")])
    agents.coder_by_task = {
        "m1-t1": [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m1 t1: b"),
                  commit_file("ok1.txt", "m1 t1: ok")],
        "m1-t2": [commit_file("c.txt", "m1 t2: c")]}
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    assert status == "done"
    assert [st["tasks"][k]["retries"] for k in ("m1-t1", "m1-t2")] == [2, 0]


def test_task_ci_fail_then_pass_pushes_again_and_reuses_the_pr(repo, agents, monkeypatch):
    (repo.parent / "checks.json").write_text('["fail", "pass"]')
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("fix.txt", "m1 t1: ci fix")]
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    assert status == "done" and st["tasks"]["m1-t1"]["retries"] == 1
    creates = [a for a in gh_log(repo) if a[:2] == ["pr", "create"] and "main" not in a]
    assert len(creates) == 1
    fix = [c for c in agents.calls if c["role"] == "coder"][1]
    assert "CI failed" in fix["prompt"] and not fix["session"].get("new")
    assert (Path(st["worktree"]) / "fix.txt").exists()  # the fix was pushed and merged


def test_existing_task_branch_escalates(repo, agents, monkeypatch):
    def squat(cwd):
        run_name = Path(cwd).name.split("--")[0]
        sh(cwd, "git", "branch", f"af/{run_name}--m1-t2")
        return commit_file("a.txt", "m1 t1: a")(cwd)
    one_milestone(agents, monkeypatch, [task("t1"), task("t2", "t1")])  # t2 starts after the squat
    agents.coder = [squat]
    answers(monkeypatch, "approve")
    with pytest.raises(SystemExit):
        agentflow.run("make two files", repo)
    run_dir, st = state_of(repo)
    assert f"af/{run_dir.name}--m1-t2 exists" in (run_dir / "escalation.md").read_text()
    assert "m1-t2" not in st["tasks"]


# ----- sync -----

def move_run_branch(cwd, name, text):
    """Commit a file on origin's af/<run> from a separate clone, as someone else would."""
    run_name = Path(cwd).name.split("--")[0]
    other = Path(cwd).parent.parent / f"other-{name}"
    url = sh(cwd, "git", "remote", "get-url", "origin")
    sh(Path(cwd).parent, "git", "clone", "-q", url, str(other))
    base = sh(Path(cwd).parent / run_name, "git", "rev-parse", "HEAD")
    if not sh(other, "git", "ls-remote", "--heads", "origin", f"af/{run_name}"):
        sh(other, "git", "push", "-q", "origin", f"{base}:refs/heads/af/{run_name}")
    sh(other, "git", "fetch", "-q")
    sh(other, "git", "checkout", "-q", f"af/{run_name}")
    (other / name).write_text(text)
    sh(other, "git", "add", "-A")
    sh(other, "git", "commit", "-q", "-m", f"other: {name}")
    sh(other, "git", "push", "-q")


def moved(name, text, action):
    def act(cwd):
        move_run_branch(cwd, name, text)
        return action(cwd)
    return act


def move_during_first_ci(monkeypatch, name, text):
    """af/<run> moves while the task's first CI run is polled, after its PR is open."""
    real_ci, polls = agentflow.wait_ci, []

    def moving_ci(cwd, *a, **k):
        polls.append(cwd)
        if len(polls) == 1:
            move_run_branch(cwd, name, text)
        return real_ci(cwd, *a, **k)
    monkeypatch.setattr(agentflow, "wait_ci", moving_ci)


def resolve(text, then=None):
    """The coder resolves same.txt and commits the merge."""
    def act(cwd):
        assert "<<<<<<<" in (Path(cwd) / "same.txt").read_text()
        (Path(cwd) / "same.txt").write_text(text)
        sh(cwd, "git", "add", "-A")
        sh(cwd, "git", "commit", "-q", "--no-edit")
        return then or "done\n## Decisions\nNone\n"
    return act


def test_moved_run_branch_is_merged_and_the_gate_runs_again(repo, agents, monkeypatch, tmp_path):
    count = tmp_path / "checks-run"
    set_config(repo, test_cmd=f"echo x >> {count}")
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    move_during_first_ci(monkeypatch, "other.txt", "x\n")
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    wt = Path(st["worktree"])
    assert status == "done" and len(count.read_text().split()) == 3  # before and after sync, then the lessons
    assert len([a for a in gh_log(repo) if a[:2] == ["pr", "checks"]]) == 4  # task twice, final once, again after the lessons
    merge = [a for a in gh_log(repo) if a[:2] == ["pr", "merge"]][0]
    assert merge[-1] == st["tasks"]["m1-t1"]["passed_sha"]
    assert (wt / "a.txt").exists() and (wt / "other.txt").exists()
    assert st["tasks"]["m1-t1"]["commits"] == 1


def test_run_branch_moved_while_coding_is_merged_before_the_first_push(repo, agents, monkeypatch, tmp_path):
    # GitHub runs no CI on a PR that conflicts with its base, so the task takes in af/<run> before pushing.
    count = tmp_path / "checks-run"
    set_config(repo, test_cmd=f"echo x >> {count}")
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [moved("other.txt", "x\n", commit_file("a.txt", "m1 t1: a"))]
    pushed = []
    real_push = agentflow.push

    def spy(run_dir, cwd, branch, quiet=False):
        if "--m1-t1" in branch:
            pushed.append((Path(cwd) / "other.txt").exists())
        return real_push(run_dir, cwd, branch, quiet)
    monkeypatch.setattr(agentflow, "push", spy)
    _, status = run(repo, monkeypatch)
    assert status == "done" and pushed and all(pushed)
    assert len(count.read_text().split()) == 3  # before and after the merge, then the lessons
    assert len([a for a in gh_log(repo) if a[:2] == ["pr", "checks"]]) == 3  # task once, final once, again after the lessons


def test_unmoved_run_branch_does_not_rerun_the_gate(repo, agents, monkeypatch, tmp_path):
    count = tmp_path / "checks-run"
    set_config(repo, test_cmd=f"echo x >> {count}")
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    run(repo, monkeypatch)
    assert len(count.read_text().split()) == 2  # the task gate once, then the lessons commit


def conflicting():
    return moved("same.txt", "theirs\n", commit_file("same.txt", "m1 t1: mine"))


def test_conflict_is_resolved_by_the_coder_then_merged(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting(), resolve("both\n")]
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    assert status == "done" and st["tasks"]["m1-t1"]["conflicts"] == 1
    assert (Path(st["worktree"]) / "same.txt").read_text() == "both\n"
    fix = [c for c in agents.calls if c["role"] == "coder"][1]
    assert "Merge conflict" in fix["prompt"] and "- same.txt" in fix["prompt"] and not fix["session"].get("new")


@pytest.mark.parametrize("bad", ["untouched", "markers committed", "merge aborted"])
def test_unresolved_conflict_aborts_the_merge_and_escalates(repo, agents, monkeypatch, bad):
    def attempt(cwd):
        if bad == "markers committed":
            sh(cwd, "git", "add", "-A")
            sh(cwd, "git", "commit", "-q", "--no-edit")
        if bad == "merge aborted":
            sh(cwd, "git", "merge", "--abort")
        return "gave up\n## Decisions\nNone\n"
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting(), attempt]
    answers(monkeypatch, "approve")
    with pytest.raises(SystemExit):
        agentflow.run("make two files", repo)
    run_dir, st = state_of(repo)
    twt = agentflow.task_worktree(Path(st["worktree"]), run_dir, "m1-t1")
    assert "not resolved" in (run_dir / "escalation.md").read_text()
    assert not agentflow.merging(twt) and (twt / "same.txt").read_text() == "x\n"
    assert sh(twt, "git", "log", "-1", "--format=%s") == "m1 t1: mine"
    assert not [a for a in gh_log(repo) if a[:2] == ["pr", "merge"]]


def test_second_conflict_escalates_without_calling_the_coder(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting(), resolve("both\n")]
    real_ci = agentflow.wait_ci
    polls = []

    def moving_ci(cwd, *a, **k):
        polls.append(cwd)
        if len(polls) == 1:  # af/<run> moves again while the resolved task is in CI
            move_run_branch(cwd, "late.txt", "x\n")
        return real_ci(cwd, *a, **k)
    monkeypatch.setattr(agentflow, "wait_ci", moving_ci)
    real_sync = agentflow.sync_task

    def sync_twice(*a):
        real_sync(*a)
        twt = a[2]
        other = twt.parent.parent / "other-late.txt"
        (other / "same.txt").write_text("theirs again\n")
        sh(other, "git", "commit", "-q", "-am", "other: again")
        sh(other, "git", "push", "-q")
        real_sync(*a)
    monkeypatch.setattr(agentflow, "sync_task", sync_twice)
    answers(monkeypatch, "approve")
    with pytest.raises(SystemExit):
        agentflow.run("make two files", repo)
    run_dir, _ = state_of(repo)
    assert "again" in (run_dir / "escalation.md").read_text()
    assert len([c for c in agents.calls if c["role"] == "coder"]) == 2


# ----- resume -----

def stop_run(proj, monkeypatch, code=130):
    answers(monkeypatch, "approve")
    with pytest.raises(SystemExit) as e:
        agentflow.run("make two files", proj)
    assert e.value.code == code
    return state_of(proj)


def interrupt_once(monkeypatch, name, when=lambda *a: True):
    """The first matching call of agentflow.<name> is a Ctrl-C."""
    real, done = getattr(agentflow, name), []

    def fake(*a, **k):
        if not done and when(*a):
            done.append(1)
            raise KeyboardInterrupt
        return real(*a, **k)
    monkeypatch.setattr(agentflow, name, fake)


def merges(proj):
    return [a[2] for a in gh_log(proj) if a[:2] == ["pr", "merge"]]


def resume(proj, run_dir):
    return agentflow.resume(run_dir.name, proj)[1]


@pytest.mark.parametrize("stage, status, name, when", [
    ("coding", "coding", "run_checks", lambda cwd, config: cwd.name.endswith("m2-t1")),
    ("ci", "ci", "wait_ci", lambda cwd, *a: cwd.name.endswith("m2-t1")),
    ("before the merge", "merging", "gh", lambda cwd, *a: a[:2] == ("pr", "merge") and a[2].endswith("/2")),
    ("after the merge", "merging", "cleanup_task", lambda run_dir, wt, key: key == "m2-t1"),
])
def test_interrupted_task_resumes_without_a_second_merge(repo, agents, monkeypatch, stage, status, name, when):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")]
    interrupt_once(monkeypatch, name, when)
    run_dir, st = stop_run(repo, monkeypatch)
    assert st["tasks"]["m1-t1"]["status"] == "merged" and st["tasks"]["m2-t1"]["status"] == status
    n = len(agents.calls)
    assert resume(repo, run_dir) == "done"
    # only the review is left, and only if the stop came before it
    assert agents.roles()[n:] == ([] if status == "merging" else ["pr-critic"]) + ["lessons"]
    _, st = state_of(repo)
    assert st["tasks"]["m2-t1"]["status"] == "merged"
    assert merges(repo) == [st["tasks"]["m1-t1"]["pr"], st["tasks"]["m2-t1"]["pr"]]  # each exactly once
    wt = Path(st["worktree"])
    assert (wt / "b.txt").exists() and sorted(p.name for p in wt.parent.iterdir()) == [run_dir.name]


def limit(cwd):
    return agentflow.UsageLimit("3pm")


def test_usage_limit_in_a_task_coder_resumes_the_same_session(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [limit]
    run_dir, st = stop_run(repo, monkeypatch)
    session = st["tasks"]["m1-t1"]["session"]
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    assert resume(repo, run_dir) == "done"
    assert coder_calls(agents)[-1]["session"]["id"] == session


@pytest.mark.parametrize("keep_branch", [True, False])
def test_missing_task_worktree_is_added_again(repo, agents, monkeypatch, keep_branch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    interrupt_once(monkeypatch, "push")
    run_dir, st = stop_run(repo, monkeypatch)
    wt = Path(st["worktree"])
    sh(wt, "git", "worktree", "remove", "--force", str(agentflow.task_worktree(wt, run_dir, "m1-t1")))
    if not keep_branch:
        sh(wt, "git", "branch", "-D", agentflow.task_branch(run_dir, "m1-t1"))
    agents.coder = [] if keep_branch else [commit_file("again.txt", "m1 t1: again")]
    assert resume(repo, run_dir) == "done"
    assert (wt / ("a.txt" if keep_branch else "again.txt")).exists()
    if not keep_branch:
        assert coder_calls(agents)[-1]["session"].get("new")


def test_resume_after_a_conflict_escalation_resets_the_count(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting(), lambda cwd: "gave up\n## Decisions\nNone\n"]
    run_dir, st = stop_run(repo, monkeypatch, 1)
    assert st["tasks"]["m1-t1"]["conflicts"] == 1
    agents.coder = [resolve("both\n")]
    assert resume(repo, run_dir) == "done"
    assert (Path(st["worktree"]) / "same.txt").read_text() == "both\n"


def test_usage_limit_during_a_conflict_fix_aborts_and_tries_again(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting(), limit]
    run_dir, st = stop_run(repo, monkeypatch)
    assert st["tasks"]["m1-t1"]["conflicts"] == 0
    agents.coder = [resolve("both\n")]
    assert resume(repo, run_dir) == "done"
    _, st = state_of(repo)
    assert st["tasks"]["m1-t1"]["retries"] == 0
    assert "<<<<<<<" not in sh(Path(st["worktree"]), "git", "log", "-p", "--all", "--", "same.txt")


def test_a_humans_unfinished_merge_is_kept(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [conflicting(), lambda cwd: "gave up\n## Decisions\nNone\n"]
    run_dir, st = stop_run(repo, monkeypatch, 1)
    twt = agentflow.task_worktree(Path(st["worktree"]), run_dir, "m1-t1")
    assert agentflow.git(twt, "merge", f"origin/af/{run_dir.name}", check=False) is not None
    with pytest.raises(SystemExit) as e:
        resume(repo, run_dir)
    assert e.value.code == 1 and agentflow.merging(twt)
    assert "finish the merge" in (run_dir / "escalation.md").read_text()
    (twt / "same.txt").write_text("human\n")
    sh(twt, "git", "add", "-A")  # resolved but not committed
    assert resume(repo, run_dir) == "done"
    assert (Path(st["worktree"]) / "same.txt").read_text() == "human\n"


# ----- code critic: runs -----

def blocked(*items):
    return {"verdict": "block", "nits": [],
            "blocking": [{"where": w, "issue": f"{w} is wrong", "fix": f"fix {w}"} for w in items]}


def progress(proj, tmp_path):
    """How many local check runs and CI polls have happened (test_cmd appends to checks-run)."""
    count = tmp_path / "checks-run"
    return (len(count.read_text().split()) if count.exists() else 0,
            len([a for a in gh_log(proj) if a[:2] == ["pr", "checks"]]))


def seen(log, proj, tmp_path, verdict):
    """A critic reply that records what had happened when the critic was called."""
    def reply(cwd):
        log.append((*progress(proj, tmp_path), sh(cwd, "git", "rev-parse", "HEAD")))
        return verdict
    return reply


def counted(proj, tmp_path):
    set_config(proj, test_cmd=f"echo x >> {tmp_path / 'checks-run'}")


def coder_calls(agents):
    return [c for c in agents.calls if c["role"] == "coder"]


def verdicts(run_dir):
    return sorted(p.name for p in (run_dir / "verdicts").glob("m1-t1-r*.json"))


def test_critic_pass_merges_the_sha_it_passed(repo, agents, monkeypatch, capsys):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    t = st["tasks"]["m1-t1"]
    assert status == "done" and agents.roles()[-3:] == ["coder", "pr-critic", "lessons"]
    review = agents.calls[-2]
    assert review["cwd"].name == f"{run_dir.name}--m1-t1" and "# Task diff to review: m1-t1" in review["prompt"]
    assert "a.txt" in review["prompt"] and review["session"] is None
    merge = [a for a in gh_log(repo) if a[:2] == ["pr", "merge"]][0]
    assert merge[-1] == t["critic_sha"] == t["passed_sha"]
    assert verdicts(run_dir) == ["m1-t1-r1.json"]
    assert "pr-critic: pass" in capsys.readouterr().out


def test_one_no_gets_a_fix_then_checks_ci_and_critic_again(repo, agents, monkeypatch, tmp_path, capsys):
    counted(repo, tmp_path)
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("fix.txt", "m1 t1: critic fix")]
    log = []
    agents.pr_critic = [seen(log, repo, tmp_path, blocked("a.txt", "tests")), seen(log, repo, tmp_path, PASS)]
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    t = st["tasks"]["m1-t1"]
    assert status == "done" and agents.roles()[-5:] == ["coder", "pr-critic", "coder", "pr-critic", "lessons"]
    fix = coder_calls(agents)[1]
    assert fix["prompt"].startswith("# The code critic said no\n")
    assert "a.txt: a.txt is wrong → fix a.txt\ntests: tests is wrong → fix tests\n" in fix["prompt"]
    assert fix["prompt"].endswith("Fix these. Commit. End with ## Decisions.\n")
    assert not fix["session"].get("new") and fix["session"]["id"] == t["session"]
    assert [entry[:2] for entry in log] == [(1, 1), (2, 2)]  # checks and CI ran again in between
    assert t["critic_rounds"] == 1 and t["retries"] == 0 and t["critic_sha"] == log[1][2] != log[0][2]
    assert verdicts(run_dir) == ["m1-t1-r1.json", "m1-t1-r2.json"]
    out = capsys.readouterr().out
    assert "pr-critic: no (2 blocking)" in out and "coder fixes critic issues" in out
    assert (Path(st["worktree"]) / "fix.txt").exists()


@pytest.mark.parametrize("second", [commit_file("fix.txt", "m1 t1: critic fix"),
                                    lambda cwd: "disagree\n## Decisions\nNone\n"], ids=["commit", "no commit"])
def test_two_nos_escalate_and_keep_the_worktree(repo, agents, monkeypatch, second):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), second]
    agents.pr_critic = [blocked("a.txt"), blocked("still-bad")]
    run_dir, st = stop_run(repo, monkeypatch, 1)
    text = (run_dir / "escalation.md").read_text()
    assert "Task m1-t1: the code critic still says no after 2 rounds." in text
    assert "still-bad is wrong" in text and "fix still-bad" in text
    assert agentflow.task_worktree(Path(st["worktree"]), run_dir, "m1-t1").exists()
    assert not merges(repo) and len(coder_calls(agents)) == 2
    assert st["tasks"]["m1-t1"]["status"] == "review" and "critic_sha" not in st["tasks"]["m1-t1"]


def test_critic_fix_that_breaks_checks_uses_the_task_budget(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test ! -f broken.txt")
    one_milestone(agents, monkeypatch, [task("t1")])

    def repair(cwd):
        sh(cwd, "git", "rm", "-q", "broken.txt")
        sh(cwd, "git", "commit", "-q", "-m", "m1 t1: repair")
        return "ok\n## Decisions\nNone\n"
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("broken.txt", "m1 t1: bad fix"), repair]
    agents.pr_critic = [blocked("a.txt")]
    _, status = run(repo, monkeypatch)
    assert status == "done" and state_of(repo)[1]["tasks"]["m1-t1"]["retries"] == 1


def test_critic_fix_out_of_turns_is_continued(repo, agents, monkeypatch):
    def out_of_turns(cwd):
        commit_file("half.txt", "m1 t1: half")(cwd)
        return agentflow.AgentError("af-coder: error_max_turns", "error_max_turns")
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), out_of_turns, commit_file("rest.txt", "m1 t1: rest")]
    agents.pr_critic = [blocked("a.txt")]
    _, status = run(repo, monkeypatch)
    assert status == "done" and "ran out of turns" in coder_calls(agents)[2]["prompt"]


def test_critic_waits_for_ci_to_pass(repo, agents, monkeypatch, tmp_path):
    (repo.parent / "checks.json").write_text('["fail", "pass"]')
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("fix.txt", "m1 t1: ci fix")]
    log = []
    agents.pr_critic = [seen(log, repo, tmp_path, PASS)]
    _, status = run(repo, monkeypatch)
    assert status == "done" and agents.roles()[-4:] == ["coder", "coder", "pr-critic", "lessons"]
    assert [entry[1] for entry in log] == [2]


def test_critic_reviews_the_new_head_after_sync(repo, agents, monkeypatch, tmp_path):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    move_during_first_ci(monkeypatch, "other.txt", "x\n")
    log = []
    agents.pr_critic = [seen(log, repo, tmp_path, PASS), seen(log, repo, tmp_path, PASS)]
    _, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    t = st["tasks"]["m1-t1"]
    assert status == "done" and len(log) == 2 and log[0][2] != log[1][2]
    assert t["critic_sha"] == t["passed_sha"] == log[1][2] and "critic_rounds" not in t
    assert "other.txt" not in agents.calls[-2]["prompt"].split("# Task diff to review")[1]


def test_a_block_with_no_items_is_a_pass(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    agents.pr_critic = [{"verdict": "block", "blocking": [], "nits": ["style"]}]
    assert run(repo, monkeypatch)[1] == "done" and len(coder_calls(agents)) == 1


def test_a_failing_critic_escalates(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    agents.pr_critic = [agentflow.AgentError("af-pr-critic: boom")]
    run_dir, _ = stop_run(repo, monkeypatch, 1)
    text = (run_dir / "escalation.md").read_text()
    assert "Task m1-t1: af-pr-critic failed" in text and "boom" in text and not merges(repo)


def test_critic_runs_without_ci(repo, agents, monkeypatch):
    set_config(repo, ci_check_name="")
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    _, status = run(repo, monkeypatch)
    t = state_of(repo)[1]["tasks"]["m1-t1"]
    assert status == "done" and "pr-critic" in agents.roles() and t["critic_sha"] == t["passed_sha"]


def test_merge_task_needs_ci_and_critic_on_the_same_sha(repo, tmp_path):
    agentflow.save_task(tmp_path, "m1-t1", pr="https://github.com/me/proj/pull/1", passed_sha="aaa",
                        critic_sha="bbb")
    with pytest.raises(agentflow.Stop):
        agentflow.merge_task(tmp_path, repo, "m1-t1")
    assert "Task m1-t1: CI and critic passed different commits" in (tmp_path / "escalation.md").read_text()
    assert not merges(repo)


@pytest.mark.parametrize("stop, code", [(KeyboardInterrupt(), 130), (agentflow.UsageLimit("3pm"), 130)],
                         ids=["ctrl-c", "usage limit"])
def test_stop_during_the_review_resumes_and_merges_once(repo, agents, monkeypatch, tmp_path, stop, code):
    counted(repo, tmp_path)
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    agents.pr_critic = [stop]
    run_dir, st = stop_run(repo, monkeypatch, code)
    assert st["tasks"]["m1-t1"]["status"] == "review" and "critic_sha" not in st["tasks"]["m1-t1"]
    n, before = len(agents.calls), progress(repo, tmp_path)
    assert resume(repo, run_dir) == "done"
    assert agents.roles()[n:] == ["pr-critic", "lessons"]
    after = progress(repo, tmp_path)
    assert after[0] == before[0] + 2 and after[1] > before[1]  # checks and CI ran again (+1 for the lessons commit)
    assert merges(repo) == [state_of(repo)[1]["tasks"]["m1-t1"]["pr"]]


def test_interrupted_critic_fix_keeps_its_try(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), lambda cwd: KeyboardInterrupt()]
    agents.pr_critic = [blocked("a.txt")]
    run_dir, st = stop_run(repo, monkeypatch)
    assert "critic_rounds" not in st["tasks"]["m1-t1"]
    agents.coder = [commit_file("half.txt", "m1 t1: half"), commit_file("fix.txt", "m1 t1: critic fix")]
    agents.pr_critic = [blocked("a.txt")]  # the second no in time, but still the first counted one
    assert resume(repo, run_dir) == "done"
    assert state_of(repo)[1]["tasks"]["m1-t1"]["critic_rounds"] == 1
    assert "The code critic said no" in coder_calls(agents)[-1]["prompt"]


def test_resume_after_a_critic_escalation_resets_the_rounds(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m1 t1: b")]
    agents.pr_critic = [blocked("a.txt"), blocked("b.txt")]
    run_dir, st = stop_run(repo, monkeypatch, 1)
    assert st["tasks"]["m1-t1"]["critic_rounds"] == 1
    agents.coder = [commit_file("c.txt", "m1 t1: c")]
    agents.pr_critic = [blocked("c.txt")]  # gets a fix again, then passes
    assert resume(repo, run_dir) == "done"
    assert verdicts(run_dir) == [f"m1-t1-r{n}.json" for n in range(1, 5)]
    assert len(merges(repo)) == 1 and (Path(st["worktree"]) / "c.txt").exists()


def test_resume_does_not_review_a_passed_head_again(repo, agents, monkeypatch):
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    interrupt_once(monkeypatch, "sync_task")
    run_dir, st = stop_run(repo, monkeypatch)
    n = len(agents.calls)
    assert resume(repo, run_dir) == "done"
    assert agents.roles()[n:] == ["lessons"] and verdicts(run_dir) == ["m1-t1-r1.json"]


# ----- reports -----

def test_pr_body_links_task_prs_and_leaves_out_merge_commits(repo, tmp_path):
    run_dir = tmp_path / "r1"
    (run_dir / "specs").mkdir(parents=True)
    (run_dir / "milestones.json").write_text(json.dumps([{"id": "m1", "title": "first"}]))
    (run_dir / "specs" / "m1.tasks.json").write_text(json.dumps([task("t1"), task("t2")]))
    agentflow.save_task(run_dir, "m1-t1", pr="https://github.com/me/proj/pull/2")
    sh(repo, "git", "checkout", "-q", "-b", "af/r1")
    sh(repo, "git", "checkout", "-q", "-b", "side")
    commit_file("a.txt", "m1 t1: a")(repo)
    sh(repo, "git", "checkout", "-q", "af/r1")
    sh(repo, "git", "merge", "-q", "--no-ff", "-m", "Merge pull request #2 from side", "side")
    body = agentflow.pr_body(run_dir, repo, "https://github.com/me/proj", "main")
    assert "| Task | Spec section | PR | Commits |" in body
    rows = {l.split()[1]: l for l in body.splitlines() if l.startswith(("| t1", "| t2"))}
    assert "https://github.com/me/proj/pull/2" in rows["t1"]
    assert sh(repo, "git", "log", "--format=%h", "side", "-1") in rows["t1"]
    assert rows["t2"].endswith("| - | - |")
    assert "Merge pull request" not in body


def test_run_reports_task_prs(repo, agents, monkeypatch):
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")]
    run_dir, _ = run(repo, monkeypatch)
    _, st = state_of(repo)
    body = (run_dir / "pr_body.md").read_text()
    assert all(t["pr"] in body for t in st["tasks"].values())
    report = (run_dir / "code" / "m1.md").read_text()
    assert f"| t1 make m1 | {st['tasks']['m1-t1']['pr']} | 1 |" in report
