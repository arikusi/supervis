"""Where supervis keeps its files.

One module so the log, the saved sessions and the audit trail cannot drift
apart. XDG variables are honoured; SUPERVIS_DATA_DIR overrides everything,
which is mostly useful for tests and for keeping a CI job's state in its
workspace.
"""

from __future__ import annotations

import os
from pathlib import Path


def data_dir() -> Path:
    override = os.environ.get("SUPERVIS_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "supervis"


def config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "supervis"


def sessions_dir() -> Path:
    return data_dir() / "sessions"


def audit_dir() -> Path:
    return data_dir() / "audit"
