"""Run with KEEPER_UML and KEEPER_PODNET set to the two downloaded kit pins."""

import base64
import contextlib
import datetime
from email.utils import formatdate
import hashlib
import json
import os
import secrets
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

import sys

if sys.platform != "linux":
    pytest.skip("requires the Linux container launcher", allow_module_level=True)

from dot_bridge.guest_kit import keeper
from dot_bridge.keeper_seal import seal

ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / "src/dot_bridge/guest_kit/vm/kit.pin"


def certificate(root):
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "keeper.invalid")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("keeper.invalid")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, None)
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (root / "cert").write_bytes(pem)
    (root / "fixture-key").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(root / "cert", root / "fixture-key")
    return tls, pem


def wait_for(check, timeout=25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.05)
    pytest.fail("Timed out waiting for " + check.__name__)


def test_live_memory_and_first_renewal():
    linux, podnet = os.getenv("KEEPER_UML"), os.getenv("KEEPER_PODNET")
    if not linux or not podnet:
        pytest.skip("requires pinned Linux UML and podnet binaries")
    for path, prefix in ((linux, "file=linux "), (podnet, "podnet=")):
        expected = next(
            line[len(prefix) :].split()[0] for line in PIN.read_text().splitlines() if line.startswith(prefix)
        )
        with open(path, "rb") as f:
            assert hashlib.file_digest(f, "sha256").hexdigest() == expected
    with tempfile.TemporaryDirectory(prefix="keeper-", dir="/tmp") as folder, contextlib.ExitStack() as stack:
        root = Path(folder)
        tls, pem = certificate(root)
        source = ROOT / "cloud_worker/keeper"
        for p in [*source.glob("*.go"), source / "go.mod"]:
            shutil.copyfile(p, root / p.name)
        # Test-only trust anchor and host inside an isolated build. Production pins stay intact.
        (root / "roots.pem").write_bytes(pem)
        (root / "domains.txt").write_text("keeper.invalid\n")
        subprocess.run(
            ["go", "build", "-trimpath", "-o", root / "keeper", "."],
            cwd=root,
            check=True,
            env={**os.environ, "CGO_ENABLED": "0"},
        )
        subprocess.run([root / "keeper", "image", root / "image"], check=True)
        marker = secrets.token_hex(32).encode()
        pc = Ed25519PrivateKey.generate()
        renewed = threading.Event()
        end = int(time.time()) + 3600

        class Service(socketserver.BaseRequestHandler):
            def handle(self):
                nonlocal end
                f = self.request.makefile("rb")
                assert f.readline().startswith(b"CONNECT keeper.invalid:443 ")
                while f.readline().strip():
                    pass
                self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                with tls.wrap_socket(self.request, server_side=True) as conn:
                    f = conn.makefile("rb")
                    assert f.readline().startswith(b"POST /grpc ")
                    headers = {}
                    while line := f.readline().strip():
                        k, v = line.split(b":", 1)
                        headers[k.lower()] = v.strip()
                    assert headers[b"authorization"] == b"Bearer " + marker
                    req = json.loads(f.read(int(headers[b"content-length"])))
                    assert req["request"] == {"environment_id": "test-id"}
                    if req["method"] == "/test.Lease/Resume":
                        end = int(time.time()) + 6 * 3600
                        renewed.set()
                        body = b"{}"
                    else:
                        body = json.dumps(
                            {"response": {"spec": {"end": {"seconds": str(end)}, "phase": "PHASE_RUNNING"}}}
                        ).encode()
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nDate: "
                        + formatdate(usegmt=True).encode()
                        + b"\r\nConnection: close\r\nContent-Length: "
                        + str(len(body)).encode()
                        + b"\r\n\r\n"
                        + body
                    )

        srv = stack.enter_context(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Service))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        stack.callback(srv.shutdown)
        endpoint = ("127.0.0.1", 7070)
        cfg = (
            keeper.router_config(root, "https://keeper.invalid/grpc")
            .replace("warp: warp", f"out: http://127.0.0.1:{srv.server_address[1]}")
            .replace("via: warp", "via: out")
        )
        (root / "route").write_text(cfg)
        routerlog = stack.enter_context((root / "router.log").open("wb"))
        router = stack.enter_context(
            keeper.child(
                [podnet, "route", "--config", root / "route", "--ready-file", root / "ready"],
                stdout=routerlog,
                stderr=routerlog,
            )
        )
        wait_for(lambda: (root / "ready").exists() or router.poll() is not None)
        assert router.poll() is None, (root / "router.log").read_text()
        log = stack.enter_context((root / "console").open("wb"))
        started = time.monotonic()
        pub = base64.b64encode(pc.public_key().public_bytes_raw()).decode()
        kernel = stack.enter_context(
            keeper.child(
                [
                    linux,
                    "mem=128M",
                    "seccomp=on",
                    f"initrd={root}/image",
                    "rdinit=/init",
                    f"uml_dir={root}",
                    "umid=keeper",
                    "con0=null,fd:1",
                    "con=null",
                    "quiet",
                    "panic=1",
                    f"keeper.pc={pub}",
                    "keeper.authority=keeper.invalid:443",
                    f"vec0:transport=bess,dst={root}/net.sock,mac=5a:94:ef:e4:0c:ef,mtu=1500",
                ],
                cwd=root,
                env={"PATH": "/usr/bin:/bin", "HOME": folder, "TMPDIR": "/proc/keeper-no-disk"},
                stdout=log,
                stderr=log,
            )
        )

        def hello():
            return next(
                (
                    json.loads(s)
                    for s in (root / "console").read_text().splitlines()
                    if s.startswith('{"ok":true') and s.endswith("}")
                ),
                None,
            )

        start = wait_for(hello)
        assert start["status"]["empty"]
        keeper.memory_backing(kernel.pid)

        def ask(msg):
            with socket.create_connection(endpoint, timeout=10) as sock:
                sock.sendall(json.dumps(msg).encode() + b"\n")
                return json.loads(sock.makefile("rb").readline())

        assert ask({"cmd": "status"})["start"] == start["start"]
        table = dict(
            base_url="https://keeper.invalid/grpc",
            prefix="/test.",
            read="Lease/Read",
            resume="Lease/Resume",
            headers={},
            account_header="X-Account",
            fedramp_header="X-Fed",
            end_path=["spec", "end"],
            state_path=["spec", "phase"],
            running_phase="PHASE_RUNNING",
        )
        listing = {
            "op": "list",
            "at": 1,
            "tables": [table],
            "leases": [dict(id="test-id", name="one", account="a", until=end)],
            "keys": {"a": {"account_id": "test", "token": base64.b64encode(marker).decode(), "expires": end}},
        }

        def identity():
            return {"boot": keeper.BOOT.read_text().strip(), "pid": kernel.pid, "birth": keeper.birth(kernel.pid)}

        start.update(identity())

        def inspect():
            return {**identity(), "event": "keeper_empty", "live": kernel.poll() is None, "start": start["start"]}

        message, confirm = seal(pc, start, listing, inspection=inspect())
        assert confirm(ask(message))["listed"] == ["test-id"]
        assert renewed.wait(12), ask({"cmd": "status"})
        elapsed = time.monotonic() - started
        proc = Path("/proc") / str(kernel.pid)
        rss = next(s for s in (proc / "status").read_text().splitlines() if s.startswith("VmRSS:"))
        print(f"UML first renewal {elapsed:.3f} s, {rss}")
        assert marker not in (proc / "environ").read_bytes() + (proc / "cmdline").read_bytes()
        # Regular disk files open in UML must contain no sentinel. Its anonymous
        # RAM backing is positively identified above and intentionally holds the token.
        for fd in (proc / "fd").iterdir():
            if not fd.is_file():
                continue
            target = os.readlink(fd)
            if target.startswith(("/dev/shm/", "/memfd:")):
                continue
            assert marker not in fd.read_bytes()
        for path in root.rglob("*"):
            if path.is_file():
                assert marker not in path.read_bytes()
        message, confirm = seal(pc, start, {"op": "wipe", "at": 2}, inspection=inspect())
        assert confirm(ask(message))["wiped"]
