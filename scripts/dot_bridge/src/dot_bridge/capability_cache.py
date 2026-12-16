# SPDX-License-Identifier: 0BSD
"""Bound the latency of agent_capabilities without caching admission decisions or workspace state."""

import threading
import time
from pathlib import Path
from typing import Any

from .analytics import DEFAULT_QUOTA_CACHE_TTL
from .errors import BridgeError

# Give already-local probes a chance to finish on a cold call. Never wait for a stale refresh.
COLD_WAIT_S = 0.075
MAX_STALE_S = 120.0


def _probe(bundle, pool, home: Path, refresh: bool) -> dict[str, Any]:
    from .cloud_worker_env import config_readiness

    try:
        quota = bundle.quota.preflight(use_cache=not refresh)
    except BridgeError as exc:
        quota = {"error_code": exc.code}
    except Exception:
        quota = None
    try:
        sources = len(pool.discover_sources(refresh=refresh))
    except Exception:
        sources = None
    if isinstance(quota, dict) and quota.get("source") == "none":
        # Admission can use optimistic defaults. A diagnostic must report unknown.
        quota = None
    return {"quota": quota, "fork_sources": sources, "cloud_configs": config_readiness(bundle.asb, home)}


class _Cache:
    def __init__(self):
        self.lock = threading.Condition()
        self.updated = 0.0
        self.data = None
        self.last_cloud = {}
        self.running = False
        self.forced = False

    def _load(self, bundle, pool, home, refresh):
        try:
            data = _probe(bundle, pool, home, refresh)
        except Exception:
            # A failed diagnostic must neither expose upstream exception text nor strand waiters.
            data = {
                "quota": None,
                "fork_sources": None,
                "cloud_configs": {"managed": None, "offline": None, "error_code": "lookup_failed"},
            }
        with self.lock:
            self.data = data
            self.updated = time.monotonic()
            for name in ("managed", "offline"):
                value = data["cloud_configs"].get(name)
                if isinstance(value, bool):
                    self.last_cloud[name] = (value, self.updated)
            self.running = False
            self.lock.notify_all()

    def read(self, bundle, pool, home, refresh):
        with self.lock:
            # A forced read promises an uncached preflight. Join another forced
            # read, but let any ordinary refresh finish first.
            if refresh:
                self.lock.wait_for(lambda: not self.running or self.forced)
            cold = self.data is None
            expired = cold or time.monotonic() - self.updated >= DEFAULT_QUOTA_CACHE_TTL
            if not self.running and (refresh or expired):
                threading.Thread(
                    target=self._load,
                    args=(bundle, pool, home, refresh),
                    name="dot-bridge-capabilities",
                    daemon=True,
                ).start()
                self.running = True
                self.forced = refresh
            if refresh or cold:
                self.lock.wait_for(lambda: not self.running, timeout=None if refresh else COLD_WAIT_S)
            now = time.monotonic()
            age = now - self.updated
            history = {
                name: {"state": "ready" if value else "unavailable", "age_s": round(now - observed, 2)}
                for name, (value, observed) in self.last_cloud.items()
            }
            cache = {"refreshing": self.running, "age_s": None}
            if self.data is None or age >= MAX_STALE_S:
                return {
                    "quota": None,
                    "fork_sources": None,
                    "cloud_configs": {"managed": None, "offline": None},
                    "cache": cache,
                    "cloud_config_last_known": history,
                }
            cache["age_s"] = round(age, 2)
            return {**self.data, "cache": cache, "cloud_config_last_known": history}


def capability_snapshot(bundle, pool, home: Path, *, refresh: bool) -> dict[str, Any]:
    """The dispatcher shares a client bundle only within one profile and cross-profile policy."""
    caches = vars(bundle).setdefault("_capability_caches", {})
    cache = caches.get(home) or caches.setdefault(home, _Cache())
    return cache.read(bundle, pool, home, refresh)
