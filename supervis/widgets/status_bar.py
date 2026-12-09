"""Status bar showing model, permission mode, queue count, cost, and thinking state."""

from textual.reactive import reactive
from textual.widgets import Static


class StatusBar(Static):
    """Bottom status bar with reactive properties."""

    DEFAULT_CSS = """
    StatusBar {
        height: 1;
        background: $surface;
        color: $text-muted;
        padding: 0 1;
    }
    """

    queue_count: reactive[int] = reactive(0)
    thinking: reactive[bool] = reactive(False)
    cost_text: reactive[str] = reactive("")
    model_text: reactive[str] = reactive("")
    mode_text: reactive[str] = reactive("")
    activity: reactive[str] = reactive("")

    def render(self) -> str:
        line, plain = self._bar(self.cost_text)
        width = self.size.width - 2  # padding on both sides
        if 0 < width < len(plain):
            # Too narrow for everything. Token counts go first: the money is
            # what someone glancing at the bar wants to see.
            money = " · ".join(part for part in self.cost_text.split(" · ") if "$" in part or "cost unknown" in part)
            line, _ = self._bar(money)
        return line

    def _bar(self, cost_text: str) -> tuple[str, str]:
        """The bar as (markup, plain text). The plain form is only for measuring."""
        parts: list[tuple[str, str]] = []

        if self.model_text:
            parts.append((f"[bold]{self.model_text}[/]", self.model_text))

        if self.mode_text:
            # Running with no permission checks is worth a colour of its own.
            style = "bold red" if self.mode_text == "bypassPermissions" else "dim"
            parts.append((f"[{style}]{self.mode_text}[/]", self.mode_text))

        if self.activity:
            parts.append((f"[bold #e87d3e]{self.activity}[/]", self.activity))
        elif self.thinking:
            parts.append(("[bold cyan]thinking[/]", "thinking"))

        if self.queue_count > 0:
            parts.append((f"[yellow]queued: {self.queue_count}[/]", f"queued: {self.queue_count}"))

        if cost_text:
            parts.append((f"[dim]{cost_text}[/]", cost_text))

        return " · ".join(markup for markup, _ in parts), " · ".join(plain for _, plain in parts)
