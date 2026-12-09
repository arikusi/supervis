"""Non-blocking PyPI version check."""

import asyncio
import json
from urllib.error import URLError
from urllib.request import urlopen

from . import __version__

_PYPI_URL = "https://pypi.org/pypi/supervis/json"

# supervis is installed as a tool, and these are the two ways people do that.
UPGRADE_HINT = "uv tool upgrade supervis  (or: pipx upgrade supervis)"


def _is_newer(latest: str, current: str) -> bool:
    """True only when `latest` is a strictly higher version than `current`.

    A plain `!=` flags any difference as an update, including a PyPI release that
    is older than a locally installed dev build — which then prompts a downgrade.
    """

    def parts(v: str) -> tuple[int, ...]:
        out = []
        for token in v.split("."):
            digits = "".join(ch for ch in token if ch.isdigit())
            out.append(int(digits) if digits else 0)
        return tuple(out)

    try:
        return parts(latest) > parts(current)
    except Exception:
        return latest != current


def _fetch_latest() -> str | None:
    """Synchronous PyPI fetch. Returns latest version string or None."""
    try:
        with urlopen(_PYPI_URL, timeout=5) as resp:
            info = json.loads(resp.read())
            return str(info["info"]["version"])
    except (URLError, KeyError, json.JSONDecodeError, OSError):
        return None


async def check_for_update() -> str | None:
    """Check PyPI for a newer version. Non-blocking (runs in thread executor).

    Returns the latest version string if newer than installed, else None.
    Silent on any failure.
    """
    try:
        latest = await asyncio.to_thread(_fetch_latest)
        if latest and _is_newer(latest, __version__):
            return latest
    except Exception:
        pass
    return None


def check_for_update_sync() -> tuple[str, str | None]:
    """Synchronous version check. Returns (current_version, latest_or_none)."""
    latest = _fetch_latest()
    if latest and _is_newer(latest, __version__):
        return __version__, latest
    return __version__, None
