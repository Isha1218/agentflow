"""Real model call. Skipped unless AGENTFLOW_SMOKE=1 (costs a few cents)."""
import os
import subprocess

import pytest

import agentflow

pytestmark = pytest.mark.skipif(os.environ.get("AGENTFLOW_SMOKE") != "1", reason="set AGENTFLOW_SMOKE=1")


def test_real_coder_can_edit_run_commands_and_commit(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], cwd=repo, check=True)
    prompt = ('Create hello.txt containing hi. Then run: python3 -c "open(\'ran.txt\',\'w\').write(\'ok\')". '
              'Then git add both files and commit with message "m1 t1: smoke". End with ## Decisions and None.')
    session = {"id": "00000000-0000-4000-8000-" + os.urandom(6).hex(), "new": True}
    agentflow.call("coder", prompt, tmp_path / "run", cwd=repo, session=session)
    assert (repo / "hello.txt").exists() and (repo / "ran.txt").exists()
    log = subprocess.run(["git", "log", "--format=%s"], cwd=repo, capture_output=True, text=True).stdout
    assert "m1 t1: smoke" in log
