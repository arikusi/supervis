"""Slash command registry.

Commands are registered with @register and dispatched from the input bar.
Each handler receives (app, args_string) where app is the Textual App instance.
"""

import json
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import PERMISSION_MODES, WORKER_EFFORTS
from .defaults import DEFAULT_MODEL, DEFAULT_PRO_MODEL

_commands: dict[str, Callable] = {}
_help_entries: list[tuple[str, str]] = []


def register(name: str, description: str = ""):
    """Decorator to register a slash command."""

    def decorator(fn: Callable):
        _commands[name] = fn
        if description:
            _help_entries.append((name, description))
        return fn

    return decorator


def dispatch(text: str, app: Any) -> bool:
    """Try to dispatch a slash command. Returns True if handled."""
    if not text.startswith("/"):
        return False

    parts = text[1:].split(maxsplit=1)
    if not parts:
        return False

    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    handler = _commands.get(cmd)
    if handler:
        handler(app, args)
        return True

    return False


def get_help() -> list[tuple[str, str]]:
    """Return list of (command_name, description) for all registered commands."""
    return list(_help_entries)


# ─── Built-in commands ───────────────────────────────────────────────────────


@register("reset", "Reset Claude session and conversation history")
def _cmd_reset(app, args: str) -> None:
    app.handle_reset()


@register("help", "Show available commands")
def _cmd_help(app, args: str) -> None:
    app.handle_help()


@register("reasoning", "Toggle reasoning/thinking display on/off")
def _cmd_reasoning(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session
    session.show_reasoning = not session.show_reasoning
    state = "on" if session.show_reasoning else "off"
    log.write_system(f"Reasoning display: {state}")


# ─── Model switching ─────────────────────────────────────────────────────────

_MODEL_PROFILES = {
    "flash": (DEFAULT_MODEL, True, f"{DEFAULT_MODEL} (thinking)"),
    "flash-fast": (DEFAULT_MODEL, False, f"{DEFAULT_MODEL} (no thinking, fastest)"),
    "pro": (DEFAULT_PRO_MODEL, True, f"{DEFAULT_PRO_MODEL} (thinking, frontier)"),
    "pro-fast": (DEFAULT_PRO_MODEL, False, f"{DEFAULT_PRO_MODEL} (no thinking)"),
}


@register("model", "Pin a model or return to auto: /model flash | flash-fast | pro | pro-fast | auto")
def _cmd_model(app, args: str) -> None:
    from .widgets import OutputLog, StatusBar

    log = app.query_one("#output", OutputLog)
    session = app.session

    name = args.strip().lower()
    if not name:
        thinking_str = " + thinking" if session.thinking else ""
        mode = "pinned" if session.pinned else ("auto-tiering" if session.auto_escalate else "base only")
        log.write_system(f"Active: {session.model}{thinking_str}  ({mode})")
        log.write_system(
            f"Base: {session.base_model} · Pro: {session.pro_model} · "
            f"auto-escalate: {'on' if session.auto_escalate else 'off'}"
        )
        log.write_system("Switch: /model flash | flash-fast | pro | pro-fast | auto")
        return

    if name == "auto":
        session.unpin()
        log.write_system("Auto-tiering on: flash by default, pro when escalated.")
        app.query_one("#status", StatusBar).model_text = session.base_model
        return

    profile = _MODEL_PROFILES.get(name)
    if not profile:
        # The named profiles are DeepSeek's. On another endpoint the model id is
        # whatever that provider calls it, so take the argument verbatim — but
        # only there, so a typo on DeepSeek still gets caught instead of pinning
        # a model id that does not exist.
        if not session.on_deepseek:
            session.pin_model(args.strip(), session.thinking)
            log.write_system(f"Pinned to {args.strip()}")
            app.query_one("#status", StatusBar).model_text = args.strip()
            return
        log.write_system(f"Unknown model: {name}. Available: flash, flash-fast, pro, pro-fast, auto")
        return

    model, thinking, desc = profile
    session.pin_model(model, thinking)
    log.write_system(f"Pinned to {desc}")
    app.query_one("#status", StatusBar).model_text = model


@register("auto", "Toggle automatic pro-escalation: /auto on | off")
def _cmd_auto(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session

    name = args.strip().lower()
    if name in ("on", "true", "yes"):
        session.auto_escalate = True
    elif name in ("off", "false", "no"):
        session.auto_escalate = False
    else:
        state = "on" if session.auto_escalate else "off"
        log.write_system(f"Auto-escalation is {state}. Usage: /auto on | off")
        return
    log.write_system(f"Auto-escalation: {'on' if session.auto_escalate else 'off'}")


# ─── Status ──────────────────────────────────────────────────────────────────


def _worker_line(session) -> str:
    worker = session.worker
    if not worker.runs:
        return "Claude Code: no runs yet"
    return (
        f"Claude Code: {worker.runs} runs · {worker.tool_calls} tool calls · {worker.seconds / 60:.1f} min · "
        f"≈${worker.cost_usd:.2f} at list price (not billed on a subscription)"
    )


@register("status", "Show session status")
def _cmd_status(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    from .memory import context_size

    session = app.session

    uptime = int(time.time() - session.start_time)
    mins, secs = divmod(uptime, 60)
    msg_count = len([m for m in session.messages if m.get("role") != "system"])
    thinking_str = " + thinking" if session.thinking else ""
    if session.pinned:
        tier = "pinned"
    elif session.escalated:
        tier = "escalated → pro"
    else:
        tier = "auto-tiering" if session.auto_escalate else "base only"

    lines = [
        f"Model: {session.model}{thinking_str}  ({tier})",
        f"Tiers: base {session.base_model} · pro {session.pro_model} · "
        f"auto-escalate {'on' if session.auto_escalate else 'off'}",
        f"Messages: {msg_count} · context ≈{context_size(session) // 1000}k tokens "
        f"(compacts at {session.compact_tokens // 1000}k)",
        f"Cost: {session.cost.summary()}",
        _worker_line(session),
        f"Permission mode: {session.permission_mode}",
        f"Verify: {' · '.join(session.verify_commands) if session.verify_commands else '(none configured)'}",
        f"Uptime: {mins}m {secs}s",
        f"Project: {app._project_dir}",
        f"Endpoint: {session.base_url}",
        f"Session: {session.session_id}" + ("" if session.persist else " (not saved)"),
    ]
    if session.plan:
        done, total = session.plan_progress()
        lines.append(f"Plan: {done}/{total} steps finished")
    if session.max_cost:
        ok, budget_msg = session.check_budget()
        lines.append(f"Budget: {budget_msg}" if budget_msg else f"Budget: ${session.max_cost:.2f} (under limit)")

    for line in lines:
        log.write_system(line)


# ─── Config ──────────────────────────────────────────────────────────────────


@register("config", "Show current configuration")
def _cmd_config(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session

    # Mask API key
    key = session.client.api_key or ""
    masked = key[:3] + "..." + key[-4:] if len(key) > 8 else "***"

    lines = [
        f"api_key = {masked}",
        f"base_url = {session.base_url}",
        f"model = {session.base_model}",
        f"pro_model = {session.pro_model}",
        f"thinking = {session.thinking}",
        f"auto_escalate = {session.auto_escalate}",
        f"permission_mode = {session.permission_mode}",
        f"worker.model = {session.worker_model or '(Claude Code default)'}",
        f"worker.effort = {session.worker_effort or '(Claude Code default)'}",
        f"worker.report = {session.worker_report}",
        f"verify = {session.verify_commands}",
        f"verify_timeout = {session.verify_timeout}",
        f"max_cost = {session.max_cost}",
        f"max_turns = {session.max_turns}",
        f"shell_timeout = {session.shell_timeout}",
        f"claude_timeout = {session.claude_timeout}",
        f"claude_idle_timeout = {session.claude_idle_timeout}",
        f"truncation_limit = {session.truncation_limit}",
        f"compact_tokens = {session.compact_tokens}",
    ]
    for line in lines:
        log.write_system(line)


# ─── Export ──────────────────────────────────────────────────────────────────


@register("export", "Export conversation: /export md | json")
def _cmd_export(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session

    fmt = args.strip().lower() or "md"
    if fmt not in ("md", "json"):
        log.write_system("Usage: /export md | json")
        return

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = f"supervis-export-{timestamp}.{fmt}"

    if fmt == "json":
        content = json.dumps(session.messages, indent=2, ensure_ascii=False)
    else:
        parts = []
        for m in session.messages:
            role = m.get("role", "unknown")
            text = m.get("content", "") or ""
            if role == "system":
                continue
            elif role == "user":
                parts.append(f"## You\n\n{text}")
            elif role == "assistant":
                parts.append(f"## Assistant\n\n{text}")
            elif role == "tool":
                parts.append(f"*Tool result:* {text[:200]}")
        content = "\n\n---\n\n".join(parts)

    try:
        Path(filename).write_text(content, encoding="utf-8")
        log.write_system(f"Exported to {filename}")
    except Exception as e:
        log.write_system(f"Export failed: {e}")


# ─── Undo ────────────────────────────────────────────────────────────────────


@register("undo", "Set aside uncommitted changes (git stash)")
def _cmd_undo(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)

    try:
        diff = subprocess.run(["git", "diff", "--stat", "HEAD"], capture_output=True, text=True, timeout=10)
        if not diff.stdout.strip():
            # This used to revert the last commit instead, whoever had made it.
            # Rewriting history on a guess is not something a one-word command
            # should do; the session's own diff is the better guide.
            log.write_system(
                "Nothing uncommitted to set aside. If Claude Code committed its work, "
                "look at `git log` and revert the commits you do not want."
            )
            return
        log.write_system(f"Changes:\n{diff.stdout.strip()}")
        result = subprocess.run(
            ["git", "stash", "push", "-m", "supervis /undo"], capture_output=True, text=True, timeout=10
        )
        log.write_system((result.stdout + result.stderr).strip() or "Stashed.")
        if result.returncode == 0:
            log.write_system("Bring them back with: git stash pop")
    except Exception as e:
        log.write_system(f"Undo failed: {e}")


# ─── Budget ──────────────────────────────────────────────────────────────────


@register("update", "Check for supervis updates")
def _cmd_update(app, args: str) -> None:
    from .version_check import UPGRADE_HINT, check_for_update_sync
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)

    log.write_system("Checking for updates...")
    current, latest = check_for_update_sync()
    if latest:
        log.write_system(f"Update available: supervis {latest} (you have {current})")
        log.write_system(f"Run: {UPGRADE_HINT}")
    else:
        log.write_system(f"supervis {current} is up to date.")


@register("queue", "Show queued messages")
def _cmd_queue(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    items = app._user_queue.pending()
    if not items:
        log.write_system("No queued messages.")
        return
    for i, msg in enumerate(items):
        log.write_system(f"  [{i}] {msg[:80]}")


@register("cancel", "Cancel queued messages: /cancel [index]")
def _cmd_cancel(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    import contextlib

    index = None
    with contextlib.suppress(ValueError):
        index = int(args.strip()) if args.strip() else None
    result = app._user_queue.cancel(index)
    log.write_system(result)
    from .events import EventType, emit

    emit(EventType.QUEUE_UPDATE, count=app._user_queue.qsize)


@register("budget", "Show cost budget status")
def _cmd_budget(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session

    current = session.cost.session_cost()
    if session.max_cost:
        remaining = session.max_cost - current
        pct = (current / session.max_cost) * 100
        log.write_system(f"Cost: ${current:.4f} / ${session.max_cost:.2f} ({pct:.0f}%)")
        log.write_system(f"Remaining: ${remaining:.4f}")
    else:
        log.write_system(f"Cost: ${current:.4f}")
        log.write_system("No budget limit set. Use config to set max_cost.")


# ─── Goal state ──────────────────────────────────────────────────────────────


@register("plan", "Show the supervisor's current plan")
def _cmd_plan(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session
    if not session.plan:
        log.write_system("No plan yet. supervis writes one when a goal takes more than a couple of steps.")
        return
    done, total = session.plan_progress()
    log.write_system(f"Plan ({done}/{total} finished):")
    for line in session.render_plan().splitlines():
        log.write_system(f"  {line}")


@register("verify", "Run the project's verify commands now")
def _cmd_verify(app, args: str) -> None:
    from .tools import verify_now
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session
    if not session.verify_commands:
        log.write_system('No verify commands configured. Add e.g. `verify = ["npm test"]` to .supervis/config.toml.')
        return
    if app._agent_running:
        log.write_system("A run is in progress; it runs verify itself before it finishes.")
        return
    session.interrupt_event.clear()
    app.run_worker(verify_now(session))


@register("compact", "Summarize older conversation now to free up context")
def _cmd_compact(app, args: str) -> None:
    from .memory import summarize_if_needed
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    if app._agent_running:
        log.write_system("A run is in progress; compaction happens on its own when the context fills up.")
        return

    async def _compact() -> None:
        if not await summarize_if_needed(app.session, force=True):
            log.write_system("Nothing to compact yet.")

    app.run_worker(_compact())


@register("sessions", "List saved sessions for this project (resume with: supervis --resume <id>)")
def _cmd_sessions(app, args: str) -> None:
    from . import store
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    entries = store.list_sessions(app._project_dir)
    if not entries:
        log.write_system("No saved sessions for this project.")
        return
    for entry in entries[:20]:
        current = "  ← this one" if entry["session_id"] == app.session.session_id else ""
        log.write_system(f"  {store.describe(entry)}{current}")
    log.write_system("Resume one with: supervis --resume <id>")


# ─── Worker ──────────────────────────────────────────────────────────────────


@register("permissions", f"Show or set Claude Code's permission mode: /permissions [{' | '.join(PERMISSION_MODES)}]")
def _cmd_permissions(app, args: str) -> None:
    from .claude import AUTO_MODE_MIN
    from .widgets import OutputLog, StatusBar

    log = app.query_one("#output", OutputLog)
    session = app.session
    mode = args.strip()
    if not mode:
        log.write_system(f"Permission mode: {session.permission_mode}")
        log.write_system(f"Set with: /permissions {' | '.join(PERMISSION_MODES)}")
        return
    if mode not in PERMISSION_MODES:
        log.write_system(f"Unknown mode: {mode}. Choose one of: {', '.join(PERMISSION_MODES)}")
        return
    if mode == "auto" and session.claude_version and session.claude_version < AUTO_MODE_MIN:
        needed = ".".join(str(part) for part in AUTO_MODE_MIN)
        log.write_system(f"This Claude Code is too old for auto mode in unattended runs (needs {needed}).")
        return
    session.permission_mode = mode
    app.query_one("#status", StatusBar).mode_text = mode
    log.write_system(f"Permission mode: {mode} (applies from the next Claude Code step)")
    if mode == "bypassPermissions":
        log.write_system("Claude Code will now run with no permission checks at all.")


@register("worker", "Show or set the Claude Code worker: /worker [model <name> | effort <level> | new]")
def _cmd_worker(app, args: str) -> None:
    from .widgets import OutputLog

    log = app.query_one("#output", OutputLog)
    session = app.session
    parts = args.split()

    if not parts:
        log.write_system(f"Worker model: {session.worker_model or '(Claude Code default)'}")
        log.write_system(f"Worker effort: {session.worker_effort or '(Claude Code default)'}")
        log.write_system(f"Worker session: {session.claude_session_id or '(none yet)'}")
        log.write_system(_worker_line(session))
        log.write_system("Set with: /worker model <name|default> · /worker effort <level|default> · /worker new")
        return

    action = parts[0].lower()
    value = parts[1] if len(parts) > 1 else ""
    if action == "new":
        session.fresh_worker()
        log.write_system("The next step starts a fresh Claude Code conversation.")
    elif action == "model" and value:
        session.worker_model = "" if value == "default" else value
        log.write_system(f"Worker model: {session.worker_model or '(Claude Code default)'}")
    elif action == "effort" and value:
        if value != "default" and value not in WORKER_EFFORTS:
            log.write_system(f"Unknown effort: {value}. Choose one of: {', '.join(WORKER_EFFORTS)}, default")
            return
        session.worker_effort = "" if value == "default" else value
        log.write_system(f"Worker effort: {session.worker_effort or '(Claude Code default)'}")
    else:
        log.write_system("Usage: /worker [model <name|default> | effort <level|default> | new]")
