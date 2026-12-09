"""The supervisor's plan, kept on screen while it works."""

from rich.text import Text
from textual.widgets import Static

_MARKS = {
    "pending": ("○", "dim"),
    "in_progress": ("▸", "bold cyan"),
    "done": ("✓", "green"),
    "skipped": ("–", "dim strike"),
}

# More steps than this and the panel shows a window around the current one.
_MAX_ROWS = 8


class PlanPanel(Static):
    """Shows the plan between the log and the status bar. Hidden until there is one."""

    DEFAULT_CSS = """
    PlanPanel {
        height: auto;
        max-height: 10;
        padding: 0 1;
        border-top: solid $surface-lighten-2;
        display: none;
    }
    PlanPanel.visible {
        display: block;
    }
    """

    def show_plan(self, plan: list[dict]) -> None:
        if not plan:
            self.update("")
            self.remove_class("visible")
            return
        self.update(render_plan(plan))
        self.add_class("visible")


def _window(plan: list[dict]) -> tuple[int, int]:
    """Which slice of a long plan to show: centred on the step in progress."""
    if len(plan) <= _MAX_ROWS:
        return 0, len(plan)
    current = next((i for i, s in enumerate(plan) if s.get("status") == "in_progress"), None)
    if current is None:
        current = next((i for i, s in enumerate(plan) if s.get("status") == "pending"), len(plan) - 1)
    start = max(0, min(current - 2, len(plan) - _MAX_ROWS))
    return start, start + _MAX_ROWS


def render_plan(plan: list[dict]) -> Text:
    done = sum(1 for s in plan if s.get("status") in ("done", "skipped"))
    text = Text()
    text.append(f"Plan {done}/{len(plan)}", style="bold")
    start, end = _window(plan)
    if start > 0:
        text.append(f"\n  … {start} earlier", style="dim")
    for step in plan[start:end]:
        mark, style = _MARKS.get(step.get("status", "pending"), _MARKS["pending"])
        text.append(f"\n  {mark} ", style=style)
        text.append(str(step.get("title", "")), style=style if step.get("status") != "pending" else "")
    if end < len(plan):
        text.append(f"\n  … {len(plan) - end} more", style="dim")
    return text
