"""Tests for the slash command registry and the built-in commands.

Commands take (app, args) and talk to the app through query_one() and a handful
of attributes, so a small stand-in stands in for the whole TUI.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from supervis import store
from supervis.claude import WorkerResult
from supervis.commands import dispatch, get_help, register
from supervis.queue import MessageQueue
from supervis.session import Session


class FakeLog:
    """Records what a command printed."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write_system(self, text: str) -> None:
        self.lines.append(text)

    def write_help(self, entries) -> None:
        self.lines.extend(f"/{name} — {desc}" for name, desc in entries)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


class FakeStatus:
    def __init__(self) -> None:
        self.model_text = ""
        self.cost_text = ""
        self.mode_text = ""


class FakeApp:
    def __init__(self, session: Session | None = None) -> None:
        self.log = FakeLog()
        self.status = FakeStatus()
        client = MagicMock()
        client.api_key = "sk-abcdefghijklmnop"
        self.session = session or Session(client=client)
        self._project_dir = "/tmp/project"
        self._user_queue = MessageQueue()
        self._agent_running = False
        self.workers: list = []
        self.reset_called = False
        self.help_called = False

    def run_worker(self, coro, **kwargs) -> None:
        """Stands in for Textual's worker pool: the test runs what was scheduled."""
        self.workers.append(coro)

    def run_scheduled(self) -> None:
        for coro in self.workers:
            asyncio.run(coro)
        self.workers.clear()

    def query_one(self, selector, _type=None):
        return self.log if selector == "#output" else self.status

    def handle_reset(self) -> None:
        self.reset_called = True

    def handle_help(self) -> None:
        self.help_called = True


class TestDispatch:
    def test_plain_text_is_not_a_command(self):
        assert dispatch("build me a website", FakeApp()) is False

    def test_unknown_command_is_not_handled(self):
        app = FakeApp()
        assert dispatch("/definitely-not-a-command", app) is False

    def test_known_command_is_handled(self):
        app = FakeApp()
        assert dispatch("/status", app) is True

    def test_command_name_is_case_insensitive(self):
        app = FakeApp()
        assert dispatch("/STATUS", app) is True

    def test_arguments_are_passed_through(self):
        seen = {}

        @register("_testcmd")
        def _handler(app, args):
            seen["args"] = args

        dispatch("/_testcmd  flash  extra ", FakeApp())
        # everything after the command name is handed over untouched; handlers
        # do their own strip()
        assert seen["args"] == "flash  extra "

    def test_bare_slash_is_not_handled(self):
        assert dispatch("/", FakeApp()) is False

    def test_help_registry_has_descriptions(self):
        entries = dict(get_help())
        for name in (
            "reset",
            "model",
            "status",
            "budget",
            "export",
            "queue",
            "cancel",
            "plan",
            "verify",
            "compact",
            "sessions",
            "permissions",
            "worker",
        ):
            assert entries.get(name), f"/{name} is missing a help description"


class TestModelCommand:
    def test_bare_model_reports_the_active_tier(self):
        app = FakeApp()
        dispatch("/model", app)
        assert "deepseek-flash" in app.log.text
        assert "auto-tiering" in app.log.text

    def test_pinning_sets_the_model_and_disables_tiering(self):
        app = FakeApp()
        dispatch("/model pro", app)
        assert app.session.pinned is True
        assert app.session.model == "deepseek-v4-pro"
        assert app.status.model_text == "deepseek-v4-pro"

    def test_fast_profile_turns_thinking_off(self):
        app = FakeApp()
        dispatch("/model flash-fast", app)
        assert app.session.model == "deepseek-flash"
        assert app.session.thinking is False

    def test_auto_returns_to_tiering(self):
        app = FakeApp()
        dispatch("/model pro", app)
        dispatch("/model auto", app)
        assert app.session.pinned is False
        assert app.status.model_text == app.session.base_model

    def test_unknown_profile_is_rejected_without_changing_state(self):
        app = FakeApp()
        dispatch("/model banana", app)
        assert app.session.pinned is False
        assert "Unknown model" in app.log.text

    def test_retired_aliases_are_gone(self):
        """`reasoner` and `chat` named models DeepSeek retired; pinning them would point at nothing."""
        app = FakeApp()
        dispatch("/model reasoner", app)
        assert app.session.pinned is False
        assert "Unknown model" in app.log.text

    def test_pinning_does_not_restart_the_worker_conversation(self):
        app = FakeApp()
        app.session.claude_session_id = "abc"
        dispatch("/model pro", app)
        assert app.session.claude_session_id == "abc"


class TestAutoCommand:
    @pytest.mark.parametrize("arg", ["on", "true", "yes"])
    def test_enables(self, arg):
        app = FakeApp()
        app.session.auto_escalate = False
        dispatch(f"/auto {arg}", app)
        assert app.session.auto_escalate is True

    @pytest.mark.parametrize("arg", ["off", "false", "no"])
    def test_disables(self, arg):
        app = FakeApp()
        dispatch(f"/auto {arg}", app)
        assert app.session.auto_escalate is False

    def test_bare_auto_reports_state_without_changing_it(self):
        app = FakeApp()
        dispatch("/auto", app)
        assert app.session.auto_escalate is True
        assert "Auto-escalation is on" in app.log.text


class TestStatusAndConfig:
    def test_status_reports_the_essentials(self):
        app = FakeApp()
        dispatch("/status", app)
        text = app.log.text
        assert "Model:" in text
        assert "Cost:" in text
        assert "/tmp/project" in text
        assert "Permission mode: auto" in text
        assert "Verify: (none configured)" in text
        assert "Claude Code: no runs yet" in text
        assert f"Session: {app.session.session_id} (not saved)" in text
        assert "compacts at 100k" in text

    def test_status_shows_the_worker_plan_and_verify_once_there_is_something_to_show(self):
        app = FakeApp()
        app.session.verify_commands = ["make test", "make lint"]
        app.session.persist = True
        app.session.set_plan([{"title": "a", "status": "done"}, {"title": "b", "status": "pending"}])
        app.session.worker.record(WorkerResult(cost_usd=1.5, tool_calls=12, duration_s=120.0))
        dispatch("/status", app)
        text = app.log.text
        assert "Verify: make test · make lint" in text
        assert "Plan: 1/2 steps finished" in text
        assert "Claude Code: 1 runs · 12 tool calls · 2.0 min · ≈$1.50 at list price" in text
        assert "(not saved)" not in text

    def test_status_shows_escalation(self):
        app = FakeApp()
        app.session.model = app.session.pro_model
        dispatch("/status", app)
        assert "escalated" in app.log.text

    def test_config_masks_the_api_key(self):
        app = FakeApp()
        dispatch("/config", app)
        text = app.log.text
        assert "sk-abcdefghijklmnop" not in text, "the key must never be printed in full"
        assert "sk-" in text and "..." in text

    def test_config_lists_the_limits(self):
        app = FakeApp()
        dispatch("/config", app)
        text = app.log.text
        for key in ("max_turns", "claude_timeout", "claude_idle_timeout", "permission_mode", "verify", "worker.model"):
            assert key in text, key


class TestBudget:
    def test_without_a_limit_it_just_reports_spend(self):
        app = FakeApp()
        dispatch("/budget", app)
        assert "No budget limit set" in app.log.text

    def test_with_a_limit_it_reports_the_remainder(self):
        app = FakeApp()
        app.session.max_cost = 1.0
        app.session.cost.record(1_000_000, 0, model="deepseek-flash")  # $0.15
        dispatch("/budget", app)
        text = app.log.text
        assert "$0.1500 / $1.00" in text
        assert "Remaining: $0.8500" in text


class TestQueueCommands:
    def test_queue_lists_pending_messages(self):
        app = FakeApp()
        app._user_queue.put("first")
        app._user_queue.put("second")
        dispatch("/queue", app)
        assert "first" in app.log.text
        assert "second" in app.log.text

    def test_queue_says_so_when_empty(self):
        app = FakeApp()
        dispatch("/queue", app)
        assert "No queued messages" in app.log.text

    def test_cancel_by_index_removes_only_that_one(self):
        app = FakeApp()
        app._user_queue.put("keep me")
        app._user_queue.put("drop me")
        dispatch("/cancel 1", app)
        assert app._user_queue.pending() == ["keep me"]

    def test_cancel_without_index_clears_everything(self):
        app = FakeApp()
        app._user_queue.put("a")
        app._user_queue.put("b")
        dispatch("/cancel", app)
        assert app._user_queue.pending() == []

    def test_cancel_with_a_bad_index_is_reported(self):
        app = FakeApp()
        app._user_queue.put("a")
        dispatch("/cancel 9", app)
        assert "Invalid index" in app.log.text
        assert app._user_queue.pending() == ["a"]


class TestReasoningAndReset:
    def test_reasoning_toggles(self):
        app = FakeApp()
        dispatch("/reasoning", app)
        assert app.session.show_reasoning is True
        dispatch("/reasoning", app)
        assert app.session.show_reasoning is False

    def test_reset_delegates_to_the_app(self):
        app = FakeApp()
        dispatch("/reset", app)
        assert app.reset_called is True

    def test_help_delegates_to_the_app(self):
        app = FakeApp()
        dispatch("/help", app)
        assert app.help_called is True


class TestExport:
    def test_markdown_export_skips_the_system_prompt(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        app = FakeApp()
        app.session.messages = [
            {"role": "system", "content": "SECRET SYSTEM PROMPT"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        dispatch("/export md", app)

        written = list(tmp_path.glob("supervis-export-*.md"))
        assert len(written) == 1
        body = written[0].read_text()
        assert "SECRET SYSTEM PROMPT" not in body
        assert "hello" in body and "hi there" in body

    def test_json_export_round_trips(self, tmp_path, monkeypatch):
        import json

        monkeypatch.chdir(tmp_path)
        app = FakeApp()
        app.session.messages = [{"role": "user", "content": "ünïcode"}]
        dispatch("/export json", app)

        written = list(tmp_path.glob("supervis-export-*.json"))
        assert json.loads(written[0].read_text()) == app.session.messages

    def test_unknown_format_is_rejected(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        app = FakeApp()
        dispatch("/export pdf", app)
        assert "Usage" in app.log.text
        assert list(tmp_path.glob("supervis-export-*")) == []


class TestUpdate:
    def test_reports_an_available_update(self):
        app = FakeApp()
        with patch("supervis.version_check.check_for_update_sync", return_value=("1.0.0", "9.9.9")):
            dispatch("/update", app)
        assert "9.9.9" in app.log.text

    def test_reports_being_current(self):
        app = FakeApp()
        with patch("supervis.version_check.check_for_update_sync", return_value=("1.0.0", None)):
            dispatch("/update", app)
        assert "up to date" in app.log.text


class TestUndo:
    def test_stashes_when_there_are_changes(self):
        app = FakeApp()
        results = [
            SimpleNamespace(stdout=" file.py | 2 +-\n", stderr="", returncode=0),
            SimpleNamespace(stdout="Saved working directory\n", stderr="", returncode=0),
        ]
        with patch("subprocess.run", side_effect=results) as run:
            dispatch("/undo", app)
        assert run.call_args_list[1][0][0][:3] == ["git", "stash", "push"]
        assert "Saved working directory" in app.log.text
        assert "git stash pop" in app.log.text

    def test_a_clean_tree_is_left_alone(self):
        """It used to revert the last commit here, whoever had made it."""
        app = FakeApp()
        with patch("subprocess.run", return_value=SimpleNamespace(stdout="", stderr="", returncode=0)) as run:
            dispatch("/undo", app)
        assert run.call_count == 1
        assert "Nothing uncommitted" in app.log.text

    def test_a_failure_is_reported(self):
        app = FakeApp()
        with patch("subprocess.run", side_effect=OSError("git not found")):
            dispatch("/undo", app)
        assert "Undo failed" in app.log.text


class TestPlanCommand:
    def test_without_a_plan(self):
        app = FakeApp()
        dispatch("/plan", app)
        assert "No plan yet" in app.log.text

    def test_shows_the_steps_and_progress(self):
        app = FakeApp()
        app.session.set_plan([{"title": "explore", "status": "done"}, {"title": "build", "status": "in_progress"}])
        dispatch("/plan", app)
        text = app.log.text
        assert "Plan (1/2 finished)" in text
        assert "[x] explore" in text
        assert "[>] build" in text


class TestVerifyCommand:
    def test_without_commands_it_explains_how_to_add_them(self):
        app = FakeApp()
        dispatch("/verify", app)
        assert "No verify commands configured" in app.log.text
        assert app.workers == []

    def test_it_stays_out_of_the_way_of_a_run_in_progress(self):
        app = FakeApp()
        app.session.verify_commands = ["true"]
        app._agent_running = True
        dispatch("/verify", app)
        assert "run is in progress" in app.log.text
        assert app.workers == []

    def test_runs_the_commands(self, tmp_path):
        app = FakeApp()
        app.session.verify_commands = ["true"]
        app.session.project_dir = str(tmp_path)
        app.session.dirty = True
        app.session.interrupt_event.set()  # left over from an earlier Ctrl+Z

        dispatch("/verify", app)
        app.run_scheduled()

        assert app.session.dirty is False


class TestCompactCommand:
    def test_it_waits_for_a_run_in_progress(self):
        app = FakeApp()
        app._agent_running = True
        dispatch("/compact", app)
        assert "run is in progress" in app.log.text
        assert app.workers == []

    def test_says_so_when_there_is_nothing_to_compact(self):
        app = FakeApp()
        app.session.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        dispatch("/compact", app)
        app.run_scheduled()
        assert "Nothing to compact yet" in app.log.text

    def test_forces_a_compaction(self):
        app = FakeApp()
        with patch("supervis.memory.summarize_if_needed", new_callable=AsyncMock, return_value=True) as compact:
            dispatch("/compact", app)
            app.run_scheduled()
        assert compact.await_args.kwargs == {"force": True}
        assert "Nothing to compact" not in app.log.text


class TestSessionsCommand:
    def test_no_saved_sessions(self):
        app = FakeApp()
        dispatch("/sessions", app)
        assert "No saved sessions for this project" in app.log.text

    def test_lists_this_projects_sessions_and_marks_the_current_one(self):
        app = FakeApp()
        app.session.project_dir = app._project_dir
        app.session.add_user_message("add a health endpoint")
        store.save(app.session)

        other = Session(client=MagicMock(), project_dir=app._project_dir)
        other.add_user_message("fix the flaky test")
        store.save(other)

        elsewhere = Session(client=MagicMock(), project_dir="/somewhere/else")
        elsewhere.add_user_message("unrelated work")
        store.save(elsewhere)

        dispatch("/sessions", app)
        text = app.log.text
        assert "add a health endpoint" in text
        assert "fix the flaky test" in text
        assert "unrelated work" not in text
        current = next(line for line in app.log.lines if app.session.session_id in line)
        assert "this one" in current
        assert "supervis --resume" in text


class TestPermissionsCommand:
    def test_bare_command_shows_the_mode(self):
        app = FakeApp()
        dispatch("/permissions", app)
        assert "Permission mode: auto" in app.log.text

    def test_sets_the_mode_for_the_next_step(self):
        app = FakeApp()
        dispatch("/permissions acceptEdits", app)
        assert app.session.permission_mode == "acceptEdits"
        assert app.status.mode_text == "acceptEdits"

    def test_an_unknown_mode_changes_nothing(self):
        app = FakeApp()
        dispatch("/permissions yolo", app)
        assert app.session.permission_mode == "auto"
        assert "Unknown mode" in app.log.text

    def test_bypass_comes_with_a_plain_warning(self):
        app = FakeApp()
        dispatch("/permissions bypassPermissions", app)
        assert app.session.permission_mode == "bypassPermissions"
        assert "no permission checks at all" in app.log.text

    def test_auto_is_refused_on_a_claude_code_too_old_for_it(self):
        app = FakeApp()
        app.session.permission_mode = "acceptEdits"
        app.session.claude_version = (2, 1, 200)
        dispatch("/permissions auto", app)
        assert app.session.permission_mode == "acceptEdits"
        assert "too old for auto mode" in app.log.text


class TestWorkerCommand:
    def test_bare_command_shows_the_worker(self):
        app = FakeApp()
        dispatch("/worker", app)
        text = app.log.text
        assert "Worker model: (Claude Code default)" in text
        assert "Worker session: (none yet)" in text

    def test_set_and_clear_the_model(self):
        app = FakeApp()
        dispatch("/worker model opus", app)
        assert app.session.worker_model == "opus"
        dispatch("/worker model default", app)
        assert app.session.worker_model == ""

    def test_set_and_clear_the_effort(self):
        app = FakeApp()
        dispatch("/worker effort high", app)
        assert app.session.worker_effort == "high"
        dispatch("/worker effort default", app)
        assert app.session.worker_effort == ""

    def test_an_unknown_effort_is_rejected(self):
        app = FakeApp()
        dispatch("/worker effort ludicrous", app)
        assert app.session.worker_effort == ""
        assert "Unknown effort" in app.log.text

    def test_new_starts_a_fresh_claude_code_conversation(self):
        app = FakeApp()
        app.session.claude_session_id = "abc"
        dispatch("/worker new", app)
        assert app.session.claude_session_id is None

    def test_anything_else_prints_usage(self):
        app = FakeApp()
        dispatch("/worker model", app)
        dispatch("/worker dance", app)
        assert app.log.text.count("Usage: /worker") == 2
