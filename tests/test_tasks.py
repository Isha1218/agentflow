"""One worktree, branch and PR per task."""
import agentflow
from conftest import sh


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
