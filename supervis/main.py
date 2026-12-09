"""CLI entry point."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from . import __version__

_CLAUDE_MISSING = (
    "Claude Code CLI not found on PATH.\n"
    "supervis drives `claude` as a local subprocess, so it has to be installed first:\n"
    "  https://code.claude.com/docs/en/setup"
)

_PERMISSION_MODES = ("auto", "acceptEdits", "plan", "dontAsk", "default", "manual", "bypassPermissions")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="supervis",
        description="A supervisor model that drives Claude Code through your project and checks the result.",
        epilog=(
            "Headless exit codes: 0 done, 1 error, 2 needs a person (blocked, stuck or verify still failing), "
            "3 stopped by a limit (max turns or max cost), 130 interrupted."
        ),
    )
    parser.add_argument(
        "project_dir",
        nargs="?",
        default=None,
        metavar="DIRECTORY",
        help="project to work in (default: current directory)",
    )
    parser.add_argument(
        "-p",
        "--print",
        dest="prompt",
        nargs="?",
        const="-",
        default=None,
        metavar="PROMPT",
        help="run one task without the TUI and exit; with no PROMPT, or '-', the task is read from stdin",
    )
    parser.add_argument(
        "--output-format",
        choices=("text", "json", "stream-json"),
        default="text",
        help="with -p: text (default), one JSON result, or JSON lines as events happen",
    )
    parser.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const="",
        default=None,
        metavar="SESSION",
        help="resume a saved session by id or id prefix; with no id, the most recent one for this project",
    )
    parser.add_argument(
        "-c",
        "--continue",
        dest="continue_last",
        action="store_true",
        help="resume the most recent session for this project",
    )
    parser.add_argument("--sessions", action="store_true", help="list saved sessions for this project and exit")
    parser.add_argument(
        "--permission-mode",
        choices=_PERMISSION_MODES,
        default=None,
        help="permission mode Claude Code runs in (default: auto, or permission_mode from config)",
    )
    parser.add_argument(
        "--verify",
        action="append",
        default=None,
        metavar="COMMAND",
        help="a command that must exit 0 before a task counts as done; repeatable, replaces verify from config",
    )
    parser.add_argument("--max-turns", type=int, default=None, metavar="N", help="cap on supervisor turns per task")
    parser.add_argument("--max-cost", type=float, default=None, metavar="USD", help="cap on supervisor API spend")
    parser.add_argument("--no-save", action="store_true", help="do not save this session or write its audit log")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="write debug-level logs, and mirror them to stderr",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"supervis {__version__}",
    )
    return parser


def _fail(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr)
    sys.exit(code)


def _list_sessions(project_dir: str) -> None:
    from . import store

    entries = store.list_sessions(project_dir)
    if not entries:
        print(f"No saved sessions for {project_dir}")
        return
    for entry in entries:
        print(store.describe(entry))


def _read_prompt(value: str) -> str:
    if value != "-":
        return value.strip()
    if sys.stdin.isatty():
        _fail("supervis -p needs a task: pass it as an argument or pipe it on stdin.")
    return sys.stdin.read().strip()


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    project_dir = str(Path(args.project_dir or os.getcwd()).resolve())
    if not Path(project_dir).is_dir():
        _fail(f"Directory not found: {project_dir}")

    os.chdir(project_dir)

    # Set up logging before anything else
    from .logging_config import setup_logging

    setup_logging(debug=args.debug)

    if args.sessions:
        _list_sessions(project_dir)
        return

    headless = args.prompt is not None
    prompt = _read_prompt(args.prompt) if headless else ""
    if headless and not prompt:
        _fail("supervis -p needs a non-empty task.")

    # Nothing to supervise without the worker. Fail here with something readable
    # instead of burying a FileNotFoundError in the first tool result.
    from .claude import AUTO_MODE_MIN, claude_available, claude_version

    if not claude_available():
        _fail(_CLAUDE_MISSING)

    # Load config (TOML, layered), then let the command line have the last word.
    from .config import load_config, load_project_instructions, prompt_api_key

    config = load_config(project_dir)
    if args.permission_mode:
        config.permission_mode = args.permission_mode
    if args.verify is not None:
        config.verify = [command.strip() for command in args.verify if command.strip()]
    if args.max_turns is not None:
        config.max_turns = args.max_turns
    if args.max_cost is not None:
        config.max_cost = args.max_cost
    if args.no_save:
        config.persist = False
        config.audit = False

    version = claude_version()
    if config.permission_mode == "auto" and version is not None and version < AUTO_MODE_MIN:
        # An older Claude Code does not review tool calls in a headless auto run,
        # it denies them, and the worker would get nothing done. Say so rather
        # than quietly switching to a mode that checks nothing.
        found = ".".join(str(part) for part in version)
        needed = ".".join(str(part) for part in AUTO_MODE_MIN)
        _fail(
            f"Claude Code {found} is too old for permission mode 'auto' in unattended runs (needs {needed}).\n"
            "Update it with `claude update`, or choose another mode: --permission-mode acceptEdits, or\n"
            "--permission-mode bypassPermissions to run with no permission checks as supervis 1.x did."
        )

    # Resolve API key if not in config or env
    if not config.api_key:
        if headless:
            _fail("No API key. Set SUPERVIS_API_KEY (or DEEPSEEK_API_KEY), or run supervis once interactively.")
        config.api_key = prompt_api_key()

    from .prompts import build_system_prompt

    system_prompt = build_system_prompt(
        project_instructions=load_project_instructions(project_dir),
        verify_commands=config.verify,
    )

    from . import store
    from .session import Session

    session = Session.from_config(config, project_dir)
    session.claude_version = version

    resumed = False
    if args.resume is not None or args.continue_last:
        saved = store.find(args.resume or None, project_dir)
        if saved is None:
            wanted = f"'{args.resume}'" if args.resume else "this project"
            _fail(f"No saved session found for {wanted}. `supervis --sessions` lists what there is.")
        assert saved is not None
        session.restore(saved, system_prompt)
        resumed = True
        if saved.get("project_dir") and saved["project_dir"] != project_dir:
            print(
                f"supervis: this session was started in {saved['project_dir']}; Claude Code keeps its "
                "conversations per directory, so the worker will start a fresh one here.",
                file=sys.stderr,
            )

    session.audit.write(
        "session_start",
        version=__version__,
        project_dir=project_dir,
        resumed=resumed,
        headless=headless,
        model=config.model,
        pro_model=config.pro_model,
        base_url=config.base_url,
        permission_mode=config.permission_mode,
        verify=config.verify,
        claude_version=".".join(str(part) for part in version) if version else None,
    )

    if headless:
        from .headless import run_headless

        sys.exit(asyncio.run(run_headless(session, system_prompt, prompt, args.output_format)))

    # Launch TUI
    from .app import SupervisApp

    app = SupervisApp(
        project_dir=project_dir,
        system_prompt=system_prompt,
        config=config,
        session=session,
        resumed=resumed,
    )
    app.run()


if __name__ == "__main__":
    main()
