# SPDX-License-Identifier: 0BSD
"""Credential age, opt-in maintenance and concurrent rotation on synthetic homes."""

import argparse
import datetime as dt
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace

import httpx
import pytest
from filelock import FileLock

from dot_bridge import auth, gateway, idle_refresh, runtime_env
from dot_bridge.errors import AuthError, ValidationError
from dot_bridge.idle_refresh import IdleRefresh

DAY = 86400
START = 1_800_000_000


def stamp(when):
    return dt.datetime.fromtimestamp(when, dt.UTC).isoformat()


class Clock:
    now = START

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def home(tmp_path, monkeypatch):
    # Only synthetic data in a disposable fixture, including in child processes.
    path = tmp_path / "login.fixture"
    path.write_text(
        json.dumps(
            dict(account_id="sample", access_token="first", refresh_token="fake", last_refresh=stamp(START - DAY))
        )
    )

    def load(root):
        file = root / path.name
        return auth._credentials(json.loads(file.read_text()), file)

    monkeypatch.setattr(auth, "load_auth_file", load)
    monkeypatch.setattr(idle_refresh, "load_auth_file", load)
    return tmp_path


@pytest.mark.parametrize(
    "value, status, days",
    [
        (None, "unknown", None),
        (123, "unknown", None),
        ([], "unknown", None),
        ("private-invalid-value", "unknown", None),
        ("2026-02-29T12:00:00Z", "unknown", None),
        ("2026-01-01", "unknown", None),
        ("2026-01-01T12:00:00", "unknown", None),
        (stamp(START + 0.01), "clock_skew", None),
        (stamp(START), "known", 0),
        (stamp(START - DAY * 2.5), "known", 2.5),
        (
            dt.datetime.fromtimestamp(START - DAY, dt.timezone(dt.timedelta(hours=5, minutes=45))).isoformat(),
            "known",
            1,
        ),
    ],
)
def test_doctor_age(tmp_path, monkeypatch, value, status, days):
    monkeypatch.setattr(time, "time", lambda: START)
    creds = auth._credentials(dict(account_id="x", access_token="private-test", last_refresh=value), tmp_path)
    safe = creds.to_safe_dict()
    assert safe["last_refresh_status"] == status
    assert safe["last_refresh_days"] == days
    assert safe["last_refresh_advisory"] == creds.last_refresh_advisory
    assert "private-invalid-value" not in json.dumps(safe)
    assert "private-test" not in json.dumps(safe)
    if days is not None:
        assert f"{days:.2f} days" in creds.last_refresh_advisory


@pytest.mark.parametrize("days", [None, 0])
def test_default_never_reads_or_starts(tmp_path, days):
    manager = auth.AuthManager(tmp_path)
    with IdleRefresh(manager, days) as task:
        assert task._thread is None
        assert manager._key not in auth._IDLE_WATCHES
    assert not list(tmp_path.iterdir())
    settings, _ = gateway.gateway_settings("worker", 18426, idle_refresh_days=days, environ={})
    assert settings.serve_settings()["idle_refresh_days"] == 0
    assert "--idle-refresh-days" not in gateway.serve_argv(settings, tmp_path)


@pytest.mark.parametrize("bad", [True, -1, 0.1, "1", ""])
def test_invalid_interval(tmp_path, bad):
    with pytest.raises(ValidationError):
        gateway.gateway_settings("worker", 18426, idle_refresh_days=bad, environ={})
    with pytest.raises(ValidationError):
        IdleRefresh(auth.AuthManager(tmp_path), bad)


def test_managed_settings_round_trip(tmp_path, monkeypatch):
    parser = argparse.ArgumentParser()
    gateway.add_gateway_arguments(parser)
    assert parser.parse_args(["start"]).idle_refresh_days is None
    with pytest.raises(SystemExit):
        parser.parse_args(["start", "--idle-refresh-days", "0"])
    with pytest.raises(SystemExit):
        parser.parse_args(["start", "--idle-refresh-days", "7", "--no-idle-refresh"])
    args = parser.parse_args(["configure", "--port", "18426", "--idle-refresh-days", "7"])
    monkeypatch.setattr(gateway, "version_advisories", lambda: [])
    assert gateway.run_gateway_command(tmp_path, args)["changed"]
    saved = gateway._saved_settings(tmp_path)
    assert saved["idle_refresh_days"] == 7
    settings, _ = gateway.gateway_settings(**saved, environ={})
    child = gateway.child_argv(tmp_path, "a" * 32, settings)
    assert child[-2:] == ["--idle-refresh-days", "7"]
    assert "7 days" in " ".join(gateway._advisories(settings, {}, tmp_path))
    args = parser.parse_args(["configure", "--port", "18426", "--no-idle-refresh"])
    assert gateway.run_gateway_command(tmp_path, args)["changed"]
    assert gateway._saved_settings(tmp_path)["idle_refresh_days"] == 0


def test_disposable_profile_app_server(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock, codex_bin="fixture")
    original = auth.run_app_server_rpc
    calls = []
    child = """
import json, os, pathlib, sys
p = pathlib.Path(os.environ['CODEX_HOME']) / 'login.fixture'
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    if msg['method'] == 'account/read' and msg['params'] == {'refreshToken': True}:
        data = json.loads(p.read_text())
        data.update(access_token='second')
        p.write_text(json.dumps(data))
    print(json.dumps(dict(id=msg['id'],result=dict(account={}))),flush=True)
"""

    def rpc(argv, **kwargs):
        calls.append(argv)
        return original([sys.executable, "-I", "-B", "-c", child], **kwargs)

    monkeypatch.setattr(auth, "run_app_server_rpc", rpc)
    task = IdleRefresh(manager, 1)
    with manager._watch_idle(task._stop) as watch:
        assert task._check(watch) == DAY
        clock.now += DAY - 1
        assert task._check(watch) == 1
        assert not calls
        clock.now += 1
        task._check(watch)
        # Even if the external writer retained the old last_refresh.
        task._check(watch)
        assert calls == [["fixture", "app-server"]]
        assert auth.load_refresh_report(home)["strategy"] == "app_server"
        assert auth.load_auth_file(home).access_token == "second"


def test_credential_age_never_rounded_up(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock)
    task = IdleRefresh(manager, 1)
    observed = auth.load_auth_file(home)
    monkeypatch.setattr(manager, "_refresh_idle", lambda *_: pytest.fail("not due"))
    with manager._watch_idle(task._stop) as watch:
        clock.now += DAY
        for when in (None, clock.now + 1, START + 1):
            monkeypatch.setattr(idle_refresh, "load_auth_file", lambda _, t=when: replace(observed, last_refresh_at=t))
            assert task._check(watch) == (1 if when == START + 1 else DAY)
        runtime_env.note_clock_offset(120, "date_header")
        monkeypatch.setattr(idle_refresh, "load_auth_file", auth.load_auth_file)
        assert auth.load_auth_file(home).last_refresh_status == "clock_skew"
        assert task._check(watch) == DAY


@pytest.mark.parametrize("change", ["account", "refresh", "access", "timestamp", "activity", "close"])
def test_locked_recheck(home, clock, monkeypatch, change):
    manager = auth.AuthManager(home, clock=clock)
    task = IdleRefresh(manager, 1)
    peer = auth.AuthManager(home, clock=clock)
    monkeypatch.setattr(manager, "_codex_candidates", lambda: pytest.fail("ladder must be skipped"))

    @contextmanager
    def interleave(path, **kwargs):
        with FileLock(path, **kwargs):
            if change == "activity":
                peer.read(refresh_if_expired=False)
            elif change == "close":
                task.close()
            else:
                updates = dict(
                    account="account_id", refresh="refresh_token", access="access_token", timestamp="last_refresh"
                )
                file = home / "login.fixture"
                data = json.loads(file.read_text())
                data[updates[change]] = stamp(clock.now) if change == "timestamp" else "changed"
                file.write_text(json.dumps(data))
            yield

    monkeypatch.setattr(auth, "FileLock", interleave)
    with manager._watch_idle(task._stop) as watch:
        clock.now += DAY
        task._check(watch)
        assert not auth.load_refresh_report(home)
        assert manager._key not in auth._FLIGHTS


def test_activity_across_clients_and_jobs(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock)
    peer = auth.AuthManager(home, clock=clock)
    monkeypatch.setattr(gateway, "_code_version", lambda: "test")
    activity = gateway.GatewayActivity("sample")
    task = IdleRefresh(manager, 1, activity=activity)
    attempts = []
    monkeypatch.setattr(manager, "_refresh_idle", attempts.append)
    with manager._watch_idle(task._stop) as watch:
        clock.now += DAY
        peer.read()
        activity._last_finished -= DAY
        task._check(watch)
        clock.now += DAY
        with activity.request():
            task._check(watch)
            activity.background(1)
        task._check(watch)
        activity.background(-1)
        task._check(watch)
        assert not attempts
        activity._last_finished -= DAY
        task._check(watch)
        assert len(attempts) == 1


def test_same_home_single_flight_and_other_home_independent(home, clock, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def rpc(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {1: {"result": {}}, 2: {"result": {"account": {}}}}

    monkeypatch.setattr(auth, "run_app_server_rpc", rpc)
    manager = auth.AuthManager(home, clock=clock, codex_bin="fake")
    peer = auth.AuthManager(home, clock=clock)
    task = IdleRefresh(manager, 1)
    second = IdleRefresh(peer, 1)
    with (
        manager._watch_idle(task._stop) as watch,
        peer._watch_idle(second._stop) as other,
        ThreadPoolExecutor() as pool,
    ):
        clock.now += DAY
        lead = pool.submit(task._check, watch)
        try:
            assert entered.wait(5)
            assert peer._key in auth._FLIGHTS
            second._check(other)
            assert peer.last_refresh is None
            assert auth.AuthManager(home / "elsewhere")._key not in auth._FLIGHTS
        finally:
            release.set()
        lead.result()
        assert peer._key not in auth._FLIGHTS


def test_shutdown_interrupts_wait_and_unregisters(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock)
    task = IdleRefresh(manager, 2)
    entered = threading.Event()
    delays = []
    wait = task._stop.wait

    def observed(seconds):
        delays.append(seconds)
        entered.set()
        return wait(seconds)

    monkeypatch.setattr(task._stop, "wait", observed)
    with task:
        task.start()
        assert entered.wait(3)
        assert DAY < delays[0] <= DAY + 300
    assert not task._thread.is_alive()
    assert manager._key not in auth._IDLE_WATCHES


@pytest.mark.parametrize("status", [200, 400, 403, 429, 503])
def test_direct_policy_and_terminal_signals(home, clock, status):
    calls = []

    def send(request):
        calls.append(json.loads(request.content)["refresh_reason"])
        return httpx.Response(
            status,
            json={"error": "invalid_grant"} if status != 200 else {"access_token": "second", "refresh_token": "next"},
            headers={"Retry-After": "9000"},
        )

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        manager = auth.AuthManager(home, clock=clock, codex_bin="", http_client=client)
        task = IdleRefresh(manager, 1)
        with manager._watch_idle(task._stop) as watch:
            clock.now += DAY
            task._check(watch)
            assert not calls and manager.last_refresh["status"] == "failed"
        manager.allow_direct_refresh = True
        task = IdleRefresh(manager, 1)
        with manager._watch_idle(task._stop) as watch:
            clock.now += DAY
            delay = task._check(watch)
            assert calls == ["forced"]
            assert task._stop.is_set() == (status == 400)
            if status == 200:
                assert manager.last_refresh["strategy"] == "direct_oauth"
                assert auth.load_auth_file(home).refresh_token == "next"
            elif status == 400:
                task._check(watch)
                assert len(calls) == 1
            else:
                assert delay == (9000 if status in (429, 503) else 3600)
                clock.now += delay
                assert task._check(watch) == (9000 if status in (429, 503) else 7200)


def test_foreground_reauth_stops_idle_watch(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock)

    def reauth(*args, **kwargs):
        raise AuthError("sign in", code="reauth_required")

    monkeypatch.setattr(manager, "_refresh_strategies", reauth)
    with IdleRefresh(auth.AuthManager(home, clock=clock), 1) as task:
        with pytest.raises(AuthError):
            manager.refresh()
        assert task._stop.is_set()
        task._thread.join(3)
        assert not task._thread.is_alive()


def test_doctor_cli_displays_advisory_without_refresh(home, monkeypatch, capsys):
    from dot_bridge import cli

    monkeypatch.setattr(
        cli,
        "load_auth_file",
        lambda root: auth._credentials(
            dict(account_id="sample", access_token="first", last_refresh=stamp(time.time() - DAY)),
            root / "login.fixture",
        ),
    )
    monkeypatch.setattr(auth.AuthManager, "refresh", lambda *a, **kw: pytest.fail("unexpected refresh"))
    cli.main(["--codex-home", str(home), "doctor", "--json"])
    checks = json.loads(capsys.readouterr().out)
    assert checks["auth"]["last_refresh_advisory"]
    assert checks["auth"]["last_refresh_status"] == "known"
    assert checks["auth"]["last_refresh_days"] == 1
    assert not auth.load_refresh_report(home)


@pytest.mark.parametrize("lock", ["dot_bridge_refresh.lock", "auth.lock"])
def test_busy_lock_yields_without_remote_refresh(home, clock, monkeypatch, lock):
    manager = auth.AuthManager(home, clock=clock, codex_bin="", allow_direct_refresh=True)
    task = IdleRefresh(manager, 1)
    monkeypatch.setattr(manager, "_refresh_direct_oauth", lambda *a, **kw: pytest.fail("lock bypassed"))
    with manager._watch_idle(task._stop) as watch, FileLock(str(home / lock)):
        clock.now += DAY
        assert task._check(watch) == 3600
        assert manager.last_refresh is None
        assert manager._key not in auth._FLIGHTS


def test_fresh_timestamp_under_auth_lock_cancels_direct(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock, codex_bin="", allow_direct_refresh=True)
    task = IdleRefresh(manager, 1)
    monkeypatch.setattr(manager, "_refresh_direct_oauth", lambda *a, **kw: pytest.fail("late rotation ignored"))

    @contextmanager
    def interleave(path, **kwargs):
        with FileLock(path, **kwargs):
            if path.endswith("auth.lock"):
                file = home / "login.fixture"
                data = json.loads(file.read_text())
                data["last_refresh"] = stamp(clock.now)
                file.write_text(json.dumps(data))
            yield

    monkeypatch.setattr(auth, "FileLock", interleave)
    with manager._watch_idle(task._stop) as watch:
        clock.now += DAY
        task._check(watch)
        assert manager.last_refresh is None


def test_waiting_401_retries_after_idle_yields(home, clock, monkeypatch):
    # A foreground caller joined the background flight before its locked recheck.
    # It must still rotate the refused credential, never return a skipped result.
    manager = auth.AuthManager(home, clock=clock)
    task = IdleRefresh(manager, 1)
    joined = threading.Event()
    locked = threading.Event()
    original = manager._refresh_locked

    def before_recheck(*args, **kwargs):
        done = auth._FLIGHTS[manager._key].done
        wait = done.wait

        def observe(timeout):
            joined.set()
            return wait(timeout)

        monkeypatch.setattr(done, "wait", observe)
        locked.set()
        assert joined.wait(5)
        return original(*args, **kwargs)

    def send(request):
        assert json.loads(request.content)["refresh_reason"] == "unauthorized_recovery"
        return httpx.Response(200, json={"access_token": "second"})

    monkeypatch.setattr(manager, "_refresh_locked", before_recheck)
    with (
        manager._watch_idle(task._stop) as watch,
        httpx.Client(transport=httpx.MockTransport(send)) as client,
        ThreadPoolExecutor() as pool,
    ):
        clock.now += DAY
        lead = pool.submit(task._check, watch)
        assert locked.wait(5)
        peer = auth.AuthManager(home, clock=clock, codex_bin="", allow_direct_refresh=True, http_client=client)
        assert peer.refresh(previous_access_token="first").access_token == "second"
        assert lead.result() == 3600
        assert manager.last_refresh is None
        assert peer.last_refresh["strategy"] == "direct_oauth"


def test_loop_stops_on_not_signed_in(home, clock, monkeypatch):
    manager = auth.AuthManager(home, clock=clock, codex_bin="fixture")
    task = IdleRefresh(manager, 1)
    delays = []

    def advance(seconds):
        if task._stop.is_set() or delays:
            return True
        delays.append(seconds)
        clock.now += seconds
        return False

    monkeypatch.setattr(task._stop, "wait", advance)
    monkeypatch.setattr(
        auth, "run_app_server_rpc", lambda *a, **kw: {1: {"result": {}}, 2: {"result": {"account": None}}}
    )
    with task:
        task._thread.join(5)
        assert not task._thread.is_alive()
        assert task._stop.is_set()
    assert len(delays) == 1
    assert manager.last_refresh["attempts"][0]["outcome"] == "not_signed_in"
    assert manager._key not in auth._IDLE_WATCHES


def test_shutdown_after_dispatch_finishes_saving_rotation(home, clock, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def send(request):
        entered.set()
        assert release.wait(5)
        return httpx.Response(200, json={"access_token": "second", "refresh_token": "next"})

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        manager = auth.AuthManager(home, clock=clock, codex_bin="", allow_direct_refresh=True, http_client=client)
        parser = argparse.ArgumentParser()
        gateway.add_idle_refresh_argument(parser)
        enabled = parser.parse_args(["--idle-refresh-days", "1"])
        task = IdleRefresh(manager, enabled.idle_refresh_days)
        wait_for_stop = task._stop.wait

        def advance(seconds):
            clock.now += seconds
            return task._stop.is_set() or entered.is_set()

        monkeypatch.setattr(task._stop, "wait", advance)
        with task, ThreadPoolExecutor() as pool:
            try:
                assert entered.wait(5)
                closing = pool.submit(task.close)
                assert wait_for_stop(3)
                assert not closing.done()
            finally:
                release.set()
            closing.result(timeout=5)
            assert not task._thread.is_alive()
            assert auth.load_auth_file(home).refresh_token == "next"
            assert auth.load_refresh_report(home)["status"] == "ok"
