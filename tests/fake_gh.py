#!/usr/bin/env python3
"""Stand-in for gh. Logs argv to $FAKE_GH_LOG. `pr checks` replies pop from $FAKE_GH_CHECKS.
PRs are stored in $FAKE_GH_LOG.prs.json; `pr merge` moves the real base branch on origin."""
import fcntl, json, os, subprocess, sys

lock = open(os.environ["FAKE_GH_LOG"] + ".lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)  # task threads call gh at once; the store and queue are plain files

args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
cmd = " ".join(args[:2])
store = os.environ["FAKE_GH_LOG"] + ".prs.json"
prs = json.load(open(store)) if os.path.exists(store) else {}


def opt(name):
    return args[args.index(name) + 1]


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True)


def remote_head(branch):
    return git("ls-remote", "origin", f"refs/heads/{branch}").stdout.split("\t")[0]


def save():
    with open(store, "w") as f:
        json.dump(prs, f)


if cmd == "auth status":
    sys.exit(1 if os.environ.get("FAKE_GH_LOGGED_OUT") else 0)
if cmd == "repo view":
    print("https://github.com/me/proj")
elif cmd == "pr list":
    found = [u for u, p in prs.items() if p["head"] == opt("--head") and p["state"] == "OPEN"]
    print(os.environ.get("FAKE_GH_EXISTING_PR") or (found[0] if found else ""))
elif cmd == "pr create":
    url = f"https://github.com/me/proj/pull/{len(prs) + 1}"
    prs[url] = {"base": opt("--base"), "head": opt("--head"), "state": "OPEN"}
    save()
    print(url)
elif cmd == "pr view":
    pr = prs.get(args[2])
    if opt("--json") == "state":
        print(pr["state"] if pr else "OPEN")
    elif pr:
        print(remote_head(pr["head"]))
    else:
        print(git("rev-parse", "@{u}").stdout.strip())
elif cmd == "pr merge":
    pr, sha = prs[args[2]], opt("--match-head-commit")
    if sha != remote_head(pr["head"]):
        sys.exit("Head branch was modified. Review and try the merge again.")
    pushed = git("push", "-q", "origin", f"{sha}:refs/heads/{pr['base']}")
    if pushed.returncode:
        sys.exit(pushed.stderr)
    pr["state"] = "MERGED"
    save()
elif cmd == "pr checks":
    path = os.environ["FAKE_GH_CHECKS"]
    queue = json.load(open(path))
    reply = queue.pop(0) if len(queue) > 1 else queue[0]
    json.dump(queue, open(path, "w"))
    print(json.dumps([{"name": "pytest", "bucket": reply, "link": "https://github.com/me/proj/actions/runs/7/job/8"}]))
elif cmd == "run view":
    print("FAILED test_x.py::test_ci - assert CI")
