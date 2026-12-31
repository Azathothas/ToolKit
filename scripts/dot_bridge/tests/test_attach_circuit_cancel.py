"""INTFIX: our own stream closes never trip the Attach circuit, and starts queue behind a brief open circuit.

Live 0.1.1 blind QA: every finished turn (completed, interrupted, cancelled) closed its Attach response
from another thread; the blocked read raised httpx.ReadError, which the circuit counted as an upstream
fault. Three turns opened `circuit-attach.json`, and the next follow-up start failed at once with
`upstream_unavailable` because its Attach reader thread carried no deadline for `Circuit._wait_open`.
"""

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from dot_bridge import advice, agent_spec, asb as asb_module, rescue, upstream
from dot_bridge.asb import TURN_INTERRUPTED, TURN_RUNNING, AsbClient, AsbTurnDriver, WorkerStartup
from dot_bridge.dots_workers import _receipt, turn_diagnostics
from dot_bridge.errors import BridgeError


class HeldStream(httpx.SyncByteStream):
    """An idle Attach stream: one keep-alive line, then it blocks until closed (as a real socket read does)."""

    def __init__(self, fail_after=None):
        self.closed = threading.Event()
        self.fail_after = fail_after

    def __iter__(self):
        yield b"\n"
        if self.fail_after is not None:
            time.sleep(self.fail_after)
            raise httpx.ReadError("connection reset by peer")  # a real upstream fault, nothing closed it
        self.closed.wait(10)
        # What a read on a socket closed by another thread raises (measured on Windows: WinError 10038).
        raise httpx.ReadError("An operation was attempted on something that is not a socket")

    def close(self):
        self.closed.set()


class FakeAsb(AsbClient):
    """The real Attach path (circuit, reader, closer) over a mock transport; unary calls are local."""

    def __init__(self, home, *, fail_after=None):
        self.auth = SimpleNamespace(codex_home=home)
        self.asb_url = "https://asb.invalid/grpc"
        self._owns_client = False
        self.streams = []
        self.messages = []
        self.interrupts = []

        def handler(request):
            stream = HeldStream(fail_after)
            self.streams.append(stream)
            return httpx.Response(
                200,
                stream=stream,
                headers={"content-type": "application/x-ndjson"},
                extensions={"cancel_read": stream.closed.set},
            )

        self._client = httpx.Client(transport=httpx.MockTransport(handler))

    def _headers(self, *, accept="application/json"):
        return {"Accept": accept}, "token"

    @upstream.guarded("asb")
    def add_user_message(self, thread_id, text, **kwargs):
        self.messages.append(text)
        return {"turnId": f"turn-{len(self.messages)}"}

    def list_items(self, thread_id, **options):
        return {"items": []}

    def interrupt_turn(self, thread_id, *, turn_id=None):
        self.interrupts.append(turn_id)
        return {}


def _driver(asb, **kwargs):
    return AsbTurnDriver(asb, "thr-1", interrupt_grace_s=0.05, connect_timeout_s=5, **kwargs)


def _join_readers(driver):
    for reader in driver._readers:
        reader.join(5)
        assert not reader.is_alive()


def test_repeated_interrupts_do_not_open_the_attach_circuit(tmp_path):
    asb = FakeAsb(tmp_path)
    for turn in range(4):
        driver = _driver(asb)
        driver.start(f"essay part {turn}", model="m", effort=None)
        if turn == 3:
            driver.detach()  # a stale reader retired locally ends the same way
        else:
            driver.interrupt()  # worker_send(interrupt=true): the old turn's stream is closed by us
        assert driver.wait(5) in (TURN_INTERRUPTED, "failed")
        _join_readers(driver)
    circuit = asb._circuit_attach
    assert circuit.failures == 0 and circuit.until == 0
    assert not (tmp_path / ".dot_bridge" / "circuit-attach.json").exists()
    # The next follow-up starts at once.
    driver = _driver(asb)
    driver.start("follow-up", model="m", effort=None)
    assert driver.status == TURN_RUNNING
    driver.interrupt()
    driver.wait(5)
    _join_readers(driver)


def test_an_upstream_read_error_still_counts_as_a_fault(tmp_path):
    asb = FakeAsb(tmp_path, fail_after=0)
    with pytest.raises(httpx.ReadError):
        for _ in asb.attach("thr-1", timeout=5, cancel_event=threading.Event()):
            pass
    assert asb._circuit_attach.failures == 1


def test_real_upstream_5xx_and_resets_still_open_the_circuit(tmp_path):
    # A fork refused with HTTP 503 "upstream connect error ... reset" (live, 13:56:32Z) is a real fault.
    asb = FakeAsb(tmp_path)
    asb._client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(503, text="upstream connect error, reset"))
    )
    for _ in range(3):
        with pytest.raises(BridgeError) as err:
            for _ in asb.attach("thr-1", timeout=5, cancel_event=threading.Event()):
                pass
        assert err.value.status_code == 503
    assert asb._circuit_attach.until > time.monotonic()  # opened by three real faults
    assert (tmp_path / ".dot_bridge" / "circuit-attach.json").exists()
    resets = upstream.Circuit()
    for _ in range(3):
        with pytest.raises(httpx.ReadError), resets.call(None, "asb"):
            raise httpx.ReadError("connection reset by peer")
    assert resets.failures == 3 and resets.until > time.monotonic()


def test_our_cancels_neither_count_nor_reset_the_fault_streak():
    circuit = upstream.Circuit()
    circuit.failures = 2
    for cancel in (upstream.LocalCancel(), BridgeError("Request cancelled.", code="cancelled")):
        with pytest.raises(BridgeError), circuit.call(None, "asb"):
            raise cancel
    assert circuit.failures == 2 and circuit.until == 0  # neither counted nor reset


def test_a_cancelled_half_open_probe_releases_the_circuit(tmp_path):
    circuit = upstream.Circuit()
    circuit.failures, circuit.until = 3, time.monotonic() - 1  # cooled down: the next call is the probe
    with pytest.raises(upstream.LocalCancel), circuit.call(tmp_path, "attach"):
        assert circuit.until > time.monotonic()  # half-open while the probe runs
        raise upstream.LocalCancel()
    assert circuit.until == 0 and circuit.failures == 3  # released, and nothing was counted


@pytest.mark.parametrize("ending", ["interrupt", "upstream_reset"])
def test_a_stream_probe_outliving_the_probe_window_never_reopens_the_circuit(tmp_path, monkeypatch, ending):
    # Live polaris: circuit-attach.json reopened again and again. A running turn's Attach stream became the
    # half-open probe, outlived the probe window and then ended; that end counted as the fourth fault.
    monkeypatch.setattr(upstream, "OPEN_S", 0.3)
    asb = FakeAsb(tmp_path, fail_after=1.0 if ending == "upstream_reset" else None)
    circuit = asb._circuit_attach = upstream.Circuit()
    circuit.failures, circuit.until = 3, time.monotonic() - 0.01  # cooled down: the next stream probes
    driver = _driver(asb, max_reconnects=0)
    driver.start("long turn", model="m", effort=None)
    # Headers release admission, but the keepalive is not a valid event.
    assert circuit.failures == 3 and circuit.until == 0
    drivers = [driver]
    if ending == "interrupt":
        began = time.monotonic()
        other = _driver(asb)
        other.start("sibling", model="m", effort=None)  # never queues behind a half-open stream
        assert time.monotonic() - began < 0.25
        drivers.append(other)
    time.sleep(0.6 if ending == "interrupt" else 1.3)  # well past the probe window (OPEN_S)
    for each in drivers:
        each.interrupt()
        each.wait(5)
        _join_readers(each)
    assert circuit.failures == (4 if ending == "upstream_reset" else 3)
    assert bool(circuit.until) == (ending == "upstream_reset")


def test_our_own_deadline_is_not_an_upstream_fault():
    circuit = upstream.Circuit()
    circuit.failures = 2
    budget = upstream.RetryBudget(0.01, None)
    time.sleep(0.03)
    with pytest.raises(BridgeError) as err, circuit.call(None, "asb"):
        budget.remaining()  # our budget ran out before another attempt: nothing reached upstream
    assert err.value.status_code == 504
    assert circuit.failures == 2 and circuit.until == 0


@pytest.mark.parametrize("kind", ["attach", "asb"])
def test_a_follow_up_start_waits_out_a_briefly_open_circuit(tmp_path, monkeypatch, kind):
    asb = FakeAsb(tmp_path)
    circuit = upstream.Circuit()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = time.monotonic()
    opens = clock.monotonic() + 0.8
    circuit.failures, circuit.until = 3, opens

    def advance(seconds):
        assert 0 < seconds <= opens - clock.monotonic()
        clock.monotonic.return_value += seconds

    monkeypatch.setattr(asb_module, "time", clock)
    monkeypatch.setattr(upstream, "time", clock)
    monkeypatch.setattr(circuit.changed, "wait", advance)
    setattr(asb, "_circuit_" + kind, circuit)
    driver = _driver(asb)
    # Neither the caller nor the Attach reader thread holds a request_deadline: the start supplies it.
    driver.start("interrupt follow-up", model="m", effort=None)
    assert driver.status == TURN_RUNNING and asb.messages == ["interrupt follow-up"]
    assert clock.monotonic() == opens
    driver.interrupt()
    driver.wait(5)
    _join_readers(driver)


def test_a_start_still_fails_fast_when_the_circuit_outlasts_its_connect_window(tmp_path, monkeypatch):
    asb = FakeAsb(tmp_path)
    circuit = asb._circuit_attach = upstream.Circuit()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = time.monotonic()
    monkeypatch.setattr(asb_module, "time", clock)
    monkeypatch.setattr(upstream, "time", clock)
    circuit.failures, circuit.until = 3, clock.monotonic() + 8
    monkeypatch.setattr(circuit.changed, "wait", Mock(side_effect=AssertionError("waited on a refused start")))
    driver = AsbTurnDriver(asb, "thr-1", connect_timeout_s=1)
    with pytest.raises(BridgeError) as err:
        driver.start("x", model="m", effort=None)
    assert err.value.code == "upstream_unavailable" and err.value.retry_after >= 1
    assert err.value.details["circuit"] == "attach" and "nothing was sent" in str(err.value)
    assert asb.messages == []


def test_a_start_waits_behind_a_reopening_circuit_no_longer_than_its_connect_window(tmp_path, monkeypatch):
    asb = FakeAsb(tmp_path)
    circuit = asb._circuit_asb = upstream.Circuit()
    began = time.monotonic()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = began
    monkeypatch.setattr(asb_module, "time", clock)
    monkeypatch.setattr(upstream, "time", clock)
    circuit.failures, circuit.until = 3, began + 0.5
    reopenings = []

    def wait(seconds):
        # The caller holds the circuit lock. Model a sibling reopening it during the condition wait.
        clock.monotonic.return_value += seconds
        assert clock.monotonic() - began < 2.5, "start waited beyond its connect window"
        if circuit.until - clock.monotonic() < 0.2:
            circuit.until = clock.monotonic() + 0.5
            reopenings.append(circuit.until)

    monkeypatch.setattr(circuit.changed, "wait", wait)
    driver = AsbTurnDriver(asb, "thr-1", connect_timeout_s=1.5)
    with pytest.raises(BridgeError) as err:
        driver.start("x", model="m", effort=None)
    assert err.value.code == "upstream_unavailable" and asb.messages == []
    assert reopenings and clock.monotonic() - began < 2.5


def _refused(turn, kind):
    row = {"name": "essay", "helpers": ["essay"], "turn": turn, "_kind": kind}
    startup = WorkerStartup(time.monotonic() + 60, threading.Event(), lambda *_: None)
    startup.stage = "start"
    exc = BridgeError("attach upstream unavailable. Retry shortly.", code="upstream_unavailable")
    exc.retry_after = 9
    startup.cause = exc
    return row, _receipt(row, "essay", startup, "upstream_unavailable", exc)


def _decision(row, data, **extra):
    turn = dict(turn=row["turn"], status="failed", error_code="upstream_unavailable", diagnostics=data, **extra)
    row.update(id="g", turns=[turn])
    return advice.guidance(dict(row, items=list(rescue.observations(row, None))))


def test_a_refused_follow_up_says_to_send_again():
    row, data = _refused(4, "interrupt")
    assert data["submission"] == "rejected" and data["remote_turn_created"] is False
    assert data["retry_safe"] is True and data["retryable"] is True
    assert data["retry_after_ms"] == 9000
    step = _decision(row, data)
    args = step["next_call_template"]["arguments"]
    assert step["next_call"] is None and step["next_call_template"]["tool"] == "worker_send"
    assert step["next_call_template"]["required"] == ["message"]
    assert args["name"] == "essay" and args["expected_generation_id"] == "g" and args["request_key"]
    assert "worker_send" in step["suggested_action"] and "request_key" in step["suggested_action"]
    assert "worker_close" not in step["suggested_action"]
    text = agent_spec.error_text("upstream_unavailable")
    assert "retry once" not in text.lower() and "next_call" in text
    # The turn-level record keeps the same advice.
    row["_diagnostics"] = {"essay": data}
    receipt = turn_diagnostics(row, "failed", "upstream_unavailable", None, 9, False)
    assert _decision(row, receipt) == step and "next_call" not in receipt


def test_a_refused_spawn_retries_the_original_tool():
    row, data = _refused(1, "spawn")
    assert data["retryable"] is True
    step = _decision(row, data)
    assert step["next_call"] is None
    retry = step["next_call_template"]
    assert retry["tool"] == "worker_spawn" and retry["required"] == ["prompt"]
    assert retry["arguments"]["expected_generation_id"] == "g" and retry["arguments"]["request_key"]
    assert step["retry_safe"] and "worker_spawn" in step["suggested_action"]


def test_a_partly_run_batch_never_advises_repeating_the_send():
    row, data = _refused(2, "send")
    ran = dict(data, error_code=None, run_ms=1200, retry_safe=False)
    row.update(helpers=["essay", "cli"], _diagnostics={"essay": data, "cli": ran})
    out = turn_diagnostics(row, "failed", "upstream_unavailable", None, 9, False)
    assert not out["retryable"] and not out.get("next_call")
    members = dict(
        essay=dict(status="failed", error_code="upstream_unavailable", diagnostics=data),
        cli=dict(status="completed", diagnostics=ran),
    )
    step = _decision(row, out, parts={"essay": "", "cli": "answer"}, settings=dict(confirmed=members))
    assert step["next_call"] == dict(
        tool="worker_result", arguments=dict(name="cli", turn=2, ack=True, expected_generation_id="g")
    )
    assert not step["retry_safe"]
