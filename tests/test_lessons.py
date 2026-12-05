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


def state(run_dir):
    return json.loads((run_dir / "state.json").read_text())


LONG = bullets(301)


def test_draft_calls_once_and_saves_the_reply(tmp_path, agents):
    run_dir, wt = make_run(tmp_path)
    assert agentflow.draft_lessons(run_dir, wt) == "- Keep tests fast.\n"
    assert agents.roles() == ["lessons"]
    assert agents.calls[0]["cwd"] == wt
    assert (run_dir / "lessons.md").read_text() == "- Keep tests fast.\n"
    assert state(run_dir) == {"phase": "lessons", "lessons": "drafted"}


def test_draft_reuses_an_existing_reply(tmp_path, agents):
    run_dir, wt = make_run(tmp_path)
    (run_dir / "lessons.md").write_text("- saved\n")
    assert agentflow.draft_lessons(run_dir, wt) == "- saved\n"
    assert agents.calls == []
    assert state(run_dir)["lessons"] == "drafted"


def test_draft_fixes_a_long_reply(tmp_path, agents):
    run_dir, wt = make_run(tmp_path)
    agents.lessons = [LONG, "- short\n"]
    assert agentflow.draft_lessons(run_dir, wt) == "- short\n"
    assert agents.roles() == ["lessons", "lessons"]
    fix = agents.calls[1]["prompt"]
    assert "# Your previous output" in fix and "301 words of prose" in fix
    assert (run_dir / "lessons.md").read_text() == "- short\n"
    assert state(run_dir)["lessons_fixes"] == 1


def test_draft_escalates_after_two_fixes(tmp_path, agents):
    run_dir, wt = make_run(tmp_path)
    agents.lessons = [LONG, LONG, LONG]
    with pytest.raises(agentflow.Stop):
        agentflow.draft_lessons(run_dir, wt)
    assert agents.roles() == ["lessons"] * 3
    assert state(run_dir)["lessons_fixes"] == 2
    assert state(run_dir)["stopped"] == "escalated"
    block = (run_dir / "escalations.md").read_text()
    assert "decisions.md still breaks the writing checks after 2 fixes." in block
    assert "301 words of prose" in block


@pytest.mark.parametrize("done,calls", [(1, 1), (2, 0)])
def test_draft_never_goes_over_two_fixes(tmp_path, agents, done, calls):
    run_dir, wt = make_run(tmp_path)
    (run_dir / "lessons.md").write_text(LONG)
    agentflow.save_state(run_dir, lessons_fixes=done)
    agents.lessons = [LONG] * calls
    with pytest.raises(agentflow.Stop):
        agentflow.draft_lessons(run_dir, wt)
    assert len(agents.calls) == calls


def test_draft_escalates_when_the_agent_fails(tmp_path, agents):
    run_dir, wt = make_run(tmp_path)
    agents.lessons = [agentflow.AgentError("af-lessons: boom")]
    with pytest.raises(agentflow.Stop):
        agentflow.draft_lessons(run_dir, wt)
    assert not (run_dir / "lessons.md").exists()
    block = (run_dir / "escalations.md").read_text()
    assert "af-lessons failed" in block and "boom" in block
