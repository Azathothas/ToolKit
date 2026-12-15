"""BATCHBUG: concurrent helper starts in one batch must not trip the circuit on their own overlap."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from dot_bridge import upstream
from dot_bridge.asb import AsbRpcError
from dot_bridge.errors import BridgeError


class Api:
    """A fake profile-scoped client: one shared circuit, one transient 503 seen by every in-flight start."""

    auth = None

    def __init__(self, helpers):
        self.lock = threading.Lock()
        self.barrier = threading.Barrier(helpers)
        self.failed = threading.Barrier(helpers)
        self.calls = {}
        self.transient = True

    @upstream.guarded("asb")
    def start(self, name):
        with self.lock:
            self.calls[name] = self.calls.get(name, 0) + 1
            first = self.calls[name] == 1
        if first:
            # All three starts are in flight together when the one transient error lands.
            self.barrier.wait(timeout=5)
            raise AsbRpcError("busy", status_code=503)
        return f"{name} ok"


def _helper(api, name):
    with upstream.request_deadline(time.monotonic() + 30):
        try:
            return api.start(name)
        except AsbRpcError:
            api.failed.wait(timeout=5)  # every sibling's first attempt has failed before any retry
            return api.start(name)  # the helper's own bounded retry, same assignment, no new paid work


def test_batch_of_three_survives_one_transient_error():
    api = Api(3)
    names = ["core", "tests", "cli"]
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda n: _helper(api, n), names))
    assert results == ["core ok", "tests ok", "cli ok"]
    # One overlapping fault is one observation; the circuit stays closed and each helper started at most twice.
    assert api._circuit_asb.failures == 0 and api._circuit_asb.until == 0
    assert api.calls == {"core": 2, "tests": 2, "cli": 2}


def test_overlapping_faults_count_once():
    circuit = upstream.Circuit()
    barrier = threading.Barrier(3)

    def fail():
        try:
            with circuit.call(None, "asb"):
                barrier.wait(timeout=5)
                raise TimeoutError
        except TimeoutError:
            pass

    threads = [threading.Thread(target=fail) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert circuit.failures == 1 and circuit.until == 0


def test_open_circuit_queues_within_deadline():
    circuit = upstream.Circuit()
    circuit.failures, circuit.until = 3, time.monotonic() + 0.3

    def helper(_):
        with upstream.request_deadline(time.monotonic() + 30), circuit.call(None, "asb"):
            time.sleep(0.05)
        return "ok"

    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(helper, range(3))) == ["ok"] * 3
    assert circuit.until == 0 and circuit.failures == 0


def test_open_circuit_without_room_still_fails_fast():
    circuit = upstream.Circuit()
    circuit.failures, circuit.until = 3, time.monotonic() + 5
    for deadline in (None, time.monotonic() + 1):
        try:
            with upstream.request_deadline(deadline) if deadline else upstream.nullcontext(), circuit.call(None, "asb"):
                raise AssertionError("open circuit admitted a call")
        except BridgeError as exc:
            assert exc.code == "upstream_unavailable" and exc.retry_after >= 1
