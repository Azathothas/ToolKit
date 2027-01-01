# SPDX-License-Identifier: 0BSD
# ruff: noqa: F811
"""A consent to spend other credits that somebody took back stays taken back, whatever file is old, gone or damaged."""

import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest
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


def test_a_gateway_for_codex_only_serves_dot_after_a_crash_without_a_record(home):
    first = settings(port=1234, mode="subagent", allow_codex_credits=True)
    write(home / ".dot_bridge", first, first)
    crash(begin(home, first, crashes=1))
    (home / ".dot_bridge/managed.json").write_text("{")
    crash(begin(home, first, crashes=1))
    assert spends() == [True, False]
    args = Process.begun[-1]
    assert args[args.index("--force-plane") + 1] == "worker" and args[args.index("--fallback-plane") + 1] == "none"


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
