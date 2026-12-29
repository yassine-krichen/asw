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

## Quickstart

```powershell
pipx install asw
cd your-project
asw codex            # first run: name the login you have; "Add account" for more
asw auto on          # optional: move to the next account at a limit
asw agy handoff      # out of Codex quota everywhere? carry on in another agent
```

`handoff` also works with `codex`, `copilot` and `opencode`. Needs Windows 11, Python 3.11 or
newer and the agent's own CLI; details under [Install](#install).

## Why

Using a second account in a coding agent usually means logging out and back in, or keeping a
second config folder with its own history, skills and MCP servers. `asw` keeps one environment
per agent and swaps only the login.

<table>
  <tr>
    <td width="50%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/menu.svg" alt="The asw main menu: Codex is highlighted and each item has a short grey description" width="100%"></td>
    <td width="50%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/picker.svg" alt="The Codex account picker showing each account's quota and which one is active" width="100%"></td>
  </tr>
</table>

Type `asw`, pick an agent, pick an account. The pictures are illustrations with made-up accounts.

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
- **Picks a Copilot account.** The menu chooses which of Copilot's signed-in accounts it starts
  with. See [Copilot and OpenCode](#copilot-and-opencode).
- **Optional auto mode.** Off by default. When on, `asw` starts on the account with the most
  headroom and, when a session ends at its limit, continues it on the next one.
- **Hands over between agents.** When every account of one agent is used up, `asw` writes down
  where the session got to, for Antigravity, Codex, Copilot or OpenCode to pick up. See
  [Handoff](#handoff). `asw` manages no login for Copilot or OpenCode.

## Workflows

These are illustrations, not screenshots: the accounts, dates and thread ID are made up, and grey
italic lines stand in for what happens inside the agent.

**Continue after a limit, auto on** (`asw auto on`; it is off by default)

<table>
  <tr>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/limit.svg" alt="asw codex starts on the account named work, and the session reaches its usage limit" width="100%"></td>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/switch.svg" alt="After you quit Codex, asw says work hit its limit and switches to personal" width="100%"></td>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/resumed.svg" alt="Codex reopens the same thread on the account named personal" width="100%"></td>
  </tr>
</table>

`asw` acts only after Codex exits, so quit Codex once it reports the limit. You do not type a
resume command. No prompt is sent either, unless the `asw tune` brief rules are on. The daemon
line appears only when Codex left its background daemon running.

**Continue after a limit, auto off**

<table>
  <tr>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/manual-quit.svg" alt="After you quit Codex, asw prints the command that continues the thread" width="100%"></td>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/manual-pick.svg" alt="Running that command shows the account picker with each account's quota" width="100%"></td>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/resumed.svg" alt="Codex reopens the same thread on the account named personal" width="100%"></td>
  </tr>
</table>

**Every account used up: carry on in another agent**

<table>
  <tr>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/handoff-limit.svg" alt="asw codex starts on the only account, and the session reaches its usage limit" width="100%"></td>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/handoff-write.svg" alt="After you quit Codex, asw writes HANDOFF.asw.md and prints how to continue in another agent" width="100%"></td>
    <td width="33%" valign="top"><img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/handoff-continue.svg" alt="asw copilot handoff starts Copilot on the handoff file, and it carries on" width="100%"></td>
  </tr>
</table>

What moves is a short text extract, not the conversation. See [Handoff](#handoff).

**Quota for every account** (percentages are the share already used)

<img src="https://raw.githubusercontent.com/yassine-krichen/asw/main/assets/workflows/list.svg" alt="asw list showing Codex and Antigravity accounts with usage, reset times and last use" width="660">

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
asw copilot          # start Copilot CLI; arguments are passed through
asw opencode handoff # start OpenCode on this folder's handoff files
asw handoff          # only write HANDOFF.asw.md
asw list             # accounts and their last known quota
asw auto on          # or off; also an item in the menu
asw tune             # opt-in: shorter answers, HANDOFF.md rule, status line, agy model
asw doctor           # check the setup, with the fix on the same line
asw --version
asw --help
```

In a console, pick from a menu with the arrow keys or a number, then Enter; Esc goes back or
exits. The main and tune menus say in a few grey words what each item does. The account picker
marks the account that is logged in now `(active)`. `asw` and `asw tune` redraw each menu over
the last one and wait for a key first when there is something to read; `asw codex` and `asw agy`
never clear the terminal. `NO_COLOR` turns the colours off. When input or output is not a
console (pipes, scripts, Git Bash's mintty), menus are plain numbered prompts.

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
  `asw agy`, `asw agy -c`, or `asw codex|agy handoff` with nothing after it); with any other
  arguments, such as flags, `exec` or a prompt, `asw` only prints the hint.

At a limit with no other account of that agent having headroom, `asw` also writes
`HANDOFF.asw.md` and prints a `handoff` command for each other installed agent. See
[Handoff](#handoff).

On first run you are asked to name the login you already have. Use **Add account** for each
further one, and open the sign-in link in a private browser window so the browser does not reuse
your current account. For `agy`, sign in and then type `/exit`.

## Copilot and OpenCode

Both are launch-and-continue targets. `asw` stores no login for them, shows no quota and never
moves to them on its own. Install them yourself: GitHub Copilot CLI
(`npm install -g @github/copilot`) and OpenCode 2 (`npm install -g @opencode/cli`), and sign in
with the CLI's own commands.

**Copilot accounts.** Once Copilot is signed in, **Copilot** in the `asw` menu lists its
accounts, marks the active one and offers **Add account** (which runs `copilot login`). Picking
one changes only `lastLoggedInUser` in Copilot's `config.json`, then starts Copilot. It only
selects: `asw` never touches the tokens (they stay in the OS keychain) and never rotates between
accounts. It refuses while `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` is set, and does
not rewrite a `config.json` that holds a token (use `/user switch` inside Copilot then). With no
account or a file it cannot read, it just starts Copilot. `asw copilot` with or without
arguments never shows the picker. Switching has not yet been verified with a second account.

**Manage accounts** lists the Copilot accounts too and can add one. `asw` cannot remove them:
run `/logout` inside Copilot.

```powershell
asw copilot                 # everything after "copilot" goes to Copilot CLI
asw opencode                # same for OpenCode
```

Tried on Windows with Copilot CLI 1.0.129 and OpenCode 2.6.7: both ran a prompt through `asw`,
and Copilot loads the `tune` rules. The interactive `handoff` screens have not been tried by
hand yet.

### Your own model proxy in OpenCode

OpenCode can use any server that speaks the OpenAI API, such as a self-hosted FreeLLMAPI. This is
OpenCode's own setting; `asw` does not read or change it. Add to
`~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "providers": {
    "myproxy": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "https://your-server.example/v1" },
      "models": { "your-model-id": {} }
    }
  }
}
```

Use a model ID your server offers. Then enter the key, which is not written to that file:

```powershell
opencode auth login myproxy --method key
```

Pick `myproxy/your-model-id` as the model in OpenCode.

## Handoff

```powershell
asw handoff                 # write HANDOFF.asw.md for this folder
asw codex handoff           # refresh it, pick an account as usual, start Codex on it
asw agy handoff             # same for Antigravity
asw copilot handoff         # same, starting Copilot
asw opencode handoff        # same, starting OpenCode
```

**Your code and conversation go to another provider only when you run a `handoff` command.**
Writing the file is local: `asw` reads the agent's own transcript and calls no model. Starting an
agent on it sends what it reads to that agent's provider.

`HANDOFF.asw.md` holds the first request, up to three later ones, the last reply, up to 20
changed files and, for Codex, the last 5 commands with exit codes (no output). It is at most 6000
characters and may miss things. `asw` writes it at a limit with no other account left, or when
you run a `handoff` command, from the newest Codex or Antigravity session of exactly this folder.
The started agent gets a fixed prompt naming the files that exist, for example `Read
HANDOFF.md, then HANDOFF.asw.md (automatic, from the last session). Check the files before
continuing.`

- `HANDOFF.md` is yours (or your agent's, with the [Tune](#tune) rules). `asw` never writes it.
- `asw` overwrites `HANDOFF.asw.md`, but not one it did not write, that is a link, or that git
  tracks. In a repository it first adds the file to `.git/info/exclude`, so it is not committed
  by accident, and writes nothing if git would still not ignore it (a `!` rule in a
  `.gitignore` does that). No tracked file is edited.
- **Redaction is best effort.** Private keys, JWTs, bearer values, URL credentials, `curl -u`
  passwords and common key prefixes are replaced, and after a name like `password`, `token`,
  `api_key` or `Authorization` the rest of the line goes, so it sometimes removes too much. A
  secret in another shape gets through, so read the file before handing it over if that matters.
- The transcript formats are the agents' own and can change. If one cannot be read you get a
  warning and no file.

## Tune

`asw tune` is opt-in and off until you use it. It is a menu; every change shows the
exact text or line first and asks `[y/N]`, and turning an item off shows what will be removed
and asks again. An agent that is not installed is skipped and reported. The first two items
apply to every installed agent: one shows `on` only if all of them have it, and toggling it
leaves their other items as they are.

1. **Brief answers + HANDOFF.md.** A marked block in Codex's global instructions
   (`AGENTS.override.md` if it has content, else `AGENTS.md` in the Codex folder), an
   `asw`-owned `agy` plugin folder, `~\.gemini\config\plugins\asw-tune`, an `asw`-owned
   Copilot file, `~\.copilot\instructions\asw-tune.instructions.md`, and a marked block in
   OpenCode's `~\.config\opencode\AGENTS.md`. The rules: no
   preamble, short answers, state one assumption instead of stalling, and keep a `HANDOFF.md`
   (goal, state, decisions, next step, under 40 lines, not committed) that the next session
   reads first. That last one is only a rule: the agent is asked to keep the file, and `asw`
   does not write it. The block sits between `<!-- asw tune start: ... -->` and
   `<!-- asw tune end -->`; `asw` only ever edits what is between them and refuses to touch a
   file with duplicate or unbalanced markers. Turning it off removes the block and the blank line
   `asw` added; the file's BOM and line endings are kept, and a file that is empty afterwards is
   deleted. Codex reads only one of the two files, so a block left in the other one is removed
   too, and the preview names both. The first edit of each file is backed up to
   `AGENTS.md.bak` or `AGENTS.override.md.bak` in `%LOCALAPPDATA%\CodexSwitcher`. Codex must be
   closed: `asw` runs the same check as for a switch and refuses otherwise.
   `asw` deletes the `agy` plugin folder only if it holds nothing but its own two files, and for
   Copilot only its own file. OpenCode's file is edited like Codex's, with its first version
   backed up to `opencode-AGENTS.md.bak`. If that file does not exist yet and
   `~\.claude\CLAUDE.md` does, the preview warns you: OpenCode reads `CLAUDE.md` only while it
   has no global `AGENTS.md`.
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
with its version and saved model, the Copilot and OpenCode versions if installed (not having
them is fine), a warning if `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` is set (Copilot
then uses that token instead of your login; only the name is printed), a warning if OpenCode is
1.x, the data folder and its permissions, leftover login copies
(names only), another `asw` running, and the tune state. It never prints a token. It changes
none of your agent settings or logins and does not create or fix the data folder; it only makes
the lock files it needs inside it. It runs `agy --version` and, if you saved a model and `agy`
is signed in and not running, `agy models`: official commands that contact Google. It also runs
`copilot --version` and `opencode --version` if they are installed. `asw` itself opens no
network connections.

Two of the lines are about what fills the context before you type anything. One gives the size
and approximate tokens (bytes / 4) of the instruction files Codex loads in the current folder
(global, plus `AGENTS.md` files from the project root down), and warns above 8 KB or above
`project_doc_max_bytes` (32 KiB by default). The other names the enabled MCP servers in your
Codex `config.toml` and `~\.gemini\config\mcp_config.json` and warns above 3 for either; their
commands, URLs, variables and headers are never printed, and servers added by plugins are not
counted.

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
  `login` and `logout` to them. Copilot and OpenCode arguments are passed through as they are,
  since `asw` keeps no login of theirs.
- Picking a Copilot account in the menu rewrites one field, `lastLoggedInUser`, in Copilot's
  `config.json`. Comments and every other field are kept.
- `HANDOFF.asw.md` is a plain file in your project holding extracts of a session, with
  best-effort redaction. See [Handoff](#handoff).
- `asw` opens no network connections itself. After an agy session it runs `agy usage`, which
  asks Google for your quota (official command, no model tokens). Codex quota is read from local
  session files.
- `asw tune` edits `AGENTS.md`, `config.toml`, an `agy` plugin folder and its own Copilot
  instruction file, only after you confirm, and keeps a backup of the first version of each file
  it did not create. `asw doctor` changes none of your agent settings or logins.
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
| `opencode-AGENTS.md.bak` | OpenCode's `AGENTS.md` before the first `asw tune` edit |

`asw tune` also writes outside this folder, only after you confirm: the block in Codex's
`AGENTS.md`, `tui.status_line` in Codex's `config.toml`, `plugins\asw-tune` under
`~\.gemini\config`, `instructions\asw-tune.instructions.md` in the Copilot folder, and the block
in OpenCode's `AGENTS.md`. Picking a Copilot account in the menu changes `lastLoggedInUser` in
Copilot's `config.json`.

The one file `asw` writes into your project is `HANDOFF.asw.md` (see [Handoff](#handoff)), with
its line in `.git/info/exclude`.

Spare `agy` copies are Credential Manager entries named `AgentSwitcher/agy/_...`. Delete the
ones you no longer need with `cmdkey /delete:<name>`, but leave `_pending` until you have run
`asw agy`: it may be the only copy of your previous login.

| Variable | Purpose |
|---|---|
| `CODEX_HOME` | Codex folder, default `~\.codex` |
| `CODEX_SWITCHER_EXE` | specific `codex.exe` |
| `AGY_SWITCHER_EXE` | specific `agy.exe` |
| `COPILOT_HOME` | Copilot folder, default `~\.copilot` |
| `COPILOT_SWITCHER_EXE` | specific `copilot.exe` |
| `XDG_CONFIG_HOME` | OpenCode's folder is `opencode` under it, default `~\.config` |
| `OPENCODE_CONFIG_DIR` | OpenCode's folder itself; wins over `XDG_CONFIG_HOME` |
| `OPENCODE_SWITCHER_EXE` | specific `opencode.exe` |

## Next

Planned, not built.

**Spend fewer tokens** (opt-in, shown before anything is written)
- [ ] Set Codex auto-compaction (`model_auto_compact_token_limit`), once measured.
- [ ] List skills that are enabled: their descriptions cost context.
- [ ] Suggest lower reasoning effort for routine work and for subagents.
- [ ] Measure before and after on the same task, and publish only measured savings.

No `tool_output_token_limit` option is planned: Codex already caps a tool's output at 10k
tokens, and a lower cap would cost quality.

## Tests

```powershell
python -m unittest -v
```

323 tests on temp folders, dummy tokens and an in-memory credential store. They never start the
real agents. The handoff tests use `git` and are skipped where it matters if it is missing. One
test writes and deletes a throwaway `AgentSwitcher-test/<random>` entry in
Credential Manager. Quota files that are damaged are treated as empty, and the tests check that
too.

`python smoke_test.py` runs `asw` end to end in a temp folder against a fake Codex: `--version`,
`--help`, `list`, `auto on|off`, `tune`, `doctor` and an automatic switch-and-resume after a
limit. GitHub Actions runs both on Python 3.11 and 3.14, then builds the wheel, installs it in a
fresh venv and runs `asw --version`.

## License

[MIT](LICENSE)

Built by [Yassine Krichen](https://github.com/yassine-krichen), 2026.
