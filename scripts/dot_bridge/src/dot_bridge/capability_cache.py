# SPDX-License-Identifier: 0BSD
"""Bound the latency of bridge_capabilities without caching admission decisions or workspace state."""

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
    scan = {}
    try:
        sources = len(pool.discover_sources(refresh=refresh))
        latest = getattr(pool, "last_scan", {})
        if isinstance(latest, dict):
            scan = {
                k: latest[k]
                for k in ("sources_stale", "stale_since", "stale_reason", "degraded", "degraded_reasons")
                if k in latest
            }
            if scan.get("sources_stale"):
                scan["parentless_seed"] = scan.get("stale_reason") == "scan_empty" and scan.get("degraded") is False
            observed = getattr(pool, "_sources_wall", None)
            if isinstance(observed, (int, float)) and observed > 0:
                scan["observed_at"] = observed
    except Exception:
        sources = None
    if isinstance(quota, dict) and quota.get("source") == "none":
        # Admission can use optimistic defaults. A diagnostic must report unknown.
        quota = None
    return {
        "quota": quota,
        "fork_sources": sources,
        "fork_source_scan": scan,
        "cloud_configs": config_readiness(bundle.asb, home),
    }


class _Cache:
    def __init__(self):
        self.lock = threading.Condition()
        self.updated = 0.0
        self.data = None
        self.last_cloud = {}
        self.observed_at = {}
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
        from .cloud_worker_env import readiness_history

        saved = readiness_history(bundle.asb, home, data["cloud_configs"])
        with self.lock:
            self.data = data
            self.updated = time.monotonic()
            for name in ("managed", "offline"):
                value = data["cloud_configs"].get(name)
                if isinstance(value, bool):
                    self.last_cloud[name] = (value, self.updated)
                    self.observed_at[name] = saved.get(name, {}).get("at", 0)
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
            if (
                self.running
                or self.data is None
                or age >= MAX_STALE_S
                or any(self.data["cloud_configs"].get(name) is None for name in ("managed", "offline"))
            ):
                from .cloud_worker_env import readiness_history

                for name, observation in readiness_history(bundle.asb, home).items():
                    if observation.pop("at") > self.observed_at.get(name, 0):
                        history[name] = observation
            cache = {"refreshing": self.running, "age_s": None}
            if history and not refresh:
                cache["cloud_config_last_known"] = history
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


def section_freshness(snapshot, *, model_age, catalog_ok, sources_ok):
    """A cache publication and a model-catalog observation have independent clocks."""
    cache = snapshot["cache"]
    age = cache.get("age_s")
    cache_ok = isinstance(age, (int, float)) and age < DEFAULT_QUOTA_CACHE_TTL

    def decision(usable, **age_fields):
        if usable:
            return dict(age_fields, decision="use_cached")
        return dict(age_fields, decision="retry_after", retry_after_s=2)

    quota = snapshot.get("quota") or {}
    sections = {
        "model_catalog": decision(catalog_ok, age_s=model_age),
        "capability_cache": decision(cache_ok, age_s=age),
        "codex_quota": decision(
            cache_ok and quota.get("allowed") is not None and not quota.get("error_code"), snapshot_age_s=age
        ),
        "fork_sources": decision(cache_ok and sources_ok, snapshot_age_s=age),
    }
    observed = snapshot.get("fork_source_scan", {}).get("observed_at")
    if isinstance(observed, (int, float)) and 0 < observed <= time.time():
        sections["fork_sources"]["source_age_s"] = int(time.time() - observed)
    for name in ("managed", "offline"):
        known = isinstance(snapshot["cloud_configs"].get(name), bool)
        section = sections["cloud_" + name] = decision(cache_ok and known, snapshot_age_s=age)
        last = snapshot.get("cloud_config_last_known", {}).get(name, {})
        if not known and last.get("age_s") is not None:
            section["last_known_age_s"] = last["age_s"]
    return sections


def capability_snapshot(bundle, pool, home: Path, *, refresh: bool) -> dict[str, Any]:
    """The dispatcher shares a client bundle only within one profile and cross-profile policy."""
    caches = vars(bundle).setdefault("_capability_caches", {})
    cache = caches.get(home) or caches.setdefault(home, _Cache())
    return cache.read(bundle, pool, home, refresh)
