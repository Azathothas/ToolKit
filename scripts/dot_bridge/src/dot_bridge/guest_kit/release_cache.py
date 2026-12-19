#!/usr/bin/python3 -I
"""Bake and serve the pinned installer releases from the dedicated snapshot."""

import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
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


def download(url, destination):
    subprocess.run(
        [
            "/usr/bin/curl",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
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
    raise ValueError(f"Could not fetch {asset} (curl exit {status}). Check access to the pinned release and retry.")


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
        if url
    ):
        raise ValueError("invalid alternate podnet release")
    target = directory / "podnet"
    if not target.exists():
        fetch_release(primary, target, next(iter(alternates), None))
    with target.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("podnet verification failed")
    target.chmod(0o700)


PLATFORM_CA = Path("/usr/local/share/ca-certificates/environment-proxy-ca.crt")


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
    if not (directory / "proxy-ca.pem").exists():
        # Use the dedicated snapshot's configured public trust anchor. A bundle
        # with multiple anchors requires an explicit operator selection.
        source = PLATFORM_CA if PLATFORM_CA.is_file() else os.environ.get("SSL_CERT_FILE")
        if not source or not Path(source).is_file():
            raise ValueError(
                "Missing proxy-ca.pem. Supply proxy-ca.pem and its DER proxy-ca.sha256 with --guest-inbox."
            )
        pem = Path(source).read_text(encoding="ascii").strip()
        if not re.fullmatch(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----", pem):
            raise ValueError("select one public proxy CA using --guest-inbox")
        der = ssl.PEM_cert_to_DER_cert(pem)
        result = subprocess.run(
            ["openssl", "x509", "-checkend", "0", "-noout", "-ext", "basicConstraints"],
            input=pem.encode("ascii"),
            capture_output=True,
            check=True,
        )
        if b"CA:TRUE" not in result.stdout:
            raise ValueError("expected a valid snapshot CA")
        (directory / "proxy-ca.pem").write_text(pem + "\n", encoding="ascii")
        (directory / "proxy-ca.sha256").write_text(hashlib.sha256(der).hexdigest() + "\n", encoding="ascii")


def bake(directory):
    manifest = (directory / "kit.pin").read_text()
    entries = releases(manifest)
    bake_router(directory, manifest)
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
        bake(Path(sys.argv[2]))
    else:
        serve(sys.argv[1:])
