# SPDX-License-Identifier: 0BSD
"""Read one release's staged guest files with another release's whole-kit verifier."""

import subprocess
import sys
from pathlib import Path

import history
import pytest

from dot_bridge import compute_guest

# Include the last whole kit from before route policies were recorded.
RELEASES = ("dot-bridge-v0.2.1", "d59e44d1", "92c0ed714")
HANDLE = "env-" + "1" * 32

WRITE = """
from dot_bridge.guest_kit.stage import received
files, _ = guest.read_kit()
packed = guest.packed_kit(None, None, files)
for name, body in received(packed).items():
    path = workspace / handle / "kit" / name
    path.write_bytes(body)
    path.chmod(0o600)
"""

CHECK = """
import json
import os
import runpy
import stat
from types import SimpleNamespace
from unittest.mock import patch

def status(receipt):
    assert receipt and sys.argv[1:] == ["status", "--lease", handle]
    print("running")

def start(path):
    assert Path(path) == workspace / handle / "kit" / "guest_up.py"
    return {"main": status}

asked = json.dumps({"files": guest.FILES, "kits": guest.known_kits({})})
sys.argv = ["verify", handle, asked, "status"]
code = guest.VERIFY.replace('Path("/workspace")', repr_path)
# A Windows client simulates the Linux lease's file owner and permissions.
if os.name == "nt":
    native_stat = Path.lstat
    def lease_stat(path):
        info = native_stat(path)
        return SimpleNamespace(st_mode=stat.S_IFMT(info.st_mode) | 0o600, st_uid=1)
    Path.lstat = lease_stat
    os.getuid = lambda: 1
with patch.object(runpy, "run_path", start):
    exec(code)
"""

LOAD = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dot_bridge import compute_guest as guest
workspace, handle = Path(sys.argv[2]), sys.argv[3]
repr_path = "Path(" + repr(str(workspace)) + ")"
"""


@pytest.fixture(scope="module", params=RELEASES)
def released(request, tmp_path_factory):
    folder = tmp_path_factory.mktemp("released")
    return history.unpack(folder, request.param, "src/dot_bridge") / "src"


@pytest.mark.parametrize("downgrade", [False, True], ids=["older-guest", "newer-guest"])
def test_one_version_checks_the_other_versions_guest(tmp_path, released, downgrade):
    current = Path(compute_guest.__file__).resolve().parents[1]
    writer, reader = (current, released) if downgrade else (released, current)
    (tmp_path / HANDLE / "kit").mkdir(parents=True)

    def run(source, program):
        return subprocess.run(
            [sys.executable, "-IB", "-c", LOAD + program, str(source), str(tmp_path), HANDLE],
            capture_output=True,
            text=True,
            timeout=30,
        )

    made = run(writer, WRITE)
    assert made.returncode == 0, made.stderr
    checked = run(reader, CHECK)
    if downgrade:
        assert checked.returncode == 76 and "another version" in checked.stderr and not checked.stdout
        recovered = run(current, CHECK)
        assert recovered.returncode == 0 and recovered.stdout.strip() == "running", recovered.stderr
    else:
        assert checked.returncode == 0 and checked.stdout.strip() == "running", checked.stderr
