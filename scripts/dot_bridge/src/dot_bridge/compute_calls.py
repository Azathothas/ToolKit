# SPDX-License-Identifier: 0BSD
"""Callable compute entry points for callers without a terminal (the MCP compute tools).

Each function goes through the same code as its CLI command: `compute up` (compute_admission.launch),
`compute list` (owned_compute.inventory), `compute status` (compute_lifecycle.command), `compute ssh LEASE -- CMD`
(compute_admission.connect) and `compute down` (compute_lifecycle.down). They keep the CLI's admission checks,
evidence, error classification and refusals, and return the CLI's compute/1 report with its exit code.

`run`, `push` and `pull` run the one OpenSSH process that `compute ssh` would start through `Capture` instead of
handing it the terminal: stdin is the upload payload or nothing (never the caller's own stdin), both outputs are
drained as they arrive and kept only up to a cap, and downloads stream into a staged file. Files move through that
process; `push` and `pull` hash the bytes on both sides with sha256. OpenSSH diagnostics are reduced to one redacted
line before they leave this module.
"""

import base64
import hashlib
import os
import re
import secrets
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

from .windows_console import NO_WINDOW
from . import ssh_family
from . import compute_keys, compute_lifecycle
from .compute_maintenance import ensure_for_leases
from .env_access import DEFAULT_OUTPUT_CAP, DEFAULT_TIMEOUT_MS, MAX_OUTPUT_CAP, MAX_TIMEOUT_MS, PARTIAL_SUFFIX
from .errors import BridgeError, ValidationError
from .profile_paths import creation_mode
from .fileio import atomic_replace
from .upstream import current_deadline, request_deadline

# Files travel through one SSH process in chunks; the bridge limit bounds each transfer.
MAX_TRANSFER_BYTES = 256 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
STDERR_CAP = 64 * 1024
SSH_FAILED = 255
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


def redact_addresses(text):
    """The compute line's one address formatter (compute_errors), shared with stderr_detail."""
    from .compute_errors import redact_addresses as redact

    return redact(text)


def scrub(text):
    """One bounded line of diagnostic text for MCP: secrets and private addresses redacted."""
    from .compute_errors import said

    return redact_addresses(" ".join(said(text or "").split()))[:400]


def transport_detail(raw):
    """OpenSSH's own diagnostics (exit 255 and transfer failures): one redacted line, never the raw stream."""
    from .compute_errors import stderr_detail

    return scrub(stderr_detail(raw, child=True))


def _check_windows_command(argv):
    from .errors import CommandTooLong

    if len(subprocess.list2cmdline(argv).encode("utf-16-le")) >= 32767 * 2:
        raise CommandTooLong("The SSH command exceeds the Windows command line limit. Upload a script and start it.")


@contextmanager
def _spawn(argv, env, stdin):
    pipes = dict(stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name == "nt":
        _check_windows_command(argv)
        pipes["creationflags"] = NO_WINDOW
    with ssh_family.open_ssh(argv, launch=subprocess, env=compute_keys.own_pipes(env), **pipes) as proc:
        yield proc, lambda: ssh_family.stop(proc)


class _Drain(threading.Thread):
    """Read one output stream to its end, keeping at most `cap` bytes, or handing each chunk to `sink`."""

    def __init__(self, stream, cap, sink=None, on_error=None):
        super().__init__(daemon=True)
        self.stream, self.cap, self.sink, self.on_error = stream, cap, sink, on_error
        self.data, self.total, self.error = bytearray(), 0, None

    def run(self):
        try:
            while chunk := self.stream.read1(CHUNK_BYTES):
                self.total += len(chunk)
                if self.sink is not None and self.error is None:
                    try:
                        self.sink(chunk)
                    except Exception as exc:  # noqa: BLE001 - reported by the caller after the process ends
                        self.error = exc
                        if self.on_error:
                            self.on_error()
                elif len(self.data) < self.cap:
                    self.data += chunk[: self.cap - len(self.data)]
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.stream.close()
            except OSError:
                pass


class Capture:
    """Run one OpenSSH process for a caller without a terminal, with bounded memory and a deadline."""

    def __init__(self, timeout_s, *, stdout_cap=STDERR_CAP, stderr_cap=STDERR_CAP, source=None, sink=None):
        self.timeout_s, self.stdout_cap, self.stderr_cap = timeout_s, stdout_cap, stderr_cap
        self.source, self.sink = source, sink
        self.deadline = None

    def remaining(self):
        return self.timeout_s if self.deadline is None else max(0, self.deadline - time.monotonic())

    def check_deadline(self):
        if self.deadline is not None and not self.remaining():
            raise BridgeError(
                f"SSH setup exceeded {self.timeout_s:g} s. Nothing sent. Increase timeout_ms.",
                code="timeout",
            )

    def __call__(self, argv, env):
        stdin = subprocess.PIPE if self.source is not None else subprocess.DEVNULL
        self.check_deadline()
        with _spawn(argv, env, stdin) as (proc, kill):
            return self._collect(argv, proc, kill)

    def _collect(self, argv, proc, kill):
        fired = threading.Event()

        def expire():
            fired.set()
            kill()

        timer = threading.Timer(self.remaining(), expire)
        timer.daemon = True
        out = _Drain(proc.stdout, self.stdout_cap, self.sink, on_error=kill)
        err = _Drain(proc.stderr, self.stderr_cap)
        timer.start()
        out.start()
        err.start()
        try:
            if self.source is not None:
                try:
                    for chunk in self.source():
                        proc.stdin.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                    pass  # The guest stopped reading; its exit code says why.
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            out.join()
            err.join()
            proc.wait()
        finally:
            timer.cancel()
            timer.join()
        if fired.is_set():
            raise subprocess.TimeoutExpired(argv, self.timeout_s)
        return SimpleNamespace(
            returncode=proc.returncode,
            stdout=bytes(out.data),
            stderr=bytes(err.data),
            stdout_bytes=out.total,
            stderr_bytes=err.total,
            sink_error=out.error,
        )


def _args(lease, route, **fields):
    if route not in ROUTES:
        raise ValidationError(f"route must be one of {', '.join(ROUTES)}.")
    return SimpleNamespace(handle=lease, route=route, as_json=False, ssh_target="guest", compute_action="ssh", **fields)


def _timeout_s(timeout_ms, default_ms=DEFAULT_TIMEOUT_MS):
    value = default_ms if timeout_ms is None else timeout_ms
    if type(value) is not int or not 1000 <= value <= MAX_TIMEOUT_MS:
        raise ValidationError(f"timeout_ms must be an integer from 1000 to {MAX_TIMEOUT_MS}.")
    return value / 1000


LEASE_BUSY_ATTEMPTS = 4
LEASE_BUSY_WAIT_S = 5


def _connect(manager, lease, argv, route, capture):
    """`compute ssh LEASE -- ARGV` through `capture`: (report, code, finished process or None, handle)."""
    if (until := current_deadline()) is not None:
        # The mux and its stock SSH fallback share the budget that started before admission.
        capture.deadline = min(until, time.monotonic() + capture.timeout_s, capture.deadline or until)
    ensure_for_leases(manager)
    from .compute_admission import connect
    from .compute_session import resolve_handle

    for attempt in range(LEASE_BUSY_ATTEMPTS):
        args = _args(lease, route, remote_command=list(argv))
        args.capture = capture
        report, code = connect(manager, args)
        completed = getattr(args, "completed", None)
        # The lease maintenance timer briefly holds the lease lock; nothing ran yet, so retry (CMP-19).
        if completed is not None or report is None or report.get("reason") not in ("Timeout", "lease_busy"):
            break
        if attempt + 1 < LEASE_BUSY_ATTEMPTS:
            delay = LEASE_BUSY_WAIT_S
            if (until := current_deadline()) is not None:
                remaining = until - time.monotonic()
                if remaining <= delay:
                    break
            time.sleep(delay)
    if completed is None and report is not None and report.get("reason") in ("Timeout", "lease_busy"):
        detail = report.get("detail") if report["reason"] == "lease_busy" else None
        report.update(
            reason="lease_busy",
            detail=detail or "The lease maintenance timer is working on this lease. Retry shortly.",
            error_class="transient",
            retry_after_s=15,
        )
    if report is not None and report.get("reason") == "TimeoutExpired":
        # connect reports any failure as a refusal; a deadline is the caller's own timeout, not admission.
        report.update(
            reason="timeout", detail=f"The command ran longer than {capture.timeout_s:g} s; its SSH process ended."
        )
    # connect resolved the same name before it started the process, so this cannot refuse.
    handle = resolve_handle(manager, lease) if completed is not None else None
    return report, code, completed, handle


def _failure(proc, message, code="env_command_failed"):
    detail = transport_detail(proc.stderr)
    return BridgeError(
        f"{message} (exit {proc.returncode})." + (f" {detail}" if detail else ""),
        code=code,
        details={"exit_code": proc.returncode, **({"transport_detail": detail} if detail else {})},
    )


def up(manager, **options):
    """`compute up` with the CLI's defaults for every option left out."""
    from .compute_admission import launch

    fields = dict(
        resume=None,
        session_bound=False,
        profile_routing=False,
        config_name=None,
        name=None,
        net=None,
        via=None,
        no_fallback=False,
        size=None,
        ram_percent=None,
        persistent_tailnet=None,
        plain=False,
        ttl="2h",
        keep=None,
        output=None,
        route="auto",
        group=None,
        group_by=None,
    )
    unknown = set(options) - set(fields)
    if unknown:
        raise ValidationError(f"Unknown compute up options {sorted(unknown)}.")
    fields.update({k: v for k, v in options.items() if v is not None})
    return launch(manager, SimpleNamespace(**fields))


def inventory(manager, *, offline=False):
    """`compute list`: the report and its exit code."""
    from .owned_compute import inventory as listing

    report = listing(manager.home, manager.backend, manager.asb, offline=offline)
    return report, int(bool(report["errors"]))


def status(manager, lease):
    return compute_lifecycle.command(manager, "status", lease)


def down(manager, lease, progress, *, yes=False, skip_copy=False, show_copy_destinations=True):
    """`compute down LEASE [--yes]`: work that only exists on the machine refuses the stop without `yes`."""
    from .compute_unsaved import guard

    seen = {}  # The look takes up to a minute. Only the lease that it was about ends.
    with ExitStack() as until_end:
        options = {"skip_copy": True} if skip_copy else {}
        refused = guard(
            manager,
            lease,
            yes=yes,
            say=progress,
            seen=seen,
            until_end=until_end,
            show_copy_destinations=show_copy_destinations,
            **options,
        )
        if refused:
            return refused
        worker = seen.get("handle") or lease
        if skip_copy:
            from .compute_replace import only_copy
            from .compute_unsaved import UNSAVED, refusal

            if text := only_copy(manager, worker):
                return refusal(manager, None, worker, UNSAVED, text, "list")
        return compute_lifecycle.down(manager, worker, progress, **options)


def extend(manager, lease, ttl):
    """`compute extend LEASE --ttl D`: the verified grant, or a short grant as a degraded report with exit 1."""
    ensure_for_leases(manager)
    return compute_lifecycle.compute_extend(manager, lease, ttl)


def keep(manager, lease, until):
    """`compute keep LEASE`: `until` is a duration (48h), an ISO 8601 time, `on` (no end) or `off`."""
    if until == "off":
        return compute_lifecycle.keep(manager, lease, off=True)
    if until == "on":
        return compute_lifecycle.keep(manager, lease)
    if re.fullmatch(r"[1-9][0-9]{0,8}[smhd]?", until):
        return compute_lifecycle.keep(manager, lease, duration=until)
    return compute_lifecycle.keep(manager, lease, until=until)


def grow(manager, lease, size):
    """`compute grow LEASE SIZE`: a larger disk for a guest while it runs."""
    from .compute_grow import grow as grow_disk

    ensure_for_leases(manager)
    return grow_disk(manager, lease, size)


def checkpoint(manager, lease):
    """`compute checkpoint LEASE`: copy the declared outputs to the profile, verified by sha256."""
    return compute_lifecycle.command(manager, "checkpoint", lease)


def reap(manager, lease=None, *, dry_run=False, visible=None):
    """`compute reap [LEASE] [--dry-run]`: reconcile pending cleanup for one lease, or every pending lease."""
    return compute_lifecycle.command(manager, "reap", lease, dry_run=dry_run, visible=visible)


def run(
    manager,
    lease,
    argv,
    *,
    route="auto",
    timeout_ms=None,
    output_bytes_cap=None,
    preserve_bytes=False,
    job_start=None,
    stdin_bytes=None,
):
    """`compute ssh LEASE -- ARGV`: exit code, stdout and stderr (capped), or the CLI's refusal report."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValidationError("argv must be a non-empty list of strings.")
    cap = DEFAULT_OUTPUT_CAP if output_bytes_cap is None else output_bytes_cap
    if type(cap) is not int or not 1 <= cap <= MAX_OUTPUT_CAP:
        raise ValidationError(f"output_bytes_cap must be an integer from 1 to {MAX_OUTPUT_CAP}.")
    started = time.monotonic()
    capture = Capture(_timeout_s(timeout_ms), stdout_cap=cap, stderr_cap=cap)
    if stdin_bytes is not None:
        if len(stdin_bytes) > MAX_TRANSFER_BYTES:
            raise BridgeError("The job input exceeds the transfer limit.", code="payload_too_large")
        capture.source = lambda: (
            memoryview(stdin_bytes)[i : i + CHUNK_BYTES] for i in range(0, len(stdin_bytes), CHUNK_BYTES)
        )
    capture.job_start = job_start
    with request_deadline(started + capture.timeout_s) if timeout_ms is not None else nullcontext():
        report, code, proc, handle = _connect(manager, lease, argv, route, capture)
    if proc is None:
        return report, code
    out = dict(
        handle=handle,
        exit_code=proc.returncode,
        stdout_truncated=proc.stdout_bytes > cap,
        stderr_truncated=proc.stderr_bytes > cap,
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    if getattr(capture, "ssh_note", None):
        out["note"] = capture.ssh_note
    failed = proc.returncode == SSH_FAILED and not getattr(proc, "remote_exit", False)
    for stream in ("stdout", "stderr"):
        if stream == "stderr" and failed:
            continue
        data = getattr(proc, stream)
        try:
            out[stream] = data.decode("utf-8", errors="strict" if preserve_bytes else "replace")
        except UnicodeDecodeError:
            out[stream] = base64.b64encode(data).decode("ascii")
            out[stream + "_encoding"] = "base64"
    if failed:
        # Exit 255 is OpenSSH's own failure in practice: its stderr is a transport diagnostic, not command output.
        out.update(
            stderr=transport_detail(proc.stderr),
            stderr_truncated=False,
            transport_failure=True,
            note="OpenSSH reported a transport failure. Check compute_status before retrying.",
        )
    return out, 0


def _local_mode(path):
    # A new remote file takes the local permission bits (the executable bit on scripts).
    # Windows has none worth carrying.
    return format(path.stat().st_mode & 0o777, "o") if os.name != "nt" else ""


def _file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def push(manager, lease, local, remote, *, route="auto", timeout_ms=None):
    """Upload one local file to the lease through `compute ssh`; both sides check its sha256."""
    path = Path(local)
    size = path.stat().st_size
    if size > MAX_TRANSFER_BYTES:
        raise BridgeError(
            f"Bridge limit: at most {MAX_TRANSFER_BYTES // (1024 * 1024)} MiB per compute_push.",
            code="payload_too_large",
        )
    if not isinstance(remote, str) or not remote or "\x00" in remote:
        raise ValidationError("remote must be a non-empty path.")
    from .compute_session import require_no_platform_state

    # Never write the container's platform state, whatever the lease mode.
    require_no_platform_state(remote)
    digest = _file_digest(path)

    def source():
        sent = 0
        with open(path, "rb") as fh:
            while chunk := fh.read(CHUNK_BYTES):
                sent += len(chunk)
                if sent > MAX_TRANSFER_BYTES:
                    return  # The file grew while sending; the guest's hash check refuses it.
                yield chunk

    default_ms = min(MAX_TIMEOUT_MS, 120_000 + size // 256)
    argv = ["sh", "-c", PUSH_PROGRAM, "_", remote, digest, _local_mode(path)]
    started = time.monotonic()
    capture = Capture(_timeout_s(timeout_ms, default_ms), source=source)
    capture.activity = "upload"
    with request_deadline(started + capture.timeout_s) if timeout_ms is not None else nullcontext():
        report, code, proc, handle = _connect(manager, lease, argv, route, capture)
    if proc is None:
        return report, code
    match = _RECEIPT.search(proc.stdout)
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
        raise _failure(proc, "compute_push failed in the lease")
    return dict(
        handle=handle,
        path=remote,
        bytes=size,
        sha256=digest,
        local_sha256=digest,
        remote_sha256=remote_digest,
        verified=True,
        duration_ms=round((time.monotonic() - started) * 1000),
    ), 0


class _Staged:
    """A private, uniquely named sibling of the destination that receives a download as it arrives."""

    def __init__(self, dest):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(16):
            self.path = dest.with_name(f".{dest.name}.{secrets.token_hex(6)}{PARTIAL_SUFFIX}")
            try:
                self.fh = os.fdopen(os.open(str(self.path), flags, creation_mode(dest, 0o666)), "wb")
                break
            except FileExistsError:
                continue
        else:
            raise BridgeError("Could not create a private temporary file beside the destination.", code="local_io")
        self.digest, self.bytes = hashlib.sha256(), 0

    def write(self, chunk):
        self.bytes += len(chunk)
        if self.bytes > MAX_TRANSFER_BYTES:
            raise OverflowError("download exceeds the bridge limit")
        self.digest.update(chunk)
        self.fh.write(chunk)

    def close(self):
        if not self.fh.closed:
            self.fh.flush()
            os.fsync(self.fh.fileno())
            self.fh.close()

    def publish(self, dest, force):
        """Publish like env pull: an atomic replace with force, else a hard link that refuses an existing file."""
        self.close()
        if force:
            atomic_replace(self.path, dest)
            return
        try:
            os.link(self.path, dest)
        except FileExistsError:
            raise ValidationError(f"{dest.name} exists; pass force=true to replace it.") from None
        except OSError:
            # No hard links on this filesystem: the narrow check-then-rename window is all that is left.
            if os.path.lexists(dest):
                raise ValidationError(f"{dest.name} exists; pass force=true to replace it.") from None
            atomic_replace(self.path, dest)

    def discard(self):
        try:
            self.fh.close()
        except OSError:
            pass
        try:
            if os.path.lexists(self.path):
                os.unlink(self.path)
        except OSError:
            pass


def pull(manager, lease, remote, local, *, force=False, route="auto", timeout_ms=None):
    """Download one file from the lease through `compute ssh`; both sides check its sha256."""
    if not isinstance(remote, str) or not remote or "\x00" in remote:
        raise ValidationError("remote must be a non-empty path.")
    dest = Path(local)
    if dest.exists() and not force:
        raise ValidationError(f"{dest.name} exists; pass force=true to replace it.")
    argv = ["sh", "-c", PULL_PROGRAM, "_", remote, str(MAX_TRANSFER_BYTES)]
    started = time.monotonic()
    staged = _Staged(dest)
    try:
        capture = Capture(_timeout_s(timeout_ms, MAX_TIMEOUT_MS), sink=staged.write)
        with request_deadline(started + capture.timeout_s) if timeout_ms is not None else nullcontext():
            report, code, proc, handle = _connect(manager, lease, argv, route, capture)
        if proc is None:
            return report, code
        if isinstance(proc.sink_error, OverflowError) or proc.returncode == EXIT_TOO_LARGE:
            raise BridgeError(
                f"Bridge limit: at most {MAX_TRANSFER_BYTES // (1024 * 1024)} MiB per compute_pull.",
                code="payload_too_large",
            )
        if proc.sink_error is not None:
            raise BridgeError("Could not write the download beside the destination.", code="local_io")
        if proc.returncode == EXIT_NOT_A_FILE:
            raise BridgeError("The remote path is not a regular file.", code="file_not_found")
        if proc.returncode != 0:
            raise _failure(proc, "compute_pull failed in the lease")
        match = _RECEIPT.search(proc.stderr)
        if not match or match.group(2) is None:
            raise BridgeError("The lease sent no sha256 receipt for the file.", code="env_bad_response")
        remote_digest, size = match.group(1).decode(), int(match.group(2))
        digest = staged.digest.hexdigest()
        # Count what arrived; a declared size or hash is never trusted on its own.
        if staged.bytes != size or digest != remote_digest:
            raise BridgeError(
                "Download integrity check failed (size or sha256 mismatch); nothing was written.",
                code="env_integrity",
                details={"local_sha256": digest, "remote_sha256": remote_digest},
            )
        staged.publish(dest, force)
    finally:
        staged.discard()
    written = _file_digest(dest)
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
