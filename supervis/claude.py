"""Claude Code as the worker: one headless run per step.

Each step is a `claude -p` process speaking stream-json. supervis owns the
worker conversation by explicit session id, reads the structured result event
instead of guessing from prose, and hands the supervisor a verdict it can act
on: done, blocked, failed, timed out.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .events import EventType, emit
from .session import Session

logger = logging.getLogger(__name__)

# Grace period for the process to exit once stdout has closed. The worker is
# done writing at that point, so this only guards against a child that refuses
# to leave — it is deliberately much shorter than the idle timeout.
_EXIT_GRACE = 10

# How often the read loop wakes up while the worker is silent, to check the
# clock and tell the user it is still alive.
_QUIET_SLICE = 30
_QUIET_NOTICE_EVERY = 180

PERMISSION_MODES = ("auto", "acceptEdits", "plan", "dontAsk", "default", "manual", "bypassPermissions")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

# `--permission-prompts none` tells Claude Code that nobody is there to answer a
# prompt, so anything that would ask is denied on the spot instead of waiting.
# Older versions reject the flag outright, hence the version check.
PERMISSION_PROMPTS_MIN = (2, 1, 259)
# First version where `claude -p --permission-mode auto` has the classifier
# review tool calls rather than denying them.
AUTO_MODE_MIN = (2, 1, 302)

# The worker's closing report. Asked for through --json-schema, so it comes back
# validated in the result event and "did it work" stops being a guess.
REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["done", "blocked", "failed"],
            "description": (
                "done: the task as asked is complete. "
                "blocked: you cannot proceed without something only the supervisor or the user can provide. "
                "failed: you tried and could not make it work."
            ),
        },
        "summary": {"type": "string", "description": "What you did or found, in a few sentences."},
        "verification": {
            "type": "string",
            "description": "What you ran to check the work and how it came out. Say 'not verified' if you ran nothing.",
        },
        "open_issues": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Anything left undone, broken, or worth the supervisor's attention.",
        },
    },
    "required": ["status", "summary"],
}

WORKER_BRIEF = (
    "You are being driven by supervis, an automated supervisor, not by a person at the keyboard. "
    "Nobody can answer a question in the middle of this task. If you need a decision, a credential or "
    "anything else you cannot get yourself, stop and say exactly what you need. "
    "Report honestly: if something failed, was skipped or was not verified, say so plainly. "
    "The supervisor decides what happens next from your report and checks the work independently."
)

_MISSING_SESSION = "No conversation found"


# ─── Environment ─────────────────────────────────────────────────────────────


def claude_available() -> bool:
    """True when the Claude Code CLI is on PATH."""
    return shutil.which("claude") is not None


def parse_version(text: str) -> tuple[int, ...] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(int(part) for part in match.groups()) if match else None


def claude_version() -> tuple[int, ...] | None:
    """The installed Claude Code version, or None if it cannot be determined."""
    try:
        out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(out.stdout)


def reset_session(session: Session) -> None:
    """Make the next run_claude start a fresh Claude Code session."""
    session.fresh_worker()


def get_proc(session: Session) -> asyncio.subprocess.Process | None:
    """Return the running Claude subprocess, if any."""
    return session.claude_proc


def interrupt(session: Session) -> None:
    """Stop whatever the session is doing: flag the loop, terminate the worker."""
    session.interrupt_event.set()
    proc = session.claude_proc
    if proc and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()


# ─── Result ──────────────────────────────────────────────────────────────────


@dataclass
class WorkerResult:
    """What one Claude Code run came back with."""

    status: str = "done"  # done | blocked | failed | timeout | error | interrupted
    text: str = ""  # the worker's narrative, untruncated
    summary: str = ""
    verification: str = ""
    open_issues: list[str] = field(default_factory=list)
    detail: str = ""  # why it is not "done", when supervis rather than the worker says so
    # True when the status rests on a structured signal (the worker's report, an
    # error flag, a timeout) rather than on a run that merely ended.
    structured: bool = False
    session_id: str | None = None
    resumed: bool = False
    cost_usd: float = 0.0
    num_turns: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    duration_s: float = 0.0
    permission_denials: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "done"

    def headline(self) -> str:
        parts = [f"status: {self.status}"]
        if self.tool_calls:
            failed = f" ({self.tool_errors} failed)" if self.tool_errors else ""
            parts.append(f"{self.tool_calls} tool calls{failed}")
        if self.num_turns:
            parts.append(f"{self.num_turns} turns")
        if self.duration_s:
            parts.append(f"{self.duration_s:.0f}s")
        return " · ".join(parts)

    def for_supervisor(self, limit: int = 16000) -> str:
        """Render the result for the supervisor model.

        The verdict comes first so it survives any clipping. The narrative is
        clipped from the middle, never from the end: the worker's conclusion is
        at the bottom, and it is the part the supervisor most needs.
        """
        lines = [f"[Claude Code — {self.headline()}]"]
        if self.note:
            lines.append(f"Note: {self.note}")
        if self.detail:
            lines.append(f"Problem: {self.detail}")
        if self.summary:
            lines.append(f"Summary: {self.summary}")
        if self.verification:
            lines.append(f"Verification: {self.verification}")
        if self.open_issues:
            lines.append("Open issues:")
            lines.extend(f"  * {issue}" for issue in self.open_issues)
        if self.permission_denials:
            lines.append("Denied by the permission mode (these actions did NOT happen):")
            lines.extend(f"  * {denial}" for denial in self.permission_denials)

        body = self.text.strip()
        if body:
            lines.append("")
            lines.append("--- Claude Code's own account ---")
            lines.append(clip_middle(body, limit))
        elif not self.summary and not self.detail:
            lines.append("(no output)")
        return "\n".join(lines)


def report_preview(summary: str, already_shown: int = 0, max_lines: int = 10, width: int = 240) -> list[str]:
    """The worker's closing summary as a few lines for a person to read.

    The supervisor gets the whole report. Someone watching needs the gist, and a
    forty-line report would push everything else off the screen. `already_shown`
    is how much the worker said in its own words during the run: once that is
    at least as long as the summary, the summary would only say it again.
    """
    summary = summary.strip()
    if already_shown >= len(summary):
        return []
    lines = [line.rstrip() for line in summary.splitlines() if line.strip()]
    shown = [line if len(line) <= width else line[: width - 1] + "…" for line in lines[:max_lines]]
    if len(lines) > max_lines:
        shown.append(f"… ({len(lines) - max_lines} more lines in the report)")
    return shown


def clip_middle(text: str, limit: int) -> str:
    """Keep the head and, mostly, the tail of an over-long text."""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    omitted = len(text) - limit
    return (
        text[:head]
        + f"\n\n[supervis note: {omitted} characters omitted here to bound context. The reply was complete; "
        "its beginning and its end are shown. Do not ask Claude to continue or repeat itself.]\n\n" + text[-tail:]
    )


def _describe_denial(denial: Any) -> str:
    if not isinstance(denial, dict):
        return str(denial)
    name = denial.get("tool_name", "?")
    hint = _tool_hint(denial.get("tool_input") or {})
    return f"{name}: {hint}" if hint else name


def _project_relative(path: str) -> str:
    """`src/app.py` rather than the absolute path, for a file inside the project."""
    if not os.path.isabs(path):
        return path
    try:
        relative = os.path.relpath(path, os.getcwd())
    except (OSError, ValueError):
        return path
    return path if relative.startswith("..") else relative


def _tool_hint(inp: Any) -> str:
    if not isinstance(inp, dict):
        return ""
    for key in ("file_path", "path", "pattern", "url", "query", "skill", "subagent_type"):
        value = inp.get(key)
        if value:
            text = str(value)
            if key in ("file_path", "path"):
                text = _project_relative(text)
            return text[:80]
    for key in ("command", "description", "prompt"):
        value = inp.get(key)
        if value:
            return " ".join(str(value).split())[:60]
    return ""


# ─── Stream parsing ──────────────────────────────────────────────────────────


class _Stream:
    """Accumulates one run's stream-json events."""

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.tools: list[str] = []
        self.tool_errors = 0
        self.pending: dict[str, str] = {}  # tool_use id -> label, for tools still running
        self.session_id: str | None = None
        self.result: dict[str, Any] | None = None

    def feed(self, data: dict[str, Any]) -> None:
        kind = data.get("type", "")
        if kind == "system":
            if data.get("subtype") == "init":
                self.session_id = data.get("session_id") or self.session_id
            elif data.get("subtype") == "permission_denied":
                emit(EventType.CLAUDE_TOOL, label=f"denied: {data.get('tool_name', '?')}")
        elif kind == "assistant":
            self._assistant(data)
        elif kind == "user":
            self._tool_results(data)
        elif kind == "result":
            self.result = data
            self.session_id = data.get("session_id") or self.session_id

    def _assistant(self, data: dict[str, Any]) -> None:
        for block in (data.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = (block.get("text") or "").strip()
                if text:
                    emit(EventType.CLAUDE_TEXT, text=text)
                    self.chunks.append(text)
            elif block.get("type") == "tool_use":
                name = block.get("name", "")
                # The report tool is plumbing, not work the user should count.
                if name == "StructuredOutput":
                    continue
                hint = _tool_hint(block.get("input") or {})
                label = f"{name}: {hint}" if hint else name
                self.tools.append(label)
                if block.get("id"):
                    self.pending[block["id"]] = label
                emit(EventType.CLAUDE_TOOL, label=label)

    def _tool_results(self, data: dict[str, Any]) -> None:
        content = (data.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                known = self.pending.pop(block.get("tool_use_id", ""), None)
                if known is not None and block.get("is_error"):
                    self.tool_errors += 1

    @property
    def waiting_on(self) -> str:
        """Label of a tool that is still running, if any."""
        return next(iter(self.pending.values()), "")


def _run_cost(result: dict[str, Any], seen: float) -> tuple[float, float]:
    """(this run's cost, new cumulative total) from a result event.

    total_cost_usd is cumulative across resumes of the same Claude Code session,
    so adding it up run after run would count the first step over and over.
    Newer versions also report the per-run slice directly; use it when present.
    """
    total = float(result.get("total_cost_usd") or 0.0)
    since = result.get("model_usage_since_last_result")
    if isinstance(since, dict) and since:
        run = sum(float((usage or {}).get("costUSD") or 0.0) for usage in since.values())
    else:
        run = max(0.0, total - seen)
    return run, max(total, seen)


def _verdict(stream: _Stream, result: WorkerResult) -> None:
    """Fill in status, summary and the rest from the result event."""
    data = stream.result
    if data is None:
        return

    result.num_turns = int(data.get("num_turns") or 0)
    result.permission_denials = [_describe_denial(d) for d in data.get("permission_denials") or []]

    subtype = data.get("subtype", "")
    if data.get("is_error") or subtype != "success":
        errors = data.get("errors") or []
        detail = "; ".join(str(e) for e in errors) or str(data.get("result") or "").strip() or subtype or "unknown"
        if data.get("api_error_status"):
            detail += f" (API status {data['api_error_status']})"
        if data.get("stop_reason") == "refusal":
            detail = f"the model declined the request: {detail}"
        result.status, result.detail, result.structured = "error", detail, True
        return

    report = data.get("structured_output")
    if isinstance(report, dict) and report.get("status") in ("done", "blocked", "failed"):
        result.status = report["status"]
        result.summary = str(report.get("summary") or "").strip()
        result.verification = str(report.get("verification") or "").strip()
        issues = report.get("open_issues")
        result.open_issues = [str(i) for i in issues] if isinstance(issues, list) else []
        result.structured = True
        return

    # No report (worker_report is off, or the model skipped it): the final text
    # is the result, and whether the task succeeded is left to the prose.
    final = str(data.get("result") or "").strip()
    if final and final not in stream.chunks:
        emit(EventType.CLAUDE_TEXT, text=final)
        stream.chunks.append(final)


# ─── Running ─────────────────────────────────────────────────────────────────


def build_command(session: Session, *, session_id: str, resume: bool, effort: str = "") -> list[str]:
    """The `claude` invocation for one step. The prompt goes in over stdin.

    Keeping the prompt off the command line means a prompt that happens to start
    with a dash cannot be read as a flag, and a long one cannot hit the
    operating system's argument-size limit.
    """
    cmd = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        session.permission_mode,
    ]
    if session.claude_version and session.claude_version >= PERMISSION_PROMPTS_MIN:
        cmd += ["--permission-prompts", "none"]
    cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
    if session.worker_model:
        cmd += ["--model", session.worker_model]
    chosen_effort = effort or session.worker_effort
    if chosen_effort:
        cmd += ["--effort", chosen_effort]
    cmd += ["--append-system-prompt", WORKER_BRIEF]
    if session.worker_report:
        cmd += ["--json-schema", json.dumps(REPORT_SCHEMA)]
    return cmd


async def _reap(proc: asyncio.subprocess.Process, timeout: int = 5) -> None:
    """Best-effort wait for a killed/terminated child so it isn't left a zombie."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=timeout)


async def _run_once(prompt: str, session: Session, *, session_id: str, resume: bool, effort: str) -> WorkerResult:
    cmd = build_command(session, session_id=session_id, resume=resume, effort=effort)
    started = time.monotonic()
    result = WorkerResult(resumed=resume)

    logger.debug("Claude subprocess start (resume=%s, session=%s)", resume, session_id)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=session.project_dir or os.getcwd(),
        limit=1024 * 1024 * 10,
    )
    session.claude_proc = proc

    if proc.stdin is not None:
        # A child that dies before reading its prompt is reported below from its
        # exit code; the broken pipe itself is not the interesting error.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
        with contextlib.suppress(Exception):
            proc.stdin.close()

    # Drain stderr concurrently. If we only read stdout and leave stderr=PIPE
    # unread, a chatty subprocess can fill the ~64KB pipe buffer and block,
    # deadlocking until the timeout kills it.
    stderr_chunks: list[str] = []

    async def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            async for raw in proc.stderr:
                if len(stderr_chunks) < 500:
                    stderr_chunks.append(raw.decode("utf-8", errors="replace"))
        except Exception:
            pass

    stderr_task = asyncio.create_task(_drain_stderr())

    stream = _Stream()
    stalled = False
    quiet = 0.0
    next_notice = float(_QUIET_NOTICE_EVERY)

    try:
        assert proc.stdout is not None
        while True:
            # The budget is silence, not total run time, and it depends on what
            # the worker is doing. While one of its tools is running it is quiet
            # for exactly as long as the tool takes — a full test suite or a
            # container build is minutes of healthy silence. While it should be
            # generating, a long silence means it is wedged, so the leash is
            # shorter. Each read is bounded so a hung worker is always caught.
            budget = (
                session.claude_timeout if stream.pending else (session.claude_idle_timeout or session.claude_timeout)
            )
            remaining = budget - quiet
            if remaining <= 0:
                stalled = True
                break
            wait = min(remaining, _QUIET_SLICE)
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=wait)
            except asyncio.TimeoutError:
                quiet += wait
                if quiet >= next_notice:
                    next_notice += _QUIET_NOTICE_EVERY
                    emit(EventType.CLAUDE_QUIET, seconds=int(quiet), waiting_on=stream.waiting_on)
                continue
            except ValueError:
                # Single line longer than the stream limit. readline() clears the
                # buffer before raising, so skipping it is safe.
                logger.warning("Claude subprocess emitted an over-long line; skipped")
                continue

            if not raw:
                break  # EOF
            quiet = 0.0
            next_notice = float(_QUIET_NOTICE_EVERY)

            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                stream.feed(data)

    except asyncio.CancelledError:
        proc.terminate()
        stderr_task.cancel()
        await _reap(proc)
        raise
    finally:
        session.claude_proc = None

    result.text = "\n".join(stream.chunks).strip()
    result.tools = stream.tools
    result.tool_calls = len(stream.tools)
    result.tool_errors = stream.tool_errors
    # None until Claude Code has confirmed the conversation exists: a process that
    # died on startup has left nothing behind to resume.
    result.session_id = stream.session_id

    if stalled:
        proc.kill()
        await _reap(proc)
        stderr_task.cancel()
        waited = int(quiet)
        what = f" while running {stream.waiting_on}" if stream.waiting_on else ""
        logger.warning("Claude subprocess produced no output for %ds; killed", waited)
        result.status, result.structured = "timeout", True
        result.detail = f"Claude Code timed out: no output for {waited}s{what}; the subprocess was killed"
        result.duration_s = time.monotonic() - started
        return result

    # stdout closed, so the worker is done writing. It should exit promptly.
    try:
        await asyncio.wait_for(proc.wait(), timeout=_EXIT_GRACE)
    except asyncio.TimeoutError:
        proc.kill()
        await _reap(proc)
        logger.warning("Claude subprocess did not exit %ds after closing stdout; killed", _EXIT_GRACE)

    with contextlib.suppress(Exception):
        await asyncio.wait_for(stderr_task, timeout=5)

    result.duration_s = time.monotonic() - started
    logger.debug("Claude subprocess done (tools=%d, rc=%s)", result.tool_calls, proc.returncode)

    if stream.result is not None:
        _verdict(stream, result)
        result.text = "\n".join(stream.chunks).strip()
        result.cost_usd, session.claude_cost_seen = _run_cost(stream.result, session.claude_cost_seen)

    if session.interrupt_event.is_set():
        result.status, result.structured = "interrupted", True
        result.detail = "interrupted by the user before it finished"
    elif stream.result is None:
        err_tail = "".join(stderr_chunks).strip()[-500:]
        if proc.returncode not in (0, None):
            # A hard failure that never produced a result event would otherwise
            # look like a quiet success. Surface the exit code and stderr tail.
            result.status, result.structured = "error", True
            result.detail = f"Claude Code exited with code {proc.returncode}" + (f": {err_tail}" if err_tail else "")
        elif not result.text:
            result.status, result.structured = "error", True
            result.detail = "Claude Code produced no output" + (f": {err_tail}" if err_tail else "")
    return result


async def run_claude(
    prompt: str,
    continue_session: bool = True,
    *,
    session: Session,
    effort: str = "",
) -> WorkerResult:
    """Run one step in Claude Code and return what came back."""
    resume = bool(continue_session and session.claude_session_id)
    if not resume:
        session.fresh_worker()
    session_id = session.claude_session_id or str(uuid.uuid4())

    emit(EventType.CLAUDE_START, prompt=prompt, resumed=resume)
    result = await _run_once(prompt, session, session_id=session_id, resume=resume, effort=effort)

    if resume and result.status == "error" and _MISSING_SESSION in result.detail:
        # The worker conversation we meant to continue is gone, typically after
        # resuming a supervis session whose Claude Code transcript was cleaned
        # up. Start over rather than fail the step: the supervisor's own history
        # still knows what has been done.
        logger.warning("Claude Code session %s not found; starting a fresh one", session_id)
        session.fresh_worker()
        result = await _run_once(prompt, session, session_id=str(uuid.uuid4()), resume=False, effort=effort)
        result.note = (
            "the earlier Claude Code conversation could not be resumed, so this step ran in a fresh one "
            "with no memory of previous steps"
        )

    if result.session_id:
        session.claude_session_id = result.session_id

    emit(
        EventType.CLAUDE_DONE,
        tool_count=result.tool_calls,
        tool_errors=result.tool_errors,
        status=result.status,
        summary=result.summary,
        text_chars=len(result.text),
        duration=result.duration_s,
        cost=result.cost_usd,
    )
    if result.status in ("timeout", "error"):
        emit(EventType.CLAUDE_ERROR, error=result.detail)
    return result
