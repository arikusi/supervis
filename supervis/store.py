"""Saved sessions: one JSON file each, so a run can be picked up later.

A session file holds the supervisor's conversation, its plan, what it has cost
and the id of the Claude Code conversation it was driving. It holds no
credentials. It does hold everything that was said, so it is written 0600.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .paths import sessions_dir
from .session import Session

logger = logging.getLogger(__name__)


def _path(session_id: str) -> Path:
    return sessions_dir() / f"{session_id}.json"


def save(session: Session) -> Path | None:
    """Write the session to disk. Returns the path, or None if it could not be saved.

    The write goes to a temporary file that is then renamed over the real one,
    so a crash mid-write leaves the previous save intact rather than half a file.
    Failing to save is logged and otherwise ignored: losing the ability to
    resume is not a reason to lose the run that is in progress.
    """
    path = _path(session.session_id)
    tmp = path.with_suffix(".json.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(session.to_dict(), ensure_ascii=False, default=str)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, path)
        return path
    except OSError:
        logger.exception("Could not save session %s", session.session_id)
        return None


def save_if_enabled(session: Session) -> None:
    if session.persist:
        save(session)


def load(session_id: str) -> dict[str, Any] | None:
    """Read one saved session by exact id."""
    try:
        data = json.loads(_path(session_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and data.get("session_id") else None


def list_sessions(project_dir: str | None = None) -> list[dict[str, Any]]:
    """Saved sessions, newest first. With project_dir, only that project's.

    Each entry is the saved dict without its messages, plus a message count:
    listing should not mean holding every conversation in memory at once.
    """
    entries = []
    try:
        files = list(sessions_dir().glob("*.json"))
    except OSError:
        return []
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not data.get("session_id"):
            continue
        if project_dir and data.get("project_dir") != project_dir:
            continue
        messages = data.pop("messages", [])
        data["message_count"] = sum(1 for m in messages if isinstance(m, dict) and m.get("role") != "system")
        entries.append(data)
    entries.sort(key=lambda d: d.get("updated_at", 0), reverse=True)
    return entries


def find(reference: str | None, project_dir: str) -> dict[str, Any] | None:
    """Resolve what `--resume` was given into a saved session.

    No reference means the most recent session for this project. Otherwise an
    exact id, or a prefix of one as long as it is unambiguous.
    """
    if not reference:
        recent = list_sessions(project_dir)
        return load(recent[0]["session_id"]) if recent else None

    exact = load(reference)
    if exact:
        return exact
    matches = [e for e in list_sessions() if e["session_id"].startswith(reference)]
    if len(matches) == 1:
        return load(matches[0]["session_id"])
    return None


def describe(entry: dict[str, Any]) -> str:
    """One line for a session listing."""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.get("updated_at", 0)))
    title = entry.get("title") or "(no messages)"
    plan = entry.get("plan") or []
    progress = ""
    if plan:
        done = sum(1 for step in plan if step.get("status") in ("done", "skipped"))
        progress = f"  plan {done}/{len(plan)}"
    return f"{entry['session_id']}  {when}  {entry.get('message_count', 0):>3} msgs{progress}  {title}"
