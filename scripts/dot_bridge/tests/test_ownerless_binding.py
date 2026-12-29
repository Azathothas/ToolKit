import sys, threading
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
from test_pool_recovery import h as h, Client, without_pool, provider_bridge


@pytest.mark.parametrize("route", ["pool", "dot", "codex"])
@pytest.mark.parametrize("recover", ["janitor", "request"])
def test_cleanup_interrupt_on_the_http_writer(h, monkeypatch, caplog, route, recover):
    monkeypatch.setattr(provider_bridge, "ORPHAN_GRACE_S", 0.05, raising=False)
    monkeypatch.setattr(provider_bridge, "BINDING_LOCK_TIMEOUT_S", 1)
    if route != "pool":
        without_pool(h, route)
    h.service.steps = 0
    client = Client(h, stream=False).say()
    handler = h.server.RequestHandlerClass
    deliver = handler._deliver
    seen = []
    done = threading.Event()

    def inject(frame, event, arg):
        if frame.f_code is not provider_bridge.Exchange.close.__code__:
            return None
        if event == "line":
            ex = frame.f_locals["self"]
            if ex._closed and ex.binding.owner is None and ex.binding.lock.locked() and not seen:
                seen.append(ex)
                raise MemoryError("interrupt before releasing mutex")
        return inject

    def traced(self, *args, **kwargs):
        prev = sys.gettrace()
        sys.settrace(inject)
        try:
            return deliver(self, *args, **kwargs)
        finally:
            sys.settrace(prev)
            done.set()

    monkeypatch.setattr(handler, "_deliver", traced)
    client.post()
    assert done.wait(10)
    (ex,) = seen
    binding = ex.binding
    assert binding.lock.locked() and binding.owner is None
    time.sleep(0.06)
    if recover == "janitor":
        with ThreadPoolExecutor(2) as jobs:
            list(jobs.map(lambda _: h.server.bridge.sweep_all(), range(2)))
        assert not binding.lock.locked()
    else:
        gate = threading.Barrier(2)
        active = threading.Lock()

        def contender():
            gate.wait(2)
            claimed = h.server.bridge._lock_binding(ex.state, binding)
            try:
                assert active.acquire(blocking=False)
                time.sleep(0.05)
                active.release()
            finally:
                claimed.lock.release()

        with ThreadPoolExecutor(2) as jobs:
            threads = [jobs.submit(contender) for _ in range(2)]
            for thread in threads:
                thread.result(4)
    assert sum("Recovered ownerless binding" in row.message for row in caplog.records) == 1
    assert client.say().post() and len(h.asb.added) == 2


def test_recovery_protects_admission_before_exchange_and_surviving_reader(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(provider_bridge, "ORPHAN_GRACE_S", 0)
    binding = provider_bridge.Binding("key", "header", "scope")
    state = Mock()
    session = state.pool.get.return_value
    session.busy = False
    recover = provider_bridge.WorkerBridge._recover_ownerless
    with binding.lock:
        recover(state, binding)
        assert binding.lock.locked()

    worker = threading.Thread(target=binding.lock.acquire)
    worker.start()
    worker.join()
    session.busy = True
    recover(state, binding)
    assert binding.lock.locked()
    session.busy = False
    recover(state, binding)
    assert not binding.lock.locked()
