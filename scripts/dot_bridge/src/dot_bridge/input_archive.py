# SPDX-License-Identifier: 0BSD
"""Managed input archive. A hashed length table and raw bytes, no extraction of archive paths."""

import hashlib
import json
import secrets

from .cloud_env import EnvService
from .errors import BridgeError
from .input_files import MANAGED_ROOT, READY_MARKER

SMALL_BYTES = 4 * 1024 * 1024

# Run in the verified workspace. Authenticate the complete index before touching
# any destination. Pin each parent by fd and never open an existing leaf for write.
_UNPACK = r"""
import hashlib, json, os, secrets, stat, sys
def digest(data):
    return hashlib.sha256(data).hexdigest()

def install(name, data, expected):
    parts = name.split('/')
    if any(p in ('', '.', '..') or '\\' in p for p in parts) or parts[0].casefold() == sys.argv[3]:
        raise ValueError()
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open('.', flags)
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, dir_fd=parent)
            except FileExistsError:
                pass
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        leaf = parts[-1]
        try:
            st = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError()
        temp = '.stage-' + secrets.token_hex(16)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
            with os.fdopen(os.open(temp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent), 'rb') as check:
                if digest(check.read()) != expected:
                    raise ValueError()
            os.replace(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass
    finally:
        os.close(parent)

index = -1
try:
    with os.fdopen(os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW), 'rb') as archive:
        os.unlink(sys.argv[1])
        header = archive.readline()
        if digest(header) != sys.argv[2]:
            raise ValueError()
        for index, (name, size, expected) in enumerate(json.loads(header)):
            data = archive.read(size)
            if len(data) != size or digest(data) != expected:
                raise ValueError()
            install(name, data, expected)
        if archive.read(1):
            raise ValueError()
except (ValueError, OSError):
    print(index)
    sys.exit(1)
print("verified")
"""


class InputService(EnvService):
    """Recover inside stage_write so each file has one deadline and one verification."""

    def __init__(self, asb, remaining=None):
        super().__init__(asb)
        self.remaining = remaining

    def _unary(self, method, request, *, timeout):
        from .input_staging import _current

        if upload := _current.get():
            timeout = min(timeout, upload.check_deadline())
        if self.remaining is not None:
            timeout = self.remaining(timeout)
        return super()._unary(method, request, timeout=timeout)

    def _write(self, env_id, path, data, timeout):
        if path == f"{MANAGED_ROOT}/{READY_MARKER}":
            return super()._write(env_id, path, data, timeout)

        from .env_access import upload_file
        from .input_staging import _current

        upload = _current.get()
        private = upload is not None and path == upload.archive_path
        upload_file(self, env_id, path, data, super()._write, timeout, private=private)


def upload_archive(service, target, files, remaining, upload):
    """Return files still requiring individual transfers. Never retry an ambiguous unpack."""
    small = [f for f in files if len(f.data) <= SMALL_BYTES]
    if len(small) < 3:
        return files
    from .input_staging import staging_step

    header = (json.dumps([(f.path, len(f.data), f.sha256) for f in small]) + "\n").encode()
    path = f"{MANAGED_ROOT}/.stage-{secrets.token_hex(16)}"
    data = header + b"".join(f.data for f in small)
    upload.archive_path = path
    upload.staging.route = "archive"
    try:
        service.write_file(target, path, data, timeout=remaining(30))
    except BridgeError as exc:
        if (
            upload.step[0] != "archive upload"
            or getattr(exc, "still_running", False)
            or exc.details.get("write_access_lost")
            or exc.code in ("cancelled", "environment_unverified")
        ):
            raise
        upload.check_deadline()
        upload.staging.route = "per_file_fallback"
        return files
    finally:
        upload.archive_path = None
    budget = staging_step("archive verification", remaining(30))
    # The fallback is safe only when the command has definitely not installed anything.
    command = 'command -v python3 >/dev/null || { rm -f -- "$1"; exit 127; }; exec python3 -I -c "$0" "$@"'
    result = service.execute(
        target,
        ["sh", "-c", command, _UNPACK, path, hashlib.sha256(header).hexdigest(), READY_MARKER],
        cwd=MANAGED_ROOT,
        timeout_ms=max(1, int(budget * 1000)),
        rpc_timeout=budget,
    )
    upload.check_deadline()
    if result["exit_code"] in (126, 127):
        upload.staging.route = "per_file_fallback"
        return files
    if result["exit_code"] != 0 or result["stdout"].strip() != "verified":
        index = result["stdout"].strip()
        if index.isdecimal() and len(index) <= 2 and int(index) < len(small):
            upload.failed_path = small[int(index)].path
        raise BridgeError("Input archive verification failed.", code="input_upload_failed")
    with upload.progress_lock:
        upload.verified += len(small)
        upload.verified_bytes += len(data) - len(header)
        upload.written += len(small)
    large = [f for f in files if len(f.data) > SMALL_BYTES]
    if large:
        upload.staging.route = "archive+per_file"
    return large
