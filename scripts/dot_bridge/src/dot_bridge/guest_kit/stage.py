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


def stage(handle, public, payload, net):
    import io
    from contextlib import ExitStack, closing

    if not re.fullmatch("env-[0-9a-f]{32}", handle) or net not in {"passt", "podnet"}:
        raise ValueError("invalid guest lease")
    if not re.fullmatch("ssh-ed25519 [A-Za-z0-9+/]{68}", public):
        raise ValueError("invalid lease public key")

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

        pins = {}
        for name, encoded in payload.items():
            if not re.fullmatch("[a-z][a-z0-9_.-]{0,40}", name):
                raise ValueError("invalid guest kit filename")
            data = base64.b64decode(encoded, validate=True)
            put(kit, name, io.BytesIO(data), hashlib.sha256(data).hexdigest(), 0o700)
            if name == "pins.env":
                pins = dict(
                    line.split("=", 1) for line in data.decode().splitlines() if line and not line.startswith("#")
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
        for name, key in files.items():
            try:
                with source(name) as stream:
                    digest = pins["PIN_" + key]
                    if key in {"SETUP_SH", "KIT_PIN"}:
                        accepted = {digest, pins.get("PIN_" + key + "_PREVIOUS")}
                        if key == "SETUP_SH":
                            accepted.update(pins.get("PIN_SETUP_SH_PACKAGED_" + v) for v in ("V1", "V2"))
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
        return fingerprint


if __name__ == "__main__":
    print(stage(sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]))
