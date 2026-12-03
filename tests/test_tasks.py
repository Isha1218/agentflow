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
