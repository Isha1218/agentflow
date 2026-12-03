"""The project docs must pass the script's own writing checks."""
from pathlib import Path

import pytest

import agentflow as af

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("name, limit, mentions", [
    pytest.param(
        "README.md", 400,
        ["--deep", "decisions.md", "| M5 | Research and architect agents, memory | done |"],
        id="README.md",
    ),
    pytest.param(
        "docs/design.md", 1200,
        ["--deep", "research.md", "architecture.md", "decisions.md", "escalations.md", "af-lessons", "lessons.md"],
        id="docs/design.md",
        marks=pytest.mark.xfail(strict=True, reason="m4 t2 updates this doc"),
    ),
    pytest.param(
        "project.md", 400,
        ["--deep", "decisions.md", "af-researcher", "af-architect", "af-lessons"],
        id="project.md",
        marks=pytest.mark.xfail(strict=True, reason="m4 t3 updates this doc"),
    ),
])
def test_docs(name, limit, mentions):
    text = (ROOT / name).read_text(encoding="utf-8")
    assert af.writing_issues(text, limit) == []
    assert [m for m in mentions if m not in text] == []
