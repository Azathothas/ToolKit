# SPDX-License-Identifier: 0BSD
import hashlib
import zipfile
from pathlib import Path

import pytest

from dot_bridge import release_archive


def test_both_installers_embed_the_verified_archive_builder():
    root = Path(__file__).resolve().parents[1]
    source = Path(release_archive.__file__).read_text(encoding="utf-8").strip()
    for script in ("install.ps1", "install.sh"):
        assert source in (root / script).read_text(encoding="utf-8")


def test_verified_mirror_wheel_is_built_once_and_checks_requested_version(tmp_path, monkeypatch):
    archive = tmp_path / "mirror copy.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("toolkit/scripts/dot_bridge/pyproject.toml", b"approved project")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    cache = tmp_path / "local wheels"
    calls = []

    def build(argv, **kwargs):
        calls.append(argv)
        assert (argv[-1] / "pyproject.toml").read_bytes() == b"approved project"
        output = argv[-2]
        output.mkdir()
        with zipfile.ZipFile(output / "dot_bridge-0.2.5-py3-none-any.whl", "w") as wheel:
            wheel.writestr("dot_bridge-0.2.5.dist-info/METADATA", "Name: dot-bridge\nVersion: 0.2.5\n")

    monkeypatch.setattr(release_archive.subprocess, "run", build)
    args = "uv", str(archive), digest, cache
    with pytest.raises(ValueError, match="requested release"):
        release_archive.prepared_wheel(*args, "dot-bridge-v0.2.9")
    assert not (cache / digest).exists()
    wheel = release_archive.prepared_wheel(*args, "dot-bridge-v0.2.5")
    assert release_archive.prepared_wheel(*args, "dot-bridge-v0.2.5") == wheel
    assert len(calls) == 2 and wheel.is_file()
    archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        release_archive.prepared_wheel(*args)


def test_archive_with_wrong_git_tree_never_reaches_the_build(tmp_path, monkeypatch):
    archive = tmp_path / "release.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("repo/scripts/dot_bridge/pyproject.toml", b"different project")
    monkeypatch.setattr(release_archive.subprocess, "run", lambda *_a, **_kw: pytest.fail("built different source"))
    with pytest.raises(ValueError, match="Git tree mismatch"):
        release_archive.prepared_wheel("uv", str(archive), "tree-" + "1" * 40, tmp_path / "wheels")


@pytest.mark.parametrize("payload", [b"<html>unavailable</html>", b"PK"])
def test_damage_is_reported_before_build(tmp_path, payload, monkeypatch):
    archive = tmp_path / "release.zip"
    archive.write_bytes(payload)
    monkeypatch.setattr(release_archive.subprocess, "run", lambda *_a, **_kw: pytest.fail("build started"))
    with pytest.raises(ValueError, match="incomplete release ZIP"):
        release_archive.prepared_wheel("uv", str(archive), "tree-" + "a" * 40, tmp_path / "wheels")


def test_release_archive_download_errors_identify_the_next_step(tmp_path, monkeypatch):
    from urllib.error import HTTPError

    source = release_archive.REPOSITORY + "/archive/" + "1" * 40 + ".zip"

    def limited(url, timeout):
        raise HTTPError(url, 429, "limited", {"Retry-After": "15"}, None)

    monkeypatch.setattr(release_archive.release_opener, "open", limited)
    with pytest.raises(ValueError, match="rate limit.*Retry in 15 seconds"):
        release_archive.prepared_wheel("uv", source, "tree-" + "a" * 40, tmp_path / "wheels")


def test_same_tree_from_another_commit_stops_before_build(tmp_path, monkeypatch):
    from io import BytesIO

    source = release_archive.REPOSITORY + "/archive/" + "a" * 40 + ".zip"
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.comment = b"b" * 40
        archive.writestr("repo/scripts/dot_bridge/pyproject.toml", b"approved project")
    monkeypatch.setattr(release_archive, "open_release", lambda *a, **kw: BytesIO(buf.getvalue()))
    monkeypatch.setattr(release_archive.subprocess, "run", lambda *a, **kw: pytest.fail("built another commit"))
    with pytest.raises(ValueError, match="ZIP commit mismatch"):
        release_archive.prepared_wheel(
            "uv",
            source,
            "tree-c8f57ae84f04fe445ac9513140095313bcc53e0e",
            tmp_path / "cache",  # PinnedCommit
        )


@pytest.mark.parametrize(
    "target",
    [
        "https://example.invalid/file",
        "http://codeload.github.com/file",
        "https://github.com:8080/file",
        "https://{}@github.com/file".format("guest"),  # A user name in the address, no mail address
    ],
)
def test_redirect_is_refused_before_contacting_another_origin(target):
    request = release_archive.urllib.request.Request(release_archive.REPOSITORY + "/archive/ref.zip")
    with pytest.raises(ValueError, match="redirect"):
        release_archive.ReleaseRedirect().redirect_request(request, None, 302, "", {}, target)


@pytest.mark.parametrize("selector", ["AbCdEf1", "AB" * 20])
def test_digest_pinned_archive_checks_the_requested_object(tmp_path, monkeypatch, selector):
    from io import BytesIO

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.comment = b"e" * 40
        z.writestr("repo/scripts/dot_bridge/pyproject.toml", b"approved project")
    monkeypatch.setattr(release_archive, "open_release", lambda *a, **kw: BytesIO(buf.getvalue()))
    monkeypatch.setattr(release_archive.subprocess, "run", lambda *a, **kw: pytest.fail("built another revision"))
    source = release_archive.REPOSITORY + "/archive/" + selector + ".zip"
    with pytest.raises(ValueError, match="ZIP commit mismatch"):
        release_archive.prepared_wheel("uv", source, hashlib.sha256(buf.getvalue()).hexdigest(), tmp_path / "cache")
