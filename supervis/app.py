"""Textual App for supervis TUI."""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Footer, Header, Input

from .claude import interrupt, reset_session
from .commands import dispatch, get_help
from .config import Config
from .events import Event, EventType, emit, subscribe, unsubscribe
from .queue import RESET_SENTINEL, MessageQueue
from .session import Session
from .widgets import InputBar, OutputLog, PlanPanel, StatusBar, StreamDisplay


class SupervisApp(App):
    """supervis × Claude Code TUI."""

    TITLE = "supervis"
    ALLOW_SELECT = True

    BINDINGS = [
        Binding("ctrl+z", "interrupt", "Interrupt agent", show=True),
        Binding("ctrl+q", "quit", "Quit", show=True),
    ]

    CSS = """
    #output {
        height: 1fr;
    }
    #status {
        height: 1;
        background: $surface;
        color: $text-muted;
        padding: 0 1;
    }
    #input {
        height: auto;
    }
    """

    def __init__(
        self,
        project_dir: str,
        system_prompt: str,
        config: Config | None = None,
        session: Session | None = None,
        resumed: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._project_dir = project_dir
        self._system_prompt = system_prompt
        self._user_queue = MessageQueue()
        self._agent_running = False
        self._resumed = resumed
        self._update_check = config.update_check if config else True

        # Streaming buffers. They belong here rather than in a widget: both
        # OutputLog and StreamDisplay render from them, and only the App sees both.
        self._ds_buffer = ""
        self._reasoning_buffer = ""

        # main() builds the session so that resume and headless mode share one
        # path; building it here is for callers that only have a config.
        self.session = session or Session.from_config(config or Config(), project_dir)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield OutputLog(id="output")
        yield StreamDisplay(id="stream")
        yield PlanPanel(id="plan")
        yield StatusBar(id="status")
        yield InputBar(id="input", placeholder="Describe a goal, or /help...")
        yield Footer()

    def on_mount(self) -> None:
        subscribe(self._on_event)
        log = self.query_one("#output", OutputLog)
        log.write_system(f"Project: {self._project_dir}")
        log.write_system("Ctrl+Z = interrupt agent · Ctrl+Q = quit · /help for commands")
        status = self.query_one("#status", StatusBar)
        status.model_text = self.session.model
        status.mode_text = self.session.permission_mode
        if self.session.verify_commands:
            log.write_system(f"Verify: {' · '.join(self.session.verify_commands)}")
        else:
            log.write_system("No verify commands configured. Add `verify = [...]` to .supervis/config.toml.")
        if self.session.permission_mode == "bypassPermissions":
            log.write_system("Permission mode bypassPermissions: Claude Code runs with no permission checks.")
        if self._resumed:
            self._show_resumed(log)
        self.query_one("#input", InputBar).focus()
        self.run_worker(self._run_orchestrator(), exclusive=True)
        if self._update_check:
            self.run_worker(self._check_update())

    def _show_resumed(self, log: OutputLog) -> None:
        session = self.session
        count = sum(1 for m in session.messages if m.get("role") != "system")
        log.write_system(f"Resumed session {session.session_id}: {count} messages · {session.cost_summary()}")
        if session.user_requests:
            log.write_system(f"Last request: {session.user_requests[-1][:200]}")
        last = next(
            (m.get("content") for m in reversed(session.messages) if m.get("role") == "assistant" and m.get("content")),
            None,
        )
        if last:
            log.write_supervisor_done(last)
        self.query_one("#plan", PlanPanel).show_plan(session.plan)
        self.query_one("#status", StatusBar).cost_text = session.cost_summary()

    def on_unmount(self) -> None:
        unsubscribe(self._on_event)

    # ─── Event bridge ────────────────────────────────────────────────────

    def _on_event(self, event: Event) -> None:
        """Bridge from EventBus to Textual widgets. Called from same event loop."""
        self._handle_event(event)

    def _handle_event(self, event: Event) -> None:
        """Handle events on the Textual thread."""
        log = self.query_one("#output", OutputLog)
        stream = self.query_one("#stream", StreamDisplay)
        status = self.query_one("#status", StatusBar)
        d = event.data

        match event.type:
            case EventType.SUPERVISOR_START:
                self._ds_buffer = ""
                self._reasoning_buffer = ""
                status.thinking = True
            case EventType.SUPERVISOR_THINKING:
                status.thinking = True
            case EventType.SUPERVISOR_TOKEN:
                self._ds_buffer += d.get("text", "")
                stream.show_streaming("supervis", self._ds_buffer, "cyan")
            case EventType.SUPERVISOR_REASONING:
                self._reasoning_buffer += d.get("text", "")
                stream.show_streaming("thinking", self._reasoning_buffer, "#5f87af")
            case EventType.SUPERVISOR_DONE:
                stream.clear_streaming()
                summary = d.get("cost", "")
                log.write_supervisor_done(self._ds_buffer, summary)
                self._ds_buffer = ""
                self._reasoning_buffer = ""
                status.thinking = False
                status.cost_text = summary
            case EventType.SUPERVISOR_ERROR:
                stream.clear_streaming()
                log.write_supervisor_error(d.get("error", ""))
                status.thinking = False
            case EventType.SUPERVISOR_RETRY:
                log.write_supervisor_retry(d.get("reason", "API error"), d.get("wait", 0))
            case EventType.CLAUDE_START:
                log.write_claude_start(d.get("prompt", ""), resumed=d.get("resumed", False))
                status.activity = "claude working"
            case EventType.CLAUDE_TEXT:
                log.write_claude_text(d.get("text", ""))
            case EventType.CLAUDE_TOOL:
                log.write_claude_tool(d.get("label", ""))
            case EventType.CLAUDE_QUIET:
                log.write_claude_quiet(d.get("seconds", 0), d.get("waiting_on", ""))
            case EventType.CLAUDE_DONE:
                log.write_claude_done(
                    d.get("tool_count", 0),
                    status=d.get("status", "done"),
                    summary=d.get("summary", ""),
                    tool_errors=d.get("tool_errors", 0),
                    duration=d.get("duration", 0.0),
                    already_shown=d.get("text_chars", 0),
                )
                status.activity = ""
                status.cost_text = self.session.cost_summary()
            case EventType.CLAUDE_ERROR:
                log.write_supervisor_error(d.get("error", "Claude error"))
            case EventType.TOOL_EXEC:
                log.write_tool_exec(d.get("label", ""))
            case EventType.PLAN_UPDATE:
                self.query_one("#plan", PlanPanel).show_plan(d.get("plan", []))
            case EventType.VERIFY_START:
                log.write_verify_start(d.get("commands", []))
                status.activity = "verifying"
            case EventType.VERIFY_RESULT:
                log.write_verify_result(d.get("ok", False), d.get("headline", ""), d.get("checks", []))
                status.activity = ""
            case EventType.RUN_OUTCOME:
                status.activity = ""
                status.thinking = False
                outcome = d.get("status", "")
                # These have already said so themselves, as a status line or an error.
                announced = outcome in ("max_turns", "stuck", "budget", "error", "interrupted")
                # A plain answer that ended normally is already on screen as the reply.
                plain_answer = outcome == "done" and not d.get("explicit") and not d.get("verify")
                if not announced and not plain_answer:
                    # Only finish carries a summary that has not been shown yet;
                    # otherwise the summary is the reply that was just printed.
                    summary = d.get("summary", "") if d.get("explicit") else ""
                    log.write_outcome(outcome, summary, d.get("verify", ""))
            case EventType.STATUS:
                log.write_system(d.get("text", ""))
            case EventType.INTERRUPT:
                stream.clear_streaming()
                log.write_interrupt()
                status.thinking = False
                status.activity = ""
            case EventType.QUEUE_UPDATE:
                status.queue_count = d.get("count", 0)
            case EventType.SUMMARY:
                log.write_system("Conversation history compacted.")
            case EventType.MODEL_SWITCH:
                model = d.get("model", "")
                escalated = model == self.session.pro_model and model != self.session.base_model
                status.model_text = f"{model} ↑" if escalated else model
                reason = d.get("reason", "")
                if escalated:
                    log.write_system(f"↑ escalated to {model}" + (f": {reason}" if reason else ""))
                elif reason:
                    log.write_system(f"↓ back to {model}")

    # ─── Input handling ──────────────────────────────────────────────────

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return

        input_bar = self.query_one("#input", InputBar)
        input_bar.add_to_history(text)
        event.input.clear()

        if text.lower() in {"exit", "quit", "q", "çıkış"}:
            self.exit()
            return

        log = self.query_one("#output", OutputLog)
        log.write_user(text)

        if dispatch(text, self):
            return

        self._user_queue.put_nowait(text)

        if self._agent_running:
            count = self._user_queue.qsize
            emit(EventType.QUEUE_UPDATE, count=count)
            log.write_system("Queued: supervis reads it before its next step.")

    # ─── Interrupt handling ──────────────────────────────────────────────

    def action_interrupt(self) -> None:
        if self._agent_running:
            interrupt(self.session)
            emit(EventType.INTERRUPT)
        else:
            log = self.query_one("#output", OutputLog)
            log.write_system("No agent running. Ctrl+Q to quit.")

    # ─── Slash command handlers ──────────────────────────────────────────

    def handle_reset(self) -> None:
        # A reset while a run is in flight has to stop the run first; otherwise
        # the old task keeps going and writes into the session it was just
        # cleared from.
        if self._agent_running:
            interrupt(self.session)
        reset_session(self.session)
        self.session.cost.reset()
        self._user_queue.put_nowait(RESET_SENTINEL)
        log = self.query_one("#output", OutputLog)
        log.write_system("Session reset.")
        status = self.query_one("#status", StatusBar)
        status.cost_text = ""
        self.query_one("#plan", PlanPanel).show_plan([])

    def handle_help(self) -> None:
        entries = get_help()
        log = self.query_one("#output", OutputLog)
        log.write_help(entries)

    # ─── Orchestrator ────────────────────────────────────────────────────

    async def _check_update(self) -> None:
        """Non-blocking version check on startup."""
        from .version_check import UPGRADE_HINT, check_for_update

        latest = await check_for_update()
        if latest:
            from . import __version__

            msg = f"Update available: supervis {latest} (you have {__version__}). Run: {UPGRADE_HINT}"
            emit(EventType.STATUS, text=msg)

    async def _run_orchestrator(self) -> None:
        """Main agent loop. Runs as a Textual worker."""
        from .orchestrator import orchestrate

        await orchestrate(
            message_queue=self._user_queue,
            session=self.session,
            system_prompt=self._system_prompt,
            set_agent_running=self._set_agent_running,
        )

    def _set_agent_running(self, running: bool) -> None:
        self._agent_running = running
