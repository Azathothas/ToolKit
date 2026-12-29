# SPDX-License-Identifier: 0BSD
"""Offline checks for worker admission, managed timings and export preflight."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_acquisition_diagnostics import workers as workers
from test_fix_f import server, tool, wait_ready
from test_w3_c import managed as managed
from test_worker_plane import FakeAsb, done

from dot_bridge import agents
from dot_bridge import dots_workers as dw
from dot_bridge.asb import AsbTurnDriver, WorkerStartup, worker_startup
from dot_bridge.errors import BridgeError
from dot_bridge.result_files import ResultFileError, ResultWriter, TurnArtifacts
from dot_bridge.worker_plane import WorkerSession


@pytest.mark.parametrize("turn", [1, 2])
def test_full_timeout_after_fork_and_admission(monkeypatch, turn):
    # Whole seconds keep the simulated additions exact even across a power of two.
    now = int(time.monotonic())
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(dw, "time", clock)
    pool = Mock()
    session = pool.acquire.return_value
    session.confirmed = {}
    handle = session.start_turn.return_value
    handle.status = "running"
    handle.text, handle.error_code, handle.signals = "ok", None, {}
    handle.run_ms = 14000
    handle.events.return_value = []
    observed = []

    def acquire(*args, **kwargs):
        nonlocal now
        observed.append(worker_startup.get().deadline - now)
        now += 16
        return session

    def admit(*args, **kwargs):
        nonlocal now
        now += 3
        return handle

    def events(*, timeout):
        nonlocal now
        if handle.status == "running":
            observed.append(timeout)
            now += 14
            handle.status = "completed"
        return []

    pool.acquire.side_effect = acquire
    session.start_turn.side_effect = admit
    handle.events.side_effect = events
    row = dict(id="test", name="a", helpers=["a"], model="m", effort="low", turn=turn, timeout=15)
    if turn == 2:
        row.update(workers={"a": {"binding": True}}, timeout=300, turn_timeout_s=15)
    result = dw.run_dot_workers(pool, row, "run", None, threading.Event(), Mock())
    assert result[0] == "ok"
    assert 16 < observed[0] <= dw.spec.SPAWN_TIMEOUT_DEFAULT_S
    assert observed[1] == 15
    handle.interrupt.assert_not_called()


def test_acquisition_stays_inside_spawn_deadline():
    now = time.monotonic()
    row = dict(timeout=1, _admitted_at=now, _deadline=now + 2)
    assert dw._startup_deadline(row) == now + 2
    row = dict(timeout=1, _admitted_at=now)
    assert dw._startup_deadline(row) == now + dw.spec.SPAWN_TIMEOUT_DEFAULT_S
    row["_admitted_at"] += 10
    assert dw._startup_deadline(row) == now + dw.spec.SPAWN_TIMEOUT_DEFAULT_S


def test_managed_retries_share_one_acquisition_budget(monkeypatch):
    now = time.monotonic()
    monkeypatch.setattr(dw, "time", SimpleNamespace(monotonic=lambda: now))
    refusal = dict(error_code="cloud_env_busy", retry_safe=True, submission="rejected")
    row = dict(timeout=1, environment={"mode": "managed"}, _diagnostics={"a": refusal})
    assert dw.managed_retry_allowed(row, "a", 10)
    assert not dw.managed_retry_allowed(row, "a", 91)
    now += 85
    assert not dw.managed_retry_allowed(row, "a", 10)


def test_late_acquisition_cannot_submit(monkeypatch):
    now = time.monotonic()
    monkeypatch.setattr(dw, "time", SimpleNamespace(monotonic=lambda: now))
    pool = Mock()
    session = pool.acquire.return_value
    session.start_turn.return_value.status = "completed"
    session.start_turn.return_value.events.return_value = []

    def late(*args, **kwargs):
        nonlocal now
        now += 91
        return session

    pool.acquire.side_effect = late
    row = dict(id="test", name="a", helpers=["a"], model="m", effort="low", turn=1, timeout=300)
    with pytest.raises(BridgeError, match="startup"):
        dw.run_dot_workers(pool, row, "run", None, threading.Event(), Mock())
    session.start_turn.assert_not_called()
    assert row["_diagnostics"]["a"]["submission"] == "rejected"


def test_driver_observes_user_deadline_during_handle_publication():
    asb = FakeAsb()
    asb.script = lambda thread, turn, text: [done(thread, turn)]
    driver = AsbTurnDriver(asb, "thread")
    startup = WorkerStartup(time.monotonic() + 5, threading.Event(), Mock(), turn_timeout_s=15)
    with startup.activate():
        driver.start("work", model="m", effort=None)
    assert driver.wait() == "completed"
    assert driver.deadline == startup.admitted_at + 15


def test_driver_busy_time_starts_after_admission():
    asb = FakeAsb()
    clock = [100.0]

    def admit(thread, turn, text):
        clock[0] += 10
        return [done(thread, turn)]

    asb.script = admit
    driver = AsbTurnDriver(asb, "thread", clock=lambda: clock[0], turn_timeout_s=2)
    driver.start("work", model="m", effort=None)
    assert driver.wait() == "completed"
    assert driver.busy_s == 0
    assert not asb.interrupts


def test_timeout_explains_admission_and_next_call(workers):
    client, asb, _ = workers
    asb.script = lambda *_: []
    tool(client, "spawn", name="slow", prompt="work", timeout_s=1)
    page = wait_ready(client, ["slow"], verbose=True)[0]
    assert page["error_code"] == "turn_timeout"
    assert "admission" in page["error"] and "worker_result" not in page["error"]
    assert page["terminal_state"] == "timeout_empty" and page["next_call"] is None
    assert "turn_timeout" in page["suggested_action"]
    assert "admission" in agents.TIMEOUT_S["description"]


@pytest.mark.parametrize(("followup", "capture_failure"), [(False, False), (True, False), (False, True)])
def test_managed_upload_and_capture_boundaries(tmp_path, managed, monkeypatch, followup, capture_failure):
    original = WorkerSession.upload_files
    capture = managed.asb._exec

    def delayed_upload(*args, **kwargs):
        time.sleep(0.04)
        return original(*args, **kwargs)

    def delayed_capture(fs, argv, req):
        if argv[0] == "/usr/bin/python3":
            time.sleep(0.05)
            if capture_failure:
                raise ResultFileError("Capture failed.")
        return capture(fs, argv, req)

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    monkeypatch.setattr(WorkerSession, "upload_files", delayed_upload)
    monkeypatch.setattr(managed.asb, "_exec", delayed_capture)
    client = server(tmp_path, managed, result_root=tmp_path)
    data = dict(files=[dict(path="out/a", content="sample")], outputs=["out/a"])
    try:
        tool(
            client,
            "spawn",
            name="one",
            prompt="copy",
            environment="managed",
            allow_writes=True,
            **({} if followup else data),
        )
        page = wait_ready(client, ["one"], verbose=True)[0]
        if followup:
            tool(client, "send", name="one", message="copy", **data)
            page = wait_ready(client, ["one"], verbose=True)[0]
        assert page["status"] == ("failed" if capture_failure else "completed")
        split = page["latency"]
        assert page["run_ms"] == split["run_ms"] == page["settings"]["confirmed"]["one"]["duration_ms"]
        assert split["upload_ms"] == page["upload_ms"] >= 35
        assert split["capture_ms"] >= 45
        assert "overlap" in page["timing_scope"] and "cleanup" in page["timing_scope"]
        assert "queue" in page["timing_scope"] and "duration_ms" in page["timing_scope"]
    finally:
        client.close()


@pytest.mark.parametrize("batch", [False, True])
def test_strict_export_before_any_write(tmp_path, batch):
    cache = TurnArtifacts("session", tmp_path)
    writer = ResultWriter(tmp_path)
    try:
        items = cache.collect(dict(id="team", turn=1), "a", [], [("out/\u96ea caf\u00e9.txt", b"x"), ("out/zero", b"")])
        page = dict(generation_id="team", turn=1, artifacts=items, assignments=[{}] if batch else [])
        prefix = "a/" if batch else ""
        exact = [prefix + "zero", prefix + "\u96ea caf\u00e9.txt"]

        def export(expected):
            return cache.export(page, writer, "dest", True, strip_prefix="out", expected_files=expected)

        for invalid in (exact + [prefix + "missing.txt"], exact[:1], exact + [exact[0].upper()]):
            with pytest.raises(ResultFileError, match="expected_files"):
                export(invalid)
            assert not (tmp_path / "dest").exists()
        assert len(export(exact)) == 2
        assert (tmp_path / "dest" / exact[0]).read_bytes() == b""
        assert (tmp_path / "dest" / exact[1]).read_bytes() == b"x"
    finally:
        cache.drop()


def test_overlapping_upload_counts_once():
    marks = dict(
        acquire=1, acquired=2, drive=3, admitted=4, upload=5, upload_ms=3000, run_ms=5000, capture_ms=1000, end=11
    )
    split = dw.latency(marks, 0, 12)
    assert split["e2e_ms"] == 12000
    assert split["run_ms"] == 5000
    assert split["upload_ms"] == split["upload_overlap_ms"] == 3000
    assert split["sibling_wait_ms"] == 2000
    assert split["other_ms"] == 1000


def test_strict_export_expired_content(tmp_path):
    cache = TurnArtifacts("session", tmp_path)
    try:
        row = dict(id="team", turn=1)
        items = cache.collect(row, "a", [], [("first", b"ok"), ("last", b"expired")])
        page = dict(generation_id="team", turn=1, artifacts=items)
        # Model an evicted entry despite a matching saved manifest.
        cache.entries.popitem()
        with pytest.raises(ResultFileError, match="worker_"):
            cache.export(page, ResultWriter(tmp_path), "dest", True, expected_files=["first", "last"])
        assert not (tmp_path / "dest").exists()
    finally:
        cache.drop()


def test_strict_export_all_missing(tmp_path):
    cache = TurnArtifacts("session", tmp_path)
    try:
        with pytest.raises(ResultFileError, match="missing.txt"):
            cache.export({}, ResultWriter(tmp_path), "dest", False, expected_files=["missing.txt"])
        assert not (tmp_path / "dest").exists()
    finally:
        cache.drop()
