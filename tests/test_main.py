"""Tests for supervis.main — argument parsing, startup preflight, and what gets launched."""

import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from supervis import __version__, store
from supervis import config as cfg
from supervis.main import build_parser, main
from supervis.paths import audit_dir
from supervis.session import Session


def test_version_flag_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_help_flag_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "supervis" in out
    for flag in ("--debug", "--print", "--resume", "--output-format", "--permission-mode", "--verify", "--sessions"):
        assert flag in out, flag
    assert "exit codes" in out.lower()


class TestParser:
    def test_defaults(self):
        args = build_parser().parse_args([])
        assert args.project_dir is None
        assert args.debug is False
        assert args.prompt is None
        assert args.resume is None
        assert args.continue_last is False
        assert args.output_format == "text"
        assert args.verify is None

    def test_project_dir_and_debug_parse_together(self):
        args = build_parser().parse_args(["/tmp", "--debug"])
        assert args.project_dir == "/tmp"
        assert args.debug is True

    def test_print_takes_a_prompt_or_reads_stdin(self):
        assert build_parser().parse_args(["-p", "fix the bug"]).prompt == "fix the bug"
        assert build_parser().parse_args(["-p"]).prompt == "-"
        assert build_parser().parse_args(["--print", "-"]).prompt == "-"

    def test_resume_with_and_without_an_id(self):
        assert build_parser().parse_args(["--resume"]).resume == ""
        assert build_parser().parse_args(["-r", "abc123"]).resume == "abc123"
        assert build_parser().parse_args(["-c"]).continue_last is True

    def test_verify_is_repeatable(self):
        args = build_parser().parse_args(["--verify", "ruff check .", "--verify", "pytest -q"])
        assert args.verify == ["ruff check .", "pytest -q"]

    def test_unknown_choices_are_rejected(self):
        for argv in (["--permission-mode", "yolo"], ["--output-format", "xml"]):
            with pytest.raises(SystemExit) as exc:
                build_parser().parse_args(argv)
            assert exc.value.code == 2


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A project directory, an empty global config, a key in the environment, and Claude Code present."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr(cfg, "_GLOBAL_CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(cfg, "_OLD_CONFIG_FILE", tmp_path / "absent-old")
    for name in list(__import__("os").environ):
        if name.startswith("SUPERVIS_") and name != "SUPERVIS_DATA_DIR":
            monkeypatch.delenv(name)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("SUPERVIS_API_KEY", "sk-test")
    monkeypatch.setattr("supervis.logging_config.setup_logging", lambda **kw: None)
    monkeypatch.setattr("supervis.claude.claude_available", lambda: True)
    monkeypatch.setattr("supervis.claude.claude_version", lambda: (2, 1, 337))
    return project


def _headless(argv: list[str], exit_code: int = 0):
    """Run main() in headless mode with the run itself stubbed. Returns (code, run_headless mock)."""
    runner = AsyncMock(return_value=exit_code)
    with patch("supervis.headless.run_headless", runner), pytest.raises(SystemExit) as exc:
        main(argv)
    return exc.value.code, runner


class TestStartupChecks:
    def test_missing_directory_exits_one(self, capsys, tmp_path):
        missing = str(tmp_path / "nope")
        with pytest.raises(SystemExit) as exc:
            main([missing])
        assert exc.value.code == 1
        assert "Directory not found" in capsys.readouterr().err

    def test_missing_claude_binary_exits_one(self, env, capsys, monkeypatch):
        monkeypatch.setattr("supervis.claude.claude_available", lambda: False)
        with pytest.raises(SystemExit) as exc:
            main([str(env)])
        assert exc.value.code == 1
        assert "Claude Code CLI not found" in capsys.readouterr().err

    def test_headless_never_prompts_for_a_key(self, env, capsys, monkeypatch):
        """A CI job waiting on input() would hang until its timeout."""
        monkeypatch.delenv("SUPERVIS_API_KEY")
        with patch("supervis.config.prompt_api_key") as prompt, pytest.raises(SystemExit) as exc:
            main(["-p", "do it"])
        prompt.assert_not_called()
        assert exc.value.code == 1
        assert "SUPERVIS_API_KEY" in capsys.readouterr().err

    def test_an_empty_task_is_refused(self, env, capsys, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("   \n"))
        with pytest.raises(SystemExit) as exc:
            main(["-p"])
        assert exc.value.code == 1
        assert "non-empty task" in capsys.readouterr().err

    def test_a_terminal_on_stdin_with_no_task_is_refused(self, env, capsys, monkeypatch):
        stdin = MagicMock()
        stdin.isatty.return_value = True
        monkeypatch.setattr("sys.stdin", stdin)
        with pytest.raises(SystemExit) as exc:
            main(["-p"])
        assert exc.value.code == 1
        stdin.read.assert_not_called()


class TestAutoModePreflight:
    def test_an_old_claude_code_is_refused_rather_than_run_unchecked(self, env, capsys, monkeypatch):
        """Quietly falling back to a mode with no checks is the one thing this must not do."""
        monkeypatch.setattr("supervis.claude.claude_version", lambda: (2, 1, 250))
        with pytest.raises(SystemExit) as exc:
            main(["-p", "do it"])
        err = capsys.readouterr().err
        assert exc.value.code == 1
        assert "2.1.250 is too old" in err
        assert "claude update" in err
        assert "bypassPermissions" in err

    def test_another_mode_is_fine_on_an_old_claude_code(self, env, monkeypatch):
        monkeypatch.setattr("supervis.claude.claude_version", lambda: (2, 1, 250))
        code, runner = _headless(["-p", "do it", "--permission-mode", "acceptEdits"])
        assert code == 0
        assert runner.await_args.args[0].permission_mode == "acceptEdits"

    def test_an_unreadable_version_is_given_the_benefit_of_the_doubt(self, env, monkeypatch):
        monkeypatch.setattr("supervis.claude.claude_version", lambda: None)
        code, _ = _headless(["-p", "do it"])
        assert code == 0


class TestHeadlessLaunch:
    def test_the_task_and_format_reach_the_runner(self, env):
        code, runner = _headless(["-p", "add a /health endpoint", "--output-format", "json"], exit_code=2)

        session, system_prompt, prompt, output_format = runner.await_args.args
        assert code == 2, "the run's exit code is the process's exit code"
        assert isinstance(session, Session)
        assert prompt == "add a /health endpoint"
        assert output_format == "json"
        assert "You are supervis" in system_prompt
        assert session.project_dir == str(env)
        assert session.claude_version == (2, 1, 337)

    def test_the_task_can_come_from_stdin(self, env, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("fix the failing test\n"))
        _, runner = _headless(["-p"])
        assert runner.await_args.args[2] == "fix the failing test"

    def test_flags_override_the_config_file(self, env):
        (env / ".supervis").mkdir()
        (env / ".supervis" / "config.toml").write_text(
            'verify = ["make test"]\nmax_turns = 10\npermission_mode = "plan"\n'
        )

        _, runner = _headless(
            [
                "-p",
                "go",
                "--verify",
                "ruff check .",
                "--verify",
                "pytest -q",
                "--max-turns",
                "3",
                "--max-cost",
                "0.5",
                "--permission-mode",
                "bypassPermissions",
            ]
        )
        session = runner.await_args.args[0]
        assert session.verify_commands == ["ruff check .", "pytest -q"]
        assert session.max_turns == 3
        assert session.max_cost == 0.5
        assert session.permission_mode == "bypassPermissions"

    def test_the_config_file_applies_when_no_flag_is_given(self, env):
        (env / ".supervis").mkdir()
        (env / ".supervis" / "config.toml").write_text('verify = ["make test"]\nmax_turns = 10\n')

        _, runner = _headless(["-p", "go"])
        session = runner.await_args.args[0]
        assert session.verify_commands == ["make test"]
        assert session.max_turns == 10
        assert session.permission_mode == "auto"

    def test_verify_commands_are_written_into_the_system_prompt(self, env):
        _, runner = _headless(["-p", "go", "--verify", "make test"])
        assert "make test" in runner.await_args.args[1]

    def test_project_instructions_are_written_into_the_system_prompt(self, env):
        (env / "AGENTS.md").write_text("Always use tabs.")
        _, runner = _headless(["-p", "go"])
        assert "Always use tabs." in runner.await_args.args[1]

    def test_no_save_turns_off_both_records(self, env):
        _, runner = _headless(["-p", "go", "--no-save"])
        session = runner.await_args.args[0]
        assert session.persist is False
        assert session.audit.enabled is False
        assert not audit_dir().exists()

    def test_the_start_of_a_session_is_audited_without_the_key(self, env):
        _, runner = _headless(["-p", "go", "--verify", "make test"])
        session = runner.await_args.args[0]

        text = (audit_dir() / f"{session.session_id}.jsonl").read_text()
        record = json.loads(text.splitlines()[0])
        assert record["kind"] == "session_start"
        assert record["version"] == __version__
        assert record["headless"] is True
        assert record["resumed"] is False
        assert record["permission_mode"] == "auto"
        assert record["verify"] == ["make test"]
        assert record["claude_version"] == "2.1.337"
        assert "sk-test" not in text


class TestResume:
    def _saved(self, project_dir: str, request: str = "earlier request") -> Session:
        session = Session(client=MagicMock(), project_dir=project_dir)
        session.messages = [{"role": "system", "content": "an older system prompt"}]
        session.add_user_message(request)
        session.messages.append({"role": "assistant", "content": "earlier answer"})
        session.claude_session_id = "claude-abc"
        store.save(session)
        return session

    def test_resume_by_id_restores_the_conversation(self, env):
        saved = self._saved(str(env))
        _, runner = _headless(["-p", "carry on", "--resume", saved.session_id])

        session, system_prompt = runner.await_args.args[:2]
        assert session.session_id == saved.session_id
        assert session.claude_session_id == "claude-abc"
        assert session.messages[0]["content"] == system_prompt, "the prompt is today's, not the saved one"
        assert [m["content"] for m in session.messages[1:]] == ["earlier request", "earlier answer"]

    def test_continue_picks_the_latest_session_of_this_project(self, env):
        self._saved("/some/other/project", "unrelated")
        mine = self._saved(str(env))

        _, runner = _headless(["-p", "carry on", "-c"])
        assert runner.await_args.args[0].session_id == mine.session_id

    def test_bare_resume_means_the_same_as_continue(self, env):
        mine = self._saved(str(env))
        _, runner = _headless(["--resume", "-p", "carry on"])
        assert runner.await_args.args[0].session_id == mine.session_id

    def test_nothing_to_resume_is_an_error_not_a_fresh_start(self, env, capsys):
        with pytest.raises(SystemExit) as exc:
            main(["-p", "carry on", "--resume", "doesnotexist"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "No saved session found for 'doesnotexist'" in err
        assert "--sessions" in err

    def test_resuming_in_another_directory_says_the_worker_starts_fresh(self, env, capsys):
        saved = self._saved("/some/other/project")
        _headless(["-p", "carry on", "--resume", saved.session_id])
        assert "worker will start a fresh one here" in capsys.readouterr().err

    def test_the_resumed_session_keeps_writing_to_its_own_audit_log(self, env):
        saved = self._saved(str(env))
        _headless(["-p", "carry on", "--resume", saved.session_id])

        record = json.loads((audit_dir() / f"{saved.session_id}.jsonl").read_text().splitlines()[-1])
        assert record["kind"] == "session_start"
        assert record["resumed"] is True


class TestSessionsFlag:
    def test_lists_this_projects_sessions_and_exits(self, env, capsys):
        session = Session(client=MagicMock(), project_dir=str(env))
        session.add_user_message("add a health endpoint")
        store.save(session)

        main(["--sessions"])

        out = capsys.readouterr().out
        assert session.session_id in out
        assert "add a health endpoint" in out

    def test_says_so_when_there_are_none(self, env, capsys):
        main(["--sessions"])
        assert "No saved sessions" in capsys.readouterr().out

    def test_works_without_claude_code_or_a_key(self, env, capsys, monkeypatch):
        monkeypatch.setattr("supervis.claude.claude_available", lambda: False)
        monkeypatch.delenv("SUPERVIS_API_KEY")
        main(["--sessions"])
        assert "No saved sessions" in capsys.readouterr().out


class TestTuiLaunch:
    def test_the_app_gets_the_session_main_built(self, env):
        with patch("supervis.app.SupervisApp") as app_cls:
            main([])

        kwargs = app_cls.call_args.kwargs
        assert kwargs["project_dir"] == str(env)
        assert isinstance(kwargs["session"], Session)
        assert kwargs["resumed"] is False
        app_cls.return_value.run.assert_called_once()

    def test_interactive_start_asks_for_a_missing_key(self, env, monkeypatch):
        monkeypatch.delenv("SUPERVIS_API_KEY")
        with (
            patch("supervis.app.SupervisApp") as app_cls,
            patch("supervis.config.prompt_api_key", return_value="sk-typed") as prompt,
        ):
            main([])
        prompt.assert_called_once()
        assert app_cls.call_args.kwargs["session"].client.api_key == "sk-typed"

    def test_resume_opens_the_tui_on_the_saved_session(self, env):
        saved = Session(client=MagicMock(), project_dir=str(env))
        saved.add_user_message("earlier")
        store.save(saved)

        with patch("supervis.app.SupervisApp") as app_cls:
            main(["--continue"])

        kwargs = app_cls.call_args.kwargs
        assert kwargs["resumed"] is True
        assert kwargs["session"].session_id == saved.session_id

    def test_the_directory_argument_becomes_the_working_directory(self, env, tmp_path):
        import os

        other = tmp_path / "other"
        other.mkdir()
        with patch("supervis.app.SupervisApp") as app_cls:
            main([str(other)])
        assert app_cls.call_args.kwargs["project_dir"] == str(other)
        assert os.getcwd() == str(other)
