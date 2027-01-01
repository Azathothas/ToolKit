"""Prepare the container-side lease from the operator's baked inbox and the bridge payload."""

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import zlib


def received(text):
    """The kit files by name, from one argument. A longer kit is in a file that the bridge wrote for this call."""
    if text.startswith("file:"):
        _, path, digest = text.split(":")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            text = stream.read()
        os.unlink(path)
        if hashlib.sha256(text).hexdigest() != digest:
            raise ValueError("incomplete guest kit")
    files = json.loads(zlib.decompress(base64.b64decode(text, validate=True)))
    return {name: body.encode("latin-1") for name, body in files.items()}


class UnknownKit(Exception):
    pass


def directory(parent, name, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
    st = os.fstat(fd)
    if st.st_uid not in {os.getuid(), 0} or st.st_mode & 0o022:
        os.close(fd)
        raise ValueError("guest directory ownership or permissions changed")
    return fd


def put(fd, name, stream, digest, mode):
    tmp = ".stage-" + secrets.token_hex(12)
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
    try:
        with os.fdopen(out, "wb") as target:
            shutil.copyfileobj(stream, target)
            target.flush()
            os.fsync(target.fileno())
        with os.fdopen(os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb") as check:
            if hashlib.file_digest(check, "sha256").hexdigest() != digest:
                raise ValueError("incorrect guest artifact: " + name)
        try:
            old = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(old, "rb") as check:
                st = os.fstat(check.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ValueError("unsafe cached guest file")
                if stat.S_IMODE(st.st_mode) == mode and hashlib.file_digest(check, "sha256").hexdigest() == digest:
                    return
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass


def held(fd, name):
    """The digest of a regular file in this directory, or None."""
    try:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(file, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        return hashlib.file_digest(stream, "sha256").hexdigest()


def supervised(lease):
    """True while a guest supervisor of this lease listens. It read this lease's kit and router when it started."""
    import socket

    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(5)
        try:
            # The descriptor keeps the path short and bound to the checked directory.
            probe.connect(f"/proc/self/fd/{lease}/guest.sock")
        except BlockingIOError:
            return True  # Its queue is full: it works on another request.
        except (FileNotFoundError, ConnectionRefusedError):
            return False
        return True


def stage(handle, public, payload, net, known, *, report_kit=False):
    """`known`: the whole kits that the bridge accepts under a guest that runs (compute_guest.kit_digest).

    The bridge adds `in/NAME` to the payload for an input that the image has in an older version."""
    import io
    from contextlib import ExitStack, closing

    if not re.fullmatch("env-[0-9a-f]{32}", handle) or net not in {"passt", "podnet"}:
        raise ValueError("invalid guest lease")
    if not re.fullmatch("ssh-ed25519 [A-Za-z0-9+/]{68}", public):
        raise ValueError("invalid lease public key")

    payload = dict(payload)
    newer = {name[3:]: payload.pop(name) for name in tuple(payload) if name.startswith("in/")}
    if newer.keys() - {"setup.sh", "kit.pin"}:
        raise ValueError("invalid guest input name")

    with ExitStack() as stack:

        def own(fd):
            stack.callback(os.close, fd)
            return fd

        workspace = own(os.open("/workspace", os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW))
        baked = own(directory(workspace, "compute-guest-in"))
        lease = own(directory(workspace, handle, True))
        kit = own(directory(lease, "kit", True))
        inbox = own(directory(lease, "in", True))

        def source(name):
            f = os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=baked), "rb")
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022:
                f.close()
                raise ValueError("invalid baked artifact")
            return closing(f)

        # A running guest keeps the kit and the inputs it started with: its supervisor reads both again at each check,
        # and a newer half would fail it. The next start takes the new ones. Nothing is written under a guest whose kit
        # this bridge does not know: a later version can have started it.
        running = supervised(lease)
        if running:
            whole = json.dumps({name: held(kit, name) for name in payload}, sort_keys=True)
            digest_on_disk = hashlib.sha256(whole.encode()).hexdigest()
            if digest_on_disk not in known:
                raise UnknownKit(
                    "This version of dot_bridge does not know the kit of the running guest: another version started "
                    "it, or a file changed. Nothing was changed. Use that version, or shut the guest down first"
                )
        pins = {}
        digests = {}
        for name, data in () if running else payload.items():
            if not re.fullmatch("[a-z][a-z0-9_.-]{0,40}", name):
                raise ValueError("invalid guest kit filename")
            digest = hashlib.sha256(data).hexdigest()
            put(kit, name, io.BytesIO(data), digest, 0o700)
            if report_kit:
                digests[name] = digest
            if name == "pins.env":
                pins = dict(
                    line.split()[0].split("=", 1)
                    for line in data.decode().splitlines()
                    if line and not line.startswith("#")
                )
        files = {
            "setup.sh": "SETUP_SH",
            "kit.pin": "KIT_PIN",
            "resize2fs": "RESIZE2FS",
            "debugfs": "DEBUGFS",
            "e2fsck": "E2FSCK",
        }
        if net == "podnet":
            files["podnet"] = "PODNET"
        try:
            fetched = own(directory(lease, "fetched"))  # release_cache.fetch_missing puts a file there by its digest.
        except FileNotFoundError:
            fetched = None
        for name, key in () if running else files.items():
            if name == "podnet":  # Always the current one, whatever the snapshot was baked with.
                digest = pins["PIN_PODNET"]
                if held(inbox, name) == digest:
                    continue
                if fetched is not None and held(fetched, digest) == digest:
                    with os.fdopen(os.open(digest, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fetched), "rb") as stream:
                        put(inbox, name, stream, digest, 0o700)
                    continue
            if name in newer:
                put(inbox, name, io.BytesIO(newer[name]), pins["PIN_" + key], 0o700)
                continue
            try:
                with source(name) as stream:
                    digest = pins["PIN_" + key]
                    if key in {"SETUP_SH", "KIT_PIN"}:
                        accepted = {digest, pins.get("PIN_" + key + "_PREVIOUS")}
                        accepted.update(v for k, v in pins.items() if k.startswith("PIN_" + key + "_PACKAGED_"))
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                        if actual not in accepted:
                            raise ValueError("incorrect guest artifact: " + name)
                        digest = actual
                        stream.seek(0)
                    put(inbox, name, stream, digest, 0o700)
            except FileNotFoundError:
                if name != "podnet":
                    raise
        with source("proxy-ca.sha256") as stream:
            fingerprint = stream.read(128).decode("ascii").strip()
        if not re.fullmatch("[a-f0-9]{64}", fingerprint):
            raise ValueError("invalid baked CA fingerprint")
        with source("proxy-ca.pem") as stream:
            cert = stream.read(2**20 + 1)
            if not cert or len(cert) > 2**20:
                raise ValueError("invalid baked CA size")
            put(inbox, "proxy-ca.pem", io.BytesIO(cert), hashlib.sha256(cert).hexdigest(), 0o600)
        data = (public + "\n").encode()
        put(inbox, "authorized_keys", io.BytesIO(data), hashlib.sha256(data).hexdigest(), 0o600)
        if report_kit:
            if not running:
                digest_on_disk = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()
            return f"{fingerprint} {digest_on_disk}"
        return fingerprint


if __name__ == "__main__":
    try:
        print(
            stage(
                sys.argv[1],
                sys.argv[2],
                received(sys.argv[3]),
                sys.argv[4],
                json.loads(sys.argv[5]),
                report_kit="--report-kit" in sys.argv[6:],
            )
        )
    except UnknownKit as exc:
        print(exc, file=sys.stderr)
        sys.exit(76)  # compute_guest.KIT_CHANGED_EXIT
