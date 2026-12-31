# SPDX-License-Identifier: 0BSD
"""Set DOT_BRIDGE_REAL_ADDRESSES=1 to check the published inputs before a release."""

import hashlib
import json
import os
import re
import shutil
import time
import tomllib
import urllib.error
import urllib.request
from functools import cache
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest

from dot_bridge import (
    compute_download,
    compute_fleet_look,
    compute_network,
    machines,
    post_install,
    pricing,
    release_archive,
    updater,
)
from dot_bridge.compute_guest_bake import filesystem_tool_pins
from dot_bridge.guest_kit import release_cache
from dot_bridge.tailnet_worker import INSTALL_SCRIPT, TailnetConfig

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src/dot_bridge"
VM = SRC / "guest_kit/vm"
TAG = "dot-bridge-v0.2.2"  # Published even before the candidate is tagged.
LIVE = os.environ.get("DOT_BRIDGE_REAL_ADDRESSES") == "1"
pytestmark = pytest.mark.skipif(not LIVE, reason="requires DOT_BRIDGE_REAL_ADDRESSES=1")


@pytest.fixture(autouse=True)
def no_network():
    """Only this opt-in module contacts public download sites."""
    assert LIVE
    time.sleep(1)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, method="GET", *, redirects=True, **headers):
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        open_request = urllib.request.urlopen if redirects else urllib.request.build_opener(NoRedirect()).open
        response = open_request(request, timeout=60)
    except urllib.error.HTTPError as exc:
        exc.close()
        pytest.fail(f"{method} {url} returned HTTP {exc.code}", pytrace=False)
    print(method, url, response.status, urlsplit(response.url).hostname, response.headers.get_content_type())
    return response


def uv_assets():
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    pin = re.search(r"^pin=(\S+)", script, re.M)[1]
    template = re.search(r'"(https://[^"]+/uv-\$target.tar.gz)"', script)[1]
    targets = {"unknown": "unknown-linux-musl", "apple": "apple-darwin"}
    rows = re.findall(r"(x86_64|aarch64)-(unknown|apple)\*\) PINNED_SHA256=(\w+)", script)
    assert len(rows) == 4
    for arch, system, digest in rows:
        yield template.replace("$pin", pin).replace("$target", arch + "-" + targets[system]), digest

    script = (ROOT / "install.ps1").read_text(encoding="utf-8")
    pin = re.search(r"\$pin = '([^']+)'", script)[1]
    template = re.search(r'-Uri "(https://[^"]+/uv-\$arch-pc-windows-msvc.zip)"', script)[1]
    rows = re.findall(r"\$arch = '(\w+)'\s+\$pinnedSha256 = '(\w+)'", script)
    assert len(rows) == 2
    for arch, digest in rows:
        yield template.replace("$pin", pin).replace("$arch", arch), digest


def pinned_assets():
    yield from uv_assets()
    for row in json.loads((SRC / "podssh.json").read_text(encoding="utf-8")).values():
        yield row["url"], row["PinnedSha256"]
    files = {row["url"]: row["sha256"] for rows in machines.CLIENT_FILES.values() for row in rows}
    systems = {"unknown-linux-musl": "Linux", "apple-darwin": "Darwin", "pc-windows-msvc": "Windows"}
    for triple in post_install.PINNED_SHA256:
        arch, system = triple.split("-", 1)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(post_install.platform, "machine", lambda: arch)
            patch.setattr(post_install.platform, "system", lambda: systems[system])
            patch.setattr(post_install.os, "name", "nt" if systems[system] == "Windows" else "posix")
            spec = post_install._download()
        assert files.setdefault(spec["url"], spec["sha256"]) == spec["sha256"]
    yield from files.items()
    config = TailnetConfig()
    tailbridge = {config.tailbridge_url: config.tailbridge_sha256}
    _, url, digest = config.fallback
    tailbridge[url] = digest
    for name in ("pins.tsv", "compute-packages.tsv"):
        for line in (ROOT / "cloud_worker" / name).read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                fields = line.split("\t")
                for i, url in enumerate(fields):
                    if url.startswith("https://"):
                        digest = fields[i + 1].removeprefix("PINNED_SHA256=")
                        if fields[0] in ("tailbridge", "tailbridge-fallback"):
                            assert tailbridge.pop(url) == digest
                        yield url, digest
    assert not tailbridge
    manifest = (VM / "kit.pin").read_text(encoding="utf-8")
    yield from release_cache.releases(manifest).items()
    for digest, url in release_cache.router_sources(manifest):
        yield url, digest
    cache_source = Path(release_cache.__file__).read_text(encoding="utf-8")
    base = re.search(r'base = "(https://[^"]+/)"', cache_source)[1]
    for name, digest in filesystem_tool_pins().items():
        yield base + name + "-x86_64-Linux-full", digest
    yield release_cache.BWRAP_STATIC_URL, release_cache.BWRAP_STATIC
    deb = re.search(r'fetch_release\("(https://[^"]+/)" \+ name', cache_source)[1]
    yield f"{deb}bubblewrap_{release_cache.BWRAP_VERSION}_amd64.deb", release_cache.BWRAP_DEB
    pins = (VM / "image/pins").read_text(encoding="utf-8")
    release = re.search(r"ubuntu_release=(\S+)", pins)[1]
    digest = re.search(r"ubuntu_sha256=(\w+)", pins)[1]
    build = (VM / "image/build.sh").read_text(encoding="utf-8")
    template = re.search(r'"(https://[^"]+\.squashfs)"', build)[1]
    yield template.replace("$ubuntu_release", release), digest


@pytest.mark.parametrize(
    "url,digest", list(pinned_assets()) if LIVE else [], ids=lambda value: value.split("/")[-1][:24]
)
def test_pinned_asset(url, digest):
    headers = {"Accept": "application/octet-stream"} if url.startswith("https://api.github.com/") else {}
    with fetch(url, **headers) as response:
        assert response.status == 200
        assert urlsplit(response.url).scheme == "https"
        if url.endswith("/scripts/tailbridge"):
            script = response.read()
            assert hashlib.sha256(script).hexdigest() == digest
            check_tailbridge_packages(script.decode())
        else:
            if "/podssh/" in url and response.headers.get("Content-Length"):
                assert int(response.headers["Content-Length"]) <= 128 << 20
            assert hashlib.file_digest(response, "sha256").hexdigest() == digest


def test_release_tag_and_tree(tmp_path):
    source, tree = release_archive.resolve_archive(TAG)
    commit = urlsplit(source).path.split("/")[-1].removesuffix(".zip")
    assert release_archive.resolve_archive(commit) == (source, tree)
    archive = tmp_path / "source.zip"
    with fetch(source.partition("#")[0]) as response, archive.open("wb") as out:
        assert response.status == 200
        shutil.copyfileobj(response, out)
    project = release_archive.unpack_project(archive, tmp_path / "source", tree.removeprefix("tree-"))
    assert (project / "pyproject.toml").is_file()


@pytest.mark.parametrize("pin", [None, TAG])
def test_release_selection(pin):
    selected = updater.release(pin)
    assert updater.TAG.fullmatch(selected)
    if pin:
        assert selected == pin


def test_pricing():
    with fetch(pricing.LITELLM_PRICES_URL) as response:
        assert pricing.reduce_litellm(json.load(response))


def test_download_sample():
    size = compute_download.SIZE
    with fetch(
        compute_download.DEFAULT_URL, redirects=False, Range=f"bytes=0-{size - 1}", **{"Accept-Encoding": "identity"}
    ) as response:
        assert response.url == compute_download.DEFAULT_URL
        assert response.status == 206
        assert re.fullmatch(rf"bytes 0-{size - 1}/\d+", response.headers["Content-Range"])
        assert response.headers.get("Content-Encoding", "identity") == "identity"
        assert len(response.read(size + 1)) == size


@pytest.mark.parametrize("url", compute_network.DEFAULT)
def test_network_head(url):
    with fetch(url, method="HEAD", redirects=False) as response:
        assert response.status == 200
        assert response.url == url


def test_missing_release():
    with pytest.raises(ValueError, match="returned HTTP 404"):
        updater.release("dot-bridge-v0.0.0")


def test_windows_recovery_script(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "name", "nt")
        url = updater.replacement_command(TAG).split()[1]
    with fetch(url) as response:
        assert b"param(" in response.read().lower()


def connectivity_urls():
    admission = (SRC / "compute_admission.py").read_text(encoding="utf-8")
    yield re.search(r'HTTPS_PROBE, "(https://[^"]+)"', admission)[1], True
    yield re.search(r"'(https://[^']+)' 2>/dev/null", INSTALL_SCRIPT)[1], False


@pytest.mark.parametrize("url,redirects", list(connectivity_urls()) if LIVE else [])
def test_guest_connectivity(url, redirects):
    with fetch(url, redirects=redirects) as response:
        assert response.status == 200


def test_guest_tls_download():
    pin = (SRC / "guest_kit/tls_drill.sh").read_text(encoding="utf-8")
    url = re.search(r"--index-url (\S+)", pin)[1].rstrip("/") + "/idna/"
    accept = "application/vnd.pypi.simple.v1+json"
    with fetch(url, Accept=accept) as response:
        assert response.headers.get_content_type() == accept
        rows = json.load(response)["files"]
    version, digest = re.search(r"idna==([\d.]+) --hash=sha256:(\w+)", pin).groups()
    (row,) = (r for r in rows if r["filename"] == f"idna-{version}-py3-none-any.whl")
    assert row["hashes"]["sha256"] == digest
    with fetch(row["url"]) as response:
        assert hashlib.file_digest(response, "sha256").hexdigest() == digest


def index_packages():
    with (ROOT / "uv.lock").open("rb") as stream:
        for package in tomllib.load(stream)["package"]:
            if "registry" in package["source"]:
                yield package


@pytest.mark.parametrize("package", list(index_packages()) if LIVE else [], ids=lambda p: p["name"])
def test_package_index(package):
    url = package["source"]["registry"] + "/" + package["name"] + "/"
    accept = "application/vnd.pypi.simple.v1+json"
    with fetch(url, Accept=accept) as response:
        assert response.headers.get_content_type() == accept
        rows = {row["url"]: row for row in json.load(response)["files"]}
    for artifact in [package["sdist"], *package["wheels"]]:
        row = rows[artifact["url"]]
        assert row["size"] == artifact["size"]
        assert "sha256:" + row["hashes"]["sha256"] == artifact["hash"]


def image_repositories():
    packages = (VM / "image/packages.sh").read_text(encoding="utf-8")
    major = re.search(r"node_major=(\d+)", (VM / "image/pins").read_text(encoding="utf-8"))[1]
    entries = re.findall(r'\] (https://\S+) (\S+) (\w+)" > /etc/apt/sources.list.d/(\w+).list', packages)
    assert len(entries) == 3
    return {name: (url.replace("$node_major", major), suite, component) for url, suite, component, name in entries}


def apt_indices():
    packages = (VM / "image/packages.sh").read_text(encoding="utf-8")
    settings = (VM / "image/settings.sh").read_text(encoding="utf-8")
    mirror = re.search(r"mirror=\$\{MIRROR:-([^}]+)", packages)[1]
    archives = set()
    for url, suites in re.findall(r"^URIs: (\S+)\nSuites: ([^\n]+)", settings, re.M):
        for suite in suites.split():
            for base in (url, mirror):
                archives.add(f"{base.rstrip('/')}/dists/{suite}/InRelease")
    assert archives
    yield from sorted(archives)
    for url, suite, _ in image_repositories().values():
        yield f"{url}/dists/{suite}/InRelease"
    # The worker inherits its Debian sources. install.sh changes both origins to HTTPS if apt fails.
    for suite in ("trixie", "trixie-updates"):
        yield f"https://deb.debian.org/debian/dists/{suite}/InRelease"
    yield "https://security.debian.org/debian-security/dists/trixie-security/InRelease"


@pytest.mark.parametrize("url", list(apt_indices()) if LIVE else [])
def test_apt_release(url):
    with fetch(url) as response:
        metadata = response.read()
        assert metadata.startswith(b"-----BEGIN PGP SIGNED MESSAGE-----") and b"SHA256:" in metadata


def apt_keys():
    packages = (VM / "image/packages.sh").read_text(encoding="utf-8")
    urls = re.findall(r"^curl -fsSL (https://\S+)", packages, re.M)
    assert len(urls) == 3
    return urls


@pytest.mark.parametrize("url", apt_keys() if LIVE else [])
def test_apt_signing_key(url):
    with fetch(url) as response:
        first = response.read(36)
        assert first.startswith(b"-----BEGIN PGP PUBLIC KEY BLOCK-----") or first[:1] in (b"\x99", b"\xc6")


@pytest.mark.parametrize("base", [release_archive.REPOSITORY, "https://passt.top/passt"])
def test_git_advertisement(base):
    with fetch(base + "/info/refs?service=git-upload-pack") as response:
        assert response.headers.get_content_type() == "application/x-git-upload-pack-advertisement"
        refs = response.read()
        assert b"git-upload-pack" in refs
        if base == release_archive.REPOSITORY:
            assert ("refs/tags/" + TAG).encode() in refs
        else:
            script = (VM / "net/build.sh").read_text(encoding="utf-8")
            tag, commit = re.search(r" T=(\S+) C=([a-f0-9]{40})", script).groups()
            assert f"{commit} refs/tags/{tag}".encode() in refs


def test_rust_toolchain():
    text = (ROOT / "cloud_worker/pins.tsv").read_text(encoding="utf-8")
    version = re.search(r"^rust\t([^\t]+)", text, re.M)[1]
    with fetch(f"https://static.rust-lang.org/dist/channel-rust-{version}.toml") as response:
        manifest = tomllib.loads(response.read().decode())
    for name in ["rust-std", "rustc", "cargo", "rustfmt-preview", "clippy-preview"]:
        row = manifest["pkg"][name]["target"]["x86_64-unknown-linux-gnu"]
        assert row["available"]
        with fetch(row["xz_url"]) as component:
            assert hashlib.file_digest(component, "sha256").hexdigest() == row["xz_hash"]


@pytest.mark.parametrize("image", ["debian", "hello-world"])
def test_container_manifest(image):
    if image == "debian":
        text = (ROOT / "cloud_worker/pins.tsv").read_text(encoding="utf-8")
        digest = re.search(r"^rootbox-image\t[^\n]+?PINNED_SHA256=(\w+)", text, re.M)[1]
    else:
        text = (SRC / "guest_kit/tls_drill.sh").read_text(encoding="utf-8")
        digest = re.search(r"hello-world@sha256:(\w+)", text)[1]
    path = f"/v2/library/{image}/manifests/sha256:{digest}"
    accept = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"
    # Docker Hub grants an anonymous, pull-only bearer for a public repository.
    query = urlencode({"service": "registry.docker.io", "scope": f"repository:library/{image}:pull"})
    with fetch("https://auth.docker.io/token?" + query) as response:
        bearer = json.load(response)["token"]

    def registry(part, media):
        request = urllib.request.Request("https://registry-1.docker.io" + part, headers={"Accept": media})
        request.add_unredirected_header("Authorization", "Bearer " + bearer)
        return urllib.request.urlopen(request, timeout=60)

    with registry(path, accept) as response:
        body = response.read()
        assert hashlib.sha256(body).hexdigest() == digest
    (manifest,) = (
        entry
        for entry in json.loads(body)["manifests"]
        if entry["platform"]["os"] == "linux" and entry["platform"]["architecture"] == "amd64"
    )
    base = f"/v2/library/{image}/"
    with registry(base + "manifests/" + manifest["digest"], manifest["mediaType"]) as response:
        body = response.read()
        assert len(body) == manifest["size"]
        assert "sha256:" + hashlib.sha256(body).hexdigest() == manifest["digest"]
    contents = json.loads(body)
    for blob in [contents["config"], *contents["layers"]]:
        with registry(base + "blobs/" + blob["digest"], blob["mediaType"]) as response:
            assert "sha256:" + hashlib.file_digest(response, "sha256").hexdigest() == blob["digest"]
    with fetch("https://mirror.gcr.io" + path, Accept=accept) as response:
        assert hashlib.file_digest(response, "sha256").hexdigest() == digest


def locked_files():
    for package in index_packages():
        yield package["sdist"]
        yield from package["wheels"]


@pytest.mark.parametrize("artifact", list(locked_files()) if LIVE else [], ids=lambda row: row["url"].rsplit("/", 1)[1])
def test_locked_file(artifact):
    with fetch(artifact["url"]) as response:
        seen = hashlib.sha256()
        size = 0
        while block := response.read(1024 * 1024):
            size += len(block)
            seen.update(block)
        assert size == artifact["size"]
        assert "sha256:" + seen.hexdigest() == artifact["hash"]


def test_tag_archive(tmp_path):
    source = updater.archive_url(TAG).partition("#")[0]
    archive = tmp_path / "tag.zip"
    with fetch(source) as response, archive.open("wb") as output:
        shutil.copyfileobj(response, output)
    project = release_archive.unpack_project(archive, tmp_path / "tag")
    assert (project / "pyproject.toml").is_file()


@pytest.mark.parametrize("filename", ["install.sh", "src/dot_bridge/__init__.py"])
def test_public_bootstrap(filename, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "name", "nt")
        script = updater.replacement_command(TAG).split()[1]
    with fetch(script.rsplit("/", 1)[0] + "/" + filename) as response:
        contents = response.read()
    if filename == "install.sh":
        assert contents.startswith(b"#!/bin/sh") and b"--ref" in contents
    else:
        assert f'__version__ = "{TAG.removeprefix("dot-bridge-v")}"'.encode() in contents


def guest_checksums():
    manifest = (VM / "kit.pin").read_text(encoding="utf-8")
    files = release_cache.releases(manifest)
    for digest, url in release_cache.router_sources(manifest):
        if url.startswith("https://github.com/"):
            files[url] = digest
    for line in (ROOT / "cloud_worker/pins.tsv").read_text(encoding="utf-8").splitlines():
        if line.startswith("podportal\t"):
            _, _, url, value, *_ = line.split("\t")
            files[url] = value.removeprefix("PINNED_SHA256=")
    releases = {}
    for url, digest in files.items():
        base, name = url.rsplit("/", 1)
        releases.setdefault(base + "/SHA256SUMS", {})[name] = digest
    return releases


def checksums(body):
    sums = {}
    for line in body.decode().splitlines():
        digest, filename = line.split()
        name = filename.removeprefix("*")
        assert name not in sums, f"Duplicate checksum name {name}"
        sums[name] = digest
    return sums


@pytest.mark.parametrize("url,pins", list(guest_checksums().items()) if LIVE else [])
def test_guest_checksums(url, pins):
    with fetch(url) as response:
        sums = checksums(response.read())
    for name, digest in pins.items():
        assert sums[name] == digest


@pytest.mark.parametrize("vendor", ["docker", "tailscale"])
def test_image_package_versions(vendor):
    import gzip

    pins = {}
    for line in (VM / "image/pins").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            pins[key] = value.split()[0]
    if vendor == "docker":
        required = {
            "docker-ce": "docker_ce",
            "docker-ce-cli": "docker_ce",
            "docker-ce-rootless-extras": "docker_ce",
            "containerd.io": "containerd",
            "docker-buildx-plugin": "buildx",
            "docker-compose-plugin": "compose",
        }
    else:
        required = {"tailscale": "tailscale"}
    url, suite, component = image_repositories()[vendor]
    base = url.rstrip("/") + "/"
    with fetch(base + f"dists/{suite}/{component}/binary-amd64/Packages.gz") as response:
        packages = gzip.decompress(response.read()).decode()
    found = set()
    for record in packages.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in record.splitlines() if line[:1].isalpha() and ": " in line)
        name = fields.get("Package")
        if name in required and fields["Version"] == pins[required[name]]:
            with fetch(base + fields["Filename"].removeprefix("./")) as response:
                assert hashlib.file_digest(response, "sha256").hexdigest() == fields["SHA256"]
            found.add(name)
    assert found == required.keys()


def test_router_release_metadata():
    manifest = (VM / "kit.pin").read_text(encoding="utf-8")
    sources = release_cache.router_sources(manifest)
    for (_, url), (_, alternate) in zip(sources[::2], sources[1::2], strict=True):
        _, tag, name = url.rsplit("/", 2)
        api, asset_id = alternate.rsplit("/assets/", 1)
        with fetch(api + "/tags/" + tag) as response:
            matches = [r for r in json.load(response)["assets"] if r["name"] == name]
        assert len(matches) == 1 and str(matches[0]["id"]) == asset_id


@pytest.mark.parametrize("url", compute_fleet_look.WEB.values())
def test_fleet_web(url):
    with fetch(url, **{"User-Agent": "curl/8.5.0"}) as response:
        assert response.status == 200


def test_bootstrap_python():
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    version = re.search(r"^pin=(\S+)", script, re.M)[1]
    source = next(uv_assets())[0]
    repository = urlsplit(source).path.split("/releases/")[0]
    with fetch(
        f"https://raw.githubusercontent.com{repository}/{version}/crates/uv-python-managed/download-metadata.json"
    ) as response:
        catalog = json.load(response)
    targets = {}
    for row in catalog.values():
        arch = row["arch"]
        if (row["name"], row["major"], row["minor"]) != ("cpython", 3, 13) or row["prerelease"] or row["variant"]:
            continue
        if (
            arch["variant"]
            or arch["family"] not in ("x86_64", "aarch64")
            or row["os"] not in ("darwin", "windows", "linux")
        ):
            continue
        target = row["os"], arch["family"], row["libc"]
        if target not in targets or targets[target]["patch"] < row["patch"]:
            targets[target] = row
    assert set(targets) == {
        (system, arch, libc)
        for system, libc in (("linux", "gnu"), ("linux", "musl"), ("darwin", "none"), ("windows", "none"))
        for arch in ("x86_64", "aarch64")
    }
    for row in targets.values():
        path = urlsplit(row["url"]).path.split("/", 2)[2]
        with fetch("https://releases.astral.sh/github/" + path, **{"User-Agent": f"uv/{version}"}) as response:
            assert hashlib.file_digest(response, "sha256").hexdigest() == row["sha256"]


def check_tailbridge_packages(script):
    """Read the pinned installer's defaults and asset names without executing it."""
    for group in ("podnet", "tailscale"):
        tag = re.search(rf"^DEFAULT_{group.upper()}_TAG=(\S+)", script, re.M)[1]
        repo, pairs = re.search(rf'^    download_package {group} (\S+) "\$\w+" (.+)$', script, re.M).groups()
        assets = []
        for name in re.findall(r'"[^":]+:([^"]+)"', pairs):
            for arch in ("x86_64", "aarch64"):
                assets.append(name.replace("$RUST_ARCH", arch + "-unknown-linux-musl").replace("$ARCH", arch))
        assert assets
        check_tailbridge_release(repo, tag, tuple(assets))


@cache
def check_tailbridge_release(repo, tag, names):
    # Both pinned scripts currently select the same releases.
    headers = {"Cache-Control": "no-cache, no-store", "Pragma": "no-cache", "User-Agent": "cloud-agent-bridge/2"}
    query = "?bridge_fresh=" + time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "-" + str(os.getpid())
    with fetch(f"https://api.github.com/repos/{repo}/releases/tags/{tag}{query}-0", **headers) as response:
        release = json.load(response)
    assert release["tag_name"] == tag and release["draft"] is False and release["published_at"]
    sums = {}
    for i, name in enumerate(("SHA256SUMS", "SHA256SUMS.sigstore.json", *names), 1):
        (asset,) = (row for row in release["assets"] if row["name"] == name)
        url = asset["browser_download_url"]
        assert url.startswith(f"https://github.com/{repo}/releases/download/{tag}/")
        with fetch(f"{url}{query}-{i}", **headers) as response:
            if name == "SHA256SUMS":
                body = response.read()
                sums = checksums(body)
                actual = hashlib.sha256(body).hexdigest()
            elif name == "SHA256SUMS.sigstore.json":
                body = response.read()
                assert isinstance(json.loads(body), dict)
                actual = hashlib.sha256(body).hexdigest()
            else:
                actual = hashlib.file_digest(response, "sha256").hexdigest()
                assert actual == sums[name]
        if asset.get("digest"):
            assert asset["digest"] == "sha256:" + actual


def test_build_requirements():
    # Build isolation resolves these separately from the checkout lock.
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name, parse_wheel_filename

    with (ROOT / "pyproject.toml").open("rb") as stream:
        requirements = tomllib.load(stream)["build-system"]["requires"]
    index = next(index_packages())["source"]["registry"]
    for spec in requirements:
        requirement = Requirement(spec)
        url = f"{index}/{canonicalize_name(requirement.name)}/"
        with fetch(url, Accept="application/vnd.pypi.simple.v1+json") as response:
            rows = json.load(response)["files"]
        wheels = {}
        for row in rows:
            if row["yanked"] or not row["filename"].endswith("py3-none-any.whl"):
                continue
            _, version, _, _ = parse_wheel_filename(row["filename"])
            if version in requirement.specifier:
                wheels[version] = row
        wheel = wheels[max(wheels)]
        with fetch(wheel["url"]) as response:
            assert hashlib.file_digest(response, "sha256").hexdigest() == wheel["hashes"]["sha256"]
