"""Tests for supervis.verify — the project's checks, run by supervis itself."""

import asyncio
import os
import time

import pytest

from supervis.verify import CheckResult, VerifyResult, _excerpt, run_verify


class TestRunVerify:
    @pytest.mark.asyncio
    async def test_all_green(self):
        result = await run_verify(["true", "echo fine"])
        assert result.ok
        assert result.passed == 2
        assert result.headline() == "2/2 checks passed"
        assert [c.exit_code for c in result.checks] == [0, 0]

    @pytest.mark.asyncio
    async def test_the_exit_code_decides(self):
        """A command that prints success and exits non-zero has failed."""
        result = await run_verify(["echo 'All tests passed!' && exit 3"])
        assert not result.ok
        assert result.checks[0].exit_code == 3
        assert "All tests passed!" in result.checks[0].output

    @pytest.mark.asyncio
    async def test_stops_at_the_first_failure_but_still_lists_the_rest(self, tmp_path):
        marker = tmp_path / "ran"
        result = await run_verify(["true", "false", f"touch {marker}"])

        assert not result.ok
        assert result.headline() == "1/3 checks passed"
        assert result.checks[2].note == "not run"
        assert result.checks[2].exit_code is None
        assert not marker.exists(), "no point running the tests when the build did not compile"

    @pytest.mark.asyncio
    async def test_stderr_is_captured_with_stdout(self):
        result = await run_verify(["echo out; echo err >&2; exit 1"])
        assert "out" in result.checks[0].output
        assert "err" in result.checks[0].output

    @pytest.mark.asyncio
    async def test_runs_in_the_given_directory(self, tmp_path):
        (tmp_path / "marker").touch()
        assert (await run_verify(["test -f marker"], cwd=str(tmp_path))).ok
        assert not (await run_verify(["test -f marker"], cwd=str(tmp_path.parent))).ok

    @pytest.mark.asyncio
    async def test_a_command_that_reads_stdin_gets_eof_instead_of_hanging(self):
        result = await asyncio.wait_for(run_verify(["cat"], timeout=30), timeout=10)
        assert result.ok

    @pytest.mark.asyncio
    async def test_a_missing_command_fails_with_the_shells_code(self):
        result = await run_verify(["definitely-not-a-real-command-xyz"])
        assert result.checks[0].exit_code == 127

    @pytest.mark.asyncio
    async def test_no_commands_is_not_a_pass(self):
        """An empty result must never read as verified."""
        result = await run_verify([])
        assert result.checks == []
        assert not result.ok


class TestTimeoutAndInterrupt:
    @pytest.mark.asyncio
    async def test_a_hung_command_times_out(self):
        started = time.monotonic()
        result = await run_verify(["echo started; sleep 30"], timeout=1)

        assert time.monotonic() - started < 10
        check = result.checks[0]
        assert not result.ok
        assert check.exit_code is None
        assert check.note == "timed out after 1s"
        assert "started" in check.output, "what it printed before hanging is the only clue there is"

    @pytest.mark.asyncio
    async def test_the_whole_process_tree_is_killed(self, tmp_path):
        """The thing that hangs is usually a grandchild; killing only the shell would leave it running."""
        pid_file = tmp_path / "pid"
        command = f"(sleep 60 & echo $! > {pid_file}; wait)"

        await run_verify([command], timeout=1)

        pid = int(pid_file.read_text())
        await asyncio.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    @pytest.mark.asyncio
    async def test_an_interrupt_stops_it_at_once(self):
        cancel = asyncio.Event()

        async def press_ctrl_z():
            await asyncio.sleep(0.2)
            cancel.set()

        started = time.monotonic()
        presser = asyncio.ensure_future(press_ctrl_z())
        result = await run_verify(["sleep 30", "true"], timeout=60, cancel=cancel)
        await presser

        assert time.monotonic() - started < 10
        assert result.checks[0].note == "interrupted"
        assert result.checks[1].note == "not run"
        assert not result.ok

    @pytest.mark.asyncio
    async def test_an_unset_interrupt_changes_nothing(self):
        result = await run_verify(["true"], cancel=asyncio.Event())
        assert result.ok


class TestRendering:
    def test_render_shows_output_only_for_what_failed(self):
        result = VerifyResult(
            [
                CheckResult("ruff check .", exit_code=0, seconds=0.4, output="All checks passed!"),
                CheckResult("pytest -q", exit_code=1, seconds=12.3, output="FAILED tests/test_x.py::test_y\n1 failed"),
                CheckResult("mypy .", note="not run"),
            ]
        )
        text = result.render()

        assert text.splitlines()[0] == "verify: 1/3 checks passed"
        assert "PASS  ruff check .  (0.4s)" in text
        assert "All checks passed!" not in text
        assert "FAIL  pytest -q  (exit code 1, 12.3s)" in text
        assert "    FAILED tests/test_x.py::test_y" in text
        assert "SKIP  mypy .  (not run: an earlier check failed)" in text

    def test_render_names_a_timeout(self):
        result = VerifyResult([CheckResult("npm test", note="timed out after 900s", seconds=900.0)])
        assert "FAIL  npm test  (timed out after 900s, 900.0s)" in result.render()

    def test_to_dict_leaves_the_output_out(self):
        """The audit log records what ran and how it ended, not megabytes of test output."""
        result = VerifyResult([CheckResult("pytest", exit_code=1, seconds=1.234, output="lots of text")])
        assert result.to_dict() == {
            "ok": False,
            "checks": [{"command": "pytest", "exit_code": 1, "seconds": 1.23, "note": ""}],
        }

    def test_a_long_output_keeps_its_start_and_mostly_its_end(self):
        text = "BEGIN" + "x" * 50_000 + "END: 3 failed"
        clipped = _excerpt(text)
        assert len(clipped) < 7000
        assert clipped.startswith("BEGIN")
        assert clipped.endswith("END: 3 failed")
        assert "characters omitted" in clipped

    def test_a_short_output_is_untouched(self):
        assert _excerpt("  1 failed\n") == "1 failed"
