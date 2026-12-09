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
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

USAGE = "usage: asw [codex [codex args...] | agy [agy args...]]"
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
ANTIGRAVITY_EXIT_WAIT_SECONDS = 10
KEYRING_PREFIX = b"go-keyring-base64:"


class SwitchError(Exception):
    """An expected failure with a message that is safe to show."""


class Paths(NamedTuple):
    codex_home: Path
    data: Path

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


def default_paths() -> Paths:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise SwitchError("LOCALAPPDATA is not set")
    home = os.environ.get("CODEX_HOME")
    codex_home = Path(home) if home else Path.home() / ".codex"
    return Paths(codex_home.absolute(), Path(local, "CodexSwitcher").absolute())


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
    if new != {**old, STORE_KEY: "file"}:
        raise SwitchError(f"could not edit config.toml safely; it was not changed. {manual}")

    backup = paths.data / "config.toml.bak"
    if not backup.exists():
        atomic_write(backup, raw, private=True)
    bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b""
    atomic_write(paths.config, bom + new_text.encode("utf-8"), private=False)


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


def is_daemon_updater(row: dict, paths: Paths) -> bool:
    """The daemon's auto-updater outlives `daemon stop` and does not use the login."""
    command = (row.get("CommandLine") or "").strip()
    # Drop the program name, which is quoted if it contains spaces.
    program = re.match(r'"[^"]*"|\S+', command)
    arguments = command[program.end() :].split() if program else []
    if arguments[:3] != ["app-server", "daemon", "pid-update-loop"]:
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


def running_antigravity_processes() -> list[dict]:
    return [row for row in query_processes() if is_antigravity_process(row)]


def ensure_antigravity_not_running() -> None:
    """Refuse while Antigravity runs, after giving a just-quit agy time to exit."""
    running = running_antigravity_processes()
    # agy.exe or its shared background server can outlive /exit by a few seconds. A
    # failing query raises and refuses, so a re-check never passes by guessing.
    if running:
        print("Waiting for agy to exit...")
    for _ in range(ANTIGRAVITY_EXIT_WAIT_SECONDS):
        if not running:
            return
        time.sleep(1)
        running = running_antigravity_processes()
    if running:
        raise SwitchError(
            "close Antigravity first. A lingering agy background server can be stopped from "
            f"Task Manager or `agy remote-control`. Running: {describe(running)}"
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


def switch_and_launch(paths: Paths, name: str, args: list[str]) -> int:
    switch_account(paths, name)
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
    return code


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


def switch_and_launch_agy(paths: Paths, name: str, args: list[str]) -> int:
    switch_agy_account(paths, name)
    code = run_agy(args)
    try:
        spare = sync_agy_live(paths)
        if spare and offer_to_register_agy(paths):
            cred_delete(spare)
    except (SwitchError, OSError) as error:
        print(f"Warning: could not save the login after Antigravity exited: {error}")
    return code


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
) -> int | None:
    """Return the agent's exit code, or None when the user picks Back."""
    while True:
        names = [account["name"] for account in load()]
        choice = choose(title, names + ["Add account", "Back"])
        if choice is None:
            continue
        if choice < len(names):
            return launch(names[choice])
        if choice == len(names):
            add()
        else:
            return None


def codex_menu(paths: Paths, args: list[str]) -> int | None:
    with single_instance(paths, "codex"):
        remove_stale_temp_files(paths)
        recover_pending(paths)
        offer_to_register_live(paths)
        return account_menu(
            "CODEX",
            lambda: load_accounts(paths),
            lambda name: switch_and_launch(paths, name, args),
            lambda: add_account(paths),
        )


def agy_menu(paths: Paths, args: list[str]) -> int | None:
    with single_instance(paths, "agy"):
        recover_agy_pending()
        offer_to_register_agy(paths)
        return account_menu(
            "ANTIGRAVITY",
            lambda: load_agy_accounts(paths),
            lambda name: switch_and_launch_agy(paths, name, args),
            lambda: add_agy_account(paths),
        )


def remove_codex_account(paths: Paths, account: dict[str, str]) -> bool:
    with single_instance(paths, "codex"):
        accounts = load_accounts(paths)  # again: it may have changed since it was listed
        if account not in accounts:
            return False
        paths.snapshot(account["name"]).unlink(missing_ok=True)
        save_accounts(paths, [a for a in accounts if a != account])
    return True


def remove_agy_account(paths: Paths, account: dict[str, str]) -> bool:
    with single_instance(paths, "agy"):
        accounts = load_agy_accounts(paths)
        if account not in accounts:
            return False
        cred_delete(AGY_PREFIX + account["name"])
        save_registry(paths.agy_registry, [a for a in accounts if a != account])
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


def main_menu(paths: Paths) -> int:
    while True:
        choice = choose("CODING AGENT SWITCHER", ["Codex", "Antigravity", "Manage accounts", "Exit"])
        if choice in (0, 1):
            code = (codex_menu if choice == 0 else agy_menu)(paths, [])
            if code is not None:
                return code
        elif choice == 2:
            manage_accounts(paths)
        elif choice == 3:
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
    agent, args = (argv[0], argv[1:]) if argv else (None, [])
    if agent not in (None, "codex", "agy"):
        print(USAGE, file=sys.stderr)
        return 2
    reason = refusal_reason(agent, args)
    if reason:
        print(f"Error: {reason}", file=sys.stderr)
        return 2
    try:
        paths = default_paths()
        prepare_data_dir(paths)
        if agent is None:
            return main_menu(paths)
        code = (codex_menu if agent == "codex" else agy_menu)(paths, args)
        return 0 if code is None else code
    except (SwitchError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
