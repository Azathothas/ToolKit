#!/usr/bin/python3 -I
"""Bake and serve the pinned installer releases from the dedicated snapshot."""

import hashlib
import json
import os
import re
import shutil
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


def bake(directory):
    entries = releases((directory / "kit.pin").read_text())
    cache = directory / "releases"
    cache.mkdir(mode=0o700)
    for url, digest in entries.items():
        file = cache / digest
        if not file.exists():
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
                    str(file),
                    url,
                ],
                check=True,
            )
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("release verification failed")
    disk_line = next(
        line for line in (directory / "kit.pin").read_text().splitlines() if line.startswith("file=root.ext4.zst ")
    )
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
    if len(sys.argv) == 3 and sys.argv[1] == "--bake":
        bake(Path(sys.argv[2]))
    else:
        serve(sys.argv[1:])
