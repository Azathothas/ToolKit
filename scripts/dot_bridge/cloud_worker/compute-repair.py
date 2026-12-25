"""Put the bridge's own programs back on a lease (`compute repair --apply`). Runs as the login user.

argv: manifest digest, relay digest, base64 of gzip of JSON
{"files": [{path, target, link, digest, mode, text, fetch}], "relay": {name: text}}.
A file with no text is the relay, which is built from the pinned sources. `fetch` names a row of the pins instead.
Nothing is written unless the bytes match the recorded digest. A replaced file is kept in the state directory.
Prints JSON {path: null or the failure}.
"""

import base64
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

home = Path.home()
state = home / ".local/state/dot-bridge-cloud-worker"


def build(sources, pin):
    """The bake's own build: its pinned Go, or the same release downloaded again when the user changed it."""
    with tempfile.TemporaryDirectory(dir=state) as folder:
        folder = Path(folder)
        for name, text in sources.items():
            (folder / name).write_bytes(text.encode())

        def compiled(go):
            environment = {**os.environ, "PATH": f"{go}/bin:{os.environ.get('PATH', '/usr/bin:/bin')}"}
            command = ["sh", "build-relay.sh"]
            done = subprocess.run(command, cwd=folder, env=environment, capture_output=True, text=True)
            relay = folder / "dbrelay"
            data = relay.read_bytes() if done.returncode == 0 and relay.is_file() else b""
            return data if hashlib.sha256(data).hexdigest() == pin else None

        if data := compiled(home / ".local/opt/go"):
            return data
        archive = download(sources, "go", folder / "go.tar.gz")
        subprocess.run(["tar", "-xzf", str(archive), "-C", str(folder)], check=True, capture_output=True)
        if data := compiled(folder / "go"):
            return data
        raise ValueError("The rebuilt relay does not match its pin.")


def download(sources, name, path):
    """Fetch the file of one pins.tsv row and check it."""
    row = next(line.split("\t") for line in sources["pins.tsv"].splitlines() if line.startswith(name + "\t"))
    fetch = ["curl", "-fsSL", "--retry", "3", "--max-time", "300", "-o", str(path), row[2]]
    subprocess.run(fetch, check=True, capture_output=True)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != row[3].removeprefix("PINNED_SHA256="):
            raise ValueError(f"The downloaded file of {name} does not match its pin.")
    return path


def fetched(sources, name):
    with tempfile.TemporaryDirectory(dir=state) as folder:
        return download(sources, name, Path(folder) / name).read_bytes()


def privileged(*argv):
    subprocess.run(["sudo", "-n", *argv], check=True, capture_output=True)


def install(target, data, mode):
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            output.write(data)
            os.fchmod(output.fileno(), mode)
        try:
            os.replace(output.name, target)
        finally:
            Path(output.name).unlink(missing_ok=True)
    except PermissionError:
        # A program that a bake with root moved out of the home.
        with tempfile.NamedTemporaryFile(dir=state) as output:
            output.write(data)
            output.flush()
            privileged("install", "-D", "-m", f"{mode:o}", output.name, str(target))


def restore(item, sources, pin):
    path, target = Path(item["path"]), Path(item["target"])
    if item.get("fetch"):
        data = fetched(sources, item["fetch"])
    else:
        data = build(sources, pin) if item["text"] is None else item["text"].encode()
    if hashlib.sha256(data).hexdigest() != item["digest"]:
        raise ValueError("The approved installer holds other bytes than the bake recorded.")
    kept = state / "replaced"
    kept.mkdir(exist_ok=True)
    for parent in path.parents:
        # A link that leads nowhere, or a file, where the program's directory was.
        if home in parent.parents and os.path.lexists(parent) and not parent.is_dir():
            parent.rename(kept / f"{parent.name}.{time.time_ns()}")
    for old in {path, target}:
        if old.is_file():
            shutil.copyfile(old, kept / f"{old.name}.{time.time_ns()}")
    if path.is_dir() and not path.is_symlink():
        path.rename(kept / f"{path.name}.{time.time_ns()}")
    if item["link"] is None:
        # Written as a new file, so a link that replaced the program does not lead the write elsewhere.
        install(path, data, item["mode"])
        return
    install(target, data, item["mode"])
    if not path.is_symlink() or os.readlink(path) != item["link"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.symlink_to(item["link"])


def manifest(pin):
    """The manifest and its copy replace each other. Both are bound to the publication's digest."""
    files = [home / ".local/share/dot-bridge-cloud-worker/compute-manifest.json", state / "compute-manifest.json"]
    good = [f.is_file() and hashlib.sha256(f.read_bytes()).hexdigest() == pin for f in files]
    if any(good) and not all(good):
        install(files[good.index(False)], files[good.index(True)].read_bytes(), 0o644)


def main(digest, pin, payload):
    request = json.loads(gzip.decompress(base64.b64decode(payload)))
    state.mkdir(parents=True, exist_ok=True)
    manifest(digest)
    report = {}
    for item in request["files"]:
        try:
            restore(item, request["relay"], pin)
            report[item["path"]] = None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            output = (getattr(exc, "stderr", None) or b"").decode(errors="replace").strip()
            report[item["path"]] = f"{exc} {output[-200:]}".strip()
    print(json.dumps(report))


if __name__ == "__main__":
    main(*sys.argv[1:])
