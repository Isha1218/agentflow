"""The lessons agent, its prompt and its checks."""
import json

import pytest

import agentflow
from conftest import PASS

NO = {"verdict": "block", "blocking": [{"where": "x", "issue": "bad thing", "fix": "y"}], "nits": []}


def make_run(tmp_path):
    run_dir, wt = tmp_path / "run", tmp_path / "wt"
    (wt / ".agentflow").mkdir(parents=True)
    run_dir.mkdir()
    return run_dir, wt


def test_lessons_agent_settings():
    assert agentflow.agent_setting("lessons", "name") == "af-lessons"
    assert agentflow.agent_setting("lessons", "model") == "sonnet"
    assert agentflow.agent_setting("lessons", "tools") == "Read, Grep, Glob"
    assert agentflow.agent_setting("lessons", "permissionMode") is None
    assert agentflow.max_turns("lessons") == 15


def test_prompt_has_every_section_and_only_said_no_verdicts(tmp_path):
    run_dir, wt = make_run(tmp_path)
    (wt / ".agentflow" / "decisions.md").write_text("- old lesson\n")
    (run_dir / "escalations.md").write_text("## Escalation 2026-12-03 10:00\n\nit broke\n")
    (run_dir / "verdicts").mkdir()
    for name, verdict in (("coder-1.json", NO), ("coder-2.json", PASS),
                          ("planner-1.json", {**NO, "blocking": []}),
                          ("planner-2.json", {**NO, "verdict": "pass"})):
        (run_dir / "verdicts" / name).write_text(json.dumps(verdict))
    (run_dir / "specs").mkdir()
    (run_dir / "specs" / "m1.md").write_text("## Decisions\n- spec choice\n- (coder) used a set\n")
    (run_dir / "specs" / "m2.md").write_text("## Decisions\n- none from coders\n")

    prompt = agentflow.lessons_prompt(run_dir, wt)

    titles = ["# Current decisions.md\n\n- old lesson", "# escalations.md\n\n## Escalation",
              "# Verdicts where a critic said no\n\n## coder-1.json", "# Coder decisions\n\n## m1\n\n- (coder) used a set",
              "# Writing rules"]
    at = [prompt.index(t) for t in titles]
    assert at == sorted(at)
    assert "it broke" in prompt and "bad thing" in prompt
    for left_out in ("coder-2.json", "planner-1.json", "planner-2.json", "spec choice", "## m2"):
        assert left_out not in prompt
    assert prompt.endswith("Return the full new decisions.md. At most 300 words of prose.\n")


def test_prompt_leaves_out_missing_sources(tmp_path):
    run_dir, wt = make_run(tmp_path)
    prompt = agentflow.lessons_prompt(run_dir, wt)
    assert prompt.startswith("# Current decisions.md\n\n(none yet)\n\n# Writing rules")
    for title in ("# escalations.md", "# Verdicts where", "# Coder decisions"):
        assert title not in prompt


def test_prompt_sections_keep_their_last_characters(tmp_path):
    run_dir, wt = make_run(tmp_path)
    (run_dir / "escalations.md").write_text("FIRST" + "x" * 20_000 + "LAST")
    prompt = agentflow.lessons_prompt(run_dir, wt)
    body = prompt.split("# escalations.md\n\n")[1].split("\n\n# Writing rules")[0]
    assert len(body) == 20_000 and body.endswith("LAST") and "FIRST" not in body


def bullets(words):
    """Short bullets under separate headings, so only the total limit can trip."""
    lines = []
    for i in range(0, words, 10):
        if i % 100 == 0:
            lines.append(f"## Part {i}")
        lines.append("- " + " ".join(["w"] * (min(10, words - i) - 1)))
    return "\n".join(lines) + "\n"


def test_301_words_give_an_issue():
    assert agentflow.lessons_issues(bullets(300)) == []
    found = agentflow.lessons_issues(bullets(301))
    assert [i["issue"] for i in found] == ["301 words of prose; the limit is 300"]


@pytest.mark.parametrize("text", ["", "  \n\n"])
def test_empty_text_gives_an_issue(text):
    assert [i["issue"] for i in agentflow.lessons_issues(text)] == ["the reply is empty"]


def test_short_list_is_fine():
    assert agentflow.lessons_issues("- Keep tests fast.\n- One file per store.\n") == []


def test_fake_lessons_queue(agents):
    agents.lessons = ["- a\n"]
    assert agentflow.call("lessons", "x", None) == "- a\n"
    assert agentflow.call("lessons", "x", None) == "- Keep tests fast.\n"
