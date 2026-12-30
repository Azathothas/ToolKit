# SPDX-License-Identifier: 0BSD
"""What the second review of `compute up --count` and `compute down` found, as tests."""

import json
import os
import subprocess
import sys
import time

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_fleet import cloud as cloud
from test_lease_locks import live  # noqa: F401
from test_rv_fleet import three_of_four
from test_safe_stop import elsewhere, git, repository

from dot_bridge import compute_fleet_end, compute_fleet_mark, compute_lifecycle, compute_unsaved
from dot_bridge.errors import BridgeError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")


def looks(home, handle="env-" + "0" * 32):
    """What `remains` makes of the two real programs, with this folder as the home of the machine."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}

    def run(*argv):
        done = subprocess.run([sys.executable, "-IB", "-c", *argv], env=env, capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    work, shm = home.parent / "work", home.parent / "shm"
    work.mkdir(exist_ok=True)
    shm.mkdir(exist_ok=True)
    key = home / ".local/state/dot-bridge-cloud-worker/leases" / handle / "host"
    key.parent.mkdir(parents=True)
    key.touch()
    os.utime(key, (time.time() - 60,) * 2)  # The lease began a minute ago, so nothing of the test machine counts.
    found = run(compute_unsaved.LOOK, "[]", "20", handle, str(work), str(shm))
    held = run(compute_fleet_end.HOLDINGS, handle, "20", str(home / "no.sock"), str(work))
    state = "found" if found["repositories"] or found["data"] else "empty" if found["complete"] else "unknown"
    return {"state": state, "unsaved": found, "holdings": held}


def only(home, seen):
    return [text for text in compute_fleet_end.everything(seen, jobs="all") if str(home) in text]


@pytest.mark.parametrize("folder", ["out", "build", "dist"])
def test_a_large_file_in_a_folder_named_out_is_named(tmp_path, folder):
    home = tmp_path / "home"
    (home / folder).mkdir(parents=True)
    (home / folder / "model.bin").write_bytes(b"x" * 25_000_000)
    seen = looks(home)
    assert [path for path, _ in seen["holdings"]["files"] if path.startswith(str(home))]  # The program found it.
    assert only(home, seen), seen["unsaved"]


def test_a_large_result_that_git_ignores_is_named(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    origin = repository(tmp_path / "origin")
    git(tmp_path, "clone", "-q", str(origin), str(home / "repo"))
    elsewhere(home / "repo")
    (home / "repo/.git/info/exclude").write_text("*.bin\n")
    (home / "repo/model.bin").write_bytes(b"x" * 25_000_000)
    seen = looks(home)
    assert only(home, seen), seen["unsaved"]


def test_a_large_file_that_git_has_is_no_question(tmp_path):
    """Neither the file in a clean clone nor the packs of Git, also those of a bare one."""
    home = tmp_path / "home"
    home.mkdir()
    origin = repository(tmp_path / "origin")
    (origin / "data set.bin").write_bytes(os.urandom(25_000_000))
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "data")
    git(tmp_path, "clone", "-q", str(origin), str(home / "repo"))
    elsewhere(home / "repo")
    seen = looks(home)
    assert not only(home, seen) and not [path for path, _ in seen["holdings"]["files"] if path.startswith(str(home))]
    (home / "repo/data set.bin").write_bytes(os.urandom(25_000_000))  # Changed: the other look tells it.
    assert "1 uncommitted file" in " ".join(only(home, looks(home, "env-" + "1" * 32)))


def test_a_small_file_of_the_user_is_seen(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "notes").write_text("x")
    assert only(home, looks(home))


@pytest.mark.parametrize("name", ["libpod_results.csv", "codex-orbit-desktop"])
def test_a_file_of_the_user_with_a_name_of_the_platform(tmp_path, name):
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "shm").mkdir()
    (tmp_path / "shm" / name).write_text("work")
    assert looks(home)["unsaved"]["data"]


def test_an_end_that_did_not_begin_locks_nobody_out(cloud, monkeypatch):
    out = three_of_four(cloud)

    def down(*args, **options):
        raise BridgeError("The record is busy.", code="lease_busy")

    monkeypatch.setattr(compute_lifecycle, "down", down)
    cloud.up("--cancel", out["id"])
    handle = {row["compute"]["alias"]: h for h, row in cloud.manager.records().items()}["work-1"]
    assert cloud.manager.record(handle)["state"] == "running"
    compute_fleet_mark.take(cloud.manager, ["work-1"])
    assert "fleet" not in cloud.manager.record(handle)["compute"]


def test_a_user_who_comes_during_the_look_keeps_the_machine(cloud, monkeypatch):
    out = three_of_four(cloud)

    def remains(manager, handle, **options):
        compute_fleet_mark.take(manager, [handle])
        return {"state": "empty"}

    monkeypatch.setattr(compute_fleet_end, "remains", remains)
    before = cloud.names()
    cloud.up("--cancel", out["id"])
    assert cloud.names() == before and not cloud.ended
