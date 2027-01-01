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

# The last word of a manifest line with a published digest. Older manifests do not have it.
MARK = "PinnedSha256"


def releases(manifest):
    entries = {}
    base = None
    for line in manifest.splitlines():
        if line.startswith("url="):
            base = line[4:].rstrip("/") + "/"
        elif line.startswith(("file=", "alt=")):
            digest, source = [word for word in line.split() if word != MARK][-2:]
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


# The lines of a manifest for the router, in the order in which the bake tries them, and what each may name. The digest
# in the manifest says which file it is, and the pins say which manifest. The previous router only has its name here, for
# `compute guest status`: neither a bake nor a start takes it.
REPOSITORY = r"(?:PodUtils/podnet|Azathothas/ToolKit)/releases"
RELEASE = rf"https://github\.com/{REPOSITORY}/download/[\w.-]+/podnet-x86_64-unknown-linux-musl"
ASSET = rf"https://api\.github\.com/repos/{REPOSITORY}/assets/\d+"
ROUTER_SOURCES = {
    "podnet": RELEASE,
    "podnet-alt": ASSET,
    "podnet-previous": RELEASE,
    "podnet-previous-alt": ASSET,
}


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
            *(["--header", "Accept: application/octet-stream"] if url.startswith("https://api.github.com/") else []),
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--connect-timeout",
            "20",
            "--speed-limit",
            "1000",
            "--speed-time",
            "60",
            "--max-time",
            "600",
            "-o",
            str(destination),
            url,
        ],
        check=True,
        stderr=subprocess.PIPE,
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
            failure = command_failure(exc)
    asset = url.rsplit("/", 1)[-1]
    raise ReleaseUnavailable(f"Could not fetch {asset} ({failure}). Check access to the pinned release and retry.")


def router_sources(manifest):
    """(digest, address) of each pinned router source in the manifest, in the order to try them."""
    lines = [line.partition("=") for line in manifest.splitlines() if line.startswith("podnet")]
    found = {name: [word for word in value.split() if word != MARK] for name, _, value in lines}
    if len(found) != len(lines) or found.keys() - ROUTER_SOURCES.keys():
        raise ValueError("invalid podnet manifest entry")
    sources, digest = [], None
    for name, pattern in ROUTER_SOURCES.items():
        if name not in found:
            if not name.endswith("-alt"):
                digest = None
            continue
        fields = found[name]
        if not name.endswith("-alt"):
            if len(fields) != 2 or not re.fullmatch("[a-f0-9]{64}", fields[0]):
                raise ValueError("invalid podnet manifest entry")
            digest = fields.pop(0)
        if digest is None or len(fields) != 1 or not re.fullmatch(pattern, fields[0]):
            raise ValueError("invalid podnet release")
        sources.append((digest, fields[0]))
    return sources


def current_router(manifest):
    """The same for the current router alone, or nothing."""
    sources = router_sources(manifest)
    return [source for source in sources if source[0] == sources[0][0]]


def bake_router(directory, manifest):
    sources = current_router(manifest)
    if not sources:
        return  # Earlier manifests supply the optional router through the inbox.
    target = directory / "podnet"
    if target.exists():
        if binary_digest(target) not in {digest for digest, _ in router_sources(manifest)}:
            raise ValueError("podnet verification failed")
    else:
        partial = directory / "podnet.part"
        for digest, url in sources:
            try:
                fetch_release(url, partial)
                if binary_digest(partial) == digest:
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
BWRAP_DEB = "3cc9134a3286ad01a323dcd924ba123eb634cefaeec82d774257e06308aeaadb"  # PinnedSha256
BWRAP_BINARY = "85580dd52ed366ece8844e90fa75ac7c4de8802963071344e123221fb9f6f11e"  # PinnedSha256


BWRAP_STATIC_URL = (
    "https://github.com/PodUtils/static-pkgs/releases/download/bubblewrap-0.13.1.2/bwrap-x86_64-Linux-full"
)
BWRAP_STATIC = "d368304aa38289126fbc95c317188b1a9d8b9c49a8170e632f83fbcb44a8971f"  # PinnedSha256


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
        subprocess.run(
            ["apt-get", "download", "bubblewrap=" + BWRAP_VERSION], cwd=directory, check=True, stderr=subprocess.PIPE
        )
        packages = list(directory.glob("bubblewrap_*.deb"))
        if len(packages) != 1:
            raise ValueError("unexpected bubblewrap package set") from None
        package = packages[0]
    with package.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != BWRAP_DEB:
            raise ValueError("bubblewrap package verification failed")
    archive = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", str(package)], stderr=subprocess.PIPE)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        entry = tar.getmember("./usr/bin/bwrap")
        if not entry.isfile() or entry.size > 8 * 1024 * 1024:
            raise ValueError("invalid bubblewrap archive")
        with helper.open("xb") as out:
            shutil.copyfileobj(tar.extractfile(entry), out)
    package.unlink()


# SHA-256 of /usr/bin/bwrap from bubblewrap 0.12.0-1~deb13u1 (amd64).
BWRAP_IMAGE = "573236e5328ac2ebb08f59ae3a9805b4f8d12bdef14be8af4450d5463294985f"  # PinnedSha256


def helper_pins():
    return {BWRAP_STATIC: "0.13.1", BWRAP_IMAGE: "0.12.0-1~deb13u1", BWRAP_BINARY: BWRAP_VERSION}


# Commands can print URLs, credentials or even the entire staging program. Only
# copy known diagnostic phrases, including when reading old traceback output.
COMMANDS = ("curl", "openssl", "apt-get", "dpkg-deb", "bwrap", "zstd", "mkdir", "python3", "rm")
CAUSES = (
    "mount_setattr()",
    'failed at "/newroot"',
    "Operation not permitted",
    "Permission denied",
    "No such file or directory",
    "No space left on device",
    "Read-only file system",
    "Invalid argument",
    "Function not implemented",
    "Connection refused",
    "Could not resolve host",
    "Failed to connect",
    "Connection timed out",
    "Operation timed out",
    "SSL certificate problem",
    "certificate has expired",
    "Could not read certificate",
    "Unable to locate package",
    "not found",
    "verification failed",
    "digest mismatch",
    "invalid bubblewrap archive",
    "unexpected bubblewrap package set",
    "Missing /usr/bin/curl",
    "Missing proxy-ca.pem",
    "proxy CA pin mismatch",
    "expected a valid CA",
    "invalid compressed guest image",
    "empty guest image",
    "damaged guest input",
    "unsafe guest input",
    "invalid previous guest inbox",
    "self-test timed out",
    "image binary unavailable",
    "unrecognized binary digest",
)


def safe_tail(raw):
    text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")
    tail = []
    for line in text[-8192:].splitlines()[-6:]:
        parts = [phrase for phrase in CAUSES if phrase in line]
        if match := re.search(r"requested URL returned error: (\d{3})\b", line):
            parts.append(match[0])
        if parts:
            tail.append(" ".join(parts))
    return " / ".join(tail[-3:])[:240]


def command_failure(exc):
    cmd = Path(exc.cmd[0] if isinstance(exc.cmd, (list, tuple)) else exc.cmd).name
    step = "bwrap self-test" if cmd == "bwrap" else cmd if cmd in COMMANDS else "child"
    return f"{step} exit {exc.returncode}: {safe_tail(exc.stderr) or '[redacted]'}"


def failure_detail(raw):
    """Decode a bake diagnostic with the same allowlist on either side of staging."""
    text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")
    text = text[-8192:]
    if "bubblewrap candidates failed: " in text:
        text = text.rsplit("bubblewrap candidates failed: ", 1)[1]
        failures = re.findall(r"(static|image|debian): ([^;\n]*)", text)
        return "; ".join(f"{key}: {_step_detail(value)}" for key, value in failures[:3])
    return _step_detail(text)


STATUS = r"\d{1,3}"


def _step_detail(text):
    commands = "|".join(COMMANDS)
    step = re.search(rf"\b({commands})( self-test)? exit (-?{STATUS})\b", text)
    if not step:
        step = re.search(rf"(?:/|')({commands})'.*?returned non-zero exit status ({STATUS})\b", text)
    label = ""
    if step:
        label = ("bwrap self-test" if step[1] == "bwrap" else step[1]) + f" exit {step.groups()[-1]}: "
    return label + (safe_tail(text) or "[redacted]")


def bake_namespace_helper(directory):
    """Test each pinned candidate inside this draft, retaining only the winner."""
    helper = directory / "bwrap"
    rejected = {}
    for source in ("static", "image", "debian"):
        helper.unlink(missing_ok=True)
        try:
            pins = helper_pins()
            if source == "static":
                fetch_release(BWRAP_STATIC_URL, helper)
                pins = {BWRAP_STATIC: pins[BWRAP_STATIC]}
            elif source == "image":
                installed = shutil.which("bwrap")
                if not installed:
                    raise ValueError("image binary unavailable")
                shutil.copyfile(installed, helper)
            else:
                debian_bubblewrap(directory, helper)
                pins = {BWRAP_BINARY: BWRAP_VERSION}
            digest = binary_digest(helper)
            if digest not in pins:
                raise ValueError("unrecognized binary digest")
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
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except subprocess.CalledProcessError as exc:
            rejected[source] = command_failure(exc)
        except subprocess.TimeoutExpired:
            rejected[source] = "self-test timed out"
        except (ValueError, OSError, KeyError, tarfile.TarError) as exc:
            rejected[source] = str(exc) if isinstance(exc, ValueError) else safe_tail(exc) or type(exc).__name__
        else:
            return {"source": source, "version": pins[digest], "sha256": digest, "rejected": rejected}
    helper.unlink(missing_ok=True)
    reasons = "; ".join(f"{key}: {value}" for key, value in rejected.items())
    raise ValueError(f"bubblewrap candidates failed: {reasons}")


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
        print(f"{exc} Each start on this image fetches it.", file=sys.stderr)
    os.sync()


def obtain(url, digest, folder, other=None):
    """One pinned release, checked, from its published address into this folder. Nothing unchecked gets its name.

    `other`: a second address of the same file, for the case that the first one does not serve it."""
    target = folder / digest
    if target.is_file() and binary_digest(target) == digest:
        return target
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial, failures = folder / (digest + ".part"), []
    for source in (url, other) if other else (url,):
        try:
            fetch_release(source, partial)
            if binary_digest(partial) == digest:
                partial.replace(target)
                return target
            failures.append(ReleaseUnavailable(f"{url.rsplit('/', 1)[-1]} does not have its pinned digest."))
        except ReleaseUnavailable as exc:
            failures.append(exc)
        finally:
            partial.unlink(missing_ok=True)
    raise failures[0]


def wanted(manifest):
    """{name: (digest, address)} of what a first start installs. The kernels for other hosts are fetched when needed."""
    addresses = {digest: url for url, digest in releases(manifest).items()}
    rows = [line[5:].split() for line in manifest.splitlines() if line.startswith("file=")]
    files = {row[0]: (row[1], addresses[row[1]]) for row in rows if row[2] != "-"}
    return files | {"podnet": source for source in current_router(manifest)[:1]}


def fetch_missing(root, missing, keep, other=None):
    """Before the start of a guest whose image is older than the kit: what the cache of the image does not hold."""
    import fcntl
    import time

    folder, began, size = root / "fetched", time.monotonic(), 0
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(root / "fetch.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in folder.iterdir():
            if path.name not in keep:
                path.unlink()  # Of an earlier kit, or of a fetch that was cut off.
        for digest, url in missing.items():
            size += obtain(url, digest, folder, (other or {}).get(digest)).stat().st_size
    return {"bytes": size, "seconds": round(time.monotonic() - began, 1)}


def serve(argv):
    # setup.sh's fetch helper passes its release URL last. Other curl calls are regular guest connectivity probes.
    index = releases(Path("/workspace/lease/in/kit.pin").read_text())
    if not argv or argv[-1] not in index:
        os.execv("/usr/bin/curl", ["curl", *argv])
    digest = index[argv[-1]]
    file = Path("/releases") / digest
    if file.is_file():
        source = file.open("rb")
    else:  # A concurrent retry can prune the lease cache. Open its verified file while holding the same lock.
        import fcntl

        root = Path("/workspace/lease")
        with os.fdopen(os.open(root / "fetch.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            source = obtain(argv[-1], digest, root / "fetched").open("rb")
    with source as src:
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
    if len(sys.argv) == 4 and sys.argv[1] == "--fetch":
        if not re.fullmatch("env-[0-9a-f]{32}", sys.argv[2]):
            sys.exit("invalid guest lease")
        asked = json.loads(sys.argv[3])
        try:
            os.umask(0o077)
            print(json.dumps(fetch_missing(Path("/workspace") / sys.argv[2], **asked)))
        except ReleaseUnavailable as exc:
            sys.exit(str(exc))
        except OSError as exc:
            sys.exit(f"Could not store a fetched file ({exc.strerror}).")
    elif len(sys.argv) in {3, 4} and sys.argv[1] == "--bake":
        try:
            if len(sys.argv) == 4:
                default_inputs(Path(sys.argv[2]), json.loads(sys.argv[3]))
            receipt = bake_namespace_helper(Path(sys.argv[2]))
            bake(Path(sys.argv[2]))
            print(json.dumps(receipt))
        except subprocess.CalledProcessError as exc:
            sys.exit(command_failure(exc))
        except ReleaseUnavailable as exc:
            sys.exit(failure_detail(exc))
    else:
        serve(sys.argv[1:])
