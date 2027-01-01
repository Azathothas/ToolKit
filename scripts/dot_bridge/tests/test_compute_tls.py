# SPDX-License-Identifier: 0BSD
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress

import pytest

from dot_bridge import compute_tls as tls


def certificate(folder, name, host=None):
    def run(*args):
        subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True)

    run(
        "req",
        "-x509",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-keyout",
        name + ".key",
        "-out",
        name + ".crt",
        "-subj",
        "/CN=" + name,
        "-addext",
        "basicConstraints=critical,CA:TRUE",
    )
    run("req", "-nodes", "-newkey", "rsa:2048", "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=localhost")
    (folder / "extensions").write_text(f"subjectAltName={'DNS:' + host if host else 'IP:127.0.0.1'}\n")
    run(
        "x509",
        "-req",
        "-in",
        "leaf.csr",
        "-CA",
        name + ".crt",
        "-CAkey",
        name + ".key",
        "-CAcreateserial",
        "-extfile",
        "extensions",
        "-out",
        "leaf.crt",
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(folder / "leaf.crt", folder / "leaf.key")
    return ctx


@contextmanager
def server(ctx):
    stop = threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)
        received = []

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                    with conn:
                        if ctx is None:
                            stop.wait(8)
                        else:
                            conn.settimeout(6)
                            with ctx.wrap_socket(conn, server_side=True) as stream:
                                received.append(stream.recv(1))
                except OSError:
                    pass

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield listener.getsockname()
        finally:
            stop.set()
            thread.join()
            assert not any(received)


@contextmanager
def connect_proxy(target, asked):
    """An HTTP proxy that takes one CONNECT after the other to `target`, whatever name it was asked for."""
    stop = threading.Event()

    def pump(source, sink):
        with suppress(OSError):
            while data := source.recv(4096):
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except OSError:
                    continue
                with conn, suppress(OSError):
                    conn.settimeout(6)
                    head = b""
                    while b"\r\n\r\n" not in head and (data := conn.recv(4096)):
                        head += data
                    asked.append(head.decode("latin-1"))
                    with socket.create_connection(target, timeout=6) as upstream:
                        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                        back = threading.Thread(target=pump, args=(upstream, conn))
                        back.start()
                        pump(conn, upstream)
                        back.join()

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            stop.set()
            thread.join()


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
def test_tls_local_handshakes(tmp_path):
    proxy = certificate(tmp_path, "proxy")
    public = certificate(tmp_path, "public")

    def probe(addr, ca="proxy.crt"):
        source = tls.program([addr], str(tmp_path / ca), str(tmp_path / "public.crt"))
        out = subprocess.run(
            [sys.executable, "-IB", "-c", source + "\nimport json; print(json.dumps(tls_result))"],
            capture_output=True,
            text=True,
            timeout=7,
            env={k: v for k, v in os.environ.items() if not k.lower().endswith("proxy")},
        )
        assert not out.stderr
        return json.loads(out.stdout)

    with server(proxy) as addr:
        result = probe(addr)
        assert result["state"] == "readable" and "proxy" in result["issuer"]
        assert probe(addr, "missing")["state"] == "unknown"
    with server(public) as addr:
        result = probe(addr)
        assert result["state"] == "whole" and "public" in result["issuer"]
        assert probe(addr, "missing")["state"] == "whole"
    with server(None) as addr:
        source = tls.program([addr], str(tmp_path / "proxy.crt"), str(tmp_path / "public.crt"))
        # The bound is the check's own. The start of an interpreter on a loaded machine is not part of it.
        clock = f"import json,time\nstart=time.monotonic()\n{source}\nprint(json.dumps([tls_result,time.monotonic()-start]))"
        out = subprocess.run([sys.executable, "-IB", "-c", clock], capture_output=True, text=True, timeout=30)
        result, took = json.loads(out.stdout)
        assert took < 5
        assert result["state"] == "unknown" and result["reason"]


def test_tls_disagreement():
    m = {
        "guest_options": {"via": "warp"},
        "guest_route": {"way": "warp", "since": 10},
        "tls": {"state": "readable", "at": 12},
    }
    (finding,) = tls.findings(m, "lease")
    assert finding["reason"] == "tls_mismatch" and "router says warp" in finding["text"]
    assert not tls.findings({"tls": {"state": "readable", "at": 12}}, "lease")


def test_timer_check_costs_one_dispatch_and_only_when_due(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from dot_bridge import compute_machine, compute_maintenance
    from dot_bridge.cloud_env import check_command
    from test_machine_report import SEEN

    sent = []

    def execute(env, argv, **kw):
        check_command(argv)
        sent.append(argv[3])
        return {"stdout": json.dumps(dict(SEEN, tls={"state": "whole", "issuer": "test"})), "exit_code": 0}

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    member = {"last_network_probe": time.time()}
    row = {"compute": member, "environment_id": "test"}
    facts = compute_machine.look(manager, row)
    assert len(sent) == 1 and "api.github.com" in sent[0]
    compile(sent[0], "visit", "exec")
    member["tls"] = facts["tls"]
    assert tls.report(member)["state"] == "whole"
    assert not tls.due(member, facts["tls"]["at"] + 21599)
    assert tls.due(member, facts["tls"]["at"] + 21600)
    compute_machine.look(manager, row)
    assert len(sent) == 2 and "tls_bounded" not in sent[-1]
    member["guest_options"] = {"via": "warp"}
    tls.record(member, "warp")
    assert tls.report(member)["state"] == "unknown"
    assert tls.due(member, time.time())
    monkeypatch.setattr(
        "dot_bridge.compute_guest.direct", lambda manager, row, argv, **kw: execute(None, argv[4:], **kw)
    )
    member["probe_urls"] = ["https://example.org:8443/private"]
    compute_machine.look(manager, row)
    assert "8443" in sent[-1] and "/private" not in sent[-1]
    assert "api.github.com" not in sent[-1]


def test_via_cli_saves_policy(tmp_path):
    from dot_bridge import compute_admission, cli
    from test_lease_names import recorder

    manager = recorder(tmp_path)
    args = cli._build_parser().parse_args(
        ["compute", "up", "dev", "--via", "warp", "--no-fallback", "--ephemeral-tailnet"]
    )
    compute_admission.launch(manager, args)
    cfg = manager.requests[0]["guest_options"]
    assert cfg["via"] == "warp" and not cfg["fallback"]


def test_no_ssl_does_not_fail_visit():
    source = "import sys; sys.modules['ssl']=None\n" + tls.source({})
    done = subprocess.run(
        [sys.executable, "-IB", "-c", source + "\nimport json; print(json.dumps(tls_result))"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not done.stderr
    assert json.loads(done.stdout) == {"state": "unknown", "reason": "ModuleNotFoundError"}


def test_via_replacement_preserves_requested_route():
    from dot_bridge.compute_replace_candidates import guest_options

    cfg = {"net": "podnet", "via": "warp", "fallback": True}
    replacement = guest_options({"guest_net": "passt", "guest_options": cfg})
    assert replacement["via"] == "warp" and replacement["fallback"]


def test_tls_timer_runs_inside_observation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_machine, compute_maintenance

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux observation")

    def execute(env, argv, **kw):
        cmd = argv.copy()
        cmd[3] = "import sys; sys.modules['ssl']=None\n" + cmd[3]
        done = subprocess.run(cmd, capture_output=True, text=True, env={"HOME": str(tmp_path)}, check=True)
        assert not done.stderr
        return {"exit_code": 0, "stdout": done.stdout}

    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    facts = compute_machine.look(
        SimpleNamespace(service=SimpleNamespace(execute=execute)),
        {"compute": {"last_network_probe": time.time()}, "environment_id": "test"},
    )
    assert facts["tls"]["state"] == "unknown" and facts["cpus"] >= 1


def test_a_plain_machine_is_checked_against_the_certificate_of_its_own_proxy():
    # A plain machine has the proxy's certificate under the platform's name. A guest has it under ours.
    plain = tls.source({})
    assert "'/usr/local/share/ca-certificates/environment-proxy-ca.crt'" in plain
    guest = tls.source({"guest_options": {"net": "podnet"}})
    assert "'/usr/local/share/ca-certificates/compute-proxy.crt'" in guest


@pytest.mark.parametrize("option", [["--via", "warp"], ["--no-fallback"], ["--via", "warp", "--no-fallback"]])
def test_a_resume_refuses_a_route_that_it_would_not_take(tmp_path, option):
    from dot_bridge import compute_admission, cli
    from test_lease_names import recorder

    manager = recorder(tmp_path)
    args = cli._build_parser().parse_args(["compute", "up", "--resume", "env-" + "a" * 32, *option])
    out, code = compute_admission.launch(manager, args)
    assert code and out["state"] == "refused" and not manager.requests
    assert "--resume" in out["detail"] and "compute guest" in out["detail"] and "new lease" in out["detail"]


def test_an_offline_guest_that_is_gone_is_no_longer_said_to_run():
    member = {"guest_options": {"net": "podnet", "via": "warp", "fallback": False}}
    tls.record(member, "offline", running=True)
    since = member["guest_route"]["since"]
    assert "keeps running" in tls.warning(member, "dev")
    tls.record(member, "offline", running=False)
    assert "running" not in member["guest_route"] and member["guest_route"]["since"] == since
    text = tls.warning(member, "dev")
    assert "keeps running" not in text and "compute guest restart dev" in text


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
def test_a_plain_machine_with_several_added_authorities_asks_through_its_proxy(tmp_path):
    # Seen on a plain machine: three added authorities, one of them signs, and only the proxy reaches the address.
    added = tmp_path / "ca-certificates"
    public = tmp_path / "public"
    for folder in (added, public):
        folder.mkdir()
    signer = certificate(tmp_path, "environment-proxy-ca", "upstream.invalid")
    shutil.copy(tmp_path / "environment-proxy-ca.crt", added)
    for name in ("chaussette", "mitmproxy-ca-cert"):
        certificate(tmp_path, name)
        shutil.copy(tmp_path / f"{name}.crt", added)
    asked = []
    with server(signer) as target, connect_proxy(target, asked) as proxy:
        source = tls.program([("upstream.invalid", 443)], str(added / tls.PLAIN_PROXY_CA.name), str(public))
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("proxy")}
        done = subprocess.run(
            [sys.executable, "-IB", "-c", source + "\nimport json; print(json.dumps(tls_result))"],
            capture_output=True,
            text=True,
            timeout=20,
            env={**env, "HTTPS_PROXY": f"http://127.0.0.1:{proxy}"},
        )
    result = json.loads(done.stdout)
    assert result["state"] == "readable" and "environment-proxy-ca" in result["issuer"], result
    assert asked and asked[0].startswith("CONNECT upstream.invalid:443 ")


def test_a_public_certificate_on_the_default_way_is_no_fault():
    """The proxy does not open each connection, and an own probe address can be one of those."""
    member = {
        "guest_options": {"net": "podnet", "via": "out"},
        "guest_route": {"way": "out", "since": 10},
        "tls": {"state": "whole", "at": 12},
    }
    assert not tls.findings(member, "dev")


@pytest.mark.parametrize("wish, way, good", [("out", "passt", True), ("warp", "passt", False), ("warp", "out", False)])
def test_check_fails_only_for_a_way_that_someone_asked_for(monkeypatch, wish, way, good):
    from types import SimpleNamespace
    from dot_bridge import compute_fleet_look as fleet

    handle = "env-" + "a" * 32
    member = {"guest_options": {"net": "podnet", "via": wish}, "guest_route": {"way": way, "since": 10}}
    monkeypatch.setattr(fleet, "named", lambda *a: ["dev"])
    row = {"name": "dev", "handle": handle, "ok": True, "faults": []}
    monkeypatch.setattr(fleet, "check_many", lambda *a: [row])
    manager = SimpleNamespace(records=lambda errors: {handle: {"state": "running", "compute": member}})
    report, code = fleet.check_command(manager, SimpleNamespace(leases=["dev"], tools=None, as_json=True))
    assert report["machines"][0]["ok"] is good and code == int(not good)
    assert report["machines"][0]["tls"]["fallback"] and tls.findings(member, "dev")  # It is said in both cases.


def test_a_guest_out_of_reach_does_not_show_an_old_way_as_fine():
    """Seen live on 1 January: a router that hung for four minutes was only called a busy guest."""
    now = time.time()
    member = {
        "guest_options": {"net": "podnet", "via": "warp"},
        "guest_route": {"way": "warp", "since": now - 900},
        "tls": {"state": "whole", "at": now - 300},
        "proof": {"wall": now - 250},
        "timer": {"last_tick": now - 5, "failed": {"at": now - 4, "contact_lost": True, "detail": "busy"}},
    }
    (found,) = tls.findings(member, "dev")
    assert found["reason"] == "guest_route_unseen" and "last seen 4 min ago" in found["text"]
    assert not tls.faults(member, "dev")  # `compute check` asks the machine itself.
    member["timer"]["last_tick"] = now  # The next full check was good.
    assert not tls.findings(member, "dev")
    member["timer"]["last_tick"] = now - 5
    member["guest_options"]["via"] = member["guest_route"]["way"] = "out"
    assert not tls.findings(member, "dev")
