# SPDX-License-Identifier: 0BSD
"""Remote MCP TLS certificates must verify under Python 3.13's strict X.509 checks."""

import shutil
import ssl
import subprocess

import pytest

from dot_bridge.remote_mcp import _prepare_tls

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs local OpenSSL")


def _aki(path):
    out = subprocess.run(
        ["openssl", "x509", "-noout", "-ext", "authorityKeyIdentifier", "-in", str(path)],
        capture_output=True,
        check=False,
    )
    return b"Authority Key Identifier" in out.stdout


def test_server_certificate_carries_key_identifiers_and_verifies_strictly(tmp_path):
    root = tmp_path / "tls"
    _prepare_tls(root)
    assert _aki(root / "server.pem")
    client = ssl.create_default_context(cafile=root / "ca.pem")
    client.verify_flags |= getattr(ssl, "VERIFY_X509_STRICT", 0)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(root / "server.pem", root / "server.key")
    a, b, c, d = (ssl.MemoryBIO() for _ in range(4))
    peer = server.wrap_bio(a, b, server_side=True)
    session = client.wrap_bio(c, d, server_hostname="127.0.0.1")
    for _ in range(20):
        for obj in (session, peer):
            try:
                obj.do_handshake()
            except ssl.SSLWantReadError:
                pass
        a.write(d.read())
        c.write(b.read())
        if session.version() and peer.version():
            break
    assert session.version()


def test_a_current_certificate_is_kept_and_an_old_one_is_replaced(tmp_path):
    root = tmp_path / "tls"
    _prepare_tls(root)
    ca = (root / "ca.pem").read_bytes()
    _prepare_tls(root)
    assert (root / "ca.pem").read_bytes() == ca  # a second prepare keeps the pinned trust anchor
    old = tmp_path / "old"
    old.mkdir()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-days",
            "30",
            "-keyout",
            "server.key",
            "-out",
            "server.pem",
            "-config",
            str(_cnf(old)),
        ],
        cwd=old,
        check=True,
        capture_output=True,
    )
    shutil.copy(root / "ca.pem", old / "ca.pem")
    subprocess.run(
        ["openssl", "x509", "-in", "server.pem", "-out", "server.pem"], cwd=old, check=True, capture_output=True
    )
    if _aki(old / "server.pem"):
        pytest.skip("this OpenSSL adds an authority key identifier to self-signed certificates")
    _prepare_tls(old)
    assert _aki(old / "server.pem")


def _cnf(directory):
    path = directory / "req.cnf"
    path.write_text("[req]\ndistinguished_name=dn\n[dn]\n[v3_ca]\n", newline="\n")
    return path
