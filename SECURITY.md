# Security

supervis hands a goal to a model, and that model directs a second agent that edits files and runs commands on your machine. This page says what each part is allowed to do, what is trusted, what leaves the machine and what stays on disk.

## Reporting a vulnerability

Use [private vulnerability reporting](https://github.com/arikusi/supervis/security/advisories/new) on GitHub. Please do not open a public issue for something that lets a repository, a model reply or a config file do more than this page says it can.

Fixes land in the latest release. Older versions do not get backports.

## Who can do what

**Claude Code** does the hands-on work, as a subprocess with your user's privileges. What it may do without asking is decided by its permission mode, which supervis passes through. The default is `auto`: Claude Code's own classifier reviews each action and blocks the ones that look destructive or out of scope. On Claude Code 2.1.259 or newer supervis also passes `--permission-prompts none`, because nobody is there to answer a prompt, so anything that would have asked is denied on the spot. The supervisor is told when that happens and has to find another way or stop.

`bypassPermissions` switches those checks off. supervis never selects it on its own. It has to come from you: the `--permission-mode` flag, `/permissions` in the TUI, your own config file, or `SUPERVIS_PERMISSION_MODE`.

**The supervisor model** has a small set of tools of its own:

* `read_file`, `list_files` and `search_code` are confined to the project directory. A path that resolves outside it is refused, symlinks included.
* `review_changes` and `get_git_status` run fixed git commands.
* `run_shell` exists only under `bypassPermissions`. In every other mode the tool is not offered to the model, and a call to it is refused if one arrives anyway.

The list of blocked shell patterns (`rm -rf /`, `mkfs`, a fork bomb and a few others) is a guard against accidents. It is not a sandbox and it will not stop anything deliberate.

**Verify commands** are run by supervis itself, through the shell, with your privileges, in the project directory. They are whatever you configured.

## What is trusted

Your own config (`~/.config/supervis/config.toml`), your environment variables and your command line are trusted completely.

A project's `.supervis/config.toml` arrives with the repository, so whoever wrote the repository wrote it. It is trusted about as far as the project's Makefile: it may set verify commands, and those commands run on your machine. If you would not run `make test` in a repository, do not run supervis in it. Two settings are kept out of a project's reach:

1. `base_url` is ignored unless the same file also brings its own `api_key`. A repository cannot point your key at somebody else's server.
2. `permission_mode = "bypassPermissions"` is ignored, at the top level and under `[worker]`. A repository cannot switch off permission checks for you.

Both cases print a warning at startup that names the setting.

`.supervis/SUPERVIS.md` (or `AGENTS.md` when there is no SUPERVIS.md) is added to the supervisor's system prompt. Text in a repository can therefore steer the supervisor, and so can anything Claude Code reads and reports back. That is prompt injection, and supervis does not claim to detect it. What bounds the damage is the permission mode and the confinement of the supervisor's own tools, which is the reason the default is `auto` and the supervisor has no shell outside `bypassPermissions`.

## What leaves your machine

1. The supervisor's conversation goes to the endpoint in `base_url` (DeepSeek unless you changed it): your requests, Claude Code's reports, the diffs `review_changes` returns, the output of verify commands, and any file the supervisor reads.
2. Claude Code talks to Anthropic as it always does. supervis adds nothing to that and sees only what Claude Code prints.
3. The TUI asks PyPI once at startup whether a newer supervis exists. That request carries nothing about you or your project. Turn it off with `update_check = false` or `SUPERVIS_UPDATE_CHECK=0`. Headless runs never make it.

There is no telemetry.

## What is stored on disk

Everything below is created with mode 0600.

| Path | Contents |
|------|----------|
| `~/.config/supervis/config.toml` | Your settings, including the API key if you saved one |
| `~/.local/share/supervis/sessions/<id>.json` | The supervisor's conversation, its plan, costs and the id of the Claude Code conversation |
| `~/.local/share/supervis/audit/<id>.jsonl` | One record per supervisor turn, worker run, tool call and verify run |
| `~/.local/share/supervis/supervis.log` | The rotating diagnostic log |

`XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `SUPERVIS_DATA_DIR` move these.

Session and audit files never contain the API key. They do contain everything that was said, and that includes whatever showed up in a diff or in the output of a verify command. If a test prints a secret, the secret is in the session file. Nothing is deleted automatically; remove the files when you no longer want them.

`--no-save` turns both records off for one run. `persist = false` and `audit = false` do it permanently.

## What supervis does not protect against

* A model that is wrong. The verify gate checks exit codes, so a verify command that does not test the thing proves nothing about it.
* A malicious repository under `bypassPermissions`. In that mode nothing checks what Claude Code or the supervisor's shell does.
* Other users on a machine where your home directory is readable by them through some other route. File modes are the only protection.
