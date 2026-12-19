#!/usr/bin/python3 -I
"""Bake and serve the pinned installer releases from the dedicated snapshot."""

import hashlib
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
from pathlib import Path
from urllib.parse import urljoin


def releases(manifest):
    entries = {}
    base = None
    for line in manifest.splitlines():
        if line.startswith("url="):
            base = line[4:].rstrip("/") + "/"
        elif line.startswith(("file=", "alt=")):
            fields = line.split()
            digest, source = fields[-2:]
            if source == "-":
                continue
            url = urljoin(base, source)
            if not re.fullmatch(r"https://github\.com/PodUtils/podos/releases/download/[\w.-]+/[\w.-]+", url):
                raise ValueError("unknown release source")
            if not re.fullmatch("[a-f0-9]{64}", digest) or entries.setdefault(url, digest) != digest:
                raise ValueError("invalid release digest")
    if not entries:
        raise ValueError("empty guest release manifest")
    return entries


PODNET_URL = (
    "https://github.com/Azathothas/ToolKit/releases/download/dbr-guest-deps-20261219/podnet-x86_64-unknown-linux-musl"
)


PODNET_ALTERNATE = "https://api.github.com/repos/Azathothas/ToolKit/releases/assets/904398448"


class ReleaseUnavailable(ValueError):
    """All pinned download locations failed."""


def download(url, destination):
    subprocess.run(
        [
            "/usr/bin/curl",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            *(["--header", "Accept: application/octet-stream"] if url == PODNET_ALTERNATE else []),
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--max-time",
            "600",
            "-o",
            str(destination),
            url,
        ],
        check=True,
    )


def fetch_release(url, destination, alternate=None):
    sources = (url, alternate) if alternate else (url,)
    for source in sources:
        try:
            download(source, destination)
            return
        except FileNotFoundError as exc:
            raise ValueError("Missing /usr/bin/curl. Restore curl in the build environment and retry.") from exc
        except subprocess.CalledProcessError as exc:
            status = exc.returncode
    asset = url.rsplit("/", 1)[-1]
    raise ReleaseUnavailable(
        f"Could not fetch {asset} (curl exit {status}). Check access to the pinned release and retry."
    )


def bake_router(directory, manifest):
    rows = [line[len("podnet=") :].split() for line in manifest.splitlines() if line.startswith("podnet=")]
    if not rows:
        return  # Earlier manifests supply the optional router through the inbox.
    if len(rows) != 1 or len(rows[0]) != 2:
        raise ValueError("invalid podnet manifest entry")
    digest, primary = rows[0]
    if primary != PODNET_URL or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("invalid podnet release")
    alternates = [line[len("podnet-alt=") :] for line in manifest.splitlines() if line.startswith("podnet-alt=")]
    if len(alternates) > 1 or any(
        not re.fullmatch(r"https://github\.com/PodUtils/podos/releases/download/[\w.-]+/[\w.-]+", url)
        for url in alternates
        if url and url != PODNET_ALTERNATE
    ):
        raise ValueError("invalid alternate podnet release")
    target = directory / "podnet"

    def matches(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest

    if target.exists():
        if not matches(target):
            raise ValueError("podnet verification failed")
    else:
        partial = directory / "podnet.part"
        detail = "podnet verification failed"
        for url in (primary, *filter(None, alternates)):
            try:
                fetch_release(url, partial)
                if matches(partial):
                    partial.replace(target)
                    break
                detail = "podnet verification failed"
            except ReleaseUnavailable as exc:
                detail = str(exc)
            finally:
                partial.unlink(missing_ok=True)
        else:
            raise ReleaseUnavailable(detail)
    target.chmod(0o700)


def default_inputs(directory, tool_pins):
    base = "https://github.com/PodUtils/static-pkgs/releases/download/e2fsprogs-1.47.4.2/"
    for name in ("debugfs", "e2fsck", "resize2fs"):
        path = directory / name
        if not path.exists():
            fetch_release(base + name + "-x86_64-Linux-full", path)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != tool_pins[name]:
                raise ValueError("guest filesystem tool digest mismatch: " + name)
        path.chmod(0o700)
    # The client stages either the release's public root or an explicitly pinned
    # operator CA. An ambient certificate cannot establish its own expected digest.
    cert, pin = directory / "proxy-ca.pem", directory / "proxy-ca.sha256"
    if not cert.is_file() or not pin.is_file():
        raise ValueError("Missing proxy-ca.pem or proxy-ca.sha256. Supply the pinned CA pair.")
    pem = cert.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----", pem):
        raise ValueError("select one public proxy CA using --guest-inbox")
    if hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() != pin.read_text(encoding="ascii").strip():
        raise ValueError("proxy CA pin mismatch")
    result = subprocess.run(
        ["openssl", "x509", "-checkend", "0", "-noout", "-ext", "basicConstraints"],
        input=pem.encode("ascii"),
        capture_output=True,
        check=True,
    )
    if b"CA:TRUE" not in result.stdout:
        raise ValueError("expected a valid CA")


BWRAP_VERSION = "0.8.0-2+deb12u1"
BWRAP_DEB = "3cc9134a3286ad01a323dcd924ba123eb634cefaeec82d774257e06308aeaadb"
BWRAP_BINARY = "85580dd52ed366ece8844e90fa75ac7c4de8802963071344e123221fb9f6f11e"


BWRAP_STATIC_URL = (
    "https://github.com/PodUtils/static-pkgs/releases/download/bubblewrap-0.13.1.2/bwrap-x86_64-Linux-full"
)
BWRAP_STATIC = "d368304aa38289126fbc95c317188b1a9d8b9c49a8170e632f83fbcb44a8971f"


def binary_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def debian_bubblewrap(directory, helper):
    name = f"bubblewrap_{BWRAP_VERSION}_amd64.deb"
    package = directory / name
    try:
        fetch_release("https://deb.debian.org/debian/pool/main/b/bubblewrap/" + name, package)
    except ReleaseUnavailable:
        package.unlink(missing_ok=True)
        subprocess.run(["apt-get", "download", "bubblewrap=" + BWRAP_VERSION], cwd=directory, check=True)
        packages = list(directory.glob("bubblewrap_*.deb"))
        if len(packages) != 1:
            raise ValueError("unexpected bubblewrap package set") from None
        package = packages[0]
    with package.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != BWRAP_DEB:
            raise ValueError("bubblewrap package verification failed")
    archive = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", str(package)])
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        entry = tar.getmember("./usr/bin/bwrap")
        if not entry.isfile() or entry.size > 8 * 1024 * 1024:
            raise ValueError("invalid bubblewrap archive")
        with helper.open("xb") as out:
            shutil.copyfileobj(tar.extractfile(entry), out)
    package.unlink()


def bake_namespace_helper(directory):
    """Prefer an installed pinned binary or the static release. Also accept the verified Debian package."""
    helper = directory / "bwrap"
    installed = shutil.which("bwrap")
    pins = {BWRAP_STATIC, BWRAP_BINARY}
    if installed:
        shutil.copyfile(installed, helper)
        if binary_digest(helper) not in pins:
            helper.unlink()
    if not helper.exists():
        try:
            fetch_release(BWRAP_STATIC_URL, helper)
        except ReleaseUnavailable:
            helper.unlink(missing_ok=True)
        else:
            if binary_digest(helper) != BWRAP_STATIC:
                helper.unlink()
    if not helper.exists():
        debian_bubblewrap(directory, helper)
    if binary_digest(helper) not in pins:
        raise ValueError("bubblewrap binary verification failed")
    helper.chmod(0o700)
    subprocess.run(
        [
            str(helper),
            "--unshare-user",
            "--unshare-pid",
            "--ro-bind",
            "/",
            "/",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--",
            "/usr/bin/true",
        ],
        check=True,
    )


def bake(directory):
    manifest = (directory / "kit.pin").read_text()
    entries = releases(manifest)
    cache = directory / "releases"
    cache.mkdir(mode=0o700)
    for url, digest in entries.items():
        file = cache / digest
        if not file.exists():
            fetch_release(url, file)
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("release verification failed")
    disk_line = next(line for line in manifest.splitlines() if line.startswith("file=root.ext4.zst "))
    disk = cache / disk_line.split()[1]
    if shutil.which("zstd"):
        with subprocess.Popen(["zstd", "-dcq", "--long=27", str(disk)], stdout=subprocess.PIPE) as decoder:
            size = sum(map(len, iter(lambda: decoder.stdout.read(2**20), b"")))
            if decoder.wait() != 0:
                raise ValueError("invalid compressed guest image")
    else:
        import zstandard

        with (
            disk.open("rb") as stream,
            zstandard.ZstdDecompressor(max_window_size=1 << 27).stream_reader(stream) as data,
        ):
            size = sum(map(len, iter(lambda: data.read(2**20), b"")))
    if size < 1024:
        raise ValueError("empty guest image")
    (cache / "image-size").write_text(str(size))
    (cache / "index.json").write_text(json.dumps(entries))
    try:
        bake_router(directory, manifest)
    except ReleaseUnavailable as exc:
        print(f"{exc} The guest can use the cached passt release.", file=sys.stderr)
    os.sync()


def serve(argv):
    # setup.sh's fetch helper passes its release URL last. Other curl calls are regular guest connectivity probes.
    index = releases(Path("/workspace/lease/in/kit.pin").read_text())
    if not argv or argv[-1] not in index:
        os.execv("/usr/bin/curl", ["curl", *argv])
    digest = index[argv[-1]]
    file = Path("/releases") / digest
    with file.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != digest:
            raise ValueError("damaged cached guest release")
        src.seek(0)
        if "-o" in argv:
            dest = Path(argv[argv.index("-o") + 1])
            if not dest.resolve().is_relative_to(Path("/workspace/lease")):
                raise ValueError("release output outside the lease")
            with dest.open("wb") as out:
                shutil.copyfileobj(src, out)
        else:
            shutil.copyfileobj(src, sys.stdout.buffer)


if __name__ == "__main__":
    if len(sys.argv) in {3, 4} and sys.argv[1] == "--bake":
        if len(sys.argv) == 4:
            default_inputs(Path(sys.argv[2]), json.loads(sys.argv[3]))
        bake_namespace_helper(Path(sys.argv[2]))
        bake(Path(sys.argv[2]))
    else:
        serve(sys.argv[1:])
