"""End-to-end smoke run of `asw` in temp folders: dummy tokens, a fake Codex, no network.

Run with the real interpreter: python smoke_test.py
It runs main() in-process with CODEX_HOME / LOCALAPPDATA / APPDATA pointing at a temp folder
(set after start-up, so nothing is launched through the Windows `python` alias with a changed
LOCALAPPDATA). The fake Codex is this same python.exe: a sitecustomize module on PYTHONPATH
answers for it and exits before Python looks for a script. Antigravity is not exercised here
because it has no fake; the unit tests cover it.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

import agent_switcher as switcher
from test_agent_switcher import make_auth

FAKE_CODEX = '''
import json, os, sys, time, uuid
state = os.environ.get("FAKE_CODEX_STATE")
if state:
    home = os.environ["CODEX_HOME"]
    with open(os.path.join(home, "auth.json")) as handle:
        who = json.load(handle)["tokens"]["access_token"].split("-")[2]
    with open(state) as handle:
        used = json.load(handle)[who]
    thread = str(uuid.uuid4())
    with open(state + ".calls", "a") as handle:
        handle.write(json.dumps([who, sys.orig_argv[1:], thread]) + "\\n")
    folder = os.path.join(home, "sessions", "2026", "12", "09")
    os.makedirs(folder, exist_ok=True)
    limits = {"primary": {"used_percent": used, "window_minutes": 10080,
                          "resets_at": int(time.time()) + 3 * 86400},
              "secondary": None, "plan_type": "plus", "rate_limit_reached_type": None}
    event = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}
    with open(os.path.join(folder, "rollout-2026-12-09T10-00-00-" + thread + ".jsonl"), "w") as h:
        h.write(json.dumps(event) + "\\n")
    os._exit(0)
'''

failures: list[str] = []


def check(label: str, condition: bool) -> None:
    print(f"  [{'ok' if condition else 'FAIL'}] {label}")
    if not condition:
        failures.append(label)


def run_asw(*argv: str, answers: tuple[str, ...] = ()) -> tuple[int, str]:
    """main() with scripted menu answers; returns the exit code and everything printed."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with mock.patch("builtins.input", side_effect=list(answers)):
            code = switcher.main(list(argv))
    return code, out.getvalue() + err.getvalue()


def show(title: str, text: str) -> None:
    print(f"\n$ {title}")
    print(text.rstrip() or "(no output)")


def calls_of(state: Path) -> list[list]:
    log = Path(f"{state}.calls")
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="asw-smoke-"))
    fake_dir, state = root / "fake", root / "plan.json"
    fake_dir.mkdir()
    (fake_dir / "sitecustomize.py").write_text(FAKE_CODEX)
    os.environ.update(
        CODEX_HOME=str(root / "codex"),
        LOCALAPPDATA=str(root / "local"),
        APPDATA=str(root / "roaming"),
        USERPROFILE=str(root / "home"),
        CODEX_SWITCHER_EXE=sys.executable,
        AGY_SWITCHER_EXE=sys.executable,
        COPILOT_SWITCHER_EXE=sys.executable,
        OPENCODE_SWITCHER_EXE=sys.executable,
        COPILOT_HOME=str(root / "copilot"),
        XDG_CONFIG_HOME=str(root / "config"),
        PYTHONPATH=str(fake_dir),
        FAKE_CODEX_STATE=str(state),
    )
    # Real process list or credential store must not matter: nothing here touches either.
    mock.patch.object(switcher, "query_processes", return_value=[]).start()
    mock.patch.object(switcher, "cred_read", return_value=None).start()  # doctor looks, never writes
    print(f"sandbox: {root}")

    code, text = run_asw("--version")
    show("asw --version", text)
    check("--version prints the number", code == 0 and text == f"asw {switcher.__version__}\n")
    show("asw --help", run_asw("--help")[1])
    check("--help exits 0", run_asw("--help")[0] == 0)
    check("unknown command exits 2", run_asw("bogus")[0] == 2)

    paths = switcher.default_paths()
    paths.codex_home.mkdir(parents=True)
    switcher.prepare_data_dir(paths)
    for name, user in (("main", "alice"), ("sec", "bob")):
        data = make_auth(user)
        switcher.register_account(paths, name, switcher.parse_auth(data), data)
    paths.live_auth.write_bytes(make_auth("alice"))
    state.write_text(json.dumps({"alice": 10, "bob": 40}))

    code, text = run_asw("list")
    show("asw list (nothing run yet)", text)
    check("list shows both accounts without readings", text.count("no reading yet") == 2)

    print("\n== auto off: pick main, it ends at 100%")
    state.write_text(json.dumps({"alice": 100, "bob": 40}))
    code, text = run_asw("codex", answers=("1",))
    show("asw codex  (answer 1)", text)
    check("exit code 0", code == 0)
    check("limit hint names the thread", "Continue elsewhere: asw codex resume " in text)
    check("ran once on main", [c[0] for c in calls_of(state)] == ["alice"])

    code, text = run_asw("list")
    show("asw list", text)
    check("list shows main at 100%", "7d 100%" in text and "plus" in text)

    print("\n== auto on: toggle, then run")
    check("auto on exits 0", run_asw("auto", "on")[0] == 0)
    check("setting stored", switcher.auto_enabled(paths))
    state.write_text(json.dumps({"alice": 100, "bob": 40}))
    code, text = run_asw("codex")
    show("asw codex  (auto on; main is at its limit)", text)
    calls = calls_of(state)[1:]
    check("auto started on sec, the account with headroom", [c[0] for c in calls] == ["bob"])
    check("a limit hit is not reached on sec", "hit" not in text)

    print("\n== auto on: main's window has reset, so it is the free one again")
    # main's window resets in the past, so its headroom is whole again.
    usage = json.loads(paths.usage("codex").read_text())
    for window in usage["accounts"]["main"]["reading"]["windows"]:
        window["resets_at"] = 1
    paths.usage("codex").write_text(json.dumps(usage))
    state.write_text(json.dumps({"alice": 20, "bob": 100}))
    before = len(calls_of(state))
    code, text = run_asw("codex")
    show("asw codex  (main reset, sec at 40%)", text)
    calls = calls_of(state)[before:]
    check("started on main (reset window = full headroom)", calls and calls[0][0] == "alice")

    print("\n== auto on: first account hits its limit, second resumes the thread")
    state.write_text(json.dumps({"alice": 100, "bob": 5}))
    usage = json.loads(paths.usage("codex").read_text())
    usage["accounts"]["sec"]["reading"]["windows"][0]["used"] = 90
    usage["accounts"]["main"]["reading"]["windows"][0]["resets_at"] = 1
    paths.usage("codex").write_text(json.dumps(usage))
    before = len(calls_of(state))
    code, text = run_asw("codex")
    show("asw codex", text)
    calls = calls_of(state)[before:]
    check("two runs: main, then sec", [c[0] for c in calls] == ["alice", "bob"])
    check(
        "second run is `resume <thread of the first>`",
        len(calls) == 2 and calls[1][1] == ["resume", calls[0][2]],
    )
    check("switching message printed", "Switching to sec and resuming." in text)
    check(
        "live login ended as sec",
        switcher.live_codex_name(paths, switcher.load_accounts(paths)) == "sec",
    )

    print("\n== auto off again")
    check("auto off exits 0", run_asw("auto", "off")[0] == 0)
    code, text = run_asw("list")
    show("asw list", text)
    check("list says auto is off", "Auto account: off" in text)

    print("\n== tune: brief + terse text, the status line; then the auto resume carries a prompt")
    config_before = '# mine\nmodel = "x"\n'
    paths.config.write_text(config_before)
    code, text = run_asw("tune", answers=("1", "y", "2", "y", "3", "y", "5", "6"))
    show("asw tune  (1 y, 2 y, 3 y, 5, 6)", text)
    block = paths.codex_instructions.read_text()
    plugin = paths.agy_tune_dir / "rules" / "AGENTS.md"
    check("Codex file has the block with both items", "tune start: brief, terse" in block)
    check("agy plugin has the same block", plugin.exists() and plugin.read_text() == block)
    check("status line added and marked", "# added by asw tune" in paths.config.read_text())
    check("token report printed", "not a benchmark" in text)
    state.write_text(json.dumps({"alice": 10, "bob": 100}))  # sec is live, so it starts and hits
    usage = json.loads(paths.usage("codex").read_text())
    for name in usage["accounts"]:
        usage["accounts"][name]["reading"] = None
    paths.usage("codex").write_text(json.dumps(usage))
    before = len(calls_of(state))
    check("auto on", run_asw("auto", "on")[0] == 0)
    code, text = run_asw("codex")
    show("asw codex  (auto on, brief rules on)", text)
    calls = calls_of(state)[before:]
    check(
        "resume carries the HANDOFF prompt",
        len(calls) == 2 and calls[1][1] == ["resume", calls[0][2], switcher.RESUME_PROMPT],
    )
    code, text = run_asw("doctor")
    show("asw doctor", text)
    check("doctor prints ok/warn lines", "ok   Python" in text and "tune: brief, terse" in text)
    check("doctor shows no tokens", "DUMMY" not in text)
    run_asw("tune", answers=("1", "y", "2", "y", "3", "y", "6"))
    check("tune off removes the block and the plugin", not paths.codex_instructions.exists()
          and not paths.agy_tune_dir.exists())
    # The credential-store line is added by the first switch, not by tune.
    check(
        "tune off leaves config.toml as it was (comments kept, no tui table)",
        '# mine\nmodel = "x"' in paths.config.read_text().replace("\r\n", "\n")
        and "tui" not in paths.config.read_text(),
    )

    leftovers = [
        p
        for p in paths.data.rglob("*")
        if p.is_file() and p.parent != paths.auth_dir and "DUMMY" in p.read_text(errors="ignore")
    ]
    check("no dummy token outside the saved logins", not leftovers)
    shutil.rmtree(root, ignore_errors=True)
    print(f"\n{'FAILED: ' + ', '.join(failures) if failures else 'all smoke checks passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
