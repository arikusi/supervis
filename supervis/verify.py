"""Independent verification: the project's own checks, run by supervis.

A worker saying "tests pass" is a claim. These commands are the evidence: they
come from the user's config, supervis runs them itself, and their exit codes
decide whether a task may be called finished. No model gets a vote.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from dataclasses import dataclass, field

# Enough of the output to see what broke. The end matters most: that is where
# test runners and compilers put the failure summary.
_HEAD_CHARS = 1000
_TAIL_CHARS = 5000


@dataclass
class CheckResult:
    """One verify command and how it came out."""

    command: str
    exit_code: int | None = None  # None: it never finished (timeout, interrupted, not run)
    seconds: float = 0.0
    output: str = ""
    note: str = ""  # "timed out", "interrupted", "not run"

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def to_dict(self) -> dict:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "seconds": round(self.seconds, 2),
            "note": self.note,
        }


@dataclass
class VerifyResult:
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c.ok)

    def headline(self) -> str:
        return f"{self.passed}/{len(self.checks)} checks passed"

    def to_dict(self) -> dict:
        return {"ok": self.ok, "checks": [c.to_dict() for c in self.checks]}

    def render(self) -> str:
        """The result as text for the supervisor: every command, and the output of the ones that failed."""
        lines = [f"verify: {self.headline()}"]
        for check in self.checks:
            if check.ok:
                lines.append(f"PASS  {check.command}  ({check.seconds:.1f}s)")
                continue
            if check.note == "not run":
                lines.append(f"SKIP  {check.command}  (not run: an earlier check failed)")
                continue
            reason = check.note or f"exit code {check.exit_code}"
            lines.append(f"FAIL  {check.command}  ({reason}, {check.seconds:.1f}s)")
            if check.output:
                lines.append(_indent(check.output))
        return "\n".join(lines)


def _indent(text: str) -> str:
    return "\n".join(f"    {line}" for line in text.splitlines())


def _excerpt(text: str) -> str:
    text = text.strip()
    if len(text) <= _HEAD_CHARS + _TAIL_CHARS:
        return text
    omitted = len(text) - _HEAD_CHARS - _TAIL_CHARS
    return f"{text[:_HEAD_CHARS]}\n[... {omitted} characters omitted ...]\n{text[-_TAIL_CHARS:]}"


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the command and everything it started.

    A verify command is a shell line, and the thing that hangs is usually a
    grandchild (the test runner, not `npm`). Killing only the shell would leave
    it running, so the command gets its own process group and the group dies.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows
            proc.kill()


async def _run_one(command: str, timeout: int, cwd: str | None, cancel: asyncio.Event | None) -> CheckResult:
    check = CheckResult(command=command)
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            start_new_session=hasattr(os, "killpg"),
        )
    except OSError as e:
        check.exit_code, check.output = 127, f"could not start: {e}"
        return check

    communicate = asyncio.ensure_future(proc.communicate())
    waiters: set[asyncio.Future] = {communicate}
    cancel_wait: asyncio.Future | None = None
    if cancel is not None:
        cancel_wait = asyncio.ensure_future(cancel.wait())
        waiters.add(cancel_wait)

    try:
        done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        _kill_tree(proc)
        communicate.cancel()
        raise
    finally:
        if cancel_wait is not None and not cancel_wait.done():
            cancel_wait.cancel()

    if communicate in done:
        out, _ = communicate.result()
        check.exit_code = proc.returncode
        check.output = _excerpt(out.decode("utf-8", errors="replace"))
    else:
        _kill_tree(proc)
        check.note = "interrupted" if cancel_wait is not None and cancel_wait in done else f"timed out after {timeout}s"
        with contextlib.suppress(Exception):
            out, _ = await asyncio.wait_for(communicate, timeout=5)
            check.output = _excerpt(out.decode("utf-8", errors="replace"))
        if not communicate.done():
            communicate.cancel()

    check.seconds = time.monotonic() - started
    return check


async def run_verify(
    commands: list[str],
    timeout: int = 900,
    cwd: str | None = None,
    cancel: asyncio.Event | None = None,
) -> VerifyResult:
    """Run the verify commands in order and stop at the first failure.

    The order is the user's, and it is usually cheapest first: there is no point
    waiting on a test suite when the build did not compile. Commands after a
    failure are recorded as not run, so the report still lists all of them.
    """
    result = VerifyResult()
    failed = False
    for command in commands:
        if failed:
            result.checks.append(CheckResult(command=command, note="not run"))
            continue
        check = await _run_one(command, timeout, cwd, cancel)
        result.checks.append(check)
        failed = not check.ok
    return result
