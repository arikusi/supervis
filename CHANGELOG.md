# Changelog

## 2.0.0 (unreleased)

supervis used to hand Claude Code a prompt and believe whatever came back. 2.0 gives it a goal to hold on to and a way to check the result. The supervisor keeps a plan, the worker reports in a structured form, the project's own checks decide whether the work is finished, and the whole thing runs without a terminal UI when you want it to.

The loop, the worker layer and the session model were rewritten. Read the breaking changes before upgrading.

### Breaking

* **The import package is `supervis`, not `supervisor`.** The distribution was always called `supervis`, but it installed a top-level `supervisor/`, which is the import name of supervisord. Installed side by side, each overwrote the other. The `supervis` command is unchanged; only `import supervisor` and `python -m supervisor.main` break.
* **Claude Code no longer runs with `bypassPermissions` by default.** The default permission mode is `auto`, where Claude Code's classifier reviews each action. Headless auto mode needs Claude Code 2.1.302 or newer; on an older version supervis stops at startup and says so instead of quietly running unchecked. To get the old behavior back, pass `--permission-mode bypassPermissions` or set it in your own config.
* **The supervisor's own shell is only there under `bypassPermissions`.** In every other mode `run_shell` is not offered to the model. A supervisor that can run arbitrary commands would make the worker's permission mode meaningless.
* **A project's `.supervis/config.toml` can no longer do two things.** It cannot set `base_url` unless it brings its own `api_key`, so a repository cannot send your key to another server. It cannot set `permission_mode = "bypassPermissions"`. Both are ignored with a warning.
* **The default model is `deepseek-flash`** (DeepSeek V4.1 Flash). `deepseek-v4-flash` in an existing config is remapped with a one-line notice, like the older retired names.
* **`/model` lost the aliases `chat`, `chat-fast` and `reasoner`.** They named models DeepSeek retired in July. `flash`, `flash-fast`, `pro`, `pro-fast` and `auto` remain.
* **`/model` no longer restarts the Claude Code conversation.** Changing the supervisor's model has nothing to do with the worker's context. `/worker new` starts a fresh worker conversation when you want one.
* **`/undo` only stashes.** With a clean tree it used to run `git revert HEAD`, which reverts the last commit no matter who made it. It now sets uncommitted changes aside with `git stash` and says how to get them back.
* **DeepSeek's request extensions are sent by endpoint, not by model name.** `thinking` and `reasoning_effort` go out when `base_url` is a deepseek.com address. A model called `deepseek-something` on another provider no longer gets them.
* **Windows is no longer listed as supported.** It never worked: the worker and the verify runner rely on POSIX process groups. Use WSL.
* **`requirements.txt` is gone.** `pyproject.toml` is the only list of dependencies. Minimums are now `openai>=2.29` and `textual>=8.2`.

### Added

**A goal-driven loop**

* **A plan the supervisor keeps and you can see.** `update_plan` holds the steps and their status. The TUI shows it in a panel above the input, `/plan` prints it, and it survives compaction, so a long run does not forget where it is.
* **`finish` ends a run on purpose.** Status `done` or `blocked`, with a summary. A run now ends with an outcome: `done`, `blocked`, `verify_failed`, `stuck`, `max_turns`, `budget`, `error` or `interrupted`.
* **Verify commands.** `verify = ["ruff check .", "pytest -q"]` in config, `--verify` on the command line, or `SUPERVIS_VERIFY`. supervis runs them itself before it accepts `done`. Exit codes decide, not anyone's description of them. A red check sends the output back to the supervisor; after three bounces the run ends as `verify_failed` instead of looping. Each command has a timeout (`verify_timeout`, 900 seconds), runs in its own process group so a hung grandchild dies with it, and stops at once on Ctrl+Z. `/verify` runs them on demand.
* **`review_changes`.** The supervisor can read the diff of everything that changed since the session began, including new untracked files. Uncommitted work that was already there when the session started is left out of it.
* **The gate only runs when there is something to check.** supervis fingerprints the working tree before and after each worker step. A step that only read code does not trigger a re-verify, and the supervisor is told that nothing changed. The supervisor's own shell is fingerprinted the same way, so a change made there arms the gate too. When the supervisor has already run `verify`, seen green and touched nothing since, that result stands and the commands are not run a second time.
* **Stopping with work left over is not "done".** If the supervisor stops talking while its plan still has open steps, it gets one reminder; a second such stop ends the run as `blocked`.

**The worker**

* **Structured reports.** Claude Code is asked for a closing report through `--json-schema`: status (`done`, `blocked`, `failed`), summary, what it verified, open issues. Success is no longer guessed from the prose. The old phrase matching is kept only as a fallback for a run that produced no report.
* **Permission denials are visible.** When the permission mode denies an action, the supervisor sees which one and is told it did not happen.
* **Worker settings.** `[worker]` in config, `/worker` in the TUI: `model`, `effort` (`low` to `max`), `report`. The supervisor can also ask for a different effort on a single step.
* **`/permissions`** shows or changes the permission mode for the next step.
* **Two idle clocks.** `claude_idle_timeout` (600 seconds) applies while Claude Code should be generating, `claude_timeout` (1800 seconds) while one of its tools is running. A wedged process is noticed in ten minutes without killing a thirty-minute build. After a few quiet minutes the TUI says what the worker is waiting on.
* **A worker conversation that has disappeared is replaced.** If the Claude Code session to resume no longer exists, the step runs in a fresh one and the supervisor is told the worker has no memory of earlier steps.
* **The worker's closing summary is shown, briefly.** Up to ten lines of it under the step, in the TUI and in headless text output, and not at all when the worker already said the same thing in its own streamed text. Tool lines show paths relative to the project instead of absolute ones.
* **Worker cost is tracked.** Claude Code's own figure per run, shown as `claude ≈$0.42` and kept apart from the supervisor's API spend, because on a subscription nobody is billed that amount.

**Headless, sessions, audit**

* **`supervis -p "task"`** runs one task without the TUI. Progress goes to stderr, the answer to stdout. `--output-format json` prints a single result object; `stream-json` prints one JSON line per event and the result last. The task can come from stdin. Exit codes: 0 done, 1 error, 2 needs a person (blocked, stuck or verify still failing), 3 stopped by a limit, 130 interrupted. It never prompts for a key.
* **Sessions are saved** after every run to `~/.local/share/supervis/sessions/`. `--resume [id]`, `--continue` and `--sessions` on the command line, `/sessions` in the TUI. A resumed session gets the current system prompt and keeps its conversation, plan, costs and worker conversation. `/reset` starts a new session id and leaves the old one resumable.
* **An audit log,** one JSONL file per session in `~/.local/share/supervis/audit/`: each supervisor turn with model and token counts, each worker run with status and cost, each tool call, each verify result. `--no-save` turns both records off for a run; `persist = false` and `audit = false` do it permanently.
* **Messages typed during a run reach the supervisor between steps.** They used to wait for the whole run to end.
* **`--max-turns`, `--max-cost`, `--permission-mode`, `--verify`** on the command line, and matching `SUPERVIS_*` environment variables.

**Supervisor**

* **`reasoning_effort` and `pro_reasoning_effort`** (`low`, `high`, `max`). The base tier defaults to `high`, the escalation tier to `max`.
* **`AGENTS.md` is read** as project guidance when there is no `.supervis/SUPERVIS.md`. Either file is capped at 24,000 characters, since it is sent on every request.
* **`/compact`** compacts the conversation on demand.
* **`update_check = false`** (or `SUPERVIS_UPDATE_CHECK=0`) turns off the one PyPI request the TUI makes at startup.
* **SECURITY.md** states what is trusted, what leaves the machine and what is written to disk.

### Fixed

* **Compaction was counted in messages, not tokens.** Forty short messages triggered it while ten enormous ones did not. It now runs when a request's prompt passes `compact_tokens` (100,000). The summary keeps your recent requests verbatim and carries the plan across.
* **The summarizer's API calls were never billed.** Every compaction was spend the status bar did not show.
* **Worker cost would have been counted several times over.** Claude Code's `total_cost_usd` is cumulative across resumes of a conversation; the per-run slice is used now.
* **DeepSeek's peak hours were ignored.** Prices double on weekdays from 01:00 to 04:00 and 06:00 to 10:00 UTC, and the cost tracker now applies that. Rates were re-checked on 2026-12-09: flash $0.15 input, $0.003 cached, $0.60 output; pro $0.66, $0.022, $1.98 per million tokens, off-peak.
* **The supervisor's file tools could read outside the project.** `read_file`, `list_files` and `search_code` are confined to the project directory.
* **A prompt starting with a dash could be read as a flag.** The worker's prompt goes in over stdin, which also removes the argument-size limit for long prompts.
* **`/reset` during a run left the old run going,** writing into the session that had just been cleared. It is interrupted first. A message typed before `/reset` is no longer replayed into the fresh session.
* **A filename with a space in it broke the list of untracked files,** and a binary diff could raise a decode error.
* **The log file's path was fixed at import time,** handlers stacked up on repeated setup, and an unwritable data directory aborted startup. The file is created 0600 and logs at INFO unless `--debug` is given.
* **The status bar lost the cost on a narrow terminal.** At 80 columns the line was cut off on the right, where the cost is. It now drops the token counts first and keeps the money.
* **The update check blocked the event loop** for as long as PyPI took to answer. It runs in a thread, and the upgrade hint names `uv tool upgrade` next to `pipx upgrade`.
* **Session, audit and log files are created 0600.**

### Changed

* The supervisor's module is `agent.py`, not `deepseek.py`. It has not been DeepSeek-only since 1.3.0.
* The system prompt was rewritten around goals, evidence and stopping. It tells the supervisor that a report is a claim and a diff is evidence.
* A plain answer ends the run without the gate. If no tool ran, there is nothing to verify, and a question about the code should not start the test suite.
* The log file defaults to INFO. Message previews moved to DEBUG.
* CI and the dev tooling moved to current releases: openai 3.x (built on httpx2), Textual 8.2, pytest 9, ruff 0.17, mypy 2. The suite no longer imports `httpx`.
* CI gained three jobs: one that installs the oldest dependency versions `pyproject.toml` allows and runs the suite against them, one on macOS (reporting only, for now), and a wheel smoke test that installs the built package and runs it. The dependency audit now resolves and audits supervis's own dependencies; before, it installed `pip-audit` into an empty environment and audited that. Workflows run with a read-only token.
* PEP 639 license metadata (`license = "MIT"`), which needs setuptools 77 or newer to build.

### Housekeeping

Tests 294 to 723, coverage 87% to 96%. New suites for the verify runner, the session store, the audit log, headless mode, the prompts and the plan panel. Headless mode is tested not to import Textual.

## 1.3.0 (2026-08-02)

Safety rails, any OpenAI-compatible provider, and the test suite that should have been there already.

### Added

* **`base_url` is configurable.** supervis has always spoken plain OpenAI chat-completions to DeepSeek; the endpoint was just hardcoded. Point it at OpenRouter, Moonshot, Zhipu, Together, a local vLLM or Ollama server. New key `base_url`, new env var `SUPERVIS_BASE_URL`, and `SUPERVIS_API_KEY` as a provider-neutral alias for `DEEPSEEK_API_KEY` (which still works).
* **`[pricing]` config section.** supervis only ships DeepSeek's rate card, so a model it has never heard of is now counted but not priced — the status bar says `cost unknown` instead of quoting DeepSeek's numbers for somebody else's model. Declare `input`, `output`, and optionally `cached` per 1M tokens to get real figures back.
* Leaving DeepSeek changes two more things, both handled: naming a `model` without a `pro_model` collapses tiering onto that one model rather than escalating to a DeepSeek id the endpoint has never heard of, and the DeepSeek-only `thinking` extension is no longer sent to providers that would reject it. `/model <id>` takes an arbitrary model id verbatim when you are off DeepSeek, while still catching typos on DeepSeek itself.

* **`max_turns` (default 50).** The agent loop's only natural exit was the model deciding to stop calling tools, so a model that kept re-dispatching the same step ran until the budget or the user stopped it. One user message now gets a bounded number of tool-calling turns. Set it to `0` to disable.
* **The stuck cap now stops.** After five attempts that fail the same way, supervis used to print "looks stuck" and keep grinding. It stops, hands control back, and queues the next turn on pro — so whatever hint you come back with is answered by the stronger model.
* **`py.typed`.** The package was annotated but unmarked, so every downstream type checker ignored it.
* **Repo plumbing:** dependabot, issue and PR templates, a pre-commit config, and a `Makefile` covering the same checks CI runs.

### Fixed

* **Ctrl+Z during a long reasoning turn did nothing visible.** The interrupt flag was set but nothing read it until the stream had finished on its own. The stream is now closed on interrupt, and half-streamed tool calls are dropped rather than sent back with truncated JSON arguments.
* **A single long request never compacted its history.** Summarization only ran when a new user message arrived, so one request that ran eighty turns grew unbounded. It now runs inside the agent loop too. The tail boundary may also land on an assistant message, not only a user one, which is what makes mid-loop compaction possible at all.
* **Summarization failures vanished silently.** A bare `except: pass` meant a failing summarizer looked identical to a working one, and the resulting context bloat was unexplainable. Failures are logged.
* **A broken config file was ignored without a word.** A typo in TOML fell back to defaults silently; supervis now says which file failed and why.
* **The API key file was written before being locked down.** `write_text()` then `chmod()` leaves the credential readable at the umask default in between. It is created 0600 now.

### Changed

* Version lives in one place. `pyproject.toml` reads it from `supervisor/__init__.py` instead of being kept in sync by hand.
* CI gained a coverage floor (80%), `pip-audit`, and a build job that installs the wheel and runs it — packaging breakage now surfaces before a tag makes it permanent.
* The release workflow verifies that the tag matches `__version__` and re-runs lint, types, and tests before uploading. A tag push does not trigger CI, so publishing used to depend on nobody having tagged a broken commit. Attestations are on.
* Streaming buffers moved from `OutputLog` into the App. Two widgets render from them and only the App sees both; the old arrangement had the App reaching into another widget's private attributes.
* `run_claude` and `execute_tool` now require a session instead of accepting `None`. The fallback path was unreachable and cost those modules their type hints.

### Housekeeping

Tests 140 to 265, coverage 49% to 86%. `orchestrator.py`, `commands.py`, `app.py`, `events.py`, and `pricing.py` had no tests at all before this release.

## 1.2.2 (2026-08-02)

### Fixed

* **A hung Claude Code process hung supervis with it.** `claude_timeout` was only applied to the process exit, which happens after stdout has already closed. The stdout read itself was unbounded, so a worker that wedged mid-task without closing its pipe blocked the supervisor forever and the timeout never fired. Every read is now bounded, and `claude_timeout` acts as an idle timeout: a task that keeps producing output runs as long as it needs, one that goes quiet for the full timeout is killed. Output collected before the stall is handed back instead of discarded, and the child is reaped on cancellation rather than left behind.
* **`supervis --version` and `supervis --help` failed.** Both were read as a project directory and exited with `Directory not found: .../--version`. The CLI now uses argparse.
* **Network blips killed a turn.** The retry path only recognised errors carrying an HTTP status code, so dropped connections and read timeouts (`APIConnectionError`, `APITimeoutError`) went straight through as fatal. They now retry with the same backoff as 429s and 5xxs. The API client also has an explicit request timeout and its own retry layer disabled, so there is one backoff policy instead of two stacked on each other.
* **Missing Claude Code CLI produced a confusing failure.** Without `claude` on PATH the resulting `FileNotFoundError` was buried in a tool result and the supervisor treated it as a retryable task failure. supervis now checks at startup and exits with a message pointing at the install docs.
* **An over-long line from Claude Code could abort the read.** `readline()` raises `ValueError` past the stream limit; that line is now skipped and the run continues.

### Changed

* **`claude_timeout` default raised from 300 to 1800 seconds.** The old value was inherited from a setting that never actually governed the stream, so it was never validated for that job. Claude Code emits a line per assistant turn and per tool result, which means it goes silent for the entire duration of a long tool call — a full test suite, a release build, a container image. At 300 seconds those healthy runs would have been killed. The timeout is there to catch a wedged process, not to bound a build.
* **DeepSeek request timeout raised to 300 seconds** for the same reason: prefill on a long conversation can take a while to produce the first chunk, and killing a live request costs more than waiting for it.
* Legacy `deepseek-chat` / `deepseek-reasoner` wording moved to the past tense across code and docs — those ids were retired on 2026-07-24. The remapping stays, so old configs still work.
* Pricing table re-verified against the published rate card (rates unchanged). Noted DeepSeek's announced 2x peak-hour pricing as a watch item; no effective date has been published.
* CONTRIBUTING.md brought back in line with the codebase: it still listed the `cost.py` module removed in 1.2.0, named the wrong Python versions, and pointed the clone command at a placeholder URL.

## 1.2.1 (2026-06-23)

### Fixed

* **Worker output reached the supervisor truncated.** Claude Code's reply was streamed to the UI in full, but the value handed back to the supervisor was capped at 4000 characters with a `... (truncated)` marker. On long replies the supervisor saw a cut-off answer and kept telling Claude to "continue" work that was already done. The cap is raised to 16000 characters, and when it does apply the forwarded note now states plainly that this is a display limit and the worker's output is complete — so the supervisor stops looping.

## 1.2.0 (2026-06-22)

### Added

* **DeepSeek V4.** supervis now runs on `deepseek-v4-flash` (base) and `deepseek-v4-pro` (escalation), both with a 1M-token context. The legacy `deepseek-chat` / `deepseek-reasoner` ids retire 2026-07-24; configs that still name them are remapped to `deepseek-v4-flash` at load with a one-line notice.
* **Model tiering.** Routine "drive Claude Code" steps run on cheap flash; supervis escalates to pro only when it matters. The active tier shows in the status bar, with `↑` when escalated.
* **Self-requested escalation.** New `escalate` tool — facing a hard or architectural decision, the supervisor escalates the next turn to pro (with `reasoning_effort=high`) and reasons with full context.
* **Self-correction.** supervis classifies each `run_claude` result. A streak of failures (errors, timeouts, or the same step repeating) auto-escalates to pro and injects a "stop, diagnose the root cause, re-plan" note instead of grinding the same broken approach; a success drops it back to flash. Past a hard cap it surfaces a "stuck" message asking you to step in.
* **New settings & commands.** Config keys `pro_model`, `auto_escalate`; env vars `SUPERVIS_PRO_MODEL`, `SUPERVIS_AUTO_ESCALATE`. `/model flash|flash-fast|pro|pro-fast|auto` pins a model or returns to tiering; `/auto on|off` toggles automatic escalation.

### Changed

* **Per-tier cost tracking.** Pricing moved to a single `pricing.py` table; `CostTracker` accrues dollars at each model's own rate, so mixed flash/pro sessions are billed correctly. Updated to V4 rates (flash $0.14/$0.0028/$0.28, pro $0.435/$0.003625/$0.87 per 1M).
* **Thinking toggle for both models.** `extra_body` thinking enable/disable now applies to both V4 models instead of only `deepseek-chat`.
* **Default model** is now `deepseek-v4-flash`.

### Fixed

* **Claude Code subprocess could deadlock.** `stderr` was piped but never read; a subprocess that wrote more than the ~64KB pipe buffer to stderr would block until the timeout killed it. stderr is now drained concurrently, and a non-zero exit with no stdout surfaces the exit code and stderr tail instead of a bare `(no output)`.
* **Summarization could corrupt the message history.** Keeping the last 12 messages verbatim could start the kept tail on an orphaned `tool` result whose `assistant` tool_calls had been summarized away — which DeepSeek rejects with a 400. The split point now always lands on a user message. Summaries also run on the base (cheap) model regardless of the active tier.
* **Bogus "update available" prompt.** The version check flagged any difference from PyPI as an update, so a locally installed build newer than the published release prompted a downgrade. It now compares versions numerically.

### Removed

* **Dead `cost.py`.** The module-level cost globals were unused at runtime (real tracking lives in `CostTracker`). Removed along with its test.

## 1.1.1 (2026-04-15)

### Added

* **File-based logging.** All events, API calls, and errors logged to `~/.local/share/supervis/supervis.log` with rotation (2MB, 3 backups). Pass `--debug` to also log to stderr.
* **Streaming display.** DeepSeek output now streams live in a dedicated widget instead of appearing all at once when the response completes.
* **Reasoning display.** `/reasoning` toggles live display of DeepSeek's thinking/reasoning process.
* **Message queue management.** `/queue` lists pending messages, `/cancel` removes them. No more stuck queued messages you can't take back.
* **Input history.** Up/down arrows cycle through previously sent messages.
* **New commands:** `/queue`, `/cancel`, `/reasoning`.
* **StreamDisplay widget.** Static-based widget that updates in place during streaming. Replaced the broken `_lines.pop()` approach on RichLog.

### Changed

* **Color scheme.** Claude output is now orange (#e87d3e), DeepSeek stays cyan, thinking/reasoning is dim blue (#5f87af). Clearer visual separation.
* **System prompt refined.** DeepSeek no longer repeats Claude Code's output or narrates results. Confirms completion briefly instead of summarizing what was already visible in the TUI.
* **MessageQueue replaces asyncio.Queue.** Backed by `asyncio.Event` + list, supports cancel and listing. Same get/put API.
* **Status bar always shows thinking state.** Previously suppressed on follow-up turns (quiet mode), leaving a dead UI between Claude finishing and DeepSeek responding. Now `DEEPSEEK_THINKING` fires unconditionally.
* **Text selection enabled.** `ALLOW_SELECT = True` set explicitly on the App.

### Fixed

* **Dead UI after Claude responds.** The quiet mode blindspot: `_api_call(quiet=True)` suppressed all status indicators on turn > 0. Users saw no feedback while DeepSeek processed Claude's results.
* **Silent crashes on tool execution errors.** `execute_tool()` exceptions propagated to the Textual worker which died silently. Now caught, logged, and reported as tool results so the agent loop continues.
* **Agent loop crash protection.** `orchestrate()` now wraps `run_agent_loop()` in try/except. Crashes emit a visible error instead of freezing the UI.
* **RichLog `_lines.pop()` hack.** Accessing RichLog internals to replace streaming lines didn't work in Textual 8.x. Replaced with a proper `Static` widget (`StreamDisplay`) that uses `update()`.

## 1.1.0 (2026-04-12)

### Added

* **TOML config system.** Layered configuration: `~/.config/supervis/config.toml` (global) + `.supervis/config.toml` (per-project) + environment variable overrides. Settings: `api_key`, `model`, `thinking`, `max_cost`, `shell_timeout`, `claude_timeout`, `truncation_limit`. Env var overrides: `DEEPSEEK_API_KEY`, `SUPERVIS_MODEL`, `SUPERVIS_THINKING`. Old flat config files auto-migrate.
* **Model switching.** `/model` command with three profiles: `chat` (deepseek-chat + thinking, 8K output), `chat-fast` (deepseek-chat, no thinking, faster), `reasoner` (deepseek-reasoner, thinking built-in, 64K output). Switch mid-session without restarting.
* **Cost budget.** Set `max_cost` in config to cap session spending. Warns at 80%, stops requests at 100%.
* **New commands:** `/status` (session info), `/config` (show config), `/export md|json` (export conversation), `/undo` (git stash/revert), `/budget` (cost vs. limit), `/update` (check PyPI for updates).
* **Version update checker.** Non-blocking PyPI check on startup. Shows a notification if a newer version is available.
* **Session class.** New `Session` + `CostTracker` dataclasses replace module-level globals across the codebase. Cleaner state management.
* **Shell command blocklist.** Dangerous commands (`rm -rf /`, `mkfs`, etc.) are blocked before execution.

### Changed

* **CI expanded.** Added ruff linting, mypy type checking, Python 3.10 through 3.13 matrix testing.
* **Summarization format.** Uses clean markdown instead of Python repr for conversation summaries.
* **requirements.txt** now includes textual as an explicit dependency.

### Fixed

* **reasoning_content bug.** Older assistant turns had `reasoning_content` left in, causing DeepSeek API errors. Now stripped from previous turns before each API call.
* **Subprocess timeout.** Claude Code processes are killed after 5 minutes if they hang, instead of blocking the session indefinitely.
* **Silent error swallowing.** Event subscriber errors were silently discarded. Now logged so broken subscribers don't disappear into the void.

### Removed

* **display.py.** Dead code from the pre-TUI era. All formatting now handled by Textual widgets.

## 1.0.1 — 2026-03-29

### Fixed

* **Ctrl+Z for interrupt.** Changed interrupt key from Ctrl+D to Ctrl+Z. Ctrl+D was captured by Input widget's `delete_right` binding, never reaching the App. Ctrl+Z is not used by any Input binding.
* **CI import check.** Updated workflow to test new module structure (app, orchestrator, events, commands, widgets) instead of removed `chat.py`.
* **README logo duplication.** Removed redundant `<h1>supervis</h1>` since the logo SVG already contains the project name.

## 1.0.0 — 2026-03-28

Full TUI rewrite with Textual. supervis is no longer a raw-terminal app — it has a proper interface with scrollable output, fixed input, and a live status bar.

### Added

* **Textual TUI.** Replaced all raw print() output with a Textual-based terminal UI. Three-panel layout: scrollable output log (top), status bar (middle), fixed input (bottom).
* **EventBus architecture.** Business logic (DeepSeek, Claude, tools) emits typed events. The UI subscribes and renders. No business logic file imports UI code. Clean separation of concerns.
* **Slash command registry.** Extensible command system with `/reset` and `/help` built in. New commands can be added via `@register` decorator.
* **Live Claude Code output.** Watch Claude work in real time — text blocks and tool calls appear as they happen, not buffered until completion.
* **Status bar.** Shows thinking state, queued message count, and cumulative session cost.
* **Message queuing with visual feedback.** Type while the agent works, see queue count in the status bar.
* **supervis identity.** DeepSeek identifies as "supervis", not "project manager". Participates in creative/interactive requests instead of silently dispatching.

### Changed

* **Controls updated.** Ctrl+D interrupts the agent. Ctrl+Q quits. Input widget handles its own keyboard (backspace, arrows, copy/paste work natively).
* **DeepSeek streaming buffered.** Tokens are collected and displayed as a complete message with cost, instead of character-by-character noise.
* **Claude `result` event captured.** Stream-json `type: "result"` is now parsed, ensuring Claude's final response always reaches DeepSeek.
* **Full prompts visible.** Claude Code prompts from DeepSeek are shown in full (no 120-char truncation).

### Removed

* **Raw terminal mode.** The old `tty.setraw()` + `_read_line_raw()` approach is gone. Textual handles all terminal I/O.
* **display.py dependency.** ANSI color constants no longer used by business logic. Kept for backward compatibility but deprecated.

## 0.2.4 — 2026-03-28

### Fixed

* **Staircase display bug.** DeepSeek streaming tokens cascaded diagonally because every `delta.content` chunk on quiet turns printed a new `DeepSeek:` header. Added `header_shown` flag so the header prints only once per turn.
* **Claude Code output cascading.** Tool call hints and text blocks mixed on the same line. Each block now starts on a fresh line with `\n` prefix. Removed `--verbose` flag (unnecessary output noise). Added `pattern` and `file_path` to tool hint extraction.

## 0.2.3 — 2026-03-26

### Fixed

* **Display noise in agent loop.** Every intermediate DeepSeek API call (tool-only turns) printed a separate `DeepSeek:` header and cost summary, creating cascading output. Now only the first turn shows the header; intermediate tool-only turns are quiet. Cost is shown when DeepSeek actually speaks.
* **DeepSeek reading files endlessly.** Despite prompt guidance, DeepSeek still called read_file/list_files 10+ times in a row instead of delegating to Claude Code. Rewrote system prompt with explicit prohibition and added "RARELY NEEDED" to exploration tool descriptions.

## 0.2.2 — 2026-03-26

### Fixed

* **400 error after interrupt.** When the user interrupted during tool execution, the assistant message with `tool_calls` was already in the history but tool results were missing. Next API call would fail with "insufficient tool messages following tool_calls". Now injects `(interrupted by user)` placeholder results for every unanswered tool_call_id.
* **Interrupt between tool calls.** If DeepSeek requested multiple tool calls in one turn, interrupt was only checked before the batch, not between individual calls. Now checks between each tool call and fills placeholders for the rest.

### Changed

* **Prompt discourages excessive file reading.** DeepSeek was reading files one by one (10+ read_file calls in a row) instead of telling Claude Code to explore. Prompt now explicitly limits exploration tools to 1-2 quick checks and pushes everything else to run_claude.

## 0.2.1 — 2026-03-26

### Fixed

* **Double Ctrl+C exit broken.** First Ctrl+C set `_ctrl_c_idle = True`, but the next loop iteration immediately reset it to `False` before the second Ctrl+C could be read. Moved the reset so it only clears when the user types actual input.
* **Interrupt watcher race condition.** `_watch_interrupt` blocked indefinitely on `input_queue.get()` even after the agent task finished, preventing clean cancellation. Now polls with a 300ms timeout so it notices when the agent is done.
* **Unused `interrupts` variable.** Drain queue filtered interrupts into a list that was never used. Removed the dead variable, simplified to a single filter.

## 0.2.0 — 2026-03-26

Supervisor overhaul. DeepSeek now thinks before acting, recovers from errors, and respects project-level instructions.

### Changed

* **Thinking mode enabled.** DeepSeek uses `deepseek-chat` with thinking mode (`reasoning_content`) instead of plain chat. Better planning, same pricing. The `reasoning_content` field is properly preserved across multi-turn tool call loops so the API doesn't reject follow-up requests.
* **System prompt rewritten.** DeepSeek acts as a project manager: delegates work to Claude Code, keeps momentum, only stops for real architectural decisions. No more "should I continue?" pauses.
* **Agent loop fixed.** DeepSeek no longer breaks out of the loop when it produces text alongside a tool call. Previously, narrating while calling a tool caused the loop to stop and wait for user input.
* **Summarization tuned.** Threshold raised from 20 to 40 messages, last 12 messages preserved (was 8). Old `reasoning_content` is stripped before summarizing to save tokens.

### Added

* **Thinking indicator.** Terminal shows `thinking...` while DeepSeek reasons, so it no longer looks frozen.
* **Retry with backoff.** DeepSeek API calls retry up to 3 times on transient errors (429, 5xx) with exponential backoff (2s, 4s, 8s). After exhausting retries, returns to the prompt instead of crashing the session.
* **Claude output truncation.** Claude Code responses are truncated to 4000 characters before being sent back to DeepSeek. The full output is still displayed in the terminal. Prevents context bloat from long Claude runs.
* **`run_shell` tool restored.** DeepSeek can run quick shell commands (`git log`, `ls`, `npm run build`) directly without routing through Claude Code.
* **`.supervis/` project directory.** Place a `SUPERVIS.md` file in `.supervis/` at the project root and its contents are injected into DeepSeek's system prompt on startup. Project-specific instructions, constraints, tech stack notes — all picked up automatically.

### Fixed

* **Display cleanup.** Claude Code output properly separates text from tool call indicators. Text blocks get newlines, tool hints are dimmed and indented. The prompt preview is truncated to 120 chars in the box header.
* **Project URLs in pyproject.toml** now point to the actual repository.

## 0.1.0 — 2026-03-25

Initial release. Basic supervisor loop with DeepSeek V3.2 driving Claude Code.
