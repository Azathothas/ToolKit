# SPDX-License-Identifier: 0BSD
"""One answer of the service tells the time for all leases of a process."""

import threading
import time
from collections import Counter
from concurrent import futures
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest

from dot_bridge import compute_admission, compute_draft, compute_lifecycle, compute_maintenance, events, runtime_env
from dot_bridge.env_access import Environments
from dot_bridge.errors import AsbRpcError

HOUR = 3600
ROW = {"environment_id": "env-id"}


@pytest.mark.parametrize("answer", ["dated", "dated refusal", "no answer"])
def test_threads_share_the_request_for_the_time(monkeypatch, answer):
    asked, ready = [], threading.Barrier(20)
    others, all_wait = threading.Semaphore(18), threading.Event()

    class Shared(futures.Future):
        def exception(self, timeout=None):
            if not others.acquire(blocking=False):
                all_wait.set()
            return super().exception(timeout)

    monkeypatch.setattr(futures, "Future", Shared)

    def status(env):
        asked.append(env)
        assert all_wait.wait(20)  # All the 19 others need the time meanwhile.
        if answer == "no answer":
            raise TimeoutError("offline")
        runtime_env.note_clock_offset(0, "date_header")
        if answer == "dated refusal":
            raise AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)

    manager, told = SimpleNamespace(service=SimpleNamespace(status=status)), []

    def need():
        ready.wait(20)
        try:
            told.append(compute_lifecycle.renewal_clock(manager, ROW))
        except TimeoutError as exc:
            told.append(exc)

    threads = [threading.Thread(target=need) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(told) == 20 and asked == ["env-id"]
    assert all(isinstance(t, TimeoutError) == (answer == "no answer") for t in told), told
    if answer == "no answer":  # A failure is not kept: the next one asks again.
        with pytest.raises(TimeoutError):
            compute_lifecycle.renewal_clock(manager, ROW)
        assert len(asked) == 2


def day(tmp_path, monkeypatch, count):
    """24 hours of the timer with `count` kept leases in a quiet time. Returns the requests by kind."""
    start = now = 1800000000
    base = time.monotonic()
    clock = SimpleNamespace(
        time=lambda: now, monotonic=lambda: base + now - start, sleep=time.sleep, perf_counter=time.perf_counter
    )
    for module in (compute_draft, compute_lifecycle, compute_maintenance, events, runtime_env):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(compute_maintenance.Renewal, "start", compute_maintenance.Renewal.run)
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    runtime_env.reset_clock_skew()
    grants = {f"env-{n:032x}": start + 6 * HOUR for n in range(count)}
    rows = {
        worker: dict(
            mode="draft",
            state="running",
            environment_id=worker,
            create_at=start,
            compute=dict(
                schema=compute_draft.SCHEMA,
                admission="admitted",
                grant=grant,
                keep={"set_at": start},
                quiet_until=start + 48 * HOUR,
                ttl_seconds=HOUR,
            ),
        )
        for worker, grant in grants.items()
    }
    asked = Counter()

    def dated(kind):
        asked[kind] += 1
        runtime_env.note_clock_offset(0, "date_header")

    def unary(method, request, **options):
        assert method.endswith("ResumeManagedEnvironment")
        dated("renewal")
        grants[request["environment_id"]] = now + 6 * HOUR
        return {}

    manager = Environments(tmp_path, None, SimpleNamespace(unary=unary))
    manager.service = SimpleNamespace(status=lambda env, **options: dated("clock"))
    monkeypatch.setattr(manager, "_read_lease_map", lambda: rows.copy())
    monkeypatch.setattr(manager, "record", lambda w: manager._validate_record(w, deepcopy(rows[w])))
    monkeypatch.setattr(manager, "records", lambda **options: rows.copy())

    def save(updated):
        for worker, row in updated.items():
            if row is not rows[worker]:
                rows[worker] = deepcopy(dict(row))

    monkeypatch.setattr(manager, "_save", save)
    monkeypatch.setattr(manager, "_check_lease", lambda *a, **k: pytest.fail("a visit in the quiet time"))
    for module in (compute_lifecycle, compute_admission):
        monkeypatch.setattr(module, "local", lambda *args: None)
    monkeypatch.setattr(compute_admission, "authority_check", lambda *args: nullcontext())
    monkeypatch.setattr(compute_lifecycle, "proof", lambda *a, **k: dated("proof"))
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda m, row: grants[row["environment_id"]])
    visits = compute_maintenance.Visits(lambda: manager)
    for elapsed in range(0, 24 * HOUR, 10):
        now = start + elapsed
        assert visits.look()
    assert min(grants.values()) > now and not visits.threads
    return asked


def test_a_day_of_kept_leases_asks_for_the_time_once(tmp_path, monkeypatch):
    found = {}
    for count in (1, 100):
        with monkeypatch.context() as patch:
            found[count] = day(tmp_path / str(count), patch, count)
    assert found[1]["clock"] == found[100]["clock"] == 1, found
    assert found[100]["renewal"] <= 100 * found[1]["renewal"] and found[1]["renewal"] <= 8, found
