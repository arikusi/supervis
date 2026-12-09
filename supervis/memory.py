"""Conversation history management: compaction of the supervisor's context.

Compaction is driven by how large the last request actually was, in tokens. It
used to fire on a message count, which had two costs: it ran long before any
context limit was near, and every run threw away the provider's prompt cache,
whose hits are billed at a small fraction of fresh input.

Three things are deliberately not left to the summarizer, because a summary of
a summary drifts: what the user asked for is carried forward word for word, the
plan is carried forward as it stands, and the most recent messages are kept
whole.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import Session

logger = logging.getLogger(__name__)

KEEP_TAIL = 12  # most recent messages kept verbatim
_MIN_TO_SUMMARIZE = 6  # compacting fewer than this buys nothing and costs a cache
_SUMMARY_INPUT_CHARS = 150_000
_TOOL_RESULT_CHARS = 3000
_SUMMARY_MAX_TOKENS = 2000

COMPACTION_MARK = "[supervis: earlier conversation was compacted to save context]"

_SUMMARY_PROMPT = (
    "You are compacting the working memory of an engineering supervisor that drives a coding agent. "
    "Write a factual brief that lets it carry on without the original messages. Cover: what has been done "
    "(files, decisions and the reasons for them), what was tried and failed and what was learned from it, "
    "the state the work is in right now, and what was about to happen next. Keep names exact: files, "
    "commands, error messages. Do not restate the user's requests or the plan; those are kept separately. "
    "No preamble, no closing remarks."
)


def estimate_tokens(messages: list) -> int:
    """Rough size of a message list, for when the provider reports no usage.

    Three characters per token is on the pessimistic side for prose and about
    right for code and JSON, which is most of what a supervisor's history holds.
    """
    chars = 0
    for m in messages:
        chars += len(str(m.get("content") or ""))
        chars += len(str(m.get("reasoning_content") or ""))
        if m.get("tool_calls"):
            chars += len(json.dumps(m["tool_calls"]))
    return chars // 3


def context_size(session: Session) -> int:
    """Tokens in the supervisor's context: measured if we have it, estimated if not."""
    return session.last_prompt_tokens or estimate_tokens(session.messages)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 3
    return f"{text[:head]}\n[...]\n{text[-(limit - head) :]}"


def _format_messages_for_summary(messages: list) -> str:
    """Format messages as readable text for the summarizer.

    When the history is longer than the summarizer's budget, the oldest part is
    what gets dropped: it has usually been summarized before, and the recent
    part is where the current state of the work is.
    """
    parts = []
    for m in messages:
        role = m.get("role", "unknown")
        content = m.get("content", "") or ""

        if role == "assistant":
            tool_calls = m.get("tool_calls", [])
            if tool_calls:
                calls = []
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    calls.append(f"{fn.get('name', '?')}({_clip(str(fn.get('arguments', '')), 600)})")
                parts.append(f"**Supervisor** called {'; '.join(calls)}" + (f"\n{content}" if content else ""))
            elif content:
                parts.append(f"**Supervisor**: {content}")
        elif role == "tool":
            parts.append(f"**Tool result**: {_clip(content, _TOOL_RESULT_CHARS)}")
        elif role == "user":
            parts.append(f"**User**: {content}")

    text = "\n\n".join(parts)
    return text[-_SUMMARY_INPUT_CHARS:]


def _safe_tail_start(messages: list, keep: int) -> int:
    """Largest index <= len-keep that is a valid place to resume from.

    The kept tail must not open on a tool result whose assistant `tool_calls`
    got summarized away — the API rejects that with "must be a response to a
    preceding message with tool_calls". Any user or assistant message is a fine
    boundary: an assistant that made tool calls carries its results along in the
    tail behind it.
    """
    start = max(1, len(messages) - keep)
    for i in range(start, 0, -1):
        if messages[i].get("role") in ("user", "assistant"):
            return i
    return 1  # no safe split point — caller skips summarizing this round


def _compacted_note(session: Session, summary: str) -> str:
    sections = [COMPACTION_MARK]
    if session.user_requests:
        asked = "\n\n".join(f"{i}. {text}" for i, text in enumerate(session.user_requests, 1))
        sections.append(f"## What the user asked, in their own words\n{asked}")
    sections.append(f"## Summary of the work so far\n{summary}")
    if session.plan:
        sections.append(f"## Current plan\n{session.render_plan()}")
    return "\n\n".join(sections)


async def summarize_if_needed(session: Session, force: bool = False) -> bool:
    """Compact older history once the context has grown past the limit. Returns True if it did.

    Safe to call mid-agent-loop: a long single request can run dozens of turns
    without ever returning to the user, and that history has to be bounded too.
    """
    messages = session.messages
    if not force and context_size(session) < session.compact_tokens:
        return False

    tail_start = _safe_tail_start(messages, keep=KEEP_TAIL)
    if tail_start <= 1 or tail_start - 1 < _MIN_TO_SUMMARIZE:
        logger.debug("Nothing worth compacting yet (tail starts at %d)", tail_start)
        return False

    from .events import EventType, emit

    try:
        resp = await session.client.chat.completions.create(  # type: ignore[call-overload]
            model=session.base_model,
            messages=[
                {"role": "system", "content": _SUMMARY_PROMPT},
                {"role": "user", "content": _format_messages_for_summary(messages[1:tail_start])},
            ],
            max_tokens=_SUMMARY_MAX_TOKENS,
            # A summary needs no deliberation, and on a thinking model the
            # reasoning would be billed against the same output budget.
            extra_body={"thinking": {"type": "disabled"}} if session.on_deepseek else None,
        )
        summary = (resp.choices[0].message.content or "").strip()
    except Exception:
        # Losing a summary is survivable — the conversation just stays long — but
        # it used to vanish without a trace, which made context bloat unexplainable.
        logger.exception("Summarization failed; keeping full history")
        return False

    # The summarizer is a paid call like any other. It used to go unrecorded, so
    # every compaction was spend the status bar never showed.
    usage = getattr(resp, "usage", None)
    if usage is not None:
        cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
        session.cost.record(usage.prompt_tokens, usage.completion_tokens, cached, session.base_model)

    if not summary:
        logger.warning("Summarizer returned nothing; keeping full history")
        return False

    before = len(messages)
    # The note goes in as a user turn so the tail can open on either role
    # without producing two assistant messages back to back.
    session.messages = [
        messages[0],
        {"role": "user", "content": _compacted_note(session, summary)},
        *messages[tail_start:],
    ]
    # The measured size described the old history. Until the next request
    # reports a new one, fall back to the estimate rather than compact again.
    session.last_prompt_tokens = 0
    logger.debug("Compacted %d messages down to %d", before, len(session.messages))
    session.audit.write("compaction", messages_before=before, messages_after=len(session.messages))
    emit(EventType.SUMMARY)
    return True
