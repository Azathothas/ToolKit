# SPDX-License-Identifier: 0BSD
"""The lists read what is the same for all leases of a profile once, however many it has."""

import json
import os
import time
from collections import Counter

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


@pytest.fixture
def twenty(tmp_path, monkeypatch):
    """A profile with 20 leases, and a count of the files that a report looks at or reads."""
    from types import SimpleNamespace
    from dot_bridge import compute_record

    path = tmp_path / ".dot_bridge/env/leases.json"
    path.parent.mkdir(parents=True)
    member = dict(schema=2, admission="admitted", grant=time.time() + 20_000, ttl_seconds=3600, keep={"set_at": 1})
    member["class"] = "dot_draft"
    row = dict(mode="draft", state="running", create_at=time.time(), compute=member)
    names = [f"env-{n:032x}" for n in range(20)]
    path.write_text(json.dumps({name: {**row, "environment_id": name} for name in names}))
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "4h"\n')
    seen = Counter()

    def counted(real):
        def call(path, *args, **options):
            name = os.path.basename(path) if isinstance(path, (str, os.PathLike)) else ""
            stem, kind = os.path.splitext(name)
            seen[kind if stem.startswith("env-") else name] += 1
            return real(path, *args, **options)

        return call

    monkeypatch.setattr(os, "stat", counted(os.stat))
    monkeypatch.setattr(compute_record, "read_shared", counted(compute_record.read_shared))
    monkeypatch.setattr(compute_maintenance, "alive", lambda home: True)
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    return SimpleNamespace(home=tmp_path, names=names, seen=seen, env=path.parent)


def listed(home):
    from dot_bridge import owned_compute

    rows = owned_compute.inventory(home, None, None, offline=True)["resources"]
    return {row["name"]: row["compute"] for row in rows if row["kind"] == "lease"}


def shown(home):
    return {row["handle"]: row for row in compute_top.look(home)["machines"]}


@pytest.mark.parametrize("report", [listed, shown])
def test_a_list_looks_for_no_file_of_each_lease(twenty, report):
    assert list(report(twenty.home)) == twenty.names
    assert twenty.seen["config.toml"] <= 1 and twenty.seen["connections-off"] <= 1
    assert twenty.seen[".renewal-warning"] == twenty.seen[".work"] == 0


def test_the_list_still_shows_the_files_of_one_lease(twenty, monkeypatch):
    from dot_bridge import compute_lifecycle

    first, second, *rest = twenty.names
    (twenty.env / f"{first}.renewal-warning").touch()
    (twenty.env / f"{second}.work").touch()
    monkeypatch.setattr(compute_lifecycle, "holder", lambda path: dict(action="checkpoint", pid=1, since=1.0))
    found = listed(twenty.home)
    assert "could not record a lease renewal" in found[first]["warning"]
    assert found[second]["work"]["action"] == "checkpoint"
    assert not any("work" in found[name] for name in (first, *rest))
    assert not any("could not record" in (found[name].get("warning") or "") for name in (second, *rest))


@pytest.mark.parametrize("report", [listed, shown])
def test_a_list_asks_once_for_an_update_that_waits(twenty, monkeypatch, report):
    asked = []
    monkeypatch.setattr(compute_maintenance, "waiting_launcher", lambda: asked.append(1) or "Close it.")
    assert len(report(twenty.home)) == 20 and len(asked) == 1


def test_the_list_asks_for_ended_machines_only_if_there_are_any(twenty, monkeypatch):
    from dot_bridge import compute_revive

    asked = []

    class Listing:
        def __init__(self, *args, **options):
            asked.append(1)

        def running(self):
            return []

    monkeypatch.setattr(compute_revive, "Listing", Listing)
    (twenty.env / "released").mkdir()  # The receipts of all leases that ever ended.
    listed(twenty.home)
    assert not asked
    (twenty.env / "ended").mkdir()
    listed(twenty.home)
    assert asked == [1]


def test_the_pins_are_read_once_for_all_images(tmp_path, monkeypatch):
    from dot_bridge import compute_guest_bake as bake

    asked = Counter()
    for name in ("read_pins", "packaged_inputs"):
        real = getattr(bake, name)
        monkeypatch.setattr(bake, name, lambda name=name, real=real: asked.update([name]) or real())
    program = bake.Program()
    assert all(bake.older_image({"guest_inbox_core": "x"}, program)["state"] == "older" for _ in range(20))
    assert asked == {"read_pins": 1, "packaged_inputs": 1}


def test_a_read_of_the_leases_copies_no_record_the_slow_way(twenty, monkeypatch):
    from dot_bridge import compute_record
    from dot_bridge.env_access import Environments

    def slow(value):
        raise AssertionError(f"deepcopy of {type(value).__name__}")

    monkeypatch.setattr(compute_record, "deepcopy", slow)
    rows = Environments(twenty.home, None, None).records()
    assert list(rows) == twenty.names
    for row in rows.values():
        assert row.base == row and row.base["compute"] is not row["compute"]
        row["compute"]["keep"]["set_at"] = 2
        assert row.base["compute"]["keep"] == {"set_at": 1}


def test_a_copied_record_keeps_every_kind_of_value():
    from dot_bridge.compute_record import copied

    class Other(dict):
        pass

    value = {"a": [1, 2.5, None, True, "x", {"b": []}], "c": Other(d=[1]), "e": (1, [2])}
    found = copied(value)
    assert found == value and type(found["c"]) is Other
    found["a"][5]["b"].append(1)
    found["c"]["d"].append(2)
    found["e"][1].append(3)
    assert value == {"a": [1, 2.5, None, True, "x", {"b": []}], "c": {"d": [1]}, "e": (1, [2])}


def test_compute_top_loads_no_code_that_starts_guests(tmp_path):
    """It is 2000 lines and more, and each call of the command would read them."""
    import subprocess
    import sys

    code = (
        "import sys, time; from dot_bridge import compute_top; "
        "member = {'class': 'dot_draft', 'schema': 2, 'guest_options': {}, 'uml_identity': {'name': 'x'}}; "
        "row = dict(state='running', create_at=time.time(), compute=member); "
        "from pathlib import Path; one = compute_top.machine(Path(sys.argv[1]), 'p', 'env-' + '0' * 32, row, 1.0); "
        "assert one['kernel_started_old'] and 'NAME' in compute_top.table(dict(machines=[one], errors={})); "
        "print('dot_bridge.compute_guest' in sys.modules)"
    )
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True)
    assert done.stdout.strip() == "False", done.stderr
