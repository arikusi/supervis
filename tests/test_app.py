"""Tests for the Textual app: the event bridge, streaming buffers, and input.

These run the real app headless via run_test(), so widget wiring is exercised
rather than mocked. The orchestrator worker is stubbed out — this file is about
the UI layer, not the agent loop.
"""

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from supervis.app import SupervisApp
from supervis.config import Config
from supervis.events import EventType, emit
from supervis.queue import RESET_SENTINEL
from supervis.session import Session
from supervis.widgets import OutputLog, PlanPanel, StatusBar, StreamDisplay


def _config() -> Config:
    return Config(api_key="sk-test")


async def _app():
    """An app with the background workers stubbed out."""
    app = SupervisApp(project_dir="/tmp/project", system_prompt="sys", config=_config())
    return app


def _lines(app) -> str:
    log = app.query_one("#output", OutputLog)
    return "\n".join(strip.text for strip in log.lines)


@contextlib.asynccontextmanager
async def _running(app: SupervisApp | None = None, **session_fields):
    """A mounted app with its background workers stubbed. Yields (app, pilot)."""
    if app is None:
        session = Session.from_config(Config(api_key="sk-test", audit=False, persist=False), "/tmp/project")
        for name, value in session_fields.items():
            setattr(session, name, value)
        app = SupervisApp(project_dir="/tmp/project", system_prompt="sys", session=session)
    with (
        patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
        patch.object(SupervisApp, "_check_update", AsyncMock()),
    ):
        async with app.run_test(size=(120, 40)) as pilot:
            yield app, pilot


class TestStreamingBuffers:
    @pytest.mark.asyncio
    async def test_tokens_accumulate_and_land_in_the_log_on_done(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                emit(EventType.SUPERVISOR_START)
                emit(EventType.SUPERVISOR_TOKEN, text="hello ")
                emit(EventType.SUPERVISOR_TOKEN, text="world")
                assert app._ds_buffer == "hello world"

                emit(EventType.SUPERVISOR_DONE, cost="in 1.0k · out 0.5k · $0.0001")
                await pilot.pause()

                assert "hello world" in _lines(app)
                assert app._ds_buffer == "", "buffer must reset after the turn is written"

    @pytest.mark.asyncio
    async def test_start_clears_a_leftover_buffer(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test():
                app._ds_buffer = "stale"
                app._reasoning_buffer = "stale thinking"
                emit(EventType.SUPERVISOR_START)
                assert app._ds_buffer == ""
                assert app._reasoning_buffer == ""

    @pytest.mark.asyncio
    async def test_reasoning_has_its_own_buffer(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test():
                emit(EventType.SUPERVISOR_START)
                emit(EventType.SUPERVISOR_REASONING, text="thinking hard")
                emit(EventType.SUPERVISOR_TOKEN, text="answer")
                assert app._reasoning_buffer == "thinking hard"
                assert app._ds_buffer == "answer"

    @pytest.mark.asyncio
    async def test_streaming_display_shows_then_hides(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                stream = app.query_one("#stream", StreamDisplay)
                emit(EventType.SUPERVISOR_START)
                emit(EventType.SUPERVISOR_TOKEN, text="partial")
                await pilot.pause()
                assert stream.has_class("visible")

                emit(EventType.SUPERVISOR_DONE, cost="")
                await pilot.pause()
                assert not stream.has_class("visible")


class TestStatusBar:
    @pytest.mark.asyncio
    async def test_queue_count_and_cost_reach_the_status_bar(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                status = app.query_one("#status", StatusBar)
                emit(EventType.QUEUE_UPDATE, count=3)
                emit(EventType.SUPERVISOR_DONE, cost="$0.0042")
                await pilot.pause()
                assert status.queue_count == 3
                assert status.cost_text == "$0.0042"

    @pytest.mark.asyncio
    async def test_escalation_is_marked_with_an_arrow(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                status = app.query_one("#status", StatusBar)
                emit(EventType.MODEL_SWITCH, model=app.session.pro_model, reason="2 failed attempts")
                await pilot.pause()
                assert "↑" in status.model_text
                assert "escalated" in _lines(app)

    @pytest.mark.asyncio
    async def test_dropping_back_to_base_clears_the_arrow(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                status = app.query_one("#status", StatusBar)
                emit(EventType.MODEL_SWITCH, model=app.session.pro_model, reason="hard")
                emit(EventType.MODEL_SWITCH, model=app.session.base_model, reason="back to base")
                await pilot.pause()
                assert "↑" not in status.model_text


class TestInput:
    @pytest.mark.asyncio
    async def test_a_message_is_echoed_and_queued(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                await pilot.press(*"build it")
                await pilot.press("enter")
                await pilot.pause()

                assert "You: build it" in _lines(app)
                assert app._user_queue.pending() == ["build it"]

    @pytest.mark.asyncio
    async def test_a_slash_command_is_not_queued_for_the_agent(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                await pilot.press(*"/status")
                await pilot.press("enter")
                await pilot.pause()

                assert app._user_queue.pending() == []
                assert "Model:" in _lines(app)

    @pytest.mark.asyncio
    async def test_blank_input_is_ignored(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                assert app._user_queue.pending() == []


class TestInterrupt:
    @pytest.mark.asyncio
    async def test_interrupt_with_no_agent_running_just_says_so(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                app._agent_running = False
                app.action_interrupt()
                await pilot.pause()
                assert "No agent running" in _lines(app)
                assert not app.session.interrupt_event.is_set()

    @pytest.mark.asyncio
    async def test_interrupt_sets_the_event_the_stream_watches(self):
        app = await _app()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", AsyncMock()),
        ):
            async with app.run_test() as pilot:
                app._agent_running = True
                app.action_interrupt()
                await pilot.pause()
                assert app.session.interrupt_event.is_set()
                assert "Interrupted" in _lines(app)


class TestSessionWiring:
    @pytest.mark.asyncio
    async def test_config_limits_reach_the_session(self):
        config = Config(api_key="sk-test", max_cost=2.5, max_turns=7, claude_timeout=99)
        app = SupervisApp(project_dir="/tmp/p", system_prompt="sys", config=config)
        assert app.session.max_cost == 2.5
        assert app.session.max_turns == 7
        assert app.session.claude_timeout == 99

    @pytest.mark.asyncio
    async def test_client_has_a_timeout_and_no_internal_retries(self):
        app = SupervisApp(project_dir="/tmp/p", system_prompt="sys", config=_config())
        assert app.session.client.max_retries == 0, "retry policy lives in stream_turn"
        assert app.session.client.timeout is not None


class TestStartupLines:
    @pytest.mark.asyncio
    async def test_the_status_bar_shows_model_and_permission_mode(self):
        async with _running() as (app, _):
            status = app.query_one("#status", StatusBar)
            assert status.model_text == "deepseek-flash"
            assert status.mode_text == "auto"

    @pytest.mark.asyncio
    async def test_no_verify_commands_is_pointed_out(self):
        async with _running() as (app, _):
            assert "No verify commands configured" in _lines(app)

    @pytest.mark.asyncio
    async def test_configured_verify_commands_are_listed(self):
        async with _running(verify_commands=["ruff check .", "pytest -q"]) as (app, _):
            assert "Verify: ruff check . · pytest -q" in _lines(app)

    @pytest.mark.asyncio
    async def test_running_without_permission_checks_is_said_out_loud(self):
        async with _running(permission_mode="bypassPermissions") as (app, _):
            assert "no permission checks" in _lines(app)


class TestWorkerEvents:
    @pytest.mark.asyncio
    async def test_a_worker_run_is_rendered_start_to_finish(self):
        async with _running() as (app, pilot):
            status = app.query_one("#status", StatusBar)
            emit(EventType.CLAUDE_START, prompt="add the endpoint", resumed=False)
            assert status.activity == "claude working"
            emit(EventType.CLAUDE_TEXT, text="editing app.py")
            emit(EventType.CLAUDE_TOOL, label="Edit: app.py")
            emit(EventType.CLAUDE_QUIET, seconds=200, waiting_on="Bash: npm test")
            emit(EventType.CLAUDE_DONE, tool_count=1, tool_errors=0, status="done", summary="added", duration=42.0)
            await pilot.pause()

            text = _lines(app)
            assert "Claude Code (new session) add the endpoint" in text
            assert "│ editing app.py" in text
            assert "│ ↳ Edit: app.py" in text
            assert "still working (3m20s quiet, running Bash: npm test)" in text
            assert "│ added" in text
            assert "└─ done (1 tool calls, 42s)" in text
            assert status.activity == ""

    @pytest.mark.asyncio
    async def test_the_cost_line_picks_up_the_worker_after_a_run(self):
        from supervis.claude import WorkerResult

        async with _running() as (app, pilot):
            app.session.worker.record(WorkerResult(cost_usd=0.5))
            emit(EventType.CLAUDE_DONE, tool_count=0, status="done")
            await pilot.pause()
            assert "claude ≈$0.50" in app.query_one("#status", StatusBar).cost_text

    @pytest.mark.asyncio
    async def test_errors_from_either_side_are_shown(self):
        async with _running() as (app, pilot):
            emit(EventType.CLAUDE_ERROR, error="claude: not found")
            emit(EventType.SUPERVISOR_ERROR, error="401 unauthorized")
            emit(EventType.SUPERVISOR_RETRY, reason="API error 503", wait=4)
            emit(EventType.TOOL_EXEC, label="git status")
            emit(EventType.SUMMARY)
            await pilot.pause()

            text = _lines(app)
            assert "claude: not found" in text
            assert "401 unauthorized" in text
            assert "API error 503, retrying in 4s" in text
            assert "[git status]" in text
            assert "Conversation history compacted." in text


class TestGoalEvents:
    @pytest.mark.asyncio
    async def test_a_plan_update_fills_the_panel(self):
        async with _running() as (app, pilot):
            panel = app.query_one("#plan", PlanPanel)
            assert not panel.has_class("visible")

            emit(EventType.PLAN_UPDATE, plan=[{"title": "explore", "status": "in_progress"}])
            await pilot.pause()
            assert panel.has_class("visible")

    @pytest.mark.asyncio
    async def test_verify_shows_progress_and_the_result(self):
        async with _running() as (app, pilot):
            status = app.query_one("#status", StatusBar)
            emit(EventType.VERIFY_START, commands=["pytest -q"])
            assert status.activity == "verifying"
            emit(
                EventType.VERIFY_RESULT,
                ok=False,
                headline="0/1 checks passed",
                checks=[{"command": "pytest -q", "exit_code": 1, "note": ""}],
            )
            await pilot.pause()

            assert status.activity == ""
            assert "verify: 0/1 checks passed" in _lines(app)
            assert "✗ pytest -q (exit code 1)" in _lines(app)

    @pytest.mark.asyncio
    async def test_a_plain_answer_gets_no_outcome_line(self):
        """It is already on screen as the reply; an outcome line would only repeat it."""
        async with _running() as (app, pilot):
            emit(EventType.RUN_OUTCOME, status="done", summary="Paris.", explicit=False, verify="")
            await pilot.pause()
            assert "✓ done" not in _lines(app)
            assert "Paris." not in _lines(app)

    @pytest.mark.asyncio
    async def test_finish_shows_its_summary(self):
        async with _running() as (app, pilot):
            emit(
                EventType.RUN_OUTCOME,
                status="done",
                summary="Added the endpoint.",
                explicit=True,
                verify="2/2 checks passed",
            )
            await pilot.pause()
            text = _lines(app)
            assert "✓ done  (verify 2/2 checks passed)" in text
            assert "Added the endpoint." in text

    @pytest.mark.asyncio
    async def test_a_verified_natural_stop_gets_the_line_but_not_a_repeat_of_the_reply(self):
        async with _running() as (app, pilot):
            emit(EventType.RUN_OUTCOME, status="done", summary="All done!", explicit=False, verify="1/1 checks passed")
            await pilot.pause()
            text = _lines(app)
            assert "✓ done  (verify 1/1 checks passed)" in text
            assert "All done!" not in text

    @pytest.mark.asyncio
    async def test_blocked_is_always_announced(self):
        async with _running() as (app, pilot):
            emit(EventType.RUN_OUTCOME, status="blocked", summary="I need the staging URL.", explicit=True, verify="")
            await pilot.pause()
            text = _lines(app)
            assert "blocked: supervis needs you" in text
            assert "I need the staging URL." in text

    @pytest.mark.asyncio
    async def test_outcomes_that_already_explained_themselves_are_not_repeated(self):
        async with _running() as (app, pilot):
            before = _lines(app)
            for status in ("max_turns", "stuck", "budget", "error", "interrupted"):
                emit(EventType.RUN_OUTCOME, status=status, summary="x", explicit=False, verify="")
            await pilot.pause()
            assert _lines(app) == before

    @pytest.mark.asyncio
    async def test_an_outcome_clears_the_busy_indicators(self):
        async with _running() as (app, pilot):
            status = app.query_one("#status", StatusBar)
            status.activity = "claude working"
            status.thinking = True
            emit(EventType.RUN_OUTCOME, status="error", summary="boom", explicit=False, verify="")
            await pilot.pause()
            assert status.activity == ""
            assert status.thinking is False


class TestSteeringInput:
    @pytest.mark.asyncio
    async def test_a_message_typed_during_a_run_is_queued_with_a_hint(self):
        async with _running() as (app, pilot):
            app._agent_running = True
            await pilot.press(*"use port 8080")
            await pilot.press("enter")
            await pilot.pause()

            assert app._user_queue.pending() == ["use port 8080"]
            assert "supervis reads it before its next step" in _lines(app)
            assert app.query_one("#status", StatusBar).queue_count == 1

    @pytest.mark.asyncio
    async def test_exit_words_quit(self):
        async with _running() as (app, pilot):
            await pilot.press(*"exit")
            await pilot.press("enter")
            await pilot.pause()
            assert app._user_queue.pending() == []


class TestReset:
    @pytest.mark.asyncio
    async def test_reset_while_idle_queues_the_sentinel_and_clears_the_screen_state(self):
        async with _running() as (app, pilot):
            app.session.claude_session_id = "abc"
            app.session.cost.record(1000, 100)
            app.query_one("#plan", PlanPanel).show_plan([{"title": "a", "status": "pending"}])
            app.query_one("#status", StatusBar).cost_text = "$0.01"

            app.handle_reset()
            await pilot.pause()

            assert app._user_queue.pending() == [RESET_SENTINEL]
            assert app.session.claude_session_id is None
            assert app.session.cost.input_tokens == 0
            assert not app.query_one("#plan", PlanPanel).has_class("visible")
            assert app.query_one("#status", StatusBar).cost_text == ""
            assert not app.session.interrupt_event.is_set()
            assert "Session reset." in _lines(app)

    @pytest.mark.asyncio
    async def test_reset_during_a_run_stops_the_run_first(self):
        """Otherwise the old task keeps going and writes into the session it was just cleared from."""
        async with _running() as (app, pilot):
            app._agent_running = True
            worker = MagicMock()
            worker.returncode = None
            app.session.claude_proc = worker

            app.handle_reset()
            await pilot.pause()

            assert app.session.interrupt_event.is_set()
            worker.terminate.assert_called_once()


class TestResumedSession:
    @pytest.mark.asyncio
    async def test_a_resumed_session_shows_where_things_stand(self):
        session = Session.from_config(Config(api_key="sk-test", audit=False, persist=False), "/tmp/project")
        session.messages = [{"role": "system", "content": "sys"}]
        session.add_user_message("add a /health endpoint")
        session.messages.append({"role": "assistant", "content": "The endpoint is in; tests are next."})
        session.set_plan([{"title": "implement", "status": "done"}, {"title": "test", "status": "pending"}])
        session.cost.record(1000, 100)
        app = SupervisApp(project_dir="/tmp/project", system_prompt="sys", session=session, resumed=True)

        async with _running(app) as (app, pilot):
            await pilot.pause()
            text = _lines(app)
            assert f"Resumed session {session.session_id}: 2 messages" in text
            assert "Last request: add a /health endpoint" in text
            assert "The endpoint is in; tests are next." in text
            assert app.query_one("#plan", PlanPanel).has_class("visible")
            assert "$" in app.query_one("#status", StatusBar).cost_text

    @pytest.mark.asyncio
    async def test_a_given_session_is_used_as_is(self):
        session = Session.from_config(Config(api_key="sk-test", audit=False, persist=False))
        app = SupervisApp(project_dir="/tmp/p", system_prompt="sys", session=session)
        assert app.session is session


class TestUpdateCheck:
    @pytest.mark.asyncio
    async def test_runs_at_startup_by_default(self):
        app = SupervisApp(project_dir="/tmp/p", system_prompt="sys", config=_config())
        check = AsyncMock()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", check),
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
        check.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_can_be_switched_off(self):
        """With update_check off, starting the TUI makes no request of its own."""
        config = Config(api_key="sk-test", update_check=False)
        app = SupervisApp(project_dir="/tmp/p", system_prompt="sys", config=config)
        check = AsyncMock()
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch.object(SupervisApp, "_check_update", check),
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
        check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_newer_release_is_announced_with_the_upgrade_command(self):
        app = SupervisApp(project_dir="/tmp/p", system_prompt="sys", config=_config())
        with (
            patch.object(SupervisApp, "_run_orchestrator", AsyncMock()),
            patch("supervis.version_check.check_for_update", AsyncMock(return_value="9.9.9")),
        ):
            async with app.run_test(size=(160, 40)) as pilot:
                await pilot.pause(0.2)
                text = _lines(app)
        assert "Update available: supervis 9.9.9" in text
        assert "uv tool upgrade supervis" in text
