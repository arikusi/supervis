"""Tests for supervis.session module."""

from unittest.mock import MagicMock

import pytest

from supervis.claude import WorkerResult
from supervis.config import Config
from supervis.session import (
    ESCALATE_AFTER,
    REPEAT_THRESHOLD,
    STUCK_CAP,
    CostTracker,
    Session,
    WorkerStats,
)

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"


def _session(**kw) -> Session:
    return Session(client=MagicMock(), **kw)


def _failed(text: str = "") -> WorkerResult:
    """A run the worker itself reported as failed."""
    return WorkerResult(status="failed", text=text, structured=True)


def _done(text: str = "all good") -> WorkerResult:
    return WorkerResult(status="done", text=text, structured=True)


def _unstructured(text: str) -> WorkerResult:
    """A run that ended cleanly but gave no verdict, so only its text can be judged."""
    return WorkerResult(status="done", text=text, structured=False)


class TestCostTracker:
    def test_record_basic(self):
        ct = CostTracker()
        ct.record(1000, 500)
        assert ct.input_tokens == 1000
        assert ct.output_tokens == 500
        assert ct.input_cached == 0

    def test_record_with_cache(self):
        ct = CostTracker()
        ct.record(1000, 500, cached_tokens=300)
        assert ct.input_tokens == 700
        assert ct.input_cached == 300

    def test_record_accumulates(self):
        ct = CostTracker()
        ct.record(100, 50)
        ct.record(200, 100, cached_tokens=50)
        assert ct.input_tokens == 250
        assert ct.input_cached == 50
        assert ct.output_tokens == 150

    def test_session_cost(self):
        ct = CostTracker()
        ct.record(1_000_000, 1_000_000)  # defaults to flash rates
        assert ct.session_cost() == pytest.approx(0.15 + 0.60)

    def test_summary_format(self):
        ct = CostTracker()
        ct.record(12300, 800, cached_tokens=4100)
        summary = ct.summary()
        assert "in 12.3k" in summary
        assert "4.1k cached" in summary
        assert "out 0.8k" in summary
        assert "$" in summary

    def test_reset(self):
        ct = CostTracker()
        ct.record(1000, 500, 200)
        ct.reset()
        assert ct.input_tokens == 0
        assert ct.input_cached == 0
        assert ct.output_tokens == 0

    def test_round_trip(self):
        ct = CostTracker()
        ct.record(1000, 500, 200)
        restored = CostTracker.from_dict({**ct.to_dict(), "a_field_from_the_future": 1})
        assert restored == ct


class TestCostTrackerModels:
    def test_flash_vs_pro_rates(self):
        flash = CostTracker()
        flash.record(1_000_000, 1_000_000, model=FLASH)
        pro = CostTracker()
        pro.record(1_000_000, 1_000_000, model=PRO)
        assert pro.session_cost() > flash.session_cost()
        assert pro.session_cost() == pytest.approx(0.66 + 1.98)

    def test_mixed_tiers_accrue_separately(self):
        ct = CostTracker()
        ct.record(1_000_000, 0, model=FLASH)
        ct.record(1_000_000, 0, model=PRO)
        assert ct.session_cost() == pytest.approx(0.15 + 0.66)
        # token counters aggregate regardless of tier
        assert ct.input_tokens == 2_000_000

    def test_unknown_model_is_counted_but_not_priced(self):
        """Rates for one provider must never be applied to another's model."""
        ct = CostTracker()
        ct.record(1_000_000, 0, model="some-future-model")
        assert ct.session_cost() == 0.0
        assert ct.input_tokens == 1_000_000
        assert not ct.fully_priced

    def test_cached_tokens_priced_lower(self):
        ct = CostTracker()
        ct.record(1_000_000, 0, cached_tokens=1_000_000, model=FLASH)
        assert ct.session_cost() == pytest.approx(0.003)


class TestWorkerStats:
    def test_records_runs(self):
        stats = WorkerStats()
        stats.record(WorkerResult(cost_usd=0.12, num_turns=4, tool_calls=9, duration_s=30.0))
        stats.record(WorkerResult(cost_usd=0.08, num_turns=2, tool_calls=1, duration_s=10.0))

        assert stats.runs == 2
        assert stats.cost_usd == pytest.approx(0.20)
        assert stats.turns == 6
        assert stats.tool_calls == 10
        assert stats.seconds == 40.0

    def test_summary_is_empty_until_the_worker_has_run(self):
        stats = WorkerStats()
        assert stats.summary() == ""
        stats.record(WorkerResult(cost_usd=1.234))
        assert stats.summary() == "claude ≈$1.23"

    def test_round_trip(self):
        stats = WorkerStats(runs=3, cost_usd=0.5, turns=7, tool_calls=12, seconds=90.0)
        assert WorkerStats.from_dict(stats.to_dict()) == stats


class TestSession:
    def test_creation(self):
        session = _session()
        assert session.model == FLASH
        assert session.thinking is True
        assert session.claude_session_id is None
        assert session.permission_mode == "auto"
        assert session.max_cost is None
        assert len(session.session_id) == 12

    def test_session_ids_are_unique(self):
        assert _session().session_id != _session().session_id

    def test_reset(self):
        session = _session()
        session.messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        session.cost.record(1000, 500)
        session.claude_session_id = "abc"
        session.claude_cost_seen = 0.4
        session.plan = [{"title": "a", "status": "pending"}]
        session.user_requests = ["hi"]
        session.dirty = True
        session.baseline_ref = "deadbeef"
        session.baseline_untracked = ["notes.txt"]
        session.worker.record(WorkerResult(cost_usd=1.0))
        old_id = session.session_id

        session.reset()

        assert session.session_id != old_id, "the conversation that was left keeps its own saved file"
        assert len(session.messages) == 1
        assert session.messages[0]["role"] == "system"
        assert session.cost.input_tokens == 0
        assert session.claude_session_id is None
        assert session.claude_cost_seen == 0.0
        assert session.plan == []
        assert session.user_requests == []
        assert session.dirty is False
        assert session.baseline_ref is None
        assert session.baseline_untracked == []
        assert session.worker.runs == 0

    def test_reset_empty_messages(self):
        session = _session()
        session.messages = []
        session.reset()
        assert session.messages == []

    def test_check_budget_no_limit(self):
        ok, msg = _session().check_budget()
        assert ok is True
        assert msg == ""

    def test_check_budget_under(self):
        session = _session(max_cost=1.0)
        session.cost.record(100_000, 50_000)  # very small cost
        ok, msg = session.check_budget()
        assert ok is True
        assert msg == ""

    def test_check_budget_warning(self):
        session = _session(max_cost=0.001)
        session.cost.record(3000, 700)  # $0.00087, 87% of the tiny budget
        ok, msg = session.check_budget()
        assert ok is True
        assert "Budget warning" in msg

    def test_check_budget_exceeded(self):
        session = _session(max_cost=0.0001)
        session.cost.record(1_000_000, 500_000)  # definitely over
        ok, msg = session.check_budget()
        assert ok is False
        assert "exceeded" in msg.lower()

    def test_on_deepseek_goes_by_the_endpoint(self):
        assert _session().on_deepseek is True
        assert _session(base_url="https://openrouter.ai/api/v1").on_deepseek is False

    def test_cost_summary_adds_the_worker_once_it_has_run(self):
        session = _session()
        assert "claude" not in session.cost_summary()
        session.worker.record(WorkerResult(cost_usd=0.5))
        assert session.cost_summary().endswith("claude ≈$0.50")

    def test_fresh_worker_forgets_the_conversation(self):
        session = _session()
        session.claude_session_id = "abc"
        session.claude_cost_seen = 0.3
        session.fresh_worker()
        assert session.claude_session_id is None
        assert session.claude_cost_seen == 0.0


class TestUserMessages:
    def test_message_is_appended_and_kept_verbatim(self):
        session = _session()
        session.add_user_message("add a /health endpoint")
        assert session.messages[-1] == {"role": "user", "content": "add a /health endpoint"}
        assert session.user_requests == ["add a /health endpoint"]

    def test_the_first_request_survives_when_the_list_is_trimmed(self):
        session = _session()
        for i in range(25):
            session.add_user_message(f"request {i}")

        assert len(session.user_requests) == 10
        assert session.user_requests[0] == "request 0"
        assert session.user_requests[-1] == "request 24"

    def test_a_huge_paste_is_clipped_in_the_kept_copy_only(self):
        session = _session()
        session.add_user_message("x" * 10_000)
        assert len(session.user_requests[0]) == 4000
        assert len(session.messages[-1]["content"]) == 10_000


class TestPlan:
    def test_set_and_render(self):
        session = _session()
        error = session.set_plan(
            [
                {"title": "explore", "status": "done"},
                {"title": " implement ", "status": "in_progress"},
                {"title": "write tests", "status": "pending"},
                {"title": "update docs", "status": "skipped"},
            ]
        )
        assert error is None
        assert session.render_plan() == "[x] explore\n[>] implement\n[ ] write tests\n[-] update docs"
        assert session.unfinished_steps() == ["implement", "write tests"]
        assert session.plan_progress() == (2, 4)

    def test_status_defaults_to_pending(self):
        session = _session()
        assert session.set_plan([{"title": "a"}]) is None
        assert session.plan == [{"title": "a", "status": "pending"}]

    def test_a_bad_step_leaves_the_old_plan_alone(self):
        session = _session()
        session.set_plan([{"title": "keep me", "status": "pending"}])

        assert "needs a title" in session.set_plan([{"title": "  ", "status": "pending"}])
        assert "unknown status" in session.set_plan([{"title": "a", "status": "finished"}])
        assert "needs a title" in session.set_plan(["not a dict"])
        assert session.plan == [{"title": "keep me", "status": "pending"}]

    def test_no_plan(self):
        session = _session()
        assert session.render_plan() == "(no plan)"
        assert session.unfinished_steps() == []
        assert session.plan_progress() == (0, 0)


class TestEscalation:
    def test_base_by_default(self):
        s = _session()
        s.select_turn_model()
        assert s.model == s.base_model
        assert s.escalated is False

    def test_failures_escalate_to_pro(self):
        s = _session()
        for _ in range(ESCALATE_AFTER):
            s.note_worker_result("do the thing", _failed())
        changed, reason = s.select_turn_model()
        assert s.model == s.pro_model
        assert s.escalated is True
        assert changed is True
        assert "failed" in reason

    def test_success_resets_and_deescalates(self):
        s = _session()
        for i in range(ESCALATE_AFTER):
            s.note_worker_result(f"attempt {i}", _failed())
        s.select_turn_model()
        assert s.escalated is True
        s.note_worker_result("now a different step", _done())
        s.select_turn_model()
        assert s.model == s.base_model

    def test_nudge_queued_once_on_escalation(self):
        s = _session()
        for _ in range(ESCALATE_AFTER):
            s.note_worker_result("x", _failed())
        nudge = s.consume_nudge()
        assert nudge and "root cause" in nudge
        assert s.consume_nudge() is None  # only once

    def test_repeat_detector_counts_as_failure(self):
        s = _session()
        for _ in range(REPEAT_THRESHOLD):
            s.note_worker_result("identical prompt", _done())
        assert s._failures >= 1

    def test_stuck_alert_after_cap(self):
        s = _session()
        for _ in range(STUCK_CAP):
            s.note_worker_result("x", _failed())
        assert s.consume_stuck_alert() is True
        assert s.consume_stuck_alert() is False

    def test_request_escalation_one_shot(self):
        s = _session()
        s.request_escalation()
        s.select_turn_model()
        assert s.escalated is True
        # next turn drops back (one-shot, no failures)
        s.select_turn_model()
        assert s.model == s.base_model

    def test_pinned_ignores_auto(self):
        s = _session()
        s.pin_model(PRO, True)
        for _ in range(ESCALATE_AFTER + 3):
            s.note_worker_result("x", _failed())
        s.select_turn_model()
        assert s.model == PRO  # stays where the user pinned it
        s.unpin()
        assert s.pinned is False

    def test_pinning_a_model_keeps_the_worker_conversation(self):
        """Changing which model supervises has nothing to do with what Claude Code remembers."""
        s = _session()
        s.claude_session_id = "abc"
        s.pin_model(PRO, True)
        assert s.claude_session_id == "abc"

    def test_auto_off_never_escalates(self):
        s = _session(auto_escalate=False)
        for _ in range(ESCALATE_AFTER + 2):
            s.note_worker_result("x", _failed())
        s.select_turn_model()
        assert s.model == s.base_model

    def test_a_red_verify_counts_as_a_failed_attempt(self):
        s = _session()
        for _ in range(ESCALATE_AFTER):
            s.note_verify_failure()
        s.select_turn_model()
        assert s.escalated is True


class TestVerdicts:
    """Whether a run failed is read from structure first, text only as a last resort."""

    def test_a_structured_done_is_trusted_even_if_the_text_mentions_failures(self):
        s = _session()
        s.note_worker_result("fix it", _done("Earlier the build failed and tests failed; both are fixed now."))
        assert s._failures == 0

    def test_a_structured_failure_counts_whatever_the_text_says(self):
        s = _session()
        s.note_worker_result("fix it", _failed("Everything looks great!"))
        assert s._failures == 1

    def test_every_non_ok_status_is_a_failure(self):
        for status in ("blocked", "failed", "error", "timeout"):
            s = _session()
            s.note_worker_result("x", WorkerResult(status=status, structured=True))
            assert s._failures == 1, status

    def test_without_a_verdict_the_text_markers_decide(self):
        s = _session()
        s.note_worker_result("a", _unstructured("Traceback (most recent call last): boom"))
        assert s._failures == 1
        s.note_worker_result("b", _unstructured("Done, build is clean."))
        assert s._failures == 0

    def test_the_tree_is_dirty_only_when_the_run_changed_it(self):
        s = _session()
        s.note_worker_result("look around", _done(), changed=False)
        assert s.dirty is False
        s.note_worker_result("now edit", _done(), changed=True)
        assert s.dirty is True

    def test_an_unchanged_run_does_not_clean_a_dirty_tree(self):
        s = _session()
        s.dirty = True
        s.note_worker_result("look around", _done(), changed=False)
        assert s.dirty is True

    def test_worker_stats_accumulate(self):
        s = _session()
        s.note_worker_result("a", WorkerResult(cost_usd=0.1, tool_calls=3, structured=True))
        s.note_worker_result("b", WorkerResult(cost_usd=0.2, tool_calls=2, structured=True))
        assert s.worker.runs == 2
        assert s.worker.cost_usd == pytest.approx(0.3)
        assert s.worker.tool_calls == 5


class TestStuckCap:
    def test_alert_fires_once_and_resets_the_counters(self):
        session = _session()
        for _ in range(STUCK_CAP):
            session.note_worker_result("fix the build", _failed())

        assert session.consume_stuck_alert() is True
        assert session.consume_stuck_alert() is False, "the alert must not repeat"
        assert session._failures == 0, "counters restart so the next failure does not re-trip instantly"

    def test_alert_queues_the_next_turn_on_pro(self):
        """Whatever the user comes back with is answering a problem flash lost to."""
        session = _session()
        for _ in range(STUCK_CAP):
            session.note_worker_result("fix the build", _failed())
        session.consume_stuck_alert()

        changed, _ = session.select_turn_model()
        assert changed is True
        assert session.model == session.pro_model

    def test_a_pinned_model_is_not_overridden_by_the_alert(self):
        session = _session()
        session.pin_model(FLASH, thinking=False)
        for _ in range(STUCK_CAP):
            session.note_worker_result("fix the build", _failed())
        session.consume_stuck_alert()

        session.select_turn_model()
        assert session.model == FLASH, "a pin is the user's call and outranks escalation"

    def test_a_success_clears_the_failure_streak(self):
        session = _session()
        for i in range(STUCK_CAP - 1):
            session.note_worker_result(f"attempt {i}", _failed())
        session.note_worker_result("different step", _done("All 40 tests pass. Build is clean."))

        assert session._failures == 0
        assert session.consume_stuck_alert() is False

    def test_the_same_prompt_repeating_counts_as_stuck_even_when_it_reports_success(self):
        """Re-dispatching an identical step is a loop, whatever the worker says."""
        session = _session()
        for _ in range(REPEAT_THRESHOLD):
            session.note_worker_result("run the tests", _done("All tests pass."))

        assert session._failures > 0

    def test_varied_successful_prompts_never_look_stuck(self):
        session = _session()
        for i in range(10):
            session.note_worker_result(f"step {i}", _done())

        assert session._failures == 0
        assert session.consume_stuck_alert() is False


class TestFromConfig:
    def test_settings_carry_over(self):
        config = Config(
            api_key="sk-test",
            permission_mode="acceptEdits",
            worker_model="opus",
            worker_effort="high",
            worker_report=False,
            verify=["make test"],
            verify_timeout=60,
            max_cost=2.5,
            max_turns=7,
            compact_tokens=50_000,
            persist=True,
            audit=False,
        )
        session = Session.from_config(config, "/proj")

        assert session.project_dir == "/proj"
        assert session.permission_mode == "acceptEdits"
        assert session.worker_model == "opus"
        assert session.worker_effort == "high"
        assert session.worker_report is False
        assert session.verify_commands == ["make test"]
        assert session.verify_timeout == 60
        assert session.max_cost == 2.5
        assert session.max_turns == 7
        assert session.compact_tokens == 50_000
        assert session.persist is True
        assert session.audit.enabled is False
        assert str(session.client.base_url).startswith("https://api.deepseek.com")
        # stream_turn retries with its own backoff; the SDK must not stack another layer on top.
        assert session.client.max_retries == 0

    def test_verify_commands_are_copied_not_shared(self):
        config = Config(api_key="sk-test", verify=["make test"], audit=False)
        session = Session.from_config(config)
        session.verify_commands.append("make lint")
        assert config.verify == ["make test"]

    def test_audit_log_is_named_after_the_session(self):
        session = Session.from_config(Config(api_key="sk-test", audit=True))
        assert session.audit.enabled is True
        assert session.audit.path.name == f"{session.session_id}.jsonl"


class TestPersistence:
    def _worked_session(self) -> Session:
        session = _session(project_dir="/proj")
        session.messages = [{"role": "system", "content": "old prompt"}]
        session.add_user_message("add a /health endpoint\nand test it")
        session.messages.append({"role": "assistant", "content": "on it"})
        session.set_plan([{"title": "implement", "status": "done"}, {"title": "test", "status": "pending"}])
        session.cost.record(1000, 200, 300)
        session.worker.record(WorkerResult(cost_usd=0.4, tool_calls=5))
        session.claude_session_id = "claude-abc"
        session.claude_cost_seen = 0.4
        session.baseline_ref = "deadbeef"
        session.baseline_untracked = ["scratch.txt"]
        session.dirty = True
        return session

    def test_to_dict_has_no_client_and_no_credentials(self):
        data = self._worked_session().to_dict()

        assert "client" not in data
        assert "api_key" not in str(data)
        assert data["version"] == 1
        assert data["title"] == "add a /health endpoint and test it"
        assert data["project_dir"] == "/proj"

    def test_restore_brings_the_work_back(self):
        original = self._worked_session()
        fresh = _session(project_dir="/proj")

        fresh.restore(original.to_dict(), system_prompt="new prompt")

        assert fresh.session_id == original.session_id
        assert fresh.messages[0] == {"role": "system", "content": "new prompt"}
        assert fresh.messages[1:] == original.messages[1:]
        assert fresh.plan == original.plan
        assert fresh.user_requests == original.user_requests
        assert fresh.cost == original.cost
        assert fresh.worker == original.worker
        assert fresh.claude_session_id == "claude-abc"
        assert fresh.claude_cost_seen == 0.4
        assert fresh.baseline_ref == "deadbeef"
        assert fresh.baseline_untracked == ["scratch.txt"]
        assert fresh.dirty is True

    def test_restore_keeps_the_current_settings(self):
        """A resumed session runs with today's config, not the one it was saved under."""
        fresh = _session(permission_mode="acceptEdits", max_turns=9)
        fresh.restore(self._worked_session().to_dict())
        assert fresh.permission_mode == "acceptEdits"
        assert fresh.max_turns == 9

    def test_restore_adds_a_system_prompt_when_the_save_had_none(self):
        data = self._worked_session().to_dict()
        data["messages"] = data["messages"][1:]
        fresh = _session()
        fresh.restore(data, system_prompt="prompt")
        assert fresh.messages[0] == {"role": "system", "content": "prompt"}
        assert fresh.messages[1]["role"] == "user"

    def test_restore_tolerates_a_sparse_save(self):
        fresh = _session()
        fresh.restore({"session_id": "abc123"})
        assert fresh.session_id == "abc123"
        assert fresh.messages == []
        assert fresh.plan == []
        assert fresh.claude_session_id is None

    def test_restore_points_the_audit_log_at_the_restored_session(self):
        fresh = Session.from_config(Config(api_key="sk-test", audit=True))
        fresh.restore({"session_id": "abc123"})
        assert fresh.audit.path.name == "abc123.jsonl"
