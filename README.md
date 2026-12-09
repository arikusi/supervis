<p align="center">
  <img src="assets/logo.svg" width="300" alt="supervis">
</p>

<p align="center">
  <a href="https://pypi.org/project/supervis/"><img src="https://img.shields.io/pypi/v/supervis" alt="PyPI version"></a>
  <a href="https://pepy.tech/projects/supervis"><img src="https://static.pepy.tech/badge/supervis" alt="PyPI downloads"></a>
  <a href="https://pypi.org/project/supervis/"><img src="https://img.shields.io/pypi/pyversions/supervis" alt="Python"></a>
  <a href="https://github.com/arikusi/supervis/actions/workflows/ci.yml"><img src="https://github.com/arikusi/supervis/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <a href="https://deepwiki.com/arikusi/supervis"><img src="https://deepwiki.com/badge.svg" alt="Ask DeepWiki"></a>
</p>

<h3 align="center">A cheap model plans, Claude Code builds, your tests decide when it is done.</h3>

supervis is a command-line tool that puts a supervisor model in charge of [Claude Code](https://docs.anthropic.com/en/docs/claude-code). You give it a goal; it plans the work, sends Claude Code one step at a time, reads the resulting diff, runs your project's own checks, and reports done only when they pass. The supervisor is DeepSeek by default and can be any OpenAI-compatible endpoint. It runs as a terminal UI, or headless with `supervis -p "task"`, JSON output and exit codes for scripts and CI.

```bash
uv tool install supervis     # or: pipx install supervis
cd your-project
supervis -p "add a /health endpoint with a test" --verify "pytest -q"
```

## Why

Claude Code can read a codebase, write the change, run the build and fix what breaks. What it cannot do is decide for you that the job is finished. You are still the one who breaks the goal into steps, reads each result, notices that the tests were quietly skipped, and types the next prompt.

supervis does that part. A supervisor model holds the goal and a plan, directs Claude Code step by step, and treats every "all tests pass" as a claim to be checked. The checking is done by commands you choose, run by supervis itself, judged by exit code. The supervisor costs a fraction of a cent per turn because it directs and reviews; it does not read your whole repository.

## What a run looks like

A real run, trimmed. Progress goes to stderr, the answer to stdout.

```
$ supervis -p "Add a multiply(a, b) function to calc.py and a unit test for it in test_calc.py. Keep the existing style." \
    --verify "python -m unittest -q"
supervis: I'll start by having Claude Code look at the existing code so the new function matches its style.
┌─ Claude Code  Explore this project briefly and report back: what files exist, and the full contents of calc.py ...
│ ↳ Bash: git ls-files && ls -la && echo ---CALC--- && cat calc.py &&
│ ...
└─ done (1 tool calls)
supervis: Clear picture: plain `unittest`, typed functions, no docstrings. One step to implement.
┌─ Claude Code  Add a `multiply(a, b)` function to calc.py and a unit test for it in test_calc.py. Requirements: ...
│ ↳ Edit: calc.py
│ ↳ Edit: test_calc.py
│ ↳ Bash: python -m unittest -q 2>&1; echo "exit=$?"; git diff
│ I added `multiply` to `calc.py` and `test_multiply` to `test_calc.py`. `python -m unittest -q` passes.
│ ...
└─ done (3 tool calls)
  [git diff (changes this session)]
verify: running 1 command(s)
verify: 1/1 checks passed
[done · verify 1/1 checks passed · in 16.5k  14.6k cached · out 0.6k · $0.0007 · claude ≈$0.63 · session ef86b8f1b4e3]
```

The last three steps are the point. The supervisor read the diff itself, supervis ran the verify command itself, and the run ended as `done` with exit code 0 because that command exited 0. Had it failed, the output would have gone back to the supervisor with the instruction to get it fixed.

The same flow in the terminal UI, with the plan the supervisor keeps (an illustration: real rendering, scripted events):

<p align="center">
  <img src="assets/tui.svg" alt="supervis terminal UI showing a worker run, the verify result and the plan panel" width="100%">
</p>

## Install

```bash
uv tool install supervis
# or
pipx install supervis
```

You need two things:

* [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installed and logged in. A subscription is enough; supervis runs the `claude` CLI as a local subprocess and needs no Anthropic API key. Version 2.1.302 or newer for the default permission mode.
* An API key for the supervisor model: [DeepSeek](https://platform.deepseek.com/api-keys) by default, or any other OpenAI-compatible endpoint.

Python 3.10 or newer, on Linux or macOS. On Windows, use WSL.

```bash
export SUPERVIS_API_KEY=sk-...     # DEEPSEEK_API_KEY works too
cd your-project
supervis
```

Without a key in the environment, the first interactive start asks for one and saves it to `~/.config/supervis/config.toml`.

## Verify commands

This is the setting that matters most. Tell supervis how your project proves that it works:

```toml
# .supervis/config.toml
verify = ["ruff check .", "pytest -q"]
```

or per run with `--verify "pytest -q"` (repeatable), or through `SUPERVIS_VERIFY` with one command per line.

A run cannot end as `done` while any of them fails. supervis runs the commands itself, in order, and looks at the exit codes. Nobody's description of the result is consulted.

* A failing check sends its output back to the supervisor, which has to get it fixed or stop as `blocked`. After three bounces the run ends as `verify_failed` instead of looping.
* The commands run only when there is something to check. supervis fingerprints the working tree around every step, so a step that only read code does not start the test suite again.
* Each command has a timeout (`verify_timeout`, 900 seconds) and runs in its own process group, so a hung test runner is killed along with its children.
* The supervisor can also call `review_changes` to read the diff of everything that changed since the session started. Its instructions tell it to look for the things that make a red check green without fixing anything: a deleted test, a loosened assertion, a swallowed error.

Without verify commands supervis still works. The TUI points it out at startup, and the only check left is the supervisor's own reading of the diff.

## Headless mode

```bash
supervis -p "fix the failing test in tests/test_auth.py" --verify "pytest -q"
echo "update the changelog for the last three commits" | supervis -p
supervis -p "bump the minimum Python to 3.11" --output-format json > result.json
```

`-p` runs one task and exits. It never prompts: a missing API key is an error, and a permission Claude Code would have asked for is denied.

| Exit code | Meaning |
|-----------|---------|
| 0 | done |
| 1 | error (bad key, API failure, Claude Code missing) |
| 2 | needs a person: blocked, stuck, or verify still failing |
| 3 | stopped by a limit: `--max-turns` or `--max-cost` |
| 130 | interrupted |

`--output-format text` (the default) prints progress to stderr and the final answer to stdout. `json` prints one object to stdout and nothing else:

```json
{
  "type": "result",
  "status": "done",
  "ok": true,
  "exit_code": 0,
  "summary": "Added `divide(a, b)` to calc.py and two tests for it. ...",
  "turns": 3,
  "session_id": "a43da6cd386b",
  "claude_session_id": "10ce09fe-0920-43d4-9308-03883d2b0b6a",
  "verify": {
    "ok": true,
    "checks": [{"command": "python -B -m unittest -q", "exit_code": 0, "seconds": 0.06, "note": ""}]
  },
  "plan": [],
  "cost": {
    "supervisor_usd": 0.002698,
    "input_tokens": 30881,
    "cached_input_tokens": 21632,
    "output_tokens": 2077,
    "worker_usd_estimate": 4.2247,
    "worker_runs": 3
  }
}
```

`stream-json` prints one JSON line per event as it happens (supervisor turns, worker tool calls, plan updates, verify results) and the same result object last.

In CI, give it a budget and a turn cap so a bad day stays cheap:

```bash
supervis -p "$TASK" --verify "make test" --max-turns 30 --max-cost 0.50 --output-format json
```

## Sessions

Every run is saved. Pick one up later, from the TUI or headless:

```bash
supervis --sessions              # list this project's sessions
supervis --continue              # resume the most recent one
supervis --resume a43da6         # resume by id or unique prefix
supervis -p "now add divide" -c  # continue headless
```

A resumed session keeps its conversation, plan, costs and the Claude Code conversation it was driving, so the worker still remembers the earlier steps. If that Claude Code conversation is gone, the step runs in a fresh one and the supervisor is told so.

Alongside each session supervis writes an audit log, one JSON object per line: every supervisor turn with its model and token counts, every worker run with its status and cost, every tool call, every verify result. Files live in `~/.local/share/supervis/` and are created 0600. `--no-save` turns both off for a run. See [SECURITY.md](SECURITY.md) for what is in them.

## Permission modes

supervis passes a permission mode to Claude Code and otherwise stays out of the way.

| Mode | What Claude Code may do unasked |
|------|-------------------------------|
| `auto` (default) | Whatever its classifier judges safe for the task; risky actions are blocked |
| `acceptEdits` | Edit files; shell commands outside its allow rules are denied |
| `plan` | Read and plan, change nothing |
| `dontAsk`, `default`, `manual` | Only what your Claude Code permission rules allow |
| `bypassPermissions` | Everything, with no checks |

Set it with `--permission-mode`, `permission_mode` in your config, `SUPERVIS_PERMISSION_MODE`, or `/permissions` in the TUI. Since nobody is there to answer a prompt, an action that would have asked is denied, the supervisor is told which one, and it has to find another route or stop as `blocked`.

`bypassPermissions` was the only mode before 2.0. It is still there for containers and throwaway checkouts, but supervis never picks it for you, and a project's config file cannot turn it on. It is also the only mode in which the supervisor gets a shell of its own.

## Getting better results

supervis is only as good as the context it gets. Onboard it the way you would a new developer:

```bash
mkdir -p .supervis
cat > .supervis/SUPERVIS.md << 'EOF'
Tech stack: Next.js 15, TypeScript, PostgreSQL, Tailwind CSS.
Follow the plan in PLAN.md.
Use the existing auth patterns in src/lib/auth.
Never touch the migrations directory without asking.
EOF
```

If there is no `.supervis/SUPERVIS.md`, supervis reads `AGENTS.md` instead, so a project that already documents itself for coding agents needs nothing extra. Claude Code keeps reading its own `CLAUDE.md` as usual.

You are talking to a lead, not to an editor. Say what you want and how you will know it is right:

```
Add JWT authentication with a login endpoint and protect every route under /api.
Existing tests must keep passing and the new endpoint needs tests of its own.
```

You can type while it works. A message sent during a run reaches the supervisor before its next step, so "use port 8080" or "stop, wrong branch" lands in time to matter. `Ctrl+Z` interrupts the run outright.

## Commands

| Command | What it does |
|---------|--------------|
| `/plan` | Show the supervisor's plan |
| `/verify` | Run the verify commands now |
| `/status` | Model, permission mode, cost, plan progress, session id |
| `/permissions [mode]` | Show or change Claude Code's permission mode |
| `/worker [model <name> \| effort <level> \| new]` | Show or set the worker's model and effort, or start a fresh worker conversation |
| `/model flash \| pro \| auto` | Pin a supervisor model or return to automatic tiering (`flash-fast`, `pro-fast` skip thinking) |
| `/auto on \| off` | Toggle automatic escalation to the pro model |
| `/compact` | Compact the conversation now |
| `/sessions` | List saved sessions for this project |
| `/budget` | Cost against the budget limit |
| `/config` | Current settings, with the API key masked |
| `/export md \| json` | Export the conversation to a file |
| `/undo` | Set uncommitted changes aside with `git stash` |
| `/reasoning` | Toggle display of the supervisor's reasoning |
| `/queue`, `/cancel [N]` | Show or cancel messages waiting for the supervisor |
| `/update` | Check for a new supervis release |
| `/reset` | Start a new session (the old one stays resumable) |

`Ctrl+Z` interrupts the run. `Ctrl+Q` quits. Up and down cycle through input history.

## Model tiering and self-correction

The supervisor runs on two models and picks per turn. Routine steps use the base model (`deepseek-flash`). It moves to the pro model (`deepseek-v4-pro`) in two cases:

1. **It asks.** Facing a decision that is hard in itself, the supervisor calls `escalate` and its next step runs on pro.
2. **It is stuck.** When Claude Code fails twice in a row, a verify check stays red, or the same step keeps being sent, supervis escalates on its own and tells the supervisor to stop, find the root cause and re-plan.

Once things recover it drops back to the base model. After five attempts that fail the same way the run ends as `stuck` rather than grinding on, and your next message is answered by pro. `max_turns` (default 50) caps how many supervisor turns one request may take, whatever else happens.

`/model pro` pins a model, `/model auto` hands the choice back, `/auto off` disables automatic escalation.

## Configuration

Settings are layered: built-in defaults, then `~/.config/supervis/config.toml`, then `.supervis/config.toml` in the project, then environment variables, then command-line flags.

<details>
<summary>Every setting, with its default</summary>

```toml
# Supervisor model
api_key = "sk-..."
base_url = "https://api.deepseek.com"   # any OpenAI-compatible endpoint
model = "deepseek-flash"                # base tier
pro_model = "deepseek-v4-pro"           # escalation tier
thinking = true
auto_escalate = true
reasoning_effort = "high"               # base tier: low, high or max
pro_reasoning_effort = "max"            # escalation tier

# Worker and checks
permission_mode = "auto"
verify = []                             # commands that must exit 0 before a run is done

# Records
persist = true                          # save sessions for --resume
audit = true                            # write the JSONL audit log
update_check = true                     # ask PyPI at TUI start whether a newer release exists

[worker]
model = ""                              # empty: whatever Claude Code is configured to use
effort = ""                             # low, medium, high, xhigh or max; empty: Claude Code's default
report = true                           # ask the worker for a structured closing report

[behavior]
max_cost = 1.00                         # no limit unless you set one
max_turns = 50                          # supervisor turns per request; 0 disables the cap
verify_timeout = 900                    # seconds per verify command
claude_idle_timeout = 600               # silence allowed while Claude Code should be generating
claude_timeout = 1800                   # silence allowed while one of its tools is running
compact_tokens = 100000                 # compact the history once a request grows past this
truncation_limit = 16000                # characters of worker output passed to the supervisor
shell_timeout = 15

# Rates for a model supervis has no price for. USD per 1M tokens.
[pricing."moonshotai/kimi-k2"]
input = 0.60
cached = 0.15
output = 2.50
```
</details>

**Environment variables:** `SUPERVIS_API_KEY` (or `DEEPSEEK_API_KEY`), `SUPERVIS_BASE_URL`, `SUPERVIS_MODEL`, `SUPERVIS_PRO_MODEL`, `SUPERVIS_THINKING`, `SUPERVIS_AUTO_ESCALATE`, `SUPERVIS_PERMISSION_MODE`, `SUPERVIS_VERIFY`, `SUPERVIS_WORKER_MODEL`, `SUPERVIS_WORKER_EFFORT`, `SUPERVIS_MAX_COST`, `SUPERVIS_MAX_TURNS`, `SUPERVIS_UPDATE_CHECK`, `SUPERVIS_DATA_DIR`.

**What a project's config may not do.** `.supervis/config.toml` arrives with the repository. It can set verify commands and tune behavior, but it cannot set `base_url` without bringing its own `api_key`, and it cannot set `bypassPermissions`. Both are ignored with a warning. Verify commands from a project file do run on your machine, so treat that file like the project's Makefile.

**The two worker timeouts are idle timeouts,** not caps on run time. Claude Code prints nothing while a tool runs, so a full test suite or a container build is minutes of healthy silence; that gets the long clock. Silence while it should be generating gets the short one. Either way supervis kills the process and hands the supervisor whatever arrived before the stall.

A config file with a syntax error is reported at startup. A single bad value costs that one setting, not the whole file.

## Using a different provider

The supervisor speaks plain OpenAI chat-completions, so any endpoint that does the same works: OpenRouter, Moonshot, Zhipu, Together, a local vLLM or Ollama server.

```toml
base_url = "https://openrouter.ai/api/v1"
api_key = "sk-or-..."
model = "moonshotai/kimi-k2"
```

Three things change once you leave DeepSeek:

1. **Tiering collapses unless you set it up.** Name a `model` and leave `pro_model` alone, and both tiers point at your model. Set `pro_model` to get two tiers back.
2. **`thinking` and `reasoning_effort` go quiet.** They are DeepSeek request extensions and are only sent to a deepseek.com endpoint.
3. **Costs are counted, not priced,** until you add a `[pricing]` block. The status bar says `cost unknown` instead of quoting DeepSeek's rates for somebody else's model.

The supervisor needs a model that handles tool calling reliably. `/model <id>` accepts any model id when you are off DeepSeek.

## Cost

Two meters, shown separately.

**The supervisor** is billed by its provider. DeepSeek's rates per million tokens, off-peak: `deepseek-flash` $0.15 input, $0.003 cached input, $0.60 output; `deepseek-v4-pro` $0.66, $0.022, $1.98. Prices double on weekdays between 01:00 and 04:00 and between 06:00 and 10:00 UTC, and supervis accounts for that. The runs shown above cost the supervisor about a tenth of a cent each. `max_cost` caps this meter: a warning at 80%, a stop at 100%.

**The worker** is Claude Code. supervis shows the figure Claude Code reports, at API list prices, as `claude ≈$0.63`. On a subscription nobody is billed that amount; it tells you how much of your allowance a run consumed. The first step of a fresh worker conversation is the expensive one. `[worker] model = "sonnet"` makes every step cheaper: the example above came to $0.63 with the worker on Sonnet and $2.51 on a larger default model.

## What it doesn't do

* It is not magic. A vague goal gets a vague result, and a verify command that does not test the feature proves nothing about it.
* It does not run workers in parallel. One Claude Code conversation, one step at a time.
* It does not sandbox anything. The permission mode is Claude Code's; supervis chooses it and reports denials.
* It does not commit, push or open pull requests unless your goal asks for that and the permission mode allows it.
* Tiering, thinking control and built-in prices are tuned for DeepSeek. Other providers work, with the differences listed above.

## Architecture

Event-driven and async. The agent loop, the worker and the tools emit typed events; the TUI and the headless printers subscribe and render. Logic never imports UI.

<details>
<summary>Modules</summary>

```
supervis/
  main.py           CLI: flags, preflight, resume, TUI or headless
  agent.py          supervisor API client, streaming, retries, the goal-driven loop
  claude.py         Claude Code subprocess: stream-json parsing, structured report, timeouts
  tools.py          the supervisor's tools: run_claude, update_plan, verify, review_changes, finish
  verify.py         runs verify commands with timeouts and process-group cleanup
  session.py        session state, cost tracking, tiering, stuck detection
  store.py          saved sessions
  audit.py          JSONL audit log
  headless.py       -p mode: text, json and stream-json output, exit codes
  orchestrator.py   TUI message loop
  app.py            Textual app: layout, key bindings, event bridge
  commands.py       slash commands
  memory.py         token-based conversation compaction
  prompts.py        the supervisor's system prompt
  config.py         TOML config, env vars, project-config scope rules
  pricing.py        per-model rates and peak hours
  events.py         event bus
  widgets/          OutputLog, StreamDisplay, PlanPanel, StatusBar, InputBar
```
</details>

## Upgrading from 1.x

2.0 changes defaults that matter. The full list is in the [changelog](CHANGELOG.md); the three that will surprise you:

1. Claude Code runs in `auto` permission mode instead of `bypassPermissions`. Pass `--permission-mode bypassPermissions` if you relied on the old behavior.
2. The Python package is `supervis`, not `supervisor`. The `supervis` command is unchanged.
3. A project's `.supervis/config.toml` can no longer redirect your API key or switch off permission checks.

The demo recorded for 1.x is still in [assets/](assets/) (`demo.svg`, `demo_1` to `demo_7`): one prompt, from an empty directory to a deployed [markdown notes app](https://github.com/arikusi/markdown-notes).

## Contributing

Issues and pull requests are welcome at [github.com/arikusi/supervis](https://github.com/arikusi/supervis). See [CONTRIBUTING.md](CONTRIBUTING.md) for the dev setup, and use [Discussions](https://github.com/arikusi/supervis/discussions) for questions and ideas. Security reports go through [SECURITY.md](SECURITY.md).

## License

MIT. Built by [arikusi](https://github.com/arikusi).
