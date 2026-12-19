import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

from dot_bridge import compute_guest_bake as bake
from dot_bridge.guest_kit import release_cache

KIT = Path(release_cache.__file__).parent
PROJECT = KIT.parents[2]


def test_release_tls_clients_check_artifact_hashes():
    sh = (KIT / "tls_drill.sh").read_text()
    assert "idna==3.10 --hash=sha256:946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3" in sh
    assert sh.count("--require-hashes") == 2
    assert re.search(r"docker pull docker.io/library/hello-world@sha256:[a-f0-9]{64}\b", sh)


def test_namespace_helper_comes_from_a_release_pin():
    assert "3cc9134a3286ad01a323dcd924ba123eb634cefaeec82d774257e06308aeaadb" in (
        bake.FINISH + (KIT / "release_cache.py").read_text()
    )
    assert 'which("bwrap")' not in bake.FINISH


def test_public_ca_is_independently_pinned():
    assets = bake.inputs()
    import ssl

    der = ssl.PEM_cert_to_DER_cert(assets["proxy-ca.pem"].decode())
    assert hashlib.sha256(der).hexdigest() == "96bcec06264976f37460779acf28c5a7cfe8a3c0aae11a8ffcee05c0bddf08c6"
    assert assets["proxy-ca.sha256"].decode().strip() == hashlib.sha256(der).hexdigest()


def test_router_outage_keeps_verified_release_cache(tmp_path, monkeypatch):
    body = b"verified guest image" * 100
    digest = hashlib.sha256(body).hexdigest()
    manifest = (KIT / "vm/kit.pin").read_text()
    router = "\n".join(line for line in manifest.splitlines() if line.startswith("podnet"))
    assert "podnet-alt=https://" in router
    base = "https://github.com/PodUtils/podos/releases/download/test"
    lines = [f"url={base}", f"file=root.ext4.zst {digest} disk", f"file=passt {digest} passt", router]
    (tmp_path / "kit.pin").write_text("\n".join(lines))
    seen = []

    def fetch(url, path):
        seen.append(url)
        if url.startswith(base):
            path.write_bytes(body)
        else:
            path.write_bytes(b"partial router")
            raise subprocess.CalledProcessError(22, "curl")

    from contextlib import nullcontext
    from io import BytesIO
    from types import SimpleNamespace

    monkeypatch.setattr(release_cache, "download", fetch)
    monkeypatch.setattr(release_cache.shutil, "which", lambda _: "zstd")
    decoder = SimpleNamespace(stdout=BytesIO(body), wait=lambda: 0)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: nullcontext(decoder))
    monkeypatch.setattr(release_cache.os, "sync", lambda: None, raising=False)
    release_cache.bake(tmp_path)
    assert json.loads((tmp_path / "releases/index.json").read_bytes()) == {
        base + "/disk": digest,
        base + "/passt": digest,
    }
    assert not (tmp_path / "podnet").exists()
    assert len([url for url in seen if not url.startswith(base)]) == 2


def test_tampered_bubblewrap_does_not_run(tmp_path, monkeypatch):
    host = tmp_path / "host-bwrap"
    host.write_bytes(b"unverified binary")
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(release_cache.shutil, "which", lambda _: str(host))
    monkeypatch.setattr(release_cache, "download", lambda url, path: path.write_bytes(b"unverified package"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unverified program executed"))
    with pytest.raises(ValueError, match="package verification failed"):
        release_cache.bake_namespace_helper(stage)
    assert not (stage / "bwrap").exists()


def test_static_namespace_helper_uses_release_digest(tmp_path, monkeypatch):
    body = b"fixture static binary"
    monkeypatch.setattr(release_cache, "BWRAP_STATIC", hashlib.sha256(body).hexdigest())
    monkeypatch.setattr(release_cache.shutil, "which", lambda _: None)

    def fetch(url, path):
        assert url == release_cache.BWRAP_STATIC_URL
        path.write_bytes(body)

    monkeypatch.setattr(release_cache, "download", fetch)

    def probe(argv, *, check):
        assert Path(argv[0]).read_bytes() == body and check

    monkeypatch.setattr(release_cache.subprocess, "run", probe)
    release_cache.bake_namespace_helper(tmp_path)


def test_namespace_pin_rotation_changes_bake_request(tmp_path, monkeypatch):
    program = tmp_path / "release_cache.py"
    monkeypatch.setattr(bake, "CACHE_PROGRAM", program)
    token = bake._active.set({"kit.pin": b"same inputs"})
    try:
        program.write_bytes(b"first release")
        first = bake.desired_digest()
        program.write_bytes(b"second release")
        assert bake.desired_digest() != first
    finally:
        bake._active.reset(token)


def test_installer_log_keeps_cause_and_scrubs_legacy_output(tmp_path):
    import sys

    from dot_bridge.guest_kit import guest_up

    log = tmp_path / "installer.log"
    cmd = [sys.executable, "-c", "print('join failed at 100.80.9.8 and fd7a:115c:a1e0::9')"]
    with log.open("wb") as stream:
        guest_up.run_installer(cmd, stream)
    assert log.read_text().strip() == "join failed at [redacted] and [redacted]"
