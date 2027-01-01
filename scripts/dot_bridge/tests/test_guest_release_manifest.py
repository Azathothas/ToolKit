import hashlib
import subprocess
from pathlib import Path

import pytest

from dot_bridge.guest_kit import release_cache, verify

VM = Path(release_cache.__file__).with_name("vm")
SOURCES = release_cache.router_sources((VM / "kit.pin").read_text())
(DIGEST, URL), (_, ALTERNATE), *PREVIOUS = SOURCES


def test_packaged_releases():
    manifest = (VM / "kit.pin").read_text()
    pins = verify.read_pins()
    assert f"podnet={pins['PIN_PODNET']} {URL} PinnedSha256" in manifest.splitlines()
    assert [digest for digest, _ in SOURCES] == [pins["PIN_PODNET"]] * 2 + [pins["PIN_PODNET_PREVIOUS"]] * 2
    # One source for both: pin.sh copies these lines from alt.pin.
    lines = [line for line in (VM / "alt.pin").read_text().splitlines() if not line.startswith("#")]
    assert lines and lines == manifest.splitlines()[-len(lines) :]
    assets = release_cache.releases(manifest)
    assert len(assets) == 10
    assert all(url.startswith("https://github.com/PodUtils/podos/releases/download/") for url in assets)


def test_router_bake(tmp_path, monkeypatch):
    data = b"pinned test router"
    digest = hashlib.sha256(data).hexdigest()
    manifest = f"podnet={digest} {URL}"
    calls = []

    def fetch(url, target):
        calls.append(url)
        target.write_bytes(data)

    monkeypatch.setattr(release_cache, "download", fetch)
    release_cache.bake_router(tmp_path, "url=legacy")
    assert not list(tmp_path.iterdir())
    release_cache.bake_router(tmp_path, manifest)
    release_cache.bake_router(tmp_path, manifest)
    assert calls == [URL]
    (tmp_path / "podnet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="verification failed"):
        release_cache.bake_router(tmp_path, manifest)


def test_alternate_router(tmp_path, monkeypatch):
    alternate = ALTERNATE
    digest = hashlib.sha256(b"alternate").hexdigest()
    manifest = f"podnet={digest} {URL}\npodnet-alt={alternate}"
    calls = []

    def fetch(url, target):
        calls.append(url)
        if url == URL:
            raise subprocess.CalledProcessError(1, "curl")
        target.write_bytes(b"alternate")

    monkeypatch.setattr(release_cache, "download", fetch)
    with pytest.raises(ValueError, match="invalid podnet release"):
        release_cache.bake_router(tmp_path, manifest.replace("PodUtils", "another"))
    release_cache.bake_router(tmp_path, manifest)
    assert calls == [URL, alternate]


def test_a_bake_never_takes_the_previous_router(tmp_path, monkeypatch):
    calls = []

    def fetch(url, target):
        calls.append(url)
        raise subprocess.CalledProcessError(22, "curl")

    monkeypatch.setattr(release_cache, "download", fetch)
    manifest = (VM / "kit.pin").read_text()
    with pytest.raises(release_cache.ReleaseUnavailable, match="Could not fetch"):
        release_cache.bake_router(tmp_path, manifest)
    assert calls == [URL, ALTERNATE] and not list(tmp_path.iterdir())
    assert release_cache.wanted(manifest)["podnet"] == (DIGEST, URL)
