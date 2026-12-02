#!/usr/bin/env python3
"""Stand-in for `claude -p`: records its args and prints the JSON in $FAKE_OUT."""
import os, sys, json
with open(os.environ["FAKE_ARGS"], "w") as f:
    json.dump({"argv": sys.argv[1:], "stdin": sys.stdin.read()}, f)
print(os.environ["FAKE_OUT"])
