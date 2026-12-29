# SPDX-License-Identifier: 0BSD
"""Profile-scoped wire drift counters and observation dates."""

import json
import math
import time
from pathlib import Path

from .profile_paths import make_directory
from .fileio import read_shared
from .sessions import _atomic_write_json

MAX_LABELS_PER_KIND = 128


def bounded_label(label, counts):
    kind, _, name = label.partition(":")
    if kind in ("notification", "serverRequest") and label not in counts and name not in ("unknown", "other"):
        prefix = kind + ":"
        if sum(k.startswith(prefix) for k in counts) >= MAX_LABELS_PER_KIND:
            return prefix + "other"
    return label


def add_drift(root: Path, delta: dict[str, int]) -> None:
    """Merge category counts across room and worker processes under the same lock."""
    from .worker_plane import REGISTRY_SCHEMA_VERSION, WorkerRegistry

    make_directory(root, parents=True, exist_ok=True)
    with WorkerRegistry(root).lock.acquire(timeout=0.05, poll_interval=0.01):
        from . import __version__

        stored, labels = _drift_data(root)
        for kind, count in delta.items():
            if _known_drift(kind):
                continue
            now = time.time()
            first, last = getattr(delta, "times", {}).get(kind, (now, now))
            kind = bounded_label(kind, stored)
            stored[kind] = stored.get(kind, 0) + count
            old = labels.get(kind, {})
            labels[kind] = {
                "first_seen": min(first, old.get("first_seen", first)),
                "last_seen": max(last, old.get("last_seen", last)),
                "version": __version__,
            }
        _atomic_write_json(
            root / "drift.json", {"schema_version": REGISTRY_SCHEMA_VERSION, "counts": stored, "labels": labels}
        )


def _known_drift(label):
    from .asb import IGNORED_NOTIFICATIONS, NOTIFICATION_HANDLERS, SERVER_REQUEST_HANDLERS, UNSUPPORTED_SERVER_REQUESTS

    kind, _, name = label.partition(":")
    if kind == "notification":
        return name in NOTIFICATION_HANDLERS or name in IGNORED_NOTIFICATIONS
    return kind == "serverRequest" and (name in SERVER_REQUEST_HANDLERS or name in UNSUPPORTED_SERVER_REQUESTS)


def _drift_data(root):
    from .worker_plane import REGISTRY_SCHEMA_VERSION

    try:
        data = json.loads(read_shared(root / "drift.json"))
        if data.get("schema_version") != REGISTRY_SCHEMA_VERSION:
            return {}, {}
        counts = {k: n for k, n in data["counts"].items() if type(n) is int and not _known_drift(k)}
        raw = data.get("labels") or {}
        labels = {
            k: {field: v.get(field) for field in ("first_seen", "last_seen", "version")}
            for k, v in raw.items()
            if k in counts
            and isinstance(v, dict)
            and all(
                type(v.get(key)) in (float, int) and 0 <= v[key] < 1e12 and math.isfinite(v[key])
                for key in ("first_seen", "last_seen")
            )
        }
        return counts, labels
    except (OSError, ValueError, AttributeError, KeyError):
        return {}, {}


def read_drift(root: Path) -> dict[str, int]:
    return _drift_data(root)[0]


def drift_details(root):
    counts, labels = _drift_data(root)
    now = time.time()
    return {
        k: dict(count=n, **labels.get(k, {}), age_s=max(0, int(now - labels[k]["last_seen"])) if k in labels else None)
        for k, n in counts.items()
    }
