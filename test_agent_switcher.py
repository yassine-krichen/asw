"""Everything runs in temp folders with dummy tokens. The real Codex is never started."""

import ast
import base64
import contextlib
import io
import json
import os
import re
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
            # Safety net: an unpatched launch runs Python, never the real Codex.
            "CODEX_SWITCHER_EXE": sys.executable,
            "AGY_SWITCHER_EXE": sys.executable,
        }
        self.patch(mock.patch.dict(os.environ, env))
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


UNUSED_PATHS = switcher.Paths(Path("no-such-codex-home"), Path("no-such-data"))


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
        # Manage accounts, pick it, confirm, Back, Exit
        self.answers("3", "1", "y", "1", "5")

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
            return "5"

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
            self.answers("3", "2", "y", "1", "y")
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
        self.answers("5", "2", "2")  # Exit the main menu, Back from agy, Back from Codex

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
        self.answers("3", "2", "y", "2", "5")

        self.assertEqual(switcher.main([]), 0)

        text = self.output.getvalue()
        self.assertIn("Codex: c", text)
        self.assertIn("Antigravity: g  alice@example.test  (active)", text)
        self.assertIsNone(self.saved("g"))
        self.assertEqual(self.live_agy(), make_agy("alice"))
        self.assertEqual(switcher.load_agy_accounts(self.paths), [])
        self.assertEqual(self.snapshot("c"), codex)

    def test_main_menu_opens_the_antigravity_menu(self):
        self.answers("2", "2", "5")  # Antigravity, Back, Exit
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
    def acl_trustees(self, path: Path) -> list[str]:
        dump = self.root / "acl.txt"
        subprocess.run(
            [str(switcher.SYSTEM32 / "icacls.exe"), str(path), "/save", str(dump)],
            capture_output=True,
            check=True,
        )
        sddl = dump.read_text(encoding="utf-16-le")
        return re.findall(r"\([^;]*;[^;]*;[^;]*;[^;]*;[^;]*;([^)]+)\)", sddl)

    def test_switcher_files_are_accessible_to_the_current_user_only(self):
        self.register("a", "alice")
        switcher.set_auto(self.paths, True)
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
                self.assertEqual(self.acl_trustees(path), [switcher.current_sid()])

    def test_live_auth_keeps_the_codex_folder_permissions(self):
        self.register("a", "alice")
        inherited = self.paths.codex_home / "reference"
        inherited.touch()

        switcher.switch_account(self.paths, "a")

        self.assertEqual(
            self.acl_trustees(self.paths.live_auth), self.acl_trustees(inherited)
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
        self.answers("4", "4", "5")  # on, off, Exit
        self.assertEqual(switcher.main([]), 0)
        text = self.output.getvalue()
        self.assertLess(text.index("Auto account: off"), text.index("Auto account: on"))
        self.assertFalse(switcher.auto_enabled(self.paths))

    def test_auto_picks_the_account_with_the_most_headroom_without_a_menu(self):
        self.two_accounts()
        self.preset("a", make_reading(10))
        self.preset("b", make_reading(3))
        switcher.set_auto(self.paths, True)
        calls = self.fake_codex({"a": 5, "b": 5})
        ask = self.answers()

        self.assertEqual(switcher.main(["codex", "--x"]), 0)

        ask.assert_not_called()
        self.assertEqual(calls, [("b", ["--x"])])
        self.assertIn("Auto account: b (7d 3%)", self.output.getvalue())

    def test_an_account_without_a_reading_counts_as_free(self):
        self.two_accounts()
        self.preset("a", make_reading(10))
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
        calls = self.fake_codex({"a": 100, "b": 100, "c": 100})
        self.answers()

        self.assertEqual(switcher.main(["codex"]), 0)

        self.assertEqual([name for name, _ in calls], ["a", "b", "c"])
        self.assertIn("No other account has headroom.", self.output.getvalue())

    def test_only_a_plain_start_is_continued_automatically(self):
        self.two_accounts()
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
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
        switcher.set_auto(self.paths, True)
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


if __name__ == "__main__":
    unittest.main()
