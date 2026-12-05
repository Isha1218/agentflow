import datetime
import io
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentflow

FAKE = Path(__file__).resolve().parent / "fake_claude.py"
SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "verdict.json"


def result(**kw):
    out = {"type": "result", "subtype": "success", "is_error": False, "result": "hello",
           "total_cost_usd": 0.01, "num_turns": 1, "session_id": "s1",
           "modelUsage": {"claude-sonnet-5-5": {}}}
    out.update(kw)
    return json.dumps(out)


@pytest.fixture
def fake(tmp_path, monkeypatch):
    args = tmp_path / "args.json"
    monkeypatch.setenv("AGENTFLOW_CLAUDE", str(FAKE))
    monkeypatch.setenv("FAKE_ARGS", str(args))

    def set_out(text):
        monkeypatch.setenv("FAKE_OUT", text)
        return args
    return set_out


def test_init_creates_files_and_keeps_edits(tmp_path):
    af = agentflow.init(tmp_path)
    for name in ("config.toml", "pipeline.toml", ".gitignore"):
        assert (af / name).exists()
    assert (af / "runs").is_dir()
    assert (af / ".gitignore").read_text() == "runs/\n"
    assert not (af / "decisions.md").exists()
    (af / "decisions.md").write_text("mine")
    agentflow.init(tmp_path)
    assert (af / "decisions.md").read_text() == "mine"


def write_decisions(root, text):
    (root / ".agentflow").mkdir(exist_ok=True)
    (root / ".agentflow" / "decisions.md").write_text(text)


@pytest.mark.parametrize("text, expected", [
    (None, ""),
    ("", ""),
    ("# Decisions\n", ""),
    ("# D\n\n## More\n  \n", ""),
    ("# D\n- a\n", "# D\n- a"),
    ("#1 rule: keep it short\n", "#1 rule: keep it short"),
])
def test_decisions_text(tmp_path, text, expected):
    if text is not None:
        write_decisions(tmp_path, text)
    assert agentflow.decisions_text(tmp_path) == expected


def test_context_adds_decisions_only_with_text(tmp_path):
    job = {"step": {"inputs": []}, "out": "overview.md", "milestone": None}
    title = "# Lessons from earlier runs (decisions.md)"
    assert title not in agentflow.context(job, tmp_path, tmp_path)
    write_decisions(tmp_path, "# Decisions\n")
    assert title not in agentflow.context(job, tmp_path, tmp_path)
    write_decisions(tmp_path, "- keep fakes in tests/\n")
    text = agentflow.context(job, tmp_path, tmp_path)
    assert f"{title}\n\n- keep fakes in tests/\n\n# Repo" in text


def test_default_pipeline_loads():
    steps = agentflow.load_pipeline(agentflow.HOME / "pipeline.toml")
    assert [s["role"] for s in steps] == ["researcher", "architect", "planner", "spec-writer", "coder"]
    researcher, architect, planner, spec_writer, coder = steps
    for step, output, inputs in ((researcher, "research.md", ["idea.md"]),
                                 (architect, "architecture.md", ["idea.md", "research.md"])):
        assert step["deep"] is True and step["check"] == "notes" and step["gate"] == "auto"
        assert step["critic"] == "plan-critic" and step["cap"] == 2
        assert step["output"] == output and step["inputs"] == inputs
    assert planner["inputs"] == ["idea.md", "research.md", "architecture.md"]
    assert not any(s["deep"] for s in (planner, spec_writer, coder))
    assert coder["check"] == "code" and "specs/{id}.md" in coder["inputs"]
    assert planner["critic"] == spec_writer["critic"] == "plan-critic"
    assert spec_writer["each"] == "milestone" and spec_writer["gate"] == "auto"
    for step in steps:
        assert (agentflow.HOME / "agents" / f"af-{step['role']}.md").exists()
        if step["critic"]:
            assert (agentflow.HOME / "agents" / f"af-{step['critic']}.md").exists()


@pytest.mark.parametrize("role, model, tools, mode, turns", [
    ("researcher", "sonnet", "Read, Grep, Glob, WebSearch, WebFetch", "default", 40),
    ("architect", "opus", "Read, Grep, Glob", None, 30),
])
def test_deep_agent_settings(role, model, tools, mode, turns):
    assert agentflow.agent_setting(role, "name") == f"af-{role}"
    assert agentflow.agent_setting(role, "model") == model
    assert agentflow.agent_setting(role, "tools") == tools
    assert agentflow.agent_setting(role, "permissionMode") == mode
    assert agentflow.max_turns(role) == turns


def test_researcher_command_allows_web_tools(tmp_path, fake):
    args = fake(result())
    agentflow.call("researcher", "x", tmp_path)
    argv = json.loads(args.read_text())["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Grep,Glob,WebSearch,WebFetch"


def test_pipeline_fills_defaults_and_rejects_missing_keys(tmp_path):
    p = tmp_path / "p.toml"
    p.write_text('[[step]]\nrole = "x"\noutput = "y.md"\n')
    assert agentflow.load_pipeline(p)[0] == {"role": "x", "output": "y.md", "inputs": [], "critic": None, "cap": 2,
                                             "check": None, "each": None, "gate": "always", "deep": False}
    p.write_text('[[step]]\nrole = "x"\n')
    with pytest.raises(ValueError, match="output"):
        agentflow.load_pipeline(p)
    p.write_text("")
    with pytest.raises(ValueError):
        agentflow.load_pipeline(p)


def test_call_returns_text_and_logs_cost(tmp_path, fake):
    args = fake(result())
    assert agentflow.call("planner", "an idea", tmp_path / "run") == "hello"
    sent = json.loads(args.read_text())
    assert sent["stdin"] == "an idea"
    assert sent["argv"][:3] == ["-p", "--agent", "af-planner"]
    assert "--no-session-persistence" in sent["argv"]
    entry = json.loads((tmp_path / "run" / "cost.jsonl").read_text())
    assert entry["role"] == "planner" and entry["cost_usd"] == 0.01
    assert entry["models"] == ["claude-sonnet-5-5"]


def test_call_with_schema_returns_structured_output(tmp_path, fake):
    verdict = {"verdict": "pass", "blocking": [], "nits": []}
    args = fake(result(structured_output=verdict))
    assert agentflow.call("plan-critic", "spec", tmp_path, schema=SCHEMA) == verdict
    argv = json.loads(args.read_text())["argv"]
    assert json.loads(argv[argv.index("--json-schema") + 1])["required"] == ["verdict", "blocking", "nits"]


def test_call_errors_still_log_cost(tmp_path, fake):
    fake(result(subtype="error_max_turns", is_error=True))
    with pytest.raises(agentflow.AgentError, match="error_max_turns"):
        agentflow.call("planner", "x", tmp_path)
    assert json.loads((tmp_path / "cost.jsonl").read_text())["subtype"] == "error_max_turns"


def test_call_missing_structured_output_is_an_error(tmp_path, fake):
    fake(result())
    with pytest.raises(agentflow.AgentError, match="structured"):
        agentflow.call("plan-critic", "x", tmp_path, schema=SCHEMA)


def test_call_non_json_output_is_an_error(tmp_path, fake):
    fake("not json")
    with pytest.raises(agentflow.AgentError, match="no JSON"):
        agentflow.call("planner", "x", tmp_path)


def test_call_passes_max_turns_from_agent_file(tmp_path, fake):
    args = fake(result())
    agentflow.call("plan-critic", "x", tmp_path)
    argv = json.loads(args.read_text())["argv"]
    assert argv[argv.index("--max-turns") + 1] == "15"


def test_unknown_role_has_no_max_turns():
    assert agentflow.max_turns("no-such-role") is None


def test_critics_can_return_structured_output():
    # Without StructuredOutput in tools, --json-schema calls come back empty.
    for step in agentflow.load_pipeline(agentflow.HOME / "pipeline.toml"):
        if step["critic"]:
            text = (agentflow.HOME / "agents" / f"af-{step['critic']}.md").read_text()
            tools = re.search(r"^tools:(.*)$", text, re.MULTILINE).group(1)
            assert "StructuredOutput" in tools


@pytest.mark.parametrize("body, msg", [
    ('role = "x"\noutput = "y"\nextract_tasks = true', "unknown key 'extract_tasks': delete .agentflow/pipeline.toml"),
    ('role = "x"\noutput = "y"\ncheck = "nope"', "check must be"),
    ('role = "x"\noutput = "y"\neach = "task"', "each must be"),
    ('role = "x"\noutput = "y"\ngate = "never"', "gate must be"),
    ('role = "x"\noutput = "y"\ndeep = "yes"', "deep must be true or false"),
    ('role = "x"\noutput = "y"\ndeep = 1', "deep must be true or false"),
    ('role = "x"\noutput = "y"\ndeep = true\neach = "milestone"', "a deep step cannot have 'each'"),
])
def test_pipeline_rejects_bad_keys(tmp_path, body, msg):
    p = tmp_path / "p.toml"
    p.write_text("[[step]]\n" + body + "\n")
    with pytest.raises(ValueError, match=re.escape(msg)):
        agentflow.load_pipeline(p)


def test_pipeline_accepts_deep_and_notes(tmp_path):
    p = tmp_path / "p.toml"
    p.write_text('[[step]]\nrole = "x"\noutput = "y.md"\ncheck = "notes"\ndeep = true\n')
    step = agentflow.load_pipeline(p)[0]
    assert step["deep"] is True and step["check"] == "notes"


def agent_text(role):
    return (agentflow.HOME / "agents" / f"af-{role}.md").read_text()


def test_spec_writer_agent():
    assert agentflow.max_turns("spec-writer")
    assert "planned, not built" in agent_text("spec-writer")
    for h in agentflow.SPEC_HEADINGS:
        assert f"## {h}" in agent_text("spec-writer")


def test_critic_prompt_scopes_by_document_type():
    text = agent_text("plan-critic")
    assert "# Overview to review" in text and "# Spec to review: <id>" in text
    assert "# Notes to review: <file>" in text
    assert "notes" in agentflow.agent_setting("plan-critic", "description")
    assert "Work that other milestones own is not missing" in text
    assert "task rules do not apply" in text
    assert "planned" in text


def test_coder_command_has_permission_flags_and_session(tmp_path, fake):
    args = fake(result(session_id="new-id"))
    session = {"id": "old-id"}
    agentflow.call("coder", "x", tmp_path, session=session, model="opus")
    argv = json.loads(args.read_text())["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "Bash" in argv[argv.index("--allowedTools") + 1].split(",")
    assert argv[argv.index("--resume") + 1] == "old-id"
    assert argv[argv.index("--model") + 1] == "opus"
    assert "--no-session-persistence" not in argv
    assert session["id"] == "new-id"


def test_planning_command_has_no_permission_flags(tmp_path, fake):
    args = fake(result())
    agentflow.call("planner", "x", tmp_path)
    argv = json.loads(args.read_text())["argv"]
    for flag in ("--permission-mode", "--allowedTools", "--resume", "--model"):
        assert flag not in argv
    assert "--no-session-persistence" in argv


def test_new_session_uses_session_id_and_error_keeps_subtype(tmp_path, fake):
    args = fake(result(session_id="s9", subtype="error_max_turns", is_error=True))
    session = {"id": "s9", "new": True}
    with pytest.raises(agentflow.AgentError) as e:
        agentflow.call("coder", "x", tmp_path, session=session)
    argv = json.loads(args.read_text())["argv"]
    assert e.value.subtype == "error_max_turns" and session["id"] == "s9"
    assert argv[argv.index("--session-id") + 1] == "s9" and "--resume" not in argv


@pytest.mark.parametrize("text, resets", [
    ("5-hour limit reached ∙ resets 3pm", "3pm"),
    ("You've hit your limit · resets 3pm (Europe/London)", "3pm (Europe/London)"),
    ("noise\nYOU'VE HIT YOUR LIMIT · resets 3pm\nmore noise", "3pm"),
    ('{"result": "5-hour limit reached ∙ resets 3pm", "x": 1}', "3pm"),
    ("Claude AI usage limit reached", "at an unknown time"),
    ("Claude AI usage limit reached|soon", "at an unknown time"),
    ("Claude AI usage limit reached|99999999999999999999", "at an unknown time"),
    ("API Error: 500 internal server error", None),
    ("rate limited, try again", None),
    ("", None),
])
def test_usage_limit_table(text, resets):
    assert agentflow.usage_limit(text) == resets


def test_usage_limit_epoch_is_local_time():
    want = datetime.datetime.fromtimestamp(1764694800).strftime("%Y-%m-%d %H:%M")
    assert agentflow.usage_limit("Claude AI usage limit reached|1764694800") == want

LIMIT = "5-hour limit reached ∙ resets 3pm"


def test_call_limit_result_raises_and_logs_cost(tmp_path, fake):
    fake(result(is_error=True, result=LIMIT))
    with pytest.raises(agentflow.UsageLimit) as e:
        agentflow.call("planner", "x", tmp_path)
    assert e.value.resets == "3pm" and not isinstance(e.value, agentflow.AgentError)
    assert json.loads((tmp_path / "cost.jsonl").read_text())["cost_usd"] == 0.01


def test_call_limit_in_non_json_output_raises(tmp_path, fake):
    fake(LIMIT)
    with pytest.raises(agentflow.UsageLimit) as e:
        agentflow.call("planner", "x", tmp_path)
    assert e.value.resets == "3pm"


def test_call_limit_only_in_stderr_raises(tmp_path, monkeypatch):
    cli = tmp_path / "claude"
    cli.write_text(f"#!/bin/sh\necho '{LIMIT}' >&2\nexit 1\n")
    cli.chmod(0o755)
    monkeypatch.setenv("AGENTFLOW_CLAUDE", str(cli))
    with pytest.raises(agentflow.UsageLimit):
        agentflow.call("planner", "x", tmp_path)


def test_call_success_mentioning_the_limit_does_not_raise(tmp_path, fake):
    fake(result(result=LIMIT))
    assert agentflow.call("planner", "x", tmp_path) == LIMIT


def test_cli_call_reports_the_limit(tmp_path, fake, monkeypatch):
    fake(result(is_error=True, result=LIMIT))
    monkeypatch.setattr("sys.stdin", io.StringIO("x"))
    with pytest.raises(SystemExit) as e:
        agentflow.main(["call", "planner", "--run", str(tmp_path)])
    # a string code means exit status 1
    assert e.value.code == "error: usage limit hit. it resets 3pm."


def test_usage_limit_matches_the_real_5_hour_message():
    msg = "You've hit your 5-hour limit · resets 11:40pm (America/Los_Angeles)"
    assert agentflow.usage_limit(msg) == "11:40pm (America/Los_Angeles)"
