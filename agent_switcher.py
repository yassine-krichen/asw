"""Switch accounts for Codex CLI and Antigravity CLI. Windows only, stdlib only.

No error message or log line here may include the content of an auth file, a config file
or a credential.
"""

import base64
import binascii
import codecs
import contextlib
import ctypes
import functools
import json
import msvcrt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Container, Iterator
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

__version__ = "0.2.0"

USAGE = (
    "usage: asw [list | auto on|off | tune | doctor | codex [args...] | agy [args...] | --version]"
)
HELP = (
    f"{USAGE}\n"
    "  list         accounts with their last known quota\n"
    "  auto on|off  pick the account with the most headroom, at launch and after a limit\n"
    "  tune         opt-in: shorter answers, HANDOFF.md, Codex status line, agy default model\n"
    "  doctor       check the setup and say how to fix what is off"
)
AUTH_CLAIM = "https://api.openai.com/auth"
STORE_KEY = "cli_auth_credentials_store"
NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,32}")
# Windows treats these as devices even with an extension, so a snapshot would be lost.
DEVICE_NAMES = {"con", "prn", "aux", "nul"} | {f"{p}{n}" for p in ("com", "lpt") for n in range(10)}
ACCOUNT_FIELDS = ("name", "account_id", "user_id", "email")
# The name atomic_write gives its temp files: mkstemp adds 8 characters.
TEMP_NAME = re.compile(r"\.tmp-[a-z0-9_]{8}\.tmp")
# Absolute paths: Windows searches the current directory before System32.
SYSTEM32 = Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32")

# Bare resume forms, for which the switcher lists the threads itself.
RESUME_FORMS = (["resume"], ["resume", "--all"], ["resume", "--last"])
STATE_DB = re.compile(r"state_([0-9]+)\.sqlite")
UUID_PATTERN = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

AGY_FIELDS = ("name", "email")
AGY_LIVE = "gemini:antigravity"
AGY_PREFIX = "AgentSwitcher/agy/"
AGY_PENDING = AGY_PREFIX + "_pending"
# How `agy usage` names its windows; unknown names are shown as they are.
AGY_WINDOWS = {"weekly": "7d"}
# Starts with a letter or digit, so a saved value can never look like an option.
MODEL_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}")
ANTIGRAVITY_EXIT_WAIT_SECONDS = 10
SESSION_TAIL_BYTES = 4_000_000
KEYRING_PREFIX = b"go-keyring-base64:"


class SwitchError(Exception):
    """An expected failure with a message that is safe to show."""


class Paths(NamedTuple):
    codex_home: Path
    data: Path
    gemini_config: Path

    @property
    def codex_instructions(self) -> Path:
        """The file Codex reads global instructions from: the override if it has content."""
        override = self.codex_home / "AGENTS.override.md"
        try:
            if override.read_text("utf-8", errors="replace").strip():
                return override
        except OSError:
            pass
        return self.codex_home / "AGENTS.md"

    @property
    def codex_instruction_files(self) -> tuple[Path, Path]:
        """The file Codex reads, then the other one."""
        active = self.codex_instructions
        other = "AGENTS.md" if active.name == "AGENTS.override.md" else "AGENTS.override.md"
        return active, self.codex_home / other

    @property
    def agy_tune_dir(self) -> Path:
        return self.gemini_config / "plugins" / "asw-tune"

    @property
    def live_auth(self) -> Path:
        return self.codex_home / "auth.json"

    @property
    def config(self) -> Path:
        return self.codex_home / "config.toml"

    @property
    def registry(self) -> Path:
        return self.data / "accounts.json"

    @property
    def agy_registry(self) -> Path:
        return self.data / "agy-accounts.json"

    @property
    def settings(self) -> Path:
        return self.data / "settings.json"

    def usage(self, agent: str) -> Path:
        return self.data / f"usage-{agent}.json"

    @property
    def auth_dir(self) -> Path:
        return self.data / "auth"

    @property
    def pending(self) -> Path:
        return self.auth_dir / "_pending-previous.json"

    def snapshot(self, name: str) -> Path:
        return self.auth_dir / f"{name}.json"

    def spare(self, kind: str) -> Path:
        """A new timestamped file for a login that belongs to no registered account."""
        return self.auth_dir / f"_{kind}-{datetime.now():%Y%m%d-%H%M%S-%f}.json"


class Identity(NamedTuple):
    account_id: str
    user_id: str
    email: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.account_id, self.user_id)


class Session(NamedTuple):
    """What a finished agent run left behind."""

    code: int
    owner: str | None  # the registered account whose login was live at exit
    reading: dict | None
    resume: list[str]  # arguments that continue this conversation; empty without a reading


class Agent(NamedTuple):
    key: str
    title: str
    plain_forms: list[list[str]]  # the only arguments an automatic resume may replace
    load: Callable[[Paths], list[dict[str, str]]]
    live_name: Callable[[Paths, list[dict[str, str]]], str | None]
    launch: Callable[[Paths, str, list[str]], Session]


def default_paths() -> Paths:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise SwitchError("LOCALAPPDATA is not set")
    home = os.environ.get("CODEX_HOME")
    codex_home = Path(home) if home else Path.home() / ".codex"
    gemini_config = Path.home() / ".gemini" / "config"
    return Paths(codex_home.absolute(), Path(local, "CodexSwitcher").absolute(), gemini_config)


# --- files and permissions ---


@functools.cache
def current_sid() -> str:
    result = subprocess.run(
        [str(SYSTEM32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True
    )
    match = re.search(rb"S-1-[0-9-]+", result.stdout)
    if result.returncode != 0 or not match:
        raise SwitchError("could not determine the current user SID")
    return match.group().decode("ascii")


def restrict(path: Path) -> None:
    """Make a file or directory accessible to the current user only."""
    rights = "(OI)(CI)F" if path.is_dir() else "F"
    result = subprocess.run(
        [
            str(SYSTEM32 / "icacls.exe"),
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"*{current_sid()}:{rights}",
        ],
        capture_output=True,
    )
    if result.returncode != 0:
        raise SwitchError(f"icacls could not restrict {path}; aborting")


def atomic_write(path: Path, data: bytes, *, private: bool) -> None:
    """Replace path with data. private=False keeps the ACL inherited from the folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_id, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(handle_id, "wb") as handle:
            if private:
                # Still empty here, so a failed icacls leaves no secret behind.
                restrict(temp)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(10):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.1)
    finally:
        temp.unlink(missing_ok=True)


def read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def prepare_data_dir(paths: Paths) -> None:
    paths.auth_dir.mkdir(parents=True, exist_ok=True)
    restrict(paths.data)
    restrict(paths.auth_dir)


def remove_stale_temp_files(paths: Paths) -> None:
    """Delete token copies left by a killed write. Only call under the Codex lock."""
    for folder in (paths.codex_home, paths.auth_dir):
        for temp in folder.glob(".tmp-*.tmp"):
            if TEMP_NAME.fullmatch(temp.name) and temp.is_file():
                temp.unlink(missing_ok=True)


@contextlib.contextmanager
def single_instance(paths: Paths, agent: str) -> Iterator[None]:
    """Hold an OS lock so only one switcher touches this agent's logins at a time.

    agent is "codex" or "agy". The lock is freed if the process dies.
    """
    handle = os.open(paths.data / f"lock-{agent}", os.O_RDWR | os.O_CREAT)
    try:
        try:
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        except OSError:
            raise SwitchError(f"another switcher is running for {agent}") from None
        try:
            yield
        finally:
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(handle)


# --- auth files and registry ---


def parse_auth(data: bytes) -> Identity:
    """Validate an auth.json and return who it belongs to."""
    try:
        doc = json.loads(data)
    except ValueError:
        raise SwitchError("auth file is not valid JSON") from None
    if not isinstance(doc, dict):
        raise SwitchError("auth file has an unexpected shape")

    mode = doc.get("auth_mode")
    if doc.get("OPENAI_API_KEY") is not None or (
        isinstance(mode, str) and mode and mode.lower() != "chatgpt"
    ):
        raise SwitchError("API-key auth is not managed")

    tokens = doc.get("tokens")
    if not isinstance(tokens, dict):
        raise SwitchError("auth file has no tokens")
    required = [mode, doc.get("last_refresh")] + [
        tokens.get(field) for field in ("id_token", "access_token", "refresh_token", "account_id")
    ]
    if not all(isinstance(value, str) and value for value in required):
        raise SwitchError("auth file is missing required fields")

    try:
        payload = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        auth = claims[AUTH_CLAIM]
        account_id = auth["chatgpt_account_id"]
        user_id = auth["chatgpt_user_id"]
        email = claims.get("email")
    except (IndexError, KeyError, TypeError, AttributeError, ValueError, binascii.Error):
        raise SwitchError("id_token is unreadable or missing account claims") from None
    if not isinstance(user_id, str) or not user_id:
        raise SwitchError("id_token is unreadable or missing account claims")
    if account_id != tokens["account_id"]:
        raise SwitchError("id_token belongs to a different account than the tokens")
    return Identity(tokens["account_id"], user_id, email if isinstance(email, str) else "")


def identity_or_none(data: bytes | None) -> Identity | None:
    if data is None:
        return None
    try:
        return parse_auth(data)
    except SwitchError:
        return None


def name_error(name: str, accounts: list[dict[str, str]]) -> str | None:
    if not NAME_PATTERN.fullmatch(name):
        return "Use 1-32 letters, digits, '-' or '_'."
    if name.startswith("_"):
        return "Names starting with '_' are reserved."
    if name.lower() in DEVICE_NAMES:
        return "That name is reserved by Windows."
    if any(account["name"].lower() == name.lower() for account in accounts):
        return "That name is already used."
    return None


def load_registry(registry: Path, fields: tuple[str, ...]) -> list[dict[str, str]]:
    raw = read_optional(registry)
    if raw is None:
        return []
    try:
        doc = json.loads(raw)
        if doc["version"] != 1:
            raise ValueError
        accounts = [{field: item[field] for field in fields} for item in doc["accounts"]]
        for account in accounts:
            if not all(isinstance(value, str) for value in account.values()):
                raise ValueError
            # Names become file paths and credential targets, so check them again here.
            if name_error(account["name"], []):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        raise SwitchError(f"{registry} is damaged; fix or delete it") from None
    return accounts


def save_registry(registry: Path, accounts: list[dict[str, str]]) -> None:
    doc = {"version": 1, "accounts": accounts}
    atomic_write(registry, json.dumps(doc, indent=2).encode("utf-8"), private=True)


def load_accounts(paths: Paths) -> list[dict[str, str]]:
    return load_registry(paths.registry, ACCOUNT_FIELDS)


def save_accounts(paths: Paths, accounts: list[dict[str, str]]) -> None:
    save_registry(paths.registry, accounts)


def find_account(accounts: list[dict[str, str]], identity: Identity) -> dict[str, str] | None:
    for account in accounts:
        if (account["account_id"], account["user_id"]) == identity.key:
            return account
    return None


def register_account(paths: Paths, name: str, identity: Identity, data: bytes) -> None:
    snapshot = paths.snapshot(name)
    old = read_optional(snapshot)
    if old is not None:
        # Left over from a lost registry: it may be the only copy of another login.
        owner = identity_or_none(old)
        if owner is None or owner.key != identity.key:
            kept = paths.spare("orphaned")
            os.replace(snapshot, kept)
            print(f"Warning: an older saved login named {name} was kept at {kept}")
    atomic_write(snapshot, data, private=True)
    account = {"name": name, **identity._asdict()}
    save_accounts(paths, load_accounts(paths) + [account])


def ask_name(accounts: list[dict[str, str]]) -> str | None:
    while True:
        try:
            name = input("Name for this account (empty to skip): ").strip()
        except EOFError:
            return None
        if not name:
            return None
        error = name_error(name, accounts)
        if not error:
            return name
        print(error)


# --- config.toml ---


def ensure_file_credential_store(paths: Paths) -> None:
    """Make Codex keep credentials in auth.json, without touching anything else."""
    line = f'{STORE_KEY} = "file"'
    raw = read_optional(paths.config)
    if raw is None:
        atomic_write(paths.config, f"{line}\n".encode("utf-8"), private=False)
        return

    manual = f"Add {line} above the first [table] in {paths.config} yourself."
    try:
        text = raw.decode("utf-8-sig")
        old = tomllib.loads(text)
    except ValueError:
        raise SwitchError(f"{paths.config} could not be parsed; not editing it") from None
    if STORE_KEY in old:
        if old[STORE_KEY] == "file":
            return
        raise SwitchError(
            f"{paths.config} sets {STORE_KEY} to something other than \"file\". "
            "Switching only works with file storage; the config was not changed."
        )

    newline = "\r\n" if "\r\n" in text else "\n"
    table = re.search(r"^[ \t]*\[", text, re.MULTILINE)
    position = table.start() if table else len(text)
    head = text[:position]
    if head and not head.endswith("\n"):
        head += newline
    new_text = head + line + newline + text[position:]
    try:
        new = tomllib.loads(new_text)
    except ValueError:
        new = None
    write_config(paths, raw, new_text, {**old, STORE_KEY: "file"}, manual)


def backup_once(backup: Path, raw: bytes | None) -> None:
    """Keep the file as it was before asw first edited it."""
    if raw is not None and not backup.exists():
        atomic_write(backup, raw, private=True)


def write_config(
    paths: Paths, raw: bytes | None, new_text: str, expected: dict, manual: str = ""
) -> None:
    """Write config.toml only if it parses to exactly `expected`."""
    try:
        new = tomllib.loads(new_text)
    except ValueError:
        new = None
    if new != expected:
        raise SwitchError(f"could not edit config.toml safely; it was not changed. {manual}")
    backup_once(paths.data / "config.toml.bak", raw)
    bom = codecs.BOM_UTF8 if raw and raw.startswith(codecs.BOM_UTF8) else b""
    atomic_write(paths.config, bom + new_text.encode("utf-8"), private=False)


def read_config(paths: Paths) -> tuple[bytes | None, str, dict]:
    raw = read_optional(paths.config)
    try:
        text = (raw or b"").decode("utf-8-sig")
        return raw, text, tomllib.loads(text)
    except ValueError:
        raise SwitchError(f"{paths.config} could not be parsed; not editing it") from None


STATUS_FIELDS = ["model-with-reasoning", "context-remaining", "five-hour-limit", "weekly-limit"]
STATUS_MARK = "# added by asw tune"
STATUS_LINE = f"status_line = {json.dumps(STATUS_FIELDS)} {STATUS_MARK}"
STATUS_HEADER = f"[tui] {STATUS_MARK}"
TUI_HEADER = re.compile(r"\[tui\]\s*(#.*)?")


def status_line_state(text: str, doc: dict) -> str:
    """off, on (the line asw added) or user (set by the user: never touched)."""
    tui = doc.get("tui")
    if isinstance(tui, dict) and "status_line" in tui:
        return "on" if STATUS_LINE in (line.strip() for line in text.splitlines()) else "user"
    return "off"


def table_is_empty(lines: list[str], header: int) -> bool:
    for line in lines[header + 1 :]:
        if line.lstrip().startswith("["):
            return True
        if line.strip():
            return False
    return True


def set_status_line(paths: Paths, on: bool) -> None:
    """Add or remove the Codex status line under [tui]; only the line asw added is removed."""
    raw, text, old = read_config(paths)
    state = status_line_state(text, old)
    if state == "user":
        raise SwitchError("tui.status_line is set by you in config.toml; not changing it")
    if (state == "on") == on:
        return
    tui = old.get("tui", {})
    if not isinstance(tui, dict):
        raise SwitchError("config.toml has a tui entry that is not a table; not changing it")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    if on:
        header = next((i for i, l in enumerate(lines) if TUI_HEADER.fullmatch(l.strip())), None)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += newline
        if header is None:
            separator = [newline] if text.strip() else []
            lines += separator + [STATUS_HEADER + newline, STATUS_LINE + newline]
        else:
            lines.insert(header + 1, STATUS_LINE + newline)
        expected = {**old, "tui": {**tui, "status_line": STATUS_FIELDS}}
    else:
        del lines[next(i for i, line in enumerate(lines) if line.strip() == STATUS_LINE)]
        kept = {key: value for key, value in tui.items() if key != "status_line"}
        expected = {key: value for key, value in old.items() if key != "tui"}
        header = next((i for i, l in enumerate(lines) if l.strip() == STATUS_HEADER), None)
        gone = header is not None and table_is_empty(lines, header)
        if gone:
            # The table asw created goes too, with the blank line asw put in front of it.
            start = header - 1 if header > 0 and not lines[header - 1].strip() else header
            del lines[start : header + 1]
        if kept or not gone:
            expected["tui"] = kept
    write_config(paths, raw, "".join(lines), expected)


# --- processes ---


def query_processes() -> list[dict]:
    script = (
        "$ErrorActionPreference='Stop';"
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-CimInstance Win32_Process|"
        "Select-Object Name,ProcessId,ExecutablePath,CommandLine|"
        "ConvertTo-Json -Compress"
    )
    # A PSModulePath inherited from PowerShell 7 can break Windows PowerShell.
    env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    powershell = SYSTEM32 / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    failure = SwitchError("could not list running processes; refusing to continue")
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            env=env,
            timeout=60,
        )
        if result.returncode != 0:
            raise failure
        rows = json.loads(result.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise failure from None
    if not isinstance(rows, list) or not rows:
        raise failure
    return rows


def is_codex_process(row: dict) -> bool:
    name = (row.get("Name") or "").lower()
    if name == "codex-windows-sandbox-service.exe":
        return False
    if name.startswith("codex") and name.endswith(".exe"):
        return True
    if "\\windowsapps\\openai.codex_" in (row.get("ExecutablePath") or "").lower():
        return True
    command = (row.get("CommandLine") or "").lower().replace("/", "\\")
    return name == "node.exe" and "@openai\\codex" in command


def is_daemon_process(row: dict, paths: Paths) -> bool:
    """Whether the process runs from the app-server daemon's own package folder."""
    executable = row.get("ExecutablePath")
    if not executable:
        return False
    folder = paths.codex_home / "packages" / "app-server-daemon"
    root = os.path.normcase(os.path.realpath(folder))
    return os.path.normcase(os.path.realpath(executable)).startswith(root + os.sep)


def command_arguments(row: dict) -> list[str]:
    command = (row.get("CommandLine") or "").strip()
    # Drop the program name, which is quoted if it contains spaces.
    program = re.match(r'"[^"]*"|\S+', command)
    return command[program.end() :].split() if program else []


def is_daemon_updater(row: dict, paths: Paths) -> bool:
    """The daemon's auto-updater outlives `daemon stop` and does not use the login."""
    if command_arguments(row)[:3] != ["app-server", "daemon", "pid-update-loop"]:
        return False
    return is_daemon_process(row, paths)


def running_codex_processes(paths: Paths) -> list[dict]:
    return [
        row
        for row in query_processes()
        if is_codex_process(row) and not is_daemon_updater(row, paths)
    ]


def stop_app_server_daemon() -> None:
    try:
        subprocess.run(
            codex_command() + ["app-server", "daemon", "stop"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass  # the process check that follows decides, and refuses if it is still there


def ensure_codex_not_running(paths: Paths) -> None:
    """Refuse while Codex runs, after stopping its daemon if that is all there is."""
    running = running_codex_processes(paths)
    # Codex leaves the daemon behind after every session. With anything else running,
    # the daemon may be in use, so it is left alone.
    if running and all(is_daemon_process(row, paths) for row in running):
        print("Stopping the Codex background daemon (codex app-server daemon stop).")
        stop_app_server_daemon()
        for _ in range(5):
            time.sleep(1)
            running = running_codex_processes(paths)
            if not running:
                return
    if running:
        raise SwitchError(
            "close Codex first (a background remote-control server stops with "
            f"`codex remote-control stop`). Running: {describe(running)}"
        )


def describe(rows: list[dict]) -> str:
    # Names and PIDs only: command lines can carry secrets.
    return ", ".join(f"{row.get('Name')} (PID {row.get('ProcessId')})" for row in rows)


def is_antigravity_process(row: dict) -> bool:
    name = (row.get("Name") or "").lower()
    if name in ("agy.exe", "antigravity.exe"):
        return True
    path = (row.get("ExecutablePath") or "").lower()
    return name.startswith("language_server") and name.endswith(".exe") and "antigravity" in path


def is_agy_updater(row: dict) -> bool:
    """agy leaves `agy.exe --bg-updater` running after every session; it uses no login."""
    executable, local = row.get("ExecutablePath"), os.environ.get("LOCALAPPDATA")
    if (row.get("Name") or "").lower() != "agy.exe" or not executable or not local:
        return False
    folder = os.path.normcase(os.path.realpath(Path(local, "agy")))
    path = os.path.normcase(os.path.realpath(executable))
    return path.startswith(folder + os.sep) and command_arguments(row)[:1] == ["--bg-updater"]


def running_antigravity_processes() -> list[dict]:
    return [
        row for row in query_processes() if is_antigravity_process(row) and not is_agy_updater(row)
    ]


def ensure_antigravity_not_running() -> None:
    """Refuse while Antigravity runs, after giving a just-quit agy time to exit."""
    running = running_antigravity_processes()
    # agy can outlive /exit by a few seconds. A failing query raises and refuses, so a
    # re-check never passes by guessing.
    if running:
        print("Waiting for agy to exit...")
    for _ in range(ANTIGRAVITY_EXIT_WAIT_SECONDS):
        if not running:
            return
        time.sleep(1)
        running = running_antigravity_processes()
    if running:
        raise SwitchError(
            "close Antigravity first; a background agy server can be stopped from Task "
            f"Manager. Running: {describe(running)}"
        )


# --- launching codex ---


def find_on_path(name: str) -> str | None:
    # Unlike shutil.which, never picks up a binary planted in the current directory.
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        if os.path.isabs(folder) and os.path.isfile(os.path.join(folder, name)):
            return os.path.join(folder, name)
    return None


def codex_command() -> list[str]:
    override = os.environ.get("CODEX_SWITCHER_EXE")
    if override:
        if override.lower().endswith((".cmd", ".bat")):
            raise SwitchError("CODEX_SWITCHER_EXE must be an .exe, not a batch file")
        return [override]
    appdata = os.environ.get("APPDATA")
    if appdata:
        script = Path(appdata, "npm", "node_modules", "@openai", "codex", "bin", "codex.js")
        node = find_on_path("node.exe")
        if node and script.is_file():
            return [node, str(script)]
    exe = find_on_path("codex.exe")
    if exe:
        return [exe]
    raise SwitchError("Codex CLI not found; install it or set CODEX_SWITCHER_EXE")


def agy_command() -> list[str]:
    override = os.environ.get("AGY_SWITCHER_EXE")
    if override:
        if not override.lower().endswith(".exe"):
            raise SwitchError("AGY_SWITCHER_EXE must be an .exe")
        return [override]
    local = os.environ.get("LOCALAPPDATA")
    if local and Path(local, "agy", "bin", "agy.exe").is_file():
        return [str(Path(local, "agy", "bin", "agy.exe"))]
    exe = find_on_path("agy.exe")
    if exe:
        return [exe]
    raise SwitchError("Antigravity CLI not found; install it or set AGY_SWITCHER_EXE")


def run_codex(args: list[str]) -> int:
    return run_and_wait(codex_command() + args)


def run_agy(args: list[str]) -> int:
    return run_and_wait(agy_command() + args)


def run_and_wait(command: list[str]) -> int:
    # Not subprocess.run: it kills the child on Ctrl+C.
    process = subprocess.Popen(command, cwd=os.getcwd())
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            continue


# --- codex resume ---


def plain_folder(folder: str) -> str:
    """Drop the long-path prefix Codex stores in front of folders."""
    if folder.startswith("\\\\?\\UNC\\"):
        return "\\\\" + folder[8:]
    return folder.removeprefix("\\\\?\\")


def folder_key(folder: str) -> str:
    return os.path.normcase(os.path.normpath(plain_folder(folder)))


def one_line(text: object, width: int) -> str:
    """Make stored text safe to print: one line, no control characters."""
    flat = " ".join(str(text).split())
    clean = "".join(char for char in flat if char.isprintable())[:width]
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return clean.encode(encoding, "replace").decode(encoding)


def format_time(value: object) -> str:
    try:
        seconds = value / 1000 if value > 1e11 else value
        return f"{datetime.fromtimestamp(seconds):%Y-%m-%d %H:%M}"
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def list_threads(paths: Paths, cwd: str | None) -> list[tuple[str, str]]:
    """Up to 20 (id, label) pairs, newest first. cwd=None lists every folder."""
    databases = {
        int(match[1]): path
        for path in paths.codex_home.glob("state_*.sqlite")
        if (match := STATE_DB.fullmatch(path.name))
    }
    if not databases:
        return []
    wanted = None if cwd is None else {folder_key(cwd), folder_key(os.path.realpath(cwd))}
    uri = databases[max(databases)].as_uri() + "?mode=ro"
    threads: list[tuple[str, str]] = []
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as database:
        rows = database.execute(
            "SELECT id, cwd, updated_at, name, title, preview FROM threads "
            "WHERE archived = 0 AND (thread_source = 'user' OR thread_source IS NULL) "
            "ORDER BY updated_at DESC"
        )
        for thread_id, folder, updated, *texts in rows:
            if not isinstance(thread_id, str) or not UUID_PATTERN.fullmatch(thread_id):
                continue
            folder = str(folder or "")
            if wanted is not None and folder_key(folder) not in wanted:
                continue
            title = next((value for value in texts if value), "(untitled)")
            label = f"{format_time(updated)}  {one_line(title, 70)}"
            if wanted is None:
                label += f"  [{one_line(plain_folder(folder), 60)}]"
            threads.append((thread_id, label))
            if len(threads) == 20:
                break
    return threads


def resume_args(paths: Paths, args: list[str]) -> list[str]:
    """Codex's own picker hides other accounts' threads, but `resume <id>` opens them."""
    if args not in RESUME_FORMS:
        return args
    try:
        threads = list_threads(paths, None if "--all" in args else os.getcwd())
    except (sqlite3.Error, OSError, ValueError):
        return args
    if not threads:
        return args
    if "--last" in args:
        return ["resume", threads[0][0]]
    print("\nRESUME")
    for number, (_, label) in enumerate(threads, 1):
        print(f"{number}. {label}")
    while True:
        answer = input("Number (empty for Codex's own picker): ").strip()
        if not answer:
            return args
        if answer.isdecimal() and 1 <= int(answer) <= len(threads):
            return ["resume", threads[int(answer) - 1][0]]
        print("Invalid choice.")


# --- settings and quota ---
#
# Quota is shown and used to pick accounts, never to protect a login, so damaged quota files
# count as empty instead of stopping a switch. Codex quota comes from its local session files.
# agy quota comes from `agy usage`, which asks Google; asw opens no network connection itself.


def load_settings(paths: Paths) -> dict:
    try:
        doc = json.loads(read_optional(paths.settings) or b"{}")
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def save_setting(paths: Paths, key: str, value: object) -> None:
    """Change one setting and keep the others. None removes it."""
    settings = {**load_settings(paths), "version": 1}
    if value is None:
        settings.pop(key, None)
    else:
        settings[key] = value
    atomic_write(paths.settings, json.dumps(settings).encode("utf-8"), private=True)


def auto_enabled(paths: Paths) -> bool:
    return load_settings(paths).get("auto") is True


def agy_model(paths: Paths) -> str | None:
    """The saved default model. A damaged value is ignored: it ends up on a command line."""
    model = load_settings(paths).get("agy_model")
    return model if isinstance(model, str) and MODEL_SLUG.fullmatch(model) else None


def with_model(paths: Paths, args: list[str]) -> list[str]:
    """Add the saved model unless the user chose one."""
    model = agy_model(paths)
    chosen = ("-m", "--model")
    if not model or any(arg in chosen or arg.startswith(("-m=", "--model=")) for arg in args):
        return args
    return ["--model", model] + args


def window_label(minutes: object) -> str:
    """Name a window by its length: 1440 minutes make a day, 60 an hour."""
    if isinstance(minutes, int) and minutes > 0:
        if minutes % 1440 == 0:
            return f"{minutes // 1440}d"
        if minutes % 60 == 0:
            return f"{minutes // 60}h"
    return "?"


def window_reset(window: dict, now: float) -> bool:
    return window["resets_at"] is not None and window["resets_at"] <= now


def clean_reading(raw: object) -> dict | None:
    """Validate a reading from a quota source or from disk; neither is trusted."""
    try:
        windows = []
        for window in raw["windows"]:
            used, resets = float(window["used"]), window.get("resets_at")
            if not 0 <= used <= 1e6:
                raise ValueError
            windows.append(
                {
                    "label": one_line(window["label"], 12),
                    "used": used,
                    "resets_at": None if resets is None else float(resets),
                }
            )
        if not windows:
            raise ValueError
        plan = raw.get("plan")
        return {
            "at": one_line(raw["at"], 25),
            "plan": one_line(plan, 12) if plan else None,
            "reached": raw["reached"] is True,
            "windows": windows,
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def make_reading(plan: object, windows: list[dict], flagged: bool) -> dict | None:
    """A reading counts as at its limit if the agent said so or a window is full."""
    raw = {"at": datetime.now().isoformat(timespec="seconds"), "plan": plan}
    reading = clean_reading({**raw, "reached": flagged, "windows": windows})
    now = time.time()
    if reading and any(w["used"] >= 100 and not window_reset(w, now) for w in reading["windows"]):
        reading["reached"] = True
    return reading


def codex_reading_in(line: str) -> dict | None:
    """The rate limits in one session-file line, if it is a token_count event."""
    if '"token_count"' not in line:
        return None
    try:
        event = json.loads(line)
        payload = event["payload"]
        if event["type"] != "event_msg" or payload["type"] != "token_count":
            return None
        limits = payload["rate_limits"]
        windows = [
            {
                "label": window_label(window.get("window_minutes")),
                "used": window.get("used_percent"),
                "resets_at": window.get("resets_at"),
            }
            for window in (limits.get("primary"), limits.get("secondary"))
            if isinstance(window, dict)
        ]
        return make_reading(
            limits.get("plan_type"), windows, bool(limits.get("rate_limit_reached_type"))
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def newest_reading(lines: list[str]) -> dict | None:
    for line in reversed(lines):
        reading = codex_reading_in(line)
        if reading:
            return reading
    return None


def reading_in_file(path: Path) -> dict | None:
    """Look at the end of a session file first: it can be tens of megabytes."""
    with path.open("rb") as handle:
        start = max(0, handle.seek(0, os.SEEK_END) - SESSION_TAIL_BYTES)
        handle.seek(start)
        tail = handle.read().decode("utf-8", errors="replace").splitlines()
    reading = newest_reading(tail[1:] if start else tail)  # the first line may be cut off
    if reading or not start:
        return reading
    return newest_reading(path.read_text("utf-8", errors="replace").splitlines())


def find_codex_reading(paths: Paths, since: float) -> tuple[dict, str] | None:
    """The newest reading in a session file written since `since`, and that session's id."""
    try:
        files = paths.codex_home.glob("sessions/*/*/*/rollout-*.jsonl")
        for modified, path in sorted(((f.stat().st_mtime, f) for f in files), reverse=True):
            thread = path.stem[-36:]  # rollout-<date>-<thread id>
            if modified < since:
                break
            if not UUID_PATTERN.fullmatch(thread):
                continue
            reading = reading_in_file(path)
            if reading:
                return reading, thread
    except OSError:
        pass
    return None


def iso_to_epoch(value: object) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def agy_reading_in(output: object) -> dict | None:
    """Read `agy usage --json` into one window per kind, keeping the most used bucket."""
    fullest: dict[str, dict] = {}
    try:
        for group in output["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                fraction = bucket["remaining_fraction"]
                if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
                    return None
                if not 0 <= fraction <= 1:
                    return None
                label = AGY_WINDOWS.get(bucket["window"], bucket["window"])
                window = {
                    "label": label,
                    "used": (1 - fraction) * 100,
                    "resets_at": iso_to_epoch(bucket.get("reset_time")),
                }
                if label not in fullest or window["used"] > fullest[label]["used"]:
                    fullest[label] = window
    except (KeyError, TypeError, AttributeError):
        return None
    return make_reading(None, list(fullest.values()), False)


def command_output(command: list[str], timeout: int = 60) -> str | None:
    """Run a command and return its output, or None if it failed. Never asks for input."""
    try:
        # A file, not a pipe: the updater agy leaves behind would keep a pipe open for minutes.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
            output.seek(0)
            text = output.read().decode("utf-8", errors="replace")
        return text if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def agy_output(args: list[str]) -> str | None:
    try:
        return command_output(agy_command() + args)
    except SwitchError:
        return None


def read_agy_usage() -> dict | None:
    """Ask `agy usage --json`: no model tokens, no conversation. Any failure gives None."""
    print("Reading agy usage...")
    text = agy_output(["usage", "--json"])
    try:
        return agy_reading_in(json.loads(text)) if text is not None else None
    except ValueError:
        return None


def load_usage(paths: Paths, agent: str) -> dict[str, dict]:
    """Saved readings by account name."""
    try:
        doc = json.loads(read_optional(paths.usage(agent)) or b"{}")
        if doc["version"] != 1:
            return {}
        return {
            str(name): {
                "last_used": str(entry.get("last_used") or ""),
                "reading": clean_reading(entry.get("reading")),
            }
            for name, entry in doc["accounts"].items()
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}


def save_usage(paths: Paths, agent: str, accounts: dict[str, dict]) -> None:
    doc = {"version": 1, "accounts": accounts}
    atomic_write(paths.usage(agent), json.dumps(doc, indent=2).encode("utf-8"), private=True)


def record_usage(paths: Paths, agent: str, name: str, reading: dict | None) -> None:
    """Note a session on this account. Without a new reading the old one stays."""
    accounts = load_usage(paths, agent)
    old = accounts.get(name, {}).get("reading")
    used = datetime.now().isoformat(timespec="seconds")
    accounts[name] = {"last_used": used, "reading": reading or old}
    save_usage(paths, agent, accounts)


def forget_usage(paths: Paths, agent: str, name: str) -> None:
    accounts = load_usage(paths, agent)
    if accounts.pop(name, None) is not None:
        save_usage(paths, agent, accounts)


def fullest_window(reading: dict, now: float) -> dict | None:
    """The most used window that has not reset yet."""
    active = [window for window in reading["windows"] if not window_reset(window, now)]
    return max(active, key=lambda window: window["used"], default=None)


def headroom(entry: dict | None, now: float) -> float:
    """Percent left in the most used window. No reading counts as all of it."""
    reading = entry["reading"] if entry else None
    fullest = fullest_window(reading, now) if reading else None
    if not fullest:
        return 100.0
    return 0.0 if reading["reached"] else 100 - fullest["used"]


def best_account(
    names: list[str], usage: dict[str, dict], live: str | None, now: float
) -> str | None:
    """The account with the most headroom; ties go to the live one, then to name order."""
    ranked = sorted(names, key=lambda n: (-headroom(usage.get(n), now), n != live, n))
    return ranked[0] if ranked and headroom(usage.get(ranked[0]), now) > 0 else None


def quota_text(entry: dict | None, now: float, resets: bool = True) -> str:
    reading = entry["reading"] if entry else None
    if not reading:
        return "no reading yet"
    parts = []
    for window in reading["windows"]:
        if window_reset(window, now):
            parts.append(f"{window['label']} reset")
            continue
        text = f"{window['label']} {window['used']:.0f}%"
        if resets and window["resets_at"]:
            text += f" (resets {format_time(window['resets_at'])})"
        parts.append(text)
    return ", ".join(parts)


def limit_text(reading: dict, now: float) -> str:
    window = fullest_window(reading, now)
    if not window:
        return "its limit"
    text = f"its {window['label']} limit"
    return text + (f" (resets {format_time(window['resets_at'])})" if window["resets_at"] else "")


def pick_by_headroom(
    paths: Paths, agent: Agent, skip: Container[str] = ()
) -> tuple[str | None, str]:
    """The account with the most headroom and its quota, or None and why there is none."""
    accounts = agent.load(paths)
    names = [account["name"] for account in accounts if account["name"] not in skip]
    usage, now = load_usage(paths, agent.key), time.time()
    best = best_account(names, usage, agent.live_name(paths, accounts), now)
    if best:
        return best, quota_text(usage.get(best), now, resets=False)
    if not names:
        return None, ""
    # Every account has a reading here, or it would have had headroom.
    resets = [
        (window["resets_at"], name)
        for name in names
        for window in usage[name]["reading"]["windows"]
        if window["used"] >= 100 and window["resets_at"] and not window_reset(window, now)
    ]
    note = f"All {agent.title} accounts are at their limit"
    if resets:
        when, name = min(resets)
        note += f"; first reset: {name} at {format_time(when)}"
    return None, note


# --- switching ---


def recover_pending(paths: Paths) -> None:
    """Clean up after an "Add account" that was killed before it could restore."""
    if not paths.pending.exists():
        return
    # Another switcher window may be in the middle of a login right now.
    ensure_codex_not_running(paths)
    if paths.live_auth.exists():
        kept = paths.spare("pending-previous")
        os.replace(paths.pending, kept)
        print(f"Warning: an interrupted login left a saved copy; kept at {kept}")
        return
    atomic_write(paths.live_auth, paths.pending.read_bytes(), private=False)
    paths.pending.unlink()
    print("Restored the Codex login from an interrupted 'Add account'.")


def sync_live(paths: Paths) -> None:
    """Save the live auth.json (with any rotated tokens) back to its owner."""
    data = read_optional(paths.live_auth)
    if data is None:
        return
    try:
        identity = parse_auth(data)
    except SwitchError as error:
        kept = paths.spare("unreadable")
        atomic_write(kept, data, private=True)
        print(f"Warning: current auth.json is not usable ({error}); copied to {kept}")
        return
    owner = find_account(load_accounts(paths), identity)
    if owner:
        atomic_write(paths.snapshot(owner["name"]), data, private=True)
        return
    kept = paths.spare("unregistered")
    atomic_write(kept, data, private=True)
    print(f"Warning: current login is not registered; copied to {kept}")


def switch_account(paths: Paths, name: str) -> None:
    ensure_codex_not_running(paths)
    ensure_file_credential_store(paths)
    sync_live(paths)

    account = next((a for a in load_accounts(paths) if a["name"] == name), None)
    if not account:
        raise SwitchError(f"no account named {name}")
    key = (account["account_id"], account["user_id"])
    data = read_optional(paths.snapshot(name))
    identity = identity_or_none(data)
    if identity is None or identity.key != key:
        raise SwitchError(
            f"the saved login for {name} is missing, invalid or belongs to someone else. "
            "Use 'Add account' to log in to it again."
        )

    previous = read_optional(paths.live_auth)
    current = identity_or_none(previous)
    if current and current.key == key:
        return
    try:
        atomic_write(paths.live_auth, data, private=False)
        if parse_auth(paths.live_auth.read_bytes()).key != key:
            raise SwitchError("auth.json did not verify after writing; previous login restored")
    except BaseException:
        if previous is None:
            paths.live_auth.unlink(missing_ok=True)
        elif read_optional(paths.live_auth) != previous:
            atomic_write(paths.live_auth, previous, private=False)
        raise


def finish_session(
    paths: Paths, agent: Agent, code: int, reading: dict | None, resume: list[str]
) -> Session:
    """Credit the reading to whoever's login is live now; that is not always who was picked."""
    owner = None
    try:
        owner = agent.live_name(paths, agent.load(paths))
        if owner:
            record_usage(paths, agent.key, owner, reading)
    except (SwitchError, OSError) as error:
        print(f"Warning: could not record usage: {error}")
    return Session(code, owner, reading, resume if reading else [])


def switch_and_launch(paths: Paths, name: str, args: list[str]) -> Session:
    switch_account(paths, name)
    started = time.time() - 2  # file times can lag the clock
    code = run_codex(resume_args(paths, args))
    try:
        sync_live(paths)
    except (SwitchError, OSError) as error:
        print(f"Warning: could not save the login after Codex exited: {error}")
    if args[:1] == ["resume"] and code != 0:
        print(
            "Hint: local sessions are shared between accounts, but continuing one "
            "server-side under a different account is not guaranteed."
        )
    reading, thread = find_codex_reading(paths, started) or (None, "")
    return finish_session(paths, CODEX, code, reading, codex_resume_args(paths, thread))


def add_account(paths: Paths) -> None:
    # `codex login` first revokes whatever login is live, so it must be moved aside.
    ensure_codex_not_running(paths)
    codex_command()  # fail before the live login is moved if Codex cannot be found
    ensure_file_credential_store(paths)
    sync_live(paths)

    previous = read_optional(paths.live_auth)
    if previous is not None:
        # Copy, verify, unlink: works across drives and the copy gets a private ACL.
        atomic_write(paths.pending, previous, private=True)
        if paths.pending.read_bytes() != previous:
            raise SwitchError("could not set the current login aside; nothing was changed")
        paths.live_auth.unlink()

    restore = previous
    try:
        print("Tip: for a second account, open the login link in a private browser window.")
        run_codex(["login"])
        data = read_optional(paths.live_auth)
        if data is None:
            raise SwitchError("login did not complete; nothing was added")
        identity = parse_auth(data)

        # Saved before anything can fail or be cancelled, so the new login is never lost.
        spare = paths.spare("unregistered")
        atomic_write(spare, data, private=True)

        before = identity_or_none(previous)
        if previous is None or (before and before.key == identity.key):
            restore = None  # keep the fresh tokens live

        accounts = load_accounts(paths)
        existing = find_account(accounts, identity)
        if existing:
            atomic_write(paths.snapshot(existing["name"]), data, private=True)
            spare.unlink()
            print(f"Updated the saved login for {existing['name']}.")
            return
        print(f"Logged in as {identity.email or 'unknown email'}.")
        name = ask_name(accounts)
        if name is None:
            print(f"Not registered. The login was kept at {spare}")
            return
        register_account(paths, name, identity, data)
        spare.unlink()
        print(f"Added {name}.")
    finally:
        if restore is not None:
            atomic_write(paths.live_auth, restore, private=False)
        paths.pending.unlink(missing_ok=True)


def offer_to_register_live(paths: Paths) -> None:
    data = read_optional(paths.live_auth)
    if data is None:
        return
    try:
        identity = parse_auth(data)
    except SwitchError as error:
        print(f"Warning: the current Codex login is not managed: {error}")
        return
    accounts = load_accounts(paths)
    if find_account(accounts, identity):
        return
    print(f"The current Codex login ({identity.email or 'unknown email'}) is not saved yet.")
    name = ask_name(accounts)
    if name:
        register_account(paths, name, identity, data)
        print(f"Saved as {name}.")


# --- Windows Credential Manager ---

CRED_TYPE_GENERIC = 1
ERROR_NOT_FOUND = 1168


class CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class Credential(NamedTuple):
    blob: bytes
    username: str | None
    persist: int


@functools.cache
def credential_api() -> ctypes.WinDLL:
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.POINTER(CREDENTIALW)
    dword = wintypes.DWORD
    api.CredReadW.argtypes = [wintypes.LPCWSTR, dword, dword, ctypes.POINTER(pointer)]
    api.CredReadW.restype = wintypes.BOOL
    api.CredWriteW.argtypes = [pointer, dword]
    api.CredWriteW.restype = wintypes.BOOL
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, dword, dword]
    api.CredDeleteW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    return api


def credential_error(action: str, target: str) -> SwitchError:
    code = ctypes.get_last_error()
    return SwitchError(f"Credential Manager could not {action} {target} (error {code})")


def cred_read(target: str) -> Credential | None:
    api = credential_api()
    pointer = ctypes.POINTER(CREDENTIALW)()
    if not api.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        if ctypes.get_last_error() == ERROR_NOT_FOUND:
            return None
        raise credential_error("read", target)
    try:
        found = pointer.contents
        size = found.CredentialBlobSize
        blob = ctypes.string_at(found.CredentialBlob, size) if size else b""
        return Credential(blob, found.UserName, found.Persist)
    finally:
        api.CredFree(pointer)


def cred_write(target: str, credential: Credential) -> None:
    size = len(credential.blob)
    buffer = (ctypes.c_ubyte * size).from_buffer_copy(credential.blob)
    entry = CREDENTIALW(
        Type=CRED_TYPE_GENERIC,
        TargetName=target,
        CredentialBlobSize=size,
        CredentialBlob=ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
        Persist=credential.persist,
        UserName=credential.username,
    )
    if not credential_api().CredWriteW(ctypes.byref(entry), 0):
        raise credential_error("write", target)


def cred_delete(target: str) -> None:
    if not credential_api().CredDeleteW(target, CRED_TYPE_GENERIC, 0):
        if ctypes.get_last_error() != ERROR_NOT_FOUND:
            raise credential_error("delete", target)


def store_credential(target: str, credential: Credential) -> None:
    cred_write(target, credential)
    if cred_read(target) != credential:
        raise SwitchError(f"Credential Manager did not store {target} correctly")


# --- antigravity ---


def agy_email(blob: bytes) -> str:
    """Who an Antigravity login belongs to."""
    failure = SwitchError("the Antigravity login is unreadable or has no email")
    try:
        if blob.startswith(KEYRING_PREFIX):
            blob = base64.b64decode(blob[len(KEYRING_PREFIX) :], validate=True)
        doc = json.loads(blob.decode("utf-8"))
        email = doc["id_token_email"]
        refresh_token = doc["token"]["refresh_token"]
    except (ValueError, KeyError, TypeError):
        raise failure from None
    # A login without a refresh token must not replace a good saved one.
    if not all(isinstance(value, str) and value.strip() for value in (email, refresh_token)):
        raise failure
    return email


def agy_email_or_none(credential: Credential | None) -> str | None:
    if credential is None:
        return None
    try:
        return agy_email(credential.blob)
    except SwitchError:
        return None


def same_email(first: str | None, second: str | None) -> bool:
    return first is not None and second is not None and first.casefold() == second.casefold()


def load_agy_accounts(paths: Paths) -> list[dict[str, str]]:
    return load_registry(paths.agy_registry, AGY_FIELDS)


def find_agy_account(accounts: list[dict[str, str]], email: str) -> dict[str, str] | None:
    return next((a for a in accounts if same_email(a["email"], email)), None)


def agy_spare(kind: str) -> str:
    return f"{AGY_PREFIX}_{kind}-{datetime.now():%Y%m%d-%H%M%S-%f}"


def save_agy_login(name: str, credential: Credential) -> None:
    """Save under a name without ever overwriting another email's login."""
    target = AGY_PREFIX + name
    old = cred_read(target)
    if old is not None and not same_email(agy_email_or_none(old), agy_email(credential.blob)):
        kept = agy_spare("orphaned")
        store_credential(kept, old)
        print(f"Warning: an older saved login named {name} was kept as {kept}")
    store_credential(target, credential)


def register_agy_account(paths: Paths, name: str, credential: Credential) -> None:
    save_agy_login(name, credential)
    account = {"name": name, "email": agy_email(credential.blob)}
    save_registry(paths.agy_registry, load_agy_accounts(paths) + [account])


def recover_agy_pending() -> None:
    """Clean up after an "Add account" that was killed before it could restore."""
    pending = cred_read(AGY_PENDING)
    if pending is None:
        return
    # Another switcher window may be in the middle of a sign-in right now.
    ensure_antigravity_not_running()
    if cred_read(AGY_LIVE) is None:
        store_credential(AGY_LIVE, pending)
        print("Restored the Antigravity login from an interrupted 'Add account'.")
    else:
        kept = agy_spare("pending-previous")
        store_credential(kept, pending)
        print(f"Warning: an interrupted Antigravity sign-in left a saved copy; kept as {kept}")
    cred_delete(AGY_PENDING)


def sync_agy_live(paths: Paths) -> str | None:
    """Save the live login back to its owner. Returns a spare target if it has none."""
    live = cred_read(AGY_LIVE)
    if live is None:
        return None
    try:
        email = agy_email(live.blob)
    except SwitchError as error:
        raise SwitchError(f"{error} (entry {AGY_LIVE}); it was left as it is") from None
    owner = find_agy_account(load_agy_accounts(paths), email)
    if owner:
        save_agy_login(owner["name"], live)
        return None
    spare = agy_spare("unregistered")
    store_credential(spare, live)
    print(f"Warning: the current Antigravity login is not registered; copied to {spare}")
    return spare


def offer_to_register_agy(paths: Paths) -> bool:
    live = cred_read(AGY_LIVE)
    if live is None:
        return False
    try:
        email = agy_email(live.blob)
    except SwitchError as error:
        print(f"Warning: {error}")
        return False
    accounts = load_agy_accounts(paths)
    if find_agy_account(accounts, email):
        return False
    print(f"The current Antigravity login ({email}) is not saved yet.")
    name = ask_name(accounts)
    if not name:
        return False
    register_agy_account(paths, name, live)
    print(f"Saved as {name}.")
    return True


def switch_agy_account(paths: Paths, name: str) -> None:
    ensure_antigravity_not_running()
    sync_agy_live(paths)

    account = next((a for a in load_agy_accounts(paths) if a["name"] == name), None)
    if not account:
        raise SwitchError(f"no account named {name}")
    saved = cred_read(AGY_PREFIX + name)
    if saved is None or not same_email(agy_email_or_none(saved), account["email"]):
        raise SwitchError(
            f"the saved login for {name} is missing, invalid or belongs to someone else. "
            "Use 'Add account' to sign in to it again."
        )

    previous = cred_read(AGY_LIVE)
    if same_email(agy_email_or_none(previous), account["email"]):
        return
    try:
        store_credential(AGY_LIVE, saved)
    except BaseException:
        if previous is None:
            cred_delete(AGY_LIVE)
        elif cred_read(AGY_LIVE) != previous:
            store_credential(AGY_LIVE, previous)
        raise


def switch_and_launch_agy(paths: Paths, name: str, args: list[str]) -> Session:
    switch_agy_account(paths, name)
    code = run_agy(with_model(paths, args))
    # Before the sync: `agy usage` can refresh the login. Without a login there is nothing to ask.
    reading = read_agy_usage() if agy_email_or_none(cred_read(AGY_LIVE)) else None
    try:
        spare = sync_agy_live(paths)
        if spare and offer_to_register_agy(paths):
            cred_delete(spare)
    except (SwitchError, OSError) as error:
        print(f"Warning: could not save the login after Antigravity exited: {error}")
    return finish_session(paths, AGY, code, reading, ["-c"])


def live_codex_name(paths: Paths, accounts: list[dict[str, str]]) -> str | None:
    identity = identity_or_none(read_optional(paths.live_auth))
    owner = find_account(accounts, identity) if identity else None
    return owner["name"] if owner else None


def live_agy_name(paths: Paths, accounts: list[dict[str, str]]) -> str | None:
    email = agy_email_or_none(cred_read(AGY_LIVE)) if accounts else None
    owner = find_agy_account(accounts, email) if email else None
    return owner["name"] if owner else None


CODEX = Agent(
    "codex", "Codex", [[], *RESUME_FORMS], load_accounts, live_codex_name, switch_and_launch
)
AGY = Agent(
    "agy",
    "Antigravity",
    [[], ["-c"], ["--continue"]],
    load_agy_accounts,
    live_agy_name,
    switch_and_launch_agy,
)


def add_agy_account(paths: Paths) -> None:
    ensure_antigravity_not_running()
    agy_command()  # fail before the live login is moved if agy cannot be found
    sync_agy_live(paths)

    previous = cred_read(AGY_LIVE)
    if previous is not None:
        store_credential(AGY_PENDING, previous)
        cred_delete(AGY_LIVE)

    restore = previous
    try:
        print(
            "Sign in with the other account (use a private browser window), "
            "then type /exit. Never /logout."
        )
        run_agy([])
        new = cred_read(AGY_LIVE)
        if new is None:
            raise SwitchError("no new Antigravity login was found; nothing was added")
        email = agy_email(new.blob)

        # Saved before anything can fail or be cancelled, so the new login is never lost.
        spare = agy_spare("unregistered")
        store_credential(spare, new)

        if previous is None or same_email(agy_email_or_none(previous), email):
            restore = None  # keep the fresh tokens live

        accounts = load_agy_accounts(paths)
        existing = find_agy_account(accounts, email)
        if existing:
            save_agy_login(existing["name"], new)
            cred_delete(spare)
            print(f"Updated the saved login for {existing['name']}.")
            return
        print(f"Signed in as {email}.")
        name = ask_name(accounts)
        if name is None:
            print(f"Not registered. The login was kept as {spare}")
            return
        register_agy_account(paths, name, new)
        cred_delete(spare)
        print(f"Added {name}.")
    finally:
        if restore is not None:
            store_credential(AGY_LIVE, restore)
        cred_delete(AGY_PENDING)


# --- tune and doctor ---
#
# Opt-in changes to the agents' own settings. Each one is shown before it is written, and
# every file is read back: the instruction block through its markers, config.toml by parsing it.

TUNE_RULES = {
    "brief": [
        "Be direct. No preamble, no restating the request, no closing summary unless asked.",
        "Keep answers short: a few sentences or a short list. Show only changed code.",
        "Do not stall: if something is unclear, state one assumption in a line and continue.",
        "Keep HANDOFF.md in the project root current at each milestone: goal, current state, "
        "decisions, next step. Under 40 lines. Do not commit it. When resuming, or starting in "
        "a project that has HANDOFF.md, read it first.",
    ],
    "terse": [
        "Terse style: drop articles, filler and pleasantries; fragments are fine. Keep code, "
        "commands, paths and error text exact.",
    ],
}
TUNE_START = re.compile(r"<!-- asw tune start: ([a-z, ]*) -->")
TUNE_END = "<!-- asw tune end -->"
RESUME_PROMPT = "Continue where you stopped. Read HANDOFF.md first if it exists."
TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def tune_block(keys: list[str], newline: str = "\n") -> str:
    ordered = [key for key in TUNE_RULES if key in keys]
    lines = [f"<!-- asw tune start: {', '.join(ordered)} -->"]
    lines += [f"- {rule}" for key in ordered for rule in TUNE_RULES[key]]
    return newline.join(lines + [TUNE_END]) + newline


def tune_markers(lines: list[str]) -> tuple[int, int] | None:
    """Where asw's block is, None if there is none. Anything odd refuses."""
    starts = [i for i, line in enumerate(lines) if line.strip().startswith("<!-- asw tune start")]
    ends = [i for i, line in enumerate(lines) if line.strip() == TUNE_END]
    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1 or starts[0] > ends[0]:
        raise SwitchError(
            "the asw tune markers in the instruction file are duplicated or unbalanced; "
            "nothing was changed. Fix or delete them by hand."
        )
    return starts[0], ends[0]


def tune_keys_in(text: str) -> list[str]:
    """The items the block in this text carries."""
    lines = text.splitlines(keepends=True)
    found = tune_markers(lines)
    header = TUNE_START.fullmatch(lines[found[0]].strip()) if found else None
    names = header[1].split(",") if header else []
    return [key for key in TUNE_RULES if key in (name.strip() for name in names)]


def edit_tune_block(text: str, keys: list[str]) -> str:
    """The text with asw's block set to `keys`; no keys removes it. "" means nothing is left."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    found = tune_markers(lines)
    block = tune_block(keys, newline).splitlines(keepends=True) if keys else []
    if found:
        start, end = found
        if keys:
            ending = lines[end][len(lines[end].rstrip("\r\n")) :]
            block[-1] = block[-1].rstrip("\r\n") + ending
            lines[start : end + 1] = block
        else:
            del lines[start : end + 1]
            if start > 0 and not lines[start - 1].strip():
                del lines[start - 1]  # the blank line asw put in front of the block
    elif keys:
        if not text.strip():
            return "".join(block)
        if not lines[-1].endswith("\n"):
            lines[-1] += newline
        lines += [newline] + block
    else:
        return text
    result = "".join(lines)
    return result if result.strip() else ""


def read_text_file(path: Path) -> tuple[bytes | None, str]:
    raw = read_optional(path)
    try:
        return raw, (raw or b"").decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SwitchError(f"{path} is not UTF-8; not editing it") from None


def codex_tune_keys(paths: Paths) -> list[str]:
    return tune_keys_in(read_text_file(paths.codex_instructions)[1])


def apply_codex_tune(paths: Paths, keys: list[str]) -> None:
    """Set the block in the file Codex reads and strip it from the other. Under the Codex lock."""
    active, inactive = paths.codex_instruction_files
    plans = []
    # Read and check both files first, so a refusal leaves both untouched.
    for path, wanted in ((active, keys), (inactive, [])):
        raw, text = read_text_file(path)
        new = edit_tune_block(text, wanted)
        if new != text:
            plans.append((path, raw, new))
    for path, raw, new in plans:
        backup_once(paths.data / f"{path.name}.bak", raw)
        if not new:
            path.unlink(missing_ok=True)
            continue
        bom = codecs.BOM_UTF8 if raw and raw.startswith(codecs.BOM_UTF8) else b""
        atomic_write(path, bom + new.encode("utf-8"), private=False)


def agy_tune_keys(paths: Paths) -> list[str]:
    return tune_keys_in(read_text_file(paths.agy_tune_dir / "rules" / "AGENTS.md")[1])


def apply_agy_tune(paths: Paths, keys: list[str]) -> None:
    """Write or remove asw's own agy plugin folder. Call under the agy lock."""
    folder = paths.agy_tune_dir
    if keys:
        manifest = json.dumps({"name": "asw-tune"}).encode("utf-8")
        atomic_write(folder / "plugin.json", manifest, private=False)
        rules = tune_block(keys).encode("utf-8")
        atomic_write(folder / "rules" / "AGENTS.md", rules, private=False)
        return
    if not folder.exists():
        return
    for leftover in folder.rglob(".tmp-*.tmp"):  # from a write that was killed
        if TEMP_NAME.fullmatch(leftover.name) and leftover.is_file():
            leftover.unlink()
    ours = {folder / "plugin.json", folder / "rules" / "AGENTS.md"}
    if {path for path in folder.rglob("*") if not path.is_dir()} - ours:
        raise SwitchError(f"{folder} holds files asw did not write; not removing it")
    shutil.rmtree(folder)


def codex_resume_args(paths: Paths, thread: str) -> list[str]:
    """Continue the thread; with the brief rules on, tell Codex to read HANDOFF.md first."""
    try:
        brief = "brief" in codex_tune_keys(paths)
    except (SwitchError, OSError):
        brief = False
    return ["resume", thread] + ([RESUME_PROMPT] if brief else [])


def parse_agy_models(text: str) -> list[tuple[str, str]]:
    """`agy models` prints a notice, then one `slug<TAB>name` line per model."""
    models = []
    for line in text.splitlines():
        slug, _, name = line.partition("\t")
        if name.strip() and MODEL_SLUG.fullmatch(slug.strip()):
            models.append((slug.strip(), name.strip()))
    return models


def agy_models() -> list[tuple[str, str]] | None:
    """The models agy offers right now, or None if it cannot be asked."""
    text = agy_output(["models"])
    return (parse_agy_models(text) if text is not None else None) or None


def session_tokens(path: Path) -> tuple[dict[str, int], int] | None:
    """A session's final token totals and how many requests it made; None without usage info."""
    totals, requests = None, 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"token_count"' not in line:
                continue
            try:
                event = json.loads(line)
                usage = event["payload"]["info"]["total_token_usage"]
                if event["type"] != "event_msg" or event["payload"]["type"] != "token_count":
                    continue
                totals = {field: int(usage[field]) for field in TOKEN_FIELDS}
            except (ValueError, KeyError, TypeError):
                continue
            requests += 1
    return (totals, requests) if totals else None


def codex_token_report(paths: Paths, tuned_at: float | None) -> list[dict]:
    """Average tokens per request over the newest 20 sessions, split at the last tune change."""
    files = paths.codex_home.glob("sessions/*/*/*/rollout-*.jsonl")
    try:
        newest = sorted(((f.stat().st_mtime, f) for f in files), reverse=True)[:20]
    except OSError:
        return []
    groups = {"since last change": [], "before last change": []} if tuned_at else {"all": []}
    for modified, path in newest:
        try:
            found = session_tokens(path)
        except OSError:
            continue
        if found:
            if not tuned_at:
                key = "all"
            else:
                key = "since last change" if modified >= tuned_at else "before last change"
            groups[key].append(found)
    report = []
    for label, sessions in groups.items():
        requests = sum(count for _, count in sessions)
        if requests:
            average = {f: sum(t[f] for t, _ in sessions) // requests for f in TOKEN_FIELDS}
            counts = {"label": label, "sessions": len(sessions), "requests": requests}
            report.append(counts | average)
    return report


def token_report_lines(report: list[dict]) -> list[str]:
    lines = ["Tokens per request, newest 20 Codex sessions (different tasks, not a benchmark)"]
    for group in report:
        lines.append(
            f"  {group['label']} ({group['sessions']} sessions, {group['requests']} requests): "
            f"input {group['input_tokens']:,} (cached {group['cached_input_tokens']:,}), "
            f"output {group['output_tokens']:,}, reasoning {group['reasoning_output_tokens']:,}"
        )
    return lines if report else lines + ["  no Codex session with usage numbers yet"]


def installed(command: Callable[[], list[str]]) -> bool:
    try:
        command()
    except SwitchError:
        return False
    return True


def mark_tuned(paths: Paths) -> None:
    save_setting(paths, "tuned_at", datetime.now().isoformat(timespec="seconds"))


def confirm() -> bool:
    return input("Apply? [y/N] ").strip().lower() == "y"


def tune_keys(paths: Paths) -> list[str] | None:
    """Which text items are on, from the first installed agent; None if neither is installed."""
    if installed(codex_command):
        return codex_tune_keys(paths)
    return agy_tune_keys(paths) if installed(agy_command) else None


def toggle_text_item(paths: Paths, item: str) -> None:
    current = tune_keys(paths)
    if current is None:
        print("Neither Codex nor Antigravity was found; nothing to change.")
        return
    keys = [key for key in TUNE_RULES if (key in current) != (key == item)]
    targets = []
    for agent, files in (
        (CODEX, str(paths.codex_instructions)),
        (AGY, str(paths.agy_tune_dir / "rules" / "AGENTS.md")),
    ):
        if installed(codex_command if agent is CODEX else agy_command):
            targets.append(agent)
            print(f"{agent.title}: {files}")
            other = paths.codex_instruction_files[1]
            if agent is CODEX and tune_keys_in(read_text_file(other)[1]):
                print(f"{agent.title}: {other} (an asw block there is removed too)")
        else:
            print(f"{agent.title}: not found, skipped.")
    print("\nThis block will be written:" if keys else "\nThis block will be removed:")
    print(tune_block(keys or current))
    if not confirm():
        return
    if CODEX in targets:
        with single_instance(paths, "codex"):
            ensure_codex_not_running(paths)  # Codex may rewrite its files while it runs
            apply_codex_tune(paths, keys)
    if AGY in targets:
        with single_instance(paths, "agy"):
            apply_agy_tune(paths, keys)
    mark_tuned(paths)
    print("Done.")


def toggle_status_line(paths: Paths) -> None:
    print("Antigravity has no status line setting; this is Codex only.")
    if not installed(codex_command):
        print("Codex not found; skipped.")
        return
    _, text, doc = read_config(paths)
    state = status_line_state(text, doc)
    if state == "user":
        print("tui.status_line is set by you in config.toml; asw does not change it.")
        return
    print(f"\n{paths.config}:")
    if state == "on":
        print(f"This line will be removed:\n{STATUS_LINE}")
    else:
        print(f"This line will be added under [tui]:\n{STATUS_LINE}")
    if confirm():
        with single_instance(paths, "codex"):
            ensure_codex_not_running(paths)
            set_status_line(paths, state == "off")
        mark_tuned(paths)
        print("Done.")


def models_if_safe(paths: Paths) -> tuple[list[tuple[str, str]] | None, str]:
    """`agy models`, only while holding the agy lock and only when agy is signed in.

    Without a login agy would start a sign-in, which asw must never trigger. The second
    value says why there are no models.
    """
    try:
        with single_instance(paths, "agy"):
            try:
                signed_in = agy_email_or_none(cred_read(AGY_LIVE)) is not None
            except SwitchError:
                signed_in = False
            if not signed_in:
                return None, "not signed in"
            models = agy_models()
    except SwitchError:
        return None, "skipped, asw agy is running"
    return (models, "") if models else (None, "could not read `agy models`")


def choose_agy_model(paths: Paths) -> None:
    if not installed(agy_command):
        print("Antigravity not found; skipped.")
        return
    print("Asking `agy models`...")
    models, note = models_if_safe(paths)
    if models is None:
        print(f"{note[:1].upper()}{note[1:]}; nothing changed.")
        return
    options = [f"{slug}  {name}" for slug, name in models]
    choice = choose("ANTIGRAVITY MODEL", options + ["Not set (agy's own default)", "Back"])
    if choice is None or choice == len(options) + 1:
        return
    slug = models[choice][0] if choice < len(models) else None
    print(f"{paths.settings}: agy_model will be {slug or 'removed'}.")
    if slug:
        print(f"`asw agy` will add --model {slug} unless you pass --model yourself.")
    if confirm():
        save_setting(paths, "agy_model", slug)
        mark_tuned(paths)
        print("Done.")


def tune_menu(paths: Paths) -> None:
    while True:
        keys = tune_keys(paths) or []
        status = "Codex not found"
        if installed(codex_command):
            _, text, doc = read_config(paths)
            status = {"on": "on", "off": "off", "user": "set by you"}[status_line_state(text, doc)]
        choice = choose(
            "TUNE (opt-in; every change is shown first)",
            [
                f"Brief answers + HANDOFF.md: {'on' if 'brief' in keys else 'off'}",
                f"Terse style (caveman-like): {'on' if 'terse' in keys else 'off'}",
                f"Codex status line: {status}",
                f"Antigravity model: {agy_model(paths) or 'not set'}",
                "Token report",
                "Back",
            ],
        )
        if choice is None:
            continue
        try:
            if choice in (0, 1):
                toggle_text_item(paths, ("brief", "terse")[choice])
            elif choice == 2:
                toggle_status_line(paths)
            elif choice == 3:
                choose_agy_model(paths)
            elif choice == 4:
                tuned_at = iso_to_epoch(load_settings(paths).get("tuned_at"))
                print("\n" + "\n".join(token_report_lines(codex_token_report(paths, tuned_at))))
            else:
                return
        except SwitchError as error:
            print(f"Error: {error}")


def tool_version(command: list[str]) -> str | None:
    text = command_output(command + ["--version"], timeout=30)
    return one_line(text.strip().splitlines()[0], 40) if text and text.strip() else None


def acl_is_private(path: Path) -> bool:
    with tempfile.TemporaryDirectory() as folder:
        dump = Path(folder, "acl.txt")
        result = subprocess.run(
            [str(SYSTEM32 / "icacls.exe"), str(path), "/save", str(dump)], capture_output=True
        )
        if result.returncode != 0:
            raise SwitchError("icacls could not read the permissions")
        sddl = dump.read_text(encoding="utf-16-le")
    trustees = re.findall(r"\([^;]*;[^;]*;[^;]*;[^;]*;[^;]*;([^)]+)\)", sddl)
    return set(trustees) == {current_sid()}


def check_python(paths: Paths) -> tuple[str, str]:
    version = ".".join(map(str, sys.version_info[:3]))
    if sys.version_info < (3, 11):
        return "warn", f"Python {version}: asw needs 3.11+. Fix: install it from python.org"
    return "ok", f"Python {version}"


def check_codex(paths: Paths) -> tuple[str, str]:
    try:
        command = codex_command()
    except SwitchError as error:
        return "warn", f"Codex: {error}"
    version = tool_version(command) or "version unknown"
    try:
        store = read_config(paths)[2].get(STORE_KEY)
    except SwitchError as error:
        return "warn", f"Codex {version}: {error}"
    if store is None:
        return "ok", f"Codex {version}; {STORE_KEY} not set yet (asw adds it at the first switch)"
    if store != "file":
        return "warn", (
            f'Codex {version}: {STORE_KEY} is not "file", so switching cannot work. '
            "Fix: set it to \"file\" in config.toml yourself (asw will not)"
        )
    return "ok", f"Codex {version}; {STORE_KEY} is file"


def check_agy(paths: Paths) -> tuple[str, str]:
    try:
        command = agy_command()
    except SwitchError as error:
        return "warn", f"agy: {error}"
    version = tool_version(command) or "version unknown"
    saved = load_settings(paths).get("agy_model")
    if saved is None:
        return "ok", f"agy {version}; model not set (agy's own default)"
    if agy_model(paths) is None:
        return "warn", f"agy {version}: the saved model name is not valid. Fix: run `asw tune`"
    models, note = models_if_safe(paths)
    if models is None:
        return "warn", (
            f"agy {version}: model {saved} is unchecked ({note}). "
            "Fix: run `asw doctor` again once that is sorted, or rerun `asw tune`"
        )
    if saved not in [slug for slug, _ in models]:
        return "warn", f"agy {version}: model {saved} is no longer offered. Fix: rerun `asw tune`"
    return "ok", f"agy {version}; model {saved} is offered"


def check_data(paths: Paths) -> tuple[str, str]:
    if not paths.data.is_dir():
        return "warn", f"{paths.data} is missing. Fix: run `asw list`, it creates it"
    try:
        private = acl_is_private(paths.data)
    except (SwitchError, OSError) as error:
        return "warn", f"{paths.data}: permissions not checked ({error})"
    if not private:
        return "warn", f"{paths.data} is not private. Fix: run `asw list`, it restricts it"
    return "ok", f"{paths.data} exists and is private"


def check_spares(paths: Paths) -> tuple[str, str]:
    spares = sorted(path.name for path in paths.auth_dir.glob("_*.json"))
    if paths.pending.exists():
        spares.append(paths.pending.name)
    left = []
    if cred_read(AGY_PENDING) is not None:
        left.append("the agy login saved as _pending (run `asw agy` to recover it)")
    if spares:
        left.append(
            f"saved Codex login copies {', '.join(spares)} (each may be the only copy of a "
            f"login: check, then delete from {paths.auth_dir})"
        )
    if left:
        return "warn", "leftover logins: " + "; ".join(left)
    return "ok", "no leftover login copies"


def check_running(paths: Paths) -> tuple[str, str]:
    if not paths.data.is_dir():
        return "ok", "no other asw is running (nothing created yet)"
    busy = []
    for agent in ("codex", "agy"):
        try:
            with single_instance(paths, agent):  # taken and freed at once
                pass
        except SwitchError:
            busy.append(agent)
    if busy:
        names = ", ".join(busy)
        return "warn", f"another asw is running for {names}. Fix: close it before switching"
    return "ok", "no other asw is running"


def check_tune(paths: Paths) -> tuple[str, str]:
    try:
        keys = tune_keys(paths)
        status = None
        if installed(codex_command):
            _, text, doc = read_config(paths)
            status = status_line_state(text, doc)
    except (SwitchError, OSError) as error:
        return "warn", f"tune: {error}"
    parts = [", ".join(keys) if keys else "no instruction block"]
    parts.append(f"status line {status}" if status else "status line n/a")
    parts.append(f"agy model {agy_model(paths) or 'not set'}")
    return "ok", "tune: " + "; ".join(parts)


DOCTOR_CHECKS = (
    check_python,
    check_codex,
    check_agy,
    check_data,
    check_spares,
    check_running,
    check_tune,
)


def doctor(paths: Paths, checks: tuple = DOCTOR_CHECKS) -> int:
    """One ok/warn line per check. Prints names and versions, never login contents."""
    for check in checks:
        try:
            status, text = check(paths)
        except (SwitchError, OSError) as error:  # one broken check must not end the report
            status, text = "warn", f"{check.__name__.removeprefix('check_')}: {error}"
        print(f"{status:<4} {text}")
    return 0


# --- menus ---


def choose(title: str, options: list[str]) -> int | None:
    """Print a numbered menu and return the chosen index, or None if invalid."""
    print(f"\n{title}")
    for number, option in enumerate(options, 1):
        print(f"{number}. {option}")
    answer = input("> ").strip()
    if answer.isdecimal() and 1 <= int(answer) <= len(options):
        return int(answer) - 1
    print("Invalid choice.")
    return None


def account_menu(
    title: str,
    load: Callable[[], list[dict[str, str]]],
    launch: Callable[[str], int],
    add: Callable[[], None],
    label: Callable[[str], str] = str,
) -> int | None:
    """Return the agent's exit code, or None when the user picks Back."""
    while True:
        names = [account["name"] for account in load()]
        choice = choose(title, [label(name) for name in names] + ["Add account", "Back"])
        if choice is None:
            continue
        if choice < len(names):
            return launch(names[choice])
        if choice == len(names):
            add()
        else:
            return None


def run_session(paths: Paths, agent: Agent, name: str, args: list[str]) -> int:
    """Run the agent. At its limit, say how to continue, or do so if auto is on."""
    # Flags, a prompt or exec would be lost or repeated by a resume, so only a plain start moves on.
    auto = auto_enabled(paths) and args in agent.plain_forms
    tried: set[str | None] = set()
    while True:
        session = agent.launch(paths, name, args)
        tried |= {name, session.owner}
        reading = session.reading
        if not (reading and reading["reached"]):
            return session.code
        who = session.owner or name
        hit = f"{who} hit {limit_text(reading, time.time())}"
        if not auto:
            print(f"{hit}. Continue elsewhere: asw {agent.key} {' '.join(session.resume[:2])}")
            return session.code
        other, _ = pick_by_headroom(paths, agent, skip=tried)
        if other is None:
            print(f"{hit}. No other account has headroom.")
            return session.code
        print(f"{who} hit its limit. Switching to {other} and resuming.")
        name, args = other, session.resume


def agent_menu(
    paths: Paths, agent: Agent, args: list[str], add: Callable[[], None]
) -> int | None:
    """Run the agent on the account auto picks or the user does; None means Back."""

    def launch(name: str) -> int:
        return run_session(paths, agent, name, args)

    def label(name: str) -> str:
        return f"{name}  {quota_text(load_usage(paths, agent.key).get(name), time.time())}"

    if auto_enabled(paths):
        name, note = pick_by_headroom(paths, agent)
        if name:
            print(f"Auto account: {name} ({note})")
            return launch(name)
        if note:
            print(note)
    return account_menu(agent.title.upper(), lambda: agent.load(paths), launch, add, label)


def codex_menu(paths: Paths, args: list[str]) -> int | None:
    with single_instance(paths, "codex"):
        remove_stale_temp_files(paths)
        recover_pending(paths)
        offer_to_register_live(paths)
        return agent_menu(paths, CODEX, args, lambda: add_account(paths))


def agy_menu(paths: Paths, args: list[str]) -> int | None:
    with single_instance(paths, "agy"):
        recover_agy_pending()
        offer_to_register_agy(paths)
        return agent_menu(paths, AGY, args, lambda: add_agy_account(paths))


def remove_codex_account(paths: Paths, account: dict[str, str]) -> bool:
    with single_instance(paths, "codex"):
        accounts = load_accounts(paths)  # again: it may have changed since it was listed
        if account not in accounts:
            return False
        paths.snapshot(account["name"]).unlink(missing_ok=True)
        save_accounts(paths, [a for a in accounts if a != account])
        forget_usage(paths, "codex", account["name"])
    return True


def remove_agy_account(paths: Paths, account: dict[str, str]) -> bool:
    with single_instance(paths, "agy"):
        accounts = load_agy_accounts(paths)
        if account not in accounts:
            return False
        cred_delete(AGY_PREFIX + account["name"])
        save_registry(paths.agy_registry, [a for a in accounts if a != account])
        forget_usage(paths, "agy", account["name"])
    return True


def manage_accounts(paths: Paths) -> None:
    while True:
        codex, agy = load_accounts(paths), load_agy_accounts(paths)
        live = identity_or_none(read_optional(paths.live_auth))
        active = find_account(codex, live) if live else None
        agy_live = agy_email_or_none(cred_read(AGY_LIVE)) if agy else None
        agy_active = find_agy_account(agy, agy_live) if agy_live else None
        entries = [("Codex", account, account == active) for account in codex]
        entries += [("Antigravity", account, account == agy_active) for account in agy]
        labels = [
            f"{agent}: {account['name']}  {account['email']}{'  (active)' if is_active else ''}"
            for agent, account, is_active in entries
        ]
        choice = choose("ACCOUNTS (pick one to remove)", labels + ["Back"])
        if choice is None:
            continue
        if choice == len(entries):
            return
        agent, account, _ = entries[choice]
        name = account["name"]
        answer = input(
            f"Remove the saved {agent} login for {name}? {agent} itself is not touched. [y/N] "
        )
        if answer.strip().lower() != "y":
            continue
        remove = remove_codex_account if agent == "Codex" else remove_agy_account
        if remove(paths, account):
            print(f"Removed {name}.")
        else:
            print("Nothing removed: the account list changed.")


def list_accounts(paths: Paths) -> None:
    now = time.time()
    for agent in (CODEX, AGY):
        accounts = agent.load(paths)
        usage = load_usage(paths, agent.key)
        live = agent.live_name(paths, accounts)
        print(f"\n{agent.title.upper()}")
        if not accounts:
            print("  no accounts yet")
        width = max((len(account["name"]) for account in accounts), default=0)
        for account in accounts:
            name = account["name"]
            entry = usage.get(name)
            reading = entry["reading"] if entry else None
            used = entry["last_used"].replace("T", " ")[:16] if entry else ""
            columns = [
                f"{'*' if name == live else ' '} {name:<{width}}",
                reading["plan"] if reading else None,
                quota_text(entry, now),
                f"last used {used}" if used else None,
            ]
            print("  ".join(column for column in columns if column))
    print("\nReadings are from the end of each account's last session.")
    print(f"Auto account: {'on' if auto_enabled(paths) else 'off'} (asw auto on|off)")


def main_menu(paths: Paths) -> int:
    while True:
        auto = auto_enabled(paths)
        toggle = f"Auto account: {'on' if auto else 'off'}"
        options = ["Codex", "Antigravity", "Manage accounts", toggle, "Tune", "Exit"]
        choice = choose("CODING AGENT SWITCHER", options)
        if choice in (0, 1):
            code = (codex_menu if choice == 0 else agy_menu)(paths, [])
            if code is not None:
                return code
        elif choice == 2:
            manage_accounts(paths)
        elif choice == 3:
            save_setting(paths, "auto", not auto)
        elif choice == 4:
            tune_menu(paths)
        elif choice == 5:
            return 0


def refusal_reason(agent: str | None, args: list[str]) -> str | None:
    """Why these arguments must not be forwarded to the agent, or None if they may."""
    lowered = [arg.lower() for arg in args]
    if agent == "agy":
        lowered = [arg.removeprefix("/") for arg in lowered]  # /logout is a slash command
    if "login" in lowered or "logout" in lowered:
        return "login and logout can revoke saved tokens; use 'Add account' in the menu"
    if agent == "codex" and any("cli_auth_credentials_store" in arg for arg in lowered):
        return "cli_auth_credentials_store cannot be overridden; switching needs file storage"
    return None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    command, args = (argv[0], argv[1:]) if argv else (None, [])
    if command in ("-h", "--help"):
        print(HELP)
        return 0
    if command == "--version":
        print(f"asw {__version__}")
        return 0
    known = (
        command in (None, "codex", "agy")
        or (command in ("list", "tune", "doctor") and not args)
        or (command == "auto" and args in (["on"], ["off"]))
    )
    if not known:
        print(USAGE, file=sys.stderr)
        return 2
    reason = refusal_reason(command, args)
    if reason:
        print(f"Error: {reason}", file=sys.stderr)
        return 2
    try:
        paths = default_paths()
        if command != "doctor":  # doctor reports the folder as it is, it does not fix it
            prepare_data_dir(paths)
        if command is None:
            return main_menu(paths)
        if command == "list":
            list_accounts(paths)
            return 0
        if command == "tune":
            tune_menu(paths)
            return 0
        if command == "doctor":
            return doctor(paths)
        if command == "auto":
            save_setting(paths, "auto", args == ["on"])
            print(f"Auto account: {args[0]}")
            return 0
        code = (codex_menu if command == "codex" else agy_menu)(paths, args)
        return 0 if code is None else code
    except (SwitchError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
