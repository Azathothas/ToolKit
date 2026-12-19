import hashlib
import subprocess
from pathlib import Path

import pytest

from dot_bridge.guest_kit import release_cache, verify

VM = Path(release_cache.__file__).with_name("vm")


def test_packaged_releases():
    manifest = (VM / "kit.pin").read_text()
    assert f"podnet={verify.read_pins()['PIN_PODNET']} {release_cache.PODNET_URL}" in manifest.splitlines()
    assert f"podnet-alt={release_cache.PODNET_ALTERNATE}" in manifest.splitlines()
    assets = release_cache.releases(manifest)
    assert len(assets) == 10
    assert all(url.startswith("https://github.com/PodUtils/podos/releases/download/") for url in assets)


def test_router_bake(tmp_path, monkeypatch):
    data = b"pinned test router"
    digest = hashlib.sha256(data).hexdigest()
    manifest = f"podnet={digest} {release_cache.PODNET_URL}"
    calls = []

    def fetch(url, target):
        calls.append(url)
        target.write_bytes(data)

    monkeypatch.setattr(release_cache, "download", fetch)
    release_cache.bake_router(tmp_path, "url=legacy")
    assert not list(tmp_path.iterdir())
    release_cache.bake_router(tmp_path, manifest)
    release_cache.bake_router(tmp_path, manifest)
    assert calls == [release_cache.PODNET_URL]
    (tmp_path / "podnet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="verification failed"):
        release_cache.bake_router(tmp_path, manifest)


def test_alternate_router(tmp_path, monkeypatch):
    alternate = "https://github.com/PodUtils/podos/releases/download/example/podnet"
    digest = hashlib.sha256(b"alternate").hexdigest()
    manifest = f"podnet={digest} {release_cache.PODNET_URL}\npodnet-alt={alternate}"
    calls = []

    def fetch(url, target):
        calls.append(url)
        if url == release_cache.PODNET_URL:
            raise subprocess.CalledProcessError(1, "curl")
        target.write_bytes(b"alternate")

    monkeypatch.setattr(release_cache, "download", fetch)
    with pytest.raises(ValueError, match="alternate"):
        release_cache.bake_router(tmp_path, manifest.replace("PodUtils", "another"))
    release_cache.bake_router(tmp_path, manifest)
    assert calls == [release_cache.PODNET_URL, alternate]
