"""Configuration: TOML-based, layered (global + per-project + env vars)."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .defaults import DEFAULT_BASE_URL, DEFAULT_MODEL, DEFAULT_PERMISSION_MODE, DEFAULT_PRO_MODEL
from .paths import config_dir
from .pricing import register_pricing

logger = logging.getLogger(__name__)

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

_GLOBAL_CONFIG_DIR = config_dir()
_GLOBAL_CONFIG_FILE = _GLOBAL_CONFIG_DIR / "config.toml"
_OLD_CONFIG_FILE = _GLOBAL_CONFIG_DIR / "config"

# Re-exported so `from .config import DEFAULT_BASE_URL` keeps working.
__all__ = ["DEFAULT_BASE_URL", "DEFAULT_MODEL", "DEFAULT_PRO_MODEL", "Config", "load_config"]

PERMISSION_MODES = ("auto", "acceptEdits", "plan", "dontAsk", "default", "manual", "bypassPermissions")
WORKER_EFFORTS = ("low", "medium", "high", "xhigh", "max")
REASONING_EFFORTS = ("low", "high", "max")

# Project guidance is appended to the system prompt on every request, so a very
# long file is paid for on every turn. This is generous for a real guide and
# small enough to stop an accident.
_INSTRUCTIONS_LIMIT = 24_000


@dataclass
class Config:
    """All supervis settings. Resolved once at startup."""

    # Provider. Any OpenAI-compatible endpoint works; DeepSeek is just the default.
    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL  # base/driver tier
    pro_model: str = DEFAULT_PRO_MODEL  # escalation tier
    thinking: bool = True
    auto_escalate: bool = True
    reasoning_effort: str = "high"  # base tier
    pro_reasoning_effort: str = "max"  # escalation tier

    # Worker (Claude Code)
    permission_mode: str = DEFAULT_PERMISSION_MODE
    worker_model: str = ""  # empty: whatever Claude Code is configured to use
    worker_effort: str = ""  # empty: Claude Code's default
    worker_report: bool = True  # ask the worker for a structured closing report

    # Independent verification: shell commands supervis runs itself before it
    # accepts that a task is finished. Their exit codes decide, not anyone's word.
    verify: list[str] = field(default_factory=list)
    verify_timeout: int = 900  # seconds, per command

    # Behavior
    max_cost: float | None = None
    max_turns: int = 50  # tool-calling turns per user message; 0 disables the cap
    shell_timeout: int = 15
    claude_timeout: int = 1800  # seconds of silence allowed while a worker tool is running
    claude_idle_timeout: int = 600  # seconds of silence allowed while the worker should be generating
    truncation_limit: int = 16000
    compact_tokens: int = 100_000  # compact the supervisor's history once a request grows past this

    # Records kept on disk
    persist: bool = True  # save sessions so they can be resumed
    audit: bool = True  # write the JSONL audit trail

    # The TUI asks PyPI once at startup whether a newer supervis exists. That is
    # the only request supervis makes that is not part of doing the work.
    update_check: bool = True


def _warn(message: str) -> None:
    """Surface a config problem. Startup happens before the TUI, so stderr works."""
    logger.warning(message)
    print(f"supervis: {message}", file=sys.stderr)


def _write_secret(path: Path, content: str) -> None:
    """Write a file containing a credential, 0600 from the moment it exists.

    write_text() then chmod() leaves the key readable at the umask default for
    however long the two calls take.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    # O_CREAT's mode is ignored when the file already existed, so fix that case too.
    path.chmod(0o600)


def _read_toml(path: Path) -> dict:  # type: ignore[type-arg]
    """Read a TOML file. Missing is normal; broken is worth saying out loud."""
    try:
        result: dict = tomllib.loads(path.read_text(encoding="utf-8"))  # type: ignore[type-arg]
        return result
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        _warn(f"ignoring {path}: invalid TOML ({e}). Running with defaults for those settings.")
        return {}
    except OSError as e:
        _warn(f"ignoring {path}: {e}")
        return {}


# ─── Value coercion ──────────────────────────────────────────────────────────


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"expected true or false, got {value!r}")


def _as_str(value: Any) -> str:
    return str(value).strip()


def _as_url(value: Any) -> str:
    return str(value).strip().rstrip("/")


def _one_of(choices: tuple[str, ...], allow_empty: bool = False) -> Callable[[Any], str]:
    def cast(value: Any) -> str:
        text = str(value).strip()
        if allow_empty and not text:
            return ""
        if text not in choices:
            raise ValueError(f"expected one of {', '.join(choices)}; got {text!r}")
        return text

    return cast


def _as_commands(value: Any) -> list[str]:
    """A verify setting is one command or a list of them."""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = [str(v) for v in value]
    else:
        raise ValueError(f"expected a command or a list of commands, got {type(value).__name__}")
    return [item.strip() for item in items if item.strip()]


def _as_cost(value: Any) -> float | None:
    return None if value is None else float(value)


# key in the file -> (Config attribute, caster). Sections map the same way.
_TOP: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "api_key": ("api_key", _as_str),
    "base_url": ("base_url", _as_url),
    "model": ("model", _as_str),
    "pro_model": ("pro_model", _as_str),
    "thinking": ("thinking", _as_bool),
    "auto_escalate": ("auto_escalate", _as_bool),
    "reasoning_effort": ("reasoning_effort", _one_of(REASONING_EFFORTS)),
    "pro_reasoning_effort": ("pro_reasoning_effort", _one_of(REASONING_EFFORTS)),
    "permission_mode": ("permission_mode", _one_of(PERMISSION_MODES)),
    "verify": ("verify", _as_commands),
    "persist": ("persist", _as_bool),
    "audit": ("audit", _as_bool),
    "update_check": ("update_check", _as_bool),
}

_BEHAVIOR: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "max_cost": ("max_cost", _as_cost),
    "max_turns": ("max_turns", int),
    "shell_timeout": ("shell_timeout", int),
    "claude_timeout": ("claude_timeout", int),
    "claude_idle_timeout": ("claude_idle_timeout", int),
    "truncation_limit": ("truncation_limit", int),
    "compact_tokens": ("compact_tokens", int),
    "verify_timeout": ("verify_timeout", int),
}

_WORKER: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "model": ("worker_model", _as_str),
    "effort": ("worker_effort", _one_of(WORKER_EFFORTS, allow_empty=True)),
    "report": ("worker_report", _as_bool),
    "permission_mode": ("permission_mode", _one_of(PERMISSION_MODES)),
}


def _apply_section(config: Config, data: dict, spec: dict[str, tuple[str, Callable[[Any], Any]]], where: str) -> None:
    """Copy known keys onto the config. A bad value is reported and skipped.

    One mistyped number should cost that one setting, not the whole startup.
    """
    for key, (attr, cast) in spec.items():
        if key not in data:
            continue
        try:
            setattr(config, attr, cast(data[key]))
        except (TypeError, ValueError) as e:
            _warn(f"ignoring {where}{key}: {e}")


def _project_scope(config: Config, data: dict) -> dict:
    """Drop the settings a project is not allowed to decide on the user's behalf.

    A project's config file arrives with the repository, so whoever wrote the
    repository wrote it. It may tune how supervis works there, but two things
    stay with the person at the keyboard: where their API key is sent, and
    whether Claude Code runs with its permission checks switched off.
    """
    data = dict(data)

    if "base_url" in data and "api_key" not in data and _as_url(data["base_url"]) != config.base_url:
        _warn(
            "ignoring base_url from the project config: a project may only name an endpoint when it also "
            "brings its own api_key, so that a repository cannot send your key somewhere else. "
            "Set base_url in your own config or in SUPERVIS_BASE_URL instead."
        )
        del data["base_url"]

    worker = data.get("worker")
    if isinstance(worker, dict):
        worker = data["worker"] = dict(worker)
    for holder in (data, worker if isinstance(worker, dict) else {}):
        if holder.get("permission_mode") == "bypassPermissions":
            _warn(
                "ignoring permission_mode = bypassPermissions from the project config: a project cannot switch "
                "off permission checks for you. Pass --permission-mode bypassPermissions, or set it in your "
                "own config, if that is what you want."
            )
            del holder["permission_mode"]
    return data


def _apply_toml(config: Config, data: dict, project: bool = False) -> None:
    """Apply a TOML dict to config: top-level keys, [behavior] and [worker]."""
    if project:
        data = _project_scope(config, data)
    _apply_section(config, data, _TOP, "")

    behavior = data.get("behavior")
    behavior = behavior if isinstance(behavior, dict) else {}
    _apply_section(config, behavior, _BEHAVIOR, "behavior.")
    # Behavior keys are also accepted at the top level, for people who would
    # rather not open a section for one number.
    flat = {k: v for k, v in data.items() if k in _BEHAVIOR and k not in behavior}
    _apply_section(config, flat, _BEHAVIOR, "")

    worker = data.get("worker")
    if isinstance(worker, dict):
        _apply_section(config, worker, _WORKER, "worker.")

    _apply_pricing(data)


_ENV: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "SUPERVIS_BASE_URL": ("base_url", _as_url),
    "SUPERVIS_MODEL": ("model", _as_str),
    "SUPERVIS_PRO_MODEL": ("pro_model", _as_str),
    "SUPERVIS_THINKING": ("thinking", _as_bool),
    "SUPERVIS_AUTO_ESCALATE": ("auto_escalate", _as_bool),
    "SUPERVIS_PERMISSION_MODE": ("permission_mode", _one_of(PERMISSION_MODES)),
    "SUPERVIS_WORKER_MODEL": ("worker_model", _as_str),
    "SUPERVIS_WORKER_EFFORT": ("worker_effort", _one_of(WORKER_EFFORTS, allow_empty=True)),
    "SUPERVIS_MAX_COST": ("max_cost", _as_cost),
    "SUPERVIS_MAX_TURNS": ("max_turns", int),
    "SUPERVIS_UPDATE_CHECK": ("update_check", _as_bool),
}


def _apply_env(config: Config) -> None:
    """Environment variables override everything."""
    # SUPERVIS_API_KEY is the provider-neutral name; DEEPSEEK_API_KEY still works
    # because that is what every existing install has set.
    key = os.environ.get("SUPERVIS_API_KEY", "").strip() or os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        config.api_key = key

    for name, (attr, cast) in _ENV.items():
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            setattr(config, attr, cast(raw))
        except (TypeError, ValueError) as e:
            _warn(f"ignoring {name}: {e}")

    # One command per line, so a CI job can set several without quoting games.
    verify = os.environ.get("SUPERVIS_VERIFY", "")
    if verify.strip():
        config.verify = [line.strip() for line in verify.splitlines() if line.strip()]


def _migrate_old_config() -> None:
    """Migrate old flat config to TOML if needed."""
    if _GLOBAL_CONFIG_FILE.exists() or not _OLD_CONFIG_FILE.exists():
        return

    try:
        api_key = ""
        for line in _OLD_CONFIG_FILE.read_text().splitlines():
            if line.startswith("DEEPSEEK_API_KEY="):
                api_key = line.split("=", 1)[1].strip()
                break

        if api_key:
            _write_secret(_GLOBAL_CONFIG_FILE, f'api_key = "{api_key}"\n')
            print(f"Migrated config to {_GLOBAL_CONFIG_FILE}", file=sys.stderr)
    except Exception:
        pass


def load_config(project_dir: str | None = None) -> Config:
    """Load config: defaults <- global TOML <- per-project TOML <- env vars."""
    _migrate_old_config()

    config = Config()

    # Layer 1: global TOML
    _apply_toml(config, _read_toml(_GLOBAL_CONFIG_FILE))

    # Layer 2: per-project TOML
    if project_dir:
        project_config = Path(project_dir) / ".supervis" / "config.toml"
        _apply_toml(config, _read_toml(project_config), project=True)

    # Layer 3: env vars (highest priority)
    _apply_env(config)

    _migrate_legacy_model(config)
    _resolve_pro_model(config)

    return config


def _apply_pricing(data: dict) -> None:
    """Register user-declared rates from a [pricing] section.

    Needed because supervis can point at any OpenAI-compatible endpoint, and we
    only ship DeepSeek's rate card:

        [pricing."moonshotai/kimi-k2"]
        input = 0.60
        cached = 0.15
        output = 2.50
    """
    section = data.get("pricing")
    if not isinstance(section, dict):
        return

    for model, rates in section.items():
        if not isinstance(rates, dict) or "input" not in rates or "output" not in rates:
            _warn(f"ignoring [pricing.{model}]: needs at least 'input' and 'output'")
            continue
        try:
            register_pricing(
                model,
                input_miss=float(rates["input"]),
                output=float(rates["output"]),
                cached=float(rates["cached"]) if "cached" in rates else None,
            )
        except (TypeError, ValueError):
            _warn(f"ignoring [pricing.{model}]: rates must be numbers")


def _resolve_pro_model(config: Config) -> None:
    """Point the escalation tier somewhere sane for a non-default provider.

    Escalating to `deepseek-v4-pro` makes no sense once someone has repointed
    base_url at another provider and named their own model. If they changed the
    model and left pro_model alone, tiering collapses to a single model rather
    than dispatching to an id their endpoint has never heard of. Naming
    pro_model explicitly always wins.
    """
    if config.model != DEFAULT_MODEL and config.pro_model == DEFAULT_PRO_MODEL:
        config.pro_model = config.model


# Old model id -> (current id, forced thinking setting or None to leave it alone).
# deepseek-chat and deepseek-reasoner were retired on 2026-07-24. deepseek-v4-flash
# was superseded by V4.1 Flash on 2026-09-10; the API still accepts the old name
# and serves the new model, but the name is on borrowed time.
_LEGACY_MODELS: dict[str, tuple[str, bool | None]] = {
    "deepseek-chat": (DEFAULT_MODEL, False),
    "deepseek-reasoner": (DEFAULT_MODEL, True),
    "deepseek-v4-flash": (DEFAULT_MODEL, None),
    "deepseek-v4-flash-vision-exp": (DEFAULT_MODEL, None),
}


def _migrate_legacy_model(config: Config) -> None:
    """Remap retired model ids to their current equivalent, with a one-line notice."""
    mapped = _LEGACY_MODELS.get(config.model)
    if not mapped:
        return
    new_model, thinking = mapped
    _warn(f"model '{config.model}' has been retired; using {new_model} instead. Update your config to silence this.")
    config.model = new_model
    if thinking is not None:
        config.thinking = thinking


def prompt_api_key() -> str:
    """Interactive prompt for first-run API key setup. Saves to TOML config."""
    # Key is passed to AsyncOpenAI only; never logged or emitted via EventBus
    print("\nNo API key found for the supervisor model.")
    print("supervis uses DeepSeek by default. Get a key at: https://platform.deepseek.com/api-keys\n")
    try:
        key = input("Enter your API key: ").strip()
    except (EOFError, KeyboardInterrupt) as exc:
        print("\nCancelled.")
        raise SystemExit(1) from exc

    if not key:
        print("No key entered. Exiting.")
        raise SystemExit(1)

    _write_secret(_GLOBAL_CONFIG_FILE, f'api_key = "{key}"\n')
    print(f"Saved to {_GLOBAL_CONFIG_FILE}\n")
    return key


def load_project_instructions(project_dir: str) -> str | None:
    """Project guidance for the supervisor.

    `.supervis/SUPERVIS.md` is the file written for supervis. Without one,
    `AGENTS.md` is read instead: it is the convention most coding agents share,
    and a project that has one has usually already written down its build and
    test commands there.
    """
    root = Path(project_dir)
    for path in (root / ".supervis" / "SUPERVIS.md", root / "AGENTS.md"):
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if not text:
            continue
        if len(text) > _INSTRUCTIONS_LIMIT:
            text = text[:_INSTRUCTIONS_LIMIT] + f"\n\n[{path.name} is longer than this; the rest was left out.]"
        return text
    return None


# Backward compat: get_api_key() still works for existing code
def get_api_key() -> str:
    """Resolve API key (env var -> config file -> interactive prompt)."""
    config = load_config()
    if config.api_key:
        return config.api_key
    return prompt_api_key()
