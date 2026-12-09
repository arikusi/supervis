"""Session state container. Replaces module-level globals across the codebase."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from openai import AsyncOpenAI

from .audit import AuditLog
from .defaults import DEFAULT_BASE_URL, DEFAULT_MODEL, DEFAULT_PERMISSION_MODE, DEFAULT_PRO_MODEL
from .pricing import price_for

if TYPE_CHECKING:
    from .claude import WorkerResult
    from .config import Config
    from .queue import MessageQueue
    from .verify import VerifyResult

# Auto-escalation tuning
ESCALATE_AFTER = 2  # consecutive unproductive run_claude results before escalating to pro
REPEAT_THRESHOLD = 3  # identical run_claude prompt sent this many times = stuck
STUCK_CAP = 5  # past this many failures, surface to the user

# How many times one run may be sent back to work because the verify commands
# came out red. Past this the run stops and reports the failure, rather than
# grinding against a check it evidently cannot satisfy.
GATE_BOUNCES = 3

PLAN_STATUSES = ("pending", "in_progress", "done", "skipped")

# Verbatim user requests carried through compaction: how many, and how much of each.
_REQUESTS_KEPT = 10
_REQUEST_CHARS = 4000

# Substrings that mark a run_claude result as unproductive. Only consulted when
# the worker gave no structured verdict (worker_report off, or the run died
# before reporting). Kept deliberately strong so ordinary output that merely
# mentions "error" doesn't trip escalation.
_FAILURE_MARKERS = (
    "(no output)",
    "timed out",
    "traceback (most recent call last)",
    "build failed",
    "tests failed",
    "test failed",
    "compilation failed",
    "command not found",
    "no such file or directory",
    "fatal:",
    "segmentation fault",
)


@dataclass
class CostTracker:
    """Token and cost tracking for a single session.

    Dollars are accrued at record() time using each model's own rate, so a session
    that mixes flash and pro tokens (tiering) is billed correctly per tier.
    """

    input_tokens: int = 0
    input_cached: int = 0
    output_tokens: int = 0
    accrued_cost: float = 0.0
    unpriced_tokens: int = 0  # tokens from models with no known rate card

    def record(
        self,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        model: str = DEFAULT_MODEL,
    ) -> None:
        miss = input_tokens - cached_tokens
        self.input_tokens += miss
        self.input_cached += cached_tokens
        self.output_tokens += output_tokens

        rates = price_for(model)
        if rates is None:
            # Pointed at an endpoint we have no rates for. Count the tokens, but
            # do not invent a dollar figure — a wrong number is worse than none.
            self.unpriced_tokens += input_tokens + output_tokens
            return

        p_miss, p_cached, p_out = rates
        self.accrued_cost += (
            miss / 1_000_000 * p_miss + cached_tokens / 1_000_000 * p_cached + output_tokens / 1_000_000 * p_out
        )

    def session_cost(self) -> float:
        return self.accrued_cost

    @property
    def fully_priced(self) -> bool:
        return self.unpriced_tokens == 0

    def summary(self) -> str:
        total_in = self.input_tokens + self.input_cached
        cached = self.input_cached
        out = self.output_tokens

        cached_note = f"  {cached / 1000:.1f}k cached" if cached else ""
        counts = f"in {total_in / 1000:.1f}k{cached_note} · out {out / 1000:.1f}k"

        if self.fully_priced:
            return f"{counts} · ${self.session_cost():.4f}"
        if self.accrued_cost:
            # Some turns were priced and some weren't, so the total is a floor.
            return f"{counts} · ${self.session_cost():.4f}+ (some models unpriced)"
        return f"{counts} · cost unknown (no rate card for this model)"

    def reset(self) -> None:
        self.input_tokens = self.input_cached = self.output_tokens = 0
        self.accrued_cost = 0.0
        self.unpriced_tokens = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CostTracker:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class WorkerStats:
    """What Claude Code has done and cost so far in this session.

    cost_usd is Claude Code's own figure, at API list price. On a subscription
    nobody is billed that amount, so it is shown as an estimate and kept apart
    from the supervisor's real API spend.
    """

    runs: int = 0
    cost_usd: float = 0.0
    turns: int = 0
    tool_calls: int = 0
    seconds: float = 0.0

    def record(self, result: WorkerResult) -> None:
        self.runs += 1
        self.cost_usd += result.cost_usd
        self.turns += result.num_turns
        self.tool_calls += result.tool_calls
        self.seconds += result.duration_s

    def summary(self) -> str:
        if not self.runs:
            return ""
        return f"claude ≈${self.cost_usd:.2f}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkerStats:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Session:
    """All mutable state for one supervisor session."""

    client: AsyncOpenAI
    messages: list = field(default_factory=list)
    cost: CostTracker = field(default_factory=CostTracker)
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
    claude_proc: asyncio.subprocess.Process | None = None

    # Identity. session_id names the files this session is saved and audited under.
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    project_dir: str = ""
    created_at: float = field(default_factory=time.time)

    # Worker (Claude Code). claude_session_id is the worker conversation we own:
    # None means the next run starts a fresh one. Resuming by explicit id, not
    # `--continue`, is what keeps supervis from picking up some other Claude Code
    # session the user happened to open in the same directory.
    claude_session_id: str | None = None
    claude_cost_seen: float = 0.0  # cumulative cost Claude Code has reported for that conversation
    claude_version: tuple | None = None  # installed CLI version, set at startup
    permission_mode: str = DEFAULT_PERMISSION_MODE
    worker_model: str = ""
    worker_effort: str = ""
    worker_report: bool = True
    worker: WorkerStats = field(default_factory=WorkerStats)

    # Goal state. The plan is the supervisor's own checklist; it is shown in the
    # TUI, saved with the session, and re-injected after compaction so it cannot
    # be summarized away.
    plan: list = field(default_factory=list)
    # What the user actually asked for, word for word. Summaries drift; these do
    # not, so compaction carries them forward instead of paraphrasing them.
    user_requests: list = field(default_factory=list)
    verify_commands: list = field(default_factory=list)
    verify_timeout: int = 900
    dirty: bool = False  # the worker has run since the last green verify
    # The most recent verify result of the current run. When the supervisor runs
    # the checks itself and nothing changes afterwards, this is what the run's
    # outcome reports, instead of running the same commands a second time.
    last_verify: VerifyResult | None = None
    _gate_bounces: int = 0
    # Commit the working tree was at before the worker first touched it, so the
    # supervisor can ask for "everything that changed in this session".
    baseline_ref: str | None = None
    baseline_untracked: list = field(default_factory=list)  # untracked files that were already there

    # Whether this session is written to disk after each turn.
    persist: bool = False

    # Messages the user typed while a run was in flight. The agent loop drains
    # this between turns, so steering lands mid-task instead of after it.
    inbox: MessageQueue | None = None

    audit: AuditLog = field(default_factory=AuditLog)

    # Active model for the current turn (derived by select_turn_model).
    model: str = DEFAULT_MODEL
    thinking: bool = True
    show_reasoning: bool = False

    # Tiering: cheap driver (base) + frontier model for hard moments (pro).
    base_model: str = DEFAULT_MODEL
    base_thinking: bool = True
    pro_model: str = DEFAULT_PRO_MODEL
    pro_thinking: bool = True
    reasoning_effort: str = "high"  # base-tier turns
    pro_reasoning_effort: str = "max"  # escalated turns: the whole point is to think harder

    # Escalation control
    auto_escalate: bool = True
    pinned: bool = False  # user pinned a model via /model; disables auto-tiering
    _pinned_model: str = ""
    _pinned_thinking: bool = True
    _escalate_next: bool = False  # one-shot: run the next turn on pro
    _failures: int = 0  # consecutive unproductive run_claude results
    _recent_prompts: list = field(default_factory=list)
    _pending_nudge: str | None = None
    _stuck_alert: bool = False

    # Limits
    max_cost: float | None = None
    max_turns: int = 50  # tool-calling turns per user message; 0 disables the cap
    shell_timeout: int = 15
    claude_timeout: int = 1800  # silence allowed while one of the worker's tools is running
    claude_idle_timeout: int = 600  # silence allowed while the worker should be generating
    truncation_limit: int = 16000

    # Context. Compaction is driven by the size of the last request, not by a
    # message count: every compaction throws away the provider's prompt cache,
    # and cached input is far cheaper than fresh input.
    compact_tokens: int = 100_000
    last_prompt_tokens: int = 0

    # Provider endpoint, kept for display only — the client is already built.
    base_url: str = DEFAULT_BASE_URL

    # Tracking
    start_time: float = field(default_factory=time.time)

    def reset(self) -> None:
        """Start a new conversation. Keeps client, config, and model preference.

        The session gets a new id, so the one that was just left stays on disk
        under its own name and can still be resumed.
        """
        self.session_id = uuid.uuid4().hex[:12]
        self.created_at = time.time()
        if self.audit.enabled:
            self.audit = AuditLog.for_session(self.session_id)
        self.messages = [self.messages[0]] if self.messages else []
        self.cost.reset()
        self.worker = WorkerStats()
        self.fresh_worker()
        self.baseline_ref = None
        self.baseline_untracked = []
        self.plan = []
        self.user_requests = []
        self.dirty = False
        self.last_verify = None
        self._gate_bounces = 0
        self.last_prompt_tokens = 0
        self._failures = 0
        self._escalate_next = False
        self._recent_prompts = []
        self._pending_nudge = None
        self._stuck_alert = False

    def check_budget(self) -> tuple[bool, str]:
        """Check cost against max_cost. Returns (ok_to_proceed, warning_or_empty)."""
        if self.max_cost is None:
            return True, ""

        current = self.cost.session_cost()
        ratio = current / self.max_cost

        if ratio >= 1.0:
            return False, f"Budget exceeded: ${current:.4f} / ${self.max_cost:.2f}"
        if ratio >= 0.8:
            return True, f"Budget warning: ${current:.4f} / ${self.max_cost:.2f} ({ratio:.0%})"
        return True, ""

    # ─── Model tiering ───────────────────────────────────────────────────────

    @property
    def escalated(self) -> bool:
        """True when the active model is the pro tier."""
        return self.model == self.pro_model

    def pin_model(self, model: str, thinking: bool) -> None:
        """Pin a model chosen by the user via /model. Disables auto-tiering."""
        self.pinned = True
        self._pinned_model = model
        self._pinned_thinking = thinking
        self.model = model
        self.thinking = thinking

    def unpin(self) -> None:
        """Return to automatic tiering (flash base, pro on escalation)."""
        self.pinned = False
        self._escalate_next = False
        self._failures = 0

    def request_escalation(self) -> None:
        """Run the next supervisor turn on pro (model-requested, one-shot)."""
        self._escalate_next = True

    def select_turn_model(self) -> tuple[bool, str]:
        """Pick the model for the upcoming supervisor turn.

        Returns (changed, reason) where changed is True if the active model id
        differs from the previous turn, so the caller can announce the switch.
        """
        prev = self.model
        reason = ""

        if self.pinned:
            target_model, target_thinking = self._pinned_model, self._pinned_thinking
        elif self.auto_escalate and (self._escalate_next or self._failures >= ESCALATE_AFTER):
            target_model, target_thinking = self.pro_model, self.pro_thinking
            reason = "requested" if self._escalate_next else f"{self._failures} failed attempts"
        else:
            target_model, target_thinking = self.base_model, self.base_thinking

        self._escalate_next = False  # one-shot, consumed
        self.model = target_model
        self.thinking = target_thinking

        changed = target_model != prev
        if changed and not reason and target_model == self.base_model:
            reason = "back to base"
        return changed, reason

    def note_worker_result(self, prompt: str, result: WorkerResult, changed: bool = True) -> None:
        """Record a run_claude outcome and update escalation counters.

        `changed` says whether the working tree is different after the run. Only
        then is there something new for the verify commands to check; a step
        that only read code leaves a green tree green.

        The verdict comes from structured signals: the result event's error flag,
        the worker's own report, a timeout. Only a run that produced none of
        those falls back to scanning the text for failure markers. A repeated
        identical prompt also counts as "stuck". When the failure streak crosses
        ESCALATE_AFTER, a one-time self-correction nudge is queued (read via
        consume_nudge); STUCK_CAP queues a user alert.
        """
        self.worker.record(result)
        if changed:
            self.dirty = True

        if result.structured:
            failed = not result.ok
        else:
            text = result.text.lower()
            failed = (not result.ok) or any(m in text for m in _FAILURE_MARKERS)
        self._note_attempt(prompt, failed)

    def note_verify_failure(self) -> None:
        """A red verify is an unproductive attempt like any other."""
        self._note_attempt("", True)

    def _note_attempt(self, prompt: str, failed: bool) -> None:
        repeating = False
        if prompt:
            prefix = " ".join(prompt.split())[:80].lower()
            self._recent_prompts.append(prefix)
            self._recent_prompts = self._recent_prompts[-REPEAT_THRESHOLD:]
            repeating = len(self._recent_prompts) == REPEAT_THRESHOLD and len(set(self._recent_prompts)) == 1

        if failed or repeating:
            self._failures += 1
            if self._failures == ESCALATE_AFTER and self.auto_escalate and not self.pinned:
                self._pending_nudge = (
                    f"The last {self._failures} attempts didn't make progress "
                    "(errors, timeouts, red checks, or the same step repeating). Stop repeating the same "
                    "approach. Step back, diagnose the root cause first, then form a corrected "
                    f"plan before the next run_claude. You are now on {self.pro_model} — think carefully."
                )
            if self._failures >= STUCK_CAP:
                self._stuck_alert = True
        else:
            self._failures = 0

    def consume_nudge(self) -> str | None:
        """Return a queued self-correction nudge once, then clear it."""
        nudge, self._pending_nudge = self._pending_nudge, None
        return nudge

    def consume_stuck_alert(self) -> bool:
        """Return True once when the session has crossed the stuck cap.

        Surfacing the alert ends the current run, so the counters start over —
        otherwise the very next failure would trip the cap again immediately.
        The next turn is queued on pro: whatever the user comes back with is
        answering a problem that already beat the cheap model five times.
        """
        alert, self._stuck_alert = self._stuck_alert, False
        if alert:
            self._failures = 0
            self._recent_prompts = []
            if self.auto_escalate and not self.pinned:
                self._escalate_next = True
        return alert

    # ─── Conversation ────────────────────────────────────────────────────────

    @property
    def on_deepseek(self) -> bool:
        """True when the endpoint is DeepSeek's own API.

        Decides whether DeepSeek's request extensions (the thinking switch, the
        effort level) are sent. It goes by the endpoint, not the model name: the
        same model id behind another provider's gateway does not take them.
        """
        return "deepseek.com" in self.base_url

    def add_user_message(self, text: str) -> None:
        """Append something the user said, and keep it verbatim for compaction."""
        self.messages.append({"role": "user", "content": text})
        self.user_requests.append(text[:_REQUEST_CHARS])
        if len(self.user_requests) > _REQUESTS_KEPT:
            # The first request frames the whole session; after that the recent
            # ones matter most.
            self.user_requests = [self.user_requests[0], *self.user_requests[-(_REQUESTS_KEPT - 1) :]]
        self.audit.write("user_message", text=text)

    # ─── Worker conversation ─────────────────────────────────────────────────

    def fresh_worker(self) -> None:
        """Forget the Claude Code conversation; the next step starts a new one."""
        self.claude_session_id = None
        self.claude_cost_seen = 0.0

    # ─── Plan ────────────────────────────────────────────────────────────────

    def set_plan(self, steps: list) -> str | None:
        """Replace the plan. Returns an error string if the steps are malformed."""
        cleaned = []
        for i, step in enumerate(steps):
            if not isinstance(step, dict) or not str(step.get("title", "")).strip():
                return f"step {i + 1} needs a title"
            status = step.get("status", "pending")
            if status not in PLAN_STATUSES:
                return f"step {i + 1} has unknown status {status!r}; use one of {', '.join(PLAN_STATUSES)}"
            cleaned.append({"title": str(step["title"]).strip(), "status": status})
        self.plan = cleaned
        return None

    def render_plan(self) -> str:
        """The plan as text, for the model and for the log."""
        if not self.plan:
            return "(no plan)"
        marks = {"pending": "[ ]", "in_progress": "[>]", "done": "[x]", "skipped": "[-]"}
        return "\n".join(f"{marks[s['status']]} {s['title']}" for s in self.plan)

    def unfinished_steps(self) -> list[str]:
        return [s["title"] for s in self.plan if s["status"] in ("pending", "in_progress")]

    def plan_progress(self) -> tuple[int, int]:
        """(finished, total), where skipped steps count as finished."""
        done = sum(1 for s in self.plan if s["status"] in ("done", "skipped"))
        return done, len(self.plan)

    # ─── Display ─────────────────────────────────────────────────────────────

    def cost_summary(self) -> str:
        """Supervisor spend, plus the worker's list-price estimate once it has run."""
        worker = self.worker.summary()
        return f"{self.cost.summary()} · {worker}" if worker else self.cost.summary()

    # ─── Construction and persistence ────────────────────────────────────────

    @classmethod
    def from_config(cls, config: Config, project_dir: str = "") -> Session:
        """Build a session, API client included, from resolved settings."""
        from .agent import REQUEST_TIMEOUT

        client = AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=REQUEST_TIMEOUT,
            max_retries=0,  # stream_turn does its own retry with backoff
        )
        session = cls(
            client=client,
            project_dir=project_dir,
            model=config.model,
            thinking=config.thinking,
            base_model=config.model,
            base_thinking=config.thinking,
            pro_model=config.pro_model,
            auto_escalate=config.auto_escalate,
            max_cost=config.max_cost,
            max_turns=config.max_turns,
            shell_timeout=config.shell_timeout,
            claude_timeout=config.claude_timeout,
            claude_idle_timeout=config.claude_idle_timeout,
            truncation_limit=config.truncation_limit,
            compact_tokens=config.compact_tokens,
            base_url=config.base_url,
            reasoning_effort=config.reasoning_effort,
            pro_reasoning_effort=config.pro_reasoning_effort,
            persist=config.persist,
            permission_mode=config.permission_mode,
            worker_model=config.worker_model,
            worker_effort=config.worker_effort,
            worker_report=config.worker_report,
            verify_commands=list(config.verify),
            verify_timeout=config.verify_timeout,
        )
        if config.audit:
            session.audit = AuditLog.for_session(session.session_id)
        return session

    def to_dict(self) -> dict[str, Any]:
        """Everything worth keeping across a restart. No client, no credentials."""
        first_user = next((m.get("content") or "" for m in self.messages if m.get("role") == "user"), "")
        return {
            "version": 1,
            "session_id": self.session_id,
            "project_dir": self.project_dir,
            "created_at": self.created_at,
            "updated_at": time.time(),
            "title": " ".join(str(first_user).split())[:80],
            "messages": self.messages,
            "plan": self.plan,
            "user_requests": self.user_requests,
            "cost": self.cost.to_dict(),
            "worker": self.worker.to_dict(),
            "claude_session_id": self.claude_session_id,
            "claude_cost_seen": self.claude_cost_seen,
            "baseline_ref": self.baseline_ref,
            "baseline_untracked": self.baseline_untracked,
            "dirty": self.dirty,
        }

    def restore(self, data: dict[str, Any], system_prompt: str | None = None) -> None:
        """Load a saved session into this one, keeping the current settings.

        The system prompt is replaced with the current one: the saved copy may
        predate a prompt change or an edited SUPERVIS.md.
        """
        self.session_id = data["session_id"]
        self.created_at = data.get("created_at", self.created_at)
        self.messages = list(data.get("messages", []))
        if system_prompt and self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = {"role": "system", "content": system_prompt}
        elif system_prompt:
            self.messages.insert(0, {"role": "system", "content": system_prompt})
        self.plan = list(data.get("plan", []))
        self.user_requests = list(data.get("user_requests", []))
        self.cost = CostTracker.from_dict(data.get("cost", {}))
        self.worker = WorkerStats.from_dict(data.get("worker", {}))
        self.claude_session_id = data.get("claude_session_id")
        self.claude_cost_seen = float(data.get("claude_cost_seen") or 0.0)
        self.baseline_ref = data.get("baseline_ref")
        self.baseline_untracked = list(data.get("baseline_untracked") or [])
        self.dirty = bool(data.get("dirty", False))
        if self.audit.enabled:
            self.audit = AuditLog.for_session(self.session_id)
