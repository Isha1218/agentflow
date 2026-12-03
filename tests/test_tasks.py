"""One worktree, branch and PR per task."""
import json
from pathlib import Path

import pytest

import agentflow
from conftest import answers, commit_file, gh_log, overview, set_config, sh, spec, state_of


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


def test_next_task_takes_list_order_and_waits_for_deps():
    tasks = [task("t1", "t2"), task("t2"), task("t3")]
    assert agentflow.next_task(tasks, {}, "m1")["id"] == "t2"  # t1 waits for t2
    assert agentflow.next_task(tasks, merged("m1-t2"), "m1")["id"] == "t1"
    assert agentflow.next_task(tasks, merged("m1-t2", "m1-t1"), "m1")["id"] == "t3"
    assert agentflow.next_task(tasks, merged("m1-t1", "m1-t2", "m1-t3"), "m1") is None
    # another milestone's merged tasks and unfinished ones do not count
    assert agentflow.next_task(tasks, merged("m2-t2", **{"m1-t2": {"status": "ci"}}), "m1")["id"] == "t2"


def test_save_task_merges_into_one_task_only(tmp_path):
    agentflow.save_task(tmp_path, "m1-t1", status="coding", retries=0)
    agentflow.save_task(tmp_path, "m1-t2", status="ci")
    agentflow.save_task(tmp_path, "m1-t1", retries=2)
    assert agentflow.load_state(tmp_path)["tasks"] == {"m1-t1": {"status": "coding", "retries": 2},
                                                       "m1-t2": {"status": "ci"}}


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
    set_config(repo, test_cmd="test -f ok1.txt")
    one_milestone(agents, monkeypatch, [task("t1"), task("t2")])
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m1 t1: b"),
                    commit_file("ok1.txt", "m1 t1: ok"), commit_file("c.txt", "m1 t2: c")]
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
    one_milestone(agents, monkeypatch, [task("t1"), task("t2")])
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
    agents.coder = [moved("other.txt", "x\n", commit_file("a.txt", "m1 t1: a"))]
    run_dir, status = run(repo, monkeypatch)
    _, st = state_of(repo)
    wt = Path(st["worktree"])
    assert status == "done" and len(count.read_text().split()) == 2  # before and after sync
    assert len([a for a in gh_log(repo) if a[:2] == ["pr", "checks"]]) == 3  # task twice, final once
    merge = [a for a in gh_log(repo) if a[:2] == ["pr", "merge"]][0]
    assert merge[-1] == st["tasks"]["m1-t1"]["passed_sha"]
    assert (wt / "a.txt").exists() and (wt / "other.txt").exists()
    assert st["tasks"]["m1-t1"]["commits"] == 1


def test_unmoved_run_branch_does_not_rerun_the_gate(repo, agents, monkeypatch, tmp_path):
    count = tmp_path / "checks-run"
    set_config(repo, test_cmd=f"echo x >> {count}")
    one_milestone(agents, monkeypatch, [task("t1")])
    agents.coder = [commit_file("a.txt", "m1 t1: a")]
    run(repo, monkeypatch)
    assert len(count.read_text().split()) == 1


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
        if len(polls) == 2:  # af/<run> moves again while the resolved task is in CI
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
    assert agents.calls[n:] == []  # nothing left for any agent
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
    assert agents.calls[-1]["session"]["id"] == session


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
        assert agents.calls[-1]["session"].get("new")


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
