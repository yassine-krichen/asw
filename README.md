<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/brand/logo-dark.svg">
    <img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/brand/logo.svg" alt="asw" width="320">
  </picture>
  <p><em>Switches accounts for Codex CLI and Antigravity CLI. Sessions and settings stay where they are.</em></p>

  ![Platform](https://img.shields.io/badge/platform-Windows%2011-15181E)
  ![Python](https://img.shields.io/badge/python-3.11%2B-15181E?logo=python&logoColor=white)
  ![Dependencies](https://img.shields.io/badge/dependencies-none-FF5A1F)
  ![License](https://img.shields.io/badge/license-MIT-15181E)
</div>

Using a second account in a coding agent usually means logging out and back in, or keeping a
second config folder with its own history, skills and MCP servers. `asw` keeps one environment
per agent and swaps only the login.

```text
> asw

CODING AGENT SWITCHER
1. Codex
2. Antigravity
3. Manage accounts
4. Auto account: off
5. Exit
```

The hard part is not copying a file. `codex login` and `codex logout` both revoke whatever token
is live, so a naive switcher destroys the account it just saved. `asw` never lets either run
over a stored login.

> Follow each provider's terms of service for every account you use.

## What it does

- **One shared environment.** Config, sessions, history, skills, MCP servers and plugins are
  never copied or moved.
- **Saves refreshed tokens.** The live login is written back to its owner before every switch
  and after the agent exits.
- **Never crosses accounts.** Logins are matched by identity, not by file name. An unknown login
  is set aside under its own name.
- **Resumes across accounts.** Codex's `resume` list hides other accounts' threads; `asw` shows
  its own list and opens the thread by ID.
- **Refuses while the agent runs.** A running process can write its token over the swap.
- **Forwards arguments.** `asw codex exec "Review this project"` runs in the current folder.
- **Shows quota.** `asw list` and the account pickers show each account's last known usage per
  limit window.
- **Optional auto mode.** Off by default. When on, `asw` starts on the account with the most
  headroom and, when a session ends at its limit, continues it on the next one.

## Install

Needs Windows 11, Python 3.11 or newer, and the CLIs you want to switch: Codex CLI
(`npm install -g @openai/codex`, tested on 0.174.0) and/or Antigravity CLI `agy` (tested on
1.5.26).

Install Python from [python.org](https://www.python.org/downloads/windows/) or with
`winget install Python.Python.3.14`, not from the Microsoft Store: the Store build can redirect
writes under `%LOCALAPPDATA%` into its own package folder, where `asw` and the agents would not
see the same files.

```powershell
pipx install asw
pipx upgrade asw      # later
```

`pipx` itself: `python -m pip install --user pipx`, then `pipx ensurepath`.

From source instead:

```powershell
git clone https://github.com/yassine-krichen/asw.git
cd asw
.\install.ps1
```

`install.ps1` warns if a pipx copy of `asw` is already installed.

## Usage

Run it from the folder the agent should work in.

```powershell
asw                  # menu
asw codex            # pick a Codex account, start Codex
asw codex resume     # everything after "codex" goes to Codex
asw agy -c           # pick an Antigravity account, continue the last conversation
asw list             # accounts and their last known quota
asw auto on          # or off; also an item in the menu
asw tune             # opt-in: shorter answers, HANDOFF.md, status line, agy model
asw doctor           # check the setup, with the fix on the same line
asw --version
asw --help
```

`asw list` prints one table per agent: the active account is marked `*`, then plan (Codex),
each window as `7d 98% (resets 2026-12-14 22:51)`, and when the account was last used. A window
whose reset time has passed shows `reset`; an account never run through `asw` shows
`no reading yet`. A reading is taken when a session ends, so it is as old as that session.

With **auto on**, `asw codex` and `asw agy` skip the account picker and start on the account
with the most headroom (100 minus the fullest window that has not reset; no reading counts as
100; ties go to the live account, then to name order). If every account is at its limit, `asw`
says when the first one resets and shows the normal picker. When a session ends at its limit:

- auto off: `asw` prints `asw codex resume <id>` (or `asw agy -c`) to continue elsewhere.
- auto on: it switches to the best account that has not been tried in this run and continues
  the same conversation with `codex resume <id>` or `agy -c`. `agy -c` sends no prompt. The
  Codex resume sends none either, unless the brief rules from `asw tune` are on: then it carries
  one fixed line, `Continue where you stopped. Read HANDOFF.md first if it exists.`
  This only happens for a plain start (`asw codex`, `asw codex resume [--last|--all]`,
  `asw agy`, `asw agy -c`); with any other arguments, such as flags, `exec` or a prompt, `asw`
  only prints the hint.

On first run you are asked to name the login you already have. Use **Add account** for each
further one, and open the sign-in link in a private browser window so the browser does not reuse
your current account. For `agy`, sign in and then type `/exit`.

## Tune

`asw tune` is opt-in and off until you use it. It is a numbered menu; every change shows the
exact text or line first and asks `[y/N]`, and turning an item off shows what will be removed
and asks again. An agent that is not installed is skipped and reported.

1. **Brief answers + HANDOFF.md.** A marked block in Codex's global instructions
   (`AGENTS.override.md` if it has content, else `AGENTS.md` in the Codex folder) and an
   `asw`-owned `agy` plugin folder, `~\.gemini\config\plugins\asw-tune`. The rules: no
   preamble, short answers, state one assumption instead of stalling, and keep a `HANDOFF.md`
   (goal, state, decisions, next step, under 40 lines, not committed) that the next session
   reads first. The block sits between `<!-- asw tune start: ... -->` and
   `<!-- asw tune end -->`; `asw` only ever edits what is between them and refuses to touch a
   file with duplicate or unbalanced markers. Turning it off removes the block and the blank line
   `asw` added; the file's BOM and line endings are kept, and a file that is empty afterwards is
   deleted. Codex reads only one of the two files, so a block left in the other one is removed
   too, and the preview names both. The first edit of each file is backed up to
   `AGENTS.md.bak` or `AGENTS.override.md.bak` in `%LOCALAPPDATA%\CodexSwitcher`. Codex must be
   closed: `asw` runs the same check as for a switch and refuses otherwise.
   `asw` deletes the `agy` plugin folder only if it holds nothing but its own two files.
2. **Terse style.** Adds one more rule to the block: drop articles and filler, keep code,
   commands, paths and error text exact. Inspired by
   [caveman](https://github.com/JuliusBrussee/caveman) (MIT); none of its files are copied.
3. **Codex status line.** Adds `tui.status_line` to `config.toml` (model with reasoning, context
   remaining, 5-hour limit, weekly limit), marked `# added by asw tune`. The edit is parsed back
   and refused unless the only difference is that key. If you already set `tui.status_line`, it
   shows `set by you` and `asw` leaves it alone. `agy` has no status line setting.
4. **Antigravity model.** Pick the default model for `asw agy` from the live output of
   `agy models`. `asw agy` then puts `--model <name>` in front of your arguments, unless you pass
   `--model` or `-m` yourself. `asw` runs `agy models` only while it holds the `agy` lock and
   `agy` is signed in, so it can never start a sign-in; otherwise it says why it skipped it.
   `asw doctor` checks the saved name is still offered.

The menu also has a token report: for the newest 20 Codex sessions, the average input, cached,
output and reasoning tokens per request, split into sessions before and since your last tune
change. **These are different tasks, not a benchmark.** To measure a change properly, run the
same task before and after in a clean session and compare. No savings numbers are published here
because none have been measured yet.

`asw doctor` prints one `ok` or `warn` line per check, with the fix on the same line: Python
3.11+, Codex found with its version and `cli_auth_credentials_store` (never edited), `agy` found
with its version and saved model, the data folder and its permissions, leftover login copies
(names only), another `asw` running, and the tune state. It never prints a token. It changes
none of your agent settings or logins and does not create or fix the data folder; it only makes
the lock files it needs inside it. It runs `agy --version` and, if you saved a model and `agy`
is signed in and not running, `agy models`: official commands that contact Google. `asw` itself
opens no network connections.

## How it works

```mermaid
graph TD
    A[asw] -->|lock, process check| B{agent}
    B -->|Codex| C["~/.codex/auth.json (live)"]
    B -->|agy| D["Credential Manager: gemini:antigravity (live)"]
    C <-->|save back, then install target| E["%LOCALAPPDATA%\CodexSwitcher\auth\name.json"]
    D <-->|save back, then install target| F["Credential Manager: AgentSwitcher/agy/name"]
    B -->|launch in current folder| G[codex / agy]
```

A switch checks that the agent is not running, saves the live login back to its owner, verifies
that the target login belongs to the account on record, writes it, reads it back, and rolls back
on any mismatch.

## Decisions

- **Swap the login, not the home folder**: separate `CODEX_HOME` folders would isolate accounts
  for free, and would also split sessions and configuration.
- **Move the live login aside before sign-in**: `codex login` revokes the token it finds, so it
  must find none.
- **Match by identity**: account ID plus user ID for Codex (two people in one Team workspace
  share an account ID), email for `agy`.
- **Fail closed**: if the process list or the file permissions cannot be checked, nothing is
  switched.
- **One file, standard library only**: this handles credentials, so it should be short enough to
  read before you trust it.

## Security

Read this before using it.

- Saved Codex logins are **plaintext bearer tokens** in
  `%LOCALAPPDATA%\CodexSwitcher\auth`, restricted to your Windows user with NTFS permissions.
  Administrators, backups and malware running as you can read them.
- Saved `agy` logins are in Windows Credential Manager. Any program running as you can read them.
- Never run `codex login`, `codex logout` or `/logout` in either agent. `asw` refuses to forward
  `login` and `logout`.
- `asw` opens no network connections itself. After an agy session it runs `agy usage`, which
  asks Google for your quota (official command, no model tokens). Codex quota is read from local
  session files.
- `asw tune` edits `AGENTS.md`, `config.toml` and an `agy` plugin folder, only after you
  confirm, and keeps a backup of each file's first version. `asw doctor` changes none of your agent settings or logins.
- It relies on undocumented behaviour of both CLIs, which an update can change. Resuming a
  session under another account has worked in testing but neither vendor promises it.

## Reference

**Close first.** Close Codex and `agy` windows (and the Codex or Antigravity apps) before
switching. Codex leaves a background daemon running; if it is the only Codex process left, `asw`
stops it with `codex app-server daemon stop`, which also ends anything it serves, such as remote
control. `agy` may take a few seconds to exit after `/exit`, so `asw` waits up to 10 seconds for
it before refusing. The `agy.exe --bg-updater` process agy leaves behind uses no login, so it
is ignored. One `asw` per agent can be open at a time. Codex and `agy` can run side by side.

**Codex configuration.** `asw` adds `cli_auth_credentials_store = "file"` to `config.toml` if it
is unset, after backing the file up. If it is set to another value, `asw` stops and changes
nothing. Arguments mentioning that key are refused. API-key auth is not supported.

**Files**, under `%LOCALAPPDATA%\CodexSwitcher`:

| Path | Contents |
|---|---|
| `accounts.json`, `agy-accounts.json` | names, emails and account IDs, no tokens |
| `usage-codex.json`, `usage-agy.json` | last quota reading and last use per account, no tokens |
| `settings.json` | the auto-account switch, the saved `agy` model, when you last tuned |
| `auth\<name>.json` | saved Codex logins |
| `auth\_*.json` | spare copies kept so nothing is overwritten silently |
| `config.toml.bak` | Codex config before the first edit |
| `AGENTS.md.bak`, `AGENTS.override.md.bak` | each Codex instruction file before the first `asw tune` edit |

`asw tune` also writes outside this folder, only after you confirm: the block in Codex's
`AGENTS.md`, `tui.status_line` in Codex's `config.toml`, and `plugins\asw-tune` under
`~\.gemini\config`.

Spare `agy` copies are Credential Manager entries named `AgentSwitcher/agy/_...`. Delete the
ones you no longer need with `cmdkey /delete:<name>`, but leave `_pending` until you have run
`asw agy`: it may be the only copy of your previous login.

| Variable | Purpose |
|---|---|
| `CODEX_HOME` | Codex folder, default `~\.codex` |
| `CODEX_SWITCHER_EXE` | specific `codex.exe` |
| `AGY_SWITCHER_EXE` | specific `agy.exe` |

## Next

Planned, not built.

**Session handoff between agents**
- [ ] Build the handoff from the other agent's transcript. The two session formats stay
  separate.

**Spend fewer tokens** (opt-in, shown before anything is written)
- [ ] Set Codex auto-compaction (`model_auto_compact_token_limit`), once measured.
- [ ] Cap stored tool output (`tool_output_token_limit`), so one long log does not fill the context.
- [ ] Warn when `AGENTS.md` files grow large: they are loaded into every session.
- [ ] List MCP servers and skills that are enabled but unused: their descriptions cost context.
- [ ] Suggest lower reasoning effort for routine work and for subagents.
- [ ] Measure before and after on the same task, and publish only measured savings.

**More agents**
- [ ] OpenCode
- [ ] Claude Code
- [ ] GitHub Copilot CLI or Kiro CLI, if their logins can be switched safely

## Tests

```powershell
python -m unittest -v
```

237 tests on temp folders, dummy tokens and an in-memory credential store. They never start the
real agents. One test writes and deletes a throwaway `AgentSwitcher-test/<random>` entry in
Credential Manager. Quota files that are damaged are treated as empty, and the tests check that
too.

`python smoke_test.py` runs `asw` end to end in a temp folder against a fake Codex: `--version`,
`--help`, `list`, `auto on|off`, `tune`, `doctor` and an automatic switch-and-resume after a
limit. GitHub Actions runs both on Python 3.11 and 3.14, then builds the wheel, installs it in a
fresh venv and runs `asw --version`.

## License

[MIT](LICENSE)

Built by [Yassine Krichen](https://github.com/yassine-krichen), 2026.
