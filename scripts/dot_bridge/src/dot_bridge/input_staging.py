# SPDX-License-Identifier: 0BSD
"""Bound the managed file handoff independently of the model's turn timeout."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from contextvars import ContextVar

from .errors import BridgeError
from .upstream import request_deadline

# Only the upload thread observes these limits. Other EnvironmentService callers
# (including direct transfers to the same container) keep their own deadlines.
_current = ContextVar("input_staging", default=None)
CONNECT_S = 120
STEP_S = 30
TOTAL_S = 210
# One write may take 5 seconds and one more for each 256 KiB, within the limit of its step.
WRITE_S = 5
WRITE_BYTES_S = 256 * 1024


def staging_step(phase: str, timeout: float) -> float:
    upload = _current.get()
    if upload is None:
        return timeout
    upload.check_deadline()
    if phase == "file":
        upload.written += 1
        phase = f"file {upload.written}/{upload.count}"
    if phase != upload.step[0]:
        upload.record_step()
        upload.step = (phase, time.monotonic(), STEP_S)
    return min(timeout, upload.check_deadline())


def staging_target(env_id, timeout):
    """The uploader reaches status only after checking the target against the account's computers."""
    upload = _current.get()
    if upload is None:
        return timeout
    # WorkerPool._managed_target has already committed the generation-bound target.
    if upload.target is None:
        upload.target = env_id
    elif upload.target != env_id:
        raise BridgeError("Input staging target changed.", code="environment_unverified")
    return min(timeout, upload.check_deadline())


def stage_write(write, env_id, path, data, timeout):
    """Invalidate a prior generation before the first replacement, and publish the manifest last."""
    upload = _current.get()
    if upload is None:
        return write(env_id, path, data, timeout)
    from .input_files import MANAGED_ROOT, READY_MARKER

    if env_id != upload.target:
        raise BridgeError("Input staging target changed.", code="environment_unverified")
    send = write

    def write(env_id, path, data, timeout):
        with request_deadline(upload.deadline, await_changes=True):
            return send(env_id, path, data, min(timeout, WRITE_S + len(data) / WRITE_BYTES_S))

    marker = f"{MANAGED_ROOT}/{READY_MARKER}"
    turn = upload.staging.turn
    if path == marker:
        if data.startswith(b"FAILED"):
            if upload.staging.marker_state:
                # The valid write may already have landed. Never undo a commit.
                return
            # Reporting the failure must not obscure the original failing phase.
            return write(env_id, marker, data, min(timeout, upload.check_deadline()))
        data = f"# turn {turn}\n".encode() + data
        phase = "ready marker"
    else:
        if turn > 1 and not upload.invalidated:
            invalid = f"FAILED incomplete turn {turn}\n".encode()
            write(env_id, marker, invalid, staging_step("marker invalidation", timeout))
            upload.invalidated = True
        phase = "archive upload" if path == upload.archive_path else "file"
    with upload.progress_lock:
        budget = staging_step(phase, timeout)
        label, since, _ = upload.step
        if phase == "file":
            upload.active_files[label] = (since, path.removeprefix(MANAGED_ROOT + "/"))
    if phase != "file":
        if path == marker:
            staging = upload.staging
            # The driver may still be draining events when the uploader gets here.
            if staging.handle and staging.handle.status == "completed":
                staging.early_answer = True
            staging.marker_state = "uncertain"
        write(env_id, path, data, budget)
        if path == marker:
            staging.marker_state = "committed"
        upload.check_deadline()
        return
    operation = "write"
    try:
        write(env_id, path, data, budget)
        upload.check_deadline()
        # The ready marker is the commit point. Read from the same verified
        # target before publishing it, inside the original per-file deadline.
        from .cloud_env import EnvService

        service = EnvService(upload.session.pool.asb)
        operation = "readback"
        actual = service.read_file(env_id, path, timeout=min(timeout, upload.check_deadline()))
        if actual != data:
            raise BridgeError("Input file verification failed.", code="input_upload_failed")
        upload.check_deadline()
        with upload.progress_lock:
            upload.verified += 1
            upload.verified_bytes += len(data)
    except Exception:
        with upload.progress_lock:
            if not upload.failed_path:
                upload.failed_path = upload.active_files[label][1]
                upload.staging.failure = f"failed during {label} {operation}"
        raise
    finally:
        with upload.progress_lock:
            upload.staging.timings[label] = round((time.monotonic() - since) * 1000)
            del upload.active_files[label]


class StagingPool:
    """One managed assignment. Keep the shared pool and its reusable session untouched."""

    def __init__(self, pool, stop, progress, *, turn=1):
        self.turn = turn
        self.pool = pool
        self.stop = stop
        self._progress = progress
        self.failure = None
        self.timings = {}
        self.route = "per_file"
        self.handle = None
        self.transfer = None
        self.marker_state = None
        self.early_answer = False
        self.published = threading.Event()
        self.finished = threading.Event()
        self.deadline = time.monotonic() + TOTAL_S

    def progress(self, *args, **kwargs):
        if kwargs.get("inputs_ready"):
            self.published.set()
        try:
            self._progress(*args, **kwargs)
        except (OSError, BridgeError) as exc:
            from .dots_workers import storage_failed

            # Only transfer progress is optional. A lost worker binding must still stop the start.
            if not kwargs.get("staging") or not storage_failed(exc):
                raise

    def facts(self):
        facts = {}
        notes = []
        if self.early_answer:
            facts["inputs_used"] = False
            notes.append("The worker finished before the inputs were ready. Its answer does not cover those inputs.")
        if self.marker_state and (self.stop.is_set() or self.failure):
            facts["input_commit"] = self.marker_state
            notes.append(
                "The ready marker write was acknowledged. The inputs were committed."
                if self.marker_state == "committed"
                else "The ready marker write was in flight. The inputs may have been committed."
            )
        if notes:
            facts["input_note"] = " ".join(notes)
        return facts

    def upload_error(self):
        """Recover the initiating turn failure when teardown also cancelled the uploader."""
        from .dots_workers import TurnTimeoutError

        handle = self.handle
        if handle and handle.status == "failed" and handle.error_code and handle.error_code != "turn_timeout":
            failure = BridgeError("Managed turn failed.", code=handle.error_code)
            failure.retry_after = getattr(getattr(handle, "upstream_error", None), "retry_after", None)
            if handle.error_code == "stream_lost":
                failure.partial = handle.partial_text
            return failure
        if handle and handle.error_code == "turn_timeout":
            partial = (handle.text or getattr(handle, "partial_text", "")) if handle else ""
            return TurnTimeoutError("Turn expired during input staging.", partial=partial or "")
        reason = self.failure or "failed before the ready marker"
        timings = ", ".join(f"{name} {ms}ms" for name, ms in self.timings.copy().items())
        failure = BridgeError(f"Input staging {reason} ({self.route}, {timings}).", code="input_upload_failed")
        if self.early_answer and handle:
            failure.partial = handle.text
        return failure

    def acquire(self, *args, **kwargs):
        return _UploadSession(self.pool.acquire(*args, **kwargs), self)

    def release(self, *args, **kwargs):
        return self.pool.release(*args, **kwargs)


class _StagingTurn:
    """Let the uploader publish a concurrent marker receipt before turn teardown cancels it."""

    def __init__(self, handle, staging):
        self.handle = handle
        self.staging = staging
        self.checked = False

    def __getattr__(self, name):
        return getattr(self.handle, name)

    @property
    def status(self):
        status = self.handle.status
        if status == "completed" and not self.checked and not self.staging.stop.is_set():
            self.checked = True
            if self.staging.marker_state is None:
                self.staging.early_answer = True
            # A terminal notification must not cancel a live transfer or its marker receipt.
            while not self.staging.stop.is_set() and not self.staging.finished.is_set():
                if time.monotonic() >= self.staging.deadline or self.staging.published.wait(0.05):
                    break
        return status


class _UploadSession:
    def __init__(self, session, staging):
        self.session = session
        self.staging = staging
        self.cancel = threading.Event()
        self.written = 0
        self.invalidated = False
        self.archive_path = self.failed_path = None
        self.active_files = {}
        self.progress_lock = threading.RLock()
        self.verified = self.verified_bytes = 0
        self.target = None
        self.ready = False

    def __getattr__(self, name):
        return getattr(self.session, name)

    def start_turn(self, *args, **kwargs):
        handle = self.session.start_turn(*args, **kwargs)
        self.staging.handle = handle
        return _StagingTurn(handle, self.staging)

    def container_status(self):
        # The uploader already polls readiness. A second ReadThread on the turn
        # driver would block its interrupt loop whenever the registry stalls.
        if not self.ready:
            return {"status": "connecting", "phase": "starting"}
        return self.session.container_status()

    def record_step(self):
        phase, since, _ = self.step
        if not phase.startswith("file "):
            self.staging.timings[phase] = round((time.monotonic() - since) * 1000)

    def check_deadline(self):
        phase, since, limit = self.step
        # Starting a sibling must not extend the oldest write/readback deadline.
        with self.progress_lock:
            if self.active_files:
                phase, (since, path) = next(iter(self.active_files.items()))
                if time.monotonic() >= min(self.deadline, since + limit):
                    self.failed_path = self.failed_path or path
        end = min(self.deadline, since + limit)
        remaining = end - time.monotonic()
        if remaining <= 0:
            self.staging.failure = f"timed out during {phase}"
            raise BridgeError("Input deadline exceeded.", code="input_upload_failed")
        if self.cancel.is_set() or self.staging.stop.is_set() or self.cancel_upload.is_set():
            raise BridgeError("Upload cancelled.", code="cancelled")
        return remaining

    def _wait_for_transport(self):
        """Probe the verified container with a read. Never retry a write or switch targets."""
        from .cloud_env import EnvService
        from .input_files import MANAGED_ROOT

        pool = self.session.pool
        service = EnvService(pool.asb)
        delay = 0.1
        while True:
            self.check_deadline()
            try:
                target = self.target or pool._managed_target(self.session)
                if target:
                    status = service.status(target, timeout=min(10, self.check_deadline()))
                    if status.get("failure") == "caas_session_limit_reached":
                        self.session.check_capacity(status)
                    if status.get("status") == "connected" and status.get("phase") == "running":
                        if self.step[0] != "workspace transport":
                            self.record_step()
                            self.step = ("workspace transport", time.monotonic(), self.check_deadline())
                        service.read_directory(target, MANAGED_ROOT)
                        self.check_deadline()
                        return
            except BridgeError as exc:
                if exc.code not in (
                    "cloud_env_connecting",
                    "cloud_env_offline",
                    "timeout_error",
                    "asb_rpc_error",
                    "backend_error",
                ):
                    raise
            self.cancel.wait(min(delay, self.check_deadline()))
            delay = min(2, delay * 2)

    def upload_files(self, files, *, timeout_s, marker, cancel_event):
        start = time.monotonic()
        self.cancel_upload = cancel_event
        budget = min(timeout_s, TOTAL_S)
        self.staging.deadline = self.deadline = start + budget
        self.step = ("container connection", start, CONNECT_S)
        self.count = len(files)
        result = Future()

        def transfer():
            _current.set(self)
            try:
                with request_deadline(start + budget, cancel=self.cancel):
                    if self.staging.turn == 1:
                        self._wait_for_transport()
                    outcome = self.session.upload_files(
                        files, timeout_s=self.deadline - time.monotonic(), marker=marker, cancel_event=self.cancel
                    )
                    self.check_deadline()
                    result.set_result(outcome)
            except Exception as exc:
                result.set_exception(exc)

        # A transport timeout is per attempt, and a read can be retried. Never
        # hold up cancellation on a blocked RPC. The worker checks cancel before
        # each subsequent write, including publication of the ready marker.
        thread = threading.Thread(target=transfer, name="bridge-file-transfer", daemon=True)
        self.staging.transfer = thread
        thread.start()
        previous = None
        try:
            while not result.done():
                with self.progress_lock:
                    phase, done, size = self.step[0], self.verified, self.verified_bytes
                remaining = self.check_deadline()
                if previous != (phase, done):
                    self.staging.progress(
                        f"staging inputs ({phase})",
                        None,
                        staging=dict(
                            phase=phase,
                            started_s=time.time(),
                            timeout_s=round(remaining, 1),
                            files_done=done,
                            files_total=len(files),
                            bytes=size,
                        ),
                    )
                    previous = phase, done
                thread.join(min(0.1, remaining))
            self.check_deadline()
            outcome = result.result()
            self.ready = True
            outcome["input_route"] = self.staging.route
            return outcome
        except Exception as exc:
            with self.progress_lock:
                self.record_step()
                for label, (since, _) in self.active_files.items():
                    self.staging.timings[label] = round((time.monotonic() - since) * 1000)
            self.staging.failure = self.staging.failure or f"failed during {self.step[0]}"
            if path := self.failed_path:
                self.staging.failure += f" for {path!r}"
            if self.staging.marker_state and (self.staging.stop.is_set() or self.cancel_upload.is_set()):
                facts = self.staging.facts()
                raise BridgeError("Upload cancelled. " + facts["input_note"], code="cancelled", details=facts) from exc
            raise
        finally:
            if not self.ready:
                self.staging.finished.set()
            self.cancel.set()
            thread.join(0.1)
