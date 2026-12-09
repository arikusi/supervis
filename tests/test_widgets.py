"""Tests for the plan panel and the status bar."""

import pytest
from textual.app import App, ComposeResult

from supervis.widgets import PlanPanel, StatusBar
from supervis.widgets.plan_panel import _window, render_plan


def _steps(*statuses: str) -> list[dict]:
    return [{"title": f"step {i}", "status": status} for i, status in enumerate(statuses, 1)]


class TestRenderPlan:
    def test_header_counts_finished_steps(self):
        text = render_plan(_steps("done", "skipped", "in_progress", "pending")).plain
        assert text.splitlines()[0] == "Plan 2/4"

    def test_each_status_has_its_own_mark(self):
        lines = render_plan(_steps("done", "in_progress", "pending", "skipped")).plain.splitlines()[1:]
        assert lines == ["  ✓ step 1", "  ▸ step 2", "  ○ step 3", "  – step 4"]

    def test_an_unknown_status_renders_as_pending(self):
        assert "○ odd" in render_plan([{"title": "odd", "status": "???"}]).plain

    def test_a_long_plan_shows_a_window_around_the_current_step(self):
        plan = _steps(*["done"] * 10, "in_progress", *["pending"] * 9)
        text = render_plan(plan).plain

        assert "… 8 earlier" in text
        assert "▸ step 11" in text
        assert "… 4 more" in text
        assert "step 1\n" not in text
        assert len(text.splitlines()) == 1 + 1 + 8 + 1


class TestWindow:
    def test_a_short_plan_is_shown_whole(self):
        assert _window(_steps("done", "pending")) == (0, 2)

    def test_follows_the_step_in_progress(self):
        plan = _steps(*["done"] * 10, "in_progress", *["pending"] * 9)
        assert _window(plan) == (8, 16)

    def test_falls_back_to_the_first_pending_step(self):
        plan = _steps(*["done"] * 12, *["pending"] * 8)
        assert _window(plan) == (10, 18)

    def test_a_finished_plan_shows_its_end(self):
        assert _window(_steps(*["done"] * 20)) == (12, 20)

    def test_the_window_never_runs_off_the_start(self):
        plan = _steps("in_progress", *["pending"] * 19)
        assert _window(plan) == (0, 8)


class _Host(App):
    def compose(self) -> ComposeResult:
        yield PlanPanel(id="plan")
        yield StatusBar(id="status")


class TestPlanPanel:
    @pytest.mark.asyncio
    async def test_hidden_until_there_is_a_plan_and_hidden_again_without_one(self):
        app = _Host()
        async with app.run_test() as pilot:
            panel = app.query_one("#plan", PlanPanel)
            assert not panel.has_class("visible")

            panel.show_plan(_steps("in_progress", "pending"))
            await pilot.pause()
            assert panel.has_class("visible")

            panel.show_plan([])
            await pilot.pause()
            assert not panel.has_class("visible")


class TestStatusBar:
    def _bar(self, **fields) -> str:
        bar = StatusBar()
        for name, value in fields.items():
            setattr(bar, name, value)
        return bar.render()

    def test_empty(self):
        assert self._bar() == ""

    def test_parts_are_joined_in_order(self):
        text = self._bar(model_text="deepseek-flash", mode_text="auto", queue_count=2, cost_text="$0.01")
        assert text.index("deepseek-flash") < text.index("auto") < text.index("queued: 2") < text.index("$0.01")
        assert text.count(" · ") == 3

    def test_bypass_mode_stands_out(self):
        assert "[bold red]bypassPermissions[/]" in self._bar(mode_text="bypassPermissions")
        assert "[dim]auto[/]" in self._bar(mode_text="auto")

    def test_an_activity_takes_the_place_of_thinking(self):
        assert "thinking" in self._bar(thinking=True)
        text = self._bar(thinking=True, activity="claude working")
        assert "claude working" in text
        assert "thinking" not in text

    def test_no_queue_note_when_nothing_is_queued(self):
        assert "queued" not in self._bar(model_text="m")


class TestStatusBarWidth:
    COST = "in 13.5k  9.6k cached · out 0.8k · $0.0011 · claude ≈$0.42"

    async def _rendered(self, width: int, cost: str) -> str:
        app = _Host()
        async with app.run_test(size=(width, 24)) as pilot:
            bar = app.query_one("#status", StatusBar)
            bar.model_text = "deepseek-flash"
            bar.mode_text = "auto"
            bar.cost_text = cost
            await pilot.pause()
            return str(bar.render())

    @pytest.mark.asyncio
    async def test_a_wide_terminal_shows_everything(self):
        assert self.COST in await self._rendered(120, self.COST)

    @pytest.mark.asyncio
    async def test_a_narrow_terminal_keeps_the_money_and_drops_the_token_counts(self):
        text = await self._rendered(60, self.COST)
        assert "$0.0011 · claude ≈$0.42" in text
        assert "13.5k" not in text
        assert "deepseek-flash" in text

    @pytest.mark.asyncio
    async def test_an_unpriced_model_still_says_so_when_narrow(self):
        text = await self._rendered(50, "in 13.5k · out 0.8k · cost unknown (no rate card for this model)")
        assert "cost unknown" in text
        assert "13.5k" not in text
