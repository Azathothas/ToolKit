# SPDX-License-Identifier: 0BSD
"""`compute top` reads config.toml once for a profile, however many leases it has."""

import json
import time

import pytest

from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_autostart, compute_maintenance, compute_top, fileio


@pytest.mark.parametrize("fails", [False, True], ids=["read", "failed-read"])
def test_config_is_read_once_for_each_profile(tmp_path, monkeypatch, fails):
    homes = {tmp_path / name: name for name in ("first", "second")}
    for home in homes:
        path = home / ".dot_bridge/env/leases.json"
        path.parent.mkdir(parents=True)
        member = dict(schema=2, admission="admitted", grant=time.time() + 20_000, ttl_seconds=3600, keep={"set_at": 1})
        member["class"] = "dot_draft"
        rows = {}
        for n in range(5):
            worker = f"env-{n:032x}"
            rows[worker] = dict(
                mode="draft", state="running", environment_id=worker, create_at=time.time(), compute=member
            )
        path.write_text(json.dumps(rows))
        (home / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "4h"\n')
    read, reads = fileio.read_shared, []

    def counted(path, *args, **options):
        if path.name == "config.toml":
            reads.append(path.parent.name)
            if fails:
                raise PermissionError(13, "busy", str(path))
        return read(path, *args, **options)

    monkeypatch.setattr(fileio, "read_shared", counted)
    monkeypatch.setattr(compute_top, "homes", lambda home: homes)
    asked = []
    monkeypatch.setattr(compute_maintenance, "alive", lambda home: asked.append(home.name) or True)
    life._file_lead.cache_clear()
    answer = compute_top.look(next(iter(homes)))
    assert len(answer["machines"]) == 10, answer["errors"]
    assert sorted(reads) == ["first", "second"]
    assert sorted(asked) == ["first", "second"]  # Each question takes the lock of the timer.
    assert len(answer.get("setting_warnings", [])) == (2 if fails else 0)


def kept_rows():
    keep = {"set_at": 1}
    return {
        f"env-{n:032x}": dict(state="running", compute=dict(grant=9e9, ttl_seconds=3600, keep=keep)) for n in range(3)
    }


def locked_config(home, monkeypatch):
    """A config.toml that cannot be read, and the reads of it. On Windows each one takes most of a second."""
    (home / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "5h"\n')
    reads = []

    def busy(path, *args, **options):
        if path.name == "config.toml":
            reads.append(path)
        raise PermissionError(13, "busy", str(path))

    monkeypatch.setattr(fileio, "read_shared", busy)
    return reads


def test_the_timer_reads_a_locked_config_once_for_each_pass(tmp_path, monkeypatch):
    reads = locked_config(tmp_path, monkeypatch)
    visits = compute_maintenance.Visits(None)
    visits.home = tmp_path
    for passes in (1, 2):
        visits.begin_renewals(kept_rows(), 10_000)
        assert len(reads) == passes


def test_doctor_reads_a_locked_config_once_for_each_profile(tmp_path, monkeypatch):
    reads = locked_config(tmp_path, monkeypatch)
    monkeypatch.setattr(compute_autostart, "leases", lambda home: kept_rows())
    monkeypatch.setattr(compute_autostart, "state", lambda home: "enabled")
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    asked = []
    monkeypatch.setattr(compute_maintenance, "alive", lambda home: asked.append(home) or True)
    assert compute_autostart.timer_health(tmp_path)["before_pause"]
    assert len(reads) == 1 and len(asked) <= 2  # Its own line, and all kept leases of the profile.


def test_the_lease_list_asks_for_the_timer_once(tmp_path, monkeypatch):
    from dot_bridge import owned_compute

    path = tmp_path / ".dot_bridge/env/leases.json"
    path.parent.mkdir(parents=True)
    member = dict(schema=2, admission="admitted", grant=time.time() + 20_000, ttl_seconds=3600, keep={"set_at": 1})
    member["class"] = "dot_draft"
    row = dict(mode="draft", state="running", create_at=time.time(), compute=member)
    path.write_text(json.dumps({w: {**row, "environment_id": w} for w in (f"env-{n:032x}" for n in range(5))}))
    asked = []
    monkeypatch.setattr(compute_maintenance, "alive", lambda home: asked.append(home) or True)
    found = owned_compute.inventory(tmp_path, None, None, offline=True)
    leases = [one for one in found["resources"] if one["kind"] == "lease"]
    assert len(leases) == 5 and all(one["compute"]["ends_if_pc_off_at"] for one in leases)
    assert len(asked) == 1
