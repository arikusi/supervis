"""Headless mode: one task, no TUI, an exit code that means something.

    supervis -p "add a /health endpoint and make the tests pass"

Made for scripts and CI. Progress goes to stderr and the answer to stdout, so
the output can be piped. With --output-format json the answer is one JSON
object; with stream-json every event is a JSON line as it happens.

Exit codes: 0 done · 1 error · 2 a person has to step in (blocked, stuck, or
the verify commands still fail) · 3 a limit stopped the run (max_turns or
max_cost) · 130 interrupted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
from typing import Any, TextIO

from . import store
from .agent import RunOutcome, run_agent_loop
from .claude import interrupt, report_preview
from .events import Event, EventType, subscribe, unsubscribe
from .session import Session

OUTPUT_FORMATS = ("text", "json", "stream-json")


def result_payload(session: Session, outcome: RunOutcome) -> dict[str, Any]:
    """The machine-readable result of a run."""
    cost = session.cost
    return {
        "type": "result",
        "status": outcome.status,
        "ok": outcome.ok,
        "exit_code": outcome.exit_code,
        "summary": outcome.summary,
        "turns": outcome.turns,
        "session_id": session.session_id,
        "claude_session_id": session.claude_session_id,
        "verify": outcome.verify.to_dict() if outcome.verify else None,
        "plan": session.plan,
        "cost": {
            # None rather than a guess when some tokens had no known price.
            "supervisor_usd": round(cost.session_cost(), 6) if cost.fully_priced else None,
            "input_tokens": cost.input_tokens + cost.input_cached,
            "cached_input_tokens": cost.input_cached,
            "output_tokens": cost.output_tokens,
            # Claude Code's own figure at API list price; on a subscription
            # nobody is billed this.
            "worker_usd_estimate": round(session.worker.cost_usd, 4),
            "worker_runs": session.worker.runs,
        },
    }


class _TextPrinter:
    """Human-readable progress on stderr."""

    _STREAMING = (
        EventType.SUPERVISOR_TOKEN,
        EventType.SUPERVISOR_REASONING,
        EventType.SUPERVISOR_THINKING,
        EventType.SUPERVISOR_DONE,
    )

    def __init__(self, out: TextIO) -> None:
        self.out = out
        self._buffer = ""
        # The supervisor's latest reply, held back until it is clear whether it
        # is commentary along the way (printed here) or the final answer (which
        # goes to stdout, and should not appear twice on a terminal).
        self._pending = ""

    def _line(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def _flush(self) -> None:
        if self._pending:
            self._line(f"supervis: {self._pending}")
        self._pending = ""

    def __call__(self, event: Event) -> None:
        d = event.data
        if event.type is EventType.RUN_OUTCOME:
            is_the_answer = not d.get("explicit") and self._pending == str(d.get("summary", "")).strip()
            if not is_the_answer:
                self._flush()
            self._pending = ""
            return
        if event.type not in self._STREAMING:
            self._flush()

        match event.type:
            case EventType.SUPERVISOR_START:
                self._buffer = ""
            case EventType.SUPERVISOR_TOKEN:
                self._buffer += d.get("text", "")
            case EventType.SUPERVISOR_DONE:
                self._pending = self._buffer.strip()
                self._buffer = ""
            case EventType.SUPERVISOR_ERROR | EventType.CLAUDE_ERROR:
                self._line(f"[error] {d.get('error', '')}")
            case EventType.SUPERVISOR_RETRY:
                self._line(f"[{d.get('reason', 'API error')}, retrying in {d.get('wait', 0)}s]")
            case EventType.CLAUDE_START:
                prompt = " ".join(str(d.get("prompt", "")).split())
                self._line(f"┌─ Claude Code  {prompt[:200]}")
            case EventType.CLAUDE_TEXT:
                for line in str(d.get("text", "")).splitlines():
                    self._line(f"│ {line}")
            case EventType.CLAUDE_TOOL:
                self._line(f"│ ↳ {d.get('label', '')}")
            case EventType.CLAUDE_QUIET:
                waiting = f" (running {d['waiting_on']})" if d.get("waiting_on") else ""
                self._line(f"│ … quiet for {d.get('seconds', 0)}s{waiting}")
            case EventType.CLAUDE_DONE:
                for line in report_preview(d.get("summary") or "", d.get("text_chars", 0)):
                    self._line(f"│ {line}")
                self._line(f"└─ {d.get('status', 'done')} ({d.get('tool_count', 0)} tool calls)")
            case EventType.TOOL_EXEC:
                self._line(f"  [{d.get('label', '')}]")
            case EventType.PLAN_UPDATE:
                marks = {"pending": "[ ]", "in_progress": "[>]", "done": "[x]", "skipped": "[-]"}
                for step in d.get("plan", []):
                    self._line(f"  {marks.get(step.get('status'), '[ ]')} {step.get('title', '')}")
            case EventType.VERIFY_START:
                self._line(f"verify: running {len(d.get('commands', []))} command(s)")
            case EventType.VERIFY_RESULT:
                self._line(f"verify: {d.get('headline', '')}")
                for check in d.get("checks", []):
                    if check.get("exit_code") != 0:
                        why = check.get("note") or f"exit code {check.get('exit_code')}"
                        self._line(f"  FAIL  {check.get('command')}  ({why})")
            case EventType.STATUS:
                self._line(str(d.get("text", "")))
            case EventType.MODEL_SWITCH:
                self._line(f"[model: {d.get('model', '')}]")
            case EventType.SUMMARY:
                self._line("[conversation history compacted]")


class _JsonLinesPrinter:
    """Every event as one JSON line on stdout."""

    # Token-by-token events would bury the stream; the completed turn carries the text.
    _SKIP = {EventType.SUPERVISOR_TOKEN, EventType.SUPERVISOR_REASONING, EventType.SUPERVISOR_THINKING}

    def __init__(self, out: TextIO) -> None:
        self.out = out
        self._buffer = ""

    def __call__(self, event: Event) -> None:
        if event.type is EventType.SUPERVISOR_START:
            self._buffer = ""
        if event.type is EventType.SUPERVISOR_TOKEN:
            self._buffer += event.data.get("text", "")
        if event.type in self._SKIP:
            return
        record: dict[str, Any] = {"type": event.type.name.lower(), **event.data}
        if event.type is EventType.SUPERVISOR_DONE:
            record["text"] = self._buffer
        print(json.dumps(record, ensure_ascii=False, default=str), file=self.out, flush=True)


async def run_headless(
    session: Session,
    system_prompt: str,
    prompt: str,
    output_format: str = "text",
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run one task to its end and return the process exit code."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr

    printer: Any = None
    if output_format == "text":
        printer = _TextPrinter(err)
    elif output_format == "stream-json":
        printer = _JsonLinesPrinter(out)
    if printer is not None:
        subscribe(printer)

    if not session.messages:
        session.messages = [{"role": "system", "content": system_prompt}]
    session.add_user_message(prompt)
    session.interrupt_event.clear()

    # First Ctrl+C stops the run cleanly and still reports. A second one falls
    # through to the default handler, for a run that will not stop.
    loop = asyncio.get_running_loop()

    def _on_sigint() -> None:
        interrupt(session)
        with contextlib.suppress(Exception):
            loop.remove_signal_handler(signal.SIGINT)

    with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
        loop.add_signal_handler(signal.SIGINT, _on_sigint)

    try:
        outcome = await run_agent_loop(session)
    except Exception as e:  # the loop reports its own failures; this is the last line of defence
        outcome = RunOutcome("error", f"{type(e).__name__}: {e}")
        store.save_if_enabled(session)
    finally:
        if printer is not None:
            unsubscribe(printer)
        with contextlib.suppress(Exception):
            loop.remove_signal_handler(signal.SIGINT)

    payload = result_payload(session, outcome)
    if output_format == "text":
        # stdout carries what the supervisor said. A limit or an error is not an
        # answer, so its description goes with the rest of the progress output.
        is_answer = outcome.status in ("done", "blocked", "verify_failed", "interrupted")
        if outcome.summary:
            print(outcome.summary, file=out if is_answer else err, flush=True)
        verify = f" · verify {outcome.verify.headline()}" if outcome.verify else ""
        print(f"[{outcome.status}{verify} · {session.cost_summary()} · session {session.session_id}]", file=err)
    else:
        print(json.dumps(payload, ensure_ascii=False, default=str), file=out, flush=True)
    return outcome.exit_code
