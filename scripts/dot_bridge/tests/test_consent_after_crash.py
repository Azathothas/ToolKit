# SPDX-License-Identifier: 0BSD
# ruff: noqa: F811
"""A consent to spend other credits that somebody took back stays taken back, whatever file is old, gone or damaged."""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import psutil
import pytest
from ports import free_port
from test_codex_reserve import CODEX_MODEL, DOT_MODEL, clock, h, reserve  # noqa: F401
from test_limit_wait import PATH, until
from test_pool_fallback import enabled, pause  # noqa: F401

from dot_bridge import gateway, gateway_restart
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error

GIVEN = dict(port=1234, mode="worker", dot_pool="pair", allow_codex_credits=True, codex_fallback_model=CODEX_MODEL)
INSTANCE = "a" * 32


def settings(**values):
    return gateway.gateway_settings(**(values or dict(port=1234, mode="worker", dot_pool="pair")), environ={})[0]


ON, OFF = settings(**GIVEN, codex_models=("other",), codex_accounts=("a", "b")), settings()


class Process:
    """A gateway process that only notes its arguments."""

    begun, alive = [], True

    def __init__(self, args, listener, **options):
        Process.begun.append(list(args))
        home = args[1]
        self.control = SimpleNamespace(recv_bytes=lambda: f"1234 {home}".encode(), send_bytes=lambda data: None)
        self.proc = SimpleNamespace(
            poll=lambda: None if Process.alive else 1, returncode=1, wait=lambda timeout=None: 1
        )
        self.resources = SimpleNamespace(close=lambda: None)

    def start(self):
        pass

    def replace(self, args, deadline, overrides=None):
        return Process(args, None)

    def begin_drain(self, *args):
        return True


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_restart, "Generation", Process)
    Process.begun, Process.alive = [], True
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    write(root, ON, ON)
    yield tmp_path
    Process.alive = False


def write(root, record=None, saved=None):
    if record:
        row = dict(instance=INSTANCE, port=1234, mode=record.mode, version=gateway.RECORD_VERSION)
        (root / "managed.json").write_text(json.dumps(dict(row, settings=record.serve_settings())))
    if saved:
        (root / "gateway-settings.json").write_text(json.dumps(saved.serve_settings()))


def begin(home, first=ON, crashes=0):
    Process.alive = True
    args = ["--codex-home", str(home), "serve", *gateway.serve_argv(first, home / ".dot_bridge")]
    runs = threading.Thread(
        target=gateway_restart.supervise, args=(args,), kwargs=dict(alone=True, crashes=crashes, instance=INSTANCE)
    )
    runs.start()
    until(lambda: list((home / ".dot_bridge").glob("restart-1234.json")))
    return runs


def crash(runs):
    Process.alive = False
    runs.join(10)
    assert not runs.is_alive()


def spends():
    """Each started process: does it have any argument for Codex credits?"""
    words = ("--allow-codex-credits", "--codex-model", "--codex-fallback-model", "subagent")
    return [any(word in args for word in words) for args in Process.begun]


def test_a_crash_keeps_what_both_files_allow(home):
    crash(begin(home, crashes=1))
    assert spends() == [True]
    (args,) = Process.begun
    assert args[args.index("--codex-fallback-model") + 1] == CODEX_MODEL
    assert args[args.index("--codex-accounts") + 1] == "a,b"


def test_a_restart_without_the_saved_file_keeps_the_last_word(home):
    root = home / ".dot_bridge"
    runs = begin(home)
    write(root, saved=OFF)
    gateway_restart.request_restart(home, 1234)
    (root / "gateway-settings.json").unlink()
    gateway_restart.request_restart(home, 1234)
    crash(runs)
    assert spends() == [True, False, False]


def test_an_old_record_does_not_count_alone(home, monkeypatch):
    """The record could not be written at the restart that took the consent back. Then the gateway crashed."""
    root = home / ".dot_bridge"
    runs = begin(home)
    write(root, saved=OFF)
    real = gateway_restart.atomic_write_text

    def refused(path, *args, **kwargs):
        if path.name == "managed.json":
            raise PermissionError("another program has it open")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(gateway_restart, "atomic_write_text", refused)
    gateway_restart.request_restart(home, 1234)
    crash(runs)
    crash(begin(home, crashes=1))
    assert spends() == [True, False, False]


@pytest.mark.parametrize("saved", ["gone", "damaged", "less"])
def test_a_crash_takes_the_smaller_of_the_two(home, saved):
    root = home / ".dot_bridge"
    if saved == "gone":
        (root / "gateway-settings.json").unlink()
    elif saved == "damaged":
        (root / "gateway-settings.json").write_text("{")
    else:
        write(root, saved=settings(**GIVEN, codex_accounts=("a", "c"), codex_daily_limit=3))
    crash(begin(home, crashes=1))
    (args,) = Process.begun
    assert spends() == [saved == "less"]
    if saved == "less":
        assert "--codex-model" not in args and args[args.index("--codex-accounts") + 1] == "a"
        assert args[args.index("--codex-daily-limit") + 1] == "3"


@pytest.mark.parametrize("record", ["{", "[]", "null", '{"instance": 5}', "wrong type", "no settings"])
def test_a_damaged_record_never_stops_a_gateway(home, record):
    root = home / ".dot_bridge"
    row = json.loads((root / "managed.json").read_text())
    if record == "wrong type":
        record = json.dumps(dict(row, settings=dict(row["settings"], codex_accounts=5)))
    if record == "no settings":
        record = json.dumps(dict(row, settings=7))
    (root / "managed.json").write_text(record)
    crash(begin(home, crashes=1))
    assert spends() == [False]
    # The same damage at a graceful restart: it goes on with the saved settings, or as before.
    runs = begin(home)
    try:
        gateway_restart.request_restart(home, 1234)
    except gateway_restart.BridgeError as exc:
        assert "goes on as before" in str(exc)
    assert runs.is_alive()
    crash(runs)


CODEX_ONLY = settings(port=1234, mode="subagent", allow_codex_credits=True)


@pytest.mark.parametrize(
    ("record", "saved", "pays"),
    [
        (CODEX_ONLY, CODEX_ONLY, "codex"),
        ("{", CODEX_ONLY, "nobody"),
        (CODEX_ONLY, None, "nobody"),
        ("{", None, "nobody"),
        ("{", OFF, "dot"),
        (CODEX_ONLY, OFF, "dot"),
        (OFF, None, "dot"),
        (OFF, CODEX_ONLY, "nobody"),
        ("{", ON, "dot"),
        (ON, None, "dot"),
    ],
)
def test_nobody_pays_with_what_nobody_chose(home, record, saved, pays):
    root = home / ".dot_bridge"
    (root / "gateway-settings.json").unlink()
    write(root, None if record == "{" else record, saved)
    if record == "{":
        (root / "managed.json").write_text(record)
    for _ in range(2):  # Also after another crash: what the gateway wrote itself is nobody's word.
        crash(begin(home, CODEX_ONLY, crashes=1))
        row = json.loads((root / "managed.json").read_text())
        note = row.get("after_crash") or {}
        assert spends()[-1] is (pays == "codex") and (note.get("pays") == "nobody") is (pays == "nobody")
        if pays == "nobody":
            assert note["command"].startswith("dot_bridge gateway start") and "crashed" in note["why"]
            assert ("--port 1234" in note["command"]) is (saved is None)
        assert gateway._read_record(root / "managed.json")["instance"] == INSTANCE
    if ON in (record, saved):
        assert note["pays"] == "dot" and ("restart" if saved else "configure") in note["command"]


def test_a_crash_during_the_start_keeps_what_was_asked(home):
    """Its settings are saved only after the first answer. Until then the record alone counts."""
    root = home / ".dot_bridge"
    (root / "gateway-settings.json").unlink()
    write(root, CODEX_ONLY)
    row = json.loads((root / "managed.json").read_text())
    (root / "managed.json").write_text(json.dumps(dict(row, starting=True)))
    crash(begin(home, CODEX_ONLY, crashes=1))
    assert spends() == [True]


def test_the_mark_of_a_start_does_not_outlive_what_was_saved_since(home):
    """The program that started the gateway ended early, so the mark stayed. Then somebody took the consent back."""
    root = home / ".dot_bridge"
    (root / "gateway-settings.json").unlink()
    row = json.loads((root / "managed.json").read_text())
    (root / "managed.json").write_text(json.dumps(dict(row, starting=True)))
    os.utime(root / "managed.json", ns=(1, time.time_ns() - 10**9))
    write(root, saved=OFF)
    crash(begin(home, crashes=1))
    assert spends() == [False] and "starting" not in json.loads((root / "managed.json").read_text())


def test_a_graceful_restart_does_not_open_a_gateway_that_nobody_pays_for(home):
    root = home / ".dot_bridge"
    for name in ("managed.json", "gateway-settings.json"):
        (root / name).unlink()
    runs = begin(home, CODEX_ONLY, crashes=1)
    with pytest.raises(gateway_restart.BridgeError, match="nobody knows who may pay.*dot_bridge gateway start --port"):
        gateway_restart.request_restart(home, 1234)
    assert len(Process.begun) == 1 and runs.is_alive()
    write(root, saved=OFF)  # The user chooses Dot.
    gateway_restart.request_restart(home, 1234)
    assert len(Process.begun) == 2 and "after_crash" not in json.loads((root / "managed.json").read_text())
    crash(runs)


@pytest.mark.parametrize("since", ["nothing", "a newer one", "one of another gateway"])
def test_the_memory_never_covers_a_newer_record(home, monkeypatch, since):
    """A write failed. Before the next try somebody else wrote the file."""
    path = home / ".dot_bridge/managed.json"
    known = gateway_restart._Known(path, INSTANCE)
    row = json.loads(path.read_text())
    real = gateway_restart.atomic_write_text

    def refused(*args, **kwargs):
        raise PermissionError("another program has it open")

    monkeypatch.setattr(gateway_restart, "atomic_write_text", refused)
    assert not known.put(dict(row, code_version="from memory"))
    monkeypatch.setattr(gateway_restart, "atomic_write_text", real)
    if since != "nothing":
        other = dict(row, code_version="newer", **({} if since == "a newer one" else {"instance": "b" * 32}))
        path.write_text(json.dumps(other))
    known.check()
    now = json.loads(path.read_text())
    assert now["code_version"] == ("from memory" if since == "nothing" else "newer")
    assert now["instance"] == ("b" * 32 if since == "one of another gateway" else INSTANCE)


@pytest.mark.parametrize("damage", ["{", "gone", "wrong type", "no port"])
def test_a_running_gateway_writes_its_damaged_record_again(home, damage):
    path = home / ".dot_bridge/managed.json"
    good = path.read_text()
    runs = begin(home)
    if damage == "gone":
        path.unlink()
    else:
        row = json.loads(good)
        broken = dict(row, settings=dict(row["settings"], codex_models=5))
        if damage == "no port":
            broken = {k: v for k, v in row.items() if k != "port"}
        path.write_text("{" if damage == "{" else json.dumps(broken))
    until(lambda: path.is_file() and path.read_text() == good, 10)
    # The record of another gateway is not ours.
    other = json.dumps(dict(json.loads(good), instance="b" * 32))
    path.write_text(other)
    time.sleep(1.5)
    assert path.read_text() == other
    crash(runs)


def family(pid):
    """The supervisor of the listener and the listener, below the process that holds the gateway."""
    return [p for p in psutil.Process(pid).children(recursive=True) if "gateway_restart" in " ".join(p.cmdline())]


@pytest.mark.parametrize("mode", ["subagent", "worker"])
def test_a_real_gateway_says_why_nobody_pays(tmp_path, mode):
    """The whole way: both processes die, the record is damaged, and one command repairs it."""
    root, port = tmp_path / ".dot_bridge", free_port()
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "NO_PROXY": "*", "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url}
    consent = ["--allow-codex-credits"] if mode == "subagent" else []

    def command(*args):
        cmd = [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path), *args, "--json"]
        done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    def ask():
        token = (root / "managed-token.txt").read_text().strip()
        headers = {"Authorization": f"Bearer {token}"}
        body = dict(model=CODEX_MODEL, input="hello")
        return httpx.post(url + PATH, json=body, headers=headers, timeout=60, trust_env=False).text

    command("install-provider", "--set-default", "--port", str(port))
    assert command("gateway", "start", "--port", str(port), "--mode", mode, *consent)["healthy"]
    try:
        record = json.loads((root / "managed.json").read_text())
        assert "starting" not in record
        assert "nobody knows who may pay" not in ask()
        # First only the listener dies. Its supervisor still knows the record and writes it again.
        begun = family(record["pid"])
        (root / "managed.json").write_text("{")
        max(begun, key=lambda p: p.create_time()).kill()
        until(lambda: psutil.Process(record["pid"]).is_running() and command("gateway", "status")["healthy"], 60)
        assert json.loads((root / "managed.json").read_text()) == record
        # Then both die, so the word of the saved settings is the only one left.
        begun = family(record["pid"])
        for proc in begun:
            proc.suspend()
        (root / "managed.json").write_text("{")
        for proc in begun:
            proc.kill()

        def back():
            try:
                return command("gateway", "status")["healthy"]
            except AssertionError:
                return False

        until(back, 60)
        status, text = command("gateway", "status"), ask()
        if mode == "worker":
            assert "after_crash" not in status and "nobody knows who may pay" not in text
            return
        repair = "dot_bridge gateway start --allow-codex-credits"
        assert status["after_crash"]["pays"] == "nobody" and status["after_crash"]["command"] == repair
        assert repair in status["advisories"][0]
        assert "nobody knows who may pay" in text and repair in text
        assert repair in (root / "gateway-child.log").read_text(errors="replace")
        again = command("gateway", "start", "--allow-codex-credits")
        assert again["healthy"] and again["mode"] == "subagent"
        assert "after_crash" not in command("gateway", "status") and "nobody knows who may pay" not in ask()
    finally:
        command("gateway", "stop")


def test_a_lost_turn_of_codex_binds_its_words_for_an_hour_only(enabled, monkeypatch):
    from dot_bridge.pool_credits import Fallback

    r = enabled
    monkeypatch.setattr(Fallback, "forget", lambda self, attempt: None)
    r.h.post(PATH, dict(model=DOT_MODEL, input="ping"), {})
    pause(r)
    r.h.post(PATH, dict(model=DOT_MODEL, input="pong"), {})
    with r.h.server.state.dot_pool._store.transaction() as db:
        rows = dict(db.execute("SELECT payer, expires FROM pool_submissions").fetchall())
    hours = {payer: round((expires - time.time()) / 3600, 1) for payer, expires in rows.items()}
    assert hours == {"dot": 1 + round(r.h.server.state.config.worker_turn_timeout_s / 3600, 1), "codex": 1.0}


def test_the_refusal_of_dot_has_no_words_of_codex(enabled, caplog):
    r = enabled
    pause(r)

    def full(*args, **kwargs):
        raise _unwrap_asb_error(RPC_METHODS["ADD_USER_MESSAGE"], 429, {"code": 429, "message": "Too many requests"})

    r.h.asb.add_user_message = full
    with caplog.at_level(logging.WARNING, logger="dot_bridge.pool_credits"):
        error = r.ask("one", DOT_MODEL).json()["error"]
    assert "is paused" in error["message"] and "AddUserMessage" not in str(error)
    assert "did not go on with Codex credits" in caplog.text and "AddUserMessage" in caplog.text
