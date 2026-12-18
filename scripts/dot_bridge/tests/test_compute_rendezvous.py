"""Offline route selection, admission fences and lease cleanup."""

import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_routes import HANDLE, admitted_row, args_for, lease, pinned  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_rendezvous as route
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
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
    assert "compute proxy %n" in session.ssh_config(tmp_path, "portal")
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
    session.proxy(SimpleNamespace(home=tmp_path, asb=None), HANDLE, "rendezvous")
    assert authorize.call_count == 2
    connect.assert_called_once_with(None, "portal", "test")


def test_admission_failure_never_falls_back(monkeypatch):
    monkeypatch.setattr(admission, "authorize", Mock(side_effect=BridgeError("revoked")))
    monkeypatch.setattr(route, "prepare", lambda *a: pytest.fail("used refused lease"))
    monkeypatch.setattr(session.compute_transport, "portal_socket", lambda *a: pytest.fail("used refused lease"))
    with pytest.raises(BridgeError):
        session.proxy(None, HANDLE, "rendezvous")


@pytest.mark.parametrize("target,version", [("prod", 3), ("v0100", 2)])
def test_mint_reuse_revoke_and_guest_delivery(lease, tmp_path, monkeypatch, target, version):  # noqa: F811
    row = admitted_row(lease)
    row["compute"]["ssh"].update(pid=42, birth="99")
    lease.m._store(HANDLE, row)
    monkeypatch.setenv("RDV_WORKER", target)
    keys = route.compute_keys
    with keys.directory(lease.m.home, HANDLE, create=True):
        pass
    monkeypatch.setattr(route.rdvlib, "_dpapi", lambda data, protect: data)
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({}, row["compute"]["grant"]))
    monkeypatch.setattr(session, "guest_home", lambda *a: "/home/agent")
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
    assert 60 <= mint.call_args.kwargs["ttl_s"] <= row["compute"]["ttl_seconds"]
    argv = shell.call_args_list[1].args[-1]
    assert ("-v0100" in argv) == (version == 2)
    assert argv[argv.index("-port") + 1] == str(row["compute"]["ssh"]["port"])
    assert mint.return_value["container_token"] not in repr(shell.call_args_list)
    assert write.call_args.args[-1] == mint.return_value["container_token"].encode()
    monkeypatch.setenv("RDV_WORKER", "next")
    keys.erase(lease.m.home, HANDLE)
    revoke.assert_called_once_with(first["lease"], first["token"], origin=base)


def test_failed_guest_launch_revokes_mint(lease, monkeypatch):  # noqa: F811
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
    revoke = Mock(return_value=(200, {}))
    monkeypatch.setattr(route.rdvlib, "revoke", revoke)
    monkeypatch.setattr(route, "_start", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        route.prepare(lease.m, HANDLE, row)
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
