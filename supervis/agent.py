"""The supervisor's agent loop: model turns, tool calls, and when a run may end.

One call to run_agent_loop handles one user request. It keeps asking the
supervisor model what to do next and carrying it out until the request is
finished, blocked, or stopped by a limit. "Finished" is not the model's word
alone: when the project has verify commands, they have to pass first.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from typing import Any

from openai import APIConnectionError

from . import store
from .events import EventType, emit
from .memory import summarize_if_needed
from .session import GATE_BOUNCES, Session
from .tools import execute_tool, tools_for, verify_now
from .verify import VerifyResult

logger = logging.getLogger(__name__)

# Applied per read, not per request, so a healthy stream can run as long as it
# likes. Generous on purpose: prefill on a long conversation can take a while to
# produce the first chunk, and killing a live request costs more than waiting.
REQUEST_TIMEOUT = 300.0

_RETRYABLE_CODES = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3

# Exit codes for a run, used by headless mode. Grouped by what the caller should
# do about it: 0 nothing, 1 look at the error, 2 a person has to step in, 3 a
# configured limit stopped the run and raising it would let it continue.
_EXIT_CODES = {
    "done": 0,
    "error": 1,
    "blocked": 2,
    "verify_failed": 2,
    "stuck": 2,
    "max_turns": 3,
    "budget": 3,
    "interrupted": 130,
}


class BudgetExceeded(Exception):
    """The session has spent its max_cost."""


@dataclass
class RunOutcome:
    """How one user request ended."""

    status: str  # done | blocked | verify_failed | stuck | max_turns | budget | error | interrupted
    summary: str = ""
    turns: int = 0
    verify: VerifyResult | None = None
    explicit: bool = False  # the supervisor ended the run with the finish tool

    @property
    def ok(self) -> bool:
        return self.status == "done"

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES.get(self.status, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "turns": self.turns,
            "verify": self.verify.to_dict() if self.verify else None,
        }


def _retry_plan(exc: Exception, attempt: int) -> tuple[int, str] | None:
    """Return (seconds_to_wait, reason) for a retryable error, else None.

    APITimeoutError subclasses APIConnectionError, so both dropped connections
    and read timeouts land in the first branch. They carry no status code, which
    is why checking status alone used to let them through as fatal.
    """
    wait = 2 ** (attempt + 1)
    if isinstance(exc, APIConnectionError):
        return wait, "Connection error"
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int) and status in _RETRYABLE_CODES:
        return wait, f"API error {status}"
    return None


def provider_extras(session: Session, thinking: bool, effort: str) -> dict[str, Any] | None:
    """Request-body extensions for the provider in use, or None.

    Only DeepSeek's own endpoint gets these. The thinking switch and its effort
    level are DeepSeek extensions; sending them to another OpenAI-compatible
    endpoint is a 400 waiting to happen, and those providers expose their own
    reasoning controls under different names.
    """
    if not session.on_deepseek:
        return None
    extras: dict[str, Any] = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    if thinking and effort:
        extras["reasoning_effort"] = effort
    return extras


def _record_usage(session: Session, usage: Any, model: str) -> None:
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    if not cached:
        # DeepSeek also reports the cache hit count under its own name.
        cached = getattr(usage, "prompt_cache_hit_tokens", 0) or 0
    session.cost.record(usage.prompt_tokens, usage.completion_tokens, cached, model)
    session.last_prompt_tokens = usage.prompt_tokens


async def _api_call(session: Session, quiet: bool = False) -> tuple[str, list, str]:
    """
    Single supervisor model call with streaming.
    Returns (content, tool_calls, reasoning_content).
    """
    if not quiet:
        emit(EventType.SUPERVISOR_START)

    # Always signal the status bar, even in quiet mode
    emit(EventType.SUPERVISOR_THINKING)

    # Escalated turns think at a higher effort: the only reason to be on the
    # stronger model is that the cheaper one's thinking was not enough.
    effort = session.pro_reasoning_effort if session.escalated else session.reasoning_effort

    response = await session.client.chat.completions.create(  # type: ignore[call-overload]
        model=session.model,
        messages=session.messages,
        tools=tools_for(session),
        tool_choice="auto",
        stream=True,
        stream_options={"include_usage": True},
        extra_body=provider_extras(session, session.thinking, effort),
    )

    content = ""
    reasoning = ""
    tc_raw: dict[int, dict] = {}
    header_shown = not quiet
    interrupted = False

    async for chunk in response:
        # Ctrl+Z during a long reasoning turn used to do nothing visible: the
        # event was set but nobody read it until the stream had finished on its
        # own. Closing the response here is what makes the key feel connected.
        if session.interrupt_event.is_set():
            interrupted = True
            logger.debug("stream interrupted by user after %d chars", len(content))
            with contextlib.suppress(Exception):
                await response.close()
            break

        if chunk.usage:
            _record_usage(session, chunk.usage, session.model)

        choice = chunk.choices[0] if chunk.choices else None
        if not choice:
            continue
        delta = choice.delta

        rc = getattr(delta, "reasoning_content", None)
        if rc:
            reasoning += rc
            if session.show_reasoning:
                emit(EventType.SUPERVISOR_REASONING, text=rc)

        if delta.content:
            if not header_shown:
                emit(EventType.SUPERVISOR_START)
                header_shown = True
            emit(EventType.SUPERVISOR_TOKEN, text=delta.content)
            content += delta.content

        if delta.tool_calls:
            for tc in delta.tool_calls:
                i = tc.index
                if i not in tc_raw:
                    tc_raw[i] = {"id": "", "name": "", "arguments": ""}
                if tc.id:
                    tc_raw[i]["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        tc_raw[i]["name"] = tc.function.name
                    if tc.function.arguments:
                        tc_raw[i]["arguments"] += tc.function.arguments

    emit(EventType.SUPERVISOR_DONE, cost=session.cost_summary())

    if interrupted:
        # Half-streamed tool calls have truncated JSON arguments and possibly no
        # id yet. Dropping them leaves a plain assistant message, which is a
        # valid point to resume from; keeping them would poison the next request.
        return content or "(interrupted)", [], reasoning

    tool_calls = list(tc_raw.values())
    return content, tool_calls, reasoning


async def stream_turn(session: Session, quiet: bool = False) -> tuple[str, list, str]:
    """
    Send messages to the supervisor model with retry on transient errors.
    Returns (content, tool_calls, reasoning_content).
    Raises BudgetExceeded when max_cost has been spent.
    """
    ok, warning = session.check_budget()
    if not ok:
        logger.warning("Budget exceeded: %s", warning)
        raise BudgetExceeded(warning)
    if warning:
        emit(EventType.STATUS, text=warning)

    logger.debug("stream_turn start (model=%s, quiet=%s, messages=%d)", session.model, quiet, len(session.messages))
    for attempt in range(_MAX_RETRIES):
        try:
            result = await _api_call(session, quiet=quiet)
            logger.debug("stream_turn done (content=%d chars, tools=%d)", len(result[0]), len(result[1]))
            return result
        except Exception as e:
            plan = _retry_plan(e, attempt)
            if plan and attempt < _MAX_RETRIES - 1:
                wait, reason = plan
                logger.warning("%s, retry %d/%d in %ds", reason, attempt + 1, _MAX_RETRIES, wait)
                emit(EventType.SUPERVISOR_RETRY, reason=reason, wait=wait)
                await asyncio.sleep(wait)
                continue
            logger.exception("API call failed (non-retryable)")
            raise

    return "", [], ""


# ─── Pieces of the loop ──────────────────────────────────────────────────────


def _absorb_inbox(session: Session) -> bool:
    """Fold in whatever the user typed while the run was in flight.

    Messages become part of the conversation at the next turn boundary, so the
    supervisor reads them before deciding its next step. Returns True when a
    reset is waiting, which the run should yield to.
    """
    inbox = session.inbox
    if inbox is None:
        return False
    messages, reset_pending = inbox.drain()
    for text in messages:
        session.add_user_message(text)
        emit(EventType.STATUS, text=f"[you, mid-run] {text}")
    if messages:
        emit(EventType.QUEUE_UPDATE, count=inbox.qsize)
    return reset_pending


async def _gate(session: Session) -> VerifyResult | None:
    """Run the verify commands if the work has changed since they last passed.

    Returns None when there is nothing to check, otherwise the result.
    """
    if not session.verify_commands:
        return None
    if not session.dirty:
        # The checks already passed in this run and nothing has changed since,
        # so that result still describes the tree. Running them again would
        # only spend the time twice.
        last = session.last_verify
        return last if last is not None and last.ok else None
    return await verify_now(session)


def _bounce_message(verify: VerifyResult, session: Session) -> str:
    left = GATE_BOUNCES - session._gate_bounces
    return (
        "Not finished: the project's verify commands are failing, and a run cannot end as done while they do.\n\n"
        f"{verify.render()}\n\n"
        "Get this fixed (give Claude Code the failing output, not a paraphrase of it), or call finish with "
        f"status 'blocked' and say why it cannot be fixed. Attempts left before the run stops on its own: {left}."
    )


async def _finish(args: dict, session: Session, turns: int) -> tuple[str, RunOutcome | None]:
    """Handle the finish tool. Returns (tool result text, outcome if the run really ends)."""
    status = args.get("status", "done")
    summary = str(args.get("summary") or "").strip()

    if status == "blocked":
        return "Run ended: blocked. The user has your summary.", RunOutcome(
            "blocked", summary, turns=turns, explicit=True
        )

    unfinished = session.unfinished_steps()
    if unfinished:
        listed = "\n".join(f"  * {title}" for title in unfinished)
        return (
            "Not finished: your plan still has unfinished steps:\n"
            f"{listed}\n"
            "Complete them, mark the ones that no longer apply as skipped with update_plan, "
            "or finish with status 'blocked'."
        ), None

    verify = await _gate(session)
    if verify is not None and not verify.ok:
        if session._gate_bounces >= GATE_BOUNCES:
            return "Run ended: the verify commands are still failing.", RunOutcome(
                "verify_failed", summary, turns=turns, verify=verify, explicit=True
            )
        session._gate_bounces += 1
        return _bounce_message(verify, session), None

    return "Run ended: done.", RunOutcome("done", summary, turns=turns, verify=verify, explicit=True)


def _audit_turn(session: Session, before: tuple[int, int, int, float], content: str, tool_calls: list) -> None:
    cost = session.cost
    session.audit.write(
        "supervisor_turn",
        model=session.model,
        thinking=session.thinking,
        input_tokens=cost.input_tokens + cost.input_cached - before[0],
        cached_tokens=cost.input_cached - before[1],
        output_tokens=cost.output_tokens - before[2],
        cost_usd=round(cost.accrued_cost - before[3], 6),
        content=content,
        tool_calls=[{"name": tc["name"], "arguments": tc["arguments"]} for tc in tool_calls],
    )


def _conclude(session: Session, outcome: RunOutcome) -> RunOutcome:
    emit(
        EventType.RUN_OUTCOME,
        status=outcome.status,
        summary=outcome.summary,
        turns=outcome.turns,
        explicit=outcome.explicit,
        verify=outcome.verify.headline() if outcome.verify else "",
        verify_ok=outcome.verify.ok if outcome.verify else None,
    )
    session.audit.write("outcome", **outcome.to_dict())
    store.save_if_enabled(session)
    logger.debug("agent loop finished: %s after %d turns", outcome.status, outcome.turns)
    return outcome


# ─── The loop ────────────────────────────────────────────────────────────────


async def run_agent_loop(session: Session) -> RunOutcome:
    """
    Work on the latest user request until it is finished, blocked or stopped.

    The loop ends when the supervisor calls finish, when it stops calling tools,
    or when a limit steps in. Either of the first two has to get past the verify
    gate if the worker changed anything since the checks last passed.
    """
    logger.debug("agent loop start")
    session._gate_bounces = 0
    session.last_verify = None  # a result from an earlier request says nothing about this one
    turn = 0
    worked = False  # a tool has run in this request; a plain answer never sets it
    plan_reminded = False

    while True:
        # Hard stop. Without it a model that keeps re-dispatching the same step
        # would run until the budget or the user stopped it.
        if session.max_turns and turn >= session.max_turns:
            logger.warning("Agent loop hit max_turns=%d", session.max_turns)
            emit(
                EventType.STATUS,
                text=(
                    f"Stopped after {session.max_turns} turns (max_turns). "
                    "Send a message to carry on, or raise max_turns in config."
                ),
            )
            return _conclude(session, RunOutcome("max_turns", f"stopped after {session.max_turns} turns", turns=turn))

        if turn > 0 and _absorb_inbox(session):
            return _conclude(session, RunOutcome("interrupted", "reset requested", turns=turn))

        # Pick flash vs pro for this turn (tiering / escalation) before calling out.
        changed, reason = session.select_turn_model()
        if changed:
            emit(EventType.MODEL_SWITCH, model=session.model, reason=reason)

        cost = session.cost
        before = (cost.input_tokens + cost.input_cached, cost.input_cached, cost.output_tokens, cost.accrued_cost)
        try:
            content, tool_calls, reasoning = await stream_turn(session, quiet=(turn > 0))
        except BudgetExceeded as e:
            emit(EventType.SUPERVISOR_ERROR, error=str(e))
            return _conclude(session, RunOutcome("budget", str(e), turns=turn))
        except Exception as e:
            logger.exception("Agent loop turn %d failed", turn)
            emit(EventType.SUPERVISOR_ERROR, error=str(e))
            return _conclude(session, RunOutcome("error", str(e), turns=turn))

        turn += 1
        _audit_turn(session, before, content, tool_calls)

        msg: dict = {"role": "assistant", "content": content or None}
        if reasoning:
            # Kept on every turn. DeepSeek requires the reasoning of all earlier
            # turns to be sent back whenever the request carries tools, and
            # leaving history untouched is also what keeps its prompt cache warm.
            msg["reasoning_content"] = reasoning
        if tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                }
                for tc in tool_calls
            ]
        session.messages.append(msg)

        if session.interrupt_event.is_set():
            for tc in tool_calls:
                session.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "(interrupted by user)"})
            return _conclude(session, RunOutcome("interrupted", content, turns=turn))

        if not tool_calls:
            # The supervisor stopped on its own. For a plain answer that is the
            # whole story: nothing was done, so there is nothing to check, and a
            # plan or a red check left over from an earlier request is not this
            # one's business.
            if not worked:
                return _conclude(session, RunOutcome("done", content, turns=turn))

            # Stopping with steps still open is either an oversight or a
            # question for the user. One reminder sorts out which; after that
            # the run ends as blocked rather than being called done.
            unfinished = session.unfinished_steps()
            if unfinished and not plan_reminded:
                plan_reminded = True
                listed = "\n".join(f"  * {title}" for title in unfinished)
                session.messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[supervis] You stopped, but your plan still has unfinished steps:\n"
                            f"{listed}\n"
                            "Carry on with them. If you are waiting on the user, call finish with status "
                            "'blocked' and say what you need. If a step no longer applies, mark it skipped."
                        ),
                    }
                )
                continue
            if unfinished:
                return _conclude(session, RunOutcome("blocked", content, turns=turn))

            # Otherwise it is the end, unless the worker changed things and the
            # checks are red.
            verify = await _gate(session)
            if session.interrupt_event.is_set():
                return _conclude(session, RunOutcome("interrupted", content, turns=turn, verify=verify))
            if verify is None or verify.ok:
                return _conclude(session, RunOutcome("done", content, turns=turn, verify=verify))
            if session._gate_bounces >= GATE_BOUNCES:
                emit(EventType.STATUS, text="Stopping: the verify commands are still failing after repeated attempts.")
                return _conclude(session, RunOutcome("verify_failed", content, turns=turn, verify=verify))
            session._gate_bounces += 1
            session.messages.append({"role": "user", "content": f"[supervis] {_bounce_message(verify, session)}"})
            continue

        outcome: RunOutcome | None = None
        executed_ids: set[str] = set()
        for tc in tool_calls:
            if session.interrupt_event.is_set() or outcome is not None:
                break
            try:
                args = json.loads(tc["arguments"]) if tc["arguments"] else {}
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}

            try:
                if tc["name"] == "finish":
                    result, outcome = await _finish(args, session, turn)
                else:
                    result = await execute_tool(tc["name"], args, session)
                    if tc["name"] != "run_claude":  # the worker run writes its own, richer record
                        session.audit.write("tool", name=tc["name"], arguments=args, result_chars=len(str(result)))
            except Exception as e:
                logger.exception("Tool %s failed", tc["name"])
                result = f"Error executing {tc['name']}: {e}"
                emit(EventType.SUPERVISOR_ERROR, error=f"Tool '{tc['name']}' failed: {e}")
            session.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": str(result)})
            executed_ids.add(tc["id"])
            worked = True

        # Every tool call needs an answer or the next request is rejected.
        leftover = "(not run: the run had already ended)" if outcome is not None else "(interrupted by user)"
        for tc in tool_calls:
            if tc["id"] not in executed_ids:
                session.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": leftover})

        if outcome is not None:
            return _conclude(session, outcome)
        if session.interrupt_event.is_set():
            return _conclude(session, RunOutcome("interrupted", content, turns=turn))

        # Inject a one-time replan nudge when the failure streak triggered escalation.
        nudge = session.consume_nudge()
        if nudge:
            session.messages.append({"role": "user", "content": f"[supervis] {nudge}"})
            emit(EventType.STATUS, text="supervis: stepping back to re-plan after repeated failures")
        # Past the stuck cap, grinding on costs money and gets nowhere. Hand back.
        if session.consume_stuck_alert():
            emit(
                EventType.STATUS,
                text=(
                    "supervis is stuck — several attempts in a row failed the same way, so it stopped. "
                    "Send a hint about what to try instead, or /model pro to steer it yourself."
                ),
            )
            return _conclude(session, RunOutcome("stuck", "several attempts in a row failed the same way", turns=turn))

        # A single request can run dozens of turns without returning to the user,
        # so the history has to be compacted here too, not only on new input.
        await summarize_if_needed(session)
        store.save_if_enabled(session)
