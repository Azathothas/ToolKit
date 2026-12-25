# SPDX-License-Identifier: 0BSD
"""Only recover a positively identified orphan through the normal adoption path."""

import hashlib
import json

from filelock import Timeout

from .errors import BridgeError
from .registry import process as bridge_env


def identity(root, host, params):
    meta = params.get("_meta")
    session = params.get("sessionId")
    if not session and isinstance(meta, dict):
        session = meta.get("sessionId") or meta.get("session_id")
    if not session and "codex" in host.lower():
        session = bridge_env.get("CODEX_THREAD_ID")
    if host in ("", "unknown") or not isinstance(session, str) or not session.strip():
        return None
    return hashlib.sha256(json.dumps([str(root.resolve()), host, session]).encode()).hexdigest()


def recover(team, ctx):
    if not team.root.is_dir() or team.http:
        return
    try:
        with team.lock.acquire(timeout=0.5):
            candidates = [
                row["name"]
                for row in team._rows()
                if row.get("owner_recovery") == team.recovery_identity and team._absent(row)
            ]
    except Timeout:
        # A busy registry must not fail the caller's own request. A later call recovers.
        return
    for name in candidates:
        try:
            team._call("adopt", {"name": name}, ctx, recovery=team.recovery_identity)
        except (BridgeError, Timeout, OSError):
            # The existing list view shows absent owners. A later call can retry.
            continue
