# ruff: noqa: F811
"""Offline regressions for deadline, export and guest/host lifecycle independence."""

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import zip_bytes
from test_compute_routes import admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_session as session
from dot_bridge.cli import _build_parser
from dot_bridge.errors import BridgeError


def test_renewal_precedes_slow_warning_after_ownership_read_failure(lease, monkeypatch):
    row, manager = lease.row, lease.m
    row.update(create_at=100)
    row["compute"].update(ttl_seconds=8000, guest_options={})
    manager._store(HANDLE, row)
    now = [960]
    monkeypatch.setattr(life, "proof", Mock(side_effect=[ConnectionError("proof outage"), None]))
    monkeypatch.setattr(life, "grant_deadline", lambda *_: 2000)
    monkeypatch.setattr(life, "warn_guest", lambda *_: now.__setitem__(0, now[0] + 8))
    with pytest.raises(ConnectionError):
        life.renew_if_due(manager, HANDLE, row, 1000, now[0])
    now[0] = 995
    assert life.guest_deadline(manager, HANDLE, row, 1000, lambda: now[0]) == 2000
    assert any(c.args[0].endswith("/ResumeManagedEnvironment") for c in manager.asb.unary.call_args_list)
