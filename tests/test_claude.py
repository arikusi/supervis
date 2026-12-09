"""Tests for supervis.claude — the Claude Code worker.

The stream shapes used here (init, assistant, user tool_result, result with
structured_output, permission_denials, model_usage_since_last_result) are the
ones a real `claude -p --output-format stream-json` run emits.
"""

import asyncio
import json
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from supervis.claude import (
    PERMISSION_PROMPTS_MIN,
    REPORT_SCHEMA,
    WorkerResult,
    _run_cost,
    _tool_hint,
    build_command,
    claude_available,
    claude_version,
    clip_middle,
    interrupt,
    parse_version,
    report_preview,
    reset_session,
    run_claude,
)
from supervis.events import Event, EventType, subscribe, unsubscribe
from supervis.session import Session

# ─── Stream fixtures ─────────────────────────────────────────────────────────


def _line(data: dict) -> bytes:
    return (json.dumps(data) + "\n").encode()


def _init(session_id="sess-1") -> bytes:
    return _line({"type": "system", "subtype": "init", "session_id": session_id})


def _text(text: str) -> bytes:
    return _line({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})


def _tool_use(tool_id="t1", name="Bash", **inp) -> bytes:
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": inp}
    return _line({"type": "assistant", "message": {"content": [block]}})


def _tool_result(tool_id="t1", is_error=False) -> bytes:
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": "out", "is_error": is_error}
    return _line({"type": "user", "message": {"role": "user", "content": [block]}})


def _result(**fields) -> bytes:
    data = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": "sess-1",
        "num_turns": 3,
        "total_cost_usd": 0.05,
        "permission_denials": [],
        "result": "",
    }
    data.update(fields)
    return _line(data)


async def _aiter(items):
    for item in items:
        yield item


def _session(**kwargs) -> Session:
    defaults = dict(claude_timeout=300, claude_idle_timeout=300, worker_report=False)
    defaults.update(kwargs)
    return Session(client=MagicMock(), **defaults)


def _proc(lines, returncode=0, stderr_lines=None, stall=False, raise_once=False, delay=0.0):
    """Mock subprocess whose stdout.readline() yields the given lines, then EOF.

    stall=True makes readline() hang after the lines run out, which is what a
    wedged Claude Code process looks like. raise_once=True makes the first read
    raise ValueError, as readline() does for a line longer than the stream
    limit. delay sleeps before every read.
    """
    proc = AsyncMock()
    pending = list(lines)
    raised = []

    async def _readline():
        if delay:
            await asyncio.sleep(delay)
        if raise_once and not raised:
            raised.append(True)
            raise ValueError("Separator is not found, and chunk exceed the limit")
        if pending:
            return pending.pop(0)
        if stall:
            await asyncio.sleep(3600)
        return b""

    proc.stdout.readline = _readline
    proc.stdin = MagicMock()
    proc.stdin.drain = AsyncMock()

    if stderr_lines is None:
        proc.stderr = None
    else:
        proc.stderr.__aiter__ = lambda self: _aiter(stderr_lines)
    proc.returncode = returncode
    proc.wait = AsyncMock(return_value=returncode)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    return proc


def _spawn(*procs):
    return patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=list(procs)))


@pytest.fixture
def events():
    seen: list[Event] = []
    subscribe(seen.append)
    yield seen
    unsubscribe(seen.append)


# ─── Plain runs ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_text_output_comes_back_whole():
    proc = _proc(
        [_init(), _text("Hello, this is a short response."), _result(result="Hello, this is a short response.")]
    )

    with _spawn(proc):
        result = await run_claude("test prompt", session=_session())

    assert result.text == "Hello, this is a short response."
    assert result.status == "done"
    assert result.ok


@pytest.mark.asyncio
async def test_the_final_result_text_is_not_duplicated():
    """The result event repeats the last assistant text; it must appear once."""
    proc = _proc([_init(), _text("all done"), _result(result="all done")])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.text == "all done"


@pytest.mark.asyncio
async def test_the_prompt_goes_in_over_stdin_not_argv():
    """A prompt on the command line could be read as a flag, or exceed the argument limit."""
    proc = _proc([_init(), _result()])
    prompt = "--dangerously-skip-permissions is not a flag here"

    with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)) as spawn:
        await run_claude(prompt, session=_session())

    argv = spawn.call_args.args
    assert prompt not in argv
    proc.stdin.write.assert_called_once_with(prompt.encode("utf-8"))
    proc.stdin.close.assert_called_once()


@pytest.mark.asyncio
async def test_over_long_line_is_skipped():
    """A line past the stream limit raises ValueError; the run continues."""
    proc = _proc([_text("after the big line")], raise_once=True)

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.text == "after the big line"


@pytest.mark.asyncio
async def test_non_json_lines_are_ignored():
    proc = _proc([b"not json at all\n", b"\n", b"[1, 2]\n", _text("real output")])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.text == "real output"


# ─── Timeouts ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stalled_subprocess_is_killed():
    """A worker that stops producing output is killed, not waited on forever."""
    proc = _proc([], stall=True)
    session = _session(claude_idle_timeout=0.05)

    with _spawn(proc):
        result = await asyncio.wait_for(run_claude("p", session=session), timeout=5)

    assert result.status == "timeout"
    assert "timed out" in result.detail
    assert result.structured
    proc.kill.assert_called_once()
    assert session.claude_proc is None


@pytest.mark.asyncio
async def test_stall_keeps_partial_output():
    """Output collected before the stall is handed back, not thrown away."""
    proc = _proc([_init(), _text("got this far")], stall=True)

    with _spawn(proc):
        result = await asyncio.wait_for(run_claude("p", session=_session(claude_idle_timeout=0.05)), timeout=5)

    assert "got this far" in result.text
    assert "got this far" in result.for_supervisor()
    assert "timed out" in result.for_supervisor()


@pytest.mark.asyncio
async def test_slow_but_productive_run_is_not_killed():
    """Steady output keeps the run alive even past the idle timeout in total."""
    lines = [_text(f"step {i}") for i in range(4)]
    proc = _proc(lines, delay=0.05)

    with _spawn(proc):
        result = await run_claude("p", session=_session(claude_idle_timeout=0.15))

    assert "step 3" in result.text
    proc.kill.assert_not_called()


@pytest.mark.asyncio
async def test_silence_while_a_tool_runs_gets_the_long_budget():
    """A test suite is minutes of healthy silence; only an idle model is on the short leash."""
    lines = [_init(), _tool_use("t1", "Bash", command="npm test"), _tool_result("t1"), _text("tests passed"), _result()]
    proc = _proc(lines, delay=0.12)
    session = _session(claude_idle_timeout=0.3, claude_timeout=5)

    with _spawn(proc):
        result = await run_claude("p", session=session)

    assert result.status == "done"
    proc.kill.assert_not_called()


@pytest.mark.asyncio
async def test_a_hung_tool_is_caught_by_the_long_budget_and_named():
    proc = _proc([_init(), _tool_use("t1", "Bash", command="npm test")], stall=True)
    session = _session(claude_idle_timeout=5, claude_timeout=0.05)

    with _spawn(proc):
        result = await asyncio.wait_for(run_claude("p", session=session), timeout=5)

    assert result.status == "timeout"
    assert "Bash: npm test" in result.detail


@pytest.mark.asyncio
async def test_idle_timeout_zero_falls_back_to_the_tool_timeout():
    proc = _proc([], stall=True)

    with _spawn(proc):
        result = await asyncio.wait_for(
            run_claude("p", session=_session(claude_idle_timeout=0, claude_timeout=0.05)), timeout=5
        )

    assert result.status == "timeout"


@pytest.mark.asyncio
async def test_long_silence_emits_a_still_working_notice(events):
    proc = _proc([_init(), _tool_use("t1", "Bash", command="make")], stall=True)
    session = _session(claude_timeout=0.3)

    with patch("supervis.claude._QUIET_SLICE", 0.05), patch("supervis.claude._QUIET_NOTICE_EVERY", 0.1), _spawn(proc):
        await asyncio.wait_for(run_claude("p", session=session), timeout=5)

    quiet = [e for e in events if e.type == EventType.CLAUDE_QUIET]
    assert quiet
    assert quiet[0].data["waiting_on"] == "Bash: make"


# ─── Verdicts ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_structured_report_becomes_the_verdict():
    report = {
        "status": "failed",
        "summary": "Could not get the migration to apply.",
        "verification": "ran pytest: 3 failed",
        "open_issues": ["users table still has the old column"],
    }
    proc = _proc([_init(), _text("I tried."), _result(structured_output=report, result=json.dumps(report))])

    with _spawn(proc):
        result = await run_claude("p", session=_session(worker_report=True))

    assert result.status == "failed"
    assert not result.ok
    assert result.structured
    assert result.summary == "Could not get the migration to apply."
    assert result.verification == "ran pytest: 3 failed"
    assert result.open_issues == ["users table still has the old column"]
    # The JSON blob in `result` is the report, not prose; it must not be echoed as text.
    assert result.text == "I tried."


@pytest.mark.asyncio
async def test_a_run_without_a_report_is_done_but_unstructured():
    proc = _proc([_init(), _text("did things"), _result(result="did things")])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.status == "done"
    assert not result.structured


@pytest.mark.asyncio
async def test_an_error_result_is_an_error_whatever_the_text_says():
    proc = _proc(
        [_init(), _text("working on it"), _result(subtype="error_max_turns", is_error=True, errors=["hit max turns"])]
    )

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.status == "error"
    assert "hit max turns" in result.detail
    assert result.structured


@pytest.mark.asyncio
async def test_an_api_error_reported_as_success_subtype_is_still_an_error():
    proc = _proc([_init(), _result(is_error=True, result="Overloaded", api_error_status=529)])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.status == "error"
    assert "Overloaded" in result.detail
    assert "529" in result.detail


@pytest.mark.asyncio
async def test_failure_surfaces_stderr():
    """Non-zero exit with no stdout surfaces the exit code and stderr tail."""
    proc = _proc([], returncode=1, stderr_lines=[b"boom: something broke\n"])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.status == "error"
    assert "exited with code 1" in result.detail
    assert "boom: something broke" in result.detail


@pytest.mark.asyncio
async def test_a_silent_clean_exit_is_not_a_success():
    proc = _proc([])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.status == "error"
    assert "no output" in result.detail


@pytest.mark.asyncio
async def test_permission_denials_are_reported():
    denials = [{"tool_name": "Write", "tool_use_id": "t9", "tool_input": {"file_path": "/etc/hosts", "content": "x"}}]
    proc = _proc([_init(), _text("I was not allowed to write."), _result(permission_denials=denials)])

    with _spawn(proc):
        result = await run_claude("p", session=_session())

    assert result.permission_denials == ["Write: /etc/hosts"]
    rendered = result.for_supervisor()
    assert "did NOT happen" in rendered
    assert "Write: /etc/hosts" in rendered


@pytest.mark.asyncio
async def test_tool_calls_and_tool_failures_are_counted(events):
    report = {"status": "done", "summary": "ok"}
    lines = [
        _init(),
        _tool_use("t1", "Read", file_path="a.py"),
        _tool_result("t1"),
        _tool_use("t2", "Bash", command="pytest -q"),
        _tool_result("t2", is_error=True),
        _tool_use("t3", "StructuredOutput", status="done", summary="ok"),
        _tool_result("t3"),
        _result(structured_output=report),
    ]

    with _spawn(_proc(lines)):
        result = await run_claude("p", session=_session(worker_report=True))

    # The report tool is plumbing: not a tool call the user should see or count.
    assert result.tool_calls == 2
    assert result.tool_errors == 1
    assert result.tools == ["Read: a.py", "Bash: pytest -q"]
    labels = [e.data["label"] for e in events if e.type == EventType.CLAUDE_TOOL]
    assert labels == ["Read: a.py", "Bash: pytest -q"]
    done = next(e for e in events if e.type == EventType.CLAUDE_DONE)
    assert done.data["tool_count"] == 2
    assert done.data["status"] == "done"


@pytest.mark.asyncio
async def test_interrupt_marks_the_run_interrupted():
    session = _session()
    proc = _proc([_init(), _text("halfway")], returncode=-15)
    session.interrupt_event.set()

    with _spawn(proc):
        result = await run_claude("p", session=session)

    assert result.status == "interrupted"
    assert "halfway" in result.text


# ─── Sessions ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_run_names_its_session_and_later_runs_resume_it():
    session = _session()

    with patch(
        "asyncio.create_subprocess_exec", new=AsyncMock(return_value=_proc([_init("abc"), _result(session_id="abc")]))
    ) as spawn:
        await run_claude("first", session=session)
    first = spawn.call_args.args
    assert "--session-id" in first
    assert "--resume" not in first
    assert "--continue" not in first
    assert session.claude_session_id == "abc"

    with patch(
        "asyncio.create_subprocess_exec", new=AsyncMock(return_value=_proc([_init("abc"), _result(session_id="abc")]))
    ) as spawn:
        result = await run_claude("second", session=session)
    second = spawn.call_args.args
    assert second[second.index("--resume") + 1] == "abc"
    assert "--session-id" not in second
    assert result.resumed


@pytest.mark.asyncio
async def test_continue_session_false_starts_fresh():
    session = _session()
    session.claude_session_id = "old"
    session.claude_cost_seen = 1.5

    with patch(
        "asyncio.create_subprocess_exec", new=AsyncMock(return_value=_proc([_init("new"), _result(session_id="new")]))
    ) as spawn:
        result = await run_claude("p", continue_session=False, session=session)

    assert "--resume" not in spawn.call_args.args
    assert not result.resumed
    assert session.claude_session_id == "new"


@pytest.mark.asyncio
async def test_a_run_that_died_on_startup_leaves_no_session_to_resume():
    session = _session()

    with _spawn(_proc([], returncode=1, stderr_lines=[b"bad flag\n"])):
        await run_claude("p", session=session)

    assert session.claude_session_id is None


@pytest.mark.asyncio
async def test_a_vanished_worker_session_falls_back_to_a_fresh_one():
    session = _session()
    session.claude_session_id = "gone"
    missing = _proc(
        [
            _result(
                subtype="error_during_execution",
                is_error=True,
                session_id="gone",
                errors=["No conversation found with session ID: gone"],
            )
        ],
        returncode=1,
    )
    fresh = _proc([_init("fresh"), _text("picked it up"), _result(session_id="fresh")])

    with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[missing, fresh])) as spawn:
        result = await run_claude("carry on", session=session)

    assert spawn.call_count == 2
    assert "--session-id" in spawn.call_args_list[1].args
    assert result.status == "done"
    assert "fresh one" in result.note
    assert "fresh one" in result.for_supervisor()
    assert session.claude_session_id == "fresh"


def test_reset_session_forgets_the_worker_conversation():
    session = _session()
    session.claude_session_id = "abc"
    session.claude_cost_seen = 2.0

    reset_session(session)

    assert session.claude_session_id is None
    assert session.claude_cost_seen == 0.0


def test_interrupt_sets_the_flag_and_terminates_the_worker():
    session = _session()
    proc = MagicMock()
    proc.returncode = None
    session.claude_proc = proc

    interrupt(session)

    assert session.interrupt_event.is_set()
    proc.terminate.assert_called_once()


def test_interrupt_without_a_running_worker_only_sets_the_flag():
    session = _session()
    interrupt(session)
    assert session.interrupt_event.is_set()


# ─── Cost ────────────────────────────────────────────────────────────────────


def test_run_cost_prefers_the_per_run_slice():
    """total_cost_usd is cumulative across resumes; summing it would count early steps repeatedly."""
    result = {
        "total_cost_usd": 0.048,
        "model_usage_since_last_result": {"claude-haiku": {"costUSD": 0.002}},
    }
    assert _run_cost(result, seen=0.046) == (pytest.approx(0.002), pytest.approx(0.048))


def test_run_cost_falls_back_to_the_delta():
    assert _run_cost({"total_cost_usd": 0.046}, seen=0.0306) == (pytest.approx(0.0154), pytest.approx(0.046))


def test_run_cost_never_goes_negative():
    run, seen = _run_cost({"total_cost_usd": 0.01}, seen=0.05)
    assert run == 0.0
    assert seen == 0.05


@pytest.mark.asyncio
async def test_resumed_runs_do_not_double_count_cost():
    session = _session()

    with _spawn(_proc([_init(), _result(total_cost_usd=0.03)])):
        first = await run_claude("one", session=session)
    with _spawn(_proc([_init(), _result(total_cost_usd=0.05)])):
        second = await run_claude("two", session=session)

    assert first.cost_usd == pytest.approx(0.03)
    assert second.cost_usd == pytest.approx(0.02)


# ─── Command line ────────────────────────────────────────────────────────────


def test_build_command_new_session():
    cmd = build_command(_session(permission_mode="acceptEdits"), session_id="abc", resume=False)

    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert cmd[cmd.index("--session-id") + 1] == "abc"
    assert "--append-system-prompt" in cmd
    assert "--json-schema" not in cmd
    assert "--model" not in cmd
    assert "--effort" not in cmd


def test_build_command_asks_for_the_report_when_enabled():
    cmd = build_command(_session(worker_report=True), session_id="abc", resume=False)
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == REPORT_SCHEMA


def test_build_command_model_and_effort():
    session = _session(worker_model="opus", worker_effort="medium")

    cmd = build_command(session, session_id="abc", resume=True)
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert cmd[cmd.index("--effort") + 1] == "medium"

    # A per-step effort from the supervisor wins over the configured default.
    cmd = build_command(session, session_id="abc", resume=True, effort="max")
    assert cmd[cmd.index("--effort") + 1] == "max"


def test_permission_prompts_flag_only_on_a_cli_that_knows_it():
    """Older Claude Code rejects the flag outright, so it is sent only when supported."""
    old = build_command(_session(claude_version=(2, 1, 200)), session_id="a", resume=False)
    unknown = build_command(_session(claude_version=None), session_id="a", resume=False)
    new = build_command(_session(claude_version=PERMISSION_PROMPTS_MIN), session_id="a", resume=False)

    assert "--permission-prompts" not in old
    assert "--permission-prompts" not in unknown
    assert new[new.index("--permission-prompts") + 1] == "none"


# ─── Rendering ───────────────────────────────────────────────────────────────


def test_clip_middle_keeps_both_ends():
    text = "HEAD" + "x" * 30000 + "TAIL"
    clipped = clip_middle(text, 16000)

    assert len(clipped) < len(text)
    assert clipped.startswith("HEAD")
    # The conclusion is at the end; the old behaviour kept only the head and lost it.
    assert clipped.endswith("TAIL")
    assert "supervis note" in clipped
    assert "Do not ask Claude to continue" in clipped


def test_clip_middle_leaves_short_text_alone():
    assert clip_middle("short", 16000) == "short"
    assert clip_middle("anything", 0) == "anything"


def test_for_supervisor_leads_with_the_verdict():
    result = WorkerResult(
        status="blocked",
        text="long narrative " * 2000,
        summary="Need the staging database URL.",
        verification="not verified",
        open_issues=["migration not applied"],
        tool_calls=7,
        tool_errors=2,
        num_turns=5,
        duration_s=83.4,
    )
    rendered = result.for_supervisor(limit=2000)

    first_line = rendered.splitlines()[0]
    assert "status: blocked" in first_line
    assert "7 tool calls (2 failed)" in first_line
    assert "5 turns" in first_line
    assert "Summary: Need the staging database URL." in rendered
    assert "migration not applied" in rendered
    assert "supervis note" in rendered  # the narrative was clipped, the verdict was not


def test_for_supervisor_with_nothing_to_say():
    assert "(no output)" in WorkerResult().for_supervisor()


# ─── Environment ─────────────────────────────────────────────────────────────


def test_claude_available_reflects_path():
    with patch("supervis.claude.shutil.which", return_value="/usr/bin/claude"):
        assert claude_available() is True
    with patch("supervis.claude.shutil.which", return_value=None):
        assert claude_available() is False


def test_parse_version():
    assert parse_version("2.1.337 (Claude Code)") == (2, 1, 337)
    assert parse_version("no version here") is None


def test_claude_version_reads_the_cli():
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="2.1.337 (Claude Code)\n", stderr="")
    with patch("supervis.claude.subprocess.run", return_value=completed):
        assert claude_version() == (2, 1, 337)


def test_claude_version_survives_a_missing_binary():
    with patch("supervis.claude.subprocess.run", side_effect=FileNotFoundError):
        assert claude_version() is None


class TestReportPreview:
    def test_a_short_summary_is_shown_whole(self):
        assert report_preview("Added the endpoint.\nTests pass.") == ["Added the endpoint.", "Tests pass."]

    def test_blank_lines_are_dropped_and_the_rest_is_counted(self):
        summary = "\n\n".join(f"line {i}" for i in range(1, 16))
        lines = report_preview(summary, max_lines=3)
        assert lines == ["line 1", "line 2", "line 3", "… (12 more lines in the report)"]

    def test_a_very_long_line_is_cut(self):
        (line,) = report_preview("x" * 1000, width=50)
        assert len(line) == 50
        assert line.endswith("…")

    def test_nothing_to_show(self):
        assert report_preview("") == []
        assert report_preview("  \n ") == []

    def test_a_summary_the_worker_already_gave_in_its_own_words_is_not_repeated(self):
        summary = "Added the endpoint and a test."
        assert report_preview(summary, already_shown=len(summary) + 200) == []
        assert report_preview(summary, already_shown=5) == [summary], "a passing remark is not the account"


class TestToolLabels:
    def test_a_file_inside_the_project_is_shown_relative_to_it(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert _tool_hint({"file_path": str(tmp_path / "src" / "app.py")}) == "src/app.py"

    def test_a_file_outside_the_project_keeps_its_full_path(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert _tool_hint({"file_path": "/etc/hosts"}) == "/etc/hosts"

    def test_relative_paths_and_other_hints_are_left_alone(self):
        assert _tool_hint({"path": "src/app.py"}) == "src/app.py"
        assert _tool_hint({"pattern": "/abs/**/*.py"}) == "/abs/**/*.py"
        assert _tool_hint({"command": "pytest   -q\n  tests/"}) == "pytest -q tests/"
