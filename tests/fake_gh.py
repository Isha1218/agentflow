#!/usr/bin/env python3
"""Stand-in for gh. Logs argv to $FAKE_GH_LOG. `pr checks` replies pop from $FAKE_GH_CHECKS."""
import json, os, subprocess, sys

args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
cmd = " ".join(args[:2])
if cmd == "auth status":
    sys.exit(1 if os.environ.get("FAKE_GH_LOGGED_OUT") else 0)
if cmd == "repo view":
    print("https://github.com/me/proj")
elif cmd == "pr list":
    print(os.environ.get("FAKE_GH_EXISTING_PR", ""))
elif cmd == "pr create":
    print("https://github.com/me/proj/pull/1")
elif cmd == "pr view":
    print(subprocess.run(["git", "rev-parse", "@{u}"], capture_output=True, text=True).stdout.strip())
elif cmd == "pr checks":
    path = os.environ["FAKE_GH_CHECKS"]
    queue = json.load(open(path))
    reply = queue.pop(0) if len(queue) > 1 else queue[0]
    json.dump(queue, open(path, "w"))
    print(json.dumps([{"name": "pytest", "bucket": reply, "link": "https://github.com/me/proj/actions/runs/7/job/8"}]))
elif cmd == "run view":
    print("FAILED test_x.py::test_ci - assert CI")
