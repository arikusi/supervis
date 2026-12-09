"""Scrollable output area for all agent output.

Pure rendering: every method takes what it should print. Streaming state is
coordinated by the App, which is the only place that sees both this widget and
StreamDisplay.
"""

from rich.text import Text
from textual.widgets import RichLog

from ..claude import report_preview

_CLAUDE = "#e87d3e"
_STATUS_STYLES = {"done": f"bold {_CLAUDE}", "blocked": "bold yellow", "failed": "bold red"}


class OutputLog(RichLog):
    """Main output area. Final, settled lines land here."""

    DEFAULT_CSS = """
    OutputLog {
        height: 1fr;
        border: none;
        scrollbar-size: 1 1;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(highlight=True, markup=True, wrap=True, **kwargs)

    # ─── Supervisor ──────────────────────────────────────────────────

    def write_supervisor_done(self, content: str, cost_summary: str = "") -> None:
        text = Text()
        text.append("supervis: ", style="bold cyan")
        if content:
            text.append(content, style="cyan")
        else:
            text.append("(tool calls only)", style="dim cyan")
        if cost_summary:
            text.append(f"  [{cost_summary}]", style="dim")
        self.write(text)

    def write_supervisor_error(self, error: str) -> None:
        self.write(Text(f"[error: {error}]", style="yellow"))

    def write_supervisor_retry(self, reason: str, wait: int) -> None:
        self.write(Text(f"[{reason}, retrying in {wait}s...]", style="dim yellow"))

    # ─── Claude ──────────────────────────────────────────────────────

    def write_claude_start(self, prompt_preview: str, resumed: bool = False) -> None:
        t = Text()
        t.append("┌─ Claude Code ", style=f"bold {_CLAUDE}")
        if not resumed:
            t.append("(new session) ", style=f"dim {_CLAUDE}")
        t.append(prompt_preview, style=f"dim {_CLAUDE}")
        self.write(t)

    def write_claude_text(self, text: str) -> None:
        self.write(Text(f"│ {text}", style=_CLAUDE))

    def write_claude_tool(self, label: str) -> None:
        self.write(Text(f"│ ↳ {label}", style=f"dim {_CLAUDE}"))

    def write_claude_quiet(self, seconds: int, waiting_on: str = "") -> None:
        what = f", running {waiting_on}" if waiting_on else ""
        self.write(Text(f"│ … still working ({seconds // 60}m{seconds % 60:02d}s quiet{what})", style=f"dim {_CLAUDE}"))

    def write_claude_done(
        self,
        tool_count: int,
        status: str = "done",
        summary: str = "",
        tool_errors: int = 0,
        duration: float = 0.0,
        already_shown: int = 0,
    ) -> None:
        bits = []
        if tool_count:
            failed = f", {tool_errors} failed" if tool_errors else ""
            bits.append(f"{tool_count} tool calls{failed}")
        if duration:
            bits.append(f"{duration:.0f}s")
        for line in report_preview(summary, already_shown):
            self.write(Text(f"│ {line}", style=_CLAUDE))
        t = Text()
        t.append(f"└─ {status}", style=_STATUS_STYLES.get(status, "bold red"))
        if bits:
            t.append(f" ({', '.join(bits)})", style=f"dim {_CLAUDE}")
        self.write(t)

    # ─── Goal state ──────────────────────────────────────────────────

    def write_verify_start(self, commands: list[str]) -> None:
        self.write(Text(f"verify: running {len(commands)} command(s)…", style="dim"))

    def write_verify_result(self, ok: bool, headline: str, checks: list[dict]) -> None:
        t = Text()
        t.append("verify: ", style="bold")
        t.append(headline, style="bold green" if ok else "bold red")
        for check in checks:
            if check.get("exit_code") == 0:
                t.append(f"\n  ✓ {check.get('command')}", style="green")
            elif check.get("note") == "not run":
                t.append(f"\n  – {check.get('command')} (not run)", style="dim")
            else:
                why = check.get("note") or f"exit code {check.get('exit_code')}"
                t.append(f"\n  ✗ {check.get('command')} ({why})", style="red")
        self.write(t)

    def write_outcome(self, status: str, summary: str = "", verify: str = "") -> None:
        styles = {"done": "bold green", "blocked": "bold yellow", "interrupted": "bold yellow"}
        labels = {
            "done": "✓ done",
            "blocked": "■ blocked: supervis needs you",
            "verify_failed": "✗ stopped: verify commands still failing",
            "stuck": "✗ stuck",
            "max_turns": "■ stopped at the turn limit",
            "budget": "■ stopped at the cost limit",
            "error": "✗ error",
            "interrupted": "■ interrupted",
        }
        t = Text()
        t.append(labels.get(status, status), style=styles.get(status, "bold red"))
        if verify:
            t.append(f"  (verify {verify})", style="dim")
        if summary:
            t.append(f"\n{summary}", style="cyan")
        self.write(t)

    # ─── System / misc ───────────────────────────────────────────────

    def write_system(self, text: str) -> None:
        self.write(Text(text, style="dim"))

    def write_user(self, text: str) -> None:
        self.write(Text(f"You: {text}", style="bold green"))

    def write_tool_exec(self, label: str) -> None:
        self.write(Text(f"  [{label}]", style="dim"))

    def write_interrupt(self) -> None:
        self.write(Text("[Interrupted]", style="bold yellow"))

    def write_help(self, entries: list[tuple[str, str]]) -> None:
        lines = Text()
        lines.append("Commands:\n", style="bold cyan")
        for name, desc in entries:
            lines.append(f"  /{name}", style="bold")
            lines.append(f"  — {desc}\n")
        lines.append("\n  exit", style="bold")
        lines.append("  — quit\n")
        lines.append("  Ctrl+Z", style="bold")
        lines.append("  — interrupt agent\n")
        lines.append("  Ctrl+Q", style="bold")
        lines.append("  — quit\n")
        self.write(lines)
