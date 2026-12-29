# SPDX-License-Identifier: 0BSD
"""Historical clients may still manage neighbouring leases during a replacement retirement."""

import subprocess
import sys

import history
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_draft, compute_lifecycle


@pytest.mark.parametrize(
    "ref", ["dot-bridge-v0.1.17", "dot-bridge-v0.1.18", "dot-bridge-v0.1.19", "dot-bridge-v0.2.0", "c921732b"]
)
def test_older_client_preserves_the_guard_and_can_write_a_neighbour(lease, tmp_path, ref):  # noqa: F811
    m = lease.m
    token = "a" * 24
    row = m.record(HANDLE)
    row["compute"]["replacement_retire"] = token
    m._store(HANDLE, row)
    source = {"replacement": {"id": token, "handle": HANDLE}}
    compute_lifecycle.request_retirement(m, HANDLE, False, saved_source=source)
    before = m.record(HANDLE)
    assert not compute_draft.other_build(before)
    folder = tmp_path / "release"
    history.unpack(folder, ref, "src/dot_bridge", "cloud_worker")
    other = "env-" + "f" * 32
    script = """
from pathlib import Path
import sys
sys.path.insert(0,sys.argv[1])
from dot_bridge.env_access import Environments
m=Environments(Path(sys.argv[2]),None,None)
row=m.records()[sys.argv[3]]
try:
    from dot_bridge import compute_draft
except ImportError:
    assert row['identity_conflict']
else:
    assert compute_draft.other_build(row), "older timer can claim this retirement"
m._store(sys.argv[4],dict(mode="draft",state="starting",created=1))
"""
    subprocess.run([sys.executable, "-IB", "-c", script, str(folder / "src"), str(m.home), HANDLE, other], check=True)
    assert m.record(HANDLE) == before and m.record(other)["state"] == "starting"
