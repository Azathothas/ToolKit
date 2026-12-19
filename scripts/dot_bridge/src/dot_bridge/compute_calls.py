# SPDX-License-Identifier: 0BSD
"""Callable compute entry points for callers without a terminal (the MCP compute tools).

Each function goes through the same code as its CLI command: `compute up` (compute_admission.launch),
`compute ls` (owned_compute.inventory), `compute status` (compute_lifecycle.command), `compute ssh LEASE -- CMD`
(compute_admission.connect) and `compute down` (compute_lifecycle.down). They keep the CLI's admission checks,
evidence, error classification and refusals, and return the CLI's compute/1 report with its exit code.
`run`, `push` and `pull` capture the one OpenSSH process that `compute ssh` would start instead of handing it the
terminal. Files move through that process: `push` and `pull` hash the bytes on both sides with sha256.
"""

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from . import compute_lifecycle
from .env_access import DEFAULT_OUTPUT_CAP, DEFAULT_TIMEOUT_MS, MAX_OUTPUT_CAP, MAX_TIMEOUT_MS, _write_local
from .errors import BridgeError, ValidationError

# Files travel in memory through one SSH process, so a transfer has a bridge limit.
MAX_TRANSFER_BYTES = 256 * 1024 * 1024
EXIT_SHA_MISMATCH = 86
EXIT_TARGET_IS_DIR = 87
EXIT_NOT_A_FILE = 88
EXIT_TOO_LARGE = 89
ROUTES = ("auto", "portal", "tailnet", "rendezvous")

# Staged next to the target, checked by sha256 in the guest, then renamed into place. Nothing is kept on a mismatch.
PUSH_PROGRAM = r"""set -eu
umask 077
dest=$1 want=$2 mode=$3
[ ! -d "$dest" ] || exit 87
mkdir -p -- "$(dirname -- "$dest")"
tmp=$(mktemp -- "$dest.dot_bridge-partial.XXXXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp"
got=$(sha256sum -- "$tmp" | cut -c1-64)
printf 'dot_bridge-sha256 %s\n' "$got"
[ "$got" = "$want" ] || exit 86
[ -z "$mode" ] || chmod -- "$mode" "$tmp"
mv -f -- "$tmp" "$dest"
trap - EXIT
"""

# The guest hashes the file and reports its size on stderr, then streams the bytes on stdout.
PULL_PROGRAM = r"""set -eu
src=$1 cap=$2
[ -f "$src" ] || exit 88
size=$(wc -c < "$src" | tr -d ' ')
[ "$size" -le "$cap" ] || exit 89
printf 'dot_bridge-sha256 %s %s\n' "$(sha256sum -- "$src" | cut -c1-64)" "$size" >&2
exec cat -- "$src"
"""
_RECEIPT = re.compile(rb"dot_bridge-sha256 ([0-9a-f]{64})(?: ([0-9]{1,20}))?\n")


def _args(lease, route, **fields):
    if route not in ROUTES:
        raise ValidationError(f"route must be one of {', '.join(ROUTES)}.")
    return SimpleNamespace(handle=lease, route=route, as_json=False, host=False, compute_action="ssh", **fields)


def _timeout_s(timeout_ms, default_ms=DEFAULT_TIMEOUT_MS):
    value = default_ms if timeout_ms is None else timeout_ms
    if type(value) is not int or not 1000 <= value <= MAX_TIMEOUT_MS:
        raise ValidationError(f"timeout_ms must be an integer from 1000 to {MAX_TIMEOUT_MS}.")
    return value / 1000


def _connect(manager, lease, argv, route, timeout_s, **options):
    """`compute ssh LEASE -- ARGV` with captured output: (report, code, completed process or None, handle)."""
    from .compute_admission import connect
    from .compute_session import resolve_handle

    args = _args(lease, route, remote_command=list(argv))
    args.capture = dict(capture_output=True, timeout=timeout_s, **options)
    report, code = connect(manager, args)
    completed = getattr(args, "completed", None)
    if report is not None and report.get("reason") == "TimeoutExpired":
        # connect reports any failure as a refusal; a deadline is the caller's own timeout, not admission.
        report.update(reason="timeout", detail=f"The command ran longer than {timeout_s:g} s; its SSH process ended.")
    # connect resolved the same name before it started the process, so this cannot refuse.
    handle = resolve_handle(manager, lease) if completed is not None else None
    return report, code, completed, handle


def _clip(data, cap):
    text = data[:cap].decode("utf-8", errors="replace")
    return text, len(data) > cap


def up(manager, **options):
    """`compute up` with the CLI's defaults for every option left out."""
    from .compute_admission import launch

    fields = dict(
        resume=None,
        config_name=None,
        name=None,
        net=None,
        size=None,
        ram_percent=None,
        persistent_tailnet=None,
        plain=False,
        ttl="2h",
        output=None,
        route="auto",
    )
    unknown = set(options) - set(fields)
    if unknown:
        raise ValidationError(f"Unknown compute up options {sorted(unknown)}.")
    fields.update({k: v for k, v in options.items() if v is not None})
    return launch(manager, SimpleNamespace(**fields))


def inventory(manager, *, offline=False):
    """`compute ls`: the report and its exit code."""
    from .owned_compute import inventory as listing

    report = listing(manager.home, manager.backend, manager.asb, offline=offline)
    return report, int(bool(report["errors"]))


def status(manager, lease):
    return compute_lifecycle.command(manager, "status", lease)


def down(manager, lease, progress):
    return compute_lifecycle.down(manager, lease, progress)


def extend(manager, lease, ttl):
    """`compute extend LEASE --ttl D`, or a typed refusal in a build without it."""
    # R4 hook: compute_lifecycle.compute_extend(manager, lease, ttl) -> (report, code) plugs in here once merged.
    built = getattr(compute_lifecycle, "compute_extend", None)
    if built is not None:
        return built(manager, lease, ttl)
    out = compute_lifecycle.result(manager.home, lease, state="refused", reason="compute_not_built")
    out.update(
        error_class="definitive_refusal",
        detail="compute extend is not built in this build. The lease keeps its lifetime; check compute_status.",
    )
    return out, 1


def run(manager, lease, argv, *, route="auto", timeout_ms=None, output_bytes_cap=None):
    """`compute ssh LEASE -- ARGV`: exit code, stdout and stderr (capped), or the CLI's refusal report."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValidationError("argv must be a non-empty list of strings.")
    cap = DEFAULT_OUTPUT_CAP if output_bytes_cap is None else output_bytes_cap
    if type(cap) is not int or not 1 <= cap <= MAX_OUTPUT_CAP:
        raise ValidationError(f"output_bytes_cap must be an integer from 1 to {MAX_OUTPUT_CAP}.")
    started = time.monotonic()
    report, code, proc, handle = _connect(manager, lease, argv, route, _timeout_s(timeout_ms))
    if proc is None:
        return report, code
    stdout, out_cut = _clip(proc.stdout or b"", cap)
    stderr, err_cut = _clip(proc.stderr or b"", cap)
    out = dict(
        handle=handle,
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=out_cut,
        stderr_truncated=err_cut,
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    if proc.returncode == 255:
        out["note"] = "Exit 255 can come from OpenSSH itself. Check stderr, then compute_status."
    return out, 0


def _local_mode(path):
    # A new remote file takes the local permission bits (the executable bit on scripts); Windows has none worth carrying.
    return format(path.stat().st_mode & 0o777, "o") if os.name != "nt" else ""


def push(manager, lease, local, remote, *, route="auto", timeout_ms=None):
    """Upload one local file to the lease through `compute ssh`; both sides check its sha256."""
    path = Path(local)
    data = path.read_bytes()
    if len(data) > MAX_TRANSFER_BYTES:
        raise BridgeError(
            f"Bridge limit: at most {MAX_TRANSFER_BYTES // (1024 * 1024)} MiB per compute_push.",
            code="payload_too_large",
        )
    if not isinstance(remote, str) or not remote or "\x00" in remote:
        raise ValidationError("remote must be a non-empty path.")
    from .compute_session import require_no_platform_state

    # Never write the container's platform state, whatever the lease mode.
    require_no_platform_state(remote)
    digest = hashlib.sha256(data).hexdigest()
    default_ms = min(MAX_TIMEOUT_MS, 120_000 + len(data) // 256)
    argv = ["sh", "-c", PUSH_PROGRAM, "_", remote, digest, _local_mode(path)]
    started = time.monotonic()
    report, code, proc, handle = _connect(manager, lease, argv, route, _timeout_s(timeout_ms, default_ms), input=data)
    if proc is None:
        return report, code
    match = _RECEIPT.search(proc.stdout or b"")
    remote_digest = match.group(1).decode() if match else None
    if proc.returncode == EXIT_TARGET_IS_DIR:
        raise BridgeError("The target is a directory; name a file path.", code="env_target_is_directory")
    if proc.returncode == EXIT_SHA_MISMATCH or (proc.returncode == 0 and remote_digest != digest):
        raise BridgeError(
            "Upload integrity check failed (sha256 mismatch); nothing was kept.",
            code="env_integrity",
            details={"local_sha256": digest, "remote_sha256": remote_digest},
        )
    if proc.returncode != 0:
        raise BridgeError(
            f"compute_push failed in the lease (exit {proc.returncode}).",
            code="env_command_failed",
            details={"exit_code": proc.returncode, "stderr": (proc.stderr or b"")[-400:].decode("utf-8", "replace")},
        )
    return dict(
        handle=handle,
        path=remote,
        bytes=len(data),
        sha256=digest,
        local_sha256=digest,
        remote_sha256=remote_digest,
        verified=True,
        duration_ms=round((time.monotonic() - started) * 1000),
    ), 0


def pull(manager, lease, remote, local, *, force=False, route="auto", timeout_ms=None):
    """Download one file from the lease through `compute ssh`; both sides check its sha256."""
    if not isinstance(remote, str) or not remote or "\x00" in remote:
        raise ValidationError("remote must be a non-empty path.")
    dest = Path(local)
    if dest.exists() and not force:
        raise ValidationError(f"{dest.name} exists; pass force=true to replace it.")
    argv = ["sh", "-c", PULL_PROGRAM, "_", remote, str(MAX_TRANSFER_BYTES)]
    started = time.monotonic()
    report, code, proc, handle = _connect(manager, lease, argv, route, _timeout_s(timeout_ms, MAX_TIMEOUT_MS))
    if proc is None:
        return report, code
    if proc.returncode == EXIT_NOT_A_FILE:
        raise BridgeError("The remote path is not a regular file.", code="file_not_found")
    if proc.returncode == EXIT_TOO_LARGE:
        raise BridgeError(
            f"Bridge limit: at most {MAX_TRANSFER_BYTES // (1024 * 1024)} MiB per compute_pull.",
            code="payload_too_large",
        )
    if proc.returncode != 0:
        raise BridgeError(
            f"compute_pull failed in the lease (exit {proc.returncode}).",
            code="env_command_failed",
            details={"exit_code": proc.returncode, "stderr": (proc.stderr or b"")[-400:].decode("utf-8", "replace")},
        )
    match = _RECEIPT.search(proc.stderr or b"")
    data = proc.stdout or b""
    if not match or match.group(2) is None:
        raise BridgeError("The lease sent no sha256 receipt for the file.", code="env_bad_response")
    remote_digest, size = match.group(1).decode(), int(match.group(2))
    digest = hashlib.sha256(data).hexdigest()
    # Count what arrived; a declared size or hash is never trusted on its own.
    if len(data) != size or digest != remote_digest:
        raise BridgeError(
            "Download integrity check failed (size or sha256 mismatch); nothing was written.",
            code="env_integrity",
            details={"local_sha256": digest, "remote_sha256": remote_digest},
        )
    _write_local(dest, data, force=force)
    written = hashlib.sha256(dest.read_bytes()).hexdigest()
    if written != remote_digest:
        raise BridgeError(
            "The written file differs from the verified download.",
            code="env_integrity",
            details={"local_sha256": written, "remote_sha256": remote_digest},
        )
    return dict(
        handle=handle,
        path=remote,
        bytes=size,
        sha256=remote_digest,
        local_sha256=written,
        remote_sha256=remote_digest,
        verified=True,
        duration_ms=round((time.monotonic() - started) * 1000),
    ), 0
