# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import httpx

from dot_bridge import service_drift as drift


def test_account_budget_survives_timer_restarts(tmp_path):
    # Two profiles using the same workspace make one regular request every eight hours.
    for hour in range(24):
        assert drift.reserve(tmp_path, hour * 3600, urgent=False) == (hour % 8 == 0)
    assert all(drift.reserve(tmp_path, 23 * 3600 + minute * 60, urgent=True) for minute in (15, 30, 45))
    assert not drift.reserve(tmp_path, 24 * 3600 - 1, urgent=True)


def test_probe_reads_renewal_fields(tmp_path):
    calls = []

    def serve(request):
        import json

        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"response": {"spec": {"leaseExpiresAt": {}, "installScript": ""}}})

    asb = SimpleNamespace(asb_url="https://service.invalid/grpc", _headers=lambda **kw: ({}, ""))
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        assert drift.probe(asb, "lease-id", client)["kind"] == "ok"
    assert len(calls) == 1 and calls[0]["method"].endswith("EnvironmentService/ReadEnvironmentSpec")
    assert calls[0]["request"] == {"environment_id": "lease-id"}


def observed(response):
    asb = SimpleNamespace(asb_url="https://service.invalid/grpc", _headers=lambda **kw: ({}, ""))
    with httpx.Client(transport=httpx.MockTransport(lambda req: response)) as client:
        return drift.probe(asb, "lease", client)


def test_service_changes_have_distinct_evidence():
    field = observed(httpx.Response(200, json={"spec": {"installScript": "", "grantEndsAt": 42}}))
    assert field == {"kind": "field", "old": "spec.lease_expires_at", "seen": "spec.grantEndsAt"}
    address = observed(httpx.Response(307, headers={"Location": "https://next.invalid/v2?private=secret"}))
    assert address == {
        "kind": "address",
        "old": drift.address("https://service.invalid/grpc"),
        "seen": drift.address("https://next.invalid/v2"),
    }
    assert observed(httpx.Response(404))["kind"] == "endpoint"
    assert observed(httpx.Response(501, json={"error": {"code": "UNIMPLEMENTED"}}))["kind"] == "method"


def test_inconclusive_results_do_not_confirm_or_clear_changes():
    assert observed(httpx.Response(401))["kind"] == "authentication"
    assert observed(httpx.Response(404, json={"error": {"code": 5}}))["kind"] == "lease"
    outage = observed(httpx.Response(503))
    assert outage["kind"] == "unavailable"
    moved = observed(httpx.Response(307, headers={"Location": "/v2"}))
    state = {}
    for now, sample in [(0, moved), (300, outage), (600, {"kind": "ok"})]:
        drift.advance(state, sample, now)
        assert not state.get("active")
    for now in (1000, 1900):
        drift.advance(state, moved, now)
    assert state["active"] == moved
    drift.advance(state, outage, 2200)
    assert state["active"] == moved
    drift.advance(state, {"kind": "ok"}, 2500)
    assert not state.get("active")


def test_tls_and_network_evidence():
    import ssl

    exc = httpx.ConnectError("handshake")
    exc.__cause__ = ssl.SSLCertVerificationError(1, "untrusted")
    assert drift.transport_failure(exc, proxy=False)["kind"] == "certificate"
    assert drift.transport_failure(exc, proxy=True)["kind"] == "proxy_tls"
    assert drift.transport_failure(httpx.ConnectError("offline"), proxy=False)["kind"] == "network"


def test_change_and_recovery_survive_restart(tmp_path):
    from dot_bridge import events

    home, root = tmp_path / "profile", tmp_path / "account"
    root.mkdir()
    finding = dict(kind="method", old="ReadEnvironmentSpec", seen="UNIMPLEMENTED")
    for i, result in enumerate([finding, finding, finding, {"kind": "ok"}, {"kind": "ok"}]):
        drift.record(home, root, result, 1000 + 900 * i)
    rows = events.read(home, 0, fitness="contract")
    assert [r["kind"] for r in rows] == ["service.contract_changed", "service.contract_restored"]
    assert all("ReadEnvironmentSpec" in r["detail"] for r in rows)
    assert not events.journal(home).exists()
    assert not events.journal(home, "route").exists()


def test_lease_read_and_timer_never_dispatch_credentials_to_redirect(monkeypatch):
    from dot_bridge.asb import AsbClient
    from dot_bridge.errors import BridgeError

    calls = []

    def serve(req):
        calls.append((str(req.url), req.headers.get("Authorization"), req.headers.get("X-Account")))
        if req.url.host == "service.invalid":
            return httpx.Response(307, headers={"Location": "https://moved.invalid/other?ticket=private"})
        return httpx.Response(200, json={"response": {}})

    original = "https://service.invalid/grpc"
    headers = {"Authorization": "Bearer synthetic", "X-Account": "synthetic"}
    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as client:
        asb = AsbClient(SimpleNamespace(), asb_url=original, http_client=client, user_agent="test")
        monkeypatch.setattr(asb, "_headers", lambda **kw: (headers, "synthetic"))
        try:
            asb.unary("EnvironmentService/ReadEnvironmentSpec", {"environment_id": "test"})
        except BridgeError:
            pass
        for _ in range(2):
            result = drift.probe(asb, "test", client)
            assert result["seen"] == drift.address("https://moved.invalid/other")
        assert asb.asb_url == original
    assert calls == [(original, "Bearer synthetic", "synthetic")] * 3


def test_throttled_confirmation_still_uses_next_regular_slot(tmp_path, monkeypatch):
    root = tmp_path / "account"
    now = 8 * drift.HOUR
    drift.reserve(root, 0, urgent=False)
    for t in (0, 900, 1800):
        drift.reserve(root, t, urgent=True)
    finding = observed(httpx.Response(404))
    drift.record(tmp_path, root, finding, 2700)
    monkeypatch.setattr(drift, "compute_root", lambda *args: root)
    monkeypatch.setattr(drift.time, "time", lambda: now)
    requests = []

    def serve(req):
        requests.append(req)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(httpx, "Client", lambda **kw: client)
    asb = SimpleNamespace(asb_url="https://service.invalid/grpc", _headers=lambda **kw: ({}, ""))
    monitor = drift.Monitor(tmp_path, asb)
    rows = {"lease": {"state": "running", "account": root.name, "environment_id": "id"}}
    monitor.tick(rows)
    monitor.thread.join(4)
    assert not monitor.thread.is_alive()
    assert len(requests) == 1
    assert drift._read(root / "service-contract.json")["active"] == finding


def test_existing_lease_read_samples_failed_endpoint(monkeypatch, tmp_path):
    import pytest
    from dot_bridge.asb import AsbClient
    from dot_bridge.compute_lifecycle import machine_spec
    from dot_bridge.errors import BridgeError

    url = "https://service.invalid/grpc"
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404))) as client:
        asb = AsbClient(SimpleNamespace(), asb_url=url, http_client=client, user_agent="test")
        monkeypatch.setattr(asb, "_headers", lambda **kw: ({}, ""))
        monitor = drift.Monitor(tmp_path, asb)
        manager = SimpleNamespace(asb=asb, contract_monitor=monitor)
        with pytest.raises(BridgeError):
            machine_spec(manager, {"environment_id": "env", "account": "account"})
        assert monitor.latest[2] == dict(kind="endpoint", old=drift.address(url), seen="HTTP 404")


def test_timer_reports_each_confirmed_change_and_recovers(tmp_path, monkeypatch):
    from dot_bridge import events

    root = tmp_path / "account"
    row = dict(state="running", environment_id="sample", account=root.name)
    url = "https://service.invalid/grpc"
    asb = SimpleNamespace(asb_url=url, _headers=lambda **kw: ({}, ""))
    monkeypatch.setattr(drift, "compute_root", lambda *args: root)
    clock = 1
    monkeypatch.setattr(drift, "time", SimpleNamespace(time=lambda: clock, monotonic=lambda: clock))
    calls = []
    real_client = httpx.Client

    def serve(req):
        calls.append(req.url)
        return reply

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(serve)))
    good = httpx.Response(200, json={"spec": {"installScript": "", "leaseExpiresAt": {}}})
    for i, (expected, broken) in enumerate(
        (
            ("field", httpx.Response(200, json={"spec": {"installScript": "", "grantEndsAt": 4}})),
            ("address", httpx.Response(307, headers={"Location": "https://moved.invalid/grpc"})),
            ("endpoint", httpx.Response(404)),
        )
    ):
        monitor = drift.Monitor(tmp_path, asb)
        for elapsed, reply in ((0, broken), (900, broken), (8 * 3600, good)):
            clock = i * 86400 + elapsed + 1
            monitor.tick({"lease": row})
            monitor.thread.join(3)
            assert not monitor.thread.is_alive()
            found = drift._read(root / "service-contract.json").get("active")
            assert (found["kind"] if found else None) == (expected if elapsed == 900 else None)
    rows = events.read(tmp_path, 0, fitness="contract")
    assert [r["kind"] for r in rows] == ["service.contract_changed", "service.contract_restored"] * 3
    assert calls == [httpx.URL(url)] * 9


def test_unrelated_success_body_cannot_confirm_field_change(tmp_path):
    portal = {"login_required": True}
    state = {}
    monitor = drift.Monitor(tmp_path, None)
    monitor.sample({"account": "sample"}, portal)
    drift.advance(state, monitor.latest[2], 1)
    drift.advance(state, observed(httpx.Response(200, json=portal)), 1 + drift.CONFIRM_S)
    assert "active" not in state
    assert observed(httpx.Response(200, json={"response": {"spec": {}}}))["kind"] == "field"


def test_recovery_survives_unwritable_event_journal(tmp_path, monkeypatch):
    from dot_bridge import events

    home, root = tmp_path / "profile", tmp_path / "account"
    root.mkdir()
    changed = dict(kind="method", old="ReadEnvironmentSpec", seen="UNIMPLEMENTED")
    drift.record(home, root, changed, 0)
    drift.record(home, root, changed, drift.CONFIRM_S)
    monkeypatch.setattr(events, "_append", lambda *args, **kwargs: False)
    drift.record(home, root, dict(kind="ok"), 2 * drift.CONFIRM_S)
    assert "active" not in drift._read(root / "service-contract.json")


def test_replacement_finding_does_not_announce_recovery(tmp_path):
    from dot_bridge import events

    root = tmp_path / "account"
    root.mkdir()
    for i, code in enumerate((404, 404, 501, 501)):
        response = httpx.Response(code, json={"error": {"code": "UNIMPLEMENTED"}} if code == 501 else {})
        drift.record(tmp_path, root, observed(response), i * drift.CONFIRM_S)
    assert [r["kind"] for r in events.read(tmp_path, 0, fitness="contract")] == ["service.contract_changed"] * 2


def test_probe_bounds_untrusted_bodies_and_skips_redirect_body():
    from dot_bridge.upstream import MAX_DIAGNOSIS_BYTES

    class Body(httpx.SyncByteStream):
        def __init__(self, limit):
            self.limit = limit
            self.yielded = 0

        def __iter__(self):
            while self.yielded < self.limit:
                self.yielded += 1
                yield b" " * 1024
            raise AssertionError("probe kept reading")

    for status, limit, kind in [(200, MAX_DIAGNOSIS_BYTES // 1024 + 1, "unavailable"), (307, 0, "address")]:
        body = Body(limit)
        response = httpx.Response(status, stream=body, headers={"Location": "/new"})
        assert observed(response)["kind"] == kind
        assert body.yielded <= limit


def test_fresh_lease_sample_avoids_duplicate_request(tmp_path, monkeypatch):
    root = tmp_path / "account"
    root.mkdir()
    row = {"account": root.name, "environment_id": "lease"}
    monkeypatch.setattr(drift, "compute_root", lambda *args: root)
    monkeypatch.setattr(drift, "probe", lambda *args: calls.append(1) or dict(kind="unavailable"))
    calls = []
    monitor = drift.Monitor(tmp_path, None)
    monitor.sample(row, {"spec": {"installScript": ""}})
    monitor.check([row], False)
    assert calls == []
    state = drift._read(root / "service-contract.json")
    assert state["pending"]["result"]["old"] == "spec.lease_expires_at"
    assert not state.get("budget")


def test_address_evidence_omits_private_path_segments():
    source = "https://service.invalid/service/local-ticket"
    first = drift.redirect(source, "/signin/private-ticket")
    other = drift.redirect(source, "/signin/different-ticket")
    assert "ticket" not in str(first)
    assert first["seen"] != other["seen"]
    assert first == drift.redirect(source, "/signin/private-ticket?temporary=1")


def test_typed_error_beats_ambiguous_http_not_found():
    for code, kind in [(7, "authentication"), (14, "unavailable"), (5, "lease")]:
        for body in [{"error": {"code": code}}, {"code": code, "error": {"message": "request failed"}}]:
            assert observed(httpx.Response(404, json=body))["kind"] == kind
    assert (
        observed(httpx.Response(404, json={"error": "denied"}, headers={"grpc-status": "7"}))["kind"]
        == "authentication"
    )


def test_concurrent_public_tls_finding_survives_ordinary_success(tmp_path, monkeypatch):
    root = tmp_path / "account"
    root.mkdir()
    row = {"account": root.name, "environment_id": "lease"}
    monkeypatch.setattr(drift, "compute_root", lambda *args: root)
    tls = dict(kind="proxy_tls", old="public trust", seen="verification failed")

    def reserve(*args, **kwargs):
        # Another timer publishes the result of its earlier probe while this reader checks its slot.
        drift.record(tmp_path, root, tls, 0)
        drift.record(tmp_path, root, tls, drift.CONFIRM_S)
        return False

    monkeypatch.setattr(drift, "reserve", reserve)
    monitor = drift.Monitor(tmp_path, None)
    monitor.sample(row, {"spec": {"install_script": "", "lease_expires_at": {}}})
    monitor.check([row], False)
    assert drift._read(root / "service-contract.json").get("active") == tls


def test_unavailable_diagnostic_thread_leaves_timer_running(tmp_path, monkeypatch):
    def cannot_start(thread):
        raise RuntimeError("cannot start a new thread")

    monkeypatch.setattr(drift.threading.Thread, "start", cannot_start)
    monitor = drift.Monitor(tmp_path, None)
    rows = {"lease": {"state": "running", "environment_id": "lease"}}
    monitor.tick(rows)
    assert monitor.next_check > drift.time.monotonic()


def test_redirect_requires_an_observed_http_destination():
    url = "https://service.invalid/grpc"
    for location in [None, "   ", "ftp://service.invalid/other"]:
        headers = {"Location": location} if location is not None else {}
        assert observed(httpx.Response(302, headers=headers))["kind"] == "unavailable"
        assert drift.redirect(url, location)["kind"] == "unavailable"


def test_recovery_survives_invalid_event_tail(tmp_path):
    from dot_bridge import events

    root = tmp_path / "account"
    root.mkdir()
    finding = observed(httpx.Response(404))
    drift.record(tmp_path, root, finding, 0)
    drift.record(tmp_path, root, finding, drift.CONFIRM_S)
    journal = events.journal(tmp_path, "contract")
    with journal.open("ab") as stream:
        stream.write(b"{}\n")
    drift.record(tmp_path, root, {"kind": "ok"}, 2 * drift.CONFIRM_S)
    assert "active" not in drift._read(root / "service-contract.json")
