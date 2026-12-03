"""One worktree, branch and PR per task."""
import json
from pathlib import Path

import agentflow
from conftest import answers, commit_file, sh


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
    (repo.parent / "checks.json").write_text('["fail", "fail", "pass"]')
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
