import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentflow as af

GOOD_TASKS = [{"id": "t1", "title": "a", "deps": [], "hard": False, "test": "run it"},
              {"id": "t2", "title": "b", "deps": ["t1"], "hard": True, "test": "run it"}]


def tasks_doc(body):
    return f"## Tasks\n```json\n{body}\n```\n"


# ----- writing checks -----

def test_short_doc_has_no_writing_issues():
    assert af.writing_issues("## A\n\nShort and clear. Two sentences.\n", 500) == []


def test_word_limit():
    found = af.writing_issues("word. " * 60, 50)
    assert any("60 words of prose" in i["issue"] for i in found)


def test_long_sentence():
    found = af.writing_issues(" ".join(["word"] * 31) + ".", 500)
    assert any(i["where"] == "sentence" and "31 words" in i["issue"] for i in found)


def test_long_section():
    text = "## Big\n\n" + "Short one here. " * 60 + "\n## Small\n\nfine.\n"
    found = af.writing_issues(text, 5000)
    assert [i["where"] for i in found] == ["section 'Big'"]


def test_code_tables_and_headings_do_not_count():
    long_line = " ".join(["word"] * 40)
    text = f"## {long_line}\n\n```\n{long_line}\n```\n| {long_line} |\n|---|\n\nShort.\n"
    assert af.writing_issues(text, 10) == []


def test_line_breaks_end_sentences():
    text = "\n".join(" ".join(["w"] * 20) for _ in range(3))
    assert not any(i["where"] == "sentence" for i in af.writing_issues(text, 500))


# ----- JSON blocks -----

def test_extract_json_ok_and_errors():
    assert af.extract_json(tasks_doc("[1]"), "Tasks") == ([1], None)
    assert "no '## Tasks'" in af.extract_json("## Plan\n", "Tasks")[1]
    assert "does not parse" in af.extract_json(tasks_doc("{nope"), "Tasks")[1]


@pytest.mark.parametrize("tasks, msg", [
    ([], "non-empty"),
    ([1], "JSON object"),
    ([{**GOOD_TASKS[0], "test": " "}], "'test' is empty"),
    ([{**GOOD_TASKS[0], "deps": ["zz"]}], "unknown dep"),
    ([GOOD_TASKS[0], GOOD_TASKS[0]], "unique"),
    ([{**GOOD_TASKS[0], "hard": "no"}], "'hard' must be a bool"),
    ([{**GOOD_TASKS[0], "deps": ["t2"]}, GOOD_TASKS[1]], "cycle"),
    ([{**GOOD_TASKS[0], "deps": ["t1"]}], "cycle"),
])
def test_task_errors(tasks, msg):
    assert any(msg in e for e in af.check_tasks(tasks)), af.check_tasks(tasks)


def test_task_section_check():
    t = {**GOOD_TASKS[0], "section": "Behavior"}
    assert af.check_tasks([t], ["Behavior", "Edge cases"]) == []
    assert any("'section' must be a str" in e for e in af.check_tasks(GOOD_TASKS[:1], ["Behavior"]))
    assert any("not a heading" in e for e in af.check_tasks([{**t, "section": "Nope"}], ["Behavior"]))


@pytest.mark.parametrize("ms, msg", [
    ([], "non-empty"),
    (["x"], "JSON object"),
    ([{"id": "m1", "title": "a", "done": "b"}, {"id": "m1", "title": "a", "done": "b"}], "unique"),
    ([{"id": "m1", "title": "", "done": "b"}], "'title'"),
    ([{"id": "m1", "title": "a"}], "'done'"),
])
def test_milestone_errors(ms, msg):
    assert any(msg in e for e in af.check_milestones(ms))


def test_good_milestones():
    assert af.check_milestones([{"id": "m1", "title": "a", "done": "b"}]) == []


@pytest.mark.parametrize("body, expected", [
    ("None", None), ("none.", None), ("  None  ", None), ("`None`", None),
    ("Adds a cache layer.", "Adds a cache layer."),
])
def test_overview_changes(body, expected):
    assert af.overview_changes(f"## Overview changes\n\n{body}\n\n## Tasks\nx\n") == expected


def test_missing_overview_changes_counts_as_change():
    assert af.overview_changes("## Behavior\nx\n")


# ----- notes files -----

def notes_job():
    return {"step": {"check": "notes"}, "out": "research.md", "milestone": None}


@pytest.mark.parametrize("text, where", [
    (" ".join(["word"] * 31) + ".", "sentence"),
    ("Short one here.\n" * 201, "whole document"),  # 603 words; the limit is 600
])
def test_notes_writing_issues(tmp_path, text, where):
    assert [i["where"] for i in af.write_and_check(notes_job(), tmp_path, text)] == [where]


def test_clean_notes_pass_and_write_only_the_notes(tmp_path):
    text = "Short one here.\n" * 200  # 600 words, no headings, no JSON
    assert af.write_and_check(notes_job(), tmp_path, text) == []
    assert [p.name for p in tmp_path.iterdir()] == ["research.md"]
    assert (tmp_path / "research.md").read_text() == text
