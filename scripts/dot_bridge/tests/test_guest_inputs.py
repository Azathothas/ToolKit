import hashlib
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from dot_bridge.guest_kit import guest_up, trust, verify


def test_each_tool_requires_matching_local_digest(tmp_path):
    pins = verify.read_pins()
    assert len({pins["PIN_E2FSCK"], pins["PIN_RESIZE2FS"], pins["PIN_DEBUGFS"]}) == 3
    data = tmp_path / "debugfs"
    data.write_bytes(b"pinned")
    data.chmod(0o600)
    digest = hashlib.sha256(b"pinned").hexdigest()
    # On Windows permission bits come from the file attribute rather than the POSIX mode.
    if hasattr(__import__("os"), "getuid"):
        verify.verify(data, digest)
    data.write_bytes(b"changed")
    with pytest.raises(ValueError):
        verify.verify(data, digest)


def test_ca_rejects_empty_or_foreign_certificate(tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl unavailable")
    # A minimal config of our own: some distributed openssl.cnf files carry options their openssl rejects.
    conf = tmp_path / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name = dn\n[dn]\n", encoding="ascii")
    conf_env = {**os.environ, "OPENSSL_CONF": str(conf)}
    cert = tmp_path / "test.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Fixture",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            str(tmp_path / "fixture-key"),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
        env=conf_env,
    )
    der = subprocess.check_output([openssl, "x509", "-in", str(cert), "-outform", "DER"], env=conf_env)
    digest = hashlib.sha256(der).hexdigest()
    assert trust.anchor(cert.read_bytes(), digest).startswith(b"-----BEGIN CERTIFICATE")
    for data, pin in [(b"", digest), (cert.read_bytes()[:80], digest), (cert.read_bytes(), "0" * 64)]:
        with pytest.raises(ValueError):
            trust.anchor(data, pin)


def test_all_guest_trust_settings_are_idempotent():
    first = trust.environment("LANG=C\nSSL_CERT_FILE=/old\n", trust.VARIABLES)
    assert first.startswith("LANG=C\n")
    assert first == trust.environment(first, trust.VARIABLES)
    assert {line.partition("=")[0] for line in first.splitlines()} >= {
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "PIP_CERT",
        "UV_NATIVE_TLS",
    }


def test_failed_stop_prevents_restart(tmp_path, monkeypatch):
    requests = []

    def fail(root, cmd):
        requests.append(cmd)
        raise RuntimeError("guest refused shutdown")

    monkeypatch.setattr(guest_up, "call", fail)
    with pytest.raises(RuntimeError, match="refused shutdown"):
        guest_up.lifecycle(tmp_path, SimpleNamespace(action="restart"))
    assert requests == ["stop"]


@pytest.fixture(autouse=True)
def no_processes_to_read_on_windows(monkeypatch):
    """The guest's own program looks through /proc. The lifecycle tests run on Windows, too."""
    if os.name == "nt":
        monkeypatch.setattr(guest_up, "retire_legacy_forward", lambda: False)
        monkeypatch.setattr(guest_up, "reap_namespaces", lambda *_, **__: None)


@pytest.mark.parametrize("first_boot", [False, True])
def test_router_failure_restarts_under_passt(tmp_path, monkeypatch, first_boot):
    import sys

    fingerprint = "c" * 64
    if first_boot:
        (tmp_path / "in").mkdir()
        (tmp_path / "in/proxy-ca.pem").write_bytes(b"fixture")
        monkeypatch.setitem(sys.modules, "trust", trust)
        monkeypatch.setattr(trust, "anchor", lambda *_: None)
        # This protocol fixture runs on Windows too. The guest publisher requires POSIX directory descriptors.
        monkeypatch.setattr(
            guest_up.podnet, "atomic_data", lambda parent, name, data: (parent / name).write_bytes(data)
        )
    else:
        # Settings saved before the route choice existed keep podnet via the host proxy.
        (tmp_path / "settings.json").write_text(
            '{"net":"podnet","size":null,"ram_percent":80,"ca_sha256":"' + fingerprint + '"}'
        )
    (tmp_path / "allocation.json").write_text("{}")
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            raise ConnectionRefusedError
        if action == "podnet":
            raise guest_up.PodnetUnavailable("egress")
        return {"network": action}

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda root: calls.append("spawn"))
    monkeypatch.setattr(guest_up.verify, "verify_kit", lambda *a, **kw: None)
    args = SimpleNamespace(action="up", size=None, net=None, ram_percent=None, ca_sha256=fingerprint, via=None)
    # The passt reply names the skipped route and its cause.
    assert guest_up.lifecycle(tmp_path, args) == {
        "network": "passt",
        "fallback": [{"route": "out", "detail": "egress"}],
    }
    assert calls == ["check", "spawn", "podnet", "kill", "spawn", "passt"]
    import json

    assert json.loads((tmp_path / "settings.json").read_bytes())["net"] == "podnet"


@pytest.mark.parametrize(
    "engine,disk", [("qemu", "vda"), ("smp", "ubda"), ("one", "ubda"), ("inproc", "ubda"), ("other", None)]
)
def test_engine_disk_identity(engine, disk):
    assert trust.disk_for(engine) == disk


def test_router_gone_before_identity_retains_disk(tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text('{"net":"podnet","size":null,"ram_percent":80,"ca_sha256":"test"}')
    (tmp_path / "allocation.json").write_text("{}")
    disk = tmp_path / "fixture-disk"
    disk.write_bytes(b"saved")
    monkeypatch.setattr(guest_up, "VM", tmp_path)
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            return guest_up.check_guest("podnet", {})
        return {"network": action}

    monkeypatch.setattr(guest_up, "identity", lambda: pytest.fail("unreachable guest"))
    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda _: None)
    monkeypatch.setattr(guest_up.verify, "verify_kit", lambda *a, **kw: None)
    result = guest_up.lifecycle(
        tmp_path, SimpleNamespace(action="up", net=None, size=None, ca_sha256=None, ram_percent=None)
    )
    assert result["network"] == "passt" and calls == ["check", "kill", "passt"] and disk.read_bytes() == b"saved"
