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


def staging_step(phase: str, timeout: float) -> float:
    upload = _current.get()
    if upload is None:
        return timeout
    upload.check_deadline()
    if phase == "file":
        upload.written += 1
        phase = f"file {upload.written}/{upload.count}"
    if phase != upload.step[0]:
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
    marker = f"{MANAGED_ROOT}/{READY_MARKER}"
    turn = upload.staging.turn
    if path == marker:
        if not data.startswith(b"FAILED"):
            data = f"# turn {turn}\n".encode() + data
        phase = "ready marker"
        upload.staging.publishing.set()
    else:
        if turn > 1 and not upload.written:
            invalid = f"FAILED incomplete turn {turn}\n".encode()
            write(env_id, marker, invalid, staging_step("marker invalidation", timeout))
        phase = "file"
    with upload.progress_lock:
        budget = staging_step(phase, timeout)
    write(env_id, path, data, budget)
    upload.check_deadline()
    if path != marker:
        # The ready marker is the commit point. Read from the same verified
        # target before publishing it, inside the original per-file deadline.
        from .cloud_env import EnvService

        service = EnvService(upload.session.pool.asb)
        actual = service.read_file(env_id, path, timeout=min(timeout, upload.check_deadline()))
        if actual != data:
            raise BridgeError("Input file verification failed.", code="input_upload_failed")
        upload.check_deadline()
        with upload.progress_lock:
            upload.verified += 1
            upload.verified_bytes += len(data)


class StagingPool:
    """One managed assignment. Keep the shared pool and its reusable session untouched."""

    def __init__(self, pool, stop, progress, *, turn=1):
        self.turn = turn
        self.pool = pool
        self.stop = stop
        self._progress = progress
        self.failure = None
        self.handle = None
        self.transfer = None
        self.turn_expired = False
        self.published = threading.Event()
        self.finished = threading.Event()
        self.publishing = threading.Event()
        self.deadline = time.monotonic() + TOTAL_S

    def progress(self, *args, **kwargs):
        if kwargs.get("inputs_ready"):
            self.published.set()
        self._progress(*args, **kwargs)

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
        if self.turn_expired or (handle and handle.error_code == "turn_timeout"):
            partial = (handle.text or getattr(handle, "partial_text", "")) if handle else ""
            return TurnTimeoutError("Turn expired during input staging.", partial=partial or "")
        reason = self.failure or "failed before the ready marker"
        return BridgeError(f"Input staging {reason}. Close and spawn again.", code="input_upload_failed")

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
            # The worker can see the manifest before WriteFile returns. Give
            # that transfer its original deadline, including the final receipt.
            # A worker that finishes before staging has even reached the
            # manifest cannot have consumed it. Keep the short grace there.
            grace = time.monotonic() + 0.5
            while not self.staging.stop.is_set() and not self.staging.finished.is_set():
                if time.monotonic() >= grace and not self.staging.publishing.is_set():
                    break
                if time.monotonic() >= self.staging.deadline or self.staging.published.wait(0.05):
                    break
        return status


class _UploadSession:
    def __init__(self, session, staging):
        self.session = session
        self.staging = staging
        self.cancel = threading.Event()
        self.written = 0
        self.progress_lock = threading.Lock()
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

    def check_deadline(self):
        phase, since, limit = self.step
        end = min(self.deadline, since + limit)
        remaining = end - time.monotonic()
        if remaining <= 0:
            self.staging.turn_expired = self.turn_deadline <= end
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
                        _, since, limit = self.step
                        self.step = ("workspace transport", since, limit)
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
        self.turn_deadline = start + timeout_s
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
            return outcome
        except Exception:
            self.staging.failure = self.staging.failure or f"failed during {self.step[0]}"
            raise
        finally:
            if not self.ready:
                self.staging.finished.set()
            self.cancel.set()
            thread.join(0.1)
