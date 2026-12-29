# SPDX-License-Identifier: 0BSD
"""The step of every user: a home of the released 0.2.1 is read by this version, and by 0.2.1 again after this one."""

import json
import os
import subprocess
import sys

import home_021
import pytest
from test_compute_fleet import cloud as cloud

from dot_bridge import affinity, compute_draft, compute_fitness, compute_replace_old, dot_limits, events, gateway
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.env_access import Environments

OPTIONS = dict(scope="s", deadline=None, revision="rev", previous="", prefixes=[], outputs=[])


@pytest.fixture(scope="module")
def released(tmp_path_factory):
    return home_021.make(tmp_path_factory.mktemp("h"))


def cli(home, *words):
    argv = [sys.executable, "-m", "dot_bridge", "--codex-home", str(home), *words]
    env = {**os.environ, "CODEX_HOME": str(home)}
    return subprocess.run(argv, cwd=home, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)


def conversation(store, n, **options):
    return store.lock(fingerprint=f"{n + 10:064x}", explicit=f"conv-{n}", fallback=f"conv-{n}", **OPTIONS, **options)


def test_this_version_reads_all_of_it_and_changes_nothing(released, tmp_path):
    info = home_021.place(released[1], tmp_path)
    first, second, third = info["names"]
    registry = tmp_path / ".dot_bridge/env/leases.json"
    before = registry.read_bytes()
    run = cli(tmp_path, "compute", "list", "--offline", "--json")
    report = json.loads(run.stdout)
    assert run.returncode == 0 and not report["errors"], run.stderr
    leases = {row["compute"]["name"]: row["compute"] for row in report["resources"] if row["kind"] == "lease"}
    assert set(leases) == set(info["names"]) and leases[first]["kept_until"]
    rows = {row["compute"]["alias"]: row for row in Environments(tmp_path, None, None).records().values()}
    assert not any(compute_draft.other_build(row) for row in rows.values())
    assert [rows[name]["compute"].get("group", {}).get("name") for name in info["names"]] == ["crew", "crew", None]
    assert rows[third]["compute"]["assigned_to"] == "reader"
    assert list(rows[first]["compute"]["machine"]["jobs"].values()) == [["build", 0]]
    assert all(row["compute"]["speed"]["seconds"] for row in rows.values())
    assert not any(compute_fitness.verdict(row["compute"], row["compute"]["speed"]["at"]) for row in rows.values())
    assert "machine.new_disk" in json.dumps(events.read(tmp_path, 0), default=str)
    assert len(AnalyticsLedger(tmp_path).read_records()) == 30
    slow, fast = dot_limits.worker_estimate(tmp_path), dot_limits.repeated_estimate(tmp_path)
    assert slow["tokens"] == fast["tokens"] == sum(1050 + n for n in range(30))
    assert gateway._saved_settings(tmp_path)["port"] == 18123
    assert (tmp_path / ".dot_bridge/env/autostart.off").exists()
    assert registry.read_bytes() == before


def test_conversations_of_the_pool_go_on(released, tmp_path):
    home_021.place(released[1], tmp_path)
    store = affinity.Affinity(tmp_path / ".dot_bridge/pools/fixture")
    for n in range(3):
        with conversation(store, n) as conv:
            assert conv.generation and (conv.route.account, conv.route.binding) == ("acct-a", f"b{n}")
            assert conv.window == 272000 and bool(conv.route.intent) == (n == 2)
            assert conv.route.open_clock is None and not conv.route.placed_at
    assert store.health("acct-a").success and store.health("acct-b").until


@pytest.fixture
def returned(released, cloud):
    """The same home after this version has worked in it: a new fleet, a replaced machine and a moved conversation."""
    info = home_021.place(released[1], cloud.home)
    cloud.leases = 100
    report, code = cloud.up("new", "--count", "3")
    assert code == 0, report
    for handle, row in cloud.manager.records().items():
        if "create_at" not in row:  # The stand-in leaves these out. A lease has them.
            made = dict(create_at=row["created"], environment_id=handle.replace("env-", "e"))
            cloud.manager._store(handle, {**row, **made})
    rows = cloud.manager.records()
    handles = {row["compute"]["alias"]: handle for handle, row in rows.items()}
    old, new = handles[info["names"][1]], handles[sorted(report["given_out"])[0]]
    item = dict(id="a" * 24, handle=old, disk="disk", files={"work": "a" * 64}, winner="s")
    item["candidates"] = {"s": {"handle": new, "disk": "disk2"}}
    compute_replace_old.retain(rows, item, rows[old]["compute"])
    rows[new]["compute"]["replacement_receipt"] = item["id"]
    for handle in (old, new):
        cloud.manager._store(handle, rows[handle])
    store = affinity.Affinity(cloud.home / ".dot_bridge/pools/fixture")
    with conversation(store, 0) as conv:
        clock = dict(since=1.0, wall=1.0, boot="b", mono=1.0, renewed=False)
        route = affinity.replace(conv.route, placed_at=5.0, open_since=1.0, open_clock=clock)
        conv.save(route, response="resp-new")
    gateway.claim_release(cloud.home)
    cause = dict(at=1.0, since=1.0, seconds=9.0, ratio=4.0)
    events.publish(cloud.home, "machine.unfit", "new-1", dict(slow=cause, handle=new))
    events.publish(cloud.home, "lease.renewed", "new-1")
    events._flush(5)
    return cloud, info, old, new


READ = """
import json
from pathlib import Path
from dot_bridge import affinity, compute_draft, events, gateway
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.env_access import Environments

home, other = Path(sys.argv[1]), sys.argv[2]
manager = Environments(home, None, None)
rows = manager.records()
out = dict(names={h: r["compute"]["alias"] for h, r in rows.items()})
out["foreign"] = [h for h, r in rows.items() if compute_draft.other_build(r)]
row = manager.record(other)
row["compute"]["assigned_to"] = "older"
manager._store(other, row)
store = affinity.Affinity(home / ".dot_bridge/pools/fixture")
options = dict(scope="s", deadline=None, revision="rev", previous="", prefixes=[], outputs=[])
found = []
for n in range(3):
    with store.lock(fingerprint=f"{n + 20:064x}", explicit=f"conv-{n}", fallback=f"conv-{n}", **options) as conv:
        found.append([conv.route.account, conv.route.binding, conv.response])
        conv.save(conv.route, response=f"back-{n}")
out["conversations"] = found
events.publish(home, "machine.lost", "work-1")
events._flush(5)
out["events"] = [row["kind"] for row in events.read(home, 0)]
out["turns"] = len(AnalyticsLedger(home).read_records())
out["port"] = gateway._saved_settings(home)["port"]
try:
    gateway.claim_release(home)
    out["refused"] = None
except Exception as exc:
    out["refused"] = getattr(exc, "code", str(exc))
print(json.dumps(out))
"""


def test_the_previous_release_goes_on_after_this_one(released, returned):
    """Also with a machine from before a replacement and with the measurements that only this version knows."""
    cloud, info, old, new = returned
    before = cloud.manager.records()
    other = next(handle for handle in before if handle not in (old, new))
    out = json.loads(home_021.run_older(released[0], READ, cloud.home, other))
    assert out["names"] == {handle: row["compute"]["alias"] for handle, row in before.items()}
    assert out["foreign"] == [] and len(out["names"]) == 6
    assert [row[:2] for row in out["conversations"]] == [["acct-a", f"b{n}"] for n in range(3)]
    assert out["conversations"][0][2] == "resp-new" and out["turns"] == 30 and out["port"] == 18123
    # This version kept the same number until the release step, so only then an older gateway asks for the option.
    from dot_bridge import __version__

    assert out["refused"] == (None if __version__ == "0.2.1" else "older_release")
    assert out["events"][-3:] == ["machine.new_disk", "lease.renewed", "machine.lost"]
    # What the older one wrote is there, and it took nothing of the newer records away.
    after = cloud.manager.records()
    before[other]["compute"]["assigned_to"] = "older"
    assert after == before
    assert after[old]["compute"]["replacement_old"]["new"] == new
    store = affinity.Affinity(cloud.home / ".dot_bridge/pools/fixture")
    with conversation(store, 0) as conv:
        assert (conv.response, conv.route.account) == ("back-0", "acct-a")


def test_the_timer_of_the_previous_release_lets_a_kept_machine_end_only_without_the_guard(released, returned):
    """The updater refuses the way back as long as the guard is there. `compute keep NAME-old --off` takes it away."""
    from dot_bridge import compute_lifecycle

    cloud, _, old, _ = returned
    code = """
from pathlib import Path
from dot_bridge import compute_lifecycle as life
from dot_bridge.env_access import Environments
row = Environments(Path(sys.argv[1]), None, None).record(sys.argv[2])
grant = row["compute"]["grant"]
print(life.is_kept(row, grant), life.renewal_due(row, grant, grant - 300))
"""
    assert home_021.run_older(released[0], code, cloud.home, old).split() == ["True", "True"]
    row = cloud.manager.record(old)
    row["compute"]["keep"] = compute_lifecycle.keep_request(off=True)
    cloud.manager._store(old, row)
    assert home_021.run_older(released[0], code, cloud.home, old).split() == ["False", "False"]


def test_the_command_line_of_the_previous_release_lists_the_home(released, returned):
    cloud, info, old, new = returned
    code = "sys.argv = ['dot_bridge', '--codex-home', sys.argv[1], 'compute', 'list', '--offline', '--json']\n"
    code += "from dot_bridge.__main__ import run\nraise SystemExit(run())\n"
    report = json.loads(home_021.run_older(released[0], code, cloud.home))
    assert not report["errors"]
    leases = {row["name"]: row["state"] for row in report["resources"] if row["kind"] == "lease"}
    assert leases == dict.fromkeys(cloud.manager.records(), "running")
