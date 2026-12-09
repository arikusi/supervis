"""Tests for supervis.widgets.output_log module.

OutputLog is pure rendering — it holds no streaming state. The buffering it used
to own now lives on the App, which is the only object that sees both this widget
and StreamDisplay; see test_app.py.

RichLog only lays out text once it is mounted and sized, so these run the widget
inside a throwaway app rather than poking at its internals.
"""

from collections.abc import Callable

import pytest
from textual.app import App, ComposeResult

from supervis.widgets.output_log import OutputLog


class _Host(App):
    def compose(self) -> ComposeResult:
        yield OutputLog(id="output")


async def _render(write: Callable[[OutputLog], None]) -> str:
    """Run `write` against a mounted OutputLog and return what it printed."""
    app = _Host()
    async with app.run_test() as pilot:
        log = app.query_one("#output", OutputLog)
        write(log)
        await pilot.pause()
        return "\n".join(strip.text for strip in log.lines)


class TestSupervisorRendering:
    @pytest.mark.asyncio
    async def test_done_writes_the_content_it_is_given(self):
        out = await _render(lambda log: log.write_supervisor_done("hello world", "$0.0001"))
        assert "supervis: hello world" in out
        assert "$0.0001" in out

    @pytest.mark.asyncio
    async def test_done_without_content_marks_a_tool_only_turn(self):
        out = await _render(lambda log: log.write_supervisor_done("", "$0.0001"))
        assert "tool calls only" in out

    @pytest.mark.asyncio
    async def test_done_without_cost_omits_the_bracket(self):
        out = await _render(lambda log: log.write_supervisor_done("hello"))
        assert "[" not in out

    def test_holds_no_streaming_state(self):
        log = OutputLog()
        assert not hasattr(log, "_ds_buffer")
        assert not hasattr(log, "_reasoning_buffer")


class TestClaudeRendering:
    @pytest.mark.asyncio
    async def test_start_marks_a_new_conversation(self):
        out = await _render(lambda log: log.write_claude_start("add the endpoint", resumed=False))
        assert "Claude Code (new session) add the endpoint" in out

    @pytest.mark.asyncio
    async def test_start_of_a_continued_conversation_is_unmarked(self):
        out = await _render(lambda log: log.write_claude_start("now the tests", resumed=True))
        assert "new session" not in out

    @pytest.mark.asyncio
    async def test_done_shows_status_counts_duration_and_summary(self):
        out = await _render(
            lambda log: log.write_claude_done(12, status="done", summary="endpoint added", tool_errors=2, duration=83.4)
        )
        assert "│ endpoint added\n└─ done (12 tool calls, 2 failed, 83s)" in out

    @pytest.mark.asyncio
    async def test_a_long_report_is_shown_as_its_first_lines(self):
        """The supervisor reads the whole report; the screen only needs the gist."""
        report = "\n\n".join(f"paragraph {i}" for i in range(1, 31))
        out = await _render(lambda log: log.write_claude_done(1, summary=report))
        assert "│ paragraph 1\n│ paragraph 2" in out
        assert "paragraph 11" not in out
        assert "│ … (20 more lines in the report)" in out
        assert out.rstrip().endswith("└─ done (1 tool calls)")

    @pytest.mark.asyncio
    async def test_done_without_tools_is_bare(self):
        out = await _render(lambda log: log.write_claude_done(0))
        assert "tool calls" not in out
        assert "└─ done" in out

    @pytest.mark.asyncio
    async def test_a_failed_run_says_so(self):
        out = await _render(lambda log: log.write_claude_done(3, status="timeout"))
        assert "└─ timeout (3 tool calls)" in out

    @pytest.mark.asyncio
    async def test_quiet_notice_names_what_is_running(self):
        out = await _render(lambda log: log.write_claude_quiet(185, "Bash: npm test"))
        assert "still working (3m05s quiet, running Bash: npm test)" in out


class TestGoalState:
    @pytest.mark.asyncio
    async def test_verify_result_lists_every_check(self):
        checks = [
            {"command": "ruff check .", "exit_code": 0, "note": ""},
            {"command": "pytest -q", "exit_code": 1, "note": ""},
            {"command": "mypy .", "exit_code": None, "note": "not run"},
        ]
        out = await _render(lambda log: log.write_verify_result(False, "1/3 checks passed", checks))
        assert "verify: 1/3 checks passed" in out
        assert "✓ ruff check ." in out
        assert "✗ pytest -q (exit code 1)" in out
        assert "– mypy . (not run)" in out

    @pytest.mark.asyncio
    async def test_verify_timeout_is_named(self):
        checks = [{"command": "npm test", "exit_code": None, "note": "timed out after 900s"}]
        out = await _render(lambda log: log.write_verify_result(False, "0/1 checks passed", checks))
        assert "✗ npm test (timed out after 900s)" in out

    @pytest.mark.asyncio
    async def test_verify_start(self):
        out = await _render(lambda log: log.write_verify_start(["a", "b"]))
        assert "verify: running 2 command(s)" in out

    @pytest.mark.asyncio
    async def test_outcome_done_with_summary_and_verify(self):
        out = await _render(lambda log: log.write_outcome("done", "Added the endpoint.", "2/2 checks passed"))
        assert "✓ done  (verify 2/2 checks passed)" in out
        assert "Added the endpoint." in out

    @pytest.mark.asyncio
    async def test_outcome_labels(self):
        out = await _render(
            lambda log: [log.write_outcome(status) for status in ("blocked", "verify_failed", "something-new")]
        )
        assert "blocked: supervis needs you" in out
        assert "verify commands still failing" in out
        assert "something-new" in out


class TestOtherLines:
    @pytest.mark.asyncio
    async def test_retry_reason_is_rendered_verbatim(self):
        out = await _render(lambda log: log.write_supervisor_retry("Connection error", 4))
        assert "Connection error" in out
        assert "4s" in out

    @pytest.mark.asyncio
    async def test_help_lists_every_command(self):
        entries = [("reset", "Reset session"), ("status", "Show status")]
        out = await _render(lambda log: log.write_help(entries))
        assert "/reset" in out
        assert "/status" in out
        assert "Ctrl+Z" in out
