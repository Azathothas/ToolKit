# SPDX-License-Identifier: 0BSD
import json
import multiprocessing
import threading
from contextlib import contextmanager
from concurrent.futures import ProcessPoolExecutor

import pytest

from dot_bridge import events
from dot_bridge.errors import ValidationError


def write_batch(home):
    for i in range(20):
        events.publish(home, "worker.finished", str(i))
    events._flush(5)


@pytest.fixture(autouse=True)
def no_git_bash(monkeypatch):
    """Under Git Bash the reader leaves its paths to the full command. These tests are about the reader."""
    monkeypatch.delenv("MSYSTEM", raising=False)


def test_parallel_append(tmp_path):
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as pool:
        list(pool.map(write_batch, [tmp_path, tmp_path]))
    rows = events.read(tmp_path, None)
    assert [r["seq"] for r in rows] == list(range(1, 41))


def test_rotation_and_expired_cursor(tmp_path, monkeypatch):
    monkeypatch.setattr(events, "LIMIT", 300)
    for i in range(15):
        events.publish(tmp_path, "worker.finished", str(i))
    if writer := events._writer:
        writer.join()  # A reader waits half a second for it. Here all fifteen have to be written.
    rows = events.read(tmp_path, None)
    assert 1 < rows[0]["seq"] < 15
    assert [r["seq"] for r in events.read(tmp_path, rows[0]["seq"])] == list(range(rows[0]["seq"] + 1, 16))
    with pytest.raises(ValidationError, match="expired"):
        events.read(tmp_path, 0)


def test_a_look_back_says_that_older_events_of_its_time_are_gone(tmp_path, monkeypatch, capsys):
    from dot_bridge.cli import main

    args = ["events", "--codex-home", str(tmp_path), "--json", "--since"]
    for i in range(3):
        events.publish(tmp_path, "worker.finished", str(i))
    assert main([*args, "1h"]) == 0
    whole = capsys.readouterr()
    assert len(whole.out.splitlines()) == 3 and not whole.err  # All of the hour is there.
    monkeypatch.setattr(events, "LIMIT", 300)
    for i in range(15):
        events.publish(tmp_path, "worker.finished", str(i))
    assert main([*args, "1h"]) == 0
    said = capsys.readouterr()
    rows = [json.loads(line) for line in said.out.splitlines()]  # The words are beside the lines, never between them.
    assert rows[0]["seq"] > 1 and rows[-1]["seq"] == 18
    assert "older events of this time are gone already" in said.err
    oldest = events.datetime.fromtimestamp(rows[0]["at"], events.UTC).isoformat(timespec="seconds")
    assert oldest in said.err
    monkeypatch.setattr(events.time, "time", lambda: rows[0]["at"] + 7200)
    assert main([*args, "1h"]) == 0
    assert not capsys.readouterr().err  # What is gone is older than this hour.


def test_cli_resume(tmp_path, capsys):
    from dot_bridge.cli import main

    args = ["events", "--codex-home", str(tmp_path), "--json"]
    assert main(args) == 0
    assert not (tmp_path / ".dot_bridge").exists()
    events.publish(tmp_path, "machine.restarted", "unit", 2)
    assert main(args) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["kind"] == "machine.restarted" and row["value"] == 2
    events.publish(tmp_path, "machine.back", "unit")
    assert main([*args, "--since", row["cursor"]]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "machine.back"


def test_distinct_looks_and_lifecycle():
    from copy import deepcopy
    from dot_bridge.event_sources import lease_changes

    row = {}

    def save(**changes):
        nonlocal row
        before = deepcopy(row)
        row.update(changes)
        return [c[0] for c in lease_changes("unit", before, row, 500)]

    def look(at, disk, memory):
        return save(
            machine=dict(
                at=at, disk_used_bytes=disk, disk_free_bytes=100 - disk, memory_used_bytes=memory, memory_bytes=100
            )
        )

    assert not look(1, 91, 85)
    assert not save()
    assert not look(2, 90, 84)
    assert not look(3, 91, 85)
    assert look(4, 95, 92) == ["disk.high", "memory.high"]
    assert not look(5, 97, 94)
    assert not save(machine=dict(row["machine"], missed={"count": 1}))
    assert not save()
    assert save(machine=dict(row["machine"], missed={"count": 2})) == ["machine.lost"]
    assert not look(6, 90, 84)
    assert look(7, 90, 84) == ["machine.back"]
    assert not look(8, 91, 85)
    assert look(9, 91, 85) == ["disk.high", "memory.high"]
    assert save(grant=1800) == ["lease.ending"]
    assert not save()
    assert save(grant=4800) == ["lease.renewed"]
    assert save(renewal={"failure_type": "refused"}) == ["lease.renewal_failed"]
    assert not save(renewal={"failure_type": "refused", "attempt_at": 600})
    assert save(restart={"at": 600}) == ["machine.restarted"]
    assert not save(restarted={"at": 600, "count": 1}, restart=None)
    assert save(replaced={"at": 800}) == ["machine.replaced"]
    assert not save()


def test_signin_warning_once_per_expiry(tmp_path):
    import time
    from conftest import write_auth_json
    from dot_bridge.auth import AuthManager

    write_auth_json(tmp_path, exp=int(time.time()) + 1500)
    for _ in range(2):
        AuthManager(tmp_path, codex_bin="").read()
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["signin.ending"]


@pytest.mark.parametrize("status,code", [(429, None), (503, "rate_limit_exceeded")])
def test_gateway_refusal_then_success(tmp_path, status, code):
    from types import SimpleNamespace
    from dot_bridge.http_server import _ServerState, HttpGatewayConfig

    ctx = SimpleNamespace(codex_home=tmp_path)
    state = _ServerState(SimpleNamespace(profile_ctx=ctx), HttpGatewayConfig(log_requests=False), None, None, None)
    for response, error in [(200, None), (status, code), (status, code), (503, None), (200, None), (200, None)]:
        state.emit_access_log(
            dict(
                path="/v1/responses",
                status=response,
                error_code=error,
                outcome="completed" if response == 200 else "failed",
            )
        )
    assert [r["kind"] for r in events.read(tmp_path, None)] == ["gateway.limited", "gateway.open"]


def test_partial_append_repaired_before_next_writer(tmp_path):
    events.publish(tmp_path, "worker.finished", "unit", 1)
    events._flush(5)
    with events.journal(tmp_path).open("ab") as out:
        out.write(b'{"seq":2')
    assert len(events.read(tmp_path, None)) == 1
    events.publish(tmp_path, "worker.finished", "unit", 2)
    assert [r["seq"] for r in events.read(tmp_path, None)] == [1, 2]


def test_follow_sleeps_through_rotation(tmp_path, monkeypatch, capsys):
    from dot_bridge.cli import main

    monkeypatch.setattr(events, "LIMIT", 410)
    for i in range(5):
        events._append(tmp_path, "worker.finished", "old", i)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            # More than fits at the old end, but fits in the retained generations.
            for i in range(4):
                events._append(tmp_path, "worker.finished", "new", i)
            events._append(tmp_path, "machine.back", "unit")
        assert len(sleeps) < 3

    reads = []
    read = events.read

    def counted(*args, **kwargs):
        reads.append(1)
        return read(*args, **kwargs)

    monkeypatch.setattr(events, "read", counted)
    monkeypatch.setattr(events.time, "sleep", sleep)
    assert main(["events", "--codex-home", str(tmp_path), "--until", "machine.back=unit", "--json"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["seq"] for r in rows] == list(range(6, 11))
    assert len(reads) <= 2
    assert sleeps == [5, 5]


def test_all_profiles_cursor_resumes_mid_batch(tmp_path, monkeypatch, capsys):
    from dot_bridge.cli import main

    base, other = tmp_path / "base", tmp_path / "other"
    config = tmp_path / "profiles.json"
    config.write_text(
        json.dumps(
            dict(
                profiles={
                    "default": dict(codexHomeDir=str(base)),
                    "other": dict(codexHomeDir=str(other)),
                    "shared": dict(codexHomeDir=str(other)),
                }
            )
        )
    )
    monkeypatch.setenv("CODEX_HOME", str(base))
    args = ["events", "--config", str(config), "--all-profiles", "--json"]
    for home in (base, other, base):
        events.publish(home, "worker.finished", "same")
    assert main(args) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["profile"] for r in rows] == ["default", "other", "default"]
    assert main([*args, "--since", rows[0]["cursor"]]) == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == rows[1:]


def test_console_reader_uses_no_network_or_server(tmp_path):
    import subprocess
    import sys

    events.publish(tmp_path, "machine.back", "unit")
    script = """
import sys
def guard(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
        raise AssertionError(event)
sys.addaudithook(guard)
from dot_bridge.__main__ import run
try:
    run()
finally:
    assert "dot_bridge.http_server" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script, "events", "--codex-home", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.splitlines()) == 1 and "machine answers again" in result.stdout


def test_idle_follow_interrupts_cleanly(tmp_path, monkeypatch):
    from dot_bridge.events import quick

    def interrupt(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(events.time, "sleep", interrupt)
    assert quick(["events", "--codex-home", str(tmp_path), "--follow"]) == 0
    assert not (tmp_path / ".dot_bridge").exists()


@contextmanager
def pending_write(monkeypatch):
    started, release, expired = threading.Event(), threading.Event(), threading.Event()
    append = events._append

    def append_after_reply(*args, **kwargs):
        started.set()
        if not release.wait(30):
            expired.set()
        return append(*args, **kwargs)

    monkeypatch.setattr(events, "_append", append_after_reply)
    try:
        yield
        assert started.wait(30), "the gateway never published the refusal"
        assert not expired.is_set(), "the caller waited for the journal"
    finally:
        release.set()


@pytest.mark.parametrize("journal_fault", ["locked", "broken", "slow", "full"], indirect=True)
def test_gateway_limit_returns_with_a_faulty_journal(tmp_path, journal_fault, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge.http_server import _ServerState, HttpGatewayConfig

    ctx = SimpleNamespace(codex_home=tmp_path)
    state = _ServerState(SimpleNamespace(profile_ctx=ctx), HttpGatewayConfig(log_requests=False), None, None, None)
    with journal_fault(tmp_path), pending_write(monkeypatch):
        state.emit_access_log(dict(path="/v1/responses", status=429))
        assert tmp_path in state.limited_homes


def test_follow_duration_survives_clock_rollback(tmp_path, monkeypatch, capsys):
    from dot_bridge.events import quick

    clock = [9000]
    monkeypatch.setattr(events.time, "time", lambda: clock[0])
    events._append(tmp_path, "worker.finished", "old")
    clock[0] += 100
    sleeps = []

    def rollback(_):
        assert not sleeps
        sleeps.append(1)
        clock[0] -= 3600
        events._append(tmp_path, "machine.back", "unit")

    monkeypatch.setattr(events.time, "sleep", rollback)
    assert quick(["events", "--codex-home", str(tmp_path), "--since", "1s", "--until", "machine.back", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["seq"] == 2


@pytest.mark.parametrize(
    "update", [{"version": 2}, {"kind": "future.kind"}, {"seq": None}, {"at": 10**80}, {"subject": []}]
)
def test_unreadable_generation_is_reported_and_preserved(tmp_path, capsys, update):
    row = dict(seq=1, at=123, kind="worker.finished", subject="unit") | update
    path = events.journal(tmp_path)
    path.parent.mkdir()
    original = (json.dumps(row) + "\n").encode()
    path.write_bytes(original)
    events.publish(tmp_path, "machine.back", "unit")
    assert events.quick(["events", "--codex-home", str(tmp_path), "--json"]) == 1
    output = capsys.readouterr()
    assert not output.out and json.loads(output.err)["error"]
    assert path.read_bytes() == original


def test_private_labels_and_legacy_rows(tmp_path, capsys):
    from ipaddress import IPv4Address
    from dot_bridge.event_sources import worker_outcome

    address = str(IPv4Address(2**24 * 10 + 1))
    email = "private" + chr(64) + "example.invalid"
    token = "sk-" + "x" * 40
    home = tmp_path / email
    worker_outcome(home, address, "completed", 1)
    worker_outcome(home, token, "failed", 2)
    events._flush(5)
    path = events.journal(home)
    assert all(word not in path.read_text() for word in (address, token))
    with path.open("a") as out:
        print(json.dumps(dict(seq=3, at=123, kind="worker.finished", subject=address, prompt="private body")), file=out)
    for options in ([], ["--json"]):
        assert events.quick(["events", "--codex-home", str(home), *options]) == 0
        said = capsys.readouterr().out
        assert said and all(word not in said for word in (address, email, token, "private body"))


def test_ten_writers_and_reader_retry_windows_sharing(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from types import SimpleNamespace
    from dot_bridge import fileio

    path = events.journal(tmp_path)
    barrier = threading.Barrier(10)
    local = threading.local()
    open_fd, open_file, replace = events.os.open, Path.open, events.os.replace

    def deny():
        exc = PermissionError("sharing violation")
        exc.winerror = 32
        raise exc

    def append(file, flags, *args):
        if file == path and flags & events.os.O_APPEND and not getattr(local, "opened", False):
            local.opened = True
            deny()
        return open_fd(file, flags, *args)

    def rotate(*args):
        if not getattr(local, "rotated", False):
            local.rotated = True
            deny()
        return replace(*args)

    def open_part(file, mode="r", *args, **kwargs):
        if file == path and mode in ("rb", "r+b") and not getattr(local, "read", False):
            local.read = True
            deny()
        return open_file(file, mode, *args, **kwargs)

    def write(i):
        barrier.wait(timeout=10)
        events._append(tmp_path, "worker.finished", "unit", i)

    monkeypatch.setattr(fileio, "os", SimpleNamespace(name="nt", replace=rotate))
    monkeypatch.setattr(fileio, "REPLACE_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(events.os, "open", append)
    monkeypatch.setattr(Path, "open", open_part)
    monkeypatch.setattr(events, "LIMIT", 650)
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(write, range(10)))
    rows = events.read(tmp_path, None)
    assert path.with_suffix(".1").exists()
    assert [row["seq"] for row in rows] == list(range(1, 11))
    assert sorted(row["value"] for row in rows) == list(range(10))


@pytest.fixture
def limited_gateway(tmp_path, monkeypatch):
    from provider_harness import Harness
    from dot_bridge import dot_limits
    from dot_bridge.errors import BridgeError

    gateway = Harness(tmp_path)

    def refuse(home, **kw):
        raise BridgeError("limit", code=dot_limits.DAILY)

    monkeypatch.setattr(dot_limits, "admit", refuse)
    try:
        yield gateway
    finally:
        gateway.stop()


def limited_request(gateway):
    return gateway.post("/v1/responses", {"model": "test", "input": "private request"})


def test_early_gateway_refusal_belongs_to_selected_home(limited_gateway, tmp_path, monkeypatch):
    from dataclasses import replace

    gateway = limited_gateway
    home = tmp_path / "selected"
    home.mkdir()
    ctx = replace(gateway.dispatcher.profile_ctx, codex_home=home, locked_codex_home=home)
    monkeypatch.setattr(gateway.server.RequestHandlerClass, "_resolve_principal_profile", lambda *args: ctx)
    assert limited_request(gateway).status_code == 429
    assert [row["kind"] for row in events.read(home, None)] == ["gateway.limited"]
    assert not events.read(gateway.home, None)


@pytest.mark.parametrize("journal_fault", ["locked", "broken", "slow", "full"], indirect=True)
def test_http_refusal_returns_with_a_faulty_journal(limited_gateway, journal_fault, monkeypatch):
    with journal_fault(limited_gateway.home), pending_write(monkeypatch):
        reply = limited_request(limited_gateway)
        assert reply.status_code == 429
        # pending_write keeps the journal blocked until the HTTP response has arrived.
        assert limited_gateway.home in limited_gateway.server.state.limited_homes


def test_gateway_event_names_the_bound_port(limited_gateway):
    assert limited_request(limited_gateway).status_code == 429
    [row] = events.read(limited_gateway.home, None)
    assert row["subject"] == str(limited_gateway.server.server_port)


def test_signin_retry_after_stamp_failure_records_one_warning(tmp_path, monkeypatch):
    import errno
    import time
    from conftest import write_auth_json
    from dot_bridge import fileio
    from dot_bridge.auth import AuthManager

    write_auth_json(tmp_path, exp=int(time.time()) + 1200)
    write = fileio.atomic_write_text

    def full(path, *args, **kwargs):
        if path.suffix == ".stamp":
            raise OSError(errno.ENOSPC, "full")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(fileio, "atomic_write_text", full)
    for _ in range(2):
        AuthManager(tmp_path, codex_bin="").read()
        events.publish(tmp_path, "worker.finished", "unit", 1)
    assert [r["kind"] for r in events.read(tmp_path, None)].count("signin.ending") == 1


@pytest.mark.parametrize("next_seq,rotate", [(1, False), (3, False), (1, True), (3, True)])
def test_cursor_never_crosses_a_broken_sequence(tmp_path, next_seq, rotate):
    path = events.journal(tmp_path)
    events._append(tmp_path, "machine.back", "unit")
    row = json.loads(path.read_bytes())
    if rotate:
        path.rename(path.with_suffix(".1"))
    with path.open("a") as stream:
        print(json.dumps(dict(row, seq=next_seq)), file=stream)
    with pytest.raises(ValidationError, match="sequence"):
        events.read(tmp_path, 1)


def test_gateway_rate_limiter_records_bound_profile(tmp_path, monkeypatch):
    from dataclasses import replace
    from provider_harness import Harness, TOKEN
    from dot_bridge.http_server import parse_token_specs
    from dot_bridge.profiles import ProfileInfo

    home = tmp_path / "selected"
    home.mkdir()
    gateway = Harness(tmp_path, principals=parse_token_specs(["selected=" + TOKEN]))
    try:
        gateway.dispatcher.profile_ctx = replace(
            gateway.dispatcher.profile_ctx, discovered=(ProfileInfo("selected", home),)
        )
        monkeypatch.setattr(gateway.server.state.limiter, "allow", lambda principal: (False, 1))
        for _ in range(2):
            assert limited_request(gateway).status_code == 429
        assert [r["kind"] for r in events.read(home, None)] == ["gateway.limited"]
        assert not events.read(gateway.home, None)
    finally:
        gateway.stop()


def test_oversized_complete_record_cannot_extend_the_journal(tmp_path):
    path = events.journal(tmp_path)
    path.parent.mkdir()
    row = dict(seq=1, at=1, kind="worker.finished", subject="unit", extra="x" * events.MAX_LINE)
    original = (json.dumps(row) + "\n").encode()
    path.write_bytes(original)
    events.publish(tmp_path, "worker.finished", "unit", 1)
    with pytest.raises(ValidationError, match="too long"):
        events.read(tmp_path, None)
    assert path.read_bytes() == original


def test_next_quota_window_warns_across_rotation(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    now = 1800000000
    clock = Mock(return_value=now)
    monkeypatch.setattr(events, "time", Mock(time=clock))
    monkeypatch.setattr(events, "LIMIT", 1)
    for window in (now, now + 86401):
        clock.return_value = window
        start = datetime.fromtimestamp(window, UTC).isoformat()
        for _ in range(2):
            events.publish(tmp_path, "quota.estimate80", "Dot worker", since=start)
    assert [r["seq"] for r in events.read(tmp_path, None)] == [1, 2]


def test_quota_retry_recovers_period_after_stamp_write_failed(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from dot_bridge import fileio

    def period(seconds):
        return datetime.fromtimestamp(seconds, UTC).isoformat()

    write = fileio.atomic_write_text

    def fail_stamp(*args, **kwargs):
        raise OSError("stamp unavailable")

    monkeypatch.setattr(fileio, "atomic_write_text", fail_stamp)
    events._append(tmp_path, "quota.estimate80", "quota", since=period(100), at=200)
    # The retained observation moved to the previous generation and the
    # estimated start shifted. A genuinely later window still needs a warning.
    monkeypatch.setattr(events, "LIMIT", 1)
    events._append(tmp_path, "worker.finished", "unit", at=210)
    monkeypatch.setattr(fileio, "atomic_write_text", write)
    events._append(tmp_path, "quota.estimate80", "quota", since=period(110), at=220)
    assert [r["seq"] for r in events.read(tmp_path, None)] == [1, 2]
    events._append(tmp_path, "quota.estimate80", "quota", since=period(300), at=310)
    assert events.read(tmp_path, 2)[0]["at"] == 310


@pytest.mark.parametrize("kind,value", [("lease.journal_failed", 5), ("lease.revived", None)])
def test_new_lease_notices_leave_both_released_journals_readable(tmp_path, monkeypatch, capsys, kind, value):
    args = ["events", "--codex-home", str(tmp_path), "--json"]
    events._append(tmp_path, kind, "unit", value)
    assert events.quick(args) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == kind
    # The released reader rejects unknown kinds, including the tail before an append.
    monkeypatch.delitem(events.MESSAGES, kind)
    for fitness, older in ((False, "lease.renewed"), (True, "machine.fit")):
        events._append(tmp_path, older, "unit")
        assert [row["kind"] for row in events.read(tmp_path, None, fitness=fitness)] == [older]


def test_credit_change_allows_reading_and_appending_the_journal(tmp_path):
    change = dict(billing="codex", fallback_from="dot", fallback_reason="dot_worker_limit")
    events.publish(tmp_path, "gateway.credit_change", "model", change)
    events.publish(tmp_path, "gateway.stopped", "port")
    rows = events.read(tmp_path, 0)
    assert [row["kind"] for row in rows] == ["gateway.credit_change", "gateway.stopped"]
    assert rows[0]["value"] == change
