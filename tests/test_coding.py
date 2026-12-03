import json
from pathlib import Path

import pytest

import agentflow
from conftest import answers, commit_file, gh_log, set_config, sh, state_of


def run(proj, monkeypatch, *replies):
    answers(monkeypatch, *(replies or ("approve",)))
    return agentflow.run("make two files", proj)


# ----- preflight -----

@pytest.mark.parametrize("breakage, msg", [
    ("no-origin", "no git remote 'origin'"),
    ("logged-out", "gh is missing or not logged in"),
    ("no-main", "no branch 'trunk'"),
])
def test_preflight_fails_before_any_agent_call(repo, agents, monkeypatch, capsys, breakage, msg):
    if breakage == "no-origin":
        sh(repo, "git", "remote", "remove", "origin")
    if breakage == "logged-out":
        monkeypatch.setenv("FAKE_GH_LOGGED_OUT", "1")
    if breakage == "no-main":
        set_config(repo, base_branch="trunk")
    with pytest.raises(SystemExit) as e:
        run(repo, monkeypatch)
    assert msg in str(e.value) and agents.calls == []
    assert not list((repo / ".agentflow" / "runs").iterdir())


def test_preflight_not_a_git_repo(tmp_path, agents, monkeypatch):
    agentflow.init(tmp_path)
    with pytest.raises(SystemExit) as e:
        run(tmp_path, monkeypatch)
    assert "not a git repo" in str(e.value) and agents.calls == []


# ----- the whole run -----

def test_full_run_codes_each_milestone_and_opens_one_green_pr(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f m1.txt")
    agents.coder = [commit_file("m1.txt", "m1 t1: make m1", decisions="used a plain text file"),
                    commit_file("m2.txt", "m2 t1: make m2")]
    run_dir, status = run(repo, monkeypatch)
    assert status == "done"
    assert agents.roles() == ["planner", "plan-critic", "spec-writer", "plan-critic", "coder", "pr-critic",
                              "spec-writer", "plan-critic", "coder", "pr-critic", "lessons"]
    st = json.loads((run_dir / "state.json").read_text())
    wt = Path(st["worktree"])
    assert st["status"] == "done" and st["milestones"] == {"m1": "coded", "m2": "coded"}
    assert wt.parent.name == "proj-af" and not str(wt).startswith(str(repo) + "/")
    assert all(c["cwd"] == wt for c in agents.calls if c["role"] == "spec-writer")
    assert [c["cwd"].name for c in agents.calls if c["role"] == "coder"] == \
        [f"{run_dir.name}--m1-t1", f"{run_dir.name}--m2-t1"]
    m2_spec_prompt = [c["prompt"] for c in agents.calls if c["role"] == "spec-writer"][1]
    assert "# Earlier specs (built)" in m2_spec_prompt and "m1.txt" in m2_spec_prompt
    assert sh(repo, "git", "log", "--oneline", "main").count("\n") == 0  # main untouched
    assert (wt / "docs" / "specs" / run_dir.name / "m1.md").exists()
    assert "- (coder) used a plain text file" in (run_dir / "specs" / "m1.md").read_text()
    creates = [a for a in gh_log(repo) if a[:2] == ["pr", "create"]]
    run_branch = f"af/{run_dir.name}"
    assert [a[a.index("--base") + 1] for a in creates] == [run_branch, run_branch, "main"]
    assert [a[a.index("--head") + 1] for a in creates] == [f"{run_branch}--m1-t1", f"{run_branch}--m2-t1", run_branch]
    assert creates[0][creates[0].index("--title") + 1] == "m1 t1: make m1"
    task_body = (run_dir / "pr_body_m1-t1.md").read_text()
    assert "make m1" in task_body and "## Spec section: Behavior" in task_body and "file exists" in task_body
    merges = [a for a in gh_log(repo) if a[:2] == ["pr", "merge"]]
    assert [a[-1] for a in merges] == [st["tasks"][k]["passed_sha"] for k in ("m1-t1", "m2-t1")]
    assert all("--merge" in a and "--delete-branch" not in a for a in merges)
    assert [t["status"] for t in st["tasks"].values()] == ["merged", "merged"]
    assert sorted(p.name for p in wt.parent.iterdir()) == [run_dir.name]  # task worktrees are gone
    assert sh(repo, "git", "branch", "--list", f"{run_branch}--*") == ""
    body = (run_dir / "pr_body.md").read_text()
    assert f"/blob/af/{run_dir.name}/docs/specs/{run_dir.name}/m1.md#behavior" in body
    assert "used a plain text file" in body
    m1_hash = sh(wt, "git", "log", "--format=%h", "--grep", "m1 t1:")
    assert m1_hash in body


def test_failing_check_retries_three_times_then_opus_then_succeeds(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f fixed.txt")
    noop = commit_file("junk.txt", None)  # leaves an uncommitted change
    agents.coder = [commit_file("a.txt", "m1 t1: a"), noop, noop, noop, commit_file("fixed.txt", "m1 fix"),
                    commit_file("b.txt", "m2 t1: b")]
    run_dir, status = run(repo, monkeypatch)
    assert status == "done"
    m1_models = [c["model"] for c in agents.calls if c["role"] == "coder"][:5]
    assert m1_models == [None, None, None, None, "opus"]
    wt = Path(json.loads((run_dir / "state.json").read_text())["worktree"])
    assert "m1 t1: uncommitted coder changes" in sh(wt, "git", "log", "--format=%s")


def test_checks_never_pass_escalates(repo, agents, monkeypatch):
    set_config(repo, test_cmd="false")
    agents.coder = [commit_file(f"f{i}.txt", f"m1 t1: try {i}") for i in range(5)]
    with pytest.raises(SystemExit) as e:
        run(repo, monkeypatch)
    assert e.value.code == 1
    run_dir, st = state_of(repo)
    assert st["status"] == "escalated" and st["stopped"] == "escalated"
    assert "Task m1-t1: checks still fail" in (run_dir / "escalation.md").read_text()
    assert len([c for c in agents.calls if c["role"] == "coder"]) == 5
    assert not [a for a in gh_log(repo) if a[:2] == ["pr", "create"]]


def test_no_commit_counts_as_a_failed_try(repo, agents, monkeypatch):
    nothing = lambda cwd: "nothing\n## Decisions\nNone\n"
    agents.coder = [nothing, commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")]
    run_dir, status = run(repo, monkeypatch)
    fix_prompt = [c["prompt"] for c in agents.calls if c["role"] == "coder"][1]
    assert status == "done" and "no commit since start" in fix_prompt


def test_max_turns_counts_as_a_failed_try(repo, agents, monkeypatch):
    def out_of_turns(cwd):
        commit_file("half.txt", "m1 t1: half")(cwd)
        return agentflow.AgentError("af-coder: error_max_turns", "error_max_turns")
    agents.coder = [out_of_turns, commit_file("rest.txt", "m1 t2: rest"), commit_file("b.txt", "m2 t1: b")]
    run_dir, status = run(repo, monkeypatch)
    fix_prompt = [c["prompt"] for c in agents.calls if c["role"] == "coder"][1]
    assert status == "done" and "ran out of turns" in fix_prompt


def test_coder_sessions_are_resumed_for_fixes(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test -f ok.txt")
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("ok.txt", "m1 fix"), commit_file("b.txt", "m2 t1: b")]
    run(repo, monkeypatch)
    s = [c["session"] for c in agents.calls if c["role"] == "coder"]
    assert s[0].get("new") and not s[1].get("new") and s[1]["id"] == s[0]["id"]  # fix resumes m1's session
    assert s[2].get("new") and s[2]["id"] != s[0]["id"]  # m2 starts its own


# ----- CI -----

def test_ci_fail_then_fix_pushes_again_without_a_second_pr(repo, agents, monkeypatch):
    (repo.parent / "checks.json").write_text('["pass", "pass", "fail", "pass"]')  # the final PR fails once
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b"),
                    commit_file("ci.txt", "m2 ci fix", decisions="pinned the CI python")]
    run_dir, status = run(repo, monkeypatch)
    assert status == "done"
    ci_prompt = [c["prompt"] for c in agents.calls if c["role"] == "coder"][2]
    assert "FAILED test_x.py::test_ci" in ci_prompt
    log = gh_log(repo)
    assert len([a for a in log if a[:2] == ["pr", "create"] and "main" in a]) == 1
    assert [a for a in log if a[:2] == ["pr", "edit"]]
    assert "pinned the CI python" in (run_dir / "specs" / "m2.md").read_text()
    assert "pinned the CI python" in (run_dir / "pr_body.md").read_text()


def test_ci_fixes_share_one_budget(repo, agents, monkeypatch):
    (repo.parent / "checks.json").write_text('["pass", "pass", "fail"]')
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")] + \
        [commit_file(f"c{i}.txt", f"m2 ci {i}") for i in range(4)]
    with pytest.raises(SystemExit):
        run(repo, monkeypatch)
    run_dir, st = state_of(repo)
    assert st["status"] == "escalated" and st["retries"] == 4
    assert len([c for c in agents.calls if c["role"] == "coder"]) == 6
    assert "CI still fails" in (run_dir / "escalation.md").read_text()


def test_no_push_while_local_checks_fail_during_ci_fix(repo, agents, monkeypatch):
    set_config(repo, test_cmd="test ! -f broken.txt")
    (repo.parent / "checks.json").write_text('["pass", "pass", "fail", "pass"]')
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b"),
                    commit_file("broken.txt", "m2 ci bad"),
                    lambda cwd: (sh(cwd, "git", "rm", "-q", "broken.txt"), sh(cwd, "git", "commit", "-q", "-m", "m2 ci good"), "ok\n## Decisions\nNone")[-1]]
    run_dir, status = run(repo, monkeypatch)
    assert status == "done"
    wt = Path(json.loads((run_dir / "state.json").read_text())["worktree"])
    pushed = sh(wt, "git", "log", "--format=%s", "@{u}")
    assert "m2 ci good" in pushed


def test_empty_ci_check_name_skips_ci(repo, agents, monkeypatch, capsys):
    set_config(repo, ci_check_name="")
    agents.coder = [commit_file("a.txt", "m1 t1: a"), commit_file("b.txt", "m2 t1: b")]
    _, status = run(repo, monkeypatch)
    assert status == "done" and not [a for a in gh_log(repo) if a[:2] == ["pr", "checks"]]
    assert "local checks are the gate" in capsys.readouterr().out


# ----- wait_ci -----

def test_wait_ci_cancel_is_stuck_and_timeout(repo, monkeypatch):
    wt = repo
    sh(repo, "git", "checkout", "-q", "-b", "x")
    sh(repo, "git", "push", "-q", "-u", "origin", "x")
    (repo.parent / "checks.json").write_text('["cancel"]')
    assert agentflow.wait_ci(wt, "pr", "pytest")[0] == "stuck"
    (repo.parent / "checks.json").write_text('["pending"]')
    clock = iter(range(0, 10000, 30))
    result, report = agentflow.wait_ci(wt, "pr", "pytest", now=lambda: next(clock))
    assert result == "stuck" and "within 15 minutes" in report


def test_wait_ci_waits_until_pr_head_matches(repo, monkeypatch):
    sh(repo, "git", "checkout", "-q", "-b", "x")
    sh(repo, "git", "push", "-q", "-u", "origin", "x")
    (repo / "new.txt").write_text("x")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "local only")
    polls = []
    def sleep(_):
        polls.append(1)
        sh(repo, "git", "push", "-q")
    assert agentflow.wait_ci(repo, "pr", "pytest", sleep=sleep)[0] == "pass"
    assert len(polls) == 1


def test_pr_body_falls_back_to_links_when_too_long(repo, agents, monkeypatch):
    agents.coder = [commit_file("a.txt", "m1 t1: a", decisions="x" * 70000), commit_file("b.txt", "m2 t1: b")]
    run_dir, _ = run(repo, monkeypatch)
    body = (run_dir / "pr_body.md").read_text()
    assert len(body) < 60000 and "#decisions" in body


def test_checks_leave_no_python_caches_to_commit(tmp_path):
    (tmp_path / "mod.py").write_text("X = 1\n")
    (tmp_path / "test_mod.py").write_text("import mod\n\ndef test_x():\n    assert mod.X == 1\n")
    ok, _ = agentflow.run_checks(tmp_path, {"test_cmd": "python3 -m pytest -q -p no:cacheprovider", "lint_cmd": ""})
    assert ok and not list(tmp_path.rglob("*.pyc"))
