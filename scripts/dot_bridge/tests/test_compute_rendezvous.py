"""Offline route selection, admission fences and lease cleanup."""

import http.client
import io
import os
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_routes import HANDLE, admitted_row, args_for, lease, pinned  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_rendezvous as route
from dot_bridge import compute_session as session
from dot_bridge import compute_writers
from dot_bridge.errors import BridgeError


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("RDV_"):
            monkeypatch.delenv(key)
    state = tmp_path / "rdv"
    state.mkdir()
    monkeypatch.setenv("RDV_STATE_DIR", str(state))
    monkeypatch.setattr(route.rdvlib, "STATE", state)
    monkeypatch.setattr(route.rdvlib, "STORE", state / "store.dpapi")
    monkeypatch.setattr(route.rdvlib, "LEDGER", state / "leases.jsonl")
    monkeypatch.delenv("RDV_WORKER", raising=False)
    monkeypatch.delenv("RDV_PROTO", raising=False)


def test_stock_selection_and_explicit_portal(tmp_path):
    assert "compute proxy %n" in session.ssh_config(tmp_path)
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nbulk_route="rendezvous"\n')
    assert "compute proxy --route rendezvous %n" in session.ssh_config(tmp_path)
    assert "compute proxy --route portal %n" in session.ssh_config(tmp_path, "portal")
    assert "compute known-host %n" in session.ssh_config(tmp_path)


def test_bulk_ssh_keeps_pin_and_command(tmp_path):
    host = pinned(tmp_path)
    argv, _ = session.ssh_invocation(
        SimpleNamespace(home=tmp_path), HANDLE, {"compute": {"ssh": {"host_key": host}}}, "rendezvous", ["echo", "a b"]
    )
    assert any("compute proxy --route rendezvous " + HANDLE in arg for arg in argv)
    assert "StrictHostKeyChecking=yes" in argv
    assert argv[-1] == "echo 'a b'"


def test_json_plan_does_not_mint(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(admission, "prove", lambda m, w, r: r["compute"]["grant"])
    monkeypatch.setattr(route.rdvlib, "mint", lambda **kw: pytest.fail("JSON plan minted a lease"))
    out, rc = admission.connect(lease.m, args_for(route="rendezvous", as_json=True))
    assert rc == 0
    assert out["route_chosen"] == "rendezvous"
    assert out["ssh_argv"][-2:] == ["--route", "rendezvous"]


def test_portal_fallback_reauthorizes_before_stream(monkeypatch, tmp_path):
    authorize = Mock(return_value=(HANDLE, {"compute": {"ssh": {"origin": "portal"}}}))
    monkeypatch.setattr(admission, "authorize", authorize)
    monkeypatch.setattr(route, "prepare", Mock(side_effect=route.WorkerUnavailable))
    monkeypatch.setattr(session.compute_keys, "directory", lambda *args: nullcontext(None))
    monkeypatch.setattr(session, "portal_token", lambda d: "test")
    connect = Mock()
    monkeypatch.setattr(session.compute_transport, "portal_socket", connect)
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    monkeypatch.setattr(session.compute_transport, "pump", Mock())
    monkeypatch.setattr(compute_writers, "activity", lambda *args: nullcontext())
    session.proxy(SimpleNamespace(home=tmp_path, asb=None), HANDLE, "rendezvous")
    assert authorize.call_count == 2
    connect.assert_called_once()
    assert connect.call_args.args == (None, "portal", "test")


def test_admission_failure_never_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(admission, "authorize", Mock(side_effect=BridgeError("revoked")))
    monkeypatch.setattr(route, "prepare", lambda *a: pytest.fail("used refused lease"))
    monkeypatch.setattr(session.compute_transport, "portal_socket", lambda *a: pytest.fail("used refused lease"))
    with pytest.raises(BridgeError):
        session.proxy(SimpleNamespace(home=tmp_path), HANDLE, "rendezvous")


@pytest.mark.parametrize("target,version", [("prod", 3), ("v0100", 2)])
@pytest.mark.parametrize("uml", [False, True])
def test_mint_reuse_revoke_and_guest_delivery(lease, tmp_path, monkeypatch, target, version, uml):  # noqa: F811
    row = admitted_row(lease)
    if uml:
        row["compute"].update(guest_options={}, guest_node={"node_sha": "fixture"})
        row["compute"]["checks"].update(guest_tls={"ok": True}, guest_tailnet={"ok": True})
        row["compute"]["ssh"]["port"] = 2022
    row["compute"]["ssh"].update(pid=42, birth="99")
    lease.m._store(HANDLE, row)
    monkeypatch.setenv("RDV_WORKER", target)
    keys = route.compute_keys
    with keys.directory(lease.m.home, HANDLE, create=True):
        pass
    monkeypatch.setattr(route.rdvlib, "_dpapi", lambda data, protect: data)
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({}, row["compute"]["grant"]))
    monkeypatch.setattr(session, "guest_home", lambda *a: "/home/user")
    shell, write = Mock(), Mock()
    monkeypatch.setattr(session, "shell", shell)
    monkeypatch.setattr(session, "write_guest", write)
    base = "https://unit.invalid"
    mint = Mock(
        return_value={
            "lease": "a" * 32 + ".abc." + "b" * 32,
            "client_token": "dbr1p." + "x" * 43,
            "container_token": "dbr1c." + "y" * 43,
            "expires_at": int((time.time() + 600) * 1000),
        }
    )
    monkeypatch.setattr(route.rdvlib, "base_url", lambda: base)
    monkeypatch.setattr(route.rdvlib, "mint", mint)
    monkeypatch.setattr(route.rdvlib, "status", Mock(return_value=(200, {})))
    revoke = Mock(return_value=(200, {}))
    monkeypatch.setattr(route.rdvlib, "revoke", revoke)
    first = route.prepare(lease.m, HANDLE, row)
    assert first == route.prepare(lease.m, HANDLE, row)
    mint.assert_called_once()
    assert 60 <= mint.call_args.kwargs["ttl_s"] <= row["compute"]["grant"] - row["create_at"]
    argv = shell.call_args_list[1].args[-1]
    assert ("-uml" in argv) == uml
    assert ("-v0100" in argv) == (version == 2)
    assert argv[argv.index("-port") + 1] == str(row["compute"]["ssh"]["port"])
    assert mint.return_value["container_token"] not in repr(shell.call_args_list)
    assert write.call_args.args[-1] == mint.return_value["container_token"].encode()
    monkeypatch.setenv("RDV_WORKER", "next")
    keys.erase(lease.m.home, HANDLE)
    revoke.assert_called_once_with(first["lease"], first["token"], origin=base)


@pytest.mark.parametrize(
    "failure,rollback",
    [(OSError, 200), (route.WorkerUnavailable, 503), (route.WorkerUnavailable, "tls_eof"), (BridgeError, 503)],
)
def test_failed_guest_launch_revokes_mint(lease, monkeypatch, failure, rollback):  # noqa: F811
    row = admitted_row(lease)
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({}, row["compute"]["grant"]))
    monkeypatch.setattr(route.rdvlib, "_dpapi", lambda data, protect: data)
    monkeypatch.setattr(route.rdvlib, "base_url", lambda: "https://unit.invalid")
    minted = {
        "lease": "a" * 32 + ".abc." + "b" * 32,
        "client_token": "dbr1p." + "x" * 43,
        "container_token": "dbr1c." + "y" * 43,
        "expires_at": int((time.time() + 600) * 1000),
    }
    monkeypatch.setattr(route.rdvlib, "mint", lambda **kwargs: minted)
    if rollback == "tls_eof":
        response = http.client.HTTPResponse(
            SimpleNamespace(makefile=lambda *a: io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"))
        )
        response.begin()
        monkeypatch.setattr(response, "read1", Mock(side_effect=ssl.SSLEOFError()))
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: SimpleNamespace(open=lambda *a, **k: response))
        revoke = Mock(wraps=route.rdvlib.revoke)
    else:
        revoke = Mock(return_value=(rollback, {}))
    monkeypatch.setattr(route.rdvlib, "revoke", revoke)
    monkeypatch.setattr(route, "_start", Mock(side_effect=failure("launch refused")))
    if failure is route.WorkerUnavailable:
        authorize = Mock(return_value=(HANDLE, row))
        monkeypatch.setattr(admission, "authorize", authorize)
        monkeypatch.setattr(session, "portal_token", lambda *a: "fixture")
        monkeypatch.setattr(session.compute_transport, "portal_socket", Mock())
        monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
        pump = Mock()
        monkeypatch.setattr(session.compute_transport, "pump", pump)
        session.proxy(lease.m, HANDLE, "rendezvous")
        assert authorize.call_count == 2
        pump.assert_called_once()
    else:
        with pytest.raises(failure, match="launch refused"):
            route.prepare(lease.m, HANDLE, row)
    with route.compute_keys.directory(lease.m.home, HANDLE) as directory:
        assert route._read(directory, "rdv-prod-3.dpapi")["active"] is False
    revoke.assert_called_once_with(minted["lease"], minted["client_token"], origin="https://unit.invalid")


def test_certification_ticket_cannot_prepare_bulk_route(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    monkeypatch.setenv(session.TICKET_ENV, admission.issue(row["compute"], "certify"))
    with pytest.raises(BridgeError, match="session admission"):
        route.prepare(lease.m, HANDLE, row)


def test_frozen_proxy_uses_credit_and_delivers_bytes(monkeypatch):
    import asyncio
    import io

    from dot_bridge.rendezvous import rdv_proxy

    async def check():
        sent = asyncio.Event()
        consumed = asyncio.Event()
        credit = route.rdvlib.Credit()
        credit.add("credit:+512")
        sink = io.BytesIO()

        class Socket:
            dbr_credit = credit

            async def send(self, data):
                assert data == b"SSH-client"
                assert credit.avail == 512 - len(data)
                sent.set()

            async def close(self):
                await consumed.wait()

            async def __aiter__(self):
                await sent.wait()
                yield b"SSH-server"
                consumed.set()
                yield "eof"

        async def open_leg(*args):
            return Socket(), {}

        monkeypatch.setattr(route.rdvlib, "open_leg", open_leg)
        monkeypatch.setattr(rdv_proxy.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"SSH-client")))
        monkeypatch.setattr(rdv_proxy.sys, "stdout", SimpleNamespace(buffer=sink))
        await asyncio.wait_for(rdv_proxy.bridge_v2("fixture", "fixture"), 3)
        assert sink.getvalue() == b"SSH-server"

    asyncio.run(check())


@pytest.mark.parametrize("paired", [False, True])
def test_worker_falls_back_only_before_pairing(tmp_path, monkeypatch, paired):
    proxy = route.rdv_proxy

    async def fail(*args):
        if paired:
            raise ConnectionError("lost after pairing")
        raise proxy.PairingFailed()

    portal = Mock(return_value=17)
    monkeypatch.setattr(proxy, "bridge", fail)
    monkeypatch.setattr(proxy.subprocess, "call", portal)
    env = {"DBR_RDV_URL": "fixture", "DBR_RDV_TOKEN": "fixture", "RDV_PROTO": "3"}
    code = proxy.run(False, env, (str(tmp_path), HANDLE))
    if paired:
        assert code == 1
        portal.assert_not_called()
    else:
        assert code == 17
        assert portal.call_args.args[0][-3:] == ["compute", "proxy", HANDLE]
        assert "DBR_RDV_TOKEN" not in portal.call_args.kwargs["env"]


def test_observed_provisioning_grant_survives_refusal(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    short = time.time() + 25
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({}, short))
    with pytest.raises(BridgeError, match="Insufficient time"):
        route.prepare(lease.m, HANDLE, row)
    assert lease.m.record(HANDLE)["compute"]["grant"] == short


@pytest.mark.parametrize("response_kind", ["503", "truncated", "tls_eof", "malformed_json"])
def test_interrupted_setup_preserves_pending_revoke_and_reaches_portal(lease, monkeypatch, response_kind):  # noqa: F811
    row = admitted_row(lease)
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    record = dict(
        active=False, expires=time.time() + 300, origin="https://fixture.invalid", token="fixture", lease="id"
    )
    monkeypatch.setattr(route, "_read", lambda *a: record.copy())
    monkeypatch.setattr(route, "_save", Mock(side_effect=AssertionError("overwrote pending record")))
    if response_kind != "503":
        body = b"Content-Length: 1\r\n\r\n{" if response_kind == "malformed_json" else b"Content-Length: 10\r\n\r\n{}"
        response = http.client.HTTPResponse(
            SimpleNamespace(makefile=lambda *a: io.BytesIO(b"HTTP/1.1 200 OK\r\n" + body))
        )
        response.begin()
        if response_kind == "tls_eof":
            monkeypatch.setattr(response, "read1", Mock(side_effect=ssl.SSLEOFError()))
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: SimpleNamespace(open=lambda *a, **k: response))
    else:
        monkeypatch.setattr(route.rdvlib, "revoke", Mock(return_value=(503, {})))
    authorize = Mock(return_value=(HANDLE, row))
    monkeypatch.setattr(admission, "authorize", authorize)
    monkeypatch.setattr(session, "portal_token", lambda *a: "fixture")
    monkeypatch.setattr(session.compute_transport, "portal_socket", Mock())
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    pump = Mock()
    monkeypatch.setattr(session.compute_transport, "pump", pump)
    session.proxy(lease.m, HANDLE, "rendezvous")
    assert authorize.call_count == 2
    pump.assert_called_once()


def test_slow_pairing_leaves_time_for_portal(tmp_path, monkeypatch):
    import asyncio

    proxy = route.rdv_proxy
    elapsed = 210
    attempts = 0

    async def sleep(delay):
        nonlocal elapsed
        elapsed += delay

    async def recv():
        await sleep(35)
        raise TimeoutError

    async def dial(resume):
        nonlocal attempts
        attempts += 1
        await sleep(20)
        if attempts < 4:
            raise route.rdvlib.Refused(503)
        return SimpleNamespace(recv=recv, abort=lambda: None)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(route.rdvlib, "ws_dialer", lambda *a: dial)
    fallback = Mock(return_value=0)
    monkeypatch.setattr(proxy.subprocess, "call", fallback)
    assert proxy.run(False, {"DBR_RDV_URL": "fixture", "DBR_RDV_TOKEN": "fixture"}, ("profile", HANDLE)) == 0
    fallback.assert_called_once()
    assert attempts == 4
    host = pinned(tmp_path)
    argv, _ = session.ssh_invocation(
        SimpleNamespace(home=tmp_path), HANDLE, {"compute": {"ssh": {"host_key": host}}}, "rendezvous", []
    )
    timeout = int(next(arg.split("=")[1] for arg in argv if arg.startswith("ConnectTimeout=")))
    # Last attempt opens, then times out waiting for a guest. Portal needs a new admission.
    assert elapsed == 328
    assert timeout - elapsed >= 210 + 60


def test_bulk_plan_keeps_resume(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease, timer={})
    monkeypatch.setattr(admission, "prove", lambda *a: row["compute"]["grant"])
    plan, _ = admission.connect(lease.m, args_for(route="rendezvous", as_json=True))
    assert "--resume" in plan["next_argv"]
    assert plan["ssh_argv"][-1] == plan["attach_argv"][-1] == "rendezvous"


@pytest.mark.parametrize("protocol,resume", [(2, None), (3, None), (3, ("fixture", 4))])
def test_role_upgrade_rejects_redirect_before_retry(monkeypatch, protocol, resume):
    import asyncio

    from websockets.asyncio.client import connect
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    refusal = InvalidStatus(Response(302, "Found", Headers({"Location": "wss://other.invalid/"})))
    decisions = []

    async def check_policy(connection):
        decisions.append(connection.process_redirect(refusal))
        raise TimeoutError("synthetic handshake")

    monkeypatch.setattr(connect, "connect", check_policy)
    url = "wss://approved.invalid/leg"
    with pytest.raises((RuntimeError, TimeoutError)):
        asyncio.run(
            route.rdvlib.open_leg(url, "fixture") if protocol == 2 else route.rdvlib.ws_dialer(url, "fixture")(resume)
        )
    assert decisions == [refusal]


def test_fake_relay_ignores_inherited_log(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    outside = tmp_path / "operator.log"
    outside.write_bytes(b"sentinel")
    tests = Path(__file__).resolve().parents[1] / "rendezvous/tests"
    child = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "test_rdvlib_b4.ProxyEndTests"],
        cwd=tests,
        env=dict(os.environ, RDV_DEBUG="1", RDV_LOG=str(outside), RDV_STATE_DIR=str(tmp_path / "rdv")),
        capture_output=True,
        timeout=60,
    )
    assert child.returncode == 0, child.stderr.decode(errors="replace")
    assert outside.read_bytes() == b"sentinel"


@pytest.mark.parametrize("verdict,usable", [("supported", True), ("blocked", False)])
def test_previous_bulk_relay_checks_proxy_before_reuse(lease, monkeypatch, verdict, usable):  # noqa: F811
    row = admitted_row(lease)
    recipe = "439ae5ed642379ac1934184060fc118d07f144b316759f94a4a5a4774e3087ce"  # PinnedSha256
    row["compute"]["publication"]["recipe"] = recipe
    lease.m._store(HANDLE, row)
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    record = dict(
        active=True, expires=time.time() + 300, lease="fixture", token="fixture", origin="https://fixture.invalid"
    )
    monkeypatch.setattr(session, "shell", Mock(return_value=verdict))
    monkeypatch.setattr(route, "_read", Mock(return_value=record))
    monkeypatch.setattr(route.rdvlib, "status", Mock(return_value=(200, {})))
    if usable:
        assert route.prepare(lease.m, HANDLE, row) == record
    else:
        with pytest.raises(route.WorkerUnavailable):
            route.prepare(lease.m, HANDLE, row)
        route.rdvlib.status.assert_not_called()


@pytest.mark.parametrize("status", [200, 503, 403])
def test_slow_response_body_expires_before_portal_budget(monkeypatch, status):
    from dot_bridge.upstream import request_deadline

    clock = [100.0]

    class Body(io.RawIOBase):
        header = b"HTTP/1.1 200 OK\r\nContent-Length: 24\r\n\r\n"
        data = b"{}" + b" " * 22

        def readable(self):
            return True

        def readinto(self, buf):
            if self.header:
                size = min(len(self.header), len(buf))
                buf[:size], self.header = self.header[:size], self.header[size:]
                return size
            if not self.data:
                return 0
            clock[0] += 25
            buf[:1], self.data = self.data[:1], self.data[1:]
            return 1

    response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *a: io.BufferedReader(Body())))
    response.begin()
    opener = Mock(return_value=response)
    if status != 200:
        opener.side_effect = urllib.error.HTTPError("https://fixture.invalid", status, "fixture", {}, response)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: SimpleNamespace(open=opener))
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with request_deadline(310):
        if status == 403:
            assert route.rdvlib.status("fixture", "fixture", origin="https://fixture.invalid") == (403, "")
        else:
            with pytest.raises(TimeoutError):
                route.rdvlib.status("fixture", "fixture", origin="https://fixture.invalid")
    assert clock[0] - 100 < session.BULK_CONNECT_SECONDS - session.SETUP_SECONDS - 60


def test_response_watchdog_interrupts_stalled_reader(monkeypatch):
    from threading import Event

    stopped = Event()
    handler = route.rdvlib._DeadlineHTTPS(time.monotonic() + 0.05)

    def open_connection(factory, req, **kwargs):
        conn = factory("fixture.invalid")
        conn.sock = SimpleNamespace(shutdown=lambda how: stopped.set())
        return conn.getresponse()

    def read_headers(conn):
        assert stopped.wait(2), "deadline did not interrupt the blocked response"
        raise TimeoutError

    monkeypatch.setattr(handler, "do_open", open_connection)
    monkeypatch.setattr(http.client.HTTPSConnection, "getresponse", read_headers)
    with pytest.raises(TimeoutError):
        handler.https_open(None)
    handler.timer.join(2)


@pytest.mark.parametrize(
    "first,second,expected",
    [
        ("http://selected.invalid:8080", "https://unused.invalid", "supported"),
        ("https://selected.invalid", "http://unused.invalid:8080", "blocked"),
        ("http://fixture@selected.invalid", "http://unused.invalid:8080", "blocked"),
    ],
)
def test_legacy_relay_uses_first_effective_proxy(first, second, expected):
    from test_compute_isolation import SH

    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
    env.update(HTTPS_PROXY=first, HTTP_PROXY=second)
    result = subprocess.run([SH, "-c", route.LEGACY_PROXY], capture_output=True, text=True, env=env, check=True)
    assert result.stdout == expected


def test_legacy_selector_skips_unparseable_url(tmp_path):
    import shutil

    from test_compute_isolation import SH, environment, posix, require_go

    from dot_bridge import cloud_worker_env

    require_go(tmp_path / "version-probe")
    share = tmp_path / ".local/share/dot-bridge-cloud-worker"
    share.mkdir(parents=True)
    shutil.copy2(cloud_worker_env.SOURCE_DIR / "isolate.sh", share)
    env = {k: v for k, v in environment(tmp_path).items() if not k.upper().endswith("_PROXY")}
    env.update(HOME=posix(tmp_path), HTTPS_PROXY="http://broken%zz", HTTP_PROXY="http://selected.invalid:80")
    result = subprocess.run([SH, "-c", route.LEGACY_PROXY], capture_output=True, text=True, env=env, check=True)
    assert result.stdout == "supported"


def test_connect_negotiation_reserves_time_for_portal(monkeypatch):
    from threading import Event

    from dot_bridge.upstream import request_deadline

    stopped = Event()

    class SlowHeaders(io.BytesIO):
        def readline(self, *args):
            if self.tell():
                if not stopped.wait(2):
                    pytest.fail("CONNECT kept reading after its setup budget")
                raise TimeoutError("setup deadline")
            return super().readline(*args)

    def connect(conn):
        conn.sock = SimpleNamespace(
            shutdown=lambda how: stopped.set(),
            sendall=lambda data: None,
            makefile=lambda *a: SlowHeaders(b"HTTP/1.1 200 OK\\r\\n"),
            close=lambda: None,
        )
        conn._tunnel()

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://proxy.invalid:80"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda *_: False)
    with request_deadline(time.monotonic() + 0.25), pytest.raises((TimeoutError, urllib.error.URLError)):
        route.rdvlib.status("fixture", "fixture", origin="https://target.invalid")
    assert stopped.is_set()


@pytest.mark.parametrize("host", ["2001:db8::1", "fe80::1%25eth0"])
def test_legacy_ipv6_proxy_without_scratch(tmp_path, host):
    from test_compute_isolation import SH, posix

    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
    env.update(HTTPS_PROXY=f"http://[{host}]:8080", TMPDIR=posix(tmp_path / "missing"))
    result = subprocess.run([SH, "-c", route.LEGACY_PROXY], capture_output=True, text=True, env=env, check=True)
    assert result.stdout == "supported"


@pytest.mark.parametrize("status,revision", [(403, 1), (503, 0)])
def test_portal_response_after_fallback_updates_sampled_admission(lease, monkeypatch, status, revision):  # noqa: F811
    import httpx

    from dot_bridge.compute_portal import session_cookie

    row = admitted_row(lease)
    member = row["compute"]
    admission.stamp(member, HANDLE, member["ssh"])
    monkeypatch.setenv(session.TICKET_ENV, admission.issue(member, "session"))
    lease.m._store(HANDLE, row)
    lease.m.asb._headers.return_value = ({"Authorization": "Bearer fixture"}, None)
    monkeypatch.setattr(route, "prepare", Mock(side_effect=route.WorkerUnavailable))
    monkeypatch.setattr(session.compute_keys, "directory", lambda *a: nullcontext())
    monkeypatch.setattr(session, "portal_token", lambda *a: "fixture")
    transport = httpx.MockTransport(lambda req: httpx.Response(status))
    monkeypatch.setattr(
        session.compute_transport,
        "portal_socket",
        lambda asb, origin, token, *, kept: session_cookie(asb, origin, transport=transport, kept=kept),
    )
    with pytest.raises(BridgeError, match="Portal session refused"):
        session.proxy(lease.m, HANDLE, "rendezvous")
    saved = lease.m.record(HANDLE)["compute"]
    assert saved.get("admission_revision", 0) == revision
    assert ("proof" in saved, bool(saved.get("tickets"))) == (revision == 0, revision == 0)


def test_revocation_local_store_failure_stops_fallback(lease, monkeypatch):  # noqa: F811
    import json

    row = admitted_row(lease)
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    receipt = dict(
        active=False, expires=time.time() + 300, origin="https://fixture.invalid", token="fixture", lease="id"
    )
    monkeypatch.setattr(route, "_read", lambda *a: receipt.copy())
    monkeypatch.setattr(route.rdvlib, "revoke", lambda *a, **kw: (403, {}))
    monkeypatch.setattr(route.rdvlib, "load_store", Mock(side_effect=json.JSONDecodeError("local store", "{", 1)))
    authorize = Mock(return_value=(HANDLE, row))
    monkeypatch.setattr(admission, "authorize", authorize)
    with pytest.raises(json.JSONDecodeError):
        session.proxy(lease.m, HANDLE, "rendezvous")
    authorize.assert_called_once()


def test_mint_append_failure_retains_cleanup_receipt(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    origin = "https://unit.invalid"
    minted = {
        "lease": "a" * 32 + ".abc." + "b" * 32,
        "client_token": "dbr1p." + "x" * 43,
        "container_token": "dbr1c." + "y" * 43,
        "expires_at": int((time.time() + 600) * 1000),
    }
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({}, row["compute"]["grant"]))
    monkeypatch.setattr(route.rdvlib, "base_url", lambda: origin)
    monkeypatch.setattr(route.rdvlib, "_dpapi", lambda data, protect: data)
    monkeypatch.setattr(route.rdvlib, "_req", lambda *args, **kw: (200, minted.copy()))
    route.rdvlib.LEDGER.mkdir()
    revoke = Mock(return_value=(503, {}))
    monkeypatch.setattr(route.rdvlib, "revoke", revoke)
    with pytest.raises(OSError):
        route.prepare(lease.m, HANDLE, row)
    with route.compute_keys.directory(lease.m.home, HANDLE) as directory:
        pending = route._read(directory, "rdv-prod-3.dpapi")
    assert pending["lease"] == minted["lease"] and pending["active"] is False
    revoke.assert_called_once_with(minted["lease"], minted["client_token"], origin=origin)


def test_worker_configs_use_packaged_commands():
    from pathlib import Path

    project = Path(__file__).resolve().parents[1]
    for config in (project / "rendezvous/worker").glob("wrangler*.jsonc"):
        text = config.read_text()
        assert "python -m dot_bridge.rendezvous.rdv" in text, config.name
        assert "scripts/rdv.py" not in text and "RENDEZVOUS.md" not in text


@pytest.mark.parametrize("protocol", [2, 3])
def test_waiting_socket_replaced_on_another_edge(monkeypatch, protocol):
    import asyncio
    from websockets.exceptions import ConnectionClosedError

    lib = route.rdvlib
    calls = []
    url = "wss://relay.invalid/leg"

    class Socket:
        def __init__(self, messages):
            self.transport = Mock()
            self.data_received = Mock()
            self.remote_address = ("192.0.2.1", 443)
            self.messages = iter(messages)

        async def recv(self):
            msg = next(self.messages, None)
            if msg is None:
                raise ConnectionClosedError(None, None)
            return msg

        async def close(self, *args):
            pass

    first = Socket(["credit:+9"] if protocol == 2 else ["sid:lost", "park:1"])
    second = Socket(["credit:+7", "paired"] if protocol == 2 else ["sid:new", "win:256", "paired"])

    async def connect(uri, **options):
        assert uri == url
        assert options["additional_headers"] == {"X-DBR-Token": "fixture", "X-DBR-Proto": str(protocol)}
        calls.append(options)
        if len(calls) == 1:
            return first
        first.transport.abort.assert_called_once()
        assert options["host"] == "192.0.2.2"
        return second

    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ("192.0.2.1", "192.0.2.2")]

    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        if protocol == 2:
            ws, _ = await lib.open_leg(url, "fixture")
            assert ws.dbr_credit.avail == 7
        else:
            leg = await lib.ResumableLeg.open(url, "fixture")
            try:
                assert leg.sid == "new" and leg.park_s == lib.PARK_S
            finally:
                await leg.aclose()
        assert len(calls) == 2

    import socket

    monkeypatch.setattr("websockets.asyncio.client.get_proxy", lambda uri: None)
    monkeypatch.setattr(lib, "authenticated_connect", connect)
    asyncio.run(check())


def test_pair_budget_includes_replacement_dial(monkeypatch):
    import asyncio

    lib = route.rdvlib
    calls = []

    async def dial(resume):
        calls.append(resume)
        if len(calls) == 1:

            async def recv():
                raise lib.Closed(1013)

            return SimpleNamespace(recv=recv, abort=Mock())
        await asyncio.Future()

    monkeypatch.setattr(lib.random, "uniform", lambda a, b: 0)

    async def check():
        with pytest.raises(TimeoutError):
            await lib.ResumableLeg(dial).start(wait_paired=0.1)
        assert calls == [None, None]

    asyncio.run(asyncio.wait_for(check(), 2))


@pytest.mark.parametrize("first", [(503, "fixture"), TimeoutError(), urllib.error.URLError(TimeoutError())])
def test_mint_retries_once_with_own_deadline(monkeypatch, first):
    from dot_bridge.upstream import current_deadline

    lib = route.rdvlib
    replies = Mock(side_effect=[first, (200, {"lease": "receipt", "expires_at": 123})])
    budgets = []

    def request(*args, **kw):
        deadline = current_deadline()
        budgets.append(deadline and deadline - time.monotonic())
        return replies(*args, **kw)

    monkeypatch.setattr(lib, "_req", request)
    assert lib.mint(origin="https://relay.invalid", ttl_s=90)["lease"] == "receipt"
    assert replies.call_count == 2 and replies.call_args_list[0] == replies.call_args_list[1]
    assert 0 < budgets[0] <= 5 and 25 < budgets[1] <= 30  # The second one has the time of a mint in 0.2.5.
    (row,) = lib.unanswered()  # The first one may have been made.
    assert row["until"] == pytest.approx(time.time() + 90, abs=5) and lib.unanswered("another") == []
    assert len(lib.LEDGER.read_text().splitlines()) == 1


@pytest.mark.parametrize("status,count", [(503, 2), (403, 1), (429, 1)])
def test_mint_preserves_last_refusal(monkeypatch, status, count):
    lib = route.rdvlib
    request = Mock(side_effect=[(status, "first"), (503, "second")])
    monkeypatch.setattr(lib, "_req", request)
    with pytest.raises(lib.MintReplyError, match="second" if count == 2 else "first") as err:
        lib.mint()
    assert err.value.status_code == status and request.call_count == count
    assert not lib.LEDGER.exists()


@pytest.mark.parametrize("protocol", [2, 3])
@pytest.mark.parametrize("failure", ["reset", "upgrade_eof", "unavailable"])
def test_replacement_retries_transport_until_paired(monkeypatch, protocol, failure):
    import asyncio
    from unittest.mock import AsyncMock
    from websockets.datastructures import Headers
    from websockets.exceptions import ConnectionClosedError, InvalidMessage, InvalidStatus
    from websockets.http11 import Response

    lib = route.rdvlib
    waiting = Mock()
    waiting.remote_address = ("127.0.0.1", 443)
    waiting.recv = AsyncMock(side_effect=ConnectionClosedError(None, None))
    paired = Mock()
    paired.recv = AsyncMock(side_effect=["sid:new", "win:256", "paired"])
    eof = InvalidMessage("incomplete upgrade")
    eof.__cause__ = EOFError()
    interruptions = {
        "reset": [ConnectionResetError(), ConnectionResetError()],
        "upgrade_eof": [eof],
        "unavailable": [InvalidStatus(Response(503, "Unavailable", Headers()))],
    }[failure]
    connect = AsyncMock(side_effect=[waiting, *interruptions, paired])
    monkeypatch.setattr(lib, "authenticated_connect", connect)
    monkeypatch.setattr(lib, "_edge", AsyncMock(return_value={}))
    monkeypatch.setattr(lib.random, "uniform", lambda *args: 0)

    async def check():
        if protocol == 2:
            ws, _ = await lib.open_leg("wss://relay.invalid/leg", "fixture")
            assert ws is paired
        else:
            leg = await lib.ResumableLeg.open("wss://relay.invalid/leg", "fixture")
            assert leg.conn.ws is paired
            paired.close = AsyncMock()
            await leg.aclose()
        waiting.transport.abort.assert_called_once()
        assert connect.await_count == len(interruptions) + 2

    asyncio.run(asyncio.wait_for(check(), 5))


def test_mint_retry_stays_within_compute_grant(lease, monkeypatch):  # noqa: F811
    now = [int(time.time())]
    row = admitted_row(lease, clock=now[0])
    with route.compute_keys.directory(lease.m.home, HANDLE, create=True):
        pass
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({}, row["compute"]["grant"]))
    monkeypatch.setattr(route.rdvlib, "base_url", lambda: "https://unit.invalid")
    monkeypatch.setattr(route.rdvlib, "_dpapi", lambda data, protect: data)
    monkeypatch.setattr(route.rdvlib, "revoke", Mock(return_value=(200, {})))
    monkeypatch.setattr(route, "_start", Mock())
    attempts = []

    def request(method, path, body, **kw):
        attempts.append(body["ttl_s"])
        if len(attempts) == 1:
            now[0] += 5
            return 503, ""
        now[0] += 2
        return 200, {
            "lease": "a" * 32 + ".abc." + "b" * 32,
            "client_token": "dbr1p." + "x" * 43,
            "container_token": "dbr1c." + "y" * 43,
            "expires_at": (now[0] + body["ttl_s"]) * 1000,
        }

    monkeypatch.setattr(route.rdvlib, "_req", request)
    record = route.prepare(lease.m, HANDLE, row)
    assert record["active"] and record["expires"] <= row["compute"]["grant"]
    assert len(attempts) == 2 and attempts[1] < attempts[0]


def test_mint_can_expire_while_system_resolver_is_blocked(monkeypatch):
    import socket
    from threading import Event

    lib = route.rdvlib
    release, finished = Event(), Event()
    calls = []

    def resolve(*args, **kwargs):
        calls.append(args)
        try:
            assert release.wait(2), "resolver held the mint caller"
            raise socket.gaierror(socket.EAI_AGAIN, "fixture")
        finally:
            finished.set()

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(lib, "load_store", lambda: {"mint_key": "fixture"})
    monkeypatch.setattr(lib, "MINT_TIMEOUTS", (0.2, 0.2))
    try:
        with pytest.raises((TimeoutError, urllib.error.URLError)) as error:
            lib.mint(origin="https://localhost")
        assert isinstance(getattr(error.value, "reason", error.value), TimeoutError)
        assert len(calls) == 1 and not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)


def test_rendezvous_connect_tries_the_next_resolved_address(monkeypatch):
    import socket

    lib = route.rdvlib
    with socket.socket() as listener, socket.socket() as refused:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        refused.bind(("127.0.0.1", 0))
        destinations = [refused.getsockname(), listener.getsockname()]
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", dest) for dest in destinations],
        )
        handler = lib._DeadlineHTTPS(time.monotonic() + 8)  # Windows needs about 2 s to refuse a closed port.

        def check(factory, req, **kwargs):
            conn = factory("localhost", timeout=10)
            with conn._create_connection(("localhost", 443), conn.timeout, None) as sock:
                assert sock.getpeername() == listener.getsockname()
                assert 0 < sock.gettimeout() <= 8  # Less than the 10 s of the connection.

        monkeypatch.setattr(handler, "do_open", check)
        handler.https_open(None)


def test_a_mint_is_written_down_before_the_request(monkeypatch, capsys):
    """The Worker names a lease itself, so a lost answer leaves a lease without a name. The note says that it can be."""
    from dot_bridge.rendezvous import rdv

    lib, seen = route.rdvlib, []

    def request(method, path, body=None, **kw):
        seen.append(len(lib.unanswered()))
        raise ConnectionResetError("the answer was lost")

    monkeypatch.setattr(lib, "_req", request)
    with pytest.raises(ConnectionResetError):
        lib.mint(origin="https://relay.invalid", ttl_s=600)
    assert seen == [1, 2] and len(lib.unanswered()) == 2
    rdv.revoke_all()
    assert capsys.readouterr().out.count("unanswered_mint") == 2
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 601)
    assert lib.unanswered() == [] and not list((lib.STATE / "asked").glob("*.json"))


@pytest.mark.parametrize("streams", range(1, 17))
def test_a_relay_copy_stays_within_the_buffers_of_the_worker(streams):
    from dot_bridge.copy_peer import request_window

    depth, share = request_window(streams)
    assert depth >= 2 and share >= 1 and depth * share <= 20 or streams == 2
    assert 30 <= depth * share * streams <= 44 or streams == 1
