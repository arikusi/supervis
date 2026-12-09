"""Structured audit log: one JSON object per line, one file per session.

The rotating log file answers "what went wrong"; this answers "what happened":
which model ran each turn and what it cost, what the worker was asked and how
it came back, which shell commands the supervisor ran, what the verify
commands returned. It is meant to be read by a script as easily as by a person.

Records contain prompts, model text and command lines, never the API key. The
file is created 0600. Writing must never break a run, so every failure here is
swallowed after being logged once.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .paths import audit_dir

logger = logging.getLogger(__name__)

# Long free-text fields are clipped so one runaway reply cannot turn the log
# into a copy of the whole conversation. The session file has the full text.
_MAX_TEXT = 4000


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_TEXT:
        return value[:_MAX_TEXT] + f"… [{len(value) - _MAX_TEXT} more chars]"
    return value


class AuditLog:
    """Append-only JSONL writer. A default-constructed instance is switched off."""

    def __init__(self, path: Path | None = None, session_id: str = "") -> None:
        self.path = path
        self.session_id = session_id
        self._broken = False

    @classmethod
    def for_session(cls, session_id: str) -> AuditLog:
        return cls(audit_dir() / f"{session_id}.jsonl", session_id)

    @property
    def enabled(self) -> bool:
        return self.path is not None and not self._broken

    def write(self, kind: str, **fields: Any) -> None:
        if self.path is None or self._broken:
            return
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "session": self.session_id,
            "kind": kind,
            **{k: _clip(v) for k, v in fields.items()},
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            # Say so once, then stop trying: a full disk should not spam the log
            # on every turn, and it must not take the run down with it.
            self._broken = True
            logger.exception("Audit log write failed; auditing is off for the rest of this session")
