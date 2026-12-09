"""Tests for supervis.memory — token-based compaction."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from supervis.audit import AuditLog
from supervis.events import Event, EventType, subscribe, unsubscribe
from supervis.memory import (
    COMPACTION_MARK,
    KEEP_TAIL,
    _format_messages_for_summary,
    _safe_tail_start,
    context_size,
    estimate_tokens,
    summarize_if_needed,
)
from supervis.session import Session


def _history(pairs: int) -> list:
    messages = [{"role": "system", "content": "sys"}]
    for i in range(pairs):
        messages.append({"role": "user", "content": f"msg {i}"})
        messages.append({"role": "assistant", "content": f"reply {i}"})
    return messages


def _reply(text: str = "Summary of the work", prompt_tokens: int = 4000, completion_tokens: int = 300):
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        prompt_tokens_details=SimpleNamespace(cached_tokens=0),
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))], usage=usage)


def _make_session(messages, reply=None, **kw) -> Session:
    """A session whose summarizer call returns `reply`."""
    session = Session(client=MagicMock(), **kw)
    session.messages = messages
    session.client.chat.completions.create = AsyncMock(return_value=reply or _reply())
    return session


class TestEstimates:
    def test_estimate_counts_content_reasoning_and_tool_calls(self):
        messages = [
            {"role": "user", "content": "x" * 300},
            {"role": "assistant", "content": None, "reasoning_content": "y" * 300},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]},
        ]
        assert estimate_tokens(messages) > 200
        assert estimate_tokens([]) == 0

    def test_context_size_prefers_the_measured_figure(self):
        session = _make_session(_history(5))
        assert context_size(session) == estimate_tokens(session.messages)
        session.last_prompt_tokens = 54321
        assert context_size(session) == 54321


class TestSafeTailStart:
    def test_avoids_orphan_tool_message(self):
        # tail boundary would land on a tool result, which the API rejects when
        # the assistant that called it has been summarized away
        msgs = [
            {"role": "system"},
            {"role": "user"},
            {"role": "assistant", "tool_calls": [{}]},
            {"role": "tool"},
            {"role": "tool"},
        ]
        # keep=2 → raw start is index 3 (a tool message) → walk back to the
        # assistant at 2, which carries its own tool results forward
        assert _safe_tail_start(msgs, keep=2) == 2

    def test_walks_past_a_run_of_tool_results(self):
        msgs = [
            {"role": "system"},
            {"role": "user"},
            {"role": "assistant", "tool_calls": [{}]},
            {"role": "tool"},
            {"role": "tool"},
            {"role": "tool"},
        ]
        # every candidate from 4 down is a tool message until the assistant at 2
        assert _safe_tail_start(msgs, keep=2) == 2

    def test_lands_on_user_when_safe(self):
        msgs = [{"role": "system"}] + [
            {"role": "user"},
            {"role": "assistant"},
            {"role": "user"},
            {"role": "assistant"},
        ]
        # keep=2 → start index 3 is a user message, used as-is
        assert _safe_tail_start(msgs, keep=2) == 3

    def test_no_user_returns_one(self):
        msgs = [{"role": "system"}, {"role": "assistant"}, {"role": "tool"}]
        assert _safe_tail_start(msgs, keep=1) == 1


class TestFormatting:
    def test_tool_calls_and_results_are_readable(self):
        text = _format_messages_for_summary(
            [
                {"role": "user", "content": "add a health endpoint"},
                {
                    "role": "assistant",
                    "content": "on it",
                    "reasoning_content": "private deliberation",
                    "tool_calls": [{"function": {"name": "run_claude", "arguments": '{"prompt": "add it"}'}}],
                },
                {"role": "tool", "content": "[status: done]"},
                {"role": "assistant", "content": "finished"},
            ]
        )
        assert "**User**: add a health endpoint" in text
        assert 'run_claude({"prompt": "add it"})' in text
        assert "**Tool result**: [status: done]" in text
        assert "**Supervisor**: finished" in text
        # Reasoning is the model talking to itself; it is not part of what happened.
        assert "private deliberation" not in text

    def test_a_long_tool_result_keeps_both_ends(self):
        result = "START" + "x" * 20_000 + "END"
        text = _format_messages_for_summary([{"role": "tool", "content": result}])
        assert len(text) < 5000
        assert "START" in text
        assert text.endswith("END")

    def test_an_oversized_history_drops_its_oldest_part(self):
        messages = [{"role": "user", "content": f"message {i} " + "x" * 2000} for i in range(200)]
        text = _format_messages_for_summary(messages)
        assert len(text) <= 150_000
        assert "message 199" in text
        assert "message 0 " not in text


class TestCompaction:
    @pytest.mark.asyncio
    async def test_a_small_context_is_left_alone(self):
        session = _make_session(_history(50))  # 100 messages, a few hundred tokens

        assert await summarize_if_needed(session) is False
        session.client.chat.completions.create.assert_not_awaited()
        assert len(session.messages) == 101

    @pytest.mark.asyncio
    async def test_message_count_alone_never_triggers(self):
        """Compaction throws away the prompt cache, so it waits for a real reason."""
        session = _make_session(_history(500))
        session.last_prompt_tokens = 20_000
        assert await summarize_if_needed(session) is False

    @pytest.mark.asyncio
    async def test_past_the_limit_the_history_is_compacted(self):
        session = _make_session(_history(50))
        session.last_prompt_tokens = 120_000

        assert await summarize_if_needed(session) is True

        assert len(session.messages) == 1 + 1 + KEEP_TAIL
        assert session.messages[0] == {"role": "system", "content": "sys"}
        note = session.messages[1]
        assert note["role"] == "user"
        assert note["content"].startswith(COMPACTION_MARK)
        assert "Summary of the work" in note["content"]
        assert session.messages[-1] == {"role": "assistant", "content": "reply 49"}

    @pytest.mark.asyncio
    async def test_the_measured_size_is_cleared_so_it_does_not_fire_twice(self):
        session = _make_session(_history(50))
        session.last_prompt_tokens = 120_000

        await summarize_if_needed(session)

        assert session.last_prompt_tokens == 0
        assert await summarize_if_needed(session) is False

    @pytest.mark.asyncio
    async def test_the_users_words_and_the_plan_survive_verbatim(self):
        session = _make_session(_history(50))
        session.user_requests = ["Add a /health endpoint. Do NOT touch the auth module."]
        session.set_plan([{"title": "implement endpoint", "status": "done"}, {"title": "test", "status": "pending"}])

        await summarize_if_needed(session, force=True)

        note = session.messages[1]["content"]
        assert "Add a /health endpoint. Do NOT touch the auth module." in note
        assert "[x] implement endpoint" in note
        assert "[ ] test" in note

    @pytest.mark.asyncio
    async def test_force_compacts_below_the_limit(self):
        session = _make_session(_history(50))
        assert await summarize_if_needed(session, force=True) is True

    @pytest.mark.asyncio
    async def test_too_little_history_is_not_worth_a_call_even_when_forced(self):
        session = _make_session(_history(7))  # 15 messages: 12 kept, 2 to summarize
        assert await summarize_if_needed(session, force=True) is False
        session.client.chat.completions.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_summarizer_call_is_billed(self):
        session = _make_session(_history(50), reply=_reply(prompt_tokens=10_000, completion_tokens=1_000))

        await summarize_if_needed(session, force=True)

        assert session.cost.input_tokens == 10_000
        assert session.cost.output_tokens == 1_000
        assert session.cost.session_cost() == pytest.approx(10_000 / 1e6 * 0.15 + 1_000 / 1e6 * 0.60)

    @pytest.mark.asyncio
    async def test_the_summarizer_runs_on_the_base_model_without_thinking(self):
        session = _make_session(_history(50))
        session.model = session.pro_model  # escalated at the moment, which must not matter

        await summarize_if_needed(session, force=True)

        kwargs = session.client.chat.completions.create.await_args.kwargs
        assert kwargs["model"] == "deepseek-flash"
        assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}

    @pytest.mark.asyncio
    async def test_other_providers_are_not_sent_deepseek_extensions(self):
        session = _make_session(_history(50), base_url="https://openrouter.ai/api/v1")
        await summarize_if_needed(session, force=True)
        assert session.client.chat.completions.create.await_args.kwargs["extra_body"] is None

    @pytest.mark.asyncio
    async def test_api_failure_keeps_the_history(self):
        session = _make_session(_history(50))
        session.client.chat.completions.create = AsyncMock(side_effect=Exception("API down"))

        assert await summarize_if_needed(session, force=True) is False
        assert len(session.messages) == 101

    @pytest.mark.asyncio
    async def test_an_empty_summary_keeps_the_history_but_is_still_billed(self):
        """Replacing fifty messages with nothing would be amnesia, not compaction."""
        session = _make_session(_history(50), reply=_reply(text="   "))

        assert await summarize_if_needed(session, force=True) is False
        assert len(session.messages) == 101
        assert session.cost.output_tokens == 300

    @pytest.mark.asyncio
    async def test_the_tail_never_opens_on_an_orphaned_tool_result(self):
        messages = _history(20)
        # Put a tool exchange exactly where the tail would otherwise start.
        cut = len(messages) - KEEP_TAIL
        messages[cut - 1] = {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "function": {}}]}
        messages[cut] = {"role": "tool", "tool_call_id": "t1", "content": "result"}
        session = _make_session(messages)

        await summarize_if_needed(session, force=True)

        assert session.messages[2]["role"] == "assistant"
        assert session.messages[2]["tool_calls"][0]["id"] == "t1"
        assert session.messages[3]["role"] == "tool"

    @pytest.mark.asyncio
    async def test_compaction_is_announced_and_audited(self, tmp_path):
        seen: list[Event] = []
        subscribe(seen.append)
        session = _make_session(_history(50))
        session.audit = AuditLog(tmp_path / "audit.jsonl", session.session_id)
        try:
            await summarize_if_needed(session, force=True)
        finally:
            unsubscribe(seen.append)

        assert any(e.type is EventType.SUMMARY for e in seen)
        record = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
        assert record["kind"] == "compaction"
        assert record["messages_before"] == 101
        assert record["messages_after"] == 14
