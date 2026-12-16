# SPDX-License-Identifier: 0BSD
"""Pass two. A failed native TLS teardown must not take pytest down with it."""

import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import RequestReceived

from dot_bridge import asb
from dot_bridge import env_access as env
from dot_bridge.errors import AsbRpcError


def _serve(listener, context):
    raw, _ = listener.accept()
    raw.settimeout(6)
    with context.wrap_socket(raw, server_side=True) as tls:
        assert tls.selected_alpn_protocol() == "h2"
        h2 = H2Connection(config=H2Configuration(client_side=False))
        h2.initiate_connection()
        tls.sendall(h2.data_to_send())
        while data := tls.recv(8192):
            for event in h2.receive_data(data):
                if isinstance(event, RequestReceived):
                    h2.send_headers(event.stream_id, [(":status", "200"), ("content-type", "application/x-ndjson")])
                    h2.send_data(event.stream_id, b"{}\n")
            tls.sendall(h2.data_to_send())


def _tls_probe():
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain("cert.pem", "key.pem")
    server.set_alpn_protocols(["h2"])
    context = ssl.create_default_context(cafile="cert.pem")

    def make_client(**kw):
        return httpx.Client(http2=True, verify=context, trust_env=False, **kw)

    with patch.object(asb, "make_httpx_client", make_client):
        for iteration in range(12):
            _exchange(server, idle=iteration == 0)


def _exchange(server, *, idle):
    read = ssl.SSLSocket.read
    close = ssl.SSLSocket.close
    shutdown = socket.socket.shutdown

    def observe_read(sock, *args, **kw):
        if not sock.server_side and armed.is_set():
            blocked.set()
        return read(sock, *args, **kw)

    def observe_close(sock):
        if not sock.server_side:
            closers.append(threading.current_thread())
        return close(sock)

    def observe_shutdown(sock, how):
        if isinstance(sock, ssl.SSLSocket) and not sock.server_side:
            shutdowns.append(threading.current_thread())
        return shutdown(sock, how)

    with (
        patch.object(ssl.SSLSocket, "read", observe_read),
        patch.object(ssl.SSLSocket, "close", observe_close),
        patch.object(socket.socket, "shutdown", observe_shutdown),
    ):
        blocked, armed, finished = threading.Event(), threading.Event(), threading.Event()
        handles, closers, shutdowns, errors = [], [], [], []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(6)
            url = f"https://127.0.0.1:{listener.getsockname()[1]}/"

            def serve():
                try:
                    _serve(listener, server)
                except (ConnectionError, ssl.SSLEOFError):
                    pass
                except BaseException as exc:
                    errors.append(exc)

            def consume():
                try:
                    with asb.AsbClient(SimpleNamespace(codex_home=None), asb_url=url) as client:
                        client._headers = lambda **kw: ({}, None)
                        for event in client.attach("test", timeout=10, on_response=handles.append):
                            assert event == {}
                            armed.set()
                        assert client._circuit_attach.failures == 0
                    finished.set()
                except BaseException as exc:
                    errors.append(exc)

            peer = threading.Thread(target=serve, daemon=True)
            reader = threading.Thread(target=consume, daemon=True)
            peer.start()
            reader.start()
            assert blocked.wait(5), errors
            if idle:
                # A silent connection survives several poll timeouts before cancellation.
                assert not finished.wait(0.5)
            # Confirm the blocked TLS read while the server sends no more data.
            end = time.monotonic() + 1
            while sys._current_frames()[reader.ident].f_code is not read.__code__:
                assert time.monotonic() < end, "Reader never reached the TLS read"
                time.sleep(0.001)
            handles[0].close()
            reader.join(2)
            peer.join(2)
            assert not reader.is_alive() and not peer.is_alive()
            assert not errors and finished.is_set(), errors
            assert closers and all(t is reader for t in closers)
            if sys.platform == "win32":
                assert all(t is reader for t in shutdowns)


def test_tls_reader_process_survives(tmp_path):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("The local TLS fixture needs the OpenSSL CLI.")
    (tmp_path / "loopback.cnf").write_text("[req]\ndistinguished_name=dn\n[dn]\n", encoding="ascii")
    subprocess.run(
        [
            openssl,
            "req",
            "-config",
            "loopback.cnf",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-days",
            "1",
            "-keyout",
            "key.pem",
            "-out",
            "cert.pem",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        timeout=15,
    )
    probe = subprocess.run(
        [sys.executable, "-X", "faulthandler", str(Path(__file__).resolve())],
        cwd=tmp_path,
        capture_output=True,
        timeout=60,
    )
    assert probe.returncode == 0, (hex(probe.returncode), probe.stderr.decode(errors="replace")[-1000:])


@pytest.mark.parametrize("short_record", [False, True])
def test_receiptless_create_recovers(tmp_path, monkeypatch, short_record):
    from test_w3_c import Compute, FakeBackend

    from dot_bridge import cli

    upstream = Compute()
    backend = FakeBackend()
    inventory = {
        "items": [{"environment_id": "workspace", "kind": "openai_cloud"}, {"environmentId": "pc", "kind": "user"}]
    }
    backend.list_computers = Mock(return_value=inventory)
    leases = env.Environments(tmp_path, backend, upstream)
    real = upstream.unary

    def rpc(method, request=None, **kw):
        if method.endswith("CreateOnboardingDraft"):
            raise AsbRpcError("timeout", status_code=504)
        if method.endswith("ReadConfig"):
            return {"config": {"id": request["environment_config_id"], "is_owner": True}}
        return real(method, request, **kw)

    monkeypatch.setattr(upstream, "unary", rpc)
    with pytest.raises(AsbRpcError):
        leases.start(draft=True)
    ((worker, row),) = leases.records().items()
    assert row["create_intent"] and "draft_id" not in row and "environment_id" not in row
    assert row["state"] == "cleanup_pending"
    slot = leases._reservation(row)
    assert slot.holder()
    if short_record:
        leases._save(
            {worker: {k: row[k] for k in ("mode", "state", "create_intent", "environment_config_id", "account")}}
        )
    now = time.time()
    monkeypatch.setattr(env, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(cli, "_emit", Mock())
    args = SimpleNamespace(env_verb="gc", as_json=True)
    profile = SimpleNamespace(codex_home=tmp_path)
    assert cli._run_env(args, profile, backend, upstream) == 1
    assert slot.holder() and leases.records()
    now += env.DRAFT_SETTLE_S + 1
    assert cli._run_env(args, profile, backend, upstream) == 0
    assert not slot.holder() and not leases.records()
    assert not upstream.discards
    assert env.doctor_environments(tmp_path, backend, upstream) == {"released": [], "active": [], "pending": []}
    backend.list_computers.assert_called_with(include_cloud=True)
    slot.acquire(session=worker, worker=worker, client="env")
    assert slot.release(session=worker, worker=worker, stopped=True, provisioned=False) == "released"


@pytest.mark.parametrize("uncertain", ["unowned", "unknown", "partial", "bad_clock", "draft"])
def test_draft_absence_requires_complete_evidence(tmp_path, uncertain):
    from test_w3_c import Compute, FakeBackend

    leases = env.Environments(tmp_path, FakeBackend(), Compute())
    config = {"id": "config", "is_owner": uncertain != "unowned"}
    if uncertain == "draft":
        config["draft"] = {"id": "unrelated"}
    leases.asb.unary = Mock(return_value={"config": config})
    inventory = {"items": []}
    if uncertain == "partial":
        inventory["hasMore"] = True
    if uncertain == "unknown":
        inventory["items"] = [{"environment_id": "unknown", "kind": "unexpected"}]
    leases.backend.list_computers = Mock(return_value=inventory)
    worker = "env-" + "a" * 32
    row = dict(
        mode="draft",
        account="offline",
        state="cleanup_pending",
        create_intent=True,
        environment_config_id="config",
        created=time.time() - env.DRAFT_SETTLE_S - 1,
    )
    if uncertain == "bad_clock":
        row["create_at"] = "NaN"
    slot = leases._reservation(row)
    slot.acquire(session=worker, worker=worker, client="env")
    leases._store(worker, row)
    assert leases.gc()["pending"] == [worker]
    assert slot.holder() and leases.records()
    assert not leases.asb.discards


def test_export_paths_and_receipts(tmp_path, monkeypatch):
    from test_w3_c import Capture, answer_script, make_bundle, server, tool, wait_ready

    from dot_bridge.container_lock import ContainerLock
    from dot_bridge.worker_plane import WorkerPool

    client = Capture()
    answer_script(client)
    monkeypatch.setattr(ContainerLock, "cooldown_left", lambda self: 0)
    monkeypatch.setattr(WorkerPool, "post_provision", lambda *args: None)
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    d = server(tmp_path, make_bundle(client), result_root=tmp_path)
    try:
        result = tool(
            d,
            "spawn",
            name="one",
            prompt="copy",
            environment="managed",
            allow_writes=True,
            files=[dict(path="work/copy", content="checkpoint")],
            outputs=["work/copy"],
        )
        assert not result["isError"]
        assert wait_ready(d, ["one"])[0]["status"] == "completed"
        args = dict(name="one", export_artifacts=True)
        plain = tool(d, "result", name="one", save_to="answer.txt")["structuredContent"]
        output = tool(d, "result", **args, dest="work/round", strip_prefix="work")
        assert not output["isError"]
        receipt = output["structuredContent"]
        assert receipt["result_root"] == plain["result_root"]
        assert "saved_artifacts" not in receipt
        assert receipt["written"][0]["path"] == "work/round/copy"
        assert all({"path", "bytes", "sha256"} <= page["written"][0].keys() for page in (plain, receipt))
        assert receipt["artifacts"][0]["path"] == "work/copy"
        assert (tmp_path / "work/round/copy").read_text() == "checkpoint"
        assert not (tmp_path / "work/round/work").exists()
        assert tool(d, "result", name="one", strip_prefix="work")["isError"]
        assert tool(d, "result", **args, strip_prefix="wrong", dest="bad")["isError"]
        assert tool(d, "result", **args, strip_prefix="../work", dest="bad")["isError"]
        assert not (tmp_path / "bad").exists()
        assert not tool(d, "result", **args, dest="original")["isError"]
        assert (tmp_path / "original/work/copy").read_text() == "checkpoint"
    finally:
        d.close()


def test_prefix_preserves_assignment_and_detects_collisions(tmp_path):
    from dot_bridge.result_files import ResultFileError, ResultWriter, TurnArtifacts

    cache = TurnArtifacts("a", tmp_path)
    writer = ResultWriter(tmp_path)
    try:
        row = dict(id="team", turn=1)
        items = cache.collect(row, "alpha", [], [("work/nested/file", b"x"), ("nested/file", b"y")])
        page = dict(generation_id="team", turn=1, assignments=[{}], artifacts=items)
        with pytest.raises(ResultFileError):
            cache.export(page, writer, "out", False, strip_prefix="work")
        assert not (tmp_path / "out").exists()
        page["artifacts"] = items[:1]
        saved = cache.export(page, writer, "out", False, strip_prefix="work")
        assert saved[0]["path"] == "out/alpha/nested/file"
    finally:
        cache.drop()


if __name__ == "__main__":
    _tls_probe()
