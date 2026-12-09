"""Tests for supervis.headless — one task, no TUI, a meaningful exit code."""

import asyncio
import io
import json
import os
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from supervis import events
from supervis.agent import RunOutcome
from supervis.claude import WorkerResult
from supervis.events import Event, EventType
from supervis.headless import _JsonLinesPrinter, _TextPrinter, result_payload, run_headless
from supervis.session import Session
from supervis.verify import CheckResult, VerifyResult
from tests.test_agent import FakeChunk, FakeStream

SYSTEM = "you are supervis"


def _says(text: str) -> FakeStream:
    usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=100, prompt_tokens_details=None)
    return FakeStream([FakeChunk(content=text), FakeChunk(usage=usage)])


def _calls(name: str, text: str = "", **args) -> FakeStream:
    call = SimpleNamespace(index=0, id=f"tc-{name}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
    chunks = [FakeChunk(content=text)] if text else []
    return FakeStream([*chunks, FakeChunk(tool_calls=[call])])


def _session(*streams, **kw) -> Session:
    """A session whose supervisor model plays the given turns."""
    session = Session(client=MagicMock(), **kw)
    session.client.chat.completions.create = AsyncMock(side_effect=list(streams))
    return session


async def _run(session, prompt="do the thing", output_format="text"):
    out, err = io.StringIO(), io.StringIO()
    code = await run_headless(session, SYSTEM, prompt, output_format, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


class TestTextMode:
    @pytest.mark.asyncio
    async def test_the_answer_goes_to_stdout_once(self):
        code, out, err = await _run(_session(_says("Paris.")))

        assert code == 0
        assert out == "Paris.\n"
        # On a terminal both streams are visible; the answer must not be printed twice.
        assert "Paris." not in err
        assert "[done" in err

    @pytest.mark.asyncio
    async def test_progress_goes_to_stderr_and_the_summary_to_stdout(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        session = _session(
            _calls("get_git_status", text="Let me look at the repo first."),
            _calls("finish", status="done", summary="Nothing needed changing."),
        )
        code, out, err = await _run(session)

        assert code == 0
        assert out == "Nothing needed changing.\n"
        assert "supervis: Let me look at the repo first." in err
        assert "[git status]" in err
        assert f"session {session.session_id}" in err

    @pytest.mark.asyncio
    async def test_blocked_exits_two_and_says_what_is_needed(self):
        session = _session(_calls("finish", status="blocked", summary="I need the staging URL."))
        code, out, err = await _run(session)

        assert code == 2
        assert out == "I need the staging URL.\n"
        assert "[blocked" in err

    @pytest.mark.asyncio
    async def test_an_api_failure_exits_one_and_keeps_stdout_clean(self):
        session = Session(client=MagicMock())
        session.client.chat.completions.create = AsyncMock(side_effect=RuntimeError("401 bad key"))

        code, out, err = await _run(session)

        assert code == 1
        assert out == "", "an error is not an answer; a script reading stdout must not mistake it for one"
        assert "401 bad key" in err
        assert "[error" in err

    @pytest.mark.asyncio
    async def test_a_spent_budget_exits_three(self):
        session = Session(client=MagicMock(), max_cost=0.0001)
        session.cost.record(1_000_000, 1_000_000)

        code, out, err = await _run(session)

        assert code == 3
        assert out == ""
        assert "[budget" in err

    @pytest.mark.asyncio
    async def test_the_worker_and_verify_show_up_in_the_progress(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        session = _session(
            _calls("run_claude", prompt="add the endpoint"),
            _calls("finish", status="done", summary="Added and verified."),
            verify_commands=["true"],
            project_dir=str(tmp_path),
        )

        async def worker(prompt, continue_session=True, *, session, effort=""):
            events.emit(EventType.CLAUDE_START, prompt=prompt, resumed=False)
            events.emit(EventType.CLAUDE_TEXT, text="editing app.py")
            events.emit(EventType.CLAUDE_TOOL, label="Edit: app.py")
            events.emit(EventType.CLAUDE_DONE, tool_count=1, status="done", summary="endpoint added")
            return WorkerResult(status="done", text="done", structured=True, cost_usd=0.25)

        monkeypatch.setattr("supervis.tools.run_claude", worker)
        code, out, err = await _run(session)

        assert code == 0
        assert "┌─ Claude Code  add the endpoint" in err
        assert "│ editing app.py" in err
        assert "│ ↳ Edit: app.py" in err
        assert "│ endpoint added\n└─ done (1 tool calls)" in err
        assert "verify: running 1 command(s)" in err
        assert "verify: 1/1 checks passed" in err
        assert "verify 1/1 checks passed" in err.splitlines()[-1]
        assert "claude ≈$0.25" in err.splitlines()[-1]


class TestJsonMode:
    @pytest.mark.asyncio
    async def test_stdout_is_exactly_one_json_object(self):
        session = _session(_calls("finish", status="done", summary="Shipped."))
        code, out, err = await _run(session, output_format="json")

        payload = json.loads(out)
        assert out.count("\n") == 1
        assert err == ""
        assert code == 0
        assert payload["type"] == "result"
        assert payload["status"] == "done"
        assert payload["ok"] is True
        assert payload["exit_code"] == 0
        assert payload["summary"] == "Shipped."
        assert payload["turns"] == 1
        assert payload["session_id"] == session.session_id
        assert payload["verify"] is None

    @pytest.mark.asyncio
    async def test_a_failure_is_still_valid_json(self):
        session = Session(client=MagicMock())
        session.client.chat.completions.create = AsyncMock(side_effect=RuntimeError("boom"))

        code, out, _ = await _run(session, output_format="json")

        payload = json.loads(out)
        assert code == 1
        assert payload["status"] == "error"
        assert payload["ok"] is False
        assert "boom" in payload["summary"]


class TestStreamJsonMode:
    @pytest.mark.asyncio
    async def test_every_line_is_json_and_the_last_is_the_result(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        session = _session(
            _calls("get_git_status", text="Checking."),
            _calls("finish", status="done", summary="All good."),
        )
        code, out, err = await _run(session, output_format="stream-json")

        records = [json.loads(line) for line in out.splitlines()]
        kinds = [r["type"] for r in records]
        assert code == 0
        assert err == ""
        assert kinds[-1] == "result"
        assert kinds[-2] == "run_outcome"
        assert "tool_exec" in kinds
        # Token-by-token events would bury the stream; the finished turn carries the text.
        assert "supervisor_token" not in kinds
        done = next(r for r in records if r["type"] == "supervisor_done")
        assert done["text"] == "Checking."
        assert records[-1]["summary"] == "All good."


class TestSessionHandling:
    @pytest.mark.asyncio
    async def test_a_new_session_gets_the_system_prompt_and_the_task(self):
        session = _session(_says("ok"))
        await _run(session, prompt="add a /health endpoint")

        assert session.messages[0] == {"role": "system", "content": SYSTEM}
        assert session.messages[1] == {"role": "user", "content": "add a /health endpoint"}
        assert session.user_requests == ["add a /health endpoint"]

    @pytest.mark.asyncio
    async def test_a_resumed_session_keeps_its_history(self):
        session = _session(_says("carrying on"))
        session.messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "earlier answer"},
        ]
        await _run(session, prompt="now the tests")

        assert [m["content"] for m in session.messages] == [
            SYSTEM,
            "earlier",
            "earlier answer",
            "now the tests",
            "carrying on",
        ]

    @pytest.mark.asyncio
    async def test_a_stale_interrupt_flag_does_not_end_the_run_before_it_starts(self):
        session = _session(_says("ok"))
        session.interrupt_event.set()
        code, _, _ = await _run(session)
        assert code == 0

    @pytest.mark.asyncio
    async def test_printers_are_unsubscribed_afterwards(self):
        before = list(events._subscribers)
        await _run(_session(_says("ok")))
        await _run(_session(_says("ok")), output_format="stream-json")
        assert events._subscribers == before

    @pytest.mark.asyncio
    async def test_the_session_is_saved_when_persistence_is_on(self):
        from supervis import store

        session = _session(_says("ok"), persist=True)
        await _run(session)
        assert store.load(session.session_id)["messages"][-1]["content"] == "ok"

    @pytest.mark.asyncio
    async def test_a_crash_outside_the_loop_is_an_error_not_a_traceback(self, monkeypatch):
        monkeypatch.setattr("supervis.headless.run_agent_loop", AsyncMock(side_effect=RuntimeError("unexpected")))
        code, out, err = await _run(_session())
        assert code == 1
        assert "RuntimeError: unexpected" in err


class TestInterrupt:
    @pytest.mark.asyncio
    async def test_ctrl_c_stops_the_run_cleanly_and_still_reports(self):
        class SlowStream:
            closed = False

            def __aiter__(self):
                return self._chunks()

            async def _chunks(self):
                for _ in range(200):
                    await asyncio.sleep(0.02)
                    yield FakeChunk(content="thinking ")

            async def close(self):
                self.closed = True

        stream = SlowStream()
        session = _session(stream)

        async def press_ctrl_c():
            await asyncio.sleep(0.15)
            os.kill(os.getpid(), signal.SIGINT)

        presser = asyncio.ensure_future(press_ctrl_c())
        code, out, err = await asyncio.wait_for(_run(session, output_format="json"), timeout=10)
        await presser

        assert code == 130
        assert json.loads(out)["status"] == "interrupted"
        assert stream.closed


class TestResultPayload:
    def test_costs_and_plan(self):
        session = Session(client=MagicMock())
        session.cost.record(10_000, 1_000, cached_tokens=4_000)
        session.worker.record(WorkerResult(cost_usd=0.4321))
        session.worker.record(WorkerResult(cost_usd=0.1))
        session.claude_session_id = "claude-abc"
        session.set_plan([{"title": "a", "status": "done"}])
        verify = VerifyResult([CheckResult("make test", exit_code=0, seconds=3.0)])

        payload = result_payload(session, RunOutcome("done", "ok", turns=5, verify=verify, explicit=True))

        assert payload["claude_session_id"] == "claude-abc"
        assert payload["plan"] == [{"title": "a", "status": "done"}]
        assert payload["verify"] == {
            "ok": True,
            "checks": [{"command": "make test", "exit_code": 0, "seconds": 3.0, "note": ""}],
        }
        cost = payload["cost"]
        assert cost["input_tokens"] == 10_000
        assert cost["cached_input_tokens"] == 4_000
        assert cost["output_tokens"] == 1_000
        assert cost["supervisor_usd"] == pytest.approx(6_000 / 1e6 * 0.15 + 4_000 / 1e6 * 0.003 + 1_000 / 1e6 * 0.60)
        assert cost["worker_usd_estimate"] == 0.5321
        assert cost["worker_runs"] == 2
        json.dumps(payload)  # must be serializable as it stands

    def test_an_unpriced_model_reports_no_dollar_figure_rather_than_zero(self):
        session = Session(client=MagicMock())
        session.cost.record(10_000, 1_000, model="some/other-model")
        payload = result_payload(session, RunOutcome("done"))
        assert payload["cost"]["supervisor_usd"] is None
        assert payload["cost"]["input_tokens"] == 10_000


class TestTextPrinter:
    def _print(self, *emitted: tuple) -> str:
        out = io.StringIO()
        printer = _TextPrinter(out)
        for kind, data in emitted:
            printer(Event(kind, data))
        return out.getvalue()

    def test_commentary_is_printed_when_the_run_moves_on(self):
        text = self._print(
            (EventType.SUPERVISOR_START, {}),
            (EventType.SUPERVISOR_TOKEN, {"text": "First "}),
            (EventType.SUPERVISOR_TOKEN, {"text": "I look."}),
            (EventType.SUPERVISOR_DONE, {}),
            (EventType.TOOL_EXEC, {"label": "git status"}),
        )
        assert text == "supervis: First I look.\n  [git status]\n"

    def test_the_final_answer_is_held_back_for_stdout(self):
        text = self._print(
            (EventType.SUPERVISOR_TOKEN, {"text": "The answer."}),
            (EventType.SUPERVISOR_DONE, {}),
            (EventType.RUN_OUTCOME, {"status": "done", "summary": "The answer.", "explicit": False}),
        )
        assert text == ""

    def test_a_last_remark_before_finish_is_still_shown(self):
        """finish carries its own summary, so what was said just before it is commentary."""
        text = self._print(
            (EventType.SUPERVISOR_TOKEN, {"text": "Wrapping up."}),
            (EventType.SUPERVISOR_DONE, {}),
            (EventType.RUN_OUTCOME, {"status": "done", "summary": "Shipped.", "explicit": True}),
        )
        assert text == "supervis: Wrapping up.\n"

    def test_tool_only_turns_print_nothing(self):
        assert self._print((EventType.SUPERVISOR_START, {}), (EventType.SUPERVISOR_DONE, {})) == ""

    def test_plan_verify_and_notices(self):
        text = self._print(
            (
                EventType.PLAN_UPDATE,
                {
                    "plan": [
                        {"title": "explore", "status": "done"},
                        {"title": "build", "status": "in_progress"},
                        {"title": "test", "status": "pending"},
                        {"title": "docs", "status": "skipped"},
                    ]
                },
            ),
            (
                EventType.VERIFY_RESULT,
                {
                    "headline": "1/2 checks passed",
                    "checks": [
                        {"command": "ruff check .", "exit_code": 0, "note": ""},
                        {"command": "pytest -q", "exit_code": 1, "note": ""},
                    ],
                },
            ),
            (
                EventType.VERIFY_RESULT,
                {
                    "headline": "0/1 checks passed",
                    "checks": [{"command": "npm test", "exit_code": None, "note": "timed out after 900s"}],
                },
            ),
            (EventType.CLAUDE_QUIET, {"seconds": 180, "waiting_on": "Bash: npm test"}),
            (EventType.SUPERVISOR_RETRY, {"reason": "API error 503", "wait": 4}),
            (EventType.SUPERVISOR_ERROR, {"error": "it broke"}),
            (EventType.MODEL_SWITCH, {"model": "deepseek-v4-pro"}),
            (EventType.SUMMARY, {}),
            (EventType.STATUS, {"text": "a notice"}),
        )
        assert "  [x] explore\n  [>] build\n  [ ] test\n  [-] docs\n" in text
        assert "verify: 1/2 checks passed\n  FAIL  pytest -q  (exit code 1)\n" in text
        assert "  FAIL  npm test  (timed out after 900s)" in text
        assert "ruff check" not in text
        assert "│ … quiet for 180s (running Bash: npm test)" in text
        assert "[API error 503, retrying in 4s]" in text
        assert "[error] it broke" in text
        assert "[model: deepseek-v4-pro]" in text
        assert "[conversation history compacted]" in text
        assert "a notice" in text

    def test_a_long_worker_prompt_is_shown_on_one_line(self):
        text = self._print((EventType.CLAUDE_START, {"prompt": "line one\nline two " + "x" * 500}))
        assert text.count("\n") == 1
        assert "line one line two" in text
        assert len(text) < 240


class TestJsonLinesPrinter:
    def test_event_data_is_flattened_into_the_record(self):
        out = io.StringIO()
        printer = _JsonLinesPrinter(out)
        printer(Event(EventType.CLAUDE_TOOL, {"label": "Bash: ls"}))
        assert json.loads(out.getvalue()) == {"type": "claude_tool", "label": "Bash: ls"}

    def test_unserializable_values_do_not_break_the_stream(self):
        out = io.StringIO()
        _JsonLinesPrinter(out)(Event(EventType.STATUS, {"text": "x", "odd": object()}))
        assert json.loads(out.getvalue())["text"] == "x"


def test_headless_mode_does_not_load_the_tui():
    """A CI job should not pay for importing a terminal UI it will never draw."""
    import subprocess
    import sys

    code = (
        "import sys; import supervis.main, supervis.headless; "
        "print(any(m == 'textual' or m.startswith('textual.') for m in sys.modules))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"
