# Contributing

Thanks for wanting to help. Here is how it works.

## Reporting issues

Open a GitHub issue. Describe what you did, what you expected, and what happened instead. A stack trace helps if there is one. `~/.local/share/supervis/supervis.log` holds the last few runs and is usually the fastest way to see what went wrong; the session's audit log in `~/.local/share/supervis/audit/` shows each step that led there. Read both before pasting, since they contain what was said in the session.

Security problems go through [SECURITY.md](SECURITY.md), not a public issue.

## Submitting changes

Fork the repo, make your changes, open a pull request. No formal process, no CLA.

A few things that make reviews easier:

* Keep changes focused. One thing per PR.
* If you are adding a new feature, briefly explain why in the PR description.
* If you are fixing a bug, link the issue.

## Project structure

```
supervis/
  main.py            CLI entry point: flags, startup preflight, resume, TUI or headless
  agent.py           supervisor API client, streaming, retry, the goal-driven loop
  claude.py          Claude Code subprocess, stream-json parsing, structured report
  tools.py           tool definitions and implementations for the supervisor
  verify.py          runs the project's verify commands
  session.py         Session, CostTracker, WorkerStats, model tiering, stuck detection
  store.py           saved sessions
  audit.py           JSONL audit log
  headless.py        -p mode: output formats and exit codes
  orchestrator.py    TUI message loop
  app.py             Textual App: layout, key bindings, event bridge
  commands.py        slash command registry
  memory.py          conversation compaction
  prompts.py         the supervisor's system prompt
  config.py          TOML config (global + per-project + env vars)
  pricing.py         per-model token rates
  paths.py           config and data directories
  events.py          EventBus + typed event definitions
  queue.py           user message queue with cancel/list support
  logging_config.py  rotating file log, optional stderr debug
  version_check.py   PyPI update checker
  widgets/           OutputLog, StreamDisplay, PlanPanel, StatusBar, InputBar
```

The rule that keeps the layers apart: business logic never imports UI. Modules like `agent.py`, `claude.py`, and `tools.py` call `emit()` with a typed event; `app.py` and `headless.py` subscribe and render. If you find yourself importing a widget into logic, that is the sign to add an event instead. Headless mode must keep working without Textual being imported at all.

Slash commands live in `commands.py` and register themselves with the `@register` decorator, so adding one is a single function.

Three things are easy to break without noticing:

1. **The verify gate.** Anything that can change the working tree has to mark the session dirty, or a run can end as `done` with nothing checked. `tools.py` fingerprints the tree around worker steps and the supervisor's shell for this reason.
2. **Project config scope.** A project's `.supervis/config.toml` is written by whoever wrote the repository. New settings that affect where credentials go or what runs unchecked belong in `_project_scope()` in `config.py`.
3. **stdout in headless mode.** It carries the answer and nothing else. Progress, warnings and errors go to stderr.

## Running locally

```bash
git clone https://github.com/arikusi/supervis
cd supervis
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,test]"
supervis
```

You will need the Claude Code CLI on your PATH and an API key for the supervisor model (`SUPERVIS_API_KEY`, DeepSeek by default). supervis checks for both at startup. The test suite needs neither.

## Checks

`make check` runs exactly what CI runs, in the same order. Individually:

```bash
make lint       # ruff check + ruff format --check
make typecheck  # mypy
make cov        # pytest with coverage and the floor enforced
```

The format check is not advisory — a PR that is not formatted will fail. `make format` fixes it.

There is a pre-commit config if you would rather catch it before the commit lands:

```bash
pre-commit install
```

## Running tests

```bash
make test
```

Two rules for the suite:

Tests are offline by design. No test makes a real API call or spawns a real Claude Code process. Anything that would touch the network is mocked. Keep it that way. `tests/conftest.py` points `SUPERVIS_DATA_DIR` at a temporary directory for every test, so nothing is written to your real sessions or audit logs, and pins pricing to off-peak so cost assertions do not depend on the time of day.

Coverage has a floor, set in `pyproject.toml` under `[tool.coverage.report]`. It is a ratchet: raise it when coverage climbs, never lower it to turn a red build green. Widget behavior is tested through Textual's `run_test()` harness rather than by poking at internals — see `tests/test_app.py` for the pattern.

CI runs the suite on Python 3.10 through 3.14.

## Questions

Open an issue or start a discussion. No stupid questions.
