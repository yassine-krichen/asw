"""Everything runs in temp folders with dummy tokens. The real Codex is never started."""

import ast
import base64
import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

import agent_switcher as switcher

CONFIG_FIXTURE = """notify = ["powershell", "-File", "c:\\\\x\\\\notify.ps1"]
model = "dummy-model"

[marketplaces.x]
source = "git"

[mcp_servers.a.env]
TOKEN = "DUMMY-CONFIG-SECRET"

[projects.'c:\\x']
trust_level = "trusted"
"""


def make_auth(user: str, version: str = "1", **overrides) -> bytes:
    account = f"acct-{user}"
    claims = {
        "email": f"{user}@example.test",
        switcher.AUTH_CLAIM: {"chatgpt_account_id": account, "chatgpt_user_id": f"user-{user}"},
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    doc = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "last_refresh": "2026-01-01T00:00:00Z",
        "tokens": {
            "id_token": f"DUMMYHEADER.{payload}.DUMMYSIG",
            "access_token": f"DUMMY-ACCESS-{user}-{version}",
            "refresh_token": f"DUMMY-REFRESH-{user}-{version}",
            "account_id": account,
        },
        **overrides,
    }
    return json.dumps(doc, indent=2).encode()


TEST_TARGET_PREFIX = "AgentSwitcher-test/"


def setUpModule() -> None:
    """No test may reach a real credential other than its own throwaway target."""
    for name in ("cred_read", "cred_write", "cred_delete"):

        def guarded(target, *args, real=getattr(switcher, name)):
            if not target.startswith(TEST_TARGET_PREFIX):
                raise AssertionError("a test tried to use a real credential")
            return real(target, *args)

        patcher = mock.patch.object(switcher, name, guarded)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = {
            "CODEX_HOME": str(self.root / "codex"),
            "LOCALAPPDATA": str(self.root / "local"),
            "APPDATA": str(self.root / "roaming"),
            "USERPROFILE": str(self.root / "home"),
            # Safety net: an unpatched launch runs Python, never the real Codex.
            "CODEX_SWITCHER_EXE": sys.executable,
            "AGY_SWITCHER_EXE": sys.executable,
            "COPILOT_SWITCHER_EXE": sys.executable,
            "OPENCODE_SWITCHER_EXE": sys.executable,
            "COPILOT_HOME": str(self.root / "copilot"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
        }
        self.patch(mock.patch.dict(os.environ, env))
        os.environ.pop("OPENCODE_CONFIG_DIR", None)  # patch.dict puts it back
        # In-memory Credential Manager. Like the real one, targets ignore case.
        self.vault: dict[str, switcher.Credential] = {}
        for name, fake in (
            ("cred_read", lambda target: self.vault.get(target.lower())),
            ("cred_write", lambda target, value: self.vault.update({target.lower(): value})),
            ("cred_delete", lambda target: self.vault.pop(target.lower(), None)),
        ):
            self.patch(mock.patch.object(switcher, name, fake))
        self.processes = self.patch(
            mock.patch.object(switcher, "query_processes", return_value=[])
        )
        self.paths = switcher.default_paths()
        self.assertTrue(self.paths.codex_home.is_relative_to(self.root))
        self.assertTrue(self.paths.data.is_relative_to(self.root))
        # Tune writes agy's plugin folder; it must never reach the real ~/.gemini.
        self.assertTrue(self.paths.gemini_config.is_relative_to(self.root))
        self.assertTrue(self.paths.copilot_home.is_relative_to(self.root))
        self.assertTrue(self.paths.opencode_config.is_relative_to(self.root))
        self.paths.codex_home.mkdir()
        switcher.prepare_data_dir(self.paths)
        self.output = io.StringIO()
        for redirect in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            context = redirect(self.output)
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def register(self, name: str, user: str) -> bytes:
        data = make_auth(user)
        switcher.register_account(self.paths, name, switcher.parse_auth(data), data)
        return data

    def live(self) -> bytes | None:
        return switcher.read_optional(self.paths.live_auth)

    def set_live(self, data: bytes) -> None:
        self.paths.live_auth.write_bytes(data)

    def snapshot(self, name: str) -> bytes:
        return self.paths.snapshot(name).read_bytes()

    def spares(self, kind: str) -> list[bytes]:
        return [path.read_bytes() for path in self.paths.auth_dir.glob(f"_{kind}-*.json")]

    def answers(self, *values: str):
        return self.patch(mock.patch("builtins.input", side_effect=list(values)))

    def fake_login(self, writes: bytes | None = None, raises: BaseException | None = None):
        def run(args):
            self.assertEqual(args, ["login"])
            self.assertFalse(self.paths.live_auth.exists(), "login would revoke the live token")
            if raises:
                raise raises
            if writes is None:
                return 1
            self.set_live(writes)
            return 0

        return self.patch(mock.patch.object(switcher, "run_codex", side_effect=run))


class SwitchTests(Base):
    def test_switching_saves_rotated_tokens_back_to_the_previous_account(self):
        self.register("a", "alice")
        bob = self.register("b", "bob")
        refreshed = make_auth("alice", "2")
        self.set_live(refreshed)

        switcher.switch_account(self.paths, "b")

        self.assertEqual(self.snapshot("a"), refreshed)
        self.assertEqual(self.live(), bob)

    def test_unregistered_login_never_changes_registered_snapshots(self):
        alice = self.register("a", "alice")
        bob = self.register("b", "bob")
        stranger = make_auth("mallory")
        self.set_live(stranger)

        switcher.switch_account(self.paths, "b")

        self.assertEqual(self.snapshot("a"), alice)
        self.assertEqual(self.snapshot("b"), bob)
        self.assertEqual(self.spares("unregistered"), [stranger])

    def test_unusable_live_auth_is_copied_aside(self):
        bob = self.register("b", "bob")
        self.set_live(b"{DUMMY-garbage")

        switcher.switch_account(self.paths, "b")

        self.assertEqual(self.spares("unreadable"), [b"{DUMMY-garbage"])
        self.assertEqual(self.live(), bob)

    def test_bad_target_snapshot_is_refused_and_live_is_unchanged(self):
        alice = self.register("a", "alice")
        self.register("b", "bob")
        self.set_live(alice)
        target = self.paths.snapshot("b")
        for label, content in (
            ("wrong identity", make_auth("mallory")),
            ("corrupt", b"not json"),
            ("api key", make_auth("bob", OPENAI_API_KEY="DUMMY-KEY")),
            ("missing", None),
        ):
            with self.subTest(label):
                if content is None:
                    target.unlink()
                else:
                    target.write_bytes(content)
                with self.assertRaises(switcher.SwitchError):
                    switcher.switch_account(self.paths, "b")
                self.assertEqual(self.live(), alice)

    def test_failed_verification_restores_the_previous_login(self):
        alice = self.register("a", "alice")
        self.register("b", "bob")
        self.set_live(alice)
        real_write = switcher.atomic_write

        def corrupting(path, data, *, private):
            if path == self.paths.live_auth and data != alice:
                data = b"torn"
            real_write(path, data, private=private)

        with mock.patch.object(switcher, "atomic_write", corrupting):
            with self.assertRaises(switcher.SwitchError):
                switcher.switch_account(self.paths, "b")
        self.assertEqual(self.live(), alice)

    def test_running_codex_blocks_the_switch(self):
        alice = self.register("a", "alice")
        self.register("b", "bob")
        self.set_live(alice)
        self.processes.return_value = [{"Name": "codex.exe", "ProcessId": 42}]

        with self.assertRaisesRegex(switcher.SwitchError, r"codex\.exe \(PID 42\)"):
            switcher.switch_account(self.paths, "b")
        self.assertEqual(self.live(), alice)
        self.assertFalse(self.paths.config.exists())


class AuthTests(unittest.TestCase):
    def test_identity_comes_from_the_id_token(self):
        identity = switcher.parse_auth(make_auth("alice", auth_mode="ChatGPT"))
        self.assertEqual(identity, ("acct-alice", "user-alice", "alice@example.test"))

    def test_invalid_auth_files_are_rejected(self):
        tokens = json.loads(make_auth("alice"))["tokens"]
        cases = {
            "api key mode": make_auth("alice", auth_mode="apikey"),
            "api key set": make_auth("alice", OPENAI_API_KEY="DUMMY-KEY"),
            "no refresh date": make_auth("alice", last_refresh=""),
            "mismatched account": make_auth("alice", tokens={**tokens, "account_id": "other"}),
            "undecodable id_token": make_auth("alice", tokens={**tokens, "id_token": "a.!!.c"}),
            "no claims": make_auth("alice", tokens={**tokens, "id_token": "a.e30.c"}),
            "not an object": b"[]",
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaises(switcher.SwitchError) as caught:
                switcher.parse_auth(data)
            self.assertNotIn("DUMMY", str(caught.exception))


class AddAccountTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.register("a", "alice")
        self.set_live(self.alice)

    def test_new_account_is_saved_and_previous_login_restored(self):
        bob = make_auth("bob")
        login = self.fake_login(writes=bob)
        self.answers("b")

        switcher.add_account(self.paths)

        login.assert_called_once()
        self.assertEqual(self.snapshot("b"), bob)
        self.assertEqual(self.live(), self.alice)
        self.assertFalse(self.paths.pending.exists())
        self.assertEqual(self.spares("unregistered"), [])

    def test_cancelled_or_failed_login_restores_the_previous_login(self):
        for label, kwargs, expected in (
            ("no auth written", {}, switcher.SwitchError),
            ("ctrl+c", {"raises": KeyboardInterrupt()}, KeyboardInterrupt),
            ("crash", {"raises": OSError("boom")}, OSError),
            ("invalid auth", {"writes": b"junk"}, switcher.SwitchError),
        ):
            with self.subTest(label):
                with mock.patch.object(switcher, "run_codex") as run:
                    run.side_effect = kwargs.get("raises")
                    if "writes" in kwargs:
                        run.side_effect = lambda args: self.set_live(kwargs["writes"])
                    with self.assertRaises(expected):
                        switcher.add_account(self.paths)
                self.assertEqual(self.live(), self.alice)
                self.assertFalse(self.paths.pending.exists())

    def test_skipping_the_name_keeps_the_new_login(self):
        bob = make_auth("bob")
        self.fake_login(writes=bob)
        self.answers("")

        switcher.add_account(self.paths)

        self.assertEqual(self.spares("unregistered"), [bob])
        self.assertEqual(self.live(), self.alice)

    def test_ctrl_c_while_naming_keeps_the_new_login(self):
        bob = make_auth("bob")
        self.fake_login(writes=bob)
        self.patch(mock.patch("builtins.input", side_effect=KeyboardInterrupt))

        with self.assertRaises(KeyboardInterrupt):
            switcher.add_account(self.paths)

        self.assertEqual(self.spares("unregistered"), [bob])
        self.assertEqual(self.live(), self.alice)

    def test_logging_in_again_updates_the_account_without_duplicating_it(self):
        bob = self.register("b", "bob")
        for user, name in (("bob", "b"), ("alice", "a")):
            with self.subTest(user):
                fresh = make_auth(user, "2")
                self.fake_login(writes=fresh)

                switcher.add_account(self.paths)

                self.assertEqual(self.snapshot(name), fresh)
                self.assertEqual(len(switcher.load_accounts(self.paths)), 2)
        # The active account keeps its fresh tokens live instead of the old ones.
        self.assertEqual(self.live(), make_auth("alice", "2"))
        self.assertNotEqual(self.snapshot("b"), bob)

    def test_first_login_stays_live_when_there_was_none_before(self):
        self.paths.live_auth.unlink()
        bob = make_auth("bob")
        self.fake_login(writes=bob)
        self.answers("b")

        switcher.add_account(self.paths)

        self.assertEqual(self.live(), bob)


class RecoveryTests(Base):
    def test_pending_login_is_moved_back_when_live_is_missing(self):
        self.paths.pending.write_bytes(make_auth("alice"))

        switcher.recover_pending(self.paths)

        self.assertEqual(self.live(), make_auth("alice"))
        self.assertFalse(self.paths.pending.exists())

    def test_pending_login_is_preserved_when_live_exists(self):
        self.paths.pending.write_bytes(make_auth("alice"))
        self.set_live(make_auth("bob"))

        switcher.recover_pending(self.paths)

        self.assertEqual(self.live(), make_auth("bob"))
        self.assertFalse(self.paths.pending.exists())
        self.assertEqual(self.spares("pending-previous"), [make_auth("alice")])

    def test_pending_login_is_left_alone_while_codex_runs(self):
        self.paths.pending.write_bytes(make_auth("alice"))
        self.processes.return_value = [{"Name": "codex.exe", "ProcessId": 1}]

        with self.assertRaises(switcher.SwitchError):
            switcher.recover_pending(self.paths)
        self.assertIsNone(self.live())
        self.assertTrue(self.paths.pending.exists())


class ConfigTests(Base):
    def test_key_is_inserted_before_the_first_table(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=repr(newline)):
                original = CONFIG_FIXTURE.replace("\n", newline).encode()
                self.paths.config.write_bytes(original)

                switcher.ensure_file_credential_store(self.paths)

                new = self.paths.config.read_bytes()
                inserted = f'cli_auth_credentials_store = "file"{newline}[marketplaces.x]'
                self.assertIn(inserted.encode(), new)
                self.assertEqual(new.count(b"\r\n"), new.count(b"\n") if newline == "\r\n" else 0)
                self.assertEqual(
                    tomllib.loads(new.decode()),
                    {**tomllib.loads(original.decode()), "cli_auth_credentials_store": "file"},
                )

    def test_original_is_backed_up_only_once(self):
        self.paths.config.write_bytes(b'model = "first"\n')
        switcher.ensure_file_credential_store(self.paths)
        self.paths.config.write_bytes(b'model = "second"')
        switcher.ensure_file_credential_store(self.paths)

        self.assertEqual((self.paths.data / "config.toml.bak").read_bytes(), b'model = "first"\n')
        self.assertEqual(
            self.paths.config.read_bytes(),
            b'model = "second"\ncli_auth_credentials_store = "file"\n',
        )

    def test_file_value_is_left_alone(self):
        original = b'cli_auth_credentials_store = "file" # mine\n[a]\n'
        self.paths.config.write_bytes(original)
        switcher.ensure_file_credential_store(self.paths)
        self.assertEqual(self.paths.config.read_bytes(), original)

    def test_missing_config_is_created(self):
        switcher.ensure_file_credential_store(self.paths)
        self.assertEqual(
            self.paths.config.read_text(), 'cli_auth_credentials_store = "file"\n'
        )

    def test_unsafe_cases_abort_without_editing(self):
        for label, original in (
            ("keyring", b'cli_auth_credentials_store = "keyring"\n'),
            ("auto", b'cli_auth_credentials_store = "auto"\n'),
            ("unparseable", b'model = "DUMMY-CONFIG-SECRET\n'),
            ("nested array", b"m = [\n  [1, 2],\n]\n[t]\n"),
            ("multi-line string", b's = """\n[not a table]\n"""\n'),
        ):
            with self.subTest(label):
                self.paths.config.write_bytes(original)
                with self.assertRaises(switcher.SwitchError) as caught:
                    switcher.ensure_file_credential_store(self.paths)
                self.assertEqual(self.paths.config.read_bytes(), original)
                self.assertNotIn("DUMMY", str(caught.exception))


UNUSED_PATHS = switcher.Paths(
    Path("no-such-codex-home"),
    Path("no-such-data"),
    Path("no-such-gemini-config"),
    Path("no-such-copilot-home"),
    Path("no-such-opencode-config"),
)


class ProcessTests(unittest.TestCase):
    def test_codex_processes_are_recognised(self):
        app = "C:\\Program Files\\WindowsApps\\OpenAI.Codex_1.0_x64\\app\\"
        blocking = [
            {"Name": "codex.exe"},
            {"Name": "Codex.exe"},
            {"Name": "codex-command-runner.exe"},
            {"Name": "codex-code-mode-host.exe"},
            {"Name": "helper.exe", "ExecutablePath": app + "helper.exe"},
            {"Name": "node.exe", "CommandLine": r"node C:\n\@openai\codex\bin\codex.js"},
            {"Name": "node.exe", "CommandLine": "node /n/@openai/codex/bin/codex.js"},
        ]
        harmless = [
            {"Name": "codex-windows-sandbox-service.exe", "ExecutablePath": app + "s.exe"},
            {"Name": "node.exe", "CommandLine": "node server.js"},
            {"Name": "node.exe", "CommandLine": None, "ExecutablePath": None},
            {"Name": "notepad.exe", "CommandLine": r"notepad @openai\codex"},
        ]
        for row in blocking:
            with self.subTest(row=row):
                self.assertTrue(switcher.is_codex_process(row))
        for row in harmless:
            with self.subTest(row=row):
                self.assertFalse(switcher.is_codex_process(row))

    def test_a_failing_query_blocks(self):
        for label, kwargs in (
            ("exit code", {"return_value": subprocess.CompletedProcess([], 1, b"", b"")}),
            ("bad json", {"return_value": subprocess.CompletedProcess([], 0, b"oops", b"")}),
            ("empty list", {"return_value": subprocess.CompletedProcess([], 0, b"[]", b"")}),
            ("timeout", {"side_effect": subprocess.TimeoutExpired("powershell", 60)}),
            ("not found", {"side_effect": FileNotFoundError()}),
        ):
            with self.subTest(label), mock.patch.object(subprocess, "run", **kwargs):
                with self.assertRaises(switcher.SwitchError):
                    switcher.ensure_codex_not_running(UNUSED_PATHS)

    def test_command_lines_are_never_reported(self):
        rows = [{"Name": "codex.exe", "ProcessId": 7, "CommandLine": "codex DUMMY-ARG"}]
        with mock.patch.object(switcher, "query_processes", return_value=rows):
            with self.assertRaises(switcher.SwitchError) as caught:
                switcher.ensure_codex_not_running(UNUSED_PATHS)
        self.assertNotIn("DUMMY", str(caught.exception))
        self.assertIn("codex remote-control stop", str(caught.exception))


class LaunchTests(Base):
    def test_args_cwd_and_exit_code_are_forwarded(self):
        self.register("a", "alice")
        record = self.root / "record.json"
        fake = self.root / "fake_codex.py"
        fake.write_text(
            "import json, os, sys\n"
            f"open({str(record)!r}, 'w').write(json.dumps([sys.argv[1:], os.getcwd()]))\n"
            "sys.exit(7)\n"
        )
        work = self.root / "work dir"
        work.mkdir()
        args = ["resume", "a b", 'say "hi"', "&|^%PATH%", "--x=1"]
        previous = os.getcwd()
        os.chdir(work)
        try:
            code = switcher.switch_and_launch(self.paths, "a", [str(fake), *args]).code
        finally:
            os.chdir(previous)

        self.assertEqual(code, 7)
        recorded_args, recorded_cwd = json.loads(record.read_text())
        self.assertEqual(recorded_args, args)
        self.assertEqual(Path(recorded_cwd).resolve(), work.resolve())

    def test_tokens_rotated_while_codex_ran_are_saved_and_resume_hint_shown(self):
        self.register("a", "alice")
        rotated = make_auth("alice", "2")

        def run(args):
            self.set_live(rotated)
            return 1

        with mock.patch.object(switcher, "run_codex", side_effect=run):
            code = switcher.switch_and_launch(self.paths, "a", ["resume"]).code

        self.assertEqual(code, 1)
        self.assertEqual(self.snapshot("a"), rotated)
        self.assertEqual(self.output.getvalue().count("Hint:"), 1)

    def test_npm_install_is_launched_through_node(self):
        del os.environ["CODEX_SWITCHER_EXE"]
        script = self.root / "roaming/npm/node_modules/@openai/codex/bin/codex.js"
        script.parent.mkdir(parents=True)
        script.touch()
        with mock.patch.object(switcher, "find_on_path", return_value=r"C:\n\node.exe"):
            self.assertEqual(switcher.codex_command(), [r"C:\n\node.exe", str(script)])

    def test_daemon_stop_command_runs_quietly(self):
        with mock.patch.object(subprocess, "run") as run:
            switcher.stop_app_server_daemon()
        self.assertEqual(run.call_args.args[0], [sys.executable, "app-server", "daemon", "stop"])
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_batch_files_are_never_launched(self):
        os.environ["CODEX_SWITCHER_EXE"] = r"C:\npm\codex.cmd"
        with self.assertRaises(switcher.SwitchError):
            switcher.codex_command()


class CliTests(Base):
    def test_unknown_argument_prints_usage(self):
        self.assertEqual(switcher.main(["bogus"]), 2)
        self.assertIn("usage:", self.output.getvalue())

    def test_first_run_offers_registration_before_anything_changes(self):
        alice = make_auth("alice")
        self.set_live(alice)
        self.answers("work", "3")  # name it, then Back

        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual(self.snapshot("work"), alice)
        self.assertFalse(self.paths.config.exists())

    def test_removing_an_account_leaves_codex_data_alone(self):
        alice = self.register("a", "alice")
        self.set_live(alice)
        # Manage accounts, pick it, confirm, Back (after "Add Copilot account"), Exit
        self.answers("5", "1", "y", "2", "8")

        self.assertEqual(switcher.main([]), 0)

        self.assertIn("(active)", self.output.getvalue())
        self.assertEqual(switcher.load_accounts(self.paths), [])
        self.assertFalse(self.paths.snapshot("a").exists())
        self.assertEqual(self.live(), alice)

    def test_tokens_never_appear_in_output(self):
        self.register("a", "alice")
        self.set_live(make_auth("mallory"))
        self.paths.config.write_text(CONFIG_FIXTURE)
        self.patch(mock.patch.object(switcher, "run_codex", return_value=0))
        # skip registration, pick account a
        self.answers("", "1")
        self.assertEqual(switcher.main(["codex"]), 0)
        self.set_live(b'{"tokens": "DUMMY-BROKEN"')
        self.paths.snapshot("a").write_bytes(b"DUMMY-BROKEN-SNAPSHOT")
        self.answers("1")
        self.assertEqual(switcher.main(["codex"]), 1)

        text = self.output.getvalue()
        self.assertIn("Error:", text)
        self.assertNotIn("DUMMY", text)

    def test_names_are_validated(self):
        accounts = [{"name": "Work"}]
        for name in ("a", "x_y-1", "n" * 32):
            self.assertIsNone(switcher.name_error(name, accounts), name)
        bad = ["", "n" * 33, "a b", "a.b", "..\\x", "a/b", "name\n", "_pending", "work", "NUL"]
        for name in bad:
            self.assertIsNotNone(switcher.name_error(name, accounts), repr(name))

    def test_tampered_registry_names_are_rejected(self):
        self.register("a", "alice")
        text = self.paths.registry.read_text().replace('"a"', '"..\\\\..\\\\x"')
        self.paths.registry.write_text(text)
        with self.assertRaises(switcher.SwitchError):
            switcher.load_accounts(self.paths)


class DaemonTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.stop = self.patch(mock.patch.object(switcher, "stop_app_server_daemon"))
        self.patch(mock.patch.object(switcher.time, "sleep"))
        self.daemon_dir = self.paths.codex_home / "packages" / "app-server-daemon"

    def process(self, args: str = "app-server --listen x", exe: Path | None = None) -> dict:
        exe = exe or self.daemon_dir / "releases" / "1.0" / "bin" / "codex.exe"
        return {
            "Name": "codex.exe",
            "ProcessId": 5,
            "ExecutablePath": str(exe),
            "CommandLine": f'"{exe}" {args}',
        }

    def updater(self, **kwargs) -> dict:
        return self.process("app-server daemon pid-update-loop", **kwargs)

    def test_daemon_is_stopped_before_the_live_login_is_touched(self):
        self.register("a", "alice")
        bob = self.register("b", "bob")
        rotated = make_auth("alice", "2")
        self.set_live(make_auth("alice"))
        self.processes.side_effect = [[self.process(), self.updater()], [self.updater()]]

        def stop():
            self.assertEqual(self.snapshot("a"), make_auth("alice"))
            self.set_live(rotated)  # a last token refresh while shutting down

        self.stop.side_effect = stop

        switcher.switch_account(self.paths, "b")

        self.stop.assert_called_once()
        self.assertEqual(self.snapshot("a"), rotated)
        self.assertEqual(self.live(), bob)
        self.assertEqual(self.output.getvalue().count("Stopping the Codex background daemon"), 1)

    def test_daemon_path_match_ignores_case(self):
        shouting = Path(str(self.daemon_dir / "bin" / "codex.exe").upper())
        self.processes.side_effect = [[self.process(exe=shouting)], []]
        switcher.ensure_codex_not_running(self.paths)
        self.stop.assert_called_once()

    def test_refuses_when_the_daemon_does_not_stop(self):
        self.processes.return_value = [self.process()]
        with self.assertRaisesRegex(switcher.SwitchError, "close Codex first"):
            switcher.ensure_codex_not_running(self.paths)
        self.stop.assert_called_once()

    def test_daemon_is_left_alone_when_other_codex_processes_run(self):
        packages = self.paths.codex_home / "packages"
        outside = {
            "another install": self.root / "npm" / "codex.exe",
            "look-alike folder": packages / "app-server-daemon-x" / "codex.exe",
            "dot-dot escape": self.daemon_dir / ".." / "other" / "codex.exe",
        }
        for label, exe in outside.items():
            with self.subTest(label):
                self.processes.return_value = [self.process(), self.process(exe=exe)]
                with self.assertRaises(switcher.SwitchError):
                    switcher.ensure_codex_not_running(self.paths)
        with self.subTest("unknown path"):
            self.processes.return_value = [self.process(), {"Name": "codex.exe"}]
            with self.assertRaises(switcher.SwitchError):
                switcher.ensure_codex_not_running(self.paths)
        self.stop.assert_not_called()

    def test_the_idle_updater_does_not_block(self):
        spaced = self.daemon_dir / "a b" / "codex.exe"
        self.processes.return_value = [self.updater(), self.updater(exe=spaced)]
        switcher.ensure_codex_not_running(self.paths)
        self.stop.assert_not_called()

    def test_flags_after_the_updater_command_are_allowed(self):
        row = self.process("app-server daemon pid-update-loop --interval 60")
        self.assertTrue(switcher.is_daemon_updater(row, self.paths))

    def test_only_the_updater_is_exempt(self):
        cases = {
            "outside the daemon folder": self.updater(exe=self.root / "codex.exe"),
            "missing argument": self.process("app-server daemon"),
            "similar argument": self.process("app-server daemon pid-update-loop-now"),
            "leading option": self.process("-c a=b app-server daemon pid-update-loop"),
            "no command line": {**self.updater(), "CommandLine": None},
        }
        for label, row in cases.items():
            with self.subTest(label):
                self.assertFalse(switcher.is_daemon_updater(row, self.paths))


class ForwardedArgsTests(Base):
    def test_login_logout_and_store_overrides_are_refused_before_anything_happens(self):
        prepare = self.patch(mock.patch.object(switcher, "prepare_data_dir"))
        launch = self.patch(mock.patch.object(switcher, "run_codex"))
        for args in (
            ["login"],
            ["LogOut"],
            ["-c", "x=y", "login"],
            ["login", "status"],
            ["-c", "cli_auth_credentials_store=keyring"],
            ['--config=CLI_AUTH_CREDENTIALS_STORE="auto"', "resume"],
        ):
            with self.subTest(args=args):
                self.assertEqual(switcher.main(["codex", *args]), 2)
        prepare.assert_not_called()
        launch.assert_not_called()

    def test_ordinary_arguments_are_allowed(self):
        for args in ([], ["resume"], ["exec", "fix the login page"], ["-c", "model=x"]):
            with self.subTest(args=args):
                self.assertIsNone(switcher.refusal_reason("codex", args))

    def test_agy_sign_in_and_out_are_refused(self):
        prepare = self.patch(mock.patch.object(switcher, "prepare_data_dir"))
        for args in (["login"], ["/Logout"], ["-p", "/login"], ["LOGOUT", "--x"]):
            with self.subTest(args=args):
                self.assertEqual(switcher.main(["agy", *args]), 2)
        prepare.assert_not_called()
        for args in ([], ["-p", "fix the /logout page"], ["--x=cli_auth_credentials_store"]):
            with self.subTest(args=args):
                self.assertIsNone(switcher.refusal_reason("agy", args))


class LockTests(Base):
    def assert_free(self, *agents: str) -> None:
        for agent in agents:
            with switcher.single_instance(self.paths, agent):
                pass

    def assert_held(self, agent: str) -> None:
        with self.assertRaisesRegex(switcher.SwitchError, "another switcher is running"):
            with switcher.single_instance(self.paths, agent):
                pass

    def test_a_second_codex_switcher_is_refused_and_touches_nothing(self):
        self.paths.pending.write_bytes(make_auth("alice"))
        temp = self.paths.codex_home / ".tmp-abcd1234.tmp"
        temp.touch()
        with switcher.single_instance(self.paths, "codex"):
            self.assertEqual(switcher.main(["codex"]), 1)
        self.assertIn("another switcher is running for codex", self.output.getvalue())
        self.assertTrue(self.paths.pending.exists())
        self.assertTrue(temp.exists())
        self.assertIsNone(self.live())

    def test_the_two_agents_do_not_block_each_other(self):
        self.answers("2", "2")  # Back
        with switcher.single_instance(self.paths, "codex"):
            self.assertEqual(switcher.main(["agy"]), 0)
        with switcher.single_instance(self.paths, "agy"):
            self.assertEqual(switcher.main(["codex"]), 0)

    def test_each_lock_is_held_while_its_agent_runs(self):
        self.register("a", "alice")
        switcher.register_agy_account(self.paths, "g", make_agy("alice"))
        for agent, other, runner in (("codex", "agy", "run_codex"), ("agy", "codex", "run_agy")):
            with self.subTest(agent):
                ran = []

                def run(args):
                    self.assert_held(agent)
                    self.assert_free(other)
                    ran.append(True)
                    return 0

                with mock.patch.object(switcher, runner, side_effect=run):
                    with mock.patch("builtins.input", side_effect=["", "1"]):
                        self.assertEqual(switcher.main([agent]), 0)
                self.assertEqual(ran, [True])
                self.assert_free("codex", "agy")

    def test_main_menu_holds_no_lock_and_recovers_nothing(self):
        self.paths.pending.write_bytes(make_auth("alice"))
        switcher.cred_write(switcher.AGY_PENDING, make_agy("alice"))

        def answer(prompt):
            self.assert_free("codex", "agy")
            return "8"

        self.patch(mock.patch("builtins.input", side_effect=answer))

        self.assertEqual(switcher.main([]), 0)

        self.assertTrue(self.paths.pending.exists())
        self.assertIsNotNone(switcher.cred_read(switcher.AGY_PENDING))

    def test_entering_a_menu_recovers_only_that_agent(self):
        self.paths.pending.write_bytes(make_auth("alice"))
        switcher.cred_write(switcher.AGY_PENDING, make_agy("alice"))
        self.answers("", "2")  # decline to save the restored login, Back

        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual(self.live(), make_auth("alice"))
        self.assertIsNone(switcher.cred_read(switcher.AGY_LIVE))

    def test_removing_needs_only_that_agents_lock(self):
        self.register("c", "carol")
        switcher.register_agy_account(self.paths, "g", make_agy("alice"))
        with switcher.single_instance(self.paths, "codex"):
            # Manage, remove the Antigravity entry, then try the Codex one
            self.answers("5", "2", "y", "1", "y")
            self.assertEqual(switcher.main([]), 1)
        self.assertEqual(switcher.load_agy_accounts(self.paths), [])
        self.assertEqual(len(switcher.load_accounts(self.paths)), 1)
        self.assertTrue(self.paths.snapshot("c").exists())

    def test_nothing_is_removed_if_the_entry_changed_meanwhile(self):
        self.register("a", "alice")
        stale = {**switcher.load_accounts(self.paths)[0], "email": "old@example.test"}
        self.assertFalse(switcher.remove_codex_account(self.paths, stale))
        self.assertTrue(self.paths.snapshot("a").exists())

    def test_another_process_cannot_take_the_lock(self):
        script = (
            "import sys, agent_switcher as s\n"
            "try:\n"
            "    with s.single_instance(s.default_paths(), 'codex'): pass\n"
            "except s.SwitchError: sys.exit(3)\n"
        )
        folder = Path(switcher.__file__).parent
        with switcher.single_instance(self.paths, "codex"):
            held = subprocess.run([sys.executable, "-c", script], cwd=folder)
        free = subprocess.run([sys.executable, "-c", script], cwd=folder)
        self.assertEqual((held.returncode, free.returncode), (3, 0))


class OrphanedSnapshotTests(Base):
    def test_a_different_or_unreadable_snapshot_is_never_overwritten(self):
        for label, old in (("other identity", make_auth("bob")), ("unreadable", b"DUMMY-junk")):
            with self.subTest(label):
                self.paths.registry.unlink(missing_ok=True)
                for leftover in self.paths.auth_dir.iterdir():
                    leftover.unlink()
                self.paths.snapshot("work").write_bytes(old)

                self.register("Work", "alice")

                self.assertEqual(self.spares("orphaned"), [old])
                self.assertEqual(self.snapshot("Work"), make_auth("alice"))

    def test_the_same_identity_is_simply_refreshed(self):
        self.paths.snapshot("a").write_bytes(make_auth("alice", "0"))
        self.register("a", "alice")
        self.assertEqual(self.spares("orphaned"), [])


class UnresolvableCodexTests(Base):
    def test_the_live_login_is_not_moved_when_codex_cannot_be_found(self):
        alice = self.register("a", "alice")
        self.set_live(alice)

        def missing():
            self.assertTrue(self.paths.live_auth.exists())
            self.assertFalse(self.paths.pending.exists())
            raise switcher.SwitchError("Codex CLI not found")

        self.patch(mock.patch.object(switcher, "codex_command", side_effect=missing))
        moved = self.patch(mock.patch.object(Path, "unlink"))

        with self.assertRaisesRegex(switcher.SwitchError, "not found"):
            switcher.add_account(self.paths)

        moved.assert_not_called()
        self.assertEqual(self.live(), alice)


class StaleTempTests(Base):
    def test_only_atomic_write_leftovers_are_deleted(self):
        shared = self.paths.data / ".tmp-abcd1234.tmp"
        shared.write_bytes(b"DUMMY")
        stale, kept = [], [shared]
        for folder in (self.paths.codex_home, self.paths.auth_dir):
            stale.append(folder / ".tmp-ab_d1234.tmp")
            kept += [
                folder / name
                for name in (
                    ".tmpAbC123",
                    ".tmp-notes.tmp",
                    ".tmp-abcd12345.tmp",
                    "tmp-abcd1234.tmp",
                    ".tmp-abcd1234.tmp.bak",
                )
            ]
        for path in stale + kept:
            path.write_bytes(b"DUMMY")
        self.answers("8", "2", "2")  # Exit the main menu, Back from agy, Back from Codex

        self.assertEqual(switcher.main([]), 0)
        self.assertEqual(switcher.main(["agy"]), 0)
        self.assertEqual([path for path in stale if not path.exists()], [])
        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual([path for path in stale if path.exists()], [])
        self.assertEqual([path for path in kept if not path.exists()], [])

    def test_atomic_write_temp_names_match_the_cleanup_pattern(self):
        with mock.patch.object(os, "replace", side_effect=KeyboardInterrupt) as replace:
            with self.assertRaises(KeyboardInterrupt):
                switcher.atomic_write(self.paths.live_auth, b"DUMMY", private=False)
        self.assertRegex(replace.call_args.args[0].name, switcher.TEMP_NAME)


THREAD_IDS = [f"00000000-0000-7000-8000-{number:012d}" for number in range(40)]


class ResumeTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.work = self.root / "Work Dir"
        self.work.mkdir()
        previous = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, previous)
        self.stored = "\\\\?\\" + str(self.work.resolve()).upper()

    def database(self, rows: list[tuple], number: int = 5, columns: str = "") -> Path:
        path = self.paths.codex_home / f"state_{number}.sqlite"
        columns = columns or "id, cwd, updated_at, archived, thread_source, name, title, preview"
        with contextlib.closing(sqlite3.connect(path)) as database, database:
            database.execute(f"CREATE TABLE threads ({columns})")
            for row in rows:
                database.execute(f"INSERT INTO threads VALUES ({','.join('?' * len(row))})", row)
        return path

    def thread(self, number: int, title: str = "t", **overrides) -> tuple:
        row = {
            "id": THREAD_IDS[number],
            "cwd": self.stored,
            "updated_at": 1_700_000_000 + number,
            "archived": 0,
            "thread_source": "user",
            "name": None,
            "title": title,
            "preview": "p",
            **overrides,
        }
        return tuple(row.values())

    def fixture(self) -> Path:
        self.database([self.thread(30, "stale database")], number=9)
        return self.database(
            [
                self.thread(1, "older"),
                self.thread(2, "newer \x1b[31m\nsecond\u202e line", thread_source=None),
                self.thread(3, "archived", archived=1),
                self.thread(4, "subagent", thread_source="subagent"),
                self.thread(5, "elsewhere", cwd="\\\\?\\C:\\somewhere else"),
                self.thread(6, "bad id", id="--dangerous-flag"),
            ],
            number=10,
        )

    def test_picking_a_thread_resumes_it_by_id(self):
        database = self.fixture()
        before = database.read_bytes()
        self.answers("9", "2")

        self.assertEqual(switcher.resume_args(self.paths, ["resume"]), ["resume", THREAD_IDS[1]])

        text = self.output.getvalue()
        self.assertIn("newer [31m second line", text)
        self.assertNotIn("\x1b", text)
        for hidden in ("archived", "subagent", "elsewhere", "bad id", "stale database"):
            self.assertNotIn(hidden, text)
        self.assertEqual(database.read_bytes(), before)

    def test_all_lists_every_folder_with_its_path(self):
        self.fixture()
        self.answers("1")

        args = switcher.resume_args(self.paths, ["resume", "--all"])

        self.assertEqual(args, ["resume", THREAD_IDS[5]])
        self.assertIn("[C:\\somewhere else]", self.output.getvalue())

    def test_last_takes_the_newest_here_without_asking(self):
        self.fixture()
        ask = self.answers()
        args = switcher.resume_args(self.paths, ["resume", "--last"])
        self.assertEqual(args, ["resume", THREAD_IDS[2]])
        ask.assert_not_called()

    def test_empty_input_falls_through_to_codex_own_picker(self):
        self.fixture()
        self.answers("")
        self.assertEqual(switcher.resume_args(self.paths, ["resume"]), ["resume"])

    def test_only_twenty_are_shown(self):
        self.database([self.thread(number) for number in range(25)])
        self.assertEqual(len(switcher.list_threads(self.paths, str(self.work))), 20)

    def test_problems_forward_the_original_arguments(self):
        ask = self.answers()
        database = self.paths.codex_home / "state_5.sqlite"
        with self.subTest("no database"):
            self.assertEqual(switcher.resume_args(self.paths, ["resume"]), ["resume"])
        with self.subTest("not a database"):
            database.write_bytes(b"junk" * 100)
            self.assertEqual(switcher.resume_args(self.paths, ["resume"]), ["resume"])
        with self.subTest("unknown schema"):
            database.unlink()
            self.database([], columns="id, cwd")
            self.assertEqual(switcher.resume_args(self.paths, ["resume"]), ["resume"])
        with self.subTest("nothing to show"):
            database.unlink()
            self.database([])
            self.assertEqual(switcher.resume_args(self.paths, ["resume"]), ["resume"])
        ask.assert_not_called()

    def test_other_resume_forms_are_untouched(self):
        self.fixture()
        for args in (["resume", THREAD_IDS[1]], ["resume", "--last", "go"], ["exec", "resume"], []):
            with self.subTest(args=args):
                self.assertEqual(switcher.resume_args(self.paths, args), args)

    def test_the_chosen_id_reaches_codex(self):
        self.fixture()
        self.register("a", "alice")
        run = self.patch(mock.patch.object(switcher, "run_codex", return_value=0))
        switcher.switch_and_launch(self.paths, "a", ["resume", "--last"])
        run.assert_called_once_with(["resume", THREAD_IDS[2]])


def make_agy(user: str, version: str = "1", wrapped: bool = False) -> switcher.Credential:
    doc = {
        "token": {
            "access_token": f"DUMMY-ACCESS-{user}-{version}",
            "token_type": "Bearer",
            "refresh_token": f"DUMMY-REFRESH-{user}-{version}",
            "expiry": "2026-01-01T00:00:00Z",
            "expires_in": 3600,
        },
        "auth_method": "consumer",
        "id_token_email": f"{user}@example.test",
    }
    blob = json.dumps(doc).encode()
    if wrapped:
        blob = switcher.KEYRING_PREFIX + base64.b64encode(blob)
    return switcher.Credential(blob, "dummy-user", 2)


class AgyBase(Base):
    def setUp(self) -> None:
        super().setUp()
        # A blocked check polls with sleeps; no test may really wait.
        self.sleep = self.patch(mock.patch.object(switcher.time, "sleep"))
        # No test starts `agy usage`.
        self.agy_usage = self.patch(mock.patch.object(switcher, "read_agy_usage", return_value=None))

    def register_agy(self, name: str, user: str) -> switcher.Credential:
        credential = make_agy(user)
        switcher.register_agy_account(self.paths, name, credential)
        return credential

    def live_agy(self) -> switcher.Credential | None:
        return switcher.cred_read(switcher.AGY_LIVE)

    def set_live_agy(self, credential: switcher.Credential) -> None:
        switcher.cred_write(switcher.AGY_LIVE, credential)

    def saved(self, name: str) -> switcher.Credential | None:
        return switcher.cred_read(switcher.AGY_PREFIX + name)

    def agy_spares(self, kind: str) -> list[switcher.Credential]:
        prefix = f"{switcher.AGY_PREFIX}_{kind}-".lower()
        return [value for key, value in self.vault.items() if key.startswith(prefix)]


class AgySwitchTests(AgyBase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.register_agy("a", "alice")
        self.bob = self.register_agy("b", "bob")
        self.set_live_agy(self.alice)

    def test_switching_saves_refreshed_tokens_back_to_the_previous_account(self):
        refreshed = make_agy("alice", "2")
        self.set_live_agy(refreshed)

        switcher.switch_agy_account(self.paths, "b")

        self.assertEqual(self.saved("a"), refreshed)
        self.assertEqual(self.live_agy(), self.bob)

    def test_unknown_login_never_changes_saved_accounts(self):
        stranger = make_agy("mallory")
        self.set_live_agy(stranger)

        switcher.switch_agy_account(self.paths, "b")

        self.assertEqual((self.saved("a"), self.saved("b")), (self.alice, self.bob))
        self.assertEqual(self.agy_spares("unregistered"), [stranger])

    def test_bad_saved_login_is_refused_and_live_is_unchanged(self):
        for label, content in (
            ("wrong email", make_agy("mallory")),
            ("corrupt", switcher.Credential(b"DUMMY-junk", "u", 2)),
            ("missing", None),
        ):
            with self.subTest(label):
                if content is None:
                    switcher.cred_delete(switcher.AGY_PREFIX + "b")
                else:
                    switcher.cred_write(switcher.AGY_PREFIX + "b", content)
                with self.assertRaises(switcher.SwitchError):
                    switcher.switch_agy_account(self.paths, "b")
                self.assertEqual(self.live_agy(), self.alice)

    def test_unreadable_live_login_stops_the_switch(self):
        self.set_live_agy(switcher.Credential(b'{"id_token_email": "DUMMY"', "u", 2))
        before = dict(self.vault)

        with self.assertRaises(switcher.SwitchError):
            switcher.switch_agy_account(self.paths, "b")

        self.assertEqual(self.vault, before)

    def test_failed_write_restores_the_previous_login(self):
        real_write = switcher.cred_write

        def torn(target, credential):
            if target == switcher.AGY_LIVE and credential == self.bob:
                credential = credential._replace(blob=b"torn")
            real_write(target, credential)

        with mock.patch.object(switcher, "cred_write", torn):
            with self.assertRaises(switcher.SwitchError):
                switcher.switch_agy_account(self.paths, "b")
        self.assertEqual(self.live_agy(), self.alice)

    def test_running_antigravity_blocks_the_switch(self):
        self.processes.return_value = [{"Name": "agy.exe", "ProcessId": 9}]
        with self.assertRaisesRegex(switcher.SwitchError, r"close Antigravity first.*PID 9"):
            switcher.switch_agy_account(self.paths, "b")
        self.assertEqual(self.live_agy(), self.alice)

    def test_a_lingering_agy_that_exits_within_the_wait_does_not_block(self):
        lingering = [{"Name": "agy.exe", "ProcessId": 9}]
        self.processes.side_effect = [lingering, lingering, []]

        switcher.switch_agy_account(self.paths, "b")

        self.assertEqual(self.live_agy(), self.bob)
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual(self.output.getvalue().count("Waiting for agy to exit"), 1)

    def test_agy_that_never_exits_is_refused_after_the_full_wait(self):
        self.processes.return_value = [
            {"Name": "agy.exe", "ProcessId": 9, "CommandLine": "agy DUMMY-ARG"}
        ]

        with self.assertRaises(switcher.SwitchError) as caught:
            switcher.switch_agy_account(self.paths, "b")

        self.assertEqual(self.sleep.call_count, switcher.ANTIGRAVITY_EXIT_WAIT_SECONDS)
        self.assertEqual(self.output.getvalue().count("Waiting for agy to exit"), 1)
        message = str(caught.exception)
        self.assertIn("agy.exe (PID 9)", message)
        self.assertIn("Task Manager", message)
        self.assertNotIn("DUMMY", message)
        self.assertEqual(self.live_agy(), self.alice)

    def test_nothing_running_neither_waits_nor_prints(self):
        switcher.ensure_antigravity_not_running()

        self.sleep.assert_not_called()
        self.assertNotIn("Waiting", self.output.getvalue())

    def test_a_query_failure_during_the_wait_refuses(self):
        self.processes.side_effect = [
            [{"Name": "agy.exe", "ProcessId": 9}],
            switcher.SwitchError("could not list"),
        ]

        with self.assertRaisesRegex(switcher.SwitchError, "could not list"):
            switcher.switch_agy_account(self.paths, "b")

        self.assertEqual(self.live_agy(), self.alice)

    def test_login_refreshed_while_agy_ran_is_saved(self):
        rotated = make_agy("bob", "2")

        def run(args):
            self.assertEqual(args, ["-p", "hello"])
            self.set_live_agy(rotated)
            return 4

        self.patch(mock.patch.object(switcher, "run_agy", side_effect=run))

        self.assertEqual(switcher.switch_and_launch_agy(self.paths, "b", ["-p", "hello"]).code, 4)
        self.assertEqual(self.saved("b"), rotated)

    def test_a_new_login_found_after_exit_can_be_registered(self):
        carol = make_agy("carol")
        self.patch(
            mock.patch.object(
                switcher, "run_agy", side_effect=lambda args: self.set_live_agy(carol) or 0
            )
        )
        self.answers("c")

        switcher.switch_and_launch_agy(self.paths, "b", [])

        self.assertEqual(self.saved("c"), carol)
        self.assertEqual(self.agy_spares("unregistered"), [])

    def test_a_saved_login_of_another_email_is_never_overwritten(self):
        carol = make_agy("carol")
        switcher.cred_write(switcher.AGY_PREFIX + "work", carol)

        dave = self.register_agy("Work", "dave")

        self.assertEqual(self.saved("work"), dave)
        self.assertEqual(self.agy_spares("orphaned"), [carol])


class AgyAddAccountTests(AgyBase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.register_agy("a", "alice")
        self.set_live_agy(self.alice)

    def fake_sign_in(self, writes: switcher.Credential | None = None, raises=None):
        def run(args):
            self.assertEqual(args, [])
            self.assertIsNone(self.live_agy(), "agy must start signed out")
            self.assertEqual(switcher.cred_read(switcher.AGY_PENDING), self.alice)
            if raises:
                raise raises
            if writes:
                self.set_live_agy(writes)
            return 0

        return self.patch(mock.patch.object(switcher, "run_agy", side_effect=run))

    def assert_restored(self):
        self.assertEqual(self.live_agy(), self.alice)
        self.assertIsNone(switcher.cred_read(switcher.AGY_PENDING))

    def test_new_account_is_saved_and_previous_login_restored(self):
        bob = make_agy("bob", wrapped=True)
        self.fake_sign_in(writes=bob)
        self.answers("b")

        switcher.add_agy_account(self.paths)

        self.assertEqual(self.saved("b"), bob)
        self.assertEqual(switcher.load_agy_accounts(self.paths)[1]["email"], "bob@example.test")
        self.assertEqual(self.agy_spares("unregistered"), [])
        self.assert_restored()

    def test_cancelled_or_failed_sign_in_restores(self):
        for label, kwargs, expected in (
            ("nothing written", {}, switcher.SwitchError),
            ("ctrl+c", {"raises": KeyboardInterrupt()}, KeyboardInterrupt),
            ("crash", {"raises": OSError("boom")}, OSError),
            ("unreadable", {"writes": switcher.Credential(b"x", "u", 2)}, switcher.SwitchError),
        ):
            with self.subTest(label):
                self.fake_sign_in(**kwargs)
                with self.assertRaises(expected):
                    switcher.add_agy_account(self.paths)
                self.assert_restored()

    def test_skipping_the_name_keeps_the_new_login(self):
        bob = make_agy("bob")
        self.fake_sign_in(writes=bob)
        self.answers("")

        switcher.add_agy_account(self.paths)

        self.assertEqual(self.agy_spares("unregistered"), [bob])
        self.assert_restored()

    def test_signing_in_again_updates_without_duplicating(self):
        fresh = make_agy("alice", "2")
        self.fake_sign_in(writes=fresh)

        switcher.add_agy_account(self.paths)

        self.assertEqual(self.saved("a"), fresh)
        self.assertEqual(self.live_agy(), fresh)
        self.assertEqual(len(switcher.load_agy_accounts(self.paths)), 1)

    def test_live_login_is_not_moved_when_agy_cannot_be_found(self):
        self.patch(
            mock.patch.object(switcher, "agy_command", side_effect=switcher.SwitchError("none"))
        )
        delete = self.patch(mock.patch.object(switcher, "cred_delete"))
        with self.assertRaises(switcher.SwitchError):
            switcher.add_agy_account(self.paths)
        delete.assert_not_called()
        self.assertEqual(self.live_agy(), self.alice)


class AgyRecoveryTests(AgyBase):
    def test_pending_login_is_restored_when_live_is_missing(self):
        switcher.cred_write(switcher.AGY_PENDING, make_agy("alice"))

        switcher.recover_agy_pending()

        self.assertEqual(self.live_agy(), make_agy("alice"))
        self.assertIsNone(switcher.cred_read(switcher.AGY_PENDING))

    def test_pending_login_is_kept_aside_when_live_exists(self):
        switcher.cred_write(switcher.AGY_PENDING, make_agy("alice"))
        self.set_live_agy(make_agy("bob"))

        switcher.recover_agy_pending()

        self.assertEqual(self.live_agy(), make_agy("bob"))
        self.assertIsNone(switcher.cred_read(switcher.AGY_PENDING))
        self.assertEqual(self.agy_spares("pending-previous"), [make_agy("alice")])

    def test_blocked_recovery_affects_only_antigravity(self):
        switcher.cred_write(switcher.AGY_PENDING, make_agy("alice"))
        self.processes.return_value = [{"Name": "Antigravity.exe", "ProcessId": 3}]
        self.answers("2")  # Back

        self.assertEqual(switcher.main(["codex"]), 0)
        self.assertEqual(switcher.main(["agy"]), 1)

        self.assertIsNone(self.live_agy())
        self.assertIsNotNone(switcher.cred_read(switcher.AGY_PENDING))


class AgyCliTests(AgyBase):
    def test_arguments_are_forwarded_after_offering_to_save_the_login(self):
        self.set_live_agy(make_agy("alice"))
        run = self.patch(mock.patch.object(switcher, "run_agy", return_value=0))
        self.answers("work", "1")

        self.assertEqual(switcher.main(["agy", "-p", "--x", "a b"]), 0)

        run.assert_called_once_with(["-p", "--x", "a b"])
        self.assertEqual(self.saved("work"), make_agy("alice"))
        self.assertNotIn("DUMMY", self.output.getvalue())
        self.assertNotIn("DUMMY", self.paths.agy_registry.read_text())

    def test_manage_accounts_covers_both_agents(self):
        codex = self.register("c", "carol")
        self.set_live_agy(self.register_agy("g", "alice"))
        # Manage accounts, remove the Antigravity entry, Back, Exit
        self.answers("5", "2", "y", "3", "8")

        self.assertEqual(switcher.main([]), 0)

        text = self.output.getvalue()
        self.assertIn("Codex: c", text)
        self.assertIn("Antigravity: g  alice@example.test  (active)", text)
        self.assertIsNone(self.saved("g"))
        self.assertEqual(self.live_agy(), make_agy("alice"))
        self.assertEqual(switcher.load_agy_accounts(self.paths), [])
        self.assertEqual(self.snapshot("c"), codex)

    def test_main_menu_opens_the_antigravity_menu(self):
        self.answers("2", "2", "8")  # Antigravity, Back, Exit
        self.assertEqual(switcher.main([]), 0)
        self.assertIn("ANTIGRAVITY", self.output.getvalue())


class AgyIdentityAndProcessTests(Base):
    def test_email_is_read_from_plain_and_wrapped_logins(self):
        for wrapped in (False, True):
            blob = make_agy("alice", wrapped=wrapped).blob
            self.assertEqual(switcher.agy_email(blob), "alice@example.test")

    def test_logins_without_a_usable_identity_are_rejected(self):
        for blob in (
            b"",
            b"[]",
            b"\xff\xfe",
            b'{"token": {"refresh_token": "DUMMY"}}',
            b'{"id_token_email": "", "token": {"refresh_token": "DUMMY"}}',
            b'{"id_token_email": "a@b", "token": {}}',
            switcher.KEYRING_PREFIX + b"not base64!",
        ):
            with self.subTest(blob=blob), self.assertRaises(switcher.SwitchError) as caught:
                switcher.agy_email(blob)
            self.assertNotIn("DUMMY", str(caught.exception))

    def test_antigravity_processes_are_recognised(self):
        server = {"Name": "language_server_windows_x64.exe"}
        for row in (
            {"Name": "agy.exe"},
            {"Name": "Antigravity.exe"},
            {**server, "ExecutablePath": r"C:\p\Antigravity\bin\language_server.exe"},
        ):
            self.assertTrue(switcher.is_antigravity_process(row), row)
        for row in ({**server, "ExecutablePath": r"C:\p\other\ls.exe"}, {"Name": "codex.exe"}):
            self.assertFalse(switcher.is_antigravity_process(row), row)

    def test_a_failing_process_query_blocks(self):
        self.processes.side_effect = switcher.SwitchError("could not list")
        with self.assertRaises(switcher.SwitchError):
            switcher.switch_agy_account(self.paths, "a")

    def test_executable_resolution(self):
        os.environ["AGY_SWITCHER_EXE"] = r"C:\x\agy.cmd"
        with self.assertRaises(switcher.SwitchError):
            switcher.agy_command()
        del os.environ["AGY_SWITCHER_EXE"]
        installed = self.root / "local" / "agy" / "bin" / "agy.exe"
        installed.parent.mkdir(parents=True)
        installed.touch()
        self.assertEqual(switcher.agy_command(), [str(installed)])


class RealCredentialManagerTests(unittest.TestCase):
    def test_round_trip_on_a_throwaway_target(self):
        target = f"{TEST_TARGET_PREFIX}{uuid.uuid4().hex}"
        self.addCleanup(switcher.cred_delete, target)
        credential = switcher.Credential(b"DUMMY\x00\xff" * 90, "dummy user", 2)

        self.assertIsNone(switcher.cred_read(target))
        switcher.store_credential(target, credential)
        self.assertEqual(switcher.cred_read(target), credential)
        switcher.cred_delete(target)
        self.assertIsNone(switcher.cred_read(target))
        switcher.cred_delete(target)  # deleting a missing entry is not an error


@unittest.skipUnless(sys.platform == "win32", "Windows ACLs")
class AclTests(Base):
    def test_switcher_files_are_accessible_to_the_current_user_only(self):
        self.register("a", "alice")
        switcher.save_setting(self.paths, "auto", True)
        switcher.record_usage(self.paths, "codex", "a", None)
        self.paths.config.write_text('model = "x"\n')
        switcher.ensure_file_credential_store(self.paths)
        for path in (
            self.paths.data,
            self.paths.auth_dir,
            self.paths.snapshot("a"),
            self.paths.registry,
            self.paths.data / "config.toml.bak",
            self.paths.usage("codex"),
            self.paths.settings,
        ):
            with self.subTest(path=path.name):
                self.assertEqual(switcher.acl_trustees(path), [switcher.current_sid()])

    def test_restrict_removes_explicit_entries_for_other_accounts(self):
        folder = self.root / "explicit"
        folder.mkdir()
        subprocess.run(
            [str(switcher.SYSTEM32 / "icacls.exe"), str(folder), "/grant", "*S-1-5-18:(OI)(CI)F"],
            capture_output=True,
            check=True,
        )
        switcher.restrict(folder)
        self.assertEqual(switcher.acl_trustees(folder), [switcher.current_sid()])

    def test_sddl_aliases_are_expanded(self):
        self.assertEqual(switcher.full_sid("SY"), "S-1-5-18")
        self.assertEqual(switcher.full_sid("S-1-5-18"), "S-1-5-18")
        self.assertTrue(switcher.full_sid("LA").endswith("-500"))

    def test_live_auth_keeps_the_codex_folder_permissions(self):
        self.register("a", "alice")
        inherited = self.paths.codex_home / "reference"
        inherited.touch()

        switcher.switch_account(self.paths, "a")

        self.assertEqual(
            switcher.acl_trustees(self.paths.live_auth), switcher.acl_trustees(inherited)
        )

    def test_icacls_failure_aborts_before_a_secret_is_written(self):
        with mock.patch.object(switcher, "restrict", side_effect=switcher.SwitchError("no")):
            with self.assertRaises(switcher.SwitchError):
                self.register("a", "alice")
        self.assertEqual(list(self.paths.auth_dir.iterdir()), [])


def make_reading(used, minutes=10080, resets=None, plan="free", reached=False):
    """A stored reading with one window; resets defaults to a day from now."""
    resets = time.time() + 86400 if resets is None else resets
    window = {"label": switcher.window_label(minutes), "used": used, "resets_at": resets}
    return switcher.make_reading(plan, [window], reached)


class QuotaBase(Base):
    def write_rollout(self, thread, used, minutes=10080, reached_type=None, plan="free"):
        folder = self.paths.codex_home / "sessions" / "2026" / "12" / "09"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-09T10-00-00-{thread}.jsonl"
        limits = {
            "primary": {
                "used_percent": used,
                "window_minutes": minutes,
                "resets_at": int(time.time()) + 86400,
            },
            "secondary": None,
            "plan_type": plan,
            "rate_limit_reached_type": reached_type,
        }
        event = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}
        lines = [json.dumps({"type": "session_meta"}), json.dumps(event), "{not json"]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def fresh(self) -> None:
        """Between subtests: forget saved quota and printed output."""
        for agent in ("codex", "agy"):
            self.paths.usage(agent).unlink(missing_ok=True)
        self.output.truncate(0)
        self.output.seek(0)

    def usage(self, agent: str = "codex") -> dict:
        return switcher.load_usage(self.paths, agent)

    def preset(self, name: str, reading, agent: str = "codex") -> None:
        switcher.record_usage(self.paths, agent, name, reading)

    def fake_codex(self, used_by_name: dict[str, float]) -> list:
        """Runs Codex as whoever is live, leaving a session file with that account's usage."""
        calls = []

        def run(args):
            name = switcher.live_codex_name(self.paths, switcher.load_accounts(self.paths))
            calls.append((name, args))
            self.write_rollout(THREAD_IDS[len(calls)], used_by_name[name])
            return 0

        self.patch(mock.patch.object(switcher, "run_codex", side_effect=run))
        return calls

    def two_accounts(self) -> None:
        self.register("a", "alice")
        self.register("b", "bob")
        self.set_live(make_auth("alice"))


class QuotaReadingTests(QuotaBase):
    def test_windows_are_named_by_their_length(self):
        cases = {10080: "7d", 43200: "30d", 300: "5h", 1440: "1d", 45: "?", 0: "?", None: "?"}
        for minutes, label in cases.items():
            self.assertEqual(switcher.window_label(minutes), label, minutes)

    def test_newest_session_since_the_start_gives_the_reading_and_thread(self):
        older = self.write_rollout(THREAD_IDS[1], 90)
        newer = self.write_rollout(THREAD_IDS[2], 120, minutes=43200, plan="plus")
        now = time.time()
        os.utime(older, (now - 50, now - 50))
        os.utime(newer, (now - 10, now - 10))

        reading, thread = switcher.find_codex_reading(self.paths, now - 20)

        self.assertEqual(thread, THREAD_IDS[2])
        self.assertEqual(reading["plan"], "plus")
        self.assertEqual(reading["windows"][0]["label"], "30d")
        self.assertEqual(reading["windows"][0]["used"], 120)  # over 100 is kept
        self.assertTrue(reading["reached"])
        self.assertIsNone(switcher.find_codex_reading(self.paths, now))

    def test_a_large_session_file_is_read_from_its_end(self):
        path = self.write_rollout(THREAD_IDS[1], 77)
        event = path.read_text().splitlines()[1]
        filler = json.dumps({"type": "response_item", "text": "x" * 1000}) + "\n"
        # The reading is the last real line, with 5 MB of other events in front and a cut line.
        path.write_text(filler * 5000 + event + "\n" + "{not json\n", encoding="utf-8")
        self.assertGreater(path.stat().st_size, 2 * switcher.SESSION_TAIL_BYTES // 2)

        with mock.patch.object(Path, "read_text", side_effect=AssertionError("read it all")):
            reading, thread = switcher.find_codex_reading(self.paths, 0)

        self.assertEqual((reading["windows"][0]["used"], thread), (77, THREAD_IDS[1]))

    def test_a_reading_older_than_the_tail_is_found_by_a_full_read(self):
        path = self.write_rollout(THREAD_IDS[1], 66)
        event = path.read_text().splitlines()[1]
        filler = json.dumps({"type": "response_item", "text": "x" * 1000}) + "\n"
        path.write_text(event + "\n" + filler * 5000, encoding="utf-8")

        reading, _ = switcher.find_codex_reading(self.paths, 0)

        self.assertEqual(reading["windows"][0]["used"], 66)

    def test_a_reached_type_marks_the_limit_even_below_100(self):
        self.write_rollout(THREAD_IDS[1], 40, reached_type="primary")
        self.assertTrue(switcher.find_codex_reading(self.paths, 0)[0]["reached"])

    def test_a_full_window_that_has_reset_is_not_reached(self):
        window = {"label": "7d", "used": 100, "resets_at": time.time() - 5}
        self.assertFalse(switcher.make_reading(None, [window], False)["reached"])
        window["resets_at"] = time.time() + 5
        self.assertTrue(switcher.make_reading(None, [window], False)["reached"])

    def test_lines_without_limits_are_skipped(self):
        path = self.write_rollout(THREAD_IDS[1], 30)
        empty = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": None}}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(empty) + "\n")
        self.assertEqual(switcher.find_codex_reading(self.paths, 0)[0]["windows"][0]["used"], 30)

    def test_bad_readings_are_dropped(self):
        for raw in (None, {}, {"at": "x", "reached": False, "windows": []},
                    {"at": "x", "reached": False, "windows": [{"label": "7d", "used": "lots"}]},
                    {"at": "x", "reached": False, "windows": [{"label": "7d", "used": -1}]},
                    {"at": "x", "reached": False, "windows": [{"label": "7d", "used": float("nan")}]}):
            self.assertIsNone(switcher.clean_reading(raw), raw)

    def test_agy_usage_becomes_one_window_per_kind(self):
        output = {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [
                {"id": "w1", "window": "weekly", "remaining_fraction": 0.986,
                 "reset_time": "2026-12-14T22:51:57Z"},
                {"id": "w2", "window": "weekly", "remaining_fraction": 0.5,
                 "reset_time": "2026-12-15T00:00:00Z"},
                {"id": "d", "window": "daily", "remaining_fraction": 1},
            ]}]}},
        }
        reading = switcher.agy_reading_in(output)
        weekly, daily = reading["windows"]
        self.assertEqual((weekly["label"], round(weekly["used"])), ("7d", 50))
        self.assertEqual(
            weekly["resets_at"], datetime.fromisoformat("2026-12-15T00:00:00+00:00").timestamp()
        )
        self.assertEqual((daily["label"], daily["used"], daily["resets_at"]), ("daily", 0, None))
        self.assertFalse(reading["reached"])

    def test_agy_usage_with_a_bad_fraction_gives_no_reading(self):
        for fraction in (1.5, -0.1, "0.5", None, True):
            bucket = {"window": "weekly", "remaining_fraction": fraction}
            output = {"command": {"data": {"groups": [{"buckets": [bucket]}]}}}
            self.assertIsNone(switcher.agy_reading_in(output), fraction)
        self.assertIsNone(switcher.agy_reading_in({"command": {}}))

    def test_agy_usage_is_read_through_a_file_and_failures_are_soft(self):
        good = {"command": {"data": {"groups": [{"buckets": [
            {"window": "weekly", "remaining_fraction": 0.9, "reset_time": None}]}]}}}

        def fake_run(returncode, text):
            def run(command, **kwargs):
                self.assertEqual(command[-2:], ["usage", "--json"])
                self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
                kwargs["stdout"].write(text.encode())
                return subprocess.CompletedProcess(command, returncode)

            return run

        with mock.patch.object(subprocess, "run", fake_run(0, json.dumps(good))):
            self.assertEqual(switcher.read_agy_usage()["windows"][0]["label"], "7d")
        for label, patcher in (
            ("exit code", fake_run(1, json.dumps(good))),
            ("bad json", fake_run(0, "oops")),
            ("timeout", mock.Mock(side_effect=subprocess.TimeoutExpired("agy", 60))),
            ("missing", mock.Mock(side_effect=FileNotFoundError())),
        ):
            with self.subTest(label), mock.patch.object(subprocess, "run", patcher):
                self.assertIsNone(switcher.read_agy_usage())


class UsageStoreTests(QuotaBase):
    def test_damaged_quota_files_count_as_empty(self):
        for content in (b"{oops", b"[]", b'{"version": 2, "accounts": {}}',
                        b'{"version": 1, "accounts": []}', b'{"version": 1}'):
            with self.subTest(content=content):
                self.paths.usage("codex").write_bytes(content)
                self.assertEqual(self.usage(), {})

    def test_a_bad_reading_inside_a_good_file_is_only_that_reading(self):
        doc = {"version": 1, "accounts": {"a": {"last_used": "x", "reading": {"junk": 1}}, "b": 5}}
        self.paths.usage("codex").write_text(json.dumps(doc))
        self.assertEqual(self.usage(), {})  # b is not an entry: the whole file is distrusted

        doc["accounts"].pop("b")
        self.paths.usage("codex").write_text(json.dumps(doc))
        self.assertEqual(self.usage(), {"a": {"last_used": "x", "reading": None}})

    def test_a_session_without_a_reading_keeps_the_old_one(self):
        reading = make_reading(20)
        self.preset("a", reading)
        switcher.record_usage(self.paths, "codex", "a", None)
        entry = self.usage()["a"]
        self.assertEqual(entry["reading"], reading)
        self.assertTrue(entry["last_used"])

    def test_the_file_holds_no_tokens(self):
        self.preset("a", make_reading(20))
        self.assertNotIn("DUMMY", self.paths.usage("codex").read_text())

    def test_removing_an_account_forgets_its_quota(self):
        self.register("a", "alice")
        self.register("b", "bob")
        self.preset("a", make_reading(20))
        self.preset("b", make_reading(30))

        switcher.remove_codex_account(self.paths, switcher.load_accounts(self.paths)[0])

        self.assertEqual(list(self.usage()), ["b"])

    def test_removing_an_agy_account_forgets_its_quota(self):
        switcher.register_agy_account(self.paths, "g", make_agy("alice"))
        self.preset("g", make_reading(20), agent="agy")

        switcher.remove_agy_account(self.paths, switcher.load_agy_accounts(self.paths)[0])

        self.assertEqual(self.usage("agy"), {})


class HeadroomTests(unittest.TestCase):
    def test_no_reading_counts_as_all_headroom(self):
        self.assertEqual(switcher.headroom(None, time.time()), 100)
        self.assertEqual(switcher.headroom({"last_used": "", "reading": None}, time.time()), 100)

    def test_headroom_is_what_the_fullest_window_leaves(self):
        now = time.time()
        reading = switcher.make_reading(
            None,
            [
                {"label": "5h", "used": 70, "resets_at": now + 60},
                {"label": "7d", "used": 20, "resets_at": now + 600},
            ],
            False,
        )
        self.assertEqual(switcher.headroom({"reading": reading}, now), 30)
        self.assertEqual(switcher.headroom({"reading": reading}, now + 120), 80)  # 5h reset

    def test_a_reached_limit_leaves_none_until_it_resets(self):
        reading = make_reading(40, reached=True)
        now = time.time()
        self.assertEqual(switcher.headroom({"reading": reading}, now), 0)
        self.assertEqual(switcher.headroom({"reading": reading}, now + 2 * 86400), 100)

    def test_best_account_prefers_headroom_then_live_then_name(self):
        now = time.time()
        usage = {n: {"reading": make_reading(u)} for n, u in (("a", 50), ("b", 10), ("c", 10))}
        self.assertEqual(switcher.best_account(["a", "b", "c"], usage, None, now), "b")
        self.assertEqual(switcher.best_account(["a", "b", "c"], usage, "c", now), "c")
        self.assertEqual(switcher.best_account(["a", "d"], usage, "a", now), "d")  # no reading
        self.assertIsNone(switcher.best_account([], usage, None, now))

    def test_nothing_is_picked_when_every_account_is_at_its_limit(self):
        usage = {n: {"reading": make_reading(100)} for n in ("a", "b")}
        self.assertIsNone(switcher.best_account(["a", "b"], usage, "a", time.time()))


class SessionRecordingTests(QuotaBase):
    def test_a_reading_is_credited_to_whoever_is_live_at_exit(self):
        self.two_accounts()

        def run(args):
            self.set_live(make_auth("bob"))  # the login changed while the agent ran
            self.write_rollout(THREAD_IDS[1], 55)
            return 0

        self.patch(mock.patch.object(switcher, "run_codex", side_effect=run))

        session = switcher.switch_and_launch(self.paths, "a", [])

        self.assertEqual((session.owner, session.resume), ("b", ["resume", THREAD_IDS[1]]))
        self.assertEqual(list(self.usage()), ["b"])
        self.assertEqual(self.usage()["b"]["reading"]["windows"][0]["used"], 55)

    def test_an_unregistered_live_login_stores_nothing(self):
        self.two_accounts()

        def run(args):
            self.set_live(make_auth("mallory"))
            self.write_rollout(THREAD_IDS[1], 55)
            return 0

        self.patch(mock.patch.object(switcher, "run_codex", side_effect=run))

        session = switcher.switch_and_launch(self.paths, "a", [])

        self.assertIsNone(session.owner)
        self.assertEqual(self.usage(), {})
        self.assertFalse(self.paths.usage("codex").exists())

    def test_a_session_with_no_session_file_still_marks_the_account_used(self):
        self.two_accounts()
        self.patch(mock.patch.object(switcher, "run_codex", return_value=3))

        session = switcher.switch_and_launch(self.paths, "a", [])

        self.assertEqual((session.code, session.reading, session.resume), (3, None, []))
        self.assertTrue(self.usage()["a"]["last_used"])
        self.assertIsNone(self.usage()["a"]["reading"])

    def test_a_failing_quota_file_never_fails_the_session(self):
        self.two_accounts()
        self.patch(mock.patch.object(switcher, "run_codex", return_value=0))
        self.patch(mock.patch.object(switcher, "save_usage", side_effect=OSError("disk")))

        session = switcher.switch_and_launch(self.paths, "a", [])

        self.assertEqual(session.code, 0)
        self.assertIn("could not record usage", self.output.getvalue())


class AutoAccountTests(QuotaBase):
    def test_auto_is_off_by_default_and_toggled_by_the_command(self):
        self.assertFalse(switcher.auto_enabled(self.paths))
        self.assertEqual(switcher.main(["auto", "on"]), 0)
        self.assertTrue(switcher.auto_enabled(self.paths))
        self.assertEqual(switcher.main(["auto", "off"]), 0)
        self.assertFalse(switcher.auto_enabled(self.paths))

    def test_a_damaged_settings_file_means_off(self):
        for content in (b"{oops", b"[]", b'{"auto": "yes"}', b'{"auto": 1}'):
            self.paths.settings.write_bytes(content)
            self.assertFalse(switcher.auto_enabled(self.paths), content)

    def test_the_main_menu_toggles_it(self):
        self.answers("6", "6", "8")  # on, off, Exit
        self.assertEqual(switcher.main([]), 0)
        text = self.output.getvalue()
        self.assertLess(text.index("Auto account: off"), text.index("Auto account: on"))
        self.assertFalse(switcher.auto_enabled(self.paths))

    def test_auto_picks_the_account_with_the_most_headroom_without_a_menu(self):
        self.two_accounts()
        self.preset("a", make_reading(10))
        self.preset("b", make_reading(3))
        switcher.save_setting(self.paths, "auto", True)
        calls = self.fake_codex({"a": 5, "b": 5})
        ask = self.answers()

        self.assertEqual(switcher.main(["codex", "--x"]), 0)

        ask.assert_not_called()
        self.assertEqual(calls, [("b", ["--x"])])
        self.assertIn("Auto account: b (7d 3%)", self.output.getvalue())

    def test_an_account_without_a_reading_counts_as_free(self):
        self.two_accounts()
        self.preset("a", make_reading(10))
        switcher.save_setting(self.paths, "auto", True)
        calls = self.fake_codex({"a": 5, "b": 5})
        self.answers()
        switcher.main(["codex"])
        self.assertEqual(calls[0][0], "b")
        self.assertIn("no reading yet", self.output.getvalue())

    def test_when_every_account_is_at_its_limit_the_menu_opens_with_the_first_reset(self):
        self.two_accounts()
        soon, later = time.time() + 3600, time.time() + 7200
        self.preset("a", make_reading(100, resets=later))
        self.preset("b", make_reading(100, resets=soon))
        switcher.save_setting(self.paths, "auto", True)
        run = self.patch(mock.patch.object(switcher, "run_codex"))
        self.answers("4")  # Back

        self.assertEqual(switcher.main(["codex"]), 0)

        run.assert_not_called()
        self.assertIn(
            f"All Codex accounts are at their limit; first reset: b at {switcher.format_time(soon)}",
            self.output.getvalue(),
        )

    def test_the_picker_shows_each_accounts_quota_when_auto_is_off(self):
        self.two_accounts()
        self.preset("a", make_reading(10))
        run = self.patch(mock.patch.object(switcher, "run_codex", return_value=0))
        self.answers("2")

        switcher.main(["codex"])

        text = self.output.getvalue()
        self.assertRegex(text, r"1\. a  7d 10% \(resets ")
        self.assertIn("2. b  no reading yet", text)
        run.assert_called_once()


class LimitHandlingTests(QuotaBase):
    def test_without_auto_a_limit_prints_how_to_continue_and_stays_put(self):
        self.two_accounts()
        calls = self.fake_codex({"a": 100, "b": 1})
        self.answers("1")

        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual(calls, [("a", [])])
        self.assertRegex(
            self.output.getvalue(),
            rf"a hit its 7d limit \(resets .*\)\. Continue elsewhere: asw codex resume {THREAD_IDS[1]}",
        )

    def test_with_auto_it_switches_and_resumes_the_same_thread(self):
        self.two_accounts()
        self.preset("a", make_reading(10))
        self.preset("b", make_reading(50))
        switcher.save_setting(self.paths, "auto", True)
        calls = self.fake_codex({"a": 100, "b": 20})
        self.answers()

        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual(calls, [("a", []), ("b", ["resume", THREAD_IDS[1]])])
        self.assertIn("a hit its limit. Switching to b and resuming.", self.output.getvalue())
        self.assertEqual(switcher.live_codex_name(self.paths, switcher.load_accounts(self.paths)), "b")
        self.assertEqual(self.usage()["a"]["reading"]["reached"], True)
        self.assertEqual(self.usage()["b"]["reading"]["windows"][0]["used"], 20)

    def test_each_account_is_tried_once_and_then_it_stops(self):
        self.two_accounts()
        self.register("c", "carol")
        switcher.save_setting(self.paths, "auto", True)
        calls = self.fake_codex({"a": 100, "b": 100, "c": 100})
        self.answers()

        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual([name for name, _ in calls], ["a", "b", "c"])
        self.assertIn("No other account has headroom.", self.output.getvalue())

    def test_only_a_plain_start_is_continued_automatically(self):
        self.two_accounts()
        switcher.save_setting(self.paths, "auto", True)
        calls = self.fake_codex({"a": 100, "b": 1})
        self.answers()
        for args in (
            ["exec", "fix it"],
            ["e", "fix it"],
            ["-m", "x", "exec", "fix it"],
            ["--model=x"],
            ["fix the build"],
            ["resume", THREAD_IDS[9]],
            ["resume", "--last", "--x"],
        ):
            with self.subTest(args=args):
                calls.clear()
                self.fresh()
                self.set_live(make_auth("alice"))

                switcher.main(["codex", *args])

                self.assertEqual(calls, [("a", args)])
                text = self.output.getvalue()
                self.assertIn(f"Continue elsewhere: asw codex resume {THREAD_IDS[1]}", text)
                self.assertNotIn("Switching", text)

    def test_plain_resume_forms_are_continued_automatically(self):
        self.two_accounts()
        switcher.save_setting(self.paths, "auto", True)
        for args in ([], ["resume"], ["resume", "--last"], ["resume", "--all"]):
            with self.subTest(args=args):
                calls = self.fake_codex({"a": 100, "b": 1})
                self.set_live(make_auth("alice"))
                self.answers()
                self.fresh()

                switcher.main(["codex", *args])

                self.assertEqual([name for name, _ in calls], ["a", "b"])
                self.assertEqual(calls[1][1][0], "resume")
                self.assertIn("Switching to b and resuming.", self.output.getvalue())

    def test_a_session_below_its_limit_prints_no_limit_message(self):
        self.two_accounts()
        self.fake_codex({"a": 40, "b": 1})
        self.answers("1")
        switcher.main(["codex"])
        self.assertNotIn("hit", self.output.getvalue())


class AgyQuotaTests(QuotaBase, AgyBase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.register_agy("a", "alice")
        self.bob = self.register_agy("b", "bob")
        self.set_live_agy(self.alice)

    def test_usage_is_read_before_the_login_is_saved_back(self):
        rotated = make_agy("alice", "2")

        def usage():
            self.set_live_agy(rotated)  # `agy usage` refreshes the login it finds
            return make_reading(12)

        self.agy_usage.side_effect = usage
        self.patch(mock.patch.object(switcher, "run_agy", return_value=0))

        session = switcher.switch_and_launch_agy(self.paths, "a", [])

        self.assertEqual(self.saved("a"), rotated)
        self.assertEqual((session.owner, session.resume), ("a", ["-c"]))
        self.assertEqual(self.usage("agy")["a"]["reading"]["windows"][0]["used"], 12)

    def test_the_reading_goes_to_the_live_owner(self):
        def run(args):
            self.set_live_agy(self.bob)
            return 0

        self.patch(mock.patch.object(switcher, "run_agy", side_effect=run))
        self.agy_usage.return_value = make_reading(12)

        self.assertEqual(switcher.switch_and_launch_agy(self.paths, "a", []).owner, "b")
        self.assertEqual(list(self.usage("agy")), ["b"])

    def test_with_auto_a_limit_continues_the_last_conversation_elsewhere(self):
        self.preset("a", make_reading(10), agent="agy")
        self.preset("b", make_reading(50), agent="agy")
        switcher.save_setting(self.paths, "auto", True)
        calls = []

        def run(args):
            calls.append(args)
            return 0

        self.patch(mock.patch.object(switcher, "run_agy", side_effect=run))
        self.agy_usage.side_effect = [make_reading(100), make_reading(30)]
        self.answers()

        self.assertEqual(switcher.main(["agy"]), 0)

        self.assertEqual(calls, [[], ["-c"]])
        self.assertEqual(self.live_agy(), self.bob)
        self.assertIn("a hit its limit. Switching to b and resuming.", self.output.getvalue())

    def test_agy_with_a_prompt_or_flags_only_prints_the_hint(self):
        switcher.save_setting(self.paths, "auto", True)
        calls = []
        self.patch(
            mock.patch.object(switcher, "run_agy", side_effect=lambda args: calls.append(args) or 0)
        )
        self.agy_usage.return_value = make_reading(100)
        for args in (["-p", "hello"], ["--prompt", "hello"], ["-c", "--x"], ["fix it"]):
            with self.subTest(args=args):
                calls.clear()
                self.set_live_agy(self.alice)
                self.fresh()
                self.answers()

                switcher.main(["agy", *args])

                self.assertEqual(calls, [args])
                self.assertIn("Continue elsewhere: asw agy -c", self.output.getvalue())
                self.assertNotIn("Switching", self.output.getvalue())

    def test_agy_continue_forms_are_continued_automatically(self):
        switcher.save_setting(self.paths, "auto", True)
        self.patch(mock.patch.object(switcher, "run_agy", return_value=0))
        for args in (["-c"], ["--continue"]):
            with self.subTest(args=args):
                self.set_live_agy(self.alice)
                self.agy_usage.side_effect = [make_reading(100), make_reading(30)]
                self.fresh()
                self.answers()

                switcher.main(["agy", *args])

                self.assertIn("Switching to b and resuming.", self.output.getvalue())

    def test_usage_is_not_asked_without_a_readable_login(self):
        self.patch(mock.patch.object(switcher, "run_agy", return_value=0))
        for label, change in (
            ("no login", lambda: self.vault.pop(switcher.AGY_LIVE.lower())),
            ("unreadable", lambda: self.set_live_agy(switcher.Credential(b"DUMMY-junk", "u", 2))),
        ):
            with self.subTest(label):
                self.set_live_agy(self.alice)
                self.agy_usage.reset_mock()
                # The login goes missing or breaks while agy runs.
                self.patch(
                    mock.patch.object(
                        switcher, "run_agy", side_effect=lambda args, c=change: c() or 0
                    )
                )
                switcher.switch_and_launch_agy(self.paths, "a", [])
                self.agy_usage.assert_not_called()

    def test_without_auto_the_hint_names_the_agy_command(self):
        self.patch(mock.patch.object(switcher, "run_agy", return_value=0))
        self.agy_usage.return_value = make_reading(100)
        self.answers("1")

        switcher.main(["agy"])

        self.assertIn("Continue elsewhere: asw agy -c", self.output.getvalue())


class ListAndHelpTests(QuotaBase, AgyBase):
    def test_help_prints_usage_and_touches_nothing(self):
        prepare = self.patch(mock.patch.object(switcher, "prepare_data_dir"))
        for flag in ("-h", "--help"):
            self.assertEqual(switcher.main([flag]), 0)
        text = self.output.getvalue()
        self.assertIn("usage: asw [list | auto on|off", text)
        self.assertRegex(text, r"(?m)^  list ")
        self.assertRegex(text, r"(?m)^  auto on\|off ")
        prepare.assert_not_called()

    def test_unknown_or_malformed_commands_exit_2(self):
        for argv in (["bogus"], ["list", "x"], ["auto"], ["auto", "maybe"], ["auto", "on", "x"]):
            with self.subTest(argv=argv):
                self.assertEqual(switcher.main(argv), 2)

    def test_list_shows_both_agents_with_active_plan_quota_and_last_used(self):
        self.two_accounts()
        self.preset("a", make_reading(3, minutes=43200, plan="free"))
        switcher.register_agy_account(self.paths, "g", make_agy("alice"))
        stale = switcher.make_reading(None, [{"label": "5h", "used": 90, "resets_at": 1}], False)
        self.preset("g", stale, agent="agy")
        self.set_live_agy(make_agy("alice"))

        self.assertEqual(switcher.main(["list"]), 0)

        lines = self.output.getvalue().splitlines()
        self.assertIn("CODEX", lines)
        self.assertIn("ANTIGRAVITY", lines)
        row_a = next(line for line in lines if line.startswith("* a"))
        self.assertRegex(row_a, r"free  30d 3% \(resets \d{4}-\d\d-\d\d \d\d:\d\d\)  last used \d{4}-")
        self.assertIn("  b  no reading yet", next(line for line in lines if " b " in line) + " ")
        self.assertRegex(next(line for line in lines if " g" in line and "5h" in line), r"^\* g  5h reset")
        self.assertIn("Readings are from the end of each account's last session.", lines)
        self.assertIn("Auto account: off (asw auto on|off)", lines)

    def test_list_with_no_accounts_says_so(self):
        self.assertEqual(switcher.main(["list"]), 0)
        self.assertEqual(self.output.getvalue().count("no accounts yet"), 2)


class AgyUpdaterTests(Base):
    def row(self, **overrides) -> dict:
        exe = Path(os.environ["LOCALAPPDATA"], "agy", "bin", "agy.exe")
        row = {
            "Name": "agy.exe",
            "ProcessId": 4,
            "ExecutablePath": str(exe),
            "CommandLine": f'"{exe}" --bg-updater --app_data_dir=antigravity-cli --gemini_dir=.gemini',
        }
        return {**row, **overrides}

    def test_only_agys_own_updater_is_exempt(self):
        local = os.environ["LOCALAPPDATA"]
        cases = {
            "other folder": self.row(ExecutablePath=r"C:\x\agy.exe"),
            "look-alike folder": self.row(ExecutablePath=str(Path(local, "agy-x", "agy.exe"))),
            "dot-dot escape": self.row(ExecutablePath=str(Path(local, "agy", "..", "x", "agy.exe"))),
            "flag not first": self.row(CommandLine="agy.exe -c --bg-updater"),
            "no arguments": self.row(CommandLine="agy.exe"),
            "no command line": self.row(CommandLine=None),
            "no path": self.row(ExecutablePath=None),
            "another program": self.row(Name="Antigravity.exe"),
        }
        self.assertTrue(switcher.is_agy_updater(self.row()))
        for label, row in cases.items():
            with self.subTest(label):
                self.assertFalse(switcher.is_agy_updater(row))

    def test_the_updater_does_not_block_a_switch_but_a_real_agy_does(self):
        self.processes.return_value = [self.row()]
        self.patch(mock.patch.object(switcher.time, "sleep"))
        switcher.ensure_antigravity_not_running()

        self.processes.return_value = [self.row(), {"Name": "agy.exe", "ProcessId": 9}]
        with self.assertRaises(switcher.SwitchError) as caught:
            switcher.ensure_antigravity_not_running()
        self.assertIn("PID 9", str(caught.exception))
        self.assertNotIn("PID 4", str(caught.exception))


class NoNetworkTests(unittest.TestCase):
    def test_the_switcher_imports_no_network_module(self):
        tree = ast.parse(Path(switcher.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        banned = {"urllib", "http", "socket", "ssl", "requests", "httpx", "ftplib", "smtplib"}
        self.assertEqual(imported & banned, set())


BRIEF_HEAD = "<!-- asw tune start: brief -->"


class TuneBlockTests(unittest.TestCase):
    def test_inserting_then_removing_restores_the_text_exactly(self):
        for text in ("abc\n", "abc\r\n", "a\n\nb\n", "abc\n\n", "# notes\r\n\r\nmore\r\n"):
            with self.subTest(text=text):
                added = switcher.edit_tune_block(text, ["brief"])
                self.assertTrue(added.startswith(text))
                self.assertEqual(switcher.tune_keys_in(added), ["brief"])
                self.assertEqual(switcher.edit_tune_block(added, []), text)

    def test_the_block_uses_the_files_own_line_endings(self):
        added = switcher.edit_tune_block("abc\r\n", ["brief"])
        self.assertEqual(added.count("\n"), added.count("\r\n"))
        self.assertNotIn("\r", switcher.edit_tune_block("abc\n", ["brief"]))

    def test_a_file_without_a_final_newline_gets_one(self):
        added = switcher.edit_tune_block("abc", ["brief"])
        self.assertTrue(added.startswith("abc\n\n" + BRIEF_HEAD))
        self.assertEqual(switcher.edit_tune_block(added, []), "abc\n")

    def test_an_empty_file_holds_only_the_block_and_removal_leaves_nothing(self):
        for text in ("", "  \n\n"):
            added = switcher.edit_tune_block(text, ["brief"])
            self.assertTrue(added.startswith(BRIEF_HEAD))
            self.assertEqual(switcher.edit_tune_block(added, []), "")

    def test_changing_the_items_replaces_the_block_in_place(self):
        text = "before\n\n" + switcher.tune_block(["brief"]) + "\nafter\n"
        new = switcher.edit_tune_block(text, ["brief", "terse"])
        self.assertTrue(new.startswith("before\n\n<!-- asw tune start: brief, terse -->"))
        self.assertTrue(new.endswith("<!-- asw tune end -->\n\nafter\n"))
        self.assertEqual(new.count("asw tune start"), 1)
        self.assertEqual(switcher.tune_keys_in(new), ["brief", "terse"])
        terse_only = switcher.edit_tune_block(new, ["terse"])
        self.assertNotIn("HANDOFF", terse_only)
        self.assertIn("Terse style", terse_only)

    def test_the_block_text_is_the_agreed_one(self):
        lines = switcher.tune_block(["brief", "terse"]).splitlines()
        self.assertEqual(lines[0], "<!-- asw tune start: brief, terse -->")
        self.assertEqual(lines[-1], "<!-- asw tune end -->")
        self.assertEqual(len(lines), 7)
        self.assertIn("Keep HANDOFF.md in the project root current at each milestone", lines[4])
        self.assertTrue(lines[5].startswith("- Terse style:"))
        self.assertNotIn("Terse style", switcher.tune_block(["brief"]))

    def test_unbalanced_or_duplicate_markers_refuse(self):
        start, end = switcher.tune_block(["brief"]).splitlines()[0], switcher.TUNE_END
        for label, text in {
            "start only": f"{start}\nx\n",
            "end only": f"x\n{end}\n",
            "two blocks": switcher.tune_block(["brief"]) * 2,
            "end first": f"{end}\n{start}\n",
        }.items():
            for keys in (["brief"], []):
                with self.subTest(label, keys=keys):
                    with self.assertRaises(switcher.SwitchError):
                        switcher.edit_tune_block(text, keys)


class CodexInstructionsTests(Base):
    def block_file(self, name="AGENTS.md") -> Path:
        return self.paths.codex_home / name

    def test_a_missing_file_is_created_and_removed_again(self):
        switcher.apply_codex_tune(self.paths, ["brief"])
        self.assertEqual(switcher.codex_tune_keys(self.paths), ["brief"])
        self.assertTrue(self.block_file().read_text().startswith(BRIEF_HEAD))

        switcher.apply_codex_tune(self.paths, [])

        self.assertFalse(self.block_file().exists())

    def test_the_override_wins_only_when_it_has_content(self):
        override = self.block_file("AGENTS.override.md")
        override.write_text("  \n")
        self.assertEqual(self.paths.codex_instructions, self.block_file())
        override.write_text("my override\n")
        self.assertEqual(self.paths.codex_instructions, override)

        switcher.apply_codex_tune(self.paths, ["brief"])

        self.assertIn(BRIEF_HEAD, override.read_text())
        self.assertFalse(self.block_file().exists())

    def test_user_text_bom_and_line_endings_survive_a_round_trip(self):
        bom = b"\xef\xbb\xbf"
        for label, raw in {
            "lf": b"# mine\n\nrule one\n",
            "crlf": b"# mine\r\n\r\nrule one\r\n",
            "bom": bom + b"# mine\r\nrule one\r\n",
        }.items():
            with self.subTest(label):
                self.block_file().write_bytes(raw)
                switcher.apply_codex_tune(self.paths, ["brief", "terse"])
                added = self.block_file().read_bytes()
                self.assertTrue(added.startswith(raw))
                self.assertEqual(added.startswith(bom), raw.startswith(bom))
                if b"\r\n" in raw:
                    self.assertEqual(added.count(b"\n"), added.count(b"\r\n"))

                switcher.apply_codex_tune(self.paths, [])

                self.assertEqual(self.block_file().read_bytes(), raw)

    def test_the_first_edit_is_backed_up_and_the_backup_is_kept(self):
        self.block_file().write_bytes(b"original\n")
        switcher.apply_codex_tune(self.paths, ["brief"])
        switcher.apply_codex_tune(self.paths, ["brief", "terse"])
        self.assertEqual((self.paths.data / "AGENTS.md.bak").read_bytes(), b"original\n")

    def test_malformed_markers_and_odd_files_change_nothing(self):
        broken = b"x\n" + switcher.tune_block(["brief"]).encode() * 2
        self.block_file().write_bytes(broken)
        with self.assertRaises(switcher.SwitchError):
            switcher.apply_codex_tune(self.paths, ["terse"])
        self.assertEqual(self.block_file().read_bytes(), broken)

        self.block_file().write_bytes(b"\xff\xfe not utf8")
        with self.assertRaisesRegex(switcher.SwitchError, "not UTF-8"):
            switcher.apply_codex_tune(self.paths, ["brief"])
        self.assertEqual(self.block_file().read_bytes(), b"\xff\xfe not utf8")

    def test_resume_gets_the_handoff_prompt_only_with_the_brief_rules_on(self):
        thread = THREAD_IDS[1]
        self.assertEqual(switcher.codex_resume_args(self.paths, thread), ["resume", thread])
        switcher.apply_codex_tune(self.paths, ["terse"])
        self.assertEqual(len(switcher.codex_resume_args(self.paths, thread)), 2)
        switcher.apply_codex_tune(self.paths, ["brief"])
        self.assertEqual(
            switcher.codex_resume_args(self.paths, thread),
            ["resume", thread, switcher.RESUME_PROMPT],
        )
        self.block_file().write_text("x\n" + switcher.tune_block(["brief"]) * 2)
        self.assertEqual(len(switcher.codex_resume_args(self.paths, thread)), 2)


class AgyPluginTests(Base):
    def test_the_plugin_folder_holds_a_manifest_and_the_block(self):
        folder = self.paths.agy_tune_dir
        self.assertTrue(folder.is_relative_to(self.root))
        self.assertEqual(folder.parts[-3:], ("config", "plugins", "asw-tune"))

        switcher.apply_agy_tune(self.paths, ["brief", "terse"])

        self.assertEqual(json.loads((folder / "plugin.json").read_text()), {"name": "asw-tune"})
        rules = (folder / "rules" / "AGENTS.md").read_text()
        self.assertEqual(rules, switcher.tune_block(["brief", "terse"]))
        self.assertEqual(switcher.agy_tune_keys(self.paths), ["brief", "terse"])

        switcher.apply_agy_tune(self.paths, ["terse"])
        self.assertEqual(switcher.agy_tune_keys(self.paths), ["terse"])

        switcher.apply_agy_tune(self.paths, [])
        self.assertFalse(folder.exists())

    def test_removal_refuses_when_the_folder_holds_anything_else(self):
        switcher.apply_agy_tune(self.paths, ["brief"])
        for extra in (
            self.paths.agy_tune_dir / "notes.txt",
            self.paths.agy_tune_dir / "rules" / "other.md",
        ):
            with self.subTest(extra=extra.name):
                extra.write_text("mine")
                with self.assertRaisesRegex(switcher.SwitchError, "not removing"):
                    switcher.apply_agy_tune(self.paths, [])
                self.assertEqual(extra.read_text(), "mine")
                self.assertTrue((self.paths.agy_tune_dir / "plugin.json").exists())
                extra.unlink()

    def test_removing_a_folder_that_is_not_there_is_fine(self):
        switcher.apply_agy_tune(self.paths, [])
        self.assertEqual(switcher.agy_tune_keys(self.paths), [])


def toml_state(paths) -> str:
    _, text, doc = switcher.read_config(paths)
    return switcher.status_line_state(text, doc)


class StatusLineTests(Base):
    def config(self, text: str | bytes) -> None:
        self.paths.config.write_bytes(text.encode() if isinstance(text, str) else text)

    def test_a_missing_config_gets_a_marked_tui_table_and_loses_it_again(self):
        switcher.set_status_line(self.paths, True)
        doc = tomllib.loads(self.paths.config.read_text())
        self.assertEqual(doc, {"tui": {"status_line": switcher.STATUS_FIELDS}})
        self.assertIn("# added by asw tune", self.paths.config.read_text())
        self.assertEqual(toml_state(self.paths), "on")

        switcher.set_status_line(self.paths, False)

        self.assertEqual(tomllib.loads(self.paths.config.read_text()), {})
        self.assertEqual(toml_state(self.paths), "off")

    def test_round_trips_keep_comments_and_everything_else(self):
        cases = {
            "no tui table": CONFIG_FIXTURE,
            "no trailing newline": 'model = "x"  # keep me',
            "tui table first": '# top\n[tui]\ntheme = "dark"  # mine\n\n[p.x]\ntrust = "t"\n',
            "tui table last": 'model = "x"\n\n[tui]\ntheme = "dark"\n',
            "only a subtable": "[tui.notifications]\nx = 1\n",
            "crlf": 'model = "x"\r\n\r\n[tui]\r\ntheme = "dark"\r\n',
            "bom": '﻿model = "x"\r\n',
        }
        for label, text in cases.items():
            with self.subTest(label):
                raw = text.encode("utf-8")
                self.config(raw)
                before = tomllib.loads(raw.decode("utf-8-sig"))

                switcher.set_status_line(self.paths, True)

                added = self.paths.config.read_bytes()
                self.assertEqual(added.startswith(b"\xef\xbb\xbf"), raw.startswith(b"\xef\xbb\xbf"))
                after = tomllib.loads(added.decode("utf-8-sig"))
                self.assertEqual(after["tui"]["status_line"], switcher.STATUS_FIELDS)
                after["tui"].pop("status_line")
                if not after["tui"]:
                    del after["tui"]
                self.assertEqual(after, before)  # the only difference is the one key
                if b"\r\n" in raw:
                    self.assertEqual(added.count(b"\n"), added.count(b"\r\n"))

                switcher.set_status_line(self.paths, False)

                restored = self.paths.config.read_bytes()
                self.assertEqual(tomllib.loads(restored.decode("utf-8-sig")), before, label)
                if raw.endswith(b"\n"):
                    self.assertEqual(restored, raw, label)

    def test_a_user_owned_status_line_is_never_touched(self):
        same_value = f"[tui]\nstatus_line = {json.dumps(switcher.STATUS_FIELDS)}\n"
        for text in (
            '[tui]\nstatus_line = ["model"]\n',
            'tui.status_line = ["model"]\n',
            same_value,  # the same value without the mark is still the user's
            '[tui]\nstatus_line = ["model"] # added by asw tune\n',  # a mark on another line
        ):
            with self.subTest(text=text):
                self.config(text)
                self.assertEqual(toml_state(self.paths), "user")
                for on in (True, False):
                    with self.assertRaisesRegex(switcher.SwitchError, "set by you"):
                        switcher.set_status_line(self.paths, on)
                self.assertEqual(self.paths.config.read_text(), text)

    def test_unsafe_configs_are_refused_and_left_alone(self):
        for label, text in {
            "inline tui": "tui = { theme = 'x' }\n",
            "tui is not a table": "tui = 5\n",
            "not toml": "[tui\n",
        }.items():
            with self.subTest(label):
                self.config(text)
                with self.assertRaises(switcher.SwitchError):
                    switcher.set_status_line(self.paths, True)
                self.assertEqual(self.paths.config.read_text(), text)

    def test_setting_twice_or_clearing_when_off_changes_nothing(self):
        self.config('model = "x"\n')
        switcher.set_status_line(self.paths, False)
        self.assertEqual(self.paths.config.read_text(), 'model = "x"\n')
        switcher.set_status_line(self.paths, True)
        once = self.paths.config.read_bytes()
        switcher.set_status_line(self.paths, True)
        self.assertEqual(self.paths.config.read_bytes(), once)

    def test_the_first_edit_is_backed_up(self):
        self.config('model = "x"\n')
        switcher.set_status_line(self.paths, True)
        self.assertEqual((self.paths.data / "config.toml.bak").read_bytes(), b'model = "x"\n')

    def test_the_status_line_fields_are_the_verified_ids(self):
        self.assertEqual(
            switcher.STATUS_FIELDS,
            ["model-with-reasoning", "context-remaining", "five-hour-limit", "weekly-limit"],
        )


class SettingsAndModelTests(Base):
    def test_a_setting_change_keeps_the_others(self):
        switcher.save_setting(self.paths, "auto", True)
        switcher.save_setting(self.paths, "agy_model", "gemini-4-hydrogen-high")
        switcher.save_setting(self.paths, "tuned_at", "2026-12-09T10:00:00")
        switcher.save_setting(self.paths, "auto", False)

        self.assertEqual(
            json.loads(self.paths.settings.read_text()),
            {
                "version": 1,
                "auto": False,
                "agy_model": "gemini-4-hydrogen-high",
                "tuned_at": "2026-12-09T10:00:00",
            },
        )
        switcher.save_setting(self.paths, "agy_model", None)
        self.assertNotIn("agy_model", switcher.load_settings(self.paths))
        self.assertIs(switcher.auto_enabled(self.paths), False)

    def test_a_damaged_settings_file_is_replaced_by_the_next_save(self):
        self.paths.settings.write_text("{oops")
        switcher.save_setting(self.paths, "auto", True)
        self.assertTrue(switcher.auto_enabled(self.paths))

    def test_only_valid_model_names_are_used(self):
        for value in ("--evil", "a b", "", 5, ["x"], "x" * 90, "-m"):
            with self.subTest(value=value):
                self.paths.settings.write_text(json.dumps({"agy_model": value}))
                self.assertIsNone(switcher.agy_model(self.paths))
                self.assertEqual(switcher.with_model(self.paths, ["-c"]), ["-c"])

    def test_the_model_is_added_unless_the_user_chose_one(self):
        switcher.save_setting(self.paths, "agy_model", "gemini-4-hydrogen-high")
        slug = ["--model", "gemini-4-hydrogen-high"]
        self.assertEqual(switcher.with_model(self.paths, []), slug)
        self.assertEqual(switcher.with_model(self.paths, ["-c"]), slug + ["-c"])  # before theirs
        for args in (["--model", "other"], ["--model=other", "-c"], ["-m", "other"], ["-c", "-m=x"]):
            self.assertEqual(switcher.with_model(self.paths, args), args)

    def test_models_are_read_from_agy_models_output(self):
        text = (
            "Fetching available models...\n"
            "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
            "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
            "no tab here\n"
            "--bad\tinjected\n"
        )
        self.assertEqual(
            switcher.parse_agy_models(text),
            [
                ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
                ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
            ],
        )
        with mock.patch.object(switcher, "command_output", return_value=text) as run:
            self.assertEqual(len(switcher.agy_models()), 2)
        self.assertEqual(run.call_args.args[0][-1:], ["models"])
        for output in (None, "Fetching available models...\n"):
            with mock.patch.object(switcher, "command_output", return_value=output):
                self.assertIsNone(switcher.agy_models())


class AgyModelLaunchTests(QuotaBase, AgyBase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.register_agy("a", "alice")
        self.bob = self.register_agy("b", "bob")
        self.set_live_agy(self.alice)
        switcher.save_setting(self.paths, "agy_model", "gemini-4-hydrogen-high")
        self.calls = []

        def run(args):
            self.calls.append(args)
            return 0

        self.patch(mock.patch.object(switcher, "run_agy", side_effect=run))

    def test_the_model_is_appended_at_launch(self):
        self.answers("1")
        switcher.main(["agy", "-p", "hi"])
        self.assertEqual(self.calls, [["--model", "gemini-4-hydrogen-high", "-p", "hi"]])

    def test_a_model_in_the_users_args_wins(self):
        self.answers("1")
        for args in (["--model", "mine"], ["--model=mine"], ["-m", "mine"], ["-m=mine"]):
            self.calls.clear()
            self.answers("1")
            switcher.main(["agy", *args])
            self.assertEqual(self.calls, [args])

    def test_plain_form_is_judged_on_the_original_args_and_the_resume_passes_the_model(self):
        switcher.save_setting(self.paths, "auto", True)
        self.agy_usage.side_effect = [make_reading(100), make_reading(30)]
        self.answers()

        switcher.main(["agy", "-c"])

        slug = ["--model", "gemini-4-hydrogen-high"]
        self.assertEqual(self.calls, [slug + ["-c"], slug + ["-c"]])  # switched and resumed
        self.assertIn("Switching to b and resuming.", self.output.getvalue())

    def test_a_started_form_with_a_model_flag_still_only_prints_the_hint(self):
        switcher.save_setting(self.paths, "auto", True)
        self.agy_usage.return_value = make_reading(100)
        self.answers()
        switcher.main(["agy", "--model", "mine"])
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Continue elsewhere: asw agy -c", self.output.getvalue())

    def test_signing_in_never_gets_the_model(self):
        self.patch(mock.patch.object(switcher, "ensure_antigravity_not_running"))
        self.vault.pop(switcher.AGY_LIVE.lower())
        with self.assertRaises(switcher.SwitchError):
            switcher.add_agy_account(self.paths)  # no login appears, so it stops
        self.assertEqual(self.calls, [[]])


def write_token_session(paths, thread, events, modified):
    folder = paths.codex_home / "sessions" / "2026" / "12" / "09"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-12-09T10-00-00-{thread}.jsonl"
    lines = []
    for event in events:
        if event is None:
            info = None
        else:
            usage = dict(zip(switcher.TOKEN_FIELDS, event))
            info = {"total_token_usage": usage, "last_token_usage": {}}
        body = {"type": "token_count", "info": info, "rate_limits": None}
        lines.append(json.dumps({"type": "event_msg", "payload": body}))
        lines.append(json.dumps({"type": "response_item", "payload": {"text": "token_count"}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(path, (modified, modified))


class TokenReportTests(Base):
    def test_averages_are_split_at_the_last_change(self):
        now = time.time()
        tuned = now - 1000
        newer = [(100, 50, 10, 5), (250, 150, 30, 10), (400, 300, 60, 20)]
        write_token_session(self.paths, THREAD_IDS[1], newer, now)
        older = [None, (100, 20, 10, 0), (200, 100, 20, 0)]
        write_token_session(self.paths, THREAD_IDS[2], older, tuned - 500)
        write_token_session(self.paths, THREAD_IDS[3], [None, None], now)  # no usage info

        since, before = switcher.codex_token_report(self.paths, tuned)

        self.assertEqual(since["label"], "since last change")
        self.assertEqual((since["sessions"], since["requests"]), (1, 3))
        self.assertEqual((since["input_tokens"], since["cached_input_tokens"]), (133, 100))
        self.assertEqual((since["output_tokens"], since["reasoning_output_tokens"]), (20, 6))
        self.assertEqual(before["label"], "before last change")
        self.assertEqual(
            (before["sessions"], before["requests"], before["input_tokens"]), (1, 2, 100)
        )

    def test_without_a_change_everything_is_one_group(self):
        write_token_session(self.paths, THREAD_IDS[1], [(90, 0, 9, 3)], time.time())
        report = switcher.codex_token_report(self.paths, None)
        self.assertEqual([group["label"] for group in report], ["all"])
        self.assertEqual(report[0]["input_tokens"], 90)

    def test_only_the_newest_twenty_sessions_count(self):
        now = time.time()
        for number in range(25):
            write_token_session(self.paths, THREAD_IDS[number], [(10, 0, 1, 0)], now - number)
        self.assertEqual(switcher.codex_token_report(self.paths, None)[0]["sessions"], 20)

    def test_the_report_says_it_is_not_a_benchmark_and_handles_no_data(self):
        lines = switcher.token_report_lines([])
        self.assertIn("different tasks, not a benchmark", lines[0])
        self.assertIn("no Codex session", lines[1])
        write_token_session(self.paths, THREAD_IDS[1], [(12345, 1000, 99, 7)], time.time())
        report = switcher.codex_token_report(self.paths, None)
        text = "\n".join(switcher.token_report_lines(report))
        self.assertIn("input 12,345 (cached 1,000), output 99, reasoning 7", text)


class TuneMenuTests(Base):
    def setUp(self) -> None:
        super().setUp()
        switcher.cred_write(switcher.AGY_LIVE, make_agy("alice"))  # `agy models` needs a login

    def run_tune(self, *answers: str) -> str:
        self.answers(*answers)
        self.assertEqual(switcher.main(["tune"]), 0)
        return self.output.getvalue()

    def test_a_change_is_shown_first_and_written_only_after_yes(self):
        text = self.run_tune("1", "y", "1", "n", "6")  # brief on, then try to turn it off: no

        self.assertLess(text.index("This block will be written"), text.index("Done."))
        self.assertIn(BRIEF_HEAD, text)
        self.assertIn("Brief answers + HANDOFF.md: on", text)
        self.assertIn("This block will be removed", text)
        self.assertEqual(switcher.codex_tune_keys(self.paths), ["brief"])
        self.assertEqual(switcher.agy_tune_keys(self.paths), ["brief"])
        self.assertIn("tuned_at", switcher.load_settings(self.paths))

    def test_no_means_nothing_is_written(self):
        self.run_tune("1", "n", "6")
        self.assertFalse(self.paths.codex_instructions.exists())
        self.assertFalse(self.paths.agy_tune_dir.exists())
        self.assertNotIn("tuned_at", switcher.load_settings(self.paths))

    def test_turning_one_item_off_rewrites_the_block_with_the_other(self):
        switcher.apply_codex_tune(self.paths, ["brief", "terse"])
        switcher.apply_agy_tune(self.paths, ["brief", "terse"])
        switcher.apply_copilot_tune(self.paths, ["brief", "terse"])
        switcher.apply_opencode_tune(self.paths, ["brief", "terse"])

        text = self.run_tune("2", "y", "6")  # terse off

        self.assertIn("This block will be written", text)
        self.assertEqual(switcher.codex_tune_keys(self.paths), ["brief"])
        self.assertEqual(switcher.agy_tune_keys(self.paths), ["brief"])

    def test_removing_the_last_item_deletes_the_block_and_the_plugin(self):
        switcher.apply_codex_tune(self.paths, ["terse"])
        switcher.apply_agy_tune(self.paths, ["terse"])
        switcher.apply_copilot_tune(self.paths, ["terse"])
        switcher.apply_opencode_tune(self.paths, ["terse"])
        text = self.run_tune("2", "y", "6")
        self.assertIn("This block will be removed", text)
        self.assertFalse(self.paths.codex_instructions.exists())
        self.assertFalse(self.paths.agy_tune_dir.exists())

    def test_an_agent_that_is_not_installed_is_skipped_and_reported(self):
        missing = switcher.SwitchError("Antigravity CLI not found")
        with mock.patch.object(switcher, "agy_command", side_effect=missing):
            text = self.run_tune("1", "y", "6")
        self.assertIn("Antigravity: not found, skipped.", text)
        self.assertEqual(switcher.codex_tune_keys(self.paths), ["brief"])
        self.assertFalse(self.paths.agy_tune_dir.exists())

    def test_with_no_agent_installed_nothing_is_changed(self):
        missing = switcher.SwitchError("not found")
        for name in ("codex_command", "agy_command", "copilot_command", "opencode_command"):
            self.patch(mock.patch.object(switcher, name, side_effect=missing))
        text = self.run_tune("1", "6")
        self.assertIn("No supported agent was found", text)
        self.assertIn("Codex status line: Codex not found", text)

    def test_the_status_line_item_adds_and_removes_with_confirmation(self):
        text = self.run_tune("3", "y", "3", "y", "6")
        self.assertIn("This line will be added under [tui]", text)
        self.assertIn("This line will be removed", text)
        self.assertIn("Antigravity has no status line setting", text)
        self.assertEqual(toml_state(self.paths), "off")

    def test_a_status_line_set_by_the_user_is_shown_and_not_toggleable(self):
        mine = '[tui]\nstatus_line = ["model"]\n'
        self.paths.config.write_text(mine)
        text = self.run_tune("3", "6")
        self.assertIn("Codex status line: set by you", text)
        self.assertIn("asw does not change it", text)
        self.assertEqual(self.paths.config.read_text(), mine)

    def test_the_model_item_lists_the_live_models_and_stores_the_slug(self):
        models = [("gemini-4-hydrogen-high", "High"), ("gemini-4-hydrogen-low", "Low")]
        with mock.patch.object(switcher, "agy_models", return_value=models):
            text = self.run_tune("4", "2", "y", "6")
        self.assertIn("gemini-4-hydrogen-high  High", text)
        self.assertEqual(switcher.agy_model(self.paths), "gemini-4-hydrogen-low")
        self.assertIn("Antigravity model: gemini-4-hydrogen-low", text)

    def test_the_model_item_can_clear_it_and_survives_a_failing_agy(self):
        switcher.save_setting(self.paths, "agy_model", "gemini-4-hydrogen-low")
        models = [("gemini-4-hydrogen-high", "High")]
        with mock.patch.object(switcher, "agy_models", return_value=models):
            self.run_tune("4", "2", "y", "6")  # 1 = the model, 2 = Not set
        self.assertIsNone(switcher.agy_model(self.paths))

        self.output.truncate(0)
        self.output.seek(0)
        with mock.patch.object(switcher, "agy_models", return_value=None):
            text = self.run_tune("4", "6")
        self.assertIn("Could not read `agy models`", text)

    def test_the_token_report_is_one_of_the_items(self):
        text = self.run_tune("5", "6")
        self.assertIn("different tasks, not a benchmark", text)

    def test_a_locked_agent_gives_an_error_and_the_menu_goes_on(self):
        with switcher.single_instance(self.paths, "codex"):
            text = self.run_tune("1", "y", "6")
        self.assertIn("Error: another switcher is running for codex", text)
        self.assertFalse(self.paths.codex_instructions.exists())

    def test_tune_is_also_in_the_main_menu(self):
        self.answers("7", "6", "8")  # Tune, Back, Exit
        self.assertEqual(switcher.main([]), 0)
        self.assertIn("7. Tune\n8. Exit", self.output.getvalue())
        self.assertIn("TUNE", self.output.getvalue())


class VersionAndHelpTests(Base):
    def test_version_prints_the_number_and_touches_nothing(self):
        prepare = self.patch(mock.patch.object(switcher, "prepare_data_dir"))
        self.assertEqual(switcher.main(["--version"]), 0)
        self.assertEqual(self.output.getvalue(), f"asw {switcher.__version__}\n")
        self.assertEqual(switcher.__version__, "0.2.0")
        prepare.assert_not_called()

    def test_help_lists_every_command(self):
        self.assertEqual(switcher.main(["--help"]), 0)
        text = self.output.getvalue()
        usage = "usage: asw [list | auto on|off | tune | doctor | codex [args...] | agy"
        self.assertIn(usage, text)
        self.assertIn("| --version]", text)
        for command in ("list", "auto on|off", "tune", "doctor"):
            self.assertRegex(text, rf"(?m)^  {re.escape(command)} ")

    def test_tune_and_doctor_take_no_arguments(self):
        for argv in (["tune", "x"], ["doctor", "x"]):
            self.assertEqual(switcher.main(argv), 2)


class DoctorTests(AgyBase):
    def versions(self, text="1.2.3\n"):
        return self.patch(mock.patch.object(switcher, "command_output", return_value=text))

    def test_every_check_prints_one_line_and_never_a_token(self):
        self.versions()
        self.register("a", "alice")
        self.set_live(make_auth("alice"))
        self.assertEqual(switcher.main(["doctor"]), 0)
        text = self.output.getvalue()
        lines = [line for line in text.splitlines() if line.startswith(("ok", "warn"))]
        self.assertEqual(len(lines), len(switcher.DOCTOR_CHECKS))
        self.assertNotIn("DUMMY", text)

    def test_python_check(self):
        self.assertEqual(switcher.check_python(self.paths)[0], "ok")
        with mock.patch.object(switcher.sys, "version_info", (3, 10, 0)):
            self.assertEqual(switcher.check_python(self.paths)[0], "warn")

    def test_codex_found_with_a_version_and_the_store_setting(self):
        self.versions("codex-cli 0.174.0\n")
        status, text = switcher.check_codex(self.paths)
        self.assertEqual(status, "ok")
        self.assertIn("0.174.0", text)
        self.assertIn("not set yet", text)

        self.paths.config.write_text('cli_auth_credentials_store = "file"\n')
        self.assertIn("is file", switcher.check_codex(self.paths)[1])

        keyring = 'cli_auth_credentials_store = "keyring"\n'
        self.paths.config.write_text(keyring)
        status, text = switcher.check_codex(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("Fix:", text)
        self.assertEqual(self.paths.config.read_text(), keyring)  # never edited

    def test_codex_missing_is_a_warning_with_the_fix(self):
        missing = switcher.SwitchError("Codex CLI not found; install it")
        with mock.patch.object(switcher, "codex_command", side_effect=missing):
            status, text = switcher.check_codex(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("install it", text)

    def test_agy_model_is_validated_against_agy_models(self):
        self.versions("1.5.27\n")
        self.set_live_agy(make_agy("alice"))
        self.assertIn("model not set", switcher.check_agy(self.paths)[1])
        switcher.save_setting(self.paths, "agy_model", "gemini-4-hydrogen-high")
        offered = [("gemini-4-hydrogen-high", "H")]
        with mock.patch.object(switcher, "agy_models", return_value=offered):
            self.assertEqual(switcher.check_agy(self.paths)[0], "ok")
        with mock.patch.object(switcher, "agy_models", return_value=[("other", "O")]):
            status, text = switcher.check_agy(self.paths)
            self.assertEqual(status, "warn")
            self.assertIn("no longer offered", text)
            self.assertIn("asw tune", text)
        with mock.patch.object(switcher, "agy_models", return_value=None):
            status, text = switcher.check_agy(self.paths)
            self.assertEqual(status, "warn")
            self.assertIn("could not read `agy models`", text)
            self.assertIn("asw tune", text)
        self.paths.settings.write_text(json.dumps({"agy_model": "--evil"}))
        self.assertEqual(switcher.check_agy(self.paths)[0], "warn")

    def test_agy_models_is_not_asked_when_no_model_is_saved(self):
        self.versions()
        with mock.patch.object(switcher, "agy_models") as ask:
            switcher.check_agy(self.paths)
        ask.assert_not_called()

    def test_data_folder_and_leftover_logins(self):
        self.assertEqual(switcher.check_data(self.paths)[0], "ok")
        self.assertEqual(switcher.check_spares(self.paths)[0], "ok")
        (self.paths.auth_dir / "_orphaned-1.json").write_bytes(b"DUMMY-secret")
        switcher.cred_write(switcher.AGY_PENDING, make_agy("alice"))
        status, text = switcher.check_spares(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("_orphaned-1.json", text)
        self.assertIn("asw agy", text)
        self.assertNotIn("DUMMY", text)

    def test_another_running_asw_is_reported_without_taking_over(self):
        self.assertEqual(switcher.check_running(self.paths)[0], "ok")
        with switcher.single_instance(self.paths, "agy"):
            status, text = switcher.check_running(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("agy", text)
        self.assertEqual(switcher.check_running(self.paths)[0], "ok")

    def test_tune_state_is_summarised(self):
        switcher.apply_codex_tune(self.paths, ["brief"])
        text = switcher.check_tune(self.paths)[1]
        self.assertIn("brief", text)
        self.assertIn("status line off", text)
        self.assertIn("agy model not set", text)

    def test_checks_can_be_injected(self):
        checks = (lambda paths: ("warn", "x"), lambda paths: ("ok", "y"))
        self.assertEqual(switcher.doctor(self.paths, checks), 0)
        self.assertIn("warn x\nok   y\n", self.output.getvalue())


class InactiveInstructionFileTests(Base):
    """Codex reads AGENTS.override.md instead of AGENTS.md once it has content."""

    def setUp(self) -> None:
        super().setUp()
        self.main_file = self.paths.codex_home / "AGENTS.md"
        self.override = self.paths.codex_home / "AGENTS.override.md"

    def test_the_block_is_stripped_from_the_file_codex_does_not_read(self):
        mine = b"my rules\n"
        self.main_file.write_bytes(mine + b"\n" + switcher.tune_block(["brief"]).encode())
        self.override.write_bytes(b"override rules\n")

        switcher.apply_codex_tune(self.paths, ["terse"])

        self.assertEqual(self.main_file.read_bytes(), mine)
        self.assertEqual(switcher.tune_keys_in(self.override.read_text()), ["terse"])
        self.assertTrue(self.override.read_text().startswith("override rules\n"))

    def test_each_file_gets_its_own_backup_once(self):
        self.main_file.write_bytes(b"main original\n" + switcher.tune_block(["brief"]).encode())
        self.override.write_bytes(b"override original\n")

        switcher.apply_codex_tune(self.paths, ["brief"])
        switcher.apply_codex_tune(self.paths, ["brief", "terse"])
        switcher.apply_codex_tune(self.paths, [])

        data = self.paths.data
        self.assertTrue((data / "AGENTS.md.bak").read_bytes().startswith(b"main original\n"))
        self.assertEqual((data / "AGENTS.override.md.bak").read_bytes(), b"override original\n")
        self.assertEqual(self.override.read_bytes(), b"override original\n")
        self.assertEqual(self.main_file.read_bytes(), b"main original\n")

    def test_turning_off_cleans_both_files_and_deletes_one_that_held_only_the_block(self):
        block = switcher.tune_block(["brief"]).encode()
        self.main_file.write_bytes(block)
        self.override.write_bytes(b"override rules\n\n" + block)

        switcher.apply_codex_tune(self.paths, [])

        self.assertFalse(self.main_file.exists())
        self.assertEqual(self.override.read_bytes(), b"override rules\n")

    def test_a_broken_marker_in_either_file_changes_neither(self):
        broken = b"x\n" + switcher.tune_block(["brief"]).encode() * 2
        self.main_file.write_bytes(broken)
        self.override.write_bytes(b"override rules\n")
        with self.assertRaises(switcher.SwitchError):
            switcher.apply_codex_tune(self.paths, ["brief"])
        self.assertEqual(self.main_file.read_bytes(), broken)
        self.assertEqual(self.override.read_bytes(), b"override rules\n")
        self.assertFalse((self.paths.data / "AGENTS.override.md.bak").exists())

    def test_the_preview_names_both_files(self):
        self.main_file.write_bytes(switcher.tune_block(["terse"]).encode())
        self.override.write_bytes(b"override rules\n")
        switcher.cred_write(switcher.AGY_LIVE, make_agy("alice"))
        self.answers("1", "n", "6")

        switcher.main(["tune"])

        text = self.output.getvalue()
        self.assertIn(f"Codex: {self.override}", text)
        self.assertIn(f"Codex: {self.main_file} (an asw block there is removed too)", text)


class TuneSafetyTests(Base):
    def setUp(self) -> None:
        super().setUp()
        switcher.cred_write(switcher.AGY_LIVE, make_agy("alice"))

    def run_tune(self, *answers: str) -> str:
        self.answers(*answers)
        self.assertEqual(switcher.main(["tune"]), 0)
        return self.output.getvalue()

    def test_a_running_codex_stops_every_codex_file_edit(self):
        self.processes.return_value = [{"Name": "codex.exe", "ProcessId": 9}]
        mine = '[tui]\ntheme = "x"\n'
        self.paths.config.write_text(mine)

        text = self.run_tune("1", "y", "3", "y", "6")

        self.assertEqual(text.count("close Codex first"), 2)
        self.assertFalse(self.paths.codex_instructions.exists())
        self.assertEqual(self.paths.config.read_text(), mine)
        self.assertNotIn("tuned_at", switcher.load_settings(self.paths))

    def test_the_process_check_runs_before_the_first_write(self):
        order = []
        real = switcher.apply_codex_tune
        self.patch(
            mock.patch.object(
                switcher, "ensure_codex_not_running", side_effect=lambda paths: order.append("check")
            )
        )
        self.patch(
            mock.patch.object(
                switcher,
                "apply_codex_tune",
                side_effect=lambda *a: order.append("write") or real(*a),
            )
        )
        self.run_tune("1", "y", "6")
        self.assertEqual(order, ["check", "write"])

    def test_gemini_config_has_no_default(self):
        with self.assertRaises(TypeError):
            switcher.Paths(Path("codex"), Path("data"))

    def test_leftover_temp_files_do_not_block_removing_the_plugin(self):
        switcher.apply_agy_tune(self.paths, ["brief"])
        folder = self.paths.agy_tune_dir
        for leftover in (folder / ".tmp-ab_d1234.tmp", folder / "rules" / ".tmp-abcd1234.tmp"):
            leftover.write_bytes(b"x")

        switcher.apply_agy_tune(self.paths, [])

        self.assertFalse(folder.exists())

    def test_a_file_that_only_looks_like_a_temp_file_still_blocks_removal(self):
        switcher.apply_agy_tune(self.paths, ["brief"])
        mine = self.paths.agy_tune_dir / ".tmp-notes.tmp"
        mine.write_bytes(b"mine")
        with self.assertRaisesRegex(switcher.SwitchError, "not removing"):
            switcher.apply_agy_tune(self.paths, [])
        self.assertEqual(mine.read_bytes(), b"mine")

    def test_agy_models_is_never_asked_while_asw_agy_runs(self):
        ask = self.patch(mock.patch.object(switcher, "agy_models", return_value=[("m", "M")]))
        with switcher.single_instance(self.paths, "agy"):
            self.assertEqual(
                switcher.models_if_safe(self.paths), (None, "skipped, asw agy is running")
            )
            text = self.run_tune("4", "6")
        ask.assert_not_called()
        self.assertIn("Skipped, asw agy is running; nothing changed.", text)

    def test_agy_models_is_never_asked_without_a_login(self):
        ask = self.patch(mock.patch.object(switcher, "agy_models", return_value=[("m", "M")]))
        for label, change in (
            ("none", lambda: self.vault.pop(switcher.AGY_LIVE.lower())),
            ("unreadable", lambda: switcher.cred_write(
                switcher.AGY_LIVE, switcher.Credential(b"DUMMY-junk", "u", 2))),
        ):
            with self.subTest(label):
                change()
                self.assertEqual(switcher.models_if_safe(self.paths), (None, "not signed in"))
                switcher.cred_write(switcher.AGY_LIVE, make_agy("alice"))
        ask.assert_not_called()
        self.vault.pop(switcher.AGY_LIVE.lower())
        self.assertIn("Not signed in; nothing changed.", self.run_tune("4", "6"))

    def test_agy_models_runs_when_signed_in_and_free_and_the_lock_is_released(self):
        self.patch(mock.patch.object(switcher, "agy_models", return_value=[("m", "M")]))
        self.assertEqual(switcher.models_if_safe(self.paths), ([("m", "M")], ""))
        with switcher.single_instance(self.paths, "agy"):  # free again
            pass


class DoctorHonestyTests(AgyBase):
    def test_a_busy_or_signed_out_agy_leaves_the_model_unchecked_with_a_warning(self):
        self.patch(mock.patch.object(switcher, "command_output", return_value="1.5.27\n"))
        ask = self.patch(mock.patch.object(switcher, "agy_models"))
        switcher.save_setting(self.paths, "agy_model", "gemini-4-hydrogen-high")

        status, text = switcher.check_agy(self.paths)  # no login yet
        self.assertEqual(status, "warn")
        self.assertIn("not signed in", text)

        self.set_live_agy(make_agy("alice"))
        with switcher.single_instance(self.paths, "agy"):
            status, text = switcher.check_agy(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("skipped, asw agy is running", text)
        ask.assert_not_called()

    def test_doctor_does_not_create_or_fix_the_data_folder(self):
        prepare = self.patch(mock.patch.object(switcher, "prepare_data_dir"))
        shutil.rmtree(self.paths.data)
        self.patch(mock.patch.object(switcher, "command_output", return_value="1.0\n"))

        self.assertEqual(switcher.main(["doctor"]), 0)

        prepare.assert_not_called()
        self.assertFalse(self.paths.data.exists())
        self.assertIn("is missing", self.output.getvalue())

    def test_a_data_folder_that_is_not_private_is_reported(self):
        with mock.patch.object(switcher, "acl_is_private", return_value=False):
            status, text = switcher.check_data(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("not private", text)
        self.assertEqual(switcher.check_data(self.paths)[0], "ok")

    def test_the_acl_check_sees_a_widened_folder(self):
        # Give Everyone read access, then see the check notice it.
        subprocess.run(
            [str(switcher.SYSTEM32 / "icacls.exe"), str(self.paths.data), "/grant", "*S-1-1-0:R"],
            capture_output=True,
            check=True,
        )
        self.assertFalse(switcher.acl_is_private(self.paths.data))
        subprocess.run(
            [str(switcher.SYSTEM32 / "icacls.exe"), str(self.paths.data), "/remove", "*S-1-1-0"],
            capture_output=True,
            check=True,
        )
        self.assertTrue(switcher.acl_is_private(self.paths.data))

    def test_one_broken_check_becomes_a_warning_and_the_report_goes_on(self):
        def broken(paths):
            raise OSError("disk gone")

        def fine(paths):
            return "ok", "still here"

        switcher.doctor(self.paths, (broken, fine))
        self.assertIn("warn broken: disk gone\nok   still here\n", self.output.getvalue())

    def test_check_tune_turns_an_os_error_into_one_warning(self):
        with mock.patch.object(switcher, "tune_keys", side_effect=PermissionError("denied")):
            status, text = switcher.check_tune(self.paths)
        self.assertEqual((status, text), ("warn", "tune: denied"))


class FolderBase(Base):
    """Runs in a throwaway folder, so a handoff file never lands in this project."""

    def setUp(self) -> None:
        super().setUp()
        self.work = self.root / "work"
        self.work.mkdir()
        previous = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, previous)
        self.launched: list[list[str]] = []
        self.patch(
            mock.patch.object(
                switcher, "run_and_wait", side_effect=lambda c: self.launched.append(c) or 0
            )
        )
        for name in switcher.COPILOT_TOKEN_VARS:
            os.environ.pop(name, None)  # restored by Base's patch of the environment


def item(kind: str, **fields) -> tuple[str, dict]:
    return "item_completed", {"item": {"type": kind, **fields}}


def said(kind: str, text: str) -> tuple[str, dict]:
    """A UserMessage or AgentMessage in the shape of paginated history."""
    part = "text" if kind == "UserMessage" else "Text"
    return item(kind, content=[{"type": part, "text": text}])


def write_session(paths, events, thread=None, cwd=None, modified=None, **meta) -> Path:
    thread = thread or THREAD_IDS[0]
    folder = paths.codex_home / "sessions" / "2026" / "12" / "09"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-12-09T10-00-00-{thread}.jsonl"
    payload = {"id": thread, "cwd": str(cwd or Path.cwd()), "thread_source": "user", **meta}
    lines = [json.dumps({"type": "session_meta", "payload": payload})]
    for kind, body in events:
        lines.append(json.dumps({"type": "event_msg", "payload": {"type": kind, **body}}))
    path.write_text("\n".join(lines + ["{half a line"]) + "\n", encoding="utf-8")
    if modified:
        os.utime(path, (modified, modified))
    return path


def write_agy_session(paths, steps, session="conv-1", folder=None) -> Path:
    root = paths.gemini_config.parent / "antigravity-cli"
    logs = root / "brain" / session / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "transcript_full.jsonl"
    path.write_text("".join(json.dumps(step) + "\n" for step in steps), encoding="utf-8")
    (root / "cache").mkdir(exist_ok=True)
    index = root / "cache" / "last_conversations.json"
    index.write_text(json.dumps({str(folder or Path.cwd()): session}))
    return path


def agy_turns(request: str, reply: str) -> list[dict]:
    wrapped = f"<USER_REQUEST>\n{request}\n</USER_REQUEST>\n"
    wrapped += "<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"
    return [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": wrapped},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": reply, "thinking": "PRIVATE"},
    ]


class GuestLaunchTests(FolderBase):
    def test_arguments_are_forwarded_even_login_and_nothing_is_created(self):
        shutil.rmtree(self.paths.data)
        self.assertEqual(switcher.main(["copilot", "login"]), 0)
        self.assertEqual(switcher.main(["opencode", "auth", "logout"]), 0)
        self.assertEqual(
            self.launched,
            [[sys.executable, "login"], [sys.executable, "auth", "logout"]],
        )
        self.assertFalse(self.paths.data.exists())

    def test_the_main_menu_starts_each_of_them(self):
        for answer in ("3", "4"):
            self.answers(answer)
            self.assertEqual(switcher.main([]), 0)
        self.assertEqual(self.launched, [[sys.executable], [sys.executable]])

    def test_the_npm_installs_are_found_and_batch_files_refused(self):
        del os.environ["COPILOT_SWITCHER_EXE"], os.environ["OPENCODE_SWITCHER_EXE"]
        modules = self.root / "roaming" / "npm" / "node_modules"
        loader = modules / "@github" / "copilot" / "npm-loader.js"
        binary = modules / "@opencode" / "cli" / "bin" / "opencode.exe"
        for path in (loader, binary):
            path.parent.mkdir(parents=True)
            path.touch()
        with mock.patch.object(switcher, "find_on_path", return_value=r"C:\n\node.exe"):
            self.assertEqual(switcher.copilot_command(), [r"C:\n\node.exe", str(loader)])
            self.assertEqual(switcher.opencode_command(), [str(binary)])
        for name, command in (
            ("COPILOT_SWITCHER_EXE", switcher.copilot_command),
            ("OPENCODE_SWITCHER_EXE", switcher.opencode_command),
        ):
            os.environ[name] = r"C:\npm\tool.cmd"
            with self.assertRaises(switcher.SwitchError):
                command()

    def test_a_missing_cli_is_an_error(self):
        del os.environ["COPILOT_SWITCHER_EXE"]
        with mock.patch.object(switcher, "find_on_path", return_value=None):
            self.assertEqual(switcher.main(["copilot"]), 1)
        self.assertIn("Copilot CLI not found", self.output.getvalue())

    def test_handoff_with_nothing_to_hand_over_is_refused(self):
        self.assertEqual(switcher.main(["copilot", "handoff"]), 1)
        self.assertEqual(self.launched, [])
        self.assertIn("nothing to hand over", self.output.getvalue())

    def test_a_hand_written_file_alone_is_enough_and_is_never_changed(self):
        notes = self.work / "HANDOFF.md"
        notes.write_text("mine")
        self.assertEqual(switcher.main(["copilot", "handoff"]), 0)
        self.assertEqual(switcher.main(["opencode", "handoff", "--standalone"]), 0)
        prompt = switcher.HANDOFF_PROMPTS[True, False]
        self.assertEqual(
            self.launched,
            [
                [sys.executable, "-i", prompt],
                [sys.executable, "--prompt", prompt, "--standalone"],
            ],
        )
        self.assertEqual(notes.read_text(), "mine")
        self.assertFalse((self.work / "HANDOFF.asw.md").exists())
        self.assertIn("HANDOFF.md was last changed less than a minute ago.", self.output.getvalue())


class GuestSetupTests(FolderBase):
    def test_their_folders_follow_the_variables(self):
        self.assertEqual(self.paths.copilot_home, self.root / "copilot")
        self.assertEqual(self.paths.opencode_config, self.root / "config" / "opencode")
        os.environ["OPENCODE_CONFIG_DIR"] = str(self.root / "elsewhere")
        self.assertEqual(switcher.default_paths().opencode_config, self.root / "elsewhere")
        for name in ("OPENCODE_CONFIG_DIR", "COPILOT_HOME", "XDG_CONFIG_HOME"):
            del os.environ[name]
        home = self.root / "home"
        self.assertEqual(switcher.default_paths().copilot_home, home / ".copilot")
        self.assertEqual(switcher.default_paths().opencode_config, home / ".config" / "opencode")

    def test_turning_off_removes_only_asws_copilot_file(self):
        theirs = self.paths.copilot_tune_file.with_name("mine.instructions.md")
        theirs.parent.mkdir(parents=True)
        theirs.write_text("keep")
        switcher.apply_copilot_tune(self.paths, ["brief"])
        self.assertIn("tune start: brief", self.paths.copilot_tune_file.read_text())
        switcher.apply_copilot_tune(self.paths, [])
        self.assertFalse(self.paths.copilot_tune_file.exists())
        self.assertEqual(theirs.read_text(), "keep")

    def test_opencodes_file_is_edited_in_its_markers_with_its_own_backup(self):
        self.paths.opencode_config.mkdir(parents=True)
        self.paths.opencode_instructions.write_bytes(b"my rules\n")
        switcher.apply_opencode_tune(self.paths, ["terse"])
        switcher.apply_opencode_tune(self.paths, [])
        self.assertEqual(self.paths.opencode_instructions.read_bytes(), b"my rules\n")
        self.assertEqual((self.paths.data / "opencode-AGENTS.md.bak").read_bytes(), b"my rules\n")
        self.assertFalse((self.paths.data / "AGENTS.md.bak").exists())

    def test_an_item_is_on_only_everywhere_and_toggling_keeps_the_others(self):
        switcher.apply_codex_tune(self.paths, ["brief", "terse"])
        self.assertEqual(switcher.tune_keys(self.paths), [])
        self.answers("y")
        switcher.toggle_text_item(self.paths, "brief")
        keys = {target.title: found for target, found in switcher.tune_state(self.paths)}
        self.assertEqual(keys["Codex"], ["brief", "terse"])
        self.assertEqual(keys["Copilot"], ["brief"])
        self.assertEqual(keys["OpenCode"], ["brief"])
        self.assertEqual(switcher.tune_keys(self.paths), ["brief"])
        self.assertIn("brief, terse (Codex only)", switcher.check_tune(self.paths)[1])

    def test_creating_opencodes_file_warns_about_claude_md(self):
        claude = self.root / "home" / ".claude" / "CLAUDE.md"
        claude.parent.mkdir(parents=True)
        claude.write_text("x")
        self.answers("n")
        switcher.toggle_text_item(self.paths, "brief")
        self.assertIn("makes OpenCode stop reading", self.output.getvalue())
        self.assertFalse(self.paths.opencode_instructions.exists())

    def test_doctor_reports_token_variables_by_name_only(self):
        with mock.patch.object(switcher, "command_output", return_value="2.6.7\n"):
            self.assertEqual(switcher.check_copilot(self.paths), ("ok", "Copilot 2.6.7"))
            os.environ["GH_TOKEN"] = "DUMMY-TOKEN"
            status, text = switcher.check_copilot(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("GH_TOKEN", text)
        self.assertNotIn("DUMMY", text)

    def test_doctor_warns_about_opencode_1_and_accepts_absence(self):
        with mock.patch.object(switcher, "command_output", return_value="opencode v1.19.6\n"):
            self.assertEqual(switcher.check_opencode(self.paths)[0], "warn")
        with mock.patch.object(switcher, "command_output", return_value="opencode v2.1.0\n"):
            self.assertEqual(switcher.check_opencode(self.paths)[0], "ok")
        missing = switcher.SwitchError("not found")
        for name, check in (
            ("copilot_command", switcher.check_copilot),
            ("opencode_command", switcher.check_opencode),
        ):
            with mock.patch.object(switcher, name, side_effect=missing):
                self.assertEqual(check(self.paths)[0], "ok")


class HandoffContentTests(FolderBase):
    def handoff(self) -> str:
        self.assertIs(switcher.write_handoff(lambda: switcher.latest_sources(self.paths)), True)
        return (self.work / "HANDOFF.asw.md").read_text(encoding="utf-8")

    def test_a_paginated_codex_session(self):
        write_session(
            self.paths,
            [
                said("UserMessage", "Add a login page"),
                said("AgentMessage", "Looking."),
                item(
                    "CommandExecution",
                    command=["pwsh", "-Command", "npm test"],
                    status="failed",
                    exit_code=1,
                    aggregated_output="SECRET-OUTPUT",
                ),
                item("FileChange", changes={"src/login.ts": {"type": "add"}}),
                said("UserMessage", "Use the existing form"),
                said("AgentMessage", "Form wired, one test fails."),
            ],
        )
        text = self.handoff()
        self.assertTrue(text.startswith(switcher.HANDOFF_MARK + "\n\n# Handoff from Codex\n"))
        self.assertIn("may be incomplete", text)
        self.assertIn("## Goal\n\n> Add a login page", text)
        self.assertIn("## Later requests\n\n> Use the existing form", text)
        self.assertIn("## Last reply\n\n> Form wired, one test fails.", text)
        self.assertIn("- src/login.ts", text)
        self.assertIn("- `npm test` (exit 1)", text)
        self.assertNotIn("SECRET-OUTPUT", text)

    def test_a_legacy_codex_session_and_function_calls_are_ignored(self):
        path = write_session(
            self.paths,
            [
                ("user_message", {"message": "Fix the bug"}),
                ("agent_message", {"message": "Fixed."}),
                ("patch_apply_end", {"changes": {"a.py": {"type": "update"}}}),
            ],
        )
        with path.open("a", encoding="utf-8") as handle:
            call = {"type": "function_call", "arguments": "DUMMY-ARGUMENT"}
            handle.write("\n" + json.dumps({"type": "response_item", "payload": call}) + "\n")
        text = self.handoff()
        for expected in ("> Fix the bug", "> Fixed.", "- a.py"):
            self.assertIn(expected, text)
        self.assertNotIn("DUMMY", text)

    def test_an_agy_session_without_its_thinking(self):
        write_agy_session(self.paths, agy_turns("Draw a logo", "Here is a sketch."))
        text = self.handoff()
        self.assertIn("# Handoff from Antigravity", text)
        self.assertIn("> Draw a logo", text)
        self.assertIn("> Here is a sketch.", text)
        self.assertNotIn("PRIVATE", text)
        self.assertNotIn("ADDITIONAL_METADATA", text)

    def test_asws_own_prompts_are_not_requests_and_the_goal_is_carried_over(self):
        write_session(self.paths, [said("UserMessage", "Build it"), said("AgentMessage", "ok")])
        self.handoff()
        write_session(
            self.paths,
            [
                said("UserMessage", switcher.HANDOFF_PROMPTS[False, True]),
                said("AgentMessage", "Carrying on."),
                said("UserMessage", switcher.RESUME_PROMPT),
                said("UserMessage", "Now add tests"),
            ],
            thread=THREAD_IDS[1],
            modified=time.time() + 5,
        )
        text = self.handoff()
        self.assertIn("## Goal\n\n> Build it", text)
        self.assertIn("## Later requests\n\n> Now add tests", text)
        self.assertNotIn("Check the files", text)
        self.assertNotIn("Continue where you stopped", text)

    def test_secrets_are_redacted_before_anything_is_cut(self):
        secrets = [
            "-----BEGIN RSA PRIVATE KEY-----\nDUMMYKEYBODY\n-----END RSA PRIVATE KEY-----",
            "eyJDUMMY.eyJDUMMY.DUMMYSIG",
            "Authorization: Bearer DUMMYBEARER123",
            "postgres://user:DUMMYPASS@host/db",
            "sk-DUMMY1234567890",
            "ghp_DUMMY1234567890",
            "gho_DUMMY1234567890",
            "github_pat_DUMMY1234567890",
            "AKIADUMMY1234567890",
            "AIzaDUMMY1234567890",
            "xoxb-DUMMY1234567890",
            "ya29.DUMMY1234567890",
            "password=DUMMYPW",
            "TOKEN: 'DUMMY quoted'",
            '"api_key": "DUMMYJSON"',
            "AWS_SECRET_ACCESS_KEY=DUMMYAWS",
            "--token DUMMYFLAG",
        ]
        for secret in secrets:
            with self.subTest(secret=secret[:12]):
                self.assertNotIn("DUMMY", switcher.scrub(f"before {secret} after"))
        self.assertEqual(switcher.scrub("password=x y\nafter"), "password=[redacted]\nafter")
        # A key cut off at the limit must not survive the cut.
        long = "x" * 700 + " -----BEGIN PRIVATE KEY-----\n" + "DUMMY" * 100
        command = item("CommandExecution", command=["sh", "-c", "ghp_DUMMY1234567890"], exit_code=0)
        write_session(
            self.paths,
            [
                said("UserMessage", long),
                said("AgentMessage", "\n".join(secrets)),
                command,
                item("FileChange", changes={"token=DUMMYFILE": {"type": "add"}}),
            ],
        )
        self.assertNotIn("DUMMY", self.handoff())

    def test_no_part_of_a_secret_survives_in_any_of_these_shapes(self):
        secrets = [
            r'{\"password\": \"DUMMY1\"}',
            r'secret=\"DUMMY2\"',
            r'{\\\"api_key\\\": \\\"DUMMY3\\\"}',
            "password=DUMMY4,DUMMYtail",
            "password=DUMMY5;DUMMYtail",
            'password=DUMMY6"DUMMYtail',
            "secret: 'DUMMY7 with DUMMYtail'",
            'os.environ["API_KEY"] = "DUMMY8"',
            "password:\n  DUMMY9",
            "Authorization: Basic DUMMYBASIC",
            "Authorization: token DUMMYTOKEN",
            '-H "Authorization: Basic DUMMYHEADER"',
            "Bearer DUMMY,DUMMY;tail",
            "ghu_DUMMY1234567",
            "ghs_DUMMY1234567",
            "ghr_DUMMY1234567",
            "glpat-DUMMY1234567",
            "npm_DUMMY1234567",
            "hf_DUMMY1234567",
            "gsk_DUMMY1234567",
            "sk_live_DUMMY1234567",
            "ASIADUMMY1234567",
            "key_ghp_DUMMY1234567",
            "AccountKey=DUMMYACCOUNT==;EndpointSuffix=x",
            "access_key: DUMMYACCESS",
            "PRIVATE_KEY=DUMMYPRIVATE",
            "DB_PASS=DUMMYDB",
            "pwd=DUMMYPWD",
            "https://DUMMYTOKEN@github.com/o/r.git",
            "postgres://user:DUM@MY/DUMMY@host/db",
            "curl -u user:DUMMYCURL https://host",
            "curl --user 'me:DUMMY,DUMMY' https://host",
            "curl -uuser:DUMMYJOINED https://host",
            "--password DUMMY,DUMMYtail --verbose",
            "gh auth login --with-secret DUMMYFLAG",
        ]
        for secret in secrets:
            with self.subTest(secret=secret):
                self.assertNotIn("DUMMY", switcher.scrub(f"before {secret}\nafter"))
                self.assertTrue(switcher.scrub(f"{secret}\nafter").endswith("after"))
        for harmless in ("git push -u origin main", "risk-assessment", "https://host/a@b"):
            self.assertEqual(switcher.scrub(harmless), harmless)
        once = switcher.scrub("password=DUMMY and https://DUMMY@host")
        self.assertEqual(switcher.scrub(once), once)

    def test_long_runs_are_scrubbed_in_reasonable_time(self):
        runs = ["-", "--", "token", "--token", "eyJ", "eyJ.", "://", "://a:", "-----BEGIN ",
                "bearer ", "-u ", "password ", "a", " ", "_pass", "sk-"]
        start = time.time()
        for run in runs:
            switcher.scrub(run * (20_000 // len(run)))
        self.assertLess(time.time() - start, 5)

    def test_the_file_is_capped_dropping_commands_then_older_requests(self):
        events = [said("UserMessage", "goal " * 400)]
        events += [said("UserMessage", f"request{n} " * 100) for n in range(3)]
        events.append(said("AgentMessage", "START " + "r" * 4000 + " END"))
        for n in range(8):
            events.append(item("CommandExecution", command=[f"cmd{n} " + "c" * 300], exit_code=0))
        changes = {f"folder/file{n:02d}-" + "n" * 90: {"type": "add"} for n in range(30)}
        events.append(item("FileChange", changes=changes))
        write_session(self.paths, events)
        text = self.handoff()
        self.assertLessEqual(len(text), switcher.HANDOFF_LIMIT)
        self.assertNotIn("## Last commands", text)
        self.assertIn("request2", text)
        self.assertNotIn("request0", text)
        self.assertIn("> START", text)
        self.assertIn(" END", text)
        self.assertEqual(text.count("- folder/file"), 20)

    def test_control_characters_and_headings_cannot_shape_the_file(self):
        write_session(self.paths, [said("UserMessage", "a\x1b[31m\n## Goal\nb\ud800")])
        self.assertIn("> a[31m\n> ## Goal\n> b\n", self.handoff())


class HandoffSafetyTests(FolderBase):
    def setUp(self) -> None:
        super().setUp()
        write_session(self.paths, [said("UserMessage", "Do it"), said("AgentMessage", "Done")])
        self.target = self.work / "HANDOFF.asw.md"

    def write(self):
        return switcher.write_handoff(lambda: switcher.latest_sources(self.paths))

    def git(self, *arguments: str, folder: Path | None = None) -> str:
        done = subprocess.run(
            ["git", "-C", str(folder or self.work), *arguments],
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout

    def test_a_file_asw_did_not_write_is_left_alone(self):
        self.target.write_text("mine")
        self.assertIs(self.write(), False)
        self.assertEqual(self.target.read_text(), "mine")
        self.assertIn("no handoff written", self.output.getvalue())

    def test_a_link_is_left_alone(self):
        with mock.patch.object(os.path, "islink", return_value=True):
            self.assertIs(self.write(), False)
        self.assertFalse(self.target.exists())

    def test_its_own_file_is_rewritten(self):
        self.assertIs(self.write(), True)
        self.assertIs(self.write(), True)

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_it_is_kept_out_of_git_through_the_exclude_file_once(self):
        self.git("init", "-q", folder=self.work)
        inner = self.work / "pkg [1]"
        inner.mkdir()
        (inner / "new.txt").write_text("x")
        os.chdir(inner)
        self.addCleanup(os.chdir, self.work)
        write_session(self.paths, [said("UserMessage", "Do it")], thread=THREAD_IDS[1])
        self.assertIs(self.write(), True)
        self.assertIs(self.write(), True)
        exclude = (self.work / ".git" / "info" / "exclude").read_text()
        self.assertEqual(exclude.count("HANDOFF.asw.md"), 1)
        self.assertIn("/pkg \\[1]/HANDOFF.asw.md", exclude)
        status = self.git("status", "--porcelain", "-uall")
        self.assertNotIn("HANDOFF", status)
        self.assertIn("- pkg [1]/", (inner / "HANDOFF.asw.md").read_text())
        self.assertFalse((self.work / ".gitignore").exists())

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_tracked_file_is_never_rewritten(self):
        self.git("init", "-q")
        self.target.write_text(switcher.HANDOFF_MARK + "\nold\n")
        self.git("add", "-f", "HANDOFF.asw.md")
        self.assertIs(self.write(), False)
        self.assertEqual(self.target.read_text(), switcher.HANDOFF_MARK + "\nold\n")
        self.assertIn("tracked by git", self.output.getvalue())

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_gitignore_negation_means_nothing_is_written(self):
        self.git("init", "-q")
        (self.work / ".gitignore").write_text("!HANDOFF.asw.md\n")
        self.assertIs(self.write(), False)
        self.assertFalse(self.target.exists())
        self.assertIn("would not ignore", self.output.getvalue())

    def test_a_warning_survives_a_console_that_cannot_show_it(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        failure = OSError("\u4e2d\u6587 folder")
        with contextlib.redirect_stdout(stream):
            with mock.patch.object(switcher, "render_handoff", side_effect=failure):
                self.assertIs(self.write(), False)
            stream.flush()
        self.assertIn(b"no handoff written: ?? folder", stream.buffer.getvalue())

    def test_in_a_repository_where_git_fails_nothing_is_written(self):
        (self.work / ".git").mkdir()  # not a real repository
        self.assertIs(self.write(), False)
        self.assertFalse(self.target.exists())

    def test_an_unexpected_failure_is_a_warning_without_the_transcript_text(self):
        with mock.patch.object(switcher, "render_handoff", side_effect=ValueError("DUMMY")):
            self.assertIs(self.write(), False)
        self.assertIn("no handoff written: ValueError", self.output.getvalue())
        self.assertNotIn("DUMMY", self.output.getvalue())


class HandoffSessionTests(FolderBase):
    def goal(self) -> str:
        switcher.write_handoff(lambda: switcher.latest_sources(self.paths))
        return (self.work / "HANDOFF.asw.md").read_text()

    def test_the_newest_session_of_exactly_this_folder_is_used(self):
        now = time.time()
        for number, (cwd, meta) in enumerate(
            (
                (self.work, {}),
                (self.root, {}),
                (self.work / "sub", {}),
                (self.work, {"source": {"subagent": "review"}}),
                (self.work, {"thread_source": "subagent"}),
            )
        ):
            events = [said("UserMessage", f"session {number}")]
            write_session(
                self.paths, events, THREAD_IDS[number], cwd, now - 100 + number, **meta
            )
        write_session(self.paths, [], THREAD_IDS[9], modified=now)  # opened, never used
        self.assertIn("> session 0", self.goal())

    def test_the_newer_of_the_two_agents_wins(self):
        write_session(self.paths, [said("UserMessage", "from codex")], modified=time.time() - 60)
        write_agy_session(self.paths, agy_turns("from agy", "ok"))
        self.assertIn("> from agy", self.goal())

    def test_agy_conversations_of_other_folders_are_not_used(self):
        write_agy_session(self.paths, agy_turns("elsewhere", "ok"), folder=self.root)
        self.assertEqual(switcher.main(["handoff"]), 1)
        self.assertIn("nothing written", self.output.getvalue())

    def test_asw_handoff_writes_the_file_and_starts_nothing(self):
        write_session(self.paths, [said("UserMessage", "Do it")])
        self.assertEqual(switcher.main(["handoff"]), 0)
        self.assertTrue((self.work / "HANDOFF.asw.md").exists())
        self.assertFalse((self.work / "HANDOFF.md").exists())
        self.assertEqual(self.launched, [])

    def test_a_guest_handoff_refreshes_and_names_both_files(self):
        (self.work / "HANDOFF.md").write_text("notes")
        write_session(self.paths, [said("UserMessage", "Do it")])
        self.assertEqual(switcher.main(["copilot", "handoff"]), 0)
        self.assertEqual(
            self.launched, [[sys.executable, "-i", switcher.HANDOFF_PROMPTS[True, True]]]
        )
        self.assertEqual((self.work / "HANDOFF.md").read_text(), "notes")

    def test_an_old_file_that_was_not_refreshed_is_announced_with_its_age(self):
        old = self.work / "HANDOFF.asw.md"
        old.write_text(switcher.HANDOFF_MARK + "\nold\n")
        os.utime(old, (time.time() - 3 * 86400,) * 2)
        self.assertEqual(switcher.main(["copilot", "handoff"]), 0)  # no session to refresh from
        self.assertIn("not refreshed: it was written 3 days ago", self.output.getvalue())

        write_session(self.paths, [said("UserMessage", "Do it")])
        self.output.truncate(0)
        with mock.patch.object(switcher, "render_handoff", side_effect=ValueError):
            self.assertEqual(switcher.main(["copilot", "handoff"]), 0)
        self.assertIn("not refreshed", self.output.getvalue())

        self.output.truncate(0)
        self.assertEqual(switcher.main(["copilot", "handoff"]), 0)
        self.assertNotIn("not refreshed", self.output.getvalue())

    def test_codex_and_agy_get_the_prompt_through_their_usual_account_menu(self):
        self.register("a", "alice")
        switcher.register_agy_account(self.paths, "g", make_agy("alice"))
        write_session(self.paths, [said("UserMessage", "Do it")])
        prompt = switcher.HANDOFF_PROMPTS[False, True]
        for agent, runner, expected in (
            ("codex", "run_codex", [prompt]),
            ("agy", "run_agy", ["-i", prompt]),
        ):
            with self.subTest(agent):
                self.answers("1")
                with mock.patch.object(switcher, runner, return_value=0) as run:
                    with mock.patch.object(switcher, "read_agy_usage", return_value=None):
                        self.assertEqual(switcher.main([agent, "handoff"]), 0)
                run.assert_called_once_with(expected)


class HandoffAtLimitTests(FolderBase, QuotaBase):
    def codex_at(self, used_by_name: dict[str, float], code: int = 0, meta_cwd=None) -> list:
        calls = []

        def run(args):
            name = switcher.live_codex_name(self.paths, switcher.load_accounts(self.paths))
            calls.append((name, args))
            limits = {"primary": {"used_percent": used_by_name[name], "window_minutes": 10080}}
            events = [
                said("UserMessage", f"task of {name}"),
                said("AgentMessage", "half done"),
                ("token_count", {"rate_limits": limits}),
            ]
            write_session(self.paths, events, THREAD_IDS[len(calls)], meta_cwd)
            return code

        self.patch(mock.patch.object(switcher, "run_codex", side_effect=run))
        return calls

    def file(self) -> Path:
        return self.work / "HANDOFF.asw.md"

    def test_with_no_headroom_left_it_is_written_and_the_commands_follow(self):
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.fresh()
                self.file().unlink(missing_ok=True)
                self.paths.registry.unlink(missing_ok=True)
                self.register("a", "alice")
                switcher.save_setting(self.paths, "auto", auto)
                self.codex_at({"a": 100}, code=7)
                if not auto:
                    self.answers("1")
                self.assertEqual(switcher.main(["codex"]), 7)
                self.assertIn("> task of a", self.file().read_text())
                text = self.output.getvalue()
                self.assertLess(text.index("Wrote HANDOFF.asw.md"), text.index("Or continue in"))
                self.assertIn("Or continue in Copilot: asw copilot handoff", text)
                self.assertIn("Or continue in Antigravity: asw agy handoff", text)
                self.assertNotIn("asw codex handoff", text)

    def test_with_headroom_nothing_is_written(self):
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.fresh()
                self.paths.registry.unlink(missing_ok=True)
                self.two_accounts()
                switcher.save_setting(self.paths, "auto", auto)
                self.codex_at({"a": 100, "b": 1})
                if not auto:
                    self.answers("1")
                self.assertEqual(switcher.main(["codex"]), 0)
                self.assertFalse(self.file().exists())

    def test_accounts_that_cannot_be_checked_keep_the_hint_and_the_exit_code(self):
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.fresh()
                self.paths.registry.unlink(missing_ok=True)
                self.two_accounts()
                switcher.save_setting(self.paths, "auto", auto)
                self.codex_at({"a": 100, "b": 1}, code=5)
                if not auto:
                    self.answers("1")
                real = switcher.pick_by_headroom

                def pick(paths, agent, skip=()):
                    if skip:  # only the check after the session fails
                        raise switcher.SwitchError("accounts.json is damaged")
                    return real(paths, agent)

                with mock.patch.object(switcher, "pick_by_headroom", side_effect=pick):
                    self.assertEqual(switcher.main(["codex"]), 5)
                text = self.output.getvalue()
                self.assertIn("could not check the other accounts", text)
                self.assertIn("Continue elsewhere: asw codex resume ", text)
                self.assertFalse(self.file().exists())

    def test_a_handoff_start_is_still_continued_on_the_next_account(self):
        self.two_accounts()
        switcher.save_setting(self.paths, "auto", True)
        (self.work / "HANDOFF.md").write_text("notes")
        calls = self.codex_at({"a": 100, "b": 1})
        self.assertEqual(switcher.main(["codex", "handoff"]), 0)
        self.assertEqual(
            calls,
            [("a", [switcher.HANDOFF_PROMPTS[True, False]]), ("b", ["resume", THREAD_IDS[1]])],
        )

    def test_a_session_from_another_folder_gives_a_warning_and_keeps_the_exit_code(self):
        self.register("a", "alice")
        write_session(self.paths, [said("UserMessage", "older")], THREAD_IDS[20])
        self.codex_at({"a": 100}, code=3, meta_cwd=self.root)
        self.answers("1")
        self.assertEqual(switcher.main(["codex"]), 3)
        self.assertFalse(self.file().exists())
        self.assertIn("did not run in this folder", self.output.getvalue())

    def test_agy_uses_only_a_conversation_touched_by_this_session(self):
        switcher.register_agy_account(self.paths, "g", make_agy("alice"))
        path = write_agy_session(self.paths, agy_turns("old task", "ok"))
        os.utime(path, (time.time() - 3600,) * 2)
        reading = switcher.make_reading(None, [{"label": "7d", "used": 100}], False)
        self.patch(mock.patch.object(switcher, "run_agy", return_value=0))
        self.patch(mock.patch.object(switcher, "read_agy_usage", return_value=reading))
        self.answers("1")
        self.assertEqual(switcher.main(["agy"]), 0)
        self.assertFalse(self.file().exists())
        self.assertIn("no handoff written", self.output.getvalue())


class DoctorContextTests(FolderBase):
    def test_instruction_files_are_measured_from_the_root_down(self):
        self.assertEqual(switcher.check_instructions(self.paths)[0], "ok")
        (self.work / ".git").mkdir()
        inner = self.work / "a"
        inner.mkdir()
        (self.paths.codex_home / "AGENTS.md").write_bytes(b"g" * 100)
        (self.work / "AGENTS.md").write_bytes(b"r" * 200)
        (inner / "AGENTS.md").write_bytes(b"i" * 9000)
        (inner / "AGENTS.override.md").write_bytes(b"o" * 300)
        os.chdir(inner)
        self.addCleanup(os.chdir, self.work)
        status, text = switcher.check_instructions(self.paths)
        self.assertEqual(status, "ok")
        self.assertIn("600 bytes (about 150 tokens)", text)

        (inner / "AGENTS.override.md").unlink()
        status, text = switcher.check_instructions(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("Every session pays", text)

        self.paths.config.write_text("project_doc_max_bytes = 1000\n")
        status, text = switcher.check_instructions(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("project_doc_max_bytes (1,000)", text)

    def test_mcp_servers_are_named_and_counted_without_their_settings(self):
        config = "".join(
            f'[mcp_servers.s{n}]\ncommand = "DUMMY"\nenv = {{ K = "DUMMY" }}\n' for n in range(3)
        )
        self.paths.config.write_text(config + '[mcp_servers.off]\nenabled = false\n')
        agy = self.paths.gemini_config / "mcp_config.json"
        agy.parent.mkdir(parents=True)
        agy.write_bytes(b"")
        status, text = switcher.check_mcp(self.paths)
        self.assertEqual(status, "ok")
        self.assertIn("Codex 3 (s0, s1, s2), agy 0", text)
        self.assertIn("plugins are not counted", text)

        servers = {f"g{n}": {"serverUrl": "https://DUMMY", "headers": {}} for n in range(4)}
        servers["off"] = {"disabled": True}
        agy.write_text(json.dumps({"mcpServers": servers}))
        status, text = switcher.check_mcp(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("agy 4 (g0, g1, g2, g3)", text)
        self.assertNotIn("DUMMY", text)

        agy.write_text("{DUMMY")
        status, text = switcher.check_mcp(self.paths)
        self.assertEqual(status, "warn")
        self.assertIn("agy could not read", text)
        self.assertNotIn("DUMMY", text)


class ScriptEntryPoint(unittest.TestCase):
    """Run the file itself, as the asw shim does; main() alone is not enough."""

    def test_running_the_script_prints_usage(self):
        script = Path(__file__).with_name("agent_switcher.py")
        done = subprocess.run(
            [sys.executable, str(script), "--help"], capture_output=True, text=True, timeout=60
        )
        self.assertEqual(done.returncode, 0)
        self.assertIn("usage: asw", done.stdout)

    def test_running_the_script_with_a_bad_argument_exits_2(self):
        script = Path(__file__).with_name("agent_switcher.py")
        done = subprocess.run(
            [sys.executable, str(script), "nonsense"], capture_output=True, text=True, timeout=60
        )
        self.assertEqual(done.returncode, 2)


class ConsoleTests(Base):
    UP, DOWN = ("\xe0", "H"), ("\xe0", "P")

    def keys(self, *keys):
        """Script getwch; a tuple is one special key that arrives as two characters."""
        chars = [char for key in keys for char in ((key,) if isinstance(key, str) else key)]
        queue, last = list(chars), [""]

        def getwch() -> str:
            last[0] = queue.pop(0)
            if isinstance(last[0], BaseException):
                raise last[0]
            return last[0]

        def kbhit() -> bool:  # only a special key has its second character already waiting
            return last[0] == "\xe0" and queue[:1] in (["H"], ["P"])

        self.patch(mock.patch.object(switcher.msvcrt, "kbhit", side_effect=kbhit))
        return self.patch(mock.patch.object(switcher.msvcrt, "getwch", side_effect=getwch))

    def real_console(self) -> None:
        """Pretend stdin and stdout are a console; what would be drawn lands in self.output."""
        self.patch(mock.patch.object(switcher, "console_mode", return_value=(1, 3)))
        self.modes = self.patch(mock.patch.object(switcher, "set_console_mode", return_value=True))
        os.environ.pop("NO_COLOR", None)
        size = os.terminal_size((80, 30))
        self.patch(mock.patch.object(switcher.shutil, "get_terminal_size", return_value=size))

    def console(self, clears: bool = False) -> switcher.Console:
        self.real_console()
        return switcher.Console(self.output, 1, 3, clears)

    def pick(self, count: int, *keys, start: int = 0) -> int:
        self.keys(*keys)
        options = [f"item{number}" for number in range(1, count)] + ["Back"]
        return self.console().choose("T", options, start)

    def test_keys_are_named(self):
        self.keys(self.UP, self.DOWN, ("\x00", "K"), "\r", "\x1b", "7")
        names = [switcher.read_key() for _ in range(6)]
        self.assertEqual(names, ["up", "down", "", "enter", "esc", "7"])

    def test_ctrl_c_and_ctrl_z_raise_as_they_did_with_input(self):
        self.keys("\x03", "\x1a")
        with self.assertRaises(KeyboardInterrupt):
            switcher.read_key()
        with self.assertRaises(EOFError):
            switcher.read_key()

    def test_arrows_move_and_wrap_and_enter_picks(self):
        self.assertEqual(self.pick(4, "\r"), 0)
        self.assertEqual(self.pick(4, self.DOWN, self.DOWN, "\r"), 2)
        self.assertEqual(self.pick(4, self.UP, "\r"), 3)
        self.assertEqual(self.pick(4, self.DOWN, "\r", start=3), 0)

    def test_a_number_moves_and_enter_picks_it(self):
        self.assertEqual(self.pick(4, "3", "\r"), 2)
        self.assertEqual(self.pick(4, "3", "2", "\r"), 1)
        self.assertEqual(self.pick(4, "9", "0", "x", "\r"), 0)
        self.assertEqual(self.pick(12, "1", "2", "\r"), 11)

    def test_esc_picks_the_last_option(self):
        self.assertEqual(self.pick(4, "\x1b"), 3)

    def test_colour_is_left_out_with_no_color(self):
        self.pick(2, "\r")
        self.assertIn(f"\x1b[{switcher.ORANGE}m", self.output.getvalue())
        self.output.seek(0)
        self.output.truncate()
        os.environ["NO_COLOR"] = "1"
        console = switcher.Console(self.output, 1, 3, False)
        self.keys("\r")
        console.choose("T", ["a  detail", "Back"], 0)
        self.assertNotRegex(self.output.getvalue(), r"\x1b\[[0-9;]*m")
        self.assertIn("> 1. a  detail", self.output.getvalue())

    def test_each_write_puts_the_console_mode_back(self):
        self.pick(2, "\r")
        self.assertEqual(self.modes.call_args_list[0], mock.call(1, 3 | switcher.ANSI_MODE))
        self.assertEqual(self.modes.call_args_list[-1], mock.call(1, 3))

    def test_unread_text_waits_for_a_key_before_the_screen_is_cleared(self):
        console = self.console(clears=True)
        ask = self.keys("\r", "x", "\r")
        console.choose("T", ["Back"], 0)
        self.assertNotIn("Press any key", self.output.getvalue())
        switcher.Watched(self.output, console).write("Warning: read me\n")
        console.choose("T", ["Back"], 0)
        text = self.output.getvalue()
        self.assertLess(text.index("read me"), text.index("Press any key"))
        self.assertLess(text.index("Press any key"), text.rindex(switcher.CLEAR))
        self.assertEqual(ask.call_count, 3)

    def test_the_main_menu_clears_and_stops_watching_afterwards(self):
        self.real_console()
        self.keys("\x1b")
        ask = self.answers()
        stdout, stderr = sys.stdout, sys.stderr
        self.assertEqual(switcher.main([]), 0)
        self.assertIn(switcher.CLEAR, self.output.getvalue())
        self.assertEqual((sys.stdout, sys.stderr, switcher.console), (stdout, stderr, None))
        ask.assert_not_called()

    def test_ctrl_c_in_a_menu_still_exits_130(self):
        self.real_console()
        self.keys("\x03")
        self.assertEqual(switcher.main([]), 130)
        self.assertIsNone(switcher.console)

    def test_commands_that_forward_or_report_never_clear(self):
        self.real_console()
        self.register("a", "alice")
        self.keys("\x1b")
        for argv in (["codex"], ["list"], ["auto", "off"]):
            self.assertEqual(switcher.main(argv), 0)
        self.assertIn("CODEX", self.output.getvalue())
        self.assertNotIn(switcher.CLEAR, self.output.getvalue())

    def test_the_active_account_is_marked(self):
        self.set_live(self.register("a", "alice"))
        self.register("b", "bob")
        self.answers("4")  # Back
        self.assertEqual(switcher.main(["codex"]), 0)
        self.assertIn("1. a  no reading yet  (active)\n2. b  no reading yet\n", self.output.getvalue())

    def test_pipes_and_nul_are_not_a_console(self):
        self.assertIsNone(switcher.console_mode(io.StringIO()))
        with open(os.devnull) as nul:
            self.assertIsNone(switcher.console_mode(nul))
        self.assertIsNone(switcher.open_console(True))

    def test_without_a_console_menus_are_answered_through_input(self):
        ask = self.answers("8")
        key = self.keys()
        self.assertEqual(switcher.main([]), 0)
        ask.assert_called_once_with("> ")
        key.assert_not_called()
        self.assertNotIn("\x1b", self.output.getvalue())


class CopilotAccountTests(FolderBase):
    HEADER = "// User settings belong in settings.json.\n// Managed automatically.\n"
    HUB = "https://github.com"
    GHE = "https://ghe.example.test"

    def doc(self, active: str = "one", **extra) -> dict:
        hosts = {"one": self.HUB, "two": self.GHE}
        return {
            "firstLaunchAt": "2026-01-01",
            "lastLoggedInUser": {"host": hosts[active], "login": active},
            "loggedInUsers": [
                {"host": self.HUB, "login": "one", "kind": "oauth"},
                {"host": self.GHE, "login": "two", "kind": "oauth"},
                {"host": self.HUB, "login": "borrowed", "kind": "x", "derivedFrom": "gh"},
            ],
            "note": "// not a comment, é",
            **extra,
        }

    def config(self, doc: dict, newline: str = "\n") -> bytes:
        text = self.HEADER + json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        return text.replace("\n", newline).encode("utf-8")

    def write(self, data: bytes) -> None:
        self.paths.copilot_home.mkdir(exist_ok=True)
        self.paths.copilot_config.write_bytes(data)

    def read(self) -> bytes:
        return self.paths.copilot_config.read_bytes()

    def two(self) -> switcher.CopilotAccount:
        return switcher.copilot_accounts(self.paths)[1]

    def test_accounts_are_listed_without_derived_or_malformed_entries(self):
        doc = self.doc()
        doc["loggedInUsers"] += ["text", {"host": self.HUB}, {"host": self.HUB, "login": 5}]
        self.write(self.config(doc))
        accounts = switcher.copilot_accounts(self.paths)
        self.assertEqual(
            [switcher.copilot_label(a) for a in accounts],
            ["one  (active)", f"two  {self.GHE}"],
        )

    def test_a_missing_or_unreadable_file_just_starts_copilot(self):
        for data in (None, b"", b"not json", b"[1]", b'{"loggedInUsers": {}}', b"\xff\xfe"):
            with self.subTest(data):
                self.launched.clear()
                if data is not None:
                    self.write(data)
                self.answers("3")
                self.assertEqual(switcher.main([]), 0)
                self.assertEqual(self.launched, [[sys.executable]])

    def test_picking_changes_only_the_last_user_and_starts_copilot(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(repr(newline)):
                self.launched.clear()
                self.write(self.config(self.doc(), newline))
                self.answers("3", "2")
                self.assertEqual(switcher.main([]), 0)
                self.assertEqual(self.read(), self.config(self.doc("two"), newline))
                self.assertEqual(self.launched, [[sys.executable]])

    def test_a_byte_order_mark_is_kept(self):
        self.write(b"\xef\xbb\xbf" + self.config(self.doc()))
        switcher.use_copilot_account(self.paths, self.two())
        self.assertEqual(self.read(), b"\xef\xbb\xbf" + self.config(self.doc("two")))

    def test_picking_the_active_account_writes_nothing(self):
        data = self.config(self.doc(copilotTokens={}))
        self.write(data)
        write = self.patch(mock.patch.object(switcher, "atomic_write"))
        self.answers("3", "1")
        self.assertEqual(switcher.main([]), 0)
        write.assert_not_called()
        self.assertEqual(self.launched, [[sys.executable]])

    def test_a_file_holding_a_token_is_not_rewritten(self):
        data = self.config(self.doc(copilotTokens={"x": "DUMMY-TOKEN"}))
        self.write(data)
        self.answers("3", "2")
        self.assertEqual(switcher.main([]), 1)
        self.assertEqual((self.read(), self.launched), (data, []))
        self.assertIn("/user switch", self.output.getvalue())
        self.assertNotIn("DUMMY-TOKEN", self.output.getvalue())

    def test_a_link_is_not_rewritten(self):
        data = self.config(self.doc())
        self.write(data)
        account = self.two()
        with mock.patch.object(Path, "is_symlink", return_value=True):
            with self.assertRaisesRegex(switcher.SwitchError, "is a link"):
                switcher.use_copilot_account(self.paths, account)
        self.assertEqual(self.read(), data)

    def test_a_file_that_changed_meanwhile_is_left_alone(self):
        data = self.config(self.doc())
        self.write(data)
        account = self.two()
        write = self.patch(mock.patch.object(switcher, "atomic_write"))
        with mock.patch.object(switcher, "read_optional", side_effect=[data, data + b" "]):
            with self.assertRaisesRegex(switcher.SwitchError, "changed while"):
                switcher.use_copilot_account(self.paths, account)
        write.assert_not_called()

    def test_the_write_is_locked(self):
        data = self.config(self.doc())
        self.write(data)
        with switcher.single_instance(self.paths, "copilot"):
            with self.assertRaisesRegex(switcher.SwitchError, "running for copilot"):
                switcher.use_copilot_account(self.paths, self.two())
        self.assertEqual(self.read(), data)

    def test_a_token_variable_refuses_picking_and_adding(self):
        data = self.config(self.doc())
        self.write(data)
        for name, answer in zip(switcher.COPILOT_TOKEN_VARS, ("2", "3", "1")):
            with self.subTest(name), mock.patch.dict(os.environ, {name: "DUMMY-TOKEN"}):
                self.answers("3", answer)
                self.assertEqual(switcher.main([]), 1)
                self.assertIn(name, self.output.getvalue())
        self.assertEqual((self.read(), self.launched), (data, []))
        self.assertNotIn("DUMMY-TOKEN", self.output.getvalue())

    def test_add_account_runs_copilot_login_and_reloads(self):
        self.write(self.config(self.doc()))

        def run(command):
            self.launched.append(command)
            doc = self.doc()
            doc["loggedInUsers"].append({"host": self.HUB, "login": "three", "kind": "oauth"})
            self.write(self.config(doc))
            return 0

        self.patch(mock.patch.object(switcher, "run_and_wait", side_effect=run))
        self.answers("3", "3", "5", "8")  # Copilot, Add account, Back, Exit

        self.assertEqual(switcher.main([]), 0)

        self.assertEqual(self.launched, [[sys.executable, "login"]])
        self.assertIn("3. three\n4. Add account", self.output.getvalue())

    def test_the_command_line_never_shows_the_picker(self):
        data = self.config(self.doc())
        self.write(data)
        ask = self.answers()
        self.assertEqual(switcher.main(["copilot"]), 0)
        self.assertEqual(switcher.main(["copilot", "--x"]), 0)
        ask.assert_not_called()
        self.assertEqual(self.launched, [[sys.executable], [sys.executable, "--x"]])
        self.assertEqual(self.read(), data)


class RedrawTests(Base):
    UP, DOWN = ConsoleTests.UP, ConsoleTests.DOWN
    keys, real_console, console = ConsoleTests.keys, ConsoleTests.real_console, ConsoleTests.console

    def window(self, columns: int = 80, lines: int = 30) -> mock.Mock:
        size = os.terminal_size((columns, lines))
        return self.patch(mock.patch.object(switcher.shutil, "get_terminal_size", return_value=size))

    def writes(self, console: switcher.Console) -> list[str]:
        written: list[str] = []
        self.patch(mock.patch.object(console, "write", side_effect=written.append))
        return written

    def plain(self, text: str) -> str:
        return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)

    def test_a_key_press_is_one_write_that_repaints_only_what_changed(self):
        console = self.console(clears=True)
        written = self.writes(console)
        self.keys(self.DOWN, "\r")

        console.choose("T", ["first", "second", "third", "Back"], 0)

        frame, repaint, shown = written
        self.assertIn(switcher.CLEAR, frame)
        self.assertIn(switcher.HIDE_CURSOR, frame)
        self.assertEqual(shown, switcher.SHOW_CURSOR)
        self.assertNotIn(switcher.CLEAR, repaint)
        self.assertNotIn(switcher.HOME, repaint)
        rows = frame.count("\n")
        self.assertIn(f"\x1b[{rows}F", repaint)
        self.assertEqual(repaint.count("\n"), rows)
        self.assertIn("> 2. second", self.plain(repaint))
        self.assertIn("1. first", self.plain(repaint))
        for unchanged in ("third", "Back", "Esc: back", "########"):
            self.assertNotIn(unchanged, repaint)

    def test_the_screen_is_cleared_only_at_first_after_a_pause_and_on_resize(self):
        console = self.console(clears=True)
        size = self.window()
        written = self.writes(console)
        self.keys("\r", "\r", "x", "\r", "\r")

        def opening() -> str:
            written.clear()
            console.choose("T", ["Back"], 0)
            return "".join(written)

        self.assertIn(switcher.CLEAR, opening())
        second = opening()
        self.assertNotIn(switcher.CLEAR, second)
        self.assertIn(switcher.HOME, second)
        console.unread = True
        self.assertIn(switcher.CLEAR, opening())
        size.return_value = os.terminal_size((60, 20))
        self.assertIn(switcher.CLEAR, opening())

    def test_the_cursor_comes_back_however_the_menu_ends(self):
        console = self.console()
        for key, error in (("\x03", KeyboardInterrupt), ("\x1a", EOFError), ((OSError(),), OSError)):
            with self.subTest(error.__name__):
                written = self.writes(console)
                self.keys(key)
                with self.assertRaises(error):
                    console.choose("T", ["Back"], 0)
                self.assertEqual(written[-1], switcher.SHOW_CURSOR)

    def test_a_short_window_drops_the_mark_then_scrolls(self):
        console = self.console()
        self.window(80, 8)
        options = [f"account{number:02}" for number in range(20)] + ["Back"]
        top = 0
        for selected in (0, 4, 12, 20, 19, 3, 0):
            with self.subTest(selected):
                rows, top = console.frame("T", options, (), "", selected, top)
                text = self.plain("\n".join(rows))
                self.assertEqual(len(rows), 7)
                self.assertIn(f"> {selected + 1}. {options[selected]}", text)
                self.assertIn(f"{selected + 1}/21", text)
                self.assertNotIn("########", text)
        rows, _ = console.frame("T", ["a", "Back"], (), "", 0, 0)
        self.assertNotIn("########", self.plain("\n".join(rows)))
        self.window(80, 30)
        rows, _ = console.frame("T", ["a", "Back"], (), "", 0, 0)
        self.assertIn("########", self.plain("\n".join(rows)))

    def test_long_lines_are_cut_into_counted_rows_without_losing_text(self):
        console = self.console()
        self.window(30, 40)
        label = "main  " + "quota " * 12 + "(active)"

        rows, _ = console.frame("T", [label, "Back"], (), "", 1, 0)

        self.assertTrue(all(len(self.plain(row)) <= 29 for row in rows), rows)
        self.assertIn(f"  1. {label}", "".join(self.plain(row) for row in rows))

    def test_menus_describe_their_items_within_80_columns(self):
        self.real_console()
        self.keys("7", "\r", "\x1b", "\x1b")  # Tune, Back, Exit

        self.assertEqual(switcher.main([]), 0)

        text = self.plain(self.output.getvalue())
        for said in ("use the account with most quota", "shorter answers, notes, model",
                     "drop filler words", "tokens per request, recent sessions"):
            self.assertIn(said, text)
        self.assertTrue(all(len(line) <= 79 for line in text.splitlines()), text)

    def test_descriptions_are_grey_and_plain_with_no_color(self):
        console = self.console()
        rows, _ = console.frame("T", ["one", "Back"], ["what it does"], "a note", 0, 0)
        grey = f"\x1b[{switcher.DIM}m"
        self.assertIn(f"{grey}  what it does", "\n".join(rows))
        self.assertIn(f"{grey}a note", "\n".join(rows))
        console.colour = False
        rows, _ = console.frame("T", ["one", "Back"], ["what it does"], "a note", 0, 0)
        self.assertIn("> 1. one  what it does", rows)
        self.assertNotIn("\x1b", "".join(rows))

    def test_without_a_console_there_are_no_descriptions(self):
        self.answers("7", "6", "8")  # Tune, Back, Exit
        self.assertEqual(switcher.main([]), 0)
        for said in ("use the account with most quota", "drop filler words"):
            self.assertNotIn(said, self.output.getvalue())


class ManageCopilotTests(FolderBase):
    write, config, doc = (
        CopilotAccountTests.write,
        CopilotAccountTests.config,
        CopilotAccountTests.doc,
    )
    HEADER, HUB, GHE = CopilotAccountTests.HEADER, CopilotAccountTests.HUB, CopilotAccountTests.GHE

    def test_copilot_accounts_are_listed_and_never_removed(self):
        self.write(self.config(self.doc()))
        data = self.paths.copilot_config.read_bytes()
        self.answers("5", "1", "4", "8")  # Manage, pick an account, Back, Exit

        self.assertEqual(switcher.main([]), 0)

        text = self.output.getvalue()
        self.assertIn(
            f"1. Copilot: one  (active)\n2. Copilot: two  {self.GHE}\n"
            "3. Add Copilot account\n4. Back\n",
            text,
        )
        self.assertIn(switcher.COPILOT_REMOVAL, text)
        self.assertEqual(self.paths.copilot_config.read_bytes(), data)
        self.assertEqual(self.launched, [])

    def test_add_is_offered_with_no_accounts(self):
        self.answers("5", "1", "2", "8")  # Manage, Add, Back, Exit
        self.assertEqual(switcher.main([]), 0)
        self.assertEqual(self.launched, [[sys.executable, "login"]])

    def test_add_is_not_offered_without_copilot(self):
        self.patch(mock.patch.object(switcher, "installed", return_value=False))
        self.answers("5", "1", "8")  # Manage, Back, Exit
        self.assertEqual(switcher.main([]), 0)
        self.assertNotIn("Add Copilot account", self.output.getvalue())

    def test_a_token_variable_refuses_adding(self):
        self.answers("5", "1")
        with mock.patch.dict(os.environ, {"GH_TOKEN": "DUMMY-TOKEN"}):
            self.assertEqual(switcher.main([]), 1)
        self.assertEqual(self.launched, [])
        self.assertIn("GH_TOKEN", self.output.getvalue())
        self.assertNotIn("DUMMY-TOKEN", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
