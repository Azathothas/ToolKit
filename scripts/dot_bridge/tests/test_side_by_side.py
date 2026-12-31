# SPDX-License-Identifier: 0BSD
"""A release before 0.2.0 on the same home, for example under a tool that extends its drafts. It does not know the
outputs of a leased machine, so its cleanup must leave such a machine alone. The old code runs from its tags, each time
in a process of its own."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import history
import pytest
from filelock import FileLock
from test_compute_draft import HANDLE
from test_compute_draft import lease as lease
from test_compute_lifecycle import collection, zip_bytes
from test_config_listing import config
from test_draft_slot_refusal import Listed
from test_h6_update import update as update
from test_lease_repair import machine as machine
from test_setup_recipe import TAG, setup_of
from test_steady_start import start as start
from test_w3_c import FakeBackend

from dot_bridge import compute_lifecycle, compute_maintenance, env_access, updater
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import BridgeError
from dot_bridge.release_layout import VERSIONS

OLD = ("0.1.17", "0.1.19")
RELEASED_KIT = "e0e55406060d05e4a6411d4bc44004cb2ea703909ad1a716358a76aac8ee4984"  # PinnedSha256, 0.2.1 and 0.2.2
NEIGHBOUR = "env-" + "e" * 32
# How often each process writes the lease map. A long run sets it higher.
WRITES = int(os.environ.get("SIDE_BY_SIDE_WRITES", "60"))


@pytest.fixture(scope="module")
def releases(tmp_path_factory):
    """The folder of each old release. Without its tag a test is never passed."""
    found = {}

    def folder(release):
        history.need(TAG + release)
        if release not in found:
            place = tmp_path_factory.mktemp("v" + release.replace(".", ""))
            found[release] = history.unpack(place, TAG + release, "src/dot_bridge", "cloud_worker")
        return found[release]

    return folder


def process(folder, code, *args):
    argv = [sys.executable, "-IB", "-c", code, *map(str, args)]
    pipe = subprocess.PIPE
    return subprocess.Popen(argv, cwd=folder, stdin=pipe, stdout=pipe, stderr=pipe, text=True, encoding="utf8")


def answer(proc, send=""):
    out, err = proc.communicate(send, timeout=300)
    assert proc.returncode == 0, err[-2000:]
    return json.loads(out.splitlines()[-1])


HEAD = """import json,sys,time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from dot_bridge import env_access as e
from dot_bridge.errors import BridgeError
home = Path(sys.argv[2])
"""

ACT = (
    HEAD
    + """
act, handle, neighbour = sys.argv[3:6]
calls = []
class Service:
    def __enter__(self): return self
    def __exit__(self, *exc): pass
    def list_computers(self, *a, **kw): return {"items": []}
    def unary(self, method, request=None, **kw):
        name, request = method.split("/")[-1], request or {}
        env = (request.get("environment_ids") or {}).get("values", [None])[0]
        calls.append([name, env or request.get("environment_id") or request.get("draft_id")])
        if name == "ReadOnboardingDraft":
            return {"config": {"draft": {"id": "draft", "revision": 17}}}
        if name == "ReadEnvironmentStatuses":
            gone = env == "machine" and any(c[0] == "DiscardOnboardingDraft" for c in calls)
            status = "ENVIRONMENT_REGISTRY_STATUS_" + ("OFFLINE" if gone else "CONNECTED")
            seen = {"phase": "deleted" if gone else "running"}
            return {"data": {"values": [{"environmentId": env, "status": status, "observations": seen}]}}
        return {}
both = Service()
m = e.Environments(home, both, both)
try:
    if act == "doctor":  # The entry of the command, with the clients that it makes itself replaced.
        from dot_bridge import asb, auth, backend
        auth.AuthManager = lambda *a, **kw: None
        asb.AsbClient = backend.DotsBackendClient = lambda *a, **kw: both
        options = dict(local_only=False, allow_direct_refresh=False, base_url=None, asb_url=None)
        done = e.doctor_cleanup(home, SimpleNamespace(**options))
    else:
        done = m.stop(handle) if act == "stop" else m.gc()
except BridgeError as exc:
    done = {"refused": exc.code}
# What the tool does for its own draft, right beside that.
both.unary("EnvironmentService/ResumeManagedEnvironment", {"environment_id": m.target(neighbour).env_id})
print(json.dumps([calls, done], default=str))"""
)


def reserve(home, handle, ident):
    slot = ContainerLock.compute(home / ".dot_bridge" / "compute" / "offline", ident)
    slot.acquire(client="env", session=handle, worker=handle)
    return slot


def draft(ident, machine, **over):
    row = dict(mode="draft", state="running", created=time.time(), account="offline", owner=None, create_intent=True)
    return row | dict(environment_config_id=ident, environment_id=machine, draft_id="draft") | over


def leases(home):
    path = home / ".dot_bridge" / "env" / "leases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize("release", OLD)
@pytest.mark.parametrize("act", ["gc", "doctor", "stop"])
@pytest.mark.parametrize("state", ["running", "cleanup_pending", "of_a_later_release"])
@pytest.mark.parametrize("marked", [True, False])
def test_an_older_release_never_ends_a_machine_with_outputs(tmp_path, releases, release, act, state, marked):
    home = tmp_path / "home"
    slot, _ = reserve(home, HANDLE, "asenvcfg_one"), reserve(home, NEIGHBOUR, "asenvcfg_two")
    row = draft("asenvcfg_one", "machine", state=state, compute={"final_copy": False, "outputs": ["out/\u00fc"]})
    if marked:
        row["identity_conflict"] = env_access.OTHER_RELEASES
    beside = draft("asenvcfg_two", "extended", unknown={"field": [1, 2.5, None, "\u00fc"]})
    leases(home).write_text(json.dumps({HANDLE: row, NEIGHBOUR: beside}), encoding="utf8")
    folder = releases(release)
    calls, _ = answer(process(folder, ACT, folder / "src", home, act, HANDLE, NEIGHBOUR))
    now = json.loads(leases(home).read_text(encoding="utf8"))
    assert now[NEIGHBOUR] == beside and ["ResumeManagedEnvironment", "extended"] in calls
    ended = any(name == "DiscardOnboardingDraft" for name, _ in calls)
    if marked:
        assert not ended and slot.owns(HANDLE)
        assert now[HANDLE].keys() >= row.keys() and all(now[HANDLE][k] == row[k] for k in row.keys() - {"state"})
        # A stop is only noted. The lease timer then copies the outputs and ends the machine.
        assert now[HANDLE]["state"] == ("running" if state == "running" and act != "stop" else "cleanup_pending")
    else:
        assert ended == (HANDLE not in now) == (act == "stop" or state != "running")


def test_every_leased_machine_carries_the_mark_and_reports_no_conflict(start):
    assert start.run()["worker"] == HANDLE
    row = start.m.record(HANDLE)
    assert row["identity_conflict"] == env_access.OTHER_RELEASES
    assert "conflict" not in env_access.cleanup_report(row, HANDLE)["recovery"]
    # A machine of a test build has no mark until something writes its row.
    rows = json.loads(start.m.path.read_text())
    del rows[HANDLE]["identity_conflict"]
    start.m.path.write_text(json.dumps(rows))
    start.m._store(HANDLE, start.m.record(HANDLE))
    assert start.m.record(HANDLE)["identity_conflict"] == env_access.OTHER_RELEASES


START = (
    HEAD
    + """
from filelock import FileLock, Timeout
from dot_bridge import cloud_worker_env as c
go, configs, stores, stage = Path(sys.argv[3]), json.loads(sys.stdin.readline()), [], sys.argv[4]
def hold():
    go.with_name("reached").touch()
    time.sleep(600)
c.SOURCE_DIR = Path("cloud_worker").resolve()
def unary(method, request=None, **kw):
    name = method.split("/")[-1]
    if name == "CreateOnboardingDraft":
        go.with_name("asked").touch()
        if stage == "unanswered":
            hold()
        return {"draftId": "draft1", "environmentId": "machine1"}
    return {"data": {"values": configs}} if name == "ListConfigs" else {"config": configs[0]}
def wait(self, env, **kw):
    while not go.exists():
        time.sleep(0.01)
    return {"status": "connected", "phase": "running"}
store = e.Environments._store
def noted(self, worker, row):
    try:
        with FileLock(str(self.path.parent / (worker + ".lock")), timeout=0):
            stores.append([(row or {}).get("state"), False])
    except Timeout:
        stores.append([(row or {}).get("state"), True])
    return store(self, worker, row)
create = e.Environments._create
def begin(self, *a):
    if stage == "before":
        hold()
    return create(self, *a)
e.Environments._create = begin
e.Environments._store, e.Environments._wait = noted, wait
try:
    from dot_bridge import found_container
    found_container.mark = lambda *a: None
except ImportError:
    pass
both = SimpleNamespace(unary=unary, list_computers=lambda *a, **kw: {"items": []})
worker = e.Environments(home, both, both).start(draft=True)["worker"]
print(json.dumps([worker, stores]))"""
)


@pytest.mark.parametrize("release", OLD)
@pytest.mark.parametrize("killed", ["no", "before", "unanswered", "made"])
def test_a_start_that_is_still_under_way_is_never_taken(request, tmp_path, releases, release, killed):
    """`killed`: the stage in which the old process ends. It has not asked for a machine yet, it has no answer, or it
    has its machine. Each start is held in its stage, so a slow computer does not choose another one."""
    folder, home, go = releases(release), tmp_path / "home", tmp_path / "go"
    (tmp_path / "setup").mkdir()
    script, skill, _ = setup_of(tmp_path / "setup", TAG + release)
    offer = config("dot-bridge vm-pool 2", "two", install_script=script, start_skill=skill)
    asb = Listed(offer)
    manager = env_access.Environments(home, FakeBackend(), asb)
    proc = process(folder, START, folder / "src", home, go, killed)
    request.addfinalizer(proc.kill)
    proc.stdin.write(json.dumps([offer]) + "\n")
    proc.stdin.flush()
    looks, end = 0, time.monotonic() + 120

    def staged():
        if killed in ("before", "unanswered"):
            return (tmp_path / "reached").exists()
        return any(row.get("environment_id") == "machine1" for row in manager.records().values())

    while looks < 25 or not staged():
        assert time.monotonic() < end and proc.poll() is None, proc.stderr.read()[-2000:]
        for worker in manager.records():
            before = manager.records()[worker]
            report = manager.gc()
            assert before["state"] == "starting" and report["active"] == [worker] and not report["released"]
            assert manager.records()[worker]["state"] == "starting" and not asb.stopped
            looks += 1
    if killed != "no":
        # Nobody works on it any more. This release finishes it, as the old one would.
        proc.kill()
        proc.communicate()
        assert (tmp_path / "asked").exists() == (killed != "before")
        if killed == "unanswered":
            # A machine can be there, and nobody knows it yet. The lease stays until that is known.
            for _ in range(3):
                report = manager.gc()
                assert report["pending"] == [worker] and not report["released"] and not asb.stopped
            assert manager.records()[worker]["create_intent"]
            return
        while manager.records():
            assert time.monotonic() < end
            manager.gc()
            time.sleep(0.1)
        assert asb.stopped == ({"machine1"} if killed == "made" else set())
        return
    go.touch()
    worker, stores = answer(proc)
    assert stores[0] == ["starting", True] and stores[-1] == ["running", True] and all(held for _, held in stores)
    assert manager.gc()["active"] == [worker] and manager.records()[worker]["state"] == "running" and not asb.stopped


WRITER = (
    HEAD
    + """
import hashlib, random
seed, count, leased = sys.argv[3], int(sys.argv[4]), sys.argv[5] == "leased"
m, rnd, mine = e.Environments(home, None, None), random.Random(seed), {}
out = dict(add=0, extend=0, remove=0, refused=[], broken=[], failed_reads=0, longest_read_s=0.0, others_wrote=0)
out["empty_reads"] = 0
seen = None
plain = lambda value: json.loads(json.dumps(value))
def read():
    begun = time.monotonic()
    while True:
        try:
            rows = m.records()
            if rows:
                break
            out["empty_reads"] += 1  # The map always has rows here.
        except BridgeError:
            out["failed_reads"] += 1  # On Windows a read can meet the moment of a replacement.
    out["longest_read_s"] = max(out["longest_read_s"], round(time.monotonic() - begun, 3))
    return rows
print("ready", flush=True)
sys.stdin.readline()
for n in range(count):
    time.sleep(rnd.random() / 25)  # A waiting process looks for the lock every 50 ms. Without a pause one keeps it.
    rows = read()
    if wrong := {h: rows.get(h) for h, row in mine.items() if plain(rows.get(h)) != row}:
        again = m.records()
        still = sum(plain(again.get(h)) != mine[h] for h in wrong)
        absent = sum(row is None for row in wrong.values())
        out["broken"].append(dict(turn=n, rows=len(rows), mine=len(mine), absent=absent, wrong=len(wrong), still=still))
    others = plain({h: row for h, row in rows.items() if h not in mine})
    out["others_wrote"] += seen is not None and others != seen  # Between two writes of this process.
    seen = others
    act = "add" if len(mine) < 4 else rnd.choice(("add", "extend", "extend", "extend", "remove"))
    act = "remove" if act == "add" and len(mine) > 12 else act
    handle = "env-" + hashlib.md5(f"{seed} {n}".encode()).hexdigest() if act == "add" else rnd.choice(sorted(mine))
    if act == "add":
        row = dict(mode="draft", state="running", created=time.time(), account="offline", owner=None, note="\u00fc " + seed)
        row.update(environment_id=f"machine {n}", draft_id=f"draft {n}", create_intent=True, more={"a": [1, 2.5, None]})
        if leased and n % 2:
            row["compute"] = {"generation": handle, "grant": 1.5, "outputs": ["out/\u00fc"], "admission_revision": 0}
    elif act == "extend":
        row = rows[handle]
        row.get("compute", row)["grant"] = time.time()
        row["extended"] = n
    else:
        row = None
    try:
        m._store(handle, row)
    except Exception as exc:
        out["refused"].append(f"{act}: {type(exc).__name__}: {exc}"[:200])
        continue
    out[act] += 1
    if row is None:
        mine.pop(handle)
    else:
        mine[handle] = plain(row)
print(json.dumps([out, mine]))"""
)


def test_releases_that_write_at_the_same_moment_lose_no_row_and_no_field(tmp_path, releases):
    home = tmp_path / "home"
    others = {
        NEIGHBOUR: draft("asenvcfg_two", "one", unknown={"deep": {"\u00fc": [None, 1.5, True]}}),
        "env-" + "d" * 32: draft("asenvcfg_six", "two", state="of_a_later_release", later=2**60),
        "env-" + "c" * 32: dict(mode="fork", state="unverified_stopped", reservation_released=True, account="offline"),
        HANDLE: draft("asenvcfg_one", "three", state="cleanup_pending", compute={"final_copy": False, "schema": 99}),
    }
    leases(home).write_text(json.dumps(others), encoding="utf8")
    writers = {}
    for release in OLD:
        folder = releases(release)
        writers[release] = process(folder, WRITER, folder / "src", home, release, WRITES, "plain")
    here = Path(env_access.__file__).parents[1]
    writers["this one"] = process(tmp_path, WRITER, here, home, "this", WRITES, "leased")
    assert all(proc.stdout.readline() == "ready\n" for proc in writers.values())
    for proc in writers.values():
        proc.stdin.write("go\n")
        proc.stdin.flush()
    expected = dict(others)
    for name, proc in writers.items():
        out, mine = answer(proc)
        print(name, json.dumps(out))
        assert not out["refused"] and not out["broken"] and out["add"] + out["extend"] + out["remove"] == WRITES
        assert out["others_wrote"] > WRITES // 4  # They really took turns.
        # An old release takes a file that Windows is replacing for an empty one. It stores nothing from such a read.
        assert name in OLD or not out["empty_reads"]
        expected |= mine
    assert json.loads(leases(home).read_text(encoding="utf8")) == expected
    # The checks of this release refuse no row that an old one wrote.
    manager = env_access.Environments(home, None, None)
    for worker, row in manager.records().items():
        manager._store(worker, row)
        saved = json.loads(json.dumps(manager.record(worker)))
        for key in ("managed_started_at", "managed_start_source"):  # The time report notes the start of an older lease.
            saved.pop(key, None)
            expected[worker].pop(key, None)
        assert worker == HANDLE or saved == expected[worker]


def test_a_lease_map_that_is_missing_for_a_moment_is_not_empty(tmp_path, monkeypatch):
    """On Windows the file has no name for a moment while another process replaces it. Every writer holds the lock."""
    home = tmp_path / "home"
    manager = env_access.Environments(home, None, None)
    assert manager.records() == {} and not home.exists()  # A new home: nothing is made.
    row = draft("asenvcfg_one", "machine")
    leases(home)
    manager._store(HANDLE, row)
    away, waits = manager.path.with_suffix(".away"), []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            away.rename(manager.path)

    monkeypatch.setattr(env_access.time, "sleep", wait)
    with FileLock(manager.lock.lock_file):  # Another process writes.
        manager.path.rename(away)
        assert manager.records() == {HANDLE: row} and len(waits) == 2
        manager.path.rename(away)
        # It stays away. Whether there are leases is unknown then, and that is never an empty list.
        monkeypatch.setattr(env_access, "FIRST_STORE_S", 0)
        with pytest.raises(BridgeError) as unknown:
            manager.records()
        assert unknown.value.code == "busy" and "no lease list" in str(unknown.value)
    waits.clear()
    assert manager.records() == {} and not waits  # Nobody writes, so the file is really gone.


class Killed(BaseException):
    pass


@pytest.mark.parametrize("moment", ["before the request is removed", "before the work begins"])
def test_a_probe_that_dies_after_a_stored_stop_loses_nothing(lease, monkeypatch, moment):
    """The stop moves from its own file into the row. Whoever comes next copies the outputs and ends the machine."""
    m = lease.m
    slot = reserve(m.home, HANDLE, lease.row["environment_config_id"])
    monkeypatch.setattr(m, "_reservation", lambda row: slot)
    row = m.record(HANDLE)
    row["compute"]["reservation"] = dict(slot.holder())
    m._store(HANDLE, row)
    collection(lease, zip_bytes(data=b"early"))
    assert compute_lifecycle.command(m, "checkpoint", HANDLE)[1] == 0
    later = zip_bytes(data=b"written later")  # Made once: a second one can have another time in it.
    collection(lease, later)
    request = m._stop_request(HANDLE)
    request.write_text("1")

    def die(*args, **kw):
        raise Killed

    with monkeypatch.context() as patch, pytest.raises(Killed):
        if moment == "before the work begins":
            patch.setattr(m, "_stop", die)
        else:
            patch.setattr(m, "_stop_request", lambda worker: SimpleNamespace(exists=lambda: True, unlink=die))
        m._check_lease(HANDLE, m.record(HANDLE))
    assert m.record(HANDLE)["state"] == "cleanup_pending" and slot.owns(HANDLE)
    assert all(c.args[0] != "DISCARD_ONBOARDING" for c in lease.service._call.call_args_list)
    # The lease timer after its restart.
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    monkeypatch.setattr(m, "_wait", lambda *a, **kw: {"phase": "deleted"})
    assert m._check_lease(HANDLE, m.record(HANDLE))
    copies = [path.read_bytes() for path in m.home.rglob("*.zip")]
    assert later in copies
    assert any(c.args[0] == "DISCARD_ONBOARDING" for c in lease.service._call.call_args_list)
    assert m.record(HANDLE) is None and not slot.owns(HANDLE) and not request.exists()


@pytest.mark.parametrize("tag, ask, goes", [("0.1.19", None, False), ("0.1.19", False, False), ("0.1.19", True, True)])
def test_the_way_back_names_the_machines_that_nobody_would_look_after(update, monkeypatch, tag, ask, goes):
    args, root, home, launcher = update
    monkeypatch.setattr(updater, "release", lambda _: TAG + tag)
    row = draft("asenvcfg_one", "machine", compute={"alias": "box"})
    released = draft("asenvcfg_two", "two", reservation_released=True, compute={"alias": "gone"})
    leases(home).write_text(json.dumps({HANDLE: row, NEIGHBOUR: released, "env-" + "f" * 32: draft("x", "plain")}))
    asked = []
    report = updater.update_release(args, ask=None if ask is None else lambda text: asked.append(text) or ask)
    assert [machine["name"] for machine in report["leased_machines"]] == ["box"]
    assert (root / VERSIONS).exists() == goes == ("error" not in report)
    if not goes:
        assert "Nothing was changed" in report["error"] and str(launcher) in report["error"]
        assert "compute" in report["error"] and "down" in report["error"] and "box" in report["error"]
    assert all("nobody renews box" in text and "6 hours" in text for text in asked)


@pytest.mark.parametrize("ask, goes", [(None, False), (False, False), (True, True)])
def test_the_way_back_names_the_machines_that_an_older_timer_never_lets_end(update, monkeypatch, ask, goes):
    args, root, home, launcher = update
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.2.1")
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.2", None))
    old = dict(alias="dev-old", grant=1_800_000_000, replacement_old={"id": "a"})
    guard = {"until": None, "replacement_guard": "a"}
    rows = {
        HANDLE: draft("asenvcfg_one", "one", compute=dict(old, keep=guard)),
        NEIGHBOUR: draft("asenvcfg_two", "two", compute={"alias": "dev"}),
        # Its owner has decided about this one already.
        "env-" + "f" * 32: draft("asenvcfg_six", "six", compute=dict(old, alias="off-old", keep={"off": True})),
    }
    leases(home).write_text(json.dumps(rows))
    asked = []
    report = updater.update_release(args, ask=None if ask is None else lambda text: asked.append(text) or ask)
    assert [machine["name"] for machine in report["kept_machines"]] == ["dev-old"]
    assert (root / VERSIONS).exists() == goes == ("error" not in report)
    if not goes:
        words = re.sub("['\"]", "", report["error"])  # Each system quotes a command in its own way.
        assert "Nothing was changed" in words and "dev-old (ends 2027-01-15T08:00:00" in words
        assert "compute down dev-old" in words and "compute keep dev-old --off" in words and "off-old" not in words
    assert all("again and again" in text for text in asked)


@pytest.mark.parametrize("tag, dry_run, told", [("0.2.0", True, True), ("0.2.1", True, True), ("0.2.2", False, False)])
@pytest.mark.parametrize("guard", ["a", "v2-a"])
def test_only_an_older_timer_holds_back_for_a_kept_machine(update, monkeypatch, tag, dry_run, told, guard):
    told = told or tag == "0.2.2" and guard == "v2-a"
    args, root, home, _ = update
    args.dry_run = dry_run
    monkeypatch.setattr(updater, "release", lambda _: TAG + tag)
    member = dict(alias="dev-old", replacement_old={"id": "a"}, keep={"until": None, "replacement_guard": guard})
    leases(home).write_text(json.dumps({HANDLE: draft("asenvcfg_one", "machine", compute=member)}))
    report = updater.update_release(args)
    assert ("dev-old" in report.get("warning", "")) == ("kept_machines" in report) == told
    assert ("error" in report) == (told and not dry_run)
    if told and not dry_run:
        assert "Nothing was changed" in report["error"] and not (root / VERSIONS).exists()


@pytest.mark.parametrize("broken", ["one record", "the file"])
def test_a_record_that_cannot_be_read_stops_the_way_back(update, monkeypatch, broken):
    """It can be a machine with files, and nobody would hear that it is left alone."""
    args, root, home, launcher = update
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.1.19")
    monkeypatch.setattr(env_access, "REGISTRY_READ_WAIT_S", 0)
    text = json.dumps({HANDLE: {"mode": "of a later release", "compute": {"alias": "box"}}})
    leases(home).write_text(text if broken == "one record" else text[:-9])
    report = updater.update_release(args, ask=lambda text: True)
    assert "cannot be read" in report["error"] and "Nothing was changed" in report["error"]
    assert (HANDLE if broken == "one record" else "the list of all leases") in report["error"]
    assert re.search(r"compute\W+list", report["error"]) and str(launcher) in report["error"]
    assert not (root / VERSIONS).exists()


@pytest.mark.parametrize("tag, dry_run", [("0.1.19", True), ("0.2.0", False), ("2.0.0", False)])
def test_only_a_real_way_back_is_held(update, monkeypatch, tag, dry_run):
    args, root, home, _ = update
    args.dry_run = dry_run
    monkeypatch.setattr(updater, "release", lambda _: TAG + tag)
    leases(home).write_text(json.dumps({HANDLE: draft("asenvcfg_one", "machine", compute={"alias": "box"})}))
    report = updater.update_release(args)
    assert "error" not in report and ("nobody renews box" in report.get("warning", "")) == dry_run


@pytest.mark.parametrize("target", ["0.2.1", "0.2.2"])
@pytest.mark.parametrize("dry_run,consent", [(True, None), (False, None), (False, True)])
def test_downgrade_names_guests_with_incompatible_or_unconfirmed_kits(update, monkeypatch, target, dry_run, consent):
    from dot_bridge import compute_guest

    args, root, home, launcher = update
    args.dry_run = dry_run
    monkeypatch.setattr(updater, "release", lambda _: TAG + target)

    def row(name, **member):
        return draft("asenvcfg_one", "one", compute=dict(alias=name, guest_options={}, **member))

    records = {
        HANDLE: row("current", guest_kit=compute_guest.KIT_DIGEST),
        NEIGHBOUR: row("earlier", guest_kit=RELEASED_KIT),
        "env-" + "b" * 32: row("pending", guest_kit="unconfirmed"),
        "env-" + "c" * 32: draft("asenvcfg_two", "two", compute={"alias": "plain"}),
        "env-" + "d" * 32: dict(row("released", guest_kit=compute_guest.KIT_DIGEST), reservation_released=True),
    }
    leases(home).write_text(json.dumps(records))
    asked = []
    report = updater.update_release(args, ask=(lambda message: asked.append(message) or consent) if consent else None)
    assert {r["name"]: r["kit"] for r in report["guest_kits"]} == {"current": "incompatible", "pending": "unconfirmed"}
    assert "current" in report["warning"] and "pending" in report["warning"]
    assert "dot-bridge-v0.2.4" in report["warning"]
    assert bool(asked) == bool(consent)
    assert ("error" in report) == (not dry_run and not consent)
    assert (root / VERSIONS / "current").exists() == bool(consent)


@pytest.mark.parametrize(
    "base,target,expected",
    [("0.2.4", "0.2.0", True), ("0.2.1", "0.2.2", False), ("0.2.2", "0.2.2", False)],
)
def test_only_a_downgrade_checks_the_target_guest_kit(update, monkeypatch, base, target, expected):
    args, _, home, _ = update
    monkeypatch.setattr(updater, "base_version", lambda *_: (base, None))
    monkeypatch.setattr(updater, "release", lambda _: TAG + target)
    records = {
        HANDLE: draft(
            "asenvcfg_one",
            "one",
            compute=dict(alias="earlier", guest_options={}, guest_kit=RELEASED_KIT),
        ),
        NEIGHBOUR: draft("asenvcfg_two", "two", compute=dict(alias="pending", guest_options={})),
    }
    leases(home).write_text(json.dumps(records))
    report = updater.update_release(args)
    assert ("error" in report) == expected, report.get("error")
    assert {r["name"]: r["kit"] for r in report.get("guest_kits", [])} == (
        {"earlier": "incompatible", "pending": "unconfirmed"} if expected else {}
    )


def test_downgrade_reads_each_profile_once_and_lists_only_surviving_guests(update, monkeypatch):
    from dot_bridge import compute_guest

    args, root, home, _ = update
    other = home.parent / "second"
    discovered = [SimpleNamespace(codex_home=other), SimpleNamespace(codex_home=home)]
    monkeypatch.setattr(
        updater, "resolve_profile", lambda **kw: SimpleNamespace(codex_home=home, discovered=discovered)
    )
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.2.2")
    reads = []
    read = env_access.Environments._read_lease_map

    def counted(manager):
        reads.append(manager.home)
        return read(manager)

    monkeypatch.setattr(env_access.Environments, "_read_lease_map", counted)
    guest = dict(guest_options={}, guest_kit=compute_guest.KIT_DIGEST)
    rows = {f"env-{i:032x}": draft("config", "machine", compute={**guest, "alias": f"lease-{i}"}) for i in range(200)}
    leases(other).write_text(json.dumps(rows))
    leases(home).write_text(
        json.dumps(
            {
                HANDLE: draft("config", "deleted", last_phase="deleted", compute=guest),
                NEIGHBOUR: draft("config", "older", compute={"guest_options": {"alias": "old-name"}}),
            }
        )
    )
    report = updater.update_release(args)
    assert sorted(reads) == sorted([home, other]) and not (root / VERSIONS / "current").exists()
    expected = {(f"lease-{i}", str(other), "incompatible") for i in range(200)}
    assert {(r["name"], r["home"], r["kit"]) for r in report["guest_kits"]} == expected | {
        ("old-name", str(home), "unconfirmed")
    }


@pytest.mark.parametrize(
    "field,value",
    [("publication", ["invalid-field-content"]), ("publication", {"recipe": []}), ("alias", ["invalid-field-content"])],
)
def test_a_damaged_guest_field_is_safe_to_report(update, monkeypatch, field, value):
    args, root, home, launcher = update
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.2.2")
    leases(home).write_text(json.dumps({HANDLE: draft("config", "one", compute={"guest_options": {}, field: value})}))
    report = updater.update_release(args)
    assert "error" in report and not (root / VERSIONS / "current").exists()
    assert "invalid-field-content" not in report["error"]
    look = updater.command_line([launcher, "--codex-home", home, "compute", "list"])
    assert look in report["error"] or report.get("guest_kits") == [
        {"name": HANDLE, "home": str(home), "kit": "unconfirmed"}
    ]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory search permissions")
def test_an_inaccessible_discovered_home_stops_a_downgrade(update, monkeypatch):
    args, root, home, _ = update
    parent = home.parent / "private"
    other = parent / "profile"
    leases(other).write_text("{}")
    monkeypatch.setattr(
        updater,
        "resolve_profile",
        lambda **kw: SimpleNamespace(codex_home=home, discovered=[SimpleNamespace(codex_home=other)]),
    )
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.2.2")
    parent.chmod(0)
    try:
        if os.access(other, os.R_OK):
            pytest.skip("directory permissions are bypassed by this user")
        result = updater.update_release(args, ask=lambda message: True)
    finally:
        parent.chmod(0o700)
    assert str(other) in result["error"] and "compute list" in result["error"]
    assert not (root / VERSIONS / "current").exists()


@pytest.mark.parametrize("options,goes", [([], False), (["--force"], False), (["--dry-run"], False), (["--yes"], True)])
def test_downgrade_consent_without_a_terminal(update, monkeypatch, capsys, options, goes):
    from dot_bridge.cli import main

    _, root, home, _ = update
    target = TAG + "0.2.2"
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: target)
    leases(home).write_text(json.dumps({HANDLE: draft("config", "one", compute={"guest_options": {}})}))
    code = main(["--codex-home", str(home), "update", "--to", target, "--json", *options])
    report = json.loads(capsys.readouterr().out)
    assert report["guest_kits"] == [{"name": HANDLE, "home": str(home), "kit": "unconfirmed"}]
    assert code == (0 if goes or "--dry-run" in options else 1)
    assert (root / VERSIONS / "current").exists() == goes


def test_a_retained_machine_cannot_hide_a_guest_kit_warning(update, monkeypatch):
    args, root, home, _ = update
    args.yes = True
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.2.1")
    member = dict(alias="older", replacement_old={"id": "a"}, keep={"replacement_guard": "a"}, guest_options={})
    leases(home).write_text(json.dumps({HANDLE: draft("config", "one", compute=member)}))
    result = updater.update_release(args)
    assert "error" in result and not (root / VERSIONS / "current").exists()
    assert result["guest_kits"][0]["name"] == result["kept_machines"][0]["name"] == "older"
    assert "again and again" in result["warning"] and "older (unconfirmed)" in result["warning"]


def test_a_target_without_compute_lists_guests_before_refusing_the_switch(update, monkeypatch):
    args, root, home, _ = update
    args.yes = True
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: TAG + "0.1.19")
    leases(home).write_text(
        json.dumps(
            {
                HANDLE: draft("config", "one", compute={"guest_options": {"alias": "earlier"}}),
                NEIGHBOUR: draft("config", "two", compute={"alias": "plain"}),
            }
        )
    )
    result = updater.update_release(args)
    assert "error" in result and not (root / VERSIONS / "current").exists()
    assert result["guest_kits"] == [{"name": "earlier", "home": str(home), "kit": "incompatible"}]
    assert {r["name"] for r in result["leased_machines"]} == {"earlier", "plain"}


@pytest.mark.parametrize("when", ["preflight", "installation"])
def test_a_guest_created_during_the_update_is_reported_before_selection(update, monkeypatch, when):
    args, root, home, _ = update
    target = TAG + "0.2.2"
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.4", None))
    monkeypatch.setattr(updater, "release", lambda _: target)

    def another_program():
        leases(home).write_text(
            json.dumps({HANDLE: draft("config", "new", compute={"guest_options": {}, "alias": "new"})})
        )

    if when == "preflight":

        def preflight(*a, **kw):
            another_program()
            return {}

        monkeypatch.setattr(updater, "clients", preflight)
    else:
        install = updater.install_version

        def publish(folder, command):
            install(folder, command)
            another_program()

        monkeypatch.setattr(updater, "install_version", publish)
    report = updater.update_release(args)
    assert "error" in report and not (root / VERSIONS / "current").exists()
    assert report["guest_kits"] == [{"name": "new", "home": str(home), "kit": "unconfirmed"}]
    assert not (root / VERSIONS / target).exists()


@pytest.mark.parametrize("ref", ["dot-bridge-v0.2.1", "b2150aad"], ids=["0.2.1", "0.2.2"])
def test_an_older_writer_preserves_its_refusal_after_an_early_retry(tmp_path, monkeypatch, ref):
    from dot_bridge import codex_limits
    from test_early_reset import usage

    home = tmp_path / "profile"
    folder = tmp_path / "release"
    folder.mkdir()
    history.unpack(folder, ref, "src/dot_bridge")
    monkeypatch.setattr(codex_limits, "scope", lambda _: "a" * 64)
    monkeypatch.setattr(codex_limits, "CONFIRM_S", 0)
    codex_limits.remember(home)
    before = codex_limits.ticket(home)
    for _ in range(2):
        codex_limits.observe(before, usage(0))
    assert not codex_limits.blocked(codex_limits.health(home))

    old_writer = """
import sys, json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dot_bridge import codex_limits as limits
limits.scope = lambda _: "a" * 64
home = Path(sys.argv[2])
print(json.dumps(limits.blocked(limits.health(home))))
limits.remember(home)
"""
    assert answer(process(folder, old_writer, folder / "src", home)) is True
    codex_limits.served(before)
    assert codex_limits.blocked(codex_limits.health(home))
