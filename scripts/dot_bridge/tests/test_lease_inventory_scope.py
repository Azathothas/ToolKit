# SPDX-License-Identifier: 0BSD
"""Check the selected lease before inspecting its files, including the pre-retirement inventory."""

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_fleet_end, compute_unsaved


@pytest.mark.parametrize("command", ["down", "unsaved", "quick"])
def test_foreign_receipt_never_inspects_the_machine(lease, command):  # noqa: F811
    manager = lease.m
    row = manager.record(HANDLE)
    row["compute"]["context"]["profile"] = str(manager.home / "other")
    manager._store(HANDLE, row)
    before = manager.path.read_bytes()
    if command == "down":
        out, code = compute_unsaved.guard(manager, HANDLE)
        assert code and out["next_argv"]
    else:
        assert compute_fleet_end.remains(manager, HANDLE, quick=command == "quick")["state"] == "unknown"
    manager.service.status.assert_not_called()
    manager.service.execute.assert_not_called()
    assert manager.path.read_bytes() == before
