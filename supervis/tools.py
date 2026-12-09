"""Tool definitions and implementations for the supervisor model."""

from __future__ import annotations

import asyncio
import contextlib
import glob as _glob
import hashlib
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from .claude import EFFORT_LEVELS, clip_middle, run_claude
from .events import EventType, emit
from .session import PLAN_STATUSES, Session
from .verify import VerifyResult, run_verify

logger = logging.getLogger(__name__)

# How much of a diff the supervisor is shown. Large enough to review a real
# change, small enough that one generated lockfile cannot swallow the context.
_DIFF_LIMIT = 60_000
# Untracked files remembered from before the session, so they are not reported as new.
_UNTRACKED_KEPT = 5000

# ─── Definitions ─────────────────────────────────────────────────────────────

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_claude",
            "description": (
                "Give Claude Code one step of work. It reads, writes, edits, runs and tests code on its own "
                "and comes back with a status (done, blocked or failed), a summary, what it verified, and "
                "anything it left open. State the goal, the constraints and what done looks like; leave the "
                "how to Claude Code. It keeps the context of earlier steps unless you start a fresh session."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "continue_session": {
                        "type": "boolean",
                        "description": (
                            "True (the default) continues the same Claude Code conversation. False starts a "
                            "fresh one: use it when the old context has gone stale or is leading it astray."
                        ),
                        "default": True,
                    },
                    "effort": {
                        "type": "string",
                        "enum": list(EFFORT_LEVELS),
                        "description": (
                            "How hard Claude Code should think on this step. Omit it for ordinary work. "
                            "Raise it only for a step that is hard in itself: a stubborn bug, a design decision."
                        ),
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_plan",
            "description": (
                "Write or revise your plan for the current goal: the full list of steps, each with a status. "
                "The user sees it live, and it survives when older conversation is compacted, so it is your "
                "memory of where the work stands. Send the whole list every time. Use it for work with more "
                "than a couple of steps; skip it for a quick question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "status": {"type": "string", "enum": list(PLAN_STATUSES)},
                            },
                            "required": ["title", "status"],
                        },
                    }
                },
                "required": ["steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify",
            "description": (
                "Run the project's verify commands yourself and get their real exit codes and output. "
                "This is evidence, unlike a report that says the tests pass. It also runs automatically "
                "when you call finish, so call it earlier only when you want to know where things stand."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "review_changes",
            "description": (
                "Show everything that has changed in the working tree since this session began, as a git "
                "diff. Read it before finishing non-trivial work: check that the change does what the user "
                "asked, nothing more, and that nothing was faked to make a check pass."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": (
                "End the run. status 'done' means the user's goal is achieved; the verify commands are run "
                "first, and if any fails the run is not finished and you get the output to act on. status "
                "'blocked' means you cannot go further without the user: say exactly what you need from them."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["done", "blocked"]},
                    "summary": {
                        "type": "string",
                        "description": (
                            "For the user: what was achieved and how it was checked, or what is blocking. "
                            "Include anything that was skipped or could not be verified."
                        ),
                    },
                },
                "required": ["status", "summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate",
            "description": (
                "Run your NEXT step on the stronger model, for a decision that is hard in itself: a design "
                "trade-off, a root cause that will not show itself, a plan that is expensive to get wrong. "
                "Use sparingly; routine steps stay on the fast model."
            ),
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "Why this decision needs deeper thought."}},
                "required": ["reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read one file inside the project. For checking something yourself (a plan document, a file "
                "Claude Code says it changed), not for exploring: exploration is Claude Code's job."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List project files by glob. Rarely needed; prefer asking Claude Code to explore.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Grep the project for a pattern. Rarely needed; prefer asking Claude Code to search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "default": "."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_git_status",
            "description": "git status and the last few commits.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Run a quick shell command yourself (git log, a one-line check).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


def tools_for(session: Session) -> list[dict[str, Any]]:
    """The tools this session may use.

    The supervisor's own shell exists only under bypassPermissions. In every
    other mode Claude Code decides what may run, and a second, unchecked shell
    in the supervisor's hands would be a way around exactly that. `verify` is
    offered only when there is something to run.
    """
    hidden = set()
    if session.permission_mode != "bypassPermissions":
        hidden.add("run_shell")
    if not session.verify_commands:
        hidden.add("verify")
    return [t for t in TOOLS if t["function"]["name"] not in hidden]


# ─── Implementations ─────────────────────────────────────────────────────────

_SKIP = {".git/", "__pycache__", "node_modules", ".venv", ".next"}

# A guard against accidents, not a security boundary: it catches a handful of
# obviously catastrophic lines and nothing cleverer than that. What actually
# limits the supervisor's shell is that it only exists under bypassPermissions.
_BLOCKED_PATTERNS = [
    "rm -rf /",
    "rm -rf ~",
    "rm -rf $HOME",
    "mkfs",
    "dd if=",
    "> /dev/sd",
    ">/dev/sd",
    "shutdown",
    "reboot",
    "kill -9 1",
    "chmod -R 777 /",
    ":(){ :",  # fork bomb
]


def _inside_project(path: str) -> Path | None:
    """Resolve a path and return it only if it stays inside the project.

    The supervisor's file tools send what they read to the model provider. They
    have no business reading a key file in the home directory because a prompt
    somewhere suggested it.
    """
    root = Path.cwd().resolve()
    try:
        resolved = (root / path).resolve()
    except (OSError, ValueError):
        return None
    return resolved if resolved == root or root in resolved.parents else None


def _read_file(path: str) -> str:
    target = _inside_project(path)
    if target is None:
        return f"Error: {path} is outside the project directory."
    try:
        content = target.read_text(encoding="utf-8")
        lines = content.splitlines()
        if len(lines) > 300:
            return "\n".join(lines[:300]) + f"\n... ({len(lines)} lines total)"
        return content
    except Exception as e:
        return f"Error: {e}"


def _list_files(pattern: str) -> str:
    files = _glob.glob(pattern, recursive=True)
    files = [f for f in files if not any(s in f for s in _SKIP) and _inside_project(f) is not None]
    return "\n".join(sorted(files)[:100]) if files else "No files found."


def _search_code(pattern: str, path: str = ".") -> str:
    if _inside_project(path) is None:
        return f"Error: {path} is outside the project directory."
    try:
        result = subprocess.run(
            [
                "grep",
                "-r",
                "-n",
                "--include=*.py",
                "--include=*.ts",
                "--include=*.tsx",
                "--include=*.js",
                "--include=*.jsx",
                "--include=*.json",
                "--include=*.md",
                "-e",
                pattern,
                path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        lines = [line for line in result.stdout.splitlines() if not any(s in line for s in _SKIP)]
        return "\n".join(lines[:80]) if lines else "No matches."
    except Exception as e:
        return f"Error: {e}"


def _run_shell(command: str, timeout: int = 15) -> str:
    cmd_lower = command.lower().strip()
    for pattern in _BLOCKED_PATTERNS:
        if pattern.lower() in cmd_lower:
            logger.warning("Blocked shell command: %s (matched: %s)", command[:80], pattern)
            return f"Error: command blocked for safety (matched: {pattern!r})"

    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        out = (result.stdout + result.stderr).strip()
        return out[:3000] if out else "(no output)"
    except Exception as e:
        return f"Error: {e}"


def _get_git_status() -> str:
    try:
        result = subprocess.run(
            "git status --short && echo '---' && git log --oneline -5 2>/dev/null",
            shell=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.stdout.strip() or "(clean)"
    except Exception as e:
        return f"Error: {e}"


def _git(*args: str, timeout: int = 30) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",  # a binary file in a diff must not take the tool down
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return result.returncode, result.stdout


def _untracked() -> list[str]:
    code, out = _git("ls-files", "--others", "--exclude-standard", "-z")
    return [name for name in out.split("\0") if name] if code == 0 else []


def capture_baseline(session: Session) -> None:
    """Remember the state the tree was in before the worker first ran.

    Recorded once per session. An empty string means there is nothing to diff
    against (not a repository, or no commits yet), and is not retried.

    A tree that already had uncommitted work is snapshotted, so the review shows
    what this session changed and not what was lying around before it. `git
    stash create` builds that snapshot as a commit object without touching the
    tree, the index or the stash list, and prints nothing when the tree is clean.
    """
    if session.baseline_ref is not None:
        return
    code, head = _git("rev-parse", "HEAD")
    if code != 0:
        session.baseline_ref = ""
        return
    code, snapshot = _git("stash", "create")
    session.baseline_ref = snapshot.strip() if code == 0 and snapshot.strip() else head.strip()
    session.baseline_untracked = _untracked()[:_UNTRACKED_KEPT]


def tree_fingerprint() -> str | None:
    """A digest of the working tree's state, or None when this is not a git repository.

    Compared before and after a worker run to tell whether the run changed
    anything. It covers the current commit, every tracked change, and the size
    and timestamp of untracked files; ignored files (build output, caches) are
    left out on purpose.
    """
    code, status = _git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    if code != 0:
        return None
    _, head = _git("rev-parse", "HEAD")
    _, diff = _git("diff", "HEAD")
    digest = hashlib.sha1(usedforsecurity=False)
    for part in (head, status, diff):
        digest.update(part.encode("utf-8", "replace"))
        digest.update(b"\0")
    for entry in status.split("\0"):
        if entry.startswith("?? "):
            with contextlib.suppress(OSError):
                stat = os.stat(entry[3:])
                digest.update(f"{entry[3:]}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8", "replace"))
    return digest.hexdigest()


def _review_changes(baseline: str | None, known_untracked: list[str] | None = None) -> str:
    if not baseline:
        return (
            "No baseline to compare against: this is not a git repository, it has no commits, or Claude Code "
            "has not run yet in this session. Ask Claude Code to describe its changes instead."
        )
    code, stat = _git("diff", "--stat", baseline)
    if code != 0:
        return (
            f"Could not diff against the session baseline ({baseline[:10]}); it may no longer exist in this "
            "repository. Use get_git_status, or ask Claude Code to describe its changes."
        )
    _, patch = _git("diff", baseline)
    known = set(known_untracked or [])
    new_files = [name for name in _untracked() if name not in known]
    if not stat.strip() and not new_files:
        return f"No changes since this session started (baseline {baseline[:10]})."

    parts = [f"Changes since this session started (baseline {baseline[:10]}):", stat.rstrip()]
    if new_files:
        shown = "\n".join(f"  {name}" for name in new_files[:60])
        more = f"\n  ... and {len(new_files) - 60} more" if len(new_files) > 60 else ""
        parts.append(f"New files, not included in the diff below (read them with read_file):\n{shown}{more}")
    if patch.strip():
        parts.append(clip_middle(patch.rstrip(), _DIFF_LIMIT))
    return "\n\n".join(p for p in parts if p)


async def verify_now(session: Session) -> VerifyResult | None:
    """Run the configured verify commands. None when there are none."""
    if not session.verify_commands:
        return None
    emit(EventType.VERIFY_START, commands=list(session.verify_commands))
    result = await run_verify(
        session.verify_commands,
        timeout=session.verify_timeout,
        cwd=session.project_dir or None,
        cancel=session.interrupt_event,
    )
    emit(EventType.VERIFY_RESULT, ok=result.ok, headline=result.headline(), checks=[c.to_dict() for c in result.checks])
    session.audit.write("verify", **result.to_dict())
    session.last_verify = result
    if result.ok:
        session.dirty = False
    else:
        session.note_verify_failure()
    return result


# ─── Dispatcher ──────────────────────────────────────────────────────────────

_TOOL_LABELS = {
    "read_file": lambda a: f"read {a.get('path', '')}",
    "list_files": lambda a: f"ls {a.get('pattern', '')}",
    "search_code": lambda a: f"grep '{a.get('pattern', '')}'",
    "get_git_status": lambda a: "git status",
    "review_changes": lambda a: "git diff (changes this session)",
    "run_shell": lambda a: f"$ {a.get('command', '')[:50]}",
}


async def _dispatch_claude(args: dict, session: Session) -> str:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return "Error: run_claude needs a prompt."
    effort = str(args.get("effort") or "")
    if effort and effort not in EFFORT_LEVELS:
        effort = ""

    await asyncio.to_thread(capture_baseline, session)
    before = await asyncio.to_thread(tree_fingerprint)
    result = await run_claude(prompt, bool(args.get("continue_session", True)), session=session, effort=effort)
    after = await asyncio.to_thread(tree_fingerprint)
    # Outside a git repository there is nothing to compare, so assume it changed.
    changed = before is None or before != after
    session.note_worker_result(prompt, result, changed=changed)
    session.audit.write(
        "worker_run",
        prompt=prompt,
        claude_session_id=result.session_id,
        resumed=result.resumed,
        status=result.status,
        summary=result.summary,
        detail=result.detail,
        verification=result.verification,
        open_issues=result.open_issues,
        permission_denials=result.permission_denials,
        cost_usd=round(result.cost_usd, 6),
        num_turns=result.num_turns,
        tool_calls=result.tool_calls,
        tool_errors=result.tool_errors,
        duration_s=round(result.duration_s, 1),
        output_chars=len(result.text),
        tools=result.tools[:200],
        changed_tree=changed,
    )
    rendered = result.for_supervisor(session.truncation_limit)
    if not changed:
        # Worth knowing either way: expected after an exploration step, and a
        # red flag after one that claims to have implemented something.
        rendered += "\n\n[supervis note: no file in the working tree changed during this step.]"
    return rendered


async def execute_tool(name: str, args: dict, session: Session) -> str:
    logger.debug("execute_tool: %s", name)
    if name == "run_claude":
        return await _dispatch_claude(args, session)

    if name == "escalate":
        reason = args.get("reason", "")
        session.request_escalation()
        emit(EventType.STATUS, text=f"supervis flagged a hard decision: {reason}")
        return f"Acknowledged. The next step will run on {session.pro_model} with full context."

    if name == "update_plan":
        steps = args.get("steps")
        if not isinstance(steps, list):
            return "Error: update_plan needs a list of steps."
        error = session.set_plan(steps)
        if error:
            return f"Error: {error}. The plan was not changed."
        emit(EventType.PLAN_UPDATE, plan=list(session.plan))
        session.audit.write("plan", steps=session.plan)
        return f"Plan updated:\n{session.render_plan()}"

    if name == "verify":
        result = await verify_now(session)
        if result is None:
            return "No verify commands are configured for this project. Ask Claude Code to run the checks instead."
        return result.render()

    label_fn = _TOOL_LABELS.get(name)
    if label_fn:
        emit(EventType.TOOL_EXEC, label=label_fn(args))

    # The implementations below block (file reads, subprocesses), so they run in
    # a thread: the interface has to stay responsive while a grep is in flight.
    match name:
        case "read_file":
            return await asyncio.to_thread(_read_file, str(args.get("path", "")))
        case "list_files":
            return await asyncio.to_thread(_list_files, str(args.get("pattern", "")))
        case "search_code":
            return await asyncio.to_thread(_search_code, str(args.get("pattern", "")), str(args.get("path", ".")))
        case "get_git_status":
            return await asyncio.to_thread(_get_git_status)
        case "review_changes":
            return await asyncio.to_thread(_review_changes, session.baseline_ref, session.baseline_untracked)
        case "run_shell":
            if session.permission_mode != "bypassPermissions":
                return (
                    f"Error: the supervisor's shell is only available under bypassPermissions "
                    f"(current mode: {session.permission_mode}). Ask Claude Code to run the command instead."
                )
            # The supervisor's own command can change files as well as the
            # worker can, and a change is a change to the verify gate.
            before = await asyncio.to_thread(tree_fingerprint)
            output = await asyncio.to_thread(_run_shell, str(args.get("command", "")), session.shell_timeout)
            after = await asyncio.to_thread(tree_fingerprint)
            if before is None or before != after:
                session.dirty = True
            return output
        case _:
            return f"Unknown tool: {name}"
