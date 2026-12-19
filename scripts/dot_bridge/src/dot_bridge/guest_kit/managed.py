"""Repair bridge-managed tailnet files inside the enrolled guest."""

import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path


def checked(path):
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("invalid managed directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
            raise ValueError("invalid managed file")
        return stream.read(), info


def put(path, expected, mode):
    try:
        data, info = checked(path)
        if data == expected and stat.S_IMODE(info.st_mode) == mode and info.st_uid == os.getuid():
            return
    except FileNotFoundError:
        pass
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("invalid managed directory")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write(expected)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    data, info = checked(path)
    if data != expected or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise ValueError("managed file did not settle")


def reconcile(home, receipts, helper, native_ids, stock):
    prefix, cache = home / ".dtn", home / ".dtn-k"
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.resolve(strict=True) != cache or cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077:
        raise ValueError("invalid managed cache")
    files = [("environment.sh", 0o600)]
    if not native_ids:
        files.append(("ssh-user-bin/id", 0o700))
    result = {}
    for rel, mode in files:
        path = prefix / rel
        backup = cache / ("managed-" + path.name)
        if rel in receipts:
            digest = receipts[rel]
            for source in (backup, path):
                try:
                    data, _ = checked(source)
                except FileNotFoundError:
                    continue
                if hashlib.sha256(data).hexdigest() == digest:
                    break
            else:
                raise ValueError("managed file and recovery copy changed")
        elif rel == "ssh-user-bin/id":
            data = f"#!/bin/sh\nDTN_USER='agent'\nDTN_UID='{os.getuid()}'\n".encode() + helper
            path.parent.mkdir(mode=0o700, exist_ok=True)
        else:
            data, _ = checked(path)
            if not data.strip() or bytes([0]) in data:
                raise ValueError("installer produced an empty or invalid environment")
            knob = b"export TS_DEBUG_DERP_WS_CLIENT=true"
            if stock and knob not in data.splitlines():
                data = data.rstrip(b"\n") + b"\n" + knob + b"\n"
        put(backup, data, 0o600)
        put(path, data, mode)
        result[rel] = hashlib.sha256(data).hexdigest()
    return result


if __name__ == "__main__":
    cfg = json.load(sys.stdin)
    print(json.dumps(reconcile(Path.home(), cfg["files"], cfg["helper"].encode(), cfg["native_ids"], cfg["stock"])))
