"""Tests for supervis.prompts — what the supervisor is told about its job and this project."""

from supervis.prompts import SYSTEM_PROMPT, build_system_prompt
from supervis.tools import TOOLS


def test_the_base_prompt_stands_alone():
    prompt = build_system_prompt()
    assert prompt.startswith(SYSTEM_PROMPT)
    assert "## Project Instructions" not in prompt


def test_it_names_itself_supervis_not_a_provider():
    assert "You are supervis" in SYSTEM_PROMPT
    assert "DeepSeek" not in SYSTEM_PROMPT


def test_the_tools_the_prompt_leans_on_exist():
    names = {t["function"]["name"] for t in TOOLS}
    for tool in ("update_plan", "run_claude", "finish", "review_changes", "verify", "escalate", "read_file"):
        assert tool in names
        assert tool in SYSTEM_PROMPT, f"the prompt never mentions {tool}"


def test_verify_commands_are_listed_when_configured():
    prompt = build_system_prompt(verify_commands=["ruff check .", "pytest -q"])
    assert "  ruff check .\n  pytest -q" in prompt
    assert "cannot end as done while any of them fails" in prompt


def test_without_verify_commands_the_supervisor_is_told_nothing_checks_the_work():
    prompt = build_system_prompt()
    assert "No verify commands are configured" in prompt
    assert "read the diff yourself" in prompt


def test_project_instructions_come_last():
    prompt = build_system_prompt(project_instructions="Use TypeScript.", verify_commands=["npm test"])
    assert prompt.endswith("## Project Instructions\nUse TypeScript.")
    assert prompt.index("## This session") < prompt.index("## Project Instructions")


def test_no_dash_bullets():
    """House style: lists use asterisks or numbers."""
    assert not [line for line in SYSTEM_PROMPT.splitlines() if line.lstrip().startswith("- ")]
