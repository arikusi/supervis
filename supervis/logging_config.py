"""Logging configuration for supervis.

A rotating log file is written (2MB, 3 backups) under the supervis data
directory. It records INFO and above: warnings, errors, tracebacks, and the
lifecycle of each run. With --debug it records everything, and the same is
mirrored to stderr.

The log never contains the API key. At DEBUG it does contain details of what
was run, so that level is opt-in. What was said and done in a session is the
audit log's job, not this file's.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .paths import data_dir

_MAX_BYTES = 2 * 1024 * 1024  # 2MB
_BACKUP_COUNT = 3
_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"
_OWNED = "_supervis_owned"


def log_file() -> Path:
    return data_dir() / "supervis.log"


def setup_logging(debug: bool = False, console: bool | None = None) -> None:
    """Configure logging for the supervis process.

    The file gets INFO+, or DEBUG+ when debug is set. `console` mirrors the log
    to stderr; it defaults to following `debug`. Calling this again replaces the
    handlers it installed earlier instead of stacking new ones on top.
    """
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger("supervis")
    root.setLevel(level)

    for handler in list(root.handlers):
        if getattr(handler, _OWNED, False):
            root.removeHandler(handler)
            handler.close()

    handlers: list[logging.Handler] = []
    path = log_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(path, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8"))
        with contextlib.suppress(OSError):
            path.chmod(0o600)
    except OSError as e:
        # A read-only home (a locked-down CI runner, say) is no reason to refuse
        # to start. Run without the file and say so once.
        print(f"supervis: no log file ({e}); continuing without one.", file=sys.stderr)

    if debug if console is None else console:
        handlers.append(logging.StreamHandler())

    for handler in handlers:
        handler.setLevel(level)
        handler.setFormatter(logging.Formatter(_FORMAT))
        setattr(handler, _OWNED, True)
        root.addHandler(handler)
