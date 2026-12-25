# SPDX-License-Identifier: 0BSD
"""Opt-in credential maintenance for one pinned gateway home."""

from __future__ import annotations

import random
import threading
from typing import TYPE_CHECKING

from .auth import AuthManager, _IdleAttempt, _IdleWatch, load_auth_file, revoked_sign_in
from .errors import BridgeError, ValidationError

if TYPE_CHECKING:
    from .gateway import GatewayActivity

_DAY = 86400
_HOUR = 3600


class IdleRefresh:
    """Require both observed inactivity and a known credential age of N days.

    Startup begins a new observation interval. Health probes and our own
    timestamp checks do not use credentials. Never infer use from file mtime.
    """

    def __init__(self, auth: AuthManager, days: int | None, *, activity: GatewayActivity | None = None):
        if days is not None and (type(days) is not int or days < 0):
            raise ValidationError("Idle refresh needs whole days, or 0 for off.")
        self._auth = auth
        self._interval = (days or 0) * _DAY
        self._activity = activity
        self._stop = threading.Event()
        self._registered = threading.Event()
        self._thread: threading.Thread | None = None
        self._backoff = _HOUR

    def __enter__(self) -> IdleRefresh:
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def start(self) -> None:
        if not self._interval or self._thread is not None or self._stop.is_set():
            return
        self._thread = threading.Thread(target=self._run, name="bridge-idle-refresh", daemon=False)
        try:
            self._thread.start()
            # Do not miss a foreground reauth signal on the first request.
            self._registered.wait()
        except BaseException:
            self._stop.set()
            raise

    def close(self) -> None:
        # Wake immediately, but let an issued rotation finish persisting.
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()

    def _run(self) -> None:
        try:
            with self._auth._watch_idle(self._stop) as watch:
                self._registered.set()
                while not self._stop.is_set():
                    delay = self._check(watch)
                    # Positive jitter spreads homes without cutting into either threshold.
                    if self._stop.wait(delay + random.uniform(1, 300)):
                        return
        finally:
            self._registered.set()

    def _inactive(self, watch: _IdleWatch) -> float:
        seconds = watch.monotonic() - watch.last_use
        if self._activity is not None:
            stats = self._activity.snapshot()
            if stats["in_flight"]:
                return 0
            seconds = min(seconds, stats["idle_seconds"])
        return max(0, seconds)

    def _check(self, watch: _IdleWatch) -> float:
        """Return seconds until the next check, before jitter."""
        if not self._interval or self._stop.is_set():
            return _DAY
        idle = self._inactive(watch)
        if idle <= self._interval - _DAY:
            return _DAY
        if idle < self._interval:
            return self._interval - idle
        try:
            observed = load_auth_file(self._auth.codex_home)
            age = observed.refresh_age_seconds(self._auth._clock())
            if age is None or revoked_sign_in(self._auth.codex_home, asking=True) or self._auth.unanswered(observed):
                return _DAY
            if age < self._interval:
                return min(_DAY, self._interval - age)

            def ready() -> bool:
                age = observed.refresh_age_seconds(self._auth._clock())
                return age is not None and age >= self._interval and self._inactive(watch) >= self._interval

            attempt = _IdleAttempt(observed, self._stop, ready)
            result = self._auth._refresh_idle(attempt)
            if result is None:
                return _HOUR
        except (BridgeError, OSError, ValueError, OverflowError) as exc:
            if isinstance(exc, BridgeError) and exc.code == "reauth_required":
                self._stop.set()
                return _DAY
            # A 403 is not evidence of expiry. No forced unauthorized retry.
            delay = max(self._backoff, getattr(exc, "retry_after", None) or 0)
            self._backoff = min(2 * self._backoff, _DAY)
            return delay
        self._backoff = _HOUR
        return _DAY
