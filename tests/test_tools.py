"""Tests for supervis.tools module."""

import json
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from supervis.audit import AuditLog
from supervis.claude import WorkerResult
from supervis.events import Event, EventType, subscribe, unsubscribe
from supervis.session import Session
from supervis.tools import (
    TOOLS,
    _get_git_status,
    _inside_project,
    _list_files,
    _read_file,
    _review_changes,
    _run_shell,
    _search_code,
    capture_baseline,
    execute_tool,
    tools_for,
    tree_fingerprint,
    verify_now,
)


def _session(**kw) -> Session:
    return Session(client=MagicMock(), **kw)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A plain directory to work in, with the process sitting inside it."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def repo(project, monkeypatch):
    """A git repository with one commit, isolated from the machine's git config."""
    for key, value in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }.items():
        monkeypatch.setenv(key, value)
    _git("init", "-q", "-b", "main")
    (project / "app.py").write_text("def handler():\n    return 1\n")
    _git("add", ".")
    _git("commit", "-q", "-m", "init")
    return project


@pytest.fixture
def events():
    seen: list[Event] = []
    subscribe(seen.append)
    yield seen
    unsubscribe(seen.append)


class TestInsideProject:
    def test_relative_paths_resolve_under_the_project(self, project):
        assert _inside_project("src/app.py") == project / "src" / "app.py"
        assert _inside_project(".") == project

    def test_parent_traversal_is_rejected(self, project):
        assert _inside_project("../secrets.txt") is None
        assert _inside_project("src/../../secrets.txt") is None

    def test_absolute_paths_outside_are_rejected(self, project):
        assert _inside_project("/etc/passwd") is None

    def test_absolute_paths_inside_are_fine(self, project):
        assert _inside_project(str(project / "a.txt")) == project / "a.txt"

    def test_a_symlink_out_of_the_project_is_rejected(self, project, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside") / "key.pem"
        outside.write_text("secret")
        (project / "link").symlink_to(outside)
        assert _inside_project("link") is None


class TestReadFile:
    def test_reads_normal_file(self, project):
        (project / "hello.txt").write_text("line1\nline2\nline3")
        assert _read_file("hello.txt") == "line1\nline2\nline3"

    def test_truncates_long_file(self, project):
        lines = [f"line {i}" for i in range(500)]
        (project / "big.txt").write_text("\n".join(lines))
        result = _read_file("big.txt")
        assert "... (500 lines total)" in result
        assert result.count("\n") == 300  # 300 lines + truncation message

    def test_missing_file(self, project):
        assert _read_file("nope.txt").startswith("Error:")

    def test_refuses_to_read_outside_the_project(self, project):
        """What these tools read is sent to the model provider; a key file is none of its business."""
        result = _read_file("/etc/hostname")
        assert "outside the project" in result


class TestListFiles:
    def test_finds_files(self, project):
        (project / "a.py").touch()
        (project / "b.py").touch()
        result = _list_files("*.py")
        assert "a.py" in result
        assert "b.py" in result

    def test_skips_excluded_dirs(self, project):
        (project / "node_modules").mkdir()
        (project / "node_modules" / "x.py").touch()
        (project / "good.py").touch()
        result = _list_files("**/*.py")
        assert "node_modules" not in result
        assert "good.py" in result

    def test_no_matches(self, project):
        assert _list_files("*.xyz") == "No files found."

    def test_does_not_list_outside_the_project(self, project):
        assert _list_files("/etc/host*") == "No files found."


class TestRunShell:
    def test_basic_command(self):
        result = _run_shell("echo hello")
        assert result.strip() == "hello"

    def test_captures_stderr(self):
        result = _run_shell("echo err >&2")
        assert "err" in result

    def test_empty_output(self):
        result = _run_shell("true")
        assert result == "(no output)"

    def test_truncates_long_output(self):
        result = _run_shell("python -c \"print('x' * 5000)\"")
        assert len(result) <= 3000

    def test_a_command_waiting_on_input_gets_eof(self):
        """stdin is closed, so a command that prompts fails fast instead of hanging the turn."""
        assert _run_shell("cat", timeout=5) == "(no output)"

    def test_timeout_is_reported(self):
        assert _run_shell("sleep 5", timeout=1).startswith("Error:")


class TestRunShellBlocklist:
    def test_blocks_rm_rf_root(self):
        result = _run_shell("rm -rf /")
        assert "blocked" in result.lower()

    def test_blocks_rm_rf_home(self):
        result = _run_shell("rm -rf ~")
        assert "blocked" in result.lower()

    def test_blocks_mkfs(self):
        result = _run_shell("mkfs.ext4 /dev/sda1")
        assert "blocked" in result.lower()

    def test_blocks_fork_bomb(self):
        result = _run_shell(":(){ :|:& };:")
        assert "blocked" in result.lower()

    def test_blocks_case_insensitive(self):
        result = _run_shell("RM -RF /")
        assert "blocked" in result.lower()

    def test_allows_safe_commands(self):
        result = _run_shell("echo safe")
        assert result.strip() == "safe"

    def test_allows_rm_in_project(self):
        result = _run_shell("rm -rf ./build")
        assert "blocked" not in result.lower()


class TestGetGitStatus:
    def test_returns_string(self):
        result = _get_git_status()
        assert isinstance(result, str)
        assert len(result) > 0


class TestSearchCode:
    def test_finds_a_match(self, project):
        (project / "app.py").write_text("def handler():\n    return 42\n")
        result = _search_code("handler", ".")
        assert "app.py" in result
        assert "def handler" in result

    def test_reports_no_matches(self, project):
        (project / "app.py").write_text("nothing here\n")
        assert _search_code("zzz-not-present", ".") == "No matches."

    def test_skips_noise_directories(self, project):
        (project / "real.py").write_text("needle\n")
        vendored = project / "node_modules"
        vendored.mkdir()
        (vendored / "dep.py").write_text("needle\n")

        result = _search_code("needle", ".")
        assert "real.py" in result
        assert "node_modules" not in result

    def test_a_pattern_that_looks_like_a_flag_is_still_a_pattern(self, project):
        (project / "notes.md").write_text("use --include-all here\n")
        assert "notes.md" in _search_code("--include-all", ".")

    def test_refuses_to_search_outside_the_project(self, project):
        assert "outside the project" in _search_code("root", "/etc")


class TestBaseline:
    def test_a_clean_tree_uses_head(self, repo):
        session = _session()
        capture_baseline(session)
        assert session.baseline_ref == _git("rev-parse", "HEAD")
        assert session.baseline_untracked == []

    def test_uncommitted_work_is_snapshotted_without_touching_the_tree(self, repo):
        (repo / "app.py").write_text("def handler():\n    return 2  # my work in progress\n")
        (repo / "scratch.txt").write_text("notes")
        session = _session()

        capture_baseline(session)

        assert session.baseline_ref != _git("rev-parse", "HEAD")
        assert session.baseline_untracked == ["scratch.txt"]
        # Nothing about the tree, the index or the stash list moved.
        assert "work in progress" in (repo / "app.py").read_text()
        assert _git("stash", "list") == ""
        assert _git("status", "--porcelain").split() == ["M", "app.py", "??", "scratch.txt"]

    def test_recorded_once(self, repo):
        session = _session()
        capture_baseline(session)
        first = session.baseline_ref
        (repo / "app.py").write_text("changed\n")
        _git("commit", "-qam", "second")

        capture_baseline(session)
        assert session.baseline_ref == first

    def test_outside_a_repository_there_is_no_baseline(self, project):
        session = _session()
        capture_baseline(session)
        assert session.baseline_ref == ""


class TestTreeFingerprint:
    def test_none_outside_a_repository(self, project):
        assert tree_fingerprint() is None

    def test_stable_while_nothing_changes(self, repo):
        assert tree_fingerprint() == tree_fingerprint()

    def test_a_tracked_edit_changes_it(self, repo):
        before = tree_fingerprint()
        (repo / "app.py").write_text("def handler():\n    return 2\n")
        assert tree_fingerprint() != before

    def test_a_second_edit_to_an_already_modified_file_changes_it(self, repo):
        (repo / "app.py").write_text("def handler():\n    return 2\n")
        before = tree_fingerprint()
        (repo / "app.py").write_text("def handler():\n    return 3\n")
        assert tree_fingerprint() != before

    def test_a_new_file_changes_it(self, repo):
        before = tree_fingerprint()
        (repo / "new.py").write_text("x = 1\n")
        assert tree_fingerprint() != before

    def test_editing_an_untracked_file_changes_it(self, repo):
        (repo / "new.py").write_text("x = 1\n")
        before = tree_fingerprint()
        (repo / "new.py").write_text("x = 1\ny = 22\n")
        assert tree_fingerprint() != before

    def test_a_commit_changes_it(self, repo):
        (repo / "app.py").write_text("def handler():\n    return 2\n")
        before = tree_fingerprint()
        _git("commit", "-qam", "second")
        assert tree_fingerprint() != before


class TestReviewChanges:
    def test_no_baseline(self):
        assert "No baseline" in _review_changes(None)
        assert "No baseline" in _review_changes("")

    def test_nothing_changed(self, repo):
        session = _session()
        capture_baseline(session)
        assert "No changes since this session started" in _review_changes(session.baseline_ref)

    def test_shows_the_diff_and_new_files(self, repo):
        session = _session()
        capture_baseline(session)
        (repo / "app.py").write_text("def handler():\n    return 2\n")
        (repo / "brand new.py").write_text("x = 1\n")

        result = _review_changes(session.baseline_ref, session.baseline_untracked)

        assert "-    return 1" in result
        assert "+    return 2" in result
        assert "app.py" in result
        # A name with a space in it must come through as one file, not two.
        assert "  brand new.py" in result

    def test_committed_work_is_still_in_the_review(self, repo):
        session = _session()
        capture_baseline(session)
        (repo / "app.py").write_text("def handler():\n    return 2\n")
        _git("commit", "-qam", "worker committed")

        assert "+    return 2" in _review_changes(session.baseline_ref)

    def test_work_that_predates_the_session_is_left_out(self, repo):
        """The review is of what this session did, not of what was lying around before it."""
        (repo / "app.py").write_text("def handler():\n    return 2  # mine, from before\n")
        (repo / "scratch.txt").write_text("notes")
        session = _session()
        capture_baseline(session)

        assert "No changes since this session started" in _review_changes(
            session.baseline_ref, session.baseline_untracked
        )

        (repo / "app.py").write_text("def handler():\n    return 3  # the worker's\n")
        result = _review_changes(session.baseline_ref, session.baseline_untracked)
        assert "+    return 3  # the worker's" in result
        assert "-    return 2  # mine, from before" in result
        assert "return 1" not in result
        assert "scratch.txt" not in result

    def test_a_baseline_that_no_longer_exists(self, repo):
        result = _review_changes("0" * 40)
        assert "Could not diff" in result

    def test_a_huge_diff_is_clipped(self, repo):
        session = _session()
        capture_baseline(session)
        (repo / "app.py").write_text("\n".join(f"line {i} " + "x" * 80 for i in range(3000)))

        result = _review_changes(session.baseline_ref)
        assert len(result) < 70_000
        assert "supervis note" in result


class TestToolsFor:
    def _names(self, session) -> set[str]:
        return {t["function"]["name"] for t in tools_for(session)}

    def test_no_supervisor_shell_unless_permissions_are_bypassed(self):
        """In a checked mode, a second unchecked shell would be the way around the checks."""
        for mode in ("auto", "acceptEdits", "plan", "dontAsk", "default"):
            assert "run_shell" not in self._names(_session(permission_mode=mode)), mode
        assert "run_shell" in self._names(_session(permission_mode="bypassPermissions"))

    def test_verify_is_offered_only_when_there_is_something_to_run(self):
        assert "verify" not in self._names(_session())
        assert "verify" in self._names(_session(verify_commands=["make test"]))

    def test_the_core_tools_are_always_there(self):
        names = self._names(_session())
        assert {"run_claude", "update_plan", "review_changes", "finish", "escalate", "read_file"} <= names


class TestExecuteToolDispatch:
    @pytest.mark.asyncio
    async def test_unknown_tool_is_reported_not_raised(self):
        result = await execute_tool("not_a_real_tool", {}, _session())
        assert "Unknown tool" in result

    @pytest.mark.asyncio
    async def test_escalate_flags_the_next_turn_for_pro(self):
        session = _session()
        result = await execute_tool("escalate", {"reason": "architectural call"}, session)

        assert "deepseek-v4-pro" in result
        changed, _ = session.select_turn_model()
        assert changed and session.model == session.pro_model

    @pytest.mark.asyncio
    async def test_run_shell_uses_the_session_timeout(self):
        session = _session(permission_mode="bypassPermissions", shell_timeout=7)
        with patch("supervis.tools._run_shell", return_value="ok") as shell:
            assert await execute_tool("run_shell", {"command": "echo hi"}, session) == "ok"
        assert shell.call_args.args == ("echo hi", 7)

    @pytest.mark.asyncio
    async def test_a_shell_command_that_changes_the_tree_arms_the_verify_gate(self, repo):
        """The supervisor's own command can break the build as well as the worker can."""
        session = _session(permission_mode="bypassPermissions")

        await execute_tool("run_shell", {"command": "git log --oneline"}, session)
        assert session.dirty is False, "looking is not changing"

        await execute_tool("run_shell", {"command": "echo 'x = 2' >> app.py"}, session)
        assert session.dirty is True

    @pytest.mark.asyncio
    async def test_outside_a_repository_every_shell_command_counts_as_a_change(self, project):
        session = _session(permission_mode="bypassPermissions")
        await execute_tool("run_shell", {"command": "true"}, session)
        assert session.dirty is True

    @pytest.mark.asyncio
    async def test_run_shell_is_refused_outside_bypass_even_if_the_model_asks(self):
        """Hiding the tool is not enough: a model can call a tool it was never shown."""
        session = _session(permission_mode="auto")
        with patch("supervis.tools._run_shell") as shell:
            result = await execute_tool("run_shell", {"command": "echo hi"}, session)
        shell.assert_not_called()
        assert "only available under bypassPermissions" in result

    @pytest.mark.asyncio
    async def test_read_and_list_reach_their_implementations(self, project):
        (project / "note.txt").write_text("contents here\n")
        session = _session()

        assert "contents here" in await execute_tool("read_file", {"path": "note.txt"}, session)
        assert "note.txt" in await execute_tool("list_files", {"pattern": "*.txt"}, session)

    @pytest.mark.asyncio
    async def test_git_status_runs(self):
        result = await execute_tool("get_git_status", {}, _session())
        assert isinstance(result, str)

    @pytest.mark.asyncio
    async def test_review_changes_uses_the_session_baseline(self, repo):
        session = _session()
        capture_baseline(session)
        (repo / "app.py").write_text("def handler():\n    return 2\n")

        result = await execute_tool("review_changes", {}, session)
        assert "+    return 2" in result

    @pytest.mark.asyncio
    async def test_tool_exec_events_carry_a_label(self, project, events):
        await execute_tool("read_file", {"path": "x.txt"}, _session())
        labels = [e.data["label"] for e in events if e.type == EventType.TOOL_EXEC]
        assert labels == ["read x.txt"]


class TestUpdatePlan:
    @pytest.mark.asyncio
    async def test_sets_the_plan_and_tells_the_ui(self, events):
        session = _session()
        steps = [{"title": "explore", "status": "done"}, {"title": "build", "status": "in_progress"}]

        result = await execute_tool("update_plan", {"steps": steps}, session)

        assert session.plan == steps
        assert "[x] explore" in result
        assert "[>] build" in result
        update = next(e for e in events if e.type == EventType.PLAN_UPDATE)
        assert update.data["plan"] == steps

    @pytest.mark.asyncio
    async def test_a_malformed_plan_is_rejected_and_nothing_changes(self, events):
        session = _session()
        session.set_plan([{"title": "keep", "status": "pending"}])

        result = await execute_tool("update_plan", {"steps": [{"title": "x", "status": "nope"}]}, session)

        assert result.startswith("Error:")
        assert "not changed" in result
        assert session.plan == [{"title": "keep", "status": "pending"}]
        assert not [e for e in events if e.type == EventType.PLAN_UPDATE]

    @pytest.mark.asyncio
    async def test_steps_must_be_a_list(self):
        result = await execute_tool("update_plan", {"steps": "do everything"}, _session())
        assert result.startswith("Error:")


class TestVerify:
    @pytest.mark.asyncio
    async def test_without_commands_there_is_nothing_to_run(self):
        session = _session()
        assert await verify_now(session) is None
        assert "No verify commands" in await execute_tool("verify", {}, session)

    @pytest.mark.asyncio
    async def test_green_clears_dirty(self, project, events):
        session = _session(verify_commands=["true"], project_dir=str(project))
        session.dirty = True

        result = await execute_tool("verify", {}, session)

        assert "1/1 checks passed" in result
        assert session.dirty is False
        kinds = [e.type for e in events]
        assert EventType.VERIFY_START in kinds
        outcome = next(e for e in events if e.type == EventType.VERIFY_RESULT)
        assert outcome.data["ok"] is True

    @pytest.mark.asyncio
    async def test_red_keeps_dirty_and_counts_as_a_failed_attempt(self, project):
        session = _session(verify_commands=["echo broken && false"], project_dir=str(project))
        session.dirty = True

        result = await execute_tool("verify", {}, session)

        assert "FAIL" in result
        assert "broken" in result
        assert session.dirty is True
        assert session._failures == 1

    @pytest.mark.asyncio
    async def test_commands_run_in_the_project_directory(self, project, tmp_path_factory):
        elsewhere = tmp_path_factory.mktemp("elsewhere")
        (elsewhere / "marker").touch()
        session = _session(verify_commands=["test -f marker"], project_dir=str(elsewhere))

        result = await verify_now(session)
        assert result.ok


class TestRunClaudeDispatch:
    def _worker(self, **fields) -> AsyncMock:
        defaults = dict(status="done", text="did it", structured=True, cost_usd=0.1, tool_calls=3)
        defaults.update(fields)
        return AsyncMock(return_value=WorkerResult(**defaults))

    @pytest.mark.asyncio
    async def test_forwards_the_prompt_and_session(self, project):
        session = _session()
        with patch("supervis.tools.run_claude", new=self._worker()) as rc:
            result = await execute_tool("run_claude", {"prompt": "build it"}, session)

        assert "status: done" in result
        assert "did it" in result
        assert rc.await_args.args == ("build it", True)
        assert rc.await_args.kwargs == {"session": session, "effort": ""}

    @pytest.mark.asyncio
    async def test_a_fresh_session_can_be_requested(self, project):
        with patch("supervis.tools.run_claude", new=self._worker()) as rc:
            await execute_tool("run_claude", {"prompt": "x", "continue_session": False}, _session())
        assert rc.await_args.args[1] is False

    @pytest.mark.asyncio
    async def test_effort_is_passed_through_when_valid_and_dropped_when_not(self, project):
        with patch("supervis.tools.run_claude", new=self._worker()) as rc:
            await execute_tool("run_claude", {"prompt": "x", "effort": "max"}, _session())
            assert rc.await_args.kwargs["effort"] == "max"
            await execute_tool("run_claude", {"prompt": "x", "effort": "ludicrous"}, _session())
            assert rc.await_args.kwargs["effort"] == ""

    @pytest.mark.asyncio
    async def test_an_empty_prompt_never_reaches_the_worker(self, project):
        with patch("supervis.tools.run_claude", new=self._worker()) as rc:
            result = await execute_tool("run_claude", {"prompt": "   "}, _session())
        rc.assert_not_awaited()
        assert result.startswith("Error:")

    @pytest.mark.asyncio
    async def test_the_run_is_recorded_on_the_session(self, project):
        session = _session()
        with patch("supervis.tools.run_claude", new=self._worker(status="failed")):
            await execute_tool("run_claude", {"prompt": "x"}, session)

        assert session.worker.runs == 1
        assert session.worker.cost_usd == pytest.approx(0.1)
        assert session._failures == 1

    @pytest.mark.asyncio
    async def test_outside_a_repository_every_run_is_assumed_to_have_changed_things(self, project):
        session = _session()
        with patch("supervis.tools.run_claude", new=self._worker()):
            result = await execute_tool("run_claude", {"prompt": "x"}, session)
        assert session.dirty is True
        assert "no file in the working tree changed" not in result

    @pytest.mark.asyncio
    async def test_a_run_that_changed_nothing_leaves_the_tree_clean_and_says_so(self, repo):
        session = _session()
        with patch("supervis.tools.run_claude", new=self._worker(text="I implemented the feature.")):
            result = await execute_tool("run_claude", {"prompt": "implement it"}, session)

        assert session.dirty is False
        assert "no file in the working tree changed" in result

    @pytest.mark.asyncio
    async def test_a_run_that_edited_a_file_marks_the_tree_dirty(self, repo):
        session = _session()

        async def _edit(*args, **kwargs):
            (repo / "app.py").write_text("def handler():\n    return 2\n")
            return WorkerResult(status="done", text="edited", structured=True)

        with patch("supervis.tools.run_claude", new=_edit):
            result = await execute_tool("run_claude", {"prompt": "edit it"}, session)

        assert session.dirty is True
        assert "no file in the working tree changed" not in result
        assert session.baseline_ref == _git("rev-parse", "HEAD")

    @pytest.mark.asyncio
    async def test_the_run_lands_in_the_audit_log(self, repo, tmp_path_factory):
        log = tmp_path_factory.mktemp("audit") / "s.jsonl"
        session = _session()
        session.audit = AuditLog(log, session.session_id)
        worker = self._worker(summary="added the endpoint", permission_denials=["Bash: rm -rf build"])

        with patch("supervis.tools.run_claude", new=worker):
            await execute_tool("run_claude", {"prompt": "add the endpoint"}, session)

        record = json.loads(log.read_text().splitlines()[-1])
        assert record["kind"] == "worker_run"
        assert record["prompt"] == "add the endpoint"
        assert record["status"] == "done"
        assert record["summary"] == "added the endpoint"
        assert record["permission_denials"] == ["Bash: rm -rf build"]
        assert record["changed_tree"] is False


class TestToolSchema:
    def test_every_tool_has_a_name_and_description(self):
        for tool in TOOLS:
            fn = tool["function"]
            assert fn["name"], tool
            assert fn["description"], fn["name"]

    def test_run_claude_requires_a_prompt(self):
        run_claude_def = next(t["function"] for t in TOOLS if t["function"]["name"] == "run_claude")
        assert run_claude_def["parameters"]["required"] == ["prompt"]

    def test_finish_can_only_be_done_or_blocked(self):
        finish = next(t["function"] for t in TOOLS if t["function"]["name"] == "finish")
        assert finish["parameters"]["properties"]["status"]["enum"] == ["done", "blocked"]
        assert finish["parameters"]["required"] == ["status", "summary"]

    def test_every_advertised_tool_is_handled_somewhere(self):
        """A tool the model can call but nothing knows how to run is a dead end."""
        import inspect

        from supervis import agent, tools

        source = inspect.getsource(tools.execute_tool) + inspect.getsource(agent.run_agent_loop)
        for tool in TOOLS:
            name = tool["function"]["name"]
            assert f'"{name}"' in source, f"{name} is advertised but not dispatched"
