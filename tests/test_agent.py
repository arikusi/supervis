"""Tests for supervis.agent — retries, streaming, and the goal-driven loop."""

import asyncio
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai import APIConnectionError, APITimeoutError

from supervis.agent import (
    BudgetExceeded,
    RunOutcome,
    _api_call,
    _record_usage,
    _retry_plan,
    provider_extras,
    run_agent_loop,
    stream_turn,
)
from supervis.audit import AuditLog
from supervis.claude import WorkerResult
from supervis.events import Event, EventType, subscribe, unsubscribe
from supervis.queue import RESET_SENTINEL, MessageQueue
from supervis.session import GATE_BOUNCES, STUCK_CAP, Session
from supervis.verify import CheckResult, VerifyResult

# The SDK's connection errors carry the request that failed and never look inside
# it here. A stand-in keeps these tests independent of which HTTP library the
# installed SDK is built on: httpx up to openai 2.x, httpx2 from 3.0.
_REQUEST = MagicMock(name="request")


class FakeAPIError(Exception):
    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__(f"API error {status_code}")


def _make_session(messages=None, **kw) -> Session:
    """Create a test session with a mock client."""
    session = Session(client=MagicMock(), **kw)
    session.messages = messages if messages is not None else [{"role": "system", "content": "sys"}]
    return session


# ─── A scripted supervisor model ─────────────────────────────────────────────

_ids = itertools.count(1)


def _call(name: str, **args) -> dict:
    return {"id": f"tc{next(_ids)}", "name": name, "arguments": json.dumps(args)}


def _say(text: str) -> tuple[str, list, str]:
    return text, [], ""


def _do(*calls: dict, text: str = "") -> tuple[str, list, str]:
    return text, list(calls), ""


def _finish(status: str = "done", summary: str = "all done") -> tuple[str, list, str]:
    return _do(_call("finish", status=status, summary=summary))


def _script(*turns):
    """Patch stream_turn so the model plays these turns, in order, and nothing more."""
    queue = list(turns)
    seen: list[list] = []

    async def fake(session, quiet=False):
        assert queue, "the loop asked the model for more turns than the test scripted"
        seen.append([dict(m) for m in session.messages])
        return queue.pop(0)

    fake.remaining = queue
    fake.seen = seen
    return patch("supervis.agent.stream_turn", new=fake)


def _worker(*results: WorkerResult, on_run=None):
    """Patch the Claude Code worker underneath the real run_claude tool."""
    queue = list(results)

    async def fake(prompt, continue_session=True, *, session, effort=""):
        if on_run:
            on_run(prompt)
        return queue.pop(0) if queue else WorkerResult(status="done", text="ok", structured=True)

    return patch("supervis.tools.run_claude", new=fake)


def _tool_results(session: Session) -> list[str]:
    return [m["content"] for m in session.messages if m.get("role") == "tool"]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Not a git repository, so every worker run counts as having changed the tree."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def events():
    seen: list[Event] = []
    subscribe(seen.append)
    yield seen
    unsubscribe(seen.append)


# ─── Retry ───────────────────────────────────────────────────────────────────


class TestRetryLogic:
    @pytest.mark.asyncio
    async def test_retries_on_429(self):
        call_count = 0

        async def mock_api_call(session, quiet=False):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise FakeAPIError(429)
            return "content", [], ""

        session = _make_session()
        with patch("supervis.agent._api_call", side_effect=mock_api_call):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                content, tools, reasoning = await stream_turn(session)

        assert call_count == 3
        assert content == "content"

    @pytest.mark.asyncio
    async def test_retries_on_500(self):
        call_count = 0

        async def mock_api_call(session, quiet=False):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise FakeAPIError(500)
            return "ok", [], ""

        session = _make_session()
        with patch("supervis.agent._api_call", side_effect=mock_api_call):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                content, _, _ = await stream_turn(session)

        assert call_count == 2
        assert content == "ok"

    @pytest.mark.asyncio
    async def test_no_retry_on_400(self):
        async def mock_api_call(session, quiet=False):
            raise FakeAPIError(400)

        session = _make_session()
        with patch("supervis.agent._api_call", side_effect=mock_api_call), pytest.raises(FakeAPIError):
            await stream_turn(session)

    @pytest.mark.asyncio
    async def test_exhausts_retries(self):
        async def mock_api_call(session, quiet=False):
            raise FakeAPIError(429)

        session = _make_session()
        with patch("supervis.agent._api_call", side_effect=mock_api_call):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with pytest.raises(FakeAPIError):
                    await stream_turn(session)

    @pytest.mark.asyncio
    async def test_retries_on_connection_error(self):
        """Dropped connections carry no status code and used to be fatal."""
        call_count = 0

        async def mock_api_call(session, quiet=False):
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise APIConnectionError(request=_REQUEST)
            return "recovered", [], ""

        session = _make_session()
        with patch("supervis.agent._api_call", side_effect=mock_api_call):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                content, _, _ = await stream_turn(session)

        assert call_count == 2
        assert content == "recovered"

    @pytest.mark.asyncio
    async def test_retries_on_read_timeout(self):
        """APITimeoutError subclasses APIConnectionError, so it retries too."""
        call_count = 0

        async def mock_api_call(session, quiet=False):
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise APITimeoutError(request=_REQUEST)
            return "recovered", [], ""

        session = _make_session()
        with patch("supervis.agent._api_call", side_effect=mock_api_call):
            with patch("asyncio.sleep", new_callable=AsyncMock):
                content, _, _ = await stream_turn(session)

        assert call_count == 2
        assert content == "recovered"

    @pytest.mark.asyncio
    async def test_a_spent_budget_raises_before_calling_out(self):
        session = _make_session(max_cost=0.0001)
        session.cost.record(1_000_000, 1_000_000)

        with patch("supervis.agent._api_call", new_callable=AsyncMock) as api:
            with pytest.raises(BudgetExceeded):
                await stream_turn(session)
        api.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_budget_warning_is_shown_but_does_not_stop_the_turn(self, events):
        session = _make_session(max_cost=0.001)
        session.cost.record(3000, 700)  # 87% of the budget

        with patch("supervis.agent._api_call", new_callable=AsyncMock, return_value=("ok", [], "")):
            content, _, _ = await stream_turn(session)

        assert content == "ok"
        assert any("Budget warning" in e.data.get("text", "") for e in events if e.type is EventType.STATUS)


class TestRetryPlan:
    def test_connection_error_is_retryable(self):
        exc = APIConnectionError(request=_REQUEST)
        plan = _retry_plan(exc, 0)
        assert plan is not None
        wait, reason = plan
        assert wait == 2
        assert reason == "Connection error"

    def test_retryable_status_reports_the_code(self):
        assert _retry_plan(FakeAPIError(503), 1) == (4, "API error 503")

    def test_client_error_is_not_retryable(self):
        assert _retry_plan(FakeAPIError(400), 0) is None

    def test_unknown_exception_is_not_retryable(self):
        assert _retry_plan(RuntimeError("boom"), 0) is None

    def test_backoff_grows_with_attempt(self):
        waits = [_retry_plan(FakeAPIError(429), i)[0] for i in range(3)]
        assert waits == [2, 4, 8]


# ─── Requests ────────────────────────────────────────────────────────────────


class TestProviderExtras:
    def test_deepseek_gets_the_thinking_switch_and_effort(self):
        session = _make_session()
        assert provider_extras(session, True, "high") == {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}

    def test_effort_is_left_out_when_thinking_is_off(self):
        assert provider_extras(_make_session(), False, "high") == {"thinking": {"type": "disabled"}}

    def test_other_endpoints_get_nothing(self):
        """These are DeepSeek extensions; sent anywhere else they are a 400 waiting to happen."""
        session = _make_session(base_url="https://openrouter.ai/api/v1")
        assert provider_extras(session, True, "high") is None


class TestRecordUsage:
    def test_openai_style_cache_details(self):
        session = _make_session()
        usage = SimpleNamespace(
            prompt_tokens=1000, completion_tokens=50, prompt_tokens_details=SimpleNamespace(cached_tokens=800)
        )
        _record_usage(session, usage, "deepseek-flash")
        assert session.cost.input_cached == 800
        assert session.cost.input_tokens == 200
        assert session.last_prompt_tokens == 1000

    def test_deepseek_style_cache_field(self):
        session = _make_session()
        usage = SimpleNamespace(
            prompt_tokens=1000, completion_tokens=50, prompt_tokens_details=None, prompt_cache_hit_tokens=600
        )
        _record_usage(session, usage, "deepseek-flash")
        assert session.cost.input_cached == 600


class FakeDelta:
    def __init__(self, content=None, reasoning=None, tool_calls=None):
        self.content = content
        self.reasoning_content = reasoning
        self.tool_calls = tool_calls


class FakeChunk:
    def __init__(self, content=None, reasoning=None, tool_calls=None, usage=None):
        self.usage = usage
        self.choices = [SimpleNamespace(delta=FakeDelta(content, reasoning, tool_calls))]


class FakeStream:
    """Stands in for the openai AsyncStream.

    Records whether it was closed, and counts how many chunks were actually
    pulled — an interrupt that works stops pulling.
    """

    def __init__(self, chunks, before_chunk=None):
        self._chunks = list(chunks)
        self.closed = False
        self.yielded = 0
        self._before_chunk = before_chunk

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for i, chunk in enumerate(self._chunks):
            if self._before_chunk:
                self._before_chunk(i)
            self.yielded += 1
            yield chunk

    async def close(self):
        self.closed = True


def _session_with_stream(stream, **kw) -> Session:
    session = _make_session(**kw)
    session.client.chat.completions.create = AsyncMock(return_value=stream)
    return session


class TestApiCall:
    @pytest.mark.asyncio
    async def test_the_request_carries_the_session_tools_and_extras(self):
        session = _session_with_stream(FakeStream([FakeChunk(content="hi")]))

        await _api_call(session)

        kwargs = session.client.chat.completions.create.await_args.kwargs
        assert kwargs["model"] == "deepseek-flash"
        assert kwargs["stream"] is True
        assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}
        names = {t["function"]["name"] for t in kwargs["tools"]}
        assert "finish" in names
        assert "run_shell" not in names  # default permission mode is not bypassPermissions

    @pytest.mark.asyncio
    async def test_an_escalated_turn_thinks_at_the_higher_effort(self):
        session = _session_with_stream(FakeStream([FakeChunk(content="hi")]))
        session.model = session.pro_model

        await _api_call(session)

        kwargs = session.client.chat.completions.create.await_args.kwargs
        assert kwargs["extra_body"]["reasoning_effort"] == "max"

    @pytest.mark.asyncio
    async def test_content_reasoning_and_usage_are_collected(self, events):
        usage = SimpleNamespace(prompt_tokens=500, completion_tokens=20, prompt_tokens_details=None)
        stream = FakeStream(
            [
                FakeChunk(reasoning="let me think"),
                FakeChunk(content="Hello "),
                FakeChunk(content="there"),
                FakeChunk(usage=usage),
            ]
        )
        session = _session_with_stream(stream)

        content, tool_calls, reasoning = await _api_call(session)

        assert content == "Hello there"
        assert reasoning == "let me think"
        assert tool_calls == []
        assert session.last_prompt_tokens == 500
        tokens = [e.data["text"] for e in events if e.type is EventType.SUPERVISOR_TOKEN]
        assert tokens == ["Hello ", "there"]
        # Reasoning is only streamed to the UI when the user asked to see it.
        assert not [e for e in events if e.type is EventType.SUPERVISOR_REASONING]

    @pytest.mark.asyncio
    async def test_tool_call_arguments_are_assembled_across_chunks(self):
        first = [SimpleNamespace(index=0, id="tc1", function=SimpleNamespace(name="run_claude", arguments='{"prom'))]
        second = [SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments='pt": "go"}'))]
        session = _session_with_stream(FakeStream([FakeChunk(tool_calls=first), FakeChunk(tool_calls=second)]))

        _, tool_calls, _ = await _api_call(session)

        assert tool_calls == [{"id": "tc1", "name": "run_claude", "arguments": '{"prompt": "go"}'}]


class TestStreamInterrupt:
    @pytest.mark.asyncio
    async def test_interrupt_stops_reading_and_closes_the_stream(self):
        session = None

        def interrupt_before_second(index: int) -> None:
            if index == 1:
                session.interrupt_event.set()

        stream = FakeStream(
            [FakeChunk(content="one"), FakeChunk(content="two"), FakeChunk(content="three")],
            before_chunk=interrupt_before_second,
        )
        session = _session_with_stream(stream)

        content, tool_calls, _ = await _api_call(session)

        assert stream.closed, "an interrupted stream must be closed, not abandoned"
        assert content == "one", "content after the interrupt should be dropped"
        assert stream.yielded == 2, "reading must stop, not run the stream to completion"
        assert tool_calls == []

    @pytest.mark.asyncio
    async def test_partial_tool_calls_are_dropped_on_interrupt(self):
        """Half-streamed tool calls have truncated JSON and would break the next call."""
        partial = [SimpleNamespace(index=0, id="tc1", function=SimpleNamespace(name="run_claude", arguments='{"pro'))]
        stream = FakeStream([FakeChunk(tool_calls=partial), FakeChunk(tool_calls=partial)])
        session = _session_with_stream(stream)
        session.interrupt_event.set()

        content, tool_calls, _ = await _api_call(session)

        assert tool_calls == []
        assert content == "(interrupted)", "the assistant turn still needs a body"

    @pytest.mark.asyncio
    async def test_uninterrupted_stream_keeps_its_tool_calls(self):
        calls = [SimpleNamespace(index=0, id="tc1", function=SimpleNamespace(name="run_claude", arguments='{"a":1}'))]
        stream = FakeStream([FakeChunk(tool_calls=calls)])
        session = _session_with_stream(stream)

        _, tool_calls, _ = await _api_call(session)

        assert len(tool_calls) == 1
        assert tool_calls[0]["name"] == "run_claude"
        assert not stream.closed


# ─── Outcomes ────────────────────────────────────────────────────────────────


class TestRunOutcome:
    def test_exit_codes_say_what_the_caller_should_do(self):
        codes = {
            status: RunOutcome(status).exit_code
            for status in (
                "done",
                "error",
                "blocked",
                "verify_failed",
                "stuck",
                "max_turns",
                "budget",
                "interrupted",
            )
        }
        assert codes == {
            "done": 0,
            "error": 1,
            "blocked": 2,
            "verify_failed": 2,
            "stuck": 2,
            "max_turns": 3,
            "budget": 3,
            "interrupted": 130,
        }

    def test_an_unknown_status_is_an_error(self):
        assert RunOutcome("something-new").exit_code == 1

    def test_only_done_is_ok(self):
        assert RunOutcome("done").ok
        assert not RunOutcome("blocked").ok

    def test_to_dict(self):
        verify = VerifyResult([CheckResult("make test", exit_code=0, seconds=1.2)])
        data = RunOutcome("done", "shipped", turns=4, verify=verify).to_dict()
        assert data["status"] == "done"
        assert data["summary"] == "shipped"
        assert data["turns"] == 4
        assert data["verify"]["ok"] is True
        assert RunOutcome("done").to_dict()["verify"] is None


class TestAgentLoop:
    @pytest.mark.asyncio
    async def test_a_plain_answer_ends_the_run_as_done(self, events):
        session = _make_session()
        with _script(_say("Done!")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "done"
        assert outcome.summary == "Done!"
        assert outcome.turns == 1
        assert outcome.explicit is False
        assert len(session.messages) == 2  # system + assistant
        assert session.messages[-1] == {"role": "assistant", "content": "Done!"}
        final = next(e for e in events if e.type is EventType.RUN_OUTCOME)
        assert final.data["status"] == "done"
        assert final.data["explicit"] is False

    @pytest.mark.asyncio
    async def test_executes_tools_and_continues(self, project):
        (project / "x.py").write_text("print('hi')\n")
        session = _make_session()
        with _script(_do(_call("read_file", path="x.py")), _say("Finished")):
            outcome = await run_agent_loop(session)

        assert outcome.turns == 2
        assert _tool_results(session) == ["print('hi')\n"]

    @pytest.mark.asyncio
    async def test_reasoning_is_kept_on_every_turn(self, project):
        """DeepSeek rejects a tool-carrying request whose earlier turns lost their reasoning."""
        session = _make_session()
        turns = [
            ("", [_call("get_git_status")], "first I look"),
            ("Answer", [], "then I answer"),
        ]
        with _script(*turns):
            await run_agent_loop(session)

        assistants = [m for m in session.messages if m["role"] == "assistant"]
        assert [m["reasoning_content"] for m in assistants] == ["first I look", "then I answer"]

    @pytest.mark.asyncio
    async def test_an_interrupt_ends_the_run_and_answers_every_tool_call(self):
        session = _make_session()
        session.interrupt_event.set()  # pre-set, should stop after first turn

        with _script(_do(_call("read_file", path="x"), _call("read_file", path="y"))):
            outcome = await run_agent_loop(session)

        assert outcome.status == "interrupted"
        assert outcome.exit_code == 130
        assert _tool_results(session) == ["(interrupted by user)", "(interrupted by user)"]

    @pytest.mark.asyncio
    async def test_an_api_error_ends_the_run_as_error(self, events):
        session = _make_session()
        with patch("supervis.agent.stream_turn", new_callable=AsyncMock, side_effect=Exception("Connection failed")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "error"
        assert "Connection failed" in outcome.summary
        assert len(session.messages) == 1  # unchanged, didn't crash
        assert any(e.type is EventType.SUPERVISOR_ERROR for e in events)

    @pytest.mark.asyncio
    async def test_a_spent_budget_ends_the_run_as_budget(self):
        session = _make_session(max_cost=0.0001)
        session.cost.record(1_000_000, 1_000_000)

        outcome = await run_agent_loop(session)

        assert outcome.status == "budget"
        assert outcome.exit_code == 3
        assert "Budget exceeded" in outcome.summary

    @pytest.mark.asyncio
    async def test_a_failing_tool_becomes_its_result_and_the_loop_goes_on(self):
        session = _make_session()

        async def explode(name, args, session):
            raise RuntimeError("subprocess exploded")

        with _script(_do(_call("read_file", path="x")), _say("Done after error")):
            with patch("supervis.agent.execute_tool", side_effect=explode):
                outcome = await run_agent_loop(session)

        assert outcome.turns == 2
        assert "subprocess exploded" in _tool_results(session)[0]

    @pytest.mark.asyncio
    async def test_malformed_tool_arguments_do_not_crash_the_loop(self, project):
        session = _make_session()
        broken = {"id": "tc-broken", "name": "read_file", "arguments": '{"path": "x'}
        not_an_object = {"id": "tc-list", "name": "read_file", "arguments": '["x"]'}

        with _script(_do(broken, not_an_object), _say("ok")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "done"
        assert len(_tool_results(session)) == 2

    @pytest.mark.asyncio
    async def test_the_model_is_switched_and_announced_on_escalation(self, project, events):
        session = _make_session()
        with _script(_do(_call("escalate", reason="hard call")), _say("decided")):
            await run_agent_loop(session)

        switches = [e.data["model"] for e in events if e.type is EventType.MODEL_SWITCH]
        assert switches == ["deepseek-v4-pro"]


class TestFinish:
    @pytest.mark.asyncio
    async def test_finish_done_ends_the_run(self, events):
        session = _make_session()
        with _script(_finish("done", "Added the endpoint; tests pass.")) as model:
            outcome = await run_agent_loop(session)

        assert outcome.status == "done"
        assert outcome.explicit is True
        assert outcome.summary == "Added the endpoint; tests pass."
        assert model.remaining == []
        assert _tool_results(session) == ["Run ended: done."]
        final = next(e for e in events if e.type is EventType.RUN_OUTCOME)
        assert final.data["explicit"] is True

    @pytest.mark.asyncio
    async def test_finish_blocked_ends_the_run_for_a_person(self):
        session = _make_session()
        with _script(_finish("blocked", "I need the staging database URL.")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "blocked"
        assert outcome.exit_code == 2
        assert outcome.summary == "I need the staging database URL."

    @pytest.mark.asyncio
    async def test_finish_done_is_refused_while_the_plan_has_open_steps(self):
        session = _make_session()
        plan = [{"title": "implement", "status": "done"}, {"title": "write tests", "status": "pending"}]
        closed = [{"title": "implement", "status": "done"}, {"title": "write tests", "status": "skipped"}]

        with _script(
            _do(_call("update_plan", steps=plan)),
            _finish("done", "shipped"),
            _do(_call("update_plan", steps=closed)),
            _finish("done", "shipped, tests skipped at the user's request"),
        ):
            outcome = await run_agent_loop(session)

        refusal = _tool_results(session)[1]
        assert "unfinished steps" in refusal
        assert "write tests" in refusal
        assert outcome.status == "done"
        assert outcome.turns == 4

    @pytest.mark.asyncio
    async def test_finish_blocked_is_allowed_with_open_steps(self):
        session = _make_session()
        session.set_plan([{"title": "deploy", "status": "pending"}])
        with _script(_finish("blocked", "no deploy credentials")):
            outcome = await run_agent_loop(session)
        assert outcome.status == "blocked"

    @pytest.mark.asyncio
    async def test_calls_after_finish_in_the_same_turn_are_answered_but_not_run(self, project):
        session = _make_session()
        with _script(_do(_call("finish", status="done", summary="ok"), _call("read_file", path="x.py"))):
            await run_agent_loop(session)

        assert _tool_results(session) == ["Run ended: done.", "(not run: the run had already ended)"]


class TestVerifyGate:
    @pytest.mark.asyncio
    async def test_done_is_refused_until_the_checks_are_green(self, project, events):
        """The worker says it is finished; the exit code says otherwise; the exit code wins."""
        session = _make_session(verify_commands=["test -f fixed"], project_dir=str(project))

        def work(prompt):
            if "failing" in prompt:
                (project / "fixed").touch()

        with (
            _worker(on_run=work),
            _script(
                _do(_call("run_claude", prompt="implement it")),
                _finish("done", "implemented"),
                _do(_call("run_claude", prompt="the check is failing, fix it")),
                _finish("done", "implemented and verified"),
            ),
        ):
            outcome = await run_agent_loop(session)

        bounce = _tool_results(session)[1]
        assert "verify commands are failing" in bounce
        assert "FAIL  test -f fixed" in bounce
        assert outcome.status == "done"
        assert outcome.verify is not None and outcome.verify.ok
        assert session.dirty is False
        final = next(e for e in events if e.type is EventType.RUN_OUTCOME)
        assert final.data["verify"] == "1/1 checks passed"
        assert final.data["verify_ok"] is True

    @pytest.mark.asyncio
    async def test_the_run_stops_as_verify_failed_after_repeated_bounces(self, project):
        session = _make_session(verify_commands=["false"], project_dir=str(project))
        attempts = [_finish("done", "it works, trust me")] * (GATE_BOUNCES + 1)

        with _worker(), _script(_do(_call("run_claude", prompt="implement it")), *attempts) as model:
            outcome = await run_agent_loop(session)

        assert model.remaining == []
        assert outcome.status == "verify_failed"
        assert outcome.exit_code == 2
        assert outcome.verify is not None and not outcome.verify.ok
        assert session.dirty is True

    @pytest.mark.asyncio
    async def test_a_natural_stop_is_gated_too(self, project):
        """A model that just stops talking instead of calling finish does not get around the checks."""
        session = _make_session(verify_commands=["false"], project_dir=str(project))
        stops = [_say("All done!")] * (GATE_BOUNCES + 1)

        with _worker(), _script(_do(_call("run_claude", prompt="implement it")), *stops):
            outcome = await run_agent_loop(session)

        injected = [m["content"] for m in session.messages if m["role"] == "user"]
        assert len(injected) == GATE_BOUNCES
        assert all(text.startswith("[supervis] Not finished") for text in injected)
        assert outcome.status == "verify_failed"

    @pytest.mark.asyncio
    async def test_bounces_count_down(self, project):
        session = _make_session(verify_commands=["false"], project_dir=str(project))
        attempts = [_finish("done", "x")] * (GATE_BOUNCES + 1)

        with _worker(), _script(_do(_call("run_claude", prompt="go")), *attempts):
            await run_agent_loop(session)

        bounces = [r for r in _tool_results(session) if r.startswith("Not finished")]
        assert f"Attempts left before the run stops on its own: {GATE_BOUNCES - 1}" in bounces[0]
        assert "Attempts left before the run stops on its own: 0" in bounces[-1]

    @pytest.mark.asyncio
    async def test_nothing_is_verified_when_the_worker_changed_nothing(self, project):
        session = _make_session(verify_commands=["false"], project_dir=str(project))
        (project / "x.py").write_text("x = 1\n")

        with _script(_do(_call("read_file", path="x.py")), _finish("done", "it says x = 1")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "done"
        assert outcome.verify is None

    @pytest.mark.asyncio
    async def test_checks_the_supervisor_already_ran_are_not_run_twice(self, project, events):
        """It called verify, saw green, changed nothing, and finished: that result is the run's result."""
        counter = project / "runs"
        session = _make_session(verify_commands=[f"echo x >> {counter}"], project_dir=str(project))

        with (
            _worker(),
            _script(
                _do(_call("run_claude", prompt="implement it")),
                _do(_call("verify")),
                _finish("done", "implemented and verified"),
            ),
        ):
            outcome = await run_agent_loop(session)

        assert counter.read_text().count("x") == 1
        assert outcome.status == "done"
        assert outcome.verify is not None and outcome.verify.ok
        final = next(e for e in events if e.type is EventType.RUN_OUTCOME)
        assert final.data["verify"] == "1/1 checks passed"

    @pytest.mark.asyncio
    async def test_work_done_after_a_green_check_is_checked_again(self, project):
        counter = project / "runs"
        session = _make_session(verify_commands=[f"echo x >> {counter}"], project_dir=str(project))

        with (
            _worker(),
            _script(
                _do(_call("run_claude", prompt="implement it")),
                _do(_call("verify")),
                _do(_call("run_claude", prompt="one more change")),
                _finish("done", "implemented"),
            ),
        ):
            outcome = await run_agent_loop(session)

        assert counter.read_text().count("x") == 2
        assert outcome.verify is not None and outcome.verify.ok

    @pytest.mark.asyncio
    async def test_a_green_check_from_an_earlier_request_is_not_carried_into_the_next(self, project):
        session = _make_session(verify_commands=["true"], project_dir=str(project))

        with _worker(), _script(_do(_call("run_claude", prompt="implement it")), _finish("done", "implemented")):
            first = await run_agent_loop(session)
        assert first.verify is not None

        (project / "x.py").write_text("x = 1\n")
        with _script(_do(_call("read_file", path="x.py")), _finish("done", "it says x = 1")):
            second = await run_agent_loop(session)

        assert second.status == "done"
        assert second.verify is None, "this request ran no checks, so it reports none"

    @pytest.mark.asyncio
    async def test_a_plain_answer_is_not_held_up_by_checks_left_red_earlier(self, project):
        """After a failed run the user asks why. Answering must not set the gate off again."""
        session = _make_session(verify_commands=["false"], project_dir=str(project))
        session.dirty = True

        with _script(_say("It fails because the fixture is missing.")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "done"
        assert outcome.verify is None

    @pytest.mark.asyncio
    async def test_blocked_does_not_run_the_checks(self, project):
        session = _make_session(verify_commands=["false"], project_dir=str(project))

        with _worker(), _script(_do(_call("run_claude", prompt="go")), _finish("blocked", "need a key")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "blocked"
        assert outcome.verify is None

    @pytest.mark.asyncio
    async def test_each_request_gets_its_own_bounce_allowance(self, project):
        session = _make_session(verify_commands=["false"], project_dir=str(project))
        attempts = [_finish("done", "x")] * (GATE_BOUNCES + 1)

        with _worker(), _script(_do(_call("run_claude", prompt="go")), *attempts):
            await run_agent_loop(session)
        assert session._gate_bounces == GATE_BOUNCES

        with _worker(), _script(_do(_call("run_claude", prompt="again")), *attempts):
            outcome = await run_agent_loop(session)
        assert outcome.status == "verify_failed"
        assert outcome.turns == GATE_BOUNCES + 2

    @pytest.mark.asyncio
    async def test_an_interrupt_during_verify_ends_the_run_as_interrupted(self, project):
        session = _make_session(verify_commands=["sleep 30"], project_dir=str(project))

        async def interrupt_soon():
            await asyncio.sleep(0.2)
            session.interrupt_event.set()

        with _worker(), _script(_do(_call("run_claude", prompt="go")), _say("done")):
            task = asyncio.ensure_future(interrupt_soon())
            outcome = await asyncio.wait_for(run_agent_loop(session), timeout=10)
            await task

        assert outcome.status == "interrupted"


class TestPlanReminder:
    @pytest.mark.asyncio
    async def test_stopping_with_open_steps_gets_one_reminder(self, project):
        session = _make_session()
        plan = [{"title": "implement", "status": "done"}, {"title": "write tests", "status": "pending"}]

        with _script(
            _do(_call("update_plan", steps=plan)),
            _say("Which test framework do you want?"),
            _finish("blocked", "Which test framework do you want?"),
        ):
            outcome = await run_agent_loop(session)

        reminders = [m["content"] for m in session.messages if m["role"] == "user"]
        assert len(reminders) == 1
        assert "write tests" in reminders[0]
        assert outcome.status == "blocked"
        assert outcome.explicit is True

    @pytest.mark.asyncio
    async def test_stopping_again_ends_the_run_as_blocked_not_done(self, project):
        session = _make_session()
        plan = [{"title": "write tests", "status": "pending"}]

        with _script(
            _do(_call("update_plan", steps=plan)),
            _say("Which test framework do you want?"),
            _say("I really do need to know which framework."),
        ):
            outcome = await run_agent_loop(session)

        assert outcome.status == "blocked"
        assert outcome.explicit is False
        assert outcome.exit_code == 2

    @pytest.mark.asyncio
    async def test_a_plain_answer_ignores_a_plan_left_over_from_earlier(self):
        session = _make_session()
        session.set_plan([{"title": "deploy", "status": "pending"}])

        with _script(_say("The capital of France is Paris.")):
            outcome = await run_agent_loop(session)

        assert outcome.status == "done"
        assert [m for m in session.messages if m["role"] == "user"] == []


class TestSteering:
    @pytest.mark.asyncio
    async def test_a_message_typed_mid_run_reaches_the_model_at_the_next_turn(self, project, events):
        session = _make_session()
        session.inbox = MessageQueue()

        async def tool(name, args, session):
            session.inbox.put("actually, use port 8080")
            return "ok"

        with _script(_do(_call("get_git_status")), _say("Switched to 8080.")) as model:
            with patch("supervis.agent.execute_tool", side_effect=tool):
                await run_agent_loop(session)

        second_request = model.seen[1]
        assert second_request[-1] == {"role": "user", "content": "actually, use port 8080"}
        assert session.user_requests == ["actually, use port 8080"]
        assert session.inbox.empty()
        assert any("mid-run" in e.data.get("text", "") for e in events if e.type is EventType.STATUS)

    @pytest.mark.asyncio
    async def test_a_pending_reset_ends_the_run_and_stays_queued(self, project):
        session = _make_session()
        session.inbox = MessageQueue()

        async def tool(name, args, session):
            session.inbox.put(RESET_SENTINEL)
            return "ok"

        with _script(_do(_call("get_git_status"))):
            with patch("supervis.agent.execute_tool", side_effect=tool):
                outcome = await run_agent_loop(session)

        assert outcome.status == "interrupted"
        assert session.inbox.pending() == [RESET_SENTINEL], "the orchestrator owns the reset"

    @pytest.mark.asyncio
    async def test_no_inbox_is_fine(self, project):
        session = _make_session()
        with _script(_do(_call("get_git_status")), _say("ok")):
            assert (await run_agent_loop(session)).status == "done"


class TestLoopCaps:
    @pytest.mark.asyncio
    async def test_max_turns_stops_a_model_that_never_stops_calling_tools(self, project, events):
        """The loop's only natural exit is the model choosing to stop. This is the backstop."""
        session = _make_session(max_turns=4)
        calls = 0

        async def always_calls_a_tool(session, quiet=False):
            nonlocal calls
            calls += 1
            return _do(_call("get_git_status"))

        with patch("supervis.agent.stream_turn", side_effect=always_calls_a_tool):
            with patch("supervis.agent.execute_tool", new_callable=AsyncMock, return_value="clean"):
                outcome = await asyncio.wait_for(run_agent_loop(session), timeout=5)

        assert calls == 4, f"expected the cap to stop it at 4 turns, ran {calls}"
        assert outcome.status == "max_turns"
        assert outcome.exit_code == 3
        notes = [e.data.get("text", "") for e in events if e.type is EventType.STATUS]
        assert any("max_turns" in n for n in notes), "the user has to be told why it stopped"

    @pytest.mark.asyncio
    async def test_max_turns_zero_disables_the_cap(self):
        session = _make_session(max_turns=0)
        turns = [_do(_call("get_git_status"))] * 60

        with _script(*turns, _say("done")):
            with patch("supervis.agent.execute_tool", new_callable=AsyncMock, return_value="clean"):
                outcome = await asyncio.wait_for(run_agent_loop(session), timeout=5)

        assert outcome.turns == 61

    @pytest.mark.asyncio
    async def test_repeated_failures_stop_the_loop_and_hand_back(self, project, events):
        """Past the stuck cap, grinding costs money and gets nowhere."""
        session = _make_session()
        failed = [WorkerResult(status="failed", text="still broken", structured=True)] * STUCK_CAP
        turns = [_do(_call("run_claude", prompt=f"fix it, attempt {i}")) for i in range(STUCK_CAP)]

        with _worker(*failed), _script(*turns) as model:
            outcome = await asyncio.wait_for(run_agent_loop(session), timeout=5)

        assert model.remaining == []
        assert outcome.status == "stuck"
        assert outcome.exit_code == 2
        notes = [e.data.get("text", "") for e in events if e.type is EventType.STATUS]
        assert any("stuck" in n.lower() for n in notes)

    @pytest.mark.asyncio
    async def test_a_failure_streak_injects_one_replan_nudge(self, project):
        session = _make_session()
        failed = [WorkerResult(status="failed", structured=True)] * 2

        with (
            _worker(*failed),
            _script(
                _do(_call("run_claude", prompt="try one")),
                _do(_call("run_claude", prompt="try two")),
                _say("I will rethink this."),
            ),
        ):
            await run_agent_loop(session)

        nudges = [m["content"] for m in session.messages if m["role"] == "user"]
        assert len(nudges) == 1
        assert nudges[0].startswith("[supervis] ")
        assert "root cause" in nudges[0]

    @pytest.mark.asyncio
    async def test_history_is_compacted_inside_a_long_run(self):
        """A single request can run dozens of turns without returning to the user."""
        session = _make_session(max_turns=0)
        turns = [_do(_call("get_git_status"))] * 30

        with _script(*turns, _say("done")):
            with patch("supervis.agent.execute_tool", new_callable=AsyncMock, return_value="clean"):
                with patch("supervis.agent.summarize_if_needed", new_callable=AsyncMock) as mock_sum:
                    await asyncio.wait_for(run_agent_loop(session), timeout=5)

        assert mock_sum.await_count == 30, "the loop must compact its own history, not only on new input"


class TestRecords:
    @pytest.mark.asyncio
    async def test_every_turn_tool_and_outcome_is_audited(self, project, tmp_path_factory):
        log = tmp_path_factory.mktemp("audit") / "s.jsonl"
        session = _make_session()
        session.audit = AuditLog(log, session.session_id)

        with (
            _worker(),
            _script(
                _do(_call("get_git_status"), text="checking"),
                _do(_call("run_claude", prompt="do it")),
                _finish("done", "shipped"),
            ),
        ):
            await run_agent_loop(session)

        records = [json.loads(line) for line in log.read_text().splitlines()]
        kinds = [r["kind"] for r in records]
        assert kinds == ["supervisor_turn", "tool", "supervisor_turn", "worker_run", "supervisor_turn", "outcome"]
        assert records[0]["content"] == "checking"
        assert records[0]["tool_calls"][0]["name"] == "get_git_status"
        assert records[1]["name"] == "get_git_status"
        assert records[-1]["status"] == "done"
        assert records[-1]["summary"] == "shipped"

    @pytest.mark.asyncio
    async def test_the_session_is_saved_when_persistence_is_on(self):
        from supervis import store

        session = _make_session(persist=True)
        session.add_user_message("hello")
        with _script(_say("hi")):
            await run_agent_loop(session)

        saved = store.load(session.session_id)
        assert saved is not None
        assert saved["messages"][-1]["content"] == "hi"

    @pytest.mark.asyncio
    async def test_nothing_is_saved_when_persistence_is_off(self):
        from supervis import store

        session = _make_session(persist=False)
        with _script(_say("hi")):
            await run_agent_loop(session)

        assert store.load(session.session_id) is None
