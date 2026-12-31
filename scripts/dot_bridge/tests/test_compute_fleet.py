# SPDX-License-Identifier: 0BSD
"""`compute up NAME --count N` gives out only good machines, and ends only what this call made and never gave out."""

import _thread
import json
import signal
import threading
import time
from contextlib import nullcontext

import pytest

from dot_bridge import cli, compute_admission, compute_autostart, compute_calls, compute_draft, compute_fleet
from dot_bridge import compute_configurations as configurations
from dot_bridge import compute_fleet_end, compute_fleet_mark
from dot_bridge import compute_fleet_look as look
from dot_bridge import compute_group, compute_job, compute_lifecycle, compute_maintenance, compute_up
from dot_bridge import work_placement
from dot_bridge.env_access import Environments
from dot_bridge.errors import BridgeError

GOOD = {
    "missing": [],
    "web": {"github": 200, "pypi": 200},
    "docker": {"installed": True, "driver": "vfs"},
    "disk_free_bytes": 60 * 10**9,
    "memory_free_bytes": 30 * 10**9,
    "files": 16384,
    "load": 0.1,
    "machine_id": "m",
    "workspace": "w",
    "boot": "b",
}
EPYC, XEON = "AMD EPYC 9V74 80-Core Processor", "INTEL(R) XEON(R) PLATINUM 8573C"


class Cloud:
    """A service with scaled times. `at` is where it stops the program, as Ctrl-C does."""

    def __init__(self, home):
        self.home, self.guard, self.dead = home, threading.Lock(), threading.Event()
        self.free, self.seconds, self.cpu, self.bad, self.refuse, self.broken = 40, {}, {}, {}, set(), {}
        self.now = self.most = self.leases = 0
        self.ended, self.resumed, self.measured, self.checked, self.groups, self.starts = [], [], [], [], [], []
        self.at, self.unsaved, self.setups, self.setup_code = None, set(), [], 0
        self.silent, self.held, self.looked = set(), {}, []

    def step(self, what, name):
        """The place of a Ctrl-C. A program that ended does nothing more, but its threads live on in this test."""
        if self.dead.is_set():
            raise SystemExit
        if self.at == (what, name) or self.at == (what, None):
            self.at = None
            time.sleep(1)  # The others get to their end or to their next step, so the list has one truth to tell.
            _thread.interrupt_main()
            self.dead.wait(10)
            raise SystemExit


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    self = Cloud(tmp_path)
    manager = self.manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True)

    def lease(name, fleet=None, admitted=True):
        with self.guard:
            self.leases += 1
            handle = "env-" + f"{self.leases:032x}"
        member = {"schema": compute_draft.SCHEMA, "class": "dot_draft", "generation": handle, "alias": name}
        member.update({"fleet": fleet} if fleet else {}, workspace_id="w")
        member.update({"admitted_at": 1.0} if admitted else {}, grant=time.time() + 6 * 3600 - 60, ttl_seconds=3600)
        manager._store(handle, {"mode": "draft", "state": "running", "created": time.time(), "compute": member})
        return handle

    def launch(target, args):
        name = args.lease_name
        self.starts.append((name, args.keep, args.group))
        if args.resume:
            handle = args.resume
            name = manager.record(handle)["compute"]["alias"]
            self.resumed.append(name)
        else:
            self.step("lease", name)
            if name in self.refuse:
                return {"state": "refused", "reason": "cloud_env_busy", "detail": "no room", "handle": None}, 1
            handle = lease(name, args.fleet, admitted=False)
        args.on_lease()
        with self.guard:
            self.now += 1
            self.most = max(self.most, self.now)
        try:
            time.sleep(0.02)
            self.step("start", name)
            if self.broken.get(name, 0) > 0:
                self.broken[name] -= 1
                out = {"state": "refused", "reason": "ConnectionResetError", "error_class": "transient"}
                return {**out, "handle": handle, "detail": "[WinError 10054]"}, 1
        finally:
            with self.guard:
                self.now -= 1
        look.change(manager, handle, lambda member: member.update(admitted_at=1.0))
        return {"state": "ready", "handle": handle}, 0

    def on_machine(target, row, argv, limit_s):
        name = row["compute"]["alias"]
        self.measured.append(name)
        self.step("measure", name)
        seconds = self.seconds.get(name, 1.0)
        found = dict(rounds=[seconds, seconds], disks=[900, 700], cpus=4, cpu=self.cpu.get(name, EPYC), load=0.1)
        return {"exit_code": 0, "stdout": json.dumps({**found, "boot": "b"})}

    def run(target, handle, argv, **options):
        name = manager.record(handle)["compute"]["alias"]
        self.checked.append(name)
        self.step("check", name)
        return {"exit_code": 0, "stdout": json.dumps({**GOOD, **self.bad.get(name, {})})}, 0

    def down(target, handle, say, **options):
        name = manager.record(handle)["compute"]["alias"]
        self.step("end", name)
        assert options == {"skip_copy": True}
        manager._store(handle, None)
        self.ended.append(name)
        return {"state": "released", "reason": "lease_reconciled"}, 0

    def remains(target, handle, *, skip_copy=False, **options):
        name = manager.record(handle)["compute"]["alias"]
        assert skip_copy, "the outputs are not copied, so the look must see them"
        self.looked.append(name)
        if name in self.silent:
            return {"state": "unknown", "why": "it runs but gave no answer in 45 s"}
        data = [{"path": "/workspace/app", "files": 12, "bytes": 5_000_000}] if name in self.unsaved else []
        found = {"looked_in": ["/workspace"], "complete": True, "repositories": [], "data": data}
        held = {"containers": [], "volumes": [], "files": [], "large_files": 0, "missed": [], "jobs": []}
        held.update(self.held.get(name, {}))
        return {"state": "found" if data else "empty", "unsaved": found, "holdings": held}

    def setup(target, handle, name, script, show=None, *, fleet=None):
        self.setups.append(manager.record(handle)["compute"]["alias"])
        return {"state": "ended", "exit_code": self.setup_code}

    def leave(code):
        assert code == 130
        self.dead.set()

    hand_over = compute_fleet.hand_over

    def give(target, fleet, handle):
        if self.at == ("give", manager.record(handle)["compute"]["alias"]):
            self.at = None
            raise KeyboardInterrupt
        hand_over(target, fleet, handle)

    names = lambda target: {f"c{n}": f"asenvcfg_{n}" for n in range(self.free)}  # noqa: E731
    monkeypatch.setattr(configurations, "published", names)
    monkeypatch.setattr(configurations, "free", lambda m, found, blocked: list(found))
    monkeypatch.setattr(compute_admission, "launch", launch)
    monkeypatch.setattr(compute_admission, "prefix", lambda m: ["dot_bridge", "compute"])
    monkeypatch.setattr(compute_draft, "check_row", lambda *a: None)
    monkeypatch.setattr(compute_draft, "local", lambda *a: None)
    monkeypatch.setattr(look, "on_machine", on_machine)
    monkeypatch.setattr(compute_calls, "run", run)
    monkeypatch.setattr(compute_lifecycle, "down", down)
    monkeypatch.setattr(compute_fleet_end, "remains", remains)
    monkeypatch.setattr(compute_fleet, "AGAIN_S", 0.01)
    monkeypatch.setattr(compute_job, "setup", setup)
    monkeypatch.setattr(compute_up, "register", lambda home, say, **options: say("The lease timer is registered."))
    monkeypatch.setattr(compute_autostart, "settle_quietly", lambda home: None)
    monkeypatch.setattr(compute_maintenance, "ensure_for_leases", lambda m: None)
    monkeypatch.setattr(compute_group, "arrive", lambda m, handle, group, say, out: self.groups.append((handle, group)))
    monkeypatch.setattr(work_placement, "manager_for", lambda home, args: nullcontext(manager))
    monkeypatch.setattr(compute_fleet, "PAUSES", (0.01, 0.01))
    monkeypatch.setattr(compute_fleet, "LEAVE", leave)
    self.check_key = compute_fleet.check_key
    monkeypatch.setattr(compute_fleet, "check_key", lambda *a: None)
    monkeypatch.setattr(compute_fleet, "hand_over", give)

    def up(*argv):
        self.dead.clear()
        args = cli._build_parser().parse_args(["compute", "up", *argv, "--json"])
        return compute_up.command(manager, args)

    def names_now(tagged=None):
        rows = [row["compute"] for row in manager.records().values()]
        return sorted(m["alias"] for m in rows if tagged is None or bool(m.get("fleet")) == tagged)

    self.lease, self.up, self.names = lease, up, names_now
    before = signal.getsignal(signal.SIGINT)
    yield self
    self.dead.set()
    signal.signal(signal.SIGINT, before)


def test_the_best_are_given_out_and_the_rest_of_this_call_ends(cloud):
    cloud.lease("work-1")  # Somebody's machine from before, with a name of the same kind.
    cloud.lease("other")
    cloud.seconds = {"work-2": 4.0, "work-5": 0.7, "work-7": 0.6, "work-9": 6.0}
    out, code = cloud.up("work", "--count", "5")
    assert code == 0 and out["wanted"] == 5 and cloud.leases == 2 + 8
    assert len(out["given_out"]) == 5 and {"work-5", "work-7"} <= set(out["given_out"])
    assert not {"work-2", "work-9"} & set(out["given_out"]) and {"work-2", "work-9"} <= set(cloud.ended)
    assert len(cloud.ended) == 3 and cloud.names(tagged=True) == []
    assert cloud.names() == sorted([*out["given_out"], "work-1", "other"])
    assert out["not_given_out"] == [] and "cancel_argv" not in out and "continue_argv" not in out
    assert sorted(cloud.measured) == [f"work-{n}" for n in range(2, 10)]  # Never one of the user's machines.
    states = {one["name"]: one["state"] for one in out["machines"]}
    assert states["work-7"] == "given out" and states["work-9"] == "ended"
    slow = {one["name"]: one["speed"]["slow"] for one in out["machines"]}
    assert slow["work-9"] and slow["work-2"] and not slow["work-5"]


def test_the_speed_stays_in_the_record_with_its_time_and_boot(cloud):
    out, _ = cloud.up("work", "--count", "1", "--over", "1")
    (row,) = cloud.manager.records().values()
    speed = row["compute"]["speed"]
    assert speed["seconds"] == 1.0 and speed["boot"] == "b" and time.time() - speed["at"] < 60
    assert speed["cpu"] == "AMD EPYC 9V74 80-Core" and speed["disk_mb_s"] == 700
    assert "fleet" not in row["compute"] and out["given_out"] == ["work-1"]


def test_the_free_places_are_counted_before_anything_starts(cloud, capsys):
    cloud.free = 6
    out, code = cloud.up("work", "--count", "10")
    assert code == 1 and cloud.leases == 0 and out["state"] == "refused" and out["free"] == 6
    assert "10 machines are wanted, and 6 of 6 configurations are free" in out["detail"]
    assert "Take --count 6" in out["detail"] and "--add-configuration" in out["detail"]
    out, code = cloud.up("work", "--count", "5")  # Fewer spare machines than usual, and it says so first.
    assert code == 0 and cloud.leases == 6
    assert "Leasing 6, 1 more than wanted" in capsys.readouterr().err


def test_configurations_are_added_for_wanted_machines_only(cloud, capsys):
    cloud.free = 2
    out, code = cloud.up("work", "--count", "3", "--add-configuration")
    assert code == 0 and cloud.leases == 3 and len(out["given_out"]) == 3
    assert "1 configuration will be made first. Leasing 3" in capsys.readouterr().err


def test_a_refused_lease_in_the_middle_costs_one_spare_machine(cloud):
    cloud.refuse = {"work-3"}
    out, code = cloud.up("work", "--count", "5")
    assert code == 0 and len(out["given_out"]) == 5 and cloud.leases == 7
    refused = next(one for one in out["machines"] if one["name"] == "work-3")
    assert refused["state"] == "ended" and "no room" in refused["detail"]


def test_the_same_refusal_of_every_machine_is_said_once(cloud, capsys):
    cloud.refuse = {f"work-{n}" for n in range(1, 6)}
    out, code = cloud.up("work", "--count", "3")
    assert code == 1 and out["given_out"] == [] and capsys.readouterr().err.count("no room") == 1
    assert compute_fleet.table(out).count("no room") == 1 and "cancel_argv" not in out


def test_a_broken_upload_goes_on_with_the_same_machine(cloud):
    cloud.broken = {"work-1": 1, "work-2": 2}
    out, code = cloud.up("work", "--count", "2", "--over", "2")
    assert code == 0 and cloud.leases == 2 and sorted(out["given_out"]) == ["work-1", "work-2"]
    assert sorted(cloud.resumed) == ["work-1", "work-2", "work-2"]


def test_an_upload_that_stays_broken_ends_with_its_machine(cloud):
    cloud.broken = {"work-1": 9}
    out, code = cloud.up("work", "--count", "2", "--over", "3")
    assert code == 0 and cloud.resumed == ["work-1"] * 2 and cloud.ended == ["work-1"]
    assert "WinError 10054" in out["machines"][0]["detail"]


def test_not_all_start_at_once(cloud, monkeypatch):
    monkeypatch.setattr(compute_fleet, "STARTS_AT_ONCE", 4)
    out, code = cloud.up("work", "--count", "10")
    assert code == 0 and cloud.leases == 16 and cloud.most <= 4 and len(out["given_out"]) == 10


def test_at_most_eight_uploads_run_at_once(cloud, monkeypatch, tmp_path):
    """The kit of each start takes a place of the one limit of this PC (upload_slots), however many start at once."""
    from dot_bridge import upload_slots as slots

    monkeypatch.setattr(slots, "folder", lambda: tmp_path / "uploads")
    launch, now, most, guard = compute_admission.launch, [0], [0], threading.Lock()

    def send():
        with guard:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.05)
        with guard:
            now[0] -= 1

    monkeypatch.setattr(compute_admission, "launch", lambda m, args: (slots.upload(send), launch(m, args))[1])
    out, code = cloud.up("work", "--count", "15", "--over", "24")
    assert code == 0 and cloud.leases == 24 and 1 < most[0] <= 8


def test_a_bad_machine_makes_room_for_the_next_one(cloud):
    cloud.seconds = {"work-1": 0.5}
    cloud.bad = {"work-1": {"web": {"github": 200, "pypi": "timed out"}}}
    out, code = cloud.up("work", "--count", "2")
    assert code == 0 and "work-1" not in out["given_out"] and "work-1" in cloud.ended
    assert "no way to pypi: timed out" in out["machines"][0]["detail"]
    assert len(cloud.checked) == 3  # The spare one was checked only when it was needed.


def test_when_some_are_missing_the_good_ones_are_given_out_and_nothing_else_is_lost(cloud):
    cloud.bad = {name: {"missing": ["git"]} for name in ("work-1", "work-2", "work-3")}
    out, code = cloud.up("work", "--count", "4", "--over", "5")
    assert code == 1 and len(out["given_out"]) == 2 and not cloud.ended
    assert out["not_given_out"] == ["work-1", "work-2", "work-3"] and cloud.names(tagged=True) == out["not_given_out"]
    assert out["continue_argv"][-2:] == ["--continue", out["id"]] and out["cancel_argv"][-1] == out["id"]
    cloud.bad = {}
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and len(out["given_out"]) == 4 and len(cloud.ended) == 1 and cloud.names(tagged=True) == []


def test_another_processor_is_not_given_out(cloud):
    cloud.cpu = {"work-2": XEON, "work-4": XEON}
    cloud.seconds = {"work-2": 0.2}
    out, code = cloud.up("work", "--count", "3", "--over", "4", "--cpu", "9v74")
    assert (
        code == 1 and sorted(out["given_out"]) == ["work-1", "work-3"] and sorted(cloud.ended) == ["work-2", "work-4"]
    )
    assert "Intel Xeon Platinum 8573C" in out["machines"][1]["detail"]
    assert out["continue_argv"] and "cancel_argv" not in out
    cloud.cpu = {}
    out, code = cloud.up("--continue", out["id"])  # Leases again, and only for the one that is missing.
    assert code == 0 and len(out["given_out"]) == 3 and cloud.leases == 6


def test_setup_runs_on_the_fastest_only_and_before_the_check(cloud, tmp_path):
    script = tmp_path / "setup.sh"
    script.write_text("true\n")
    cloud.seconds = {"work-2": 3.0}
    out, code = cloud.up("work", "--count", "2", "--over", "3", "--setup", str(script))
    assert code == 0 and sorted(cloud.setups) == ["work-1", "work-3"] == sorted(out["given_out"])


def test_a_wrong_setup_script_is_not_tried_on_every_machine(cloud, tmp_path):
    script = tmp_path / "setup.sh"
    script.write_text("false\n")
    cloud.setup_code, cloud.seconds = 1, {"work-1": 0.7, "work-2": 0.8}
    out, code = cloud.up("work", "--count", "2", "--over", "4", "--setup", str(script))
    assert code == 1 and len(cloud.setups) == 2 and out["given_out"] == [] and not cloud.ended
    assert "compute job log work-1 setup" in out["machines"][0]["detail"]


def test_only_a_machine_that_is_given_out_is_renewed_and_joins_the_group(cloud):
    out, _ = cloud.up("work", "--count", "2", "--over", "3", "--keep", "48h", "--group", "team")
    assert all((keep, group) == (None, "none") for _, keep, group in cloud.starts)
    rows = {row["compute"]["alias"]: row["compute"] for row in cloud.manager.records().values()}
    assert sorted(rows) == sorted(out["given_out"]) and len(cloud.groups) == 2
    assert all(member["keep"]["until"] > time.time() + 47 * 3600 for member in rows.values())


def test_what_every_start_says_is_said_once(cloud, capsys):
    cloud.up("work", "--count", "4")
    assert capsys.readouterr().err.count("The lease timer is registered.") == 1


# --- Ctrl-C at each step ----------------------------------------------------------------------------------------------

STEPS = [
    ("lease", "work-3"),
    ("start", "work-2"),
    ("measure", "work-4"),
    ("check", None),
    ("give", "work-3"),
    ("end", None),
]


@pytest.fixture(params=STEPS, ids=lambda step: step[0])
def stopped(request, cloud, capsys):
    cloud.lease("work-1")
    cloud.lease("mine")
    cloud.seconds = {"work-2": 0.8, "work-3": 0.9}
    cloud.at = request.param
    began = time.monotonic()
    out, code = cloud.up("work", "--count", "3")
    assert code == 130 and out["state"] == "interrupted" and time.monotonic() - began < 8
    cloud.report, cloud.text = out, capsys.readouterr().err
    return cloud


def test_a_stop_leaves_a_true_list(stopped):
    out = stopped.report
    assert out["not_given_out"] == stopped.names(tagged=True)
    assert sorted([*out["given_out"], "mine", "work-1"]) == stopped.names(tagged=False)
    there = {one["name"] for one in out["machines"] if one["state"] not in ("ended", "not leased")}
    assert there == set(out["given_out"]) | set(out["not_given_out"])
    assert f"--continue {out['id']}" in stopped.text and f"--cancel {out['id']}" in stopped.text


def test_one_command_goes_on_after_a_stop(stopped):
    out, code = stopped.up("--continue", stopped.report["id"])
    assert code == 0 and len(out["given_out"]) == 3 and stopped.names(tagged=True) == []
    assert stopped.names() == sorted([*out["given_out"], "mine", "work-1"])
    assert set(stopped.report["given_out"]) <= set(out["given_out"])  # What was given out stays so.
    assert stopped.leases <= 2 + 5 + 1  # A lease that was never made is no reason for more than the plan.


def test_one_command_cleans_up_after_a_stop(stopped):
    out, code = stopped.up("--cancel", stopped.report["id"])
    assert code == 0 and stopped.names(tagged=True) == []
    assert stopped.names() == sorted([*stopped.report["given_out"], "mine", "work-1"])
    with pytest.raises(BridgeError, match="is cancelled"):
        stopped.up("--continue", out["id"])


LEFT = {
    "files": {},
    "a volume": {"volumes": [["pgdata", 10**10]]},
    "a job": {"jobs": [["job-1", False]]},
    "a container": {"containers": ["web (nginx)"]},
    "a large file": {"files": [["/srv/etl.tar", 10**9]], "large_files": 1},
}


@pytest.mark.parametrize("what", LEFT)
def test_a_spare_machine_with_anything_on_it_is_kept_and_named(cloud, what):
    cloud.seconds = {"work-3": 9.0}
    cloud.held = {"work-3": LEFT[what]}
    cloud.unsaved = {"work-3"} if what == "files" else set()
    out, code = cloud.up("work", "--count", "2", "--over", "4")
    assert code == 0 and len(cloud.ended) == 1 and out["kept"] == ["work-3"] and out["not_given_out"] == []
    assert sorted(cloud.looked) == sorted([*cloud.ended, "work-3"])  # A look before every end.
    assert cloud.names(tagged=True) == [] and "work-3" in cloud.names()
    text = compute_fleet.table(out)
    assert "compute down work-3 shows what is on them" in text and "something is on it" in text


def test_a_spare_machine_that_does_not_answer_is_not_ended(cloud):
    cloud.seconds, cloud.silent = {"work-3": 9.0}, {"work-3"}
    out, code = cloud.up("work", "--count", "2", "--over", "3")
    assert code == 0 and not cloud.ended and out["not_given_out"] == ["work-3"]
    assert "gave no answer in 45 s" in out["machines"][2]["detail"]
    cloud.silent = set()
    out, code = cloud.up("--cancel", out["id"])  # Now it answers, and there is nothing on it.
    assert code == 0 and cloud.ended == ["work-3"] and len(cloud.names()) == 2


def test_the_ended_setup_of_the_call_itself_keeps_no_machine(cloud):
    cloud.held = {f"work-{n}": {"jobs": [["setup", False], ["setup.1", False]]} for n in range(1, 4)}
    out, code = cloud.up("work", "--count", "2", "--over", "3")
    assert code == 0 and len(cloud.ended) == 1 and out["kept"] == []


def test_cancel_keeps_a_machine_with_unsaved_work(cloud):
    cloud.at = ("check", None)
    out, _ = cloud.up("work", "--count", "2")
    cloud.unsaved = {"work-2"}
    out, code = cloud.up("--cancel", out["id"])
    assert code == 1 and out["kept"] == ["work-2"] == cloud.names() and out["not_given_out"] == []
    with pytest.raises(BridgeError, match="is cancelled"):  # It is an ordinary lease now. Only `compute down` ends it.
        cloud.up("--cancel", out["id"])


def test_a_machine_that_a_user_names_is_kept(cloud):
    said = []
    cloud.at = ("check", None)
    out, _ = cloud.up("work", "--count", "2")
    compute_fleet_mark.take(cloud.manager, ["work-1.dbr", "work-1", "nobody"], said.append)
    assert len(said) == 1 and "work-1 was a spare machine" in said[0] and "work-1" not in cloud.names(tagged=True)
    out, code = cloud.up("--cancel", out["id"])
    assert code == 0 and cloud.names() == ["work-1"] and out["kept"] == ["work-1"]
    assert next(one["state"] for one in out["machines"] if one["name"] == "work-1") == "kept"


def test_a_machine_whose_end_has_begun_is_not_taken(cloud):
    handle = cloud.lease("work-1", fleet="work-1228-1")
    look.change(cloud.manager, handle, lambda member: member.update(fleet_ending=True))
    with pytest.raises(BridgeError, match="it ends now"):
        compute_fleet_mark.take(cloud.manager, ["work-1"])
    assert cloud.names(tagged=True) == ["work-1"]


def test_somebody_who_comes_during_the_look_keeps_the_machine(cloud, monkeypatch):
    remains = compute_fleet_end.remains

    def then_a_user(manager, handle, **options):
        found = remains(manager, handle, **options)
        compute_fleet_mark.take(manager, [handle])
        return found

    monkeypatch.setattr(compute_fleet_end, "remains", then_a_user)
    out, code = cloud.up("work", "--count", "2", "--over", "3")
    assert code == 0 and not cloud.ended and len(cloud.names()) == 3 and len(out["kept"]) == 1


def test_a_failed_measurement_is_repeated_and_never_another_processor(cloud, monkeypatch):
    measure, failed = look.measure, []

    def once(manager, lease):
        if lease not in failed:
            failed.append(lease)
            raise BridgeError("The service does not answer.", code="upstream_unavailable")
        return measure(manager, lease)

    monkeypatch.setattr(look, "measure", once)
    out, code = cloud.up("work", "--count", "2", "--over", "2", "--cpu", "9V74")
    assert code == 0 and len(out["given_out"]) == 2 and len(failed) == 2


def test_a_fault_in_the_middle_still_prints_the_list(cloud, monkeypatch):
    monkeypatch.setattr(compute_fleet.Call, "choose", lambda *a: 1 / 0)
    out, code = cloud.up("work", "--count", "2", "--over", "2")
    assert code == 1 and out["state"] == "failed" and out["not_given_out"] == ["work-1", "work-2"] == cloud.names()
    assert out["continue_argv"] and out["cancel_argv"]


def test_a_machine_without_the_mark_is_never_ended(cloud):
    """Its record is read again right before: the user can have taken it over in the meantime."""
    cloud.at = ("check", None)
    out, _ = cloud.up("work", "--count", "2")
    fleet = compute_fleet.Fleet.read(cloud.home, out["id"])
    handle, _ = compute_fleet.mine(cloud.manager, fleet.ident)["work-1"]
    look.change(cloud.manager, handle, lambda member: member.pop("fleet"))
    cloud.dead.clear()
    with pytest.raises(BridgeError, match="given out, so it was not ended"):
        compute_fleet.end_one(cloud.manager, fleet, handle)
    assert "work-1" in cloud.names()


def test_two_commands_never_work_on_one_list(cloud):
    cloud.at = ("check", None)
    out, _ = cloud.up("work", "--count", "2")
    fleet = compute_fleet.Fleet.read(cloud.home, out["id"])
    with fleet.alone(), pytest.raises(BridgeError, match="Another command still works on"):
        cloud.up("--cancel", out["id"])


@pytest.mark.parametrize(
    "argv,words",
    [
        (("a", "b", "--count", "2"), "--count takes one NAME"),
        (("a", "--count", "0"), "--count takes 1 to"),
        (("a", "--count", "3", "--over", "2"), "3 to 400"),
        (("Bad_Name", "--count", "2"), "Invalid name"),
        (("a", "--cpu", "9V74"), "--cpu belongs to"),
        (("--continue", "nothing"), "There is no list nothing"),
        (("a", "--count", "2", "--tools", "../x"), "--tools takes names"),
    ],
)
def test_wrong_words_lease_nothing(cloud, argv, words):
    with pytest.raises(BridgeError, match=words):
        cloud.up(*argv)
    assert cloud.leases == 0


def test_the_table_has_one_line_for_each_machine(cloud):
    cloud.seconds = {"work-3": 5.0}
    out, _ = cloud.up("work", "--count", "3", "--over", "4")
    text = compute_fleet.table(out)
    lines = text.splitlines()
    assert lines[0].split()[:3] == ["NAME", "STATE", "SPEED"] and "work-3" in lines[4] and "SLOW" in lines[4]
    assert "3 of 3 machines were given out" in text


def test_one_machine_is_said_in_the_singular(cloud, capsys):
    out, _ = cloud.up("work", "--count", "1", "--over", "1")
    said = capsys.readouterr().err + compute_fleet.table(out)
    for words in (
        "1 machine is wanted",
        "starting 1 machine\n",
        "checking 1 machine\n",
        "1 of 1 machine was given out",
    ):
        assert words in said, said
    assert "1 machines" not in said and "1 configurations" not in said


def test_the_words_about_speed_stand_only_beside_a_speed(cloud):
    cloud.refuse = {"work-1"}
    out, _ = cloud.up("work", "--count", "1", "--over", "1")
    assert "SPEED is" not in compute_fleet.table(out)
    cloud.refuse = set()
    out, _ = cloud.up("--continue", out["id"])
    assert "SPEED is" in compute_fleet.table(out)


def test_the_table_says_what_ends_a_machine(cloud):
    """--ttl 1h, and the service granted six hours: nothing ends the lease after one hour."""
    out, _ = cloud.up("work", "--count", "2", "--over", "2", "--ttl", "1h")
    text = compute_fleet.table(out)
    assert "The first end: expires in 5 h 5" in text and "--ttl 1h only says how long it is renewed" in text
    assert out["machines"][0]["expires_at"].endswith("Z")


@pytest.mark.parametrize("options,refused", [((), True), (("--plain",), False), (("--ephemeral-tailnet",), False)])
def test_a_missing_key_is_said_once_before_anything_starts(cloud, monkeypatch, tmp_path, capsys, options, refused):
    monkeypatch.setattr(compute_fleet, "check_key", cloud.check_key)
    monkeypatch.setenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", str(tmp_path / "no such file"))
    if not refused:
        assert cloud.up("work", "--count", "1", *options)[1] == 0
        return
    with pytest.raises(BridgeError) as found:
        cloud.up("work", "--count", "3", *options)
    text = str(found.value)
    assert "Unreadable credential file" in text and found.value.code == "invalid_input"
    assert cloud.leases == 0 and not cloud.starts and "starting" not in capsys.readouterr().err
    assert not compute_fleet.open_lists(cloud.home)


def test_the_start_takes_the_mark_into_the_request(tmp_path, monkeypatch):
    """The real `launch`: without the mark in the record a crash would leave machines that nobody knows."""
    manager, asked = Environments(tmp_path, None, None), []
    manager.path.parent.mkdir(parents=True)

    def allocate(manager, begin, **options):
        monkeypatch.setattr(manager, "start", lambda **request: asked.append(request["compute_request"]) or {})
        return "c", begin("c")

    monkeypatch.setattr(configurations, "allocate", allocate)
    args = cli._build_parser().parse_args(["compute", "up", "box", "--plain"])
    args.fleet = "work-1"
    compute_admission.launch(manager, args)
    assert asked[0]["fleet"] == "work-1"


def test_zero_over_without_a_fleet_is_refused_before_start(monkeypatch):
    import pytest
    from dot_bridge import compute_up
    from dot_bridge.cli import _build_parser
    from dot_bridge.errors import ValidationError

    args = _build_parser().parse_args(["compute", "up", "work", "--over", "0", "--json"])
    monkeypatch.setattr(compute_up, "start", lambda *unused: ({"state": "ready"}, 0))
    with pytest.raises(ValidationError, match="--over"):
        compute_up.command(None, args)


def test_two_new_lists_with_the_same_prefix_are_independent(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from datetime import UTC, datetime

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2025, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(compute_fleet, "datetime", FixedTime, raising=False)
    barrier = threading.Barrier(2)

    def begin(n):
        barrier.wait(timeout=5)
        fleet = compute_fleet.Fleet.new(tmp_path, "work", {"state": "open", "count": n})
        fleet.save()
        return fleet

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(begin, (1, 2))
    assert a.ident != b.ident
    assert [json.loads(f.path.read_text())["count"] for f in (a, b)] == [1, 2]


def test_list_discovery_and_retention_preserve_unrecognized_files(tmp_path, monkeypatch):
    folder = compute_fleet.folder(tmp_path)
    folder.mkdir(parents=True)
    for name, data in (("a", []), ("b", {}), ("c", {"state": "later"}), ("d", {"state": "open"})):
        (folder / f"{name}.json").write_text(json.dumps(data))
    assert compute_fleet.open_lists(tmp_path) == ["d"]
    monkeypatch.setattr(compute_fleet, "KEEP_LISTS", 1)
    compute_fleet.Fleet.new(tmp_path, "work", {})
    assert {p.stem for p in folder.glob("*.json")} == {"a", "b", "c", "d"}


def test_cancel_discards_an_unfinished_handover(cloud):
    cloud.at = ("give", "work-1")
    out, code = cloud.up("work", "--count", "1", "--over", "1")
    assert code == 130 and not out["given_out"]
    out, code = cloud.up("--cancel", out["id"])
    assert code == 0 and cloud.ended == ["work-1"]
    assert out["given_out"] == []
    assert out["machines"][0]["state"] == "ended"


def test_cancel_keeps_list_open_on_unreadable_inventory(cloud):
    cloud.at = ("give", "work-1")
    out, _ = cloud.up("work", "--count", "1", "--over", "1")
    path = cloud.manager.path
    before = path.read_bytes()
    rows = json.loads(before)
    rows[next(iter(rows))]["mode"] = "damaged"
    path.write_text(json.dumps(rows))
    with pytest.raises(BridgeError) as error:
        cloud.up("--cancel", out["id"])
    assert error.value.code == "invalid_registry"
    assert compute_fleet.Fleet.read(cloud.home, out["id"]).data["state"] == "open"
    path.write_bytes(before)
    assert cloud.up("--cancel", out["id"])[1] == 0
    assert cloud.ended == ["work-1"]


@pytest.mark.parametrize("retry", [True, False])
def test_configuration_addition_is_only_requested_for_fresh_leases(cloud, monkeypatch, retry):
    launch = compute_admission.launch
    calls = []

    def observe(manager, args):
        calls.append((bool(args.resume), args.add_configuration))
        return launch(manager, args)

    monkeypatch.setattr(compute_admission, "launch", observe)
    if retry:
        cloud.broken["work-1"] = 1
    else:
        cloud.at = ("start", "work-1")
    out, code = cloud.up("work", "--count", "1", "--over", "1", "--add-configuration")
    if not retry:
        assert code == 130
        out, code = cloud.up("--continue", out["id"])
    assert code == 0 and out["given_out"] == ["work-1"]
    assert calls == [(False, True), (True, False)]


@pytest.mark.parametrize("damage", ["bad-json", "state", "giving", "names", "count", "options"])
def test_a_damaged_open_list_is_refused_before_touching_leases(cloud, damage):
    cloud.at = ("give", "work-1")
    out, _ = cloud.up("work", "--count", "1", "--over", "1")
    fleet = compute_fleet.Fleet.read(cloud.home, out["id"])
    data = fleet.data
    if damage != "bad-json":
        data[damage] = {"state": "future", "giving": [], "names": "work-1", "count": 0, "options": {}}[damage]
    fleet.path.write_text("{" if damage == "bad-json" else json.dumps(data))
    for flag in ("--continue", "--cancel"):
        with pytest.raises(BridgeError, match="restore a verified copy"):
            cloud.up(flag, fleet.ident)
    assert cloud.names(tagged=True) == ["work-1"] and not cloud.ended


def test_successful_setup_is_recorded_before_check(cloud, monkeypatch, tmp_path):
    script = tmp_path / "setup.sh"
    script.write_text("true")
    original = look.check
    checkpoints = []

    def inspect(manager, handle, tools):
        [ident] = compute_fleet.open_lists(cloud.home)
        checkpoints.append(compute_fleet.Fleet.read(cloud.home, ident).data["setup_done"].get(handle))
        return original(manager, handle, tools)

    monkeypatch.setattr(look, "check", inspect)
    out, code = cloud.up("work", "--count", "3", "--over", "3", "--setup", str(script))
    assert code == 0 and checkpoints == [0, 0, 0]


def test_continue_finishes_group_assignment_after_delivery(cloud, monkeypatch):
    original = compute_fleet.hand_over

    def stop_after_delivery(manager, fleet, handle):
        original(manager, fleet, handle)
        raise KeyboardInterrupt

    monkeypatch.setattr(compute_fleet, "hand_over", stop_after_delivery)
    out, code = cloud.up("work", "--count", "1", "--over", "1", "--group", "team")
    assert code == 130 and not cloud.groups
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and cloud.groups == [(out["machines"][0]["handle"], "team")]


def test_overlapping_plans_choose_disjoint_names_before_leasing(cloud):
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(2)

    def plan_one():
        args = cli._build_parser().parse_args(["compute", "up", "work", "--count", "2"])
        barrier.wait(timeout=5)
        return compute_fleet.begin(cloud.manager, args, lambda text: None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [future.result() for future in [pool.submit(plan_one), pool.submit(plan_one)]]
    assert set(first.data["names"]).isdisjoint(second.data["names"])
    for plan in (first, second):
        out, code = cloud.up("--continue", plan.ident)
        assert code == 0 and len(out["given_out"]) == 2
    assert len(cloud.names()) == 4


def test_a_user_taking_a_lease_during_handover_does_not_fill_the_order(cloud):
    cloud.seconds.update({"work-1": 1, "work-2": 2})
    cloud.at = ("give", "work-1")
    out, code = cloud.up("work", "--count", "1", "--over", "2")
    assert code == 130
    compute_fleet_mark.take(cloud.manager, ["work-1"])
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and out["given_out"] == ["work-2"]
    assert out["kept"] == ["work-1"] and not cloud.ended


@pytest.mark.parametrize("over", ["2", "3"])
def test_a_list_goes_on_and_ends_after_somebody_used_one_of_its_machines(cloud, over):
    cloud.at = ("check", None)
    out, code = cloud.up("work", "--count", "2", "--over", over)
    assert code == 130
    compute_fleet_mark.take(cloud.manager, ["work-1"])
    leases = cloud.leases
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and cloud.leases == leases and "continue_argv" not in out
    text = compute_fleet.table(out)
    assert "compute_name_taken" not in text and "Go on:" not in text
    assert out["kept"] == out["used_by_name"] == ["work-1"] and "work-1" in cloud.names()
    if over == "2":  # Nothing better is there, so the machine that the user has counts.
        assert out["given_out"] == ["work-2"] and "work-1 counts as given out, because somebody used it by name" in text
    else:  # A good spare one fills the order.
        assert sorted(out["given_out"]) == ["work-2", "work-3"] and "counts as given out" not in text
    with pytest.raises(BridgeError, match="is done"):
        cloud.up("--continue", out["id"])


def test_a_used_machine_does_not_stop_the_start_of_the_missing_ones(cloud):
    cloud.at = ("lease", "work-3")
    out, code = cloud.up("work", "--count", "3", "--over", "3")
    assert code == 130
    compute_fleet_mark.take(cloud.manager, ["work-1"])
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and sorted(out["given_out"]) == ["work-2", "work-3"] and out["used_by_name"] == ["work-1"]
    assert [name for name, _, _ in cloud.starts].count("work-1") == 1


def test_a_used_machine_without_its_setup_says_how_to_get_it(cloud, tmp_path):
    script = tmp_path / "setup.sh"
    script.write_text("true")
    cloud.at = ("measure", None)
    out, code = cloud.up("work", "--count", "2", "--over", "2", "--setup", str(script))
    assert code == 130
    compute_fleet_mark.take(cloud.manager, ["work-1"])
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and cloud.setups == ["work-2"]
    [one] = [one for one in out["machines"] if one["name"] == "work-1"]
    assert one["state"] == "kept" and "Its setup is not confirmed" in one["detail"]
    assert "up --resume work-1 --setup" in one["detail"]


def test_measurement_retry_uses_the_error_code(cloud, monkeypatch):
    calls = []
    real = look.measure

    def measured(manager, handle):
        name = manager.record(handle)["compute"]["alias"]
        calls.append(name)
        if name == "work-1":
            raise BridgeError("temporarily unavailable", code="invalid_input")
        if calls.count(name) == 1:
            raise BridgeError("invalid input", code="upstream_unavailable")
        return real(manager, handle)

    monkeypatch.setattr(look, "measure", measured)
    out, code = cloud.up("work", "--count", "1", "--over", "2")
    assert code == 0 and out["given_out"] == ["work-2"]
    assert calls.count("work-1") == 1 and calls.count("work-2") == 2


def test_failed_remeasurement_does_not_publish_an_old_speed_as_current(cloud, monkeypatch):
    cloud.seconds.update({"work-1": 1, "work-2": 2})
    cloud.at = ("check", None)
    out, code = cloud.up("work", "--count", "1", "--over", "2")
    assert code == 130
    original = look.measure

    def measure(manager, handle):
        if manager.record(handle)["compute"]["alias"] == "work-1":
            raise TimeoutError("no measurement")
        return original(manager, handle)

    monkeypatch.setattr(look, "measure", measure)
    cloud.silent.add("work-1")
    out, code = cloud.up("--continue", out["id"])
    assert code == 0 and out["given_out"] == ["work-2"]
    old = next(row for row in out["machines"] if row["name"] == "work-1")
    assert "speed" not in old


def test_cancel_between_list_creation_and_first_start(cloud, monkeypatch):
    begin = compute_fleet.begin

    def cancel_before_start(manager, args, say):
        fleet = begin(manager, args, say)
        assert cloud.up("--cancel", fleet.ident)[1] == 0
        return fleet

    monkeypatch.setattr(compute_fleet, "begin", cancel_before_start)
    with pytest.raises(BridgeError, match="cancelled"):
        cloud.up("work", "--count", "1", "--over", "1")
    assert not cloud.starts and not cloud.names()


def unfinished(cloud, names=("work-1",), total=1):
    """A list whose program was killed between the record of a start and its machine."""
    cloud.seconds["work-2"] = 9.0  # So the first one is given out and keeps its record.
    out, code = cloud.up("work", "--count", "1", "--over", str(total))
    path = compute_fleet.folder(cloud.home) / f"{out['id']}.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, "state": "open", "giving": {}, "joining": {}}))
    handles = {}
    for handle, row in cloud.manager.records().items():
        name = row["compute"]["alias"]
        if name in names:
            row["compute"]["fleet"] = out["id"]
            row["compute"].pop("admitted_at"), row["compute"].pop("fleet_was", None)
            cloud.manager._store(handle, {**row, "state": "starting", "create_intent": False})
            handles[name] = handle
        else:
            cloud.manager._store(handle, None)
    cloud.starts.clear(), cloud.ended.clear()
    return out["id"], handles


def test_continue_starts_again_what_was_killed_before_its_machine(cloud):
    ident, handles = unfinished(cloud)
    out, code = cloud.up("--continue", ident)
    assert code == 0 and out["given_out"] == ["work-1"] and cloud.ended == ["work-1"]
    assert [name for name, *_ in cloud.starts] == ["work-1"]
    assert handles["work-1"] not in cloud.manager.records()


def test_continue_names_the_command_for_a_start_that_is_not_settled(cloud, monkeypatch, capsys):
    ident, handles = unfinished(cloud)
    text = f"The start got no answer. The lease timer or dot_bridge compute reap {handles['work-1']} frees its name."

    def pending(*args, **options):
        return {"state": "pending", "reason": "cleanup_pending", "detail": text}, 1

    monkeypatch.setattr(compute_lifecycle, "down", pending)
    out, code = cloud.up("--continue", ident)
    assert code == 1 and not cloud.starts and "continue_argv" in out
    assert f"compute reap {handles['work-1']}" in out["machines"][0]["detail"]


def test_continue_leaves_a_start_of_another_program_alone_and_uses_the_other_names(cloud):
    ident, handles = unfinished(cloud, total=2)
    with cloud.manager._operation(handles["work-1"]):
        out, code = cloud.up("--continue", ident)
    assert [name for name, *_ in cloud.starts] == ["work-2"]
    assert out["given_out"] == ["work-2"]
    assert "another program works on its start" in json.dumps(out)


def test_continue_reports_failure_until_a_remaining_spare_is_ended(cloud, monkeypatch):
    cloud.at = ("check", None)
    out, code = cloud.up("work", "--count", "2", "--over", "4")
    assert code == 130
    compute_fleet_mark.take(cloud.manager, ["work-4"])

    def failed_end(*args, **kwargs):
        return {"detail": "The machine still runs.", "reason": "release_unconfirmed"}, 1

    with monkeypatch.context() as patch:
        patch.setattr(compute_lifecycle, "down", failed_end)
        out, code = cloud.up("--continue", out["id"])
    assert set(cloud.names()) == set(out["given_out"] + out["used_by_name"] + out["not_given_out"])
    assert compute_fleet.Fleet.read(cloud.home, out["id"]).data["state"] == "open"
    assert len(out["not_given_out"]) == 1
    assert code == 1

    def begun_end(manager, handle, *args, **kwargs):
        manager._store(handle, {**manager.record(handle), "state": "cleanup_pending"})
        return {"detail": "The service did not confirm the end yet.", "reason": "cleanup_pending"}, 1

    with monkeypatch.context() as patch:
        patch.setattr(compute_lifecycle, "down", begun_end)
        out, code = cloud.up("--continue", out["id"])
    states = {one["name"]: one["state"] for one in out["machines"]}
    assert code == 0 and [states[name] for name in out["not_given_out"]] == ["ending"]  # The lease timer completes it.
    out, code = cloud.up(*out["continue_argv"][-2:])
    assert code == 0 and "continue_argv" not in out and len(cloud.names()) == 3


def test_fleet_inspection_closes_admission_to_direct_writes(cloud, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge.compute_writers import activity
    from dot_bridge.errors import BridgeError

    manager = cloud.manager
    fleet = SimpleNamespace(ident="work")
    handle = cloud.lease("work-1", fleet=fleet.ident)
    remains = compute_fleet_end.remains
    attempts = []

    def inspect(*args, **kwargs):
        result = remains(*args, **kwargs)
        try:
            with activity(manager, handle, "upload"):
                attempts.append("started")
        except BridgeError as exc:
            attempts.append(exc.code)
        return result

    monkeypatch.setattr(compute_fleet_end, "remains", inspect)
    compute_fleet.end_one(manager, fleet, handle)
    assert cloud.ended == ["work-1"]
    assert attempts == ["lease_closing"]


def test_assignment_cannot_claim_a_spare_after_retirement_is_reserved(cloud, monkeypatch):
    from dot_bridge import compute_top

    original = compute_lifecycle.down
    results = []

    def retire(manager, handle, *args, **options):
        try:
            compute_top.assign(manager.home, handle, "job")
        except BridgeError as exc:
            results.append(exc.code)
        else:
            results.append("assigned")
        return original(manager, handle, *args, **options)

    monkeypatch.setattr(compute_lifecycle, "down", retire)
    report, code = cloud.up("work", "--count", "1", "--over", "2")
    assert code == 0 and len(report["given_out"]) == 1
    assert results == ["conflict"]


@pytest.mark.parametrize("healthy_spare", [False, True])
def test_new_weak_candidates_fill_only_the_shortfall_after_healthy_spares(cloud, monkeypatch, healthy_spare):
    hand_over = compute_fleet.hand_over
    changed = set()

    def give(manager, fleet, handle):
        name = manager.record(handle)["compute"]["alias"]
        if name not in changed and (name != "batch-3" or not healthy_spare):
            changed.add(name)

            def degrade(member):
                speed = member["speed"]
                member["slow_cpu"] = dict(at=speed["at"], since=speed["at"], boot=speed["boot"], seconds=5, ratio=3)

            look.change(manager, handle, degrade)
        hand_over(manager, fleet, handle)

    monkeypatch.setattr(compute_fleet, "hand_over", give)
    cloud.seconds = {"batch-1": 1, "batch-2": 2, "batch-3": 3}
    result, code = cloud.up("batch", "--count", "2", "--over", "3")
    assert code == 0 and len(set(result["given_out"])) == 2 and cloud.leases == 3
    if healthy_spare:
        assert "batch-3" in result["given_out"]
    for machine in result["machines"]:
        if machine["name"] in changed and machine["name"] in result["given_out"]:
            assert machine["unfit"] and "after all fit candidates" in machine["detail"]


@pytest.mark.parametrize("private", [False, True])
def test_unanimous_readiness_outage_waives_only_the_shared_endpoint(cloud, private):
    marker = "private-object-marker"
    options = ["--probe-url", look.network.DEFAULT[0] + marker] if private else []
    label = "probe_1" if private else "github"
    for i in range(1, 4):
        cloud.bad[f"batch-{i}"] = {"web": {label: 503, "pypi": 200}}
    cloud.bad["batch-1"]["missing"] = ["git"]
    result, code = cloud.up("batch", "--count", "2", "--over", "3", *options)
    assert code == 0 and set(result["given_out"]) == {"batch-2", "batch-3"}
    assert result["shared_readiness"] == {label: 3}
    table = compute_fleet.table(result)
    assert marker not in table and marker not in json.dumps(result)
    assert table.count("failed readiness on all 3") == 1
    assert ("--probe-url 1" if private else "github.com") in table


def test_missing_or_partial_endpoint_evidence_never_waives_readiness(cloud):
    cloud.bad = {
        "batch-1": {"web": {"github": 503, "pypi": 200}},
        "batch-2": {"web": {"github": 200, "pypi": 200}},
        "batch-3": {"web": {}},
    }
    result, code = cloud.up("batch", "--count", "2", "--over", "3")
    assert code and result["given_out"] == ["batch-2"] and not result.get("shared_readiness")


@pytest.mark.parametrize("fault", ["slow", "network"])
def test_screen_hosts_before_building_the_selected_guest(cloud, monkeypatch, fault):
    from dot_bridge import compute_guest

    built = []
    calls = []
    clock = {"build": 0, "probe": 0, "stage": 0}
    measured = set()
    sampled = time.time() - 1
    end_one = compute_fleet.end_one

    def end_host(manager, fleet, handle):
        if manager.record(handle)["compute"]["alias"] == "work-1":
            assert not built
        return end_one(manager, fleet, handle)

    monkeypatch.setattr(compute_fleet, "end_one", end_host)

    def stage(manager, handle, fleet):
        assert len(measured) == 4, "staging competes with the host samples"
        clock["stage"] = 90
        return handle

    monkeypatch.setattr(compute_guest, "stage_candidate", stage)
    original = compute_admission.launch

    def launch(manager, args):
        if not args.resume:
            handle = cloud.lease(args.lease_name, args.fleet, admitted=False)
            look.change(manager, handle, lambda m: m.update(guest_options={}, admission="incomplete"))
            if getattr(args, "screen_host", False):
                return {"state": "allocated", "handle": handle}, 0
            args.resume = handle
        name = manager.record(args.resume)["compute"]["alias"]
        calls.append(("build", name))
        built.append(name)
        if getattr(args, "screen_host", None) is False:
            assert compute_guest._STAGED.get() == args.resume
        clock["build"] += 310
        return original(manager, args)

    def probe(manager, handle, **options):
        member = manager.record(handle)["compute"]
        calls.append(("probe", member["alias"]))
        time.sleep(0.05)  # Give a concurrent staging task time to run.
        clock["probe"] = 80
        speed = dict(
            cpu=EPYC,
            rounds=[1.0, 1.0],
            seconds=1.0,
            cpus=4,
            at=time.time(),
            boot="b",
            download=None,
            network={"rounds": [], "asked": 0},
        )
        bad = member["alias"] == "work-1"
        if bad and fault == "slow":
            speed.update(seconds=5.0, rounds=[5.0, 5.0])
        code = "503" if bad and fault == "network" else "200"
        rounds = [{"at": sampled - age, "targets": {"test": [code, 20]}} for age in (80, 40, 0)]
        speed["network"] = look.network.summary(rounds)

        def save(m):
            m.update(speed=speed)
            look.network.remember(m, rounds, "b", sampled)

        look.change(manager, handle, save)
        measured.add(handle)
        return handle, speed

    monkeypatch.setattr(compute_admission, "launch", launch)
    monkeypatch.setattr(look, "measure", probe)
    out, code = cloud.up("work", "--count", "1", "--over", "4")
    assert code == 0, out
    assert len(built) == 1 and built == out["given_out"]
    assert "work-1" in cloud.ended and "work-1" not in built
    assert [kind for kind, _ in calls] == ["probe"] * 4 + ["build"]
    assert clock == {"build": 310, "probe": 80, "stage": 90}
    assert len(measured) == 4


def test_screening_executes_on_container_without_guest_login(cloud, monkeypatch):
    name = cloud.lease("work")
    look.change(cloud.manager, name, lambda m: m.update(guest_options={}, admitted_at=None, fleet="sample"))
    row = cloud.manager.record(name)
    row["environment_id"] = "container"
    cloud.manager._store(name, row)
    calls = []
    monkeypatch.setattr(compute_draft, "access", lambda *args, **opts: "verified")

    def execute(ident, argv, **opts):
        calls.append((ident, opts["timeout_ms"]))
        return {
            "exit_code": 0,
            "stdout": json.dumps(
                dict(rounds=[1, 1], boot="b", cpu=EPYC, cpus=4, load=90, probes=[[1, [["200", 20], ["200", 40]]]])
            ),
        }

    monkeypatch.setattr(cloud.manager.service, "execute", execute)
    _, speed = look.measure(cloud.manager, name, host=True)
    assert calls == [("container", (look.SPEED_S + look.network.MEASURE_SPAN_S + 8) * 1000)]
    assert speed["source"] == "host"


def test_full_profile_reports_account_leases_and_profiles_with_space(cloud, monkeypatch):
    from dot_bridge import mcp_profile_leases, slot_holders

    homes = {cloud.home: "primary", cloud.home / "second": "second"}
    monkeypatch.setattr(slot_holders, "_profiles", lambda: homes)
    monkeypatch.setattr(mcp_profile_leases, "capacity", lambda home, *args, **kw: 2 if home != cloud.home else 0)
    cloud.free = 0
    handle = cloud.lease("old")
    row = cloud.manager.record(handle)
    cloud.manager._store(handle, {**row, "account": "offline"})
    result, code = cloud.up("work", "--count", "1")
    assert code == 1
    assert result["capacity"] == {"profile": "primary", "recorded_leases": 1, "available_profiles": {"second": 2}}
    assert "primary" in result["detail"] and "1 recorded lease" in result["detail"] and "second" in result["detail"]


def test_cancel_can_end_unadmitted_spare_when_list_disk_is_full(cloud, monkeypatch):
    cloud.bad["work-1"] = {"disk_free_bytes": 0}
    report, code = cloud.up("work", "--count", "1", "--over", "1")
    assert code and cloud.names(tagged=True) == ["work-1"]
    ident = report["id"]
    (handle,) = cloud.manager.records()
    look.change(cloud.manager, handle, lambda m: m.update(guest_options={}, admitted_at=None))

    def full(self, **changes):
        raise OSError(28, "No space left")

    with monkeypatch.context() as patch:
        patch.setattr(compute_fleet.Fleet, "save", full)
        result, code = cloud.up("--cancel", ident)
        assert code and result["cancel_argv"][-1] == ident
    assert cloud.names() == [] and cloud.leases == len(cloud.ended) == 1
    assert cloud.up("--cancel", ident)[1] == 0


def test_unreadable_profile_discovery_marks_capacity_partial(cloud, monkeypatch):
    from dot_bridge import mcp_compute, slot_holders

    monkeypatch.setattr(slot_holders, "_profiles", lambda: None)
    cloud.free = 0
    report, code = cloud.up("work", "--count", "1")
    assert report["capacity"]["partial"]
    assert "at least 0" in report["detail"]
    assert mcp_compute.compact(report, code)["capacity"] == report["capacity"]


def test_signed_out_profile_cannot_offer_its_stale_publication(cloud, monkeypatch):
    from dot_bridge import compute_capacity, slot_holders

    other = cloud.home / "second"
    (other / ".dot_bridge").mkdir(parents=True)
    (other / ".dot_bridge/cloud-readiness.json").write_text(
        json.dumps({"account": "a" * 64, "publications": {"config": {"name": "compute"}}})
    )
    from dot_bridge import mcp_profile_leases

    monkeypatch.setattr(mcp_profile_leases, "compute_config_name", lambda name: True)
    monkeypatch.setattr(configurations, "free", lambda manager, names, blocked, **kw: list(names))
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {cloud.home: "first", other: "second"})
    report = {}
    compute_capacity.explain(cloud.manager, report)
    assert report["capacity"]["available_profiles"] == {}


@pytest.mark.parametrize("break_at_end", ["interrupt", "disk", "crash", "service"])
def test_resume_finishes_rejected_host_before_another_allocation(cloud, monkeypatch, break_at_end):
    from dot_bridge import compute_guest

    report, handles = unfinished(cloud)
    old = handles["work-1"]
    row = cloud.manager.record(old)
    row["compute"].update(guest_options={}, admission="incomplete")
    cloud.manager._store(old, {**row, "state": "running"})
    fleet = compute_fleet.Fleet.read(cloud.home, report)
    fleet.save(cpu=["other processor"])
    monkeypatch.setattr(compute_guest, "stage_candidate", lambda *a: None)
    speed = row["compute"]["speed"]
    monkeypatch.setattr(look, "measure", lambda *a, **k: (old, speed))
    with monkeypatch.context() as cut:
        cut.setattr(compute_fleet.Call, "start_all", lambda *a: None)

        def stop(*args, **kwargs):
            if break_at_end == "interrupt":
                raise KeyboardInterrupt
            if break_at_end == "crash":
                raise SystemExit
            if break_at_end == "disk":
                raise OSError(28, "disk full")
            raise BridgeError("No response", code="release_unconfirmed")

        cut.setattr(compute_fleet.Call, "end", stop)
        if break_at_end == "crash":
            with pytest.raises(SystemExit):
                cloud.up("--continue", report)
        else:
            assert cloud.up("--continue", report)[1] != 0
    assert cloud.leases == 1 and list(cloud.manager.records()) == [old]
    # Model an unavailable service on the next invocation. Nothing else is leased or admitted.
    with monkeypatch.context() as refused:
        refused.setattr(compute_lifecycle, "down", lambda *a, **k: ({"reason": "release_unconfirmed"}, 1))
        answer, code = cloud.up("--continue", report)
        assert code and answer["not_given_out"] == ["work-1"]
        assert not cloud.starts and not cloud.resumed
    # Once the release succeeds, normal selection may resume.
    cloud.cpu["work-1"] = "other processor"
    monkeypatch.setattr(look, "measure", lambda manager, handle, **k: (handle, {**speed, "cpu": "other processor"}))
    answer, code = cloud.up("--continue", report)
    assert code == 0 and answer["given_out"] == ["work-1"]
    assert cloud.leases == 2 and cloud.ended == ["work-1"] and old not in cloud.manager.records()


def test_interrupt_with_full_journal_reports_the_existing_lease(cloud, monkeypatch):
    def interrupt(call):
        cloud.lease("work-1", call.fleet.ident, admitted=False)

        def full(*args, **kwargs):
            raise OSError(28, "disk full")

        monkeypatch.setattr(call.fleet, "save", full)
        raise KeyboardInterrupt

    monkeypatch.setattr(compute_fleet.Call, "run", interrupt)
    result, code = cloud.up("work", "--count", "1")
    assert code == 130 and result["not_given_out"] == ["work-1"]
    assert "not saved" in result["detail"]
    assert cloud.up(*result["cancel_argv"][-2:])[1] == 0
    assert cloud.leases == len(cloud.ended) == 1


@pytest.mark.parametrize("decision", ["rejected", "different handle", "claimed", "active controller"])
def test_timer_recovers_only_the_orphaned_rejected_host(cloud, monkeypatch, decision):
    ident, handles = unfinished(cloud)
    handle = handles["work-1"]
    row = cloud.manager.record(handle)
    row["compute"].update(guest_options={}, admission="incomplete")
    cloud.manager._store(handle, {**row, "state": "running"})
    if decision == "claimed":
        compute_fleet_mark.take(cloud.manager, [handle])
    fleet = compute_fleet.Fleet.read(cloud.home, ident)
    fleet.save(rejecting={"work-1": "env-" + "f" * 32 if decision == "different handle" else handle})
    commits = []

    def retire(manager, key, skip_copy):
        assert key == handle and skip_copy
        commits.append(key)
        manager._store(key, {**manager.record(key), "state": "cleanup_pending"})

    def check(key, expected, *, wait):
        if cloud.manager.record(key)["state"] == "cleanup_pending":
            cloud.manager._store(key, None)
            cloud.ended.append("work-1")

    monkeypatch.setattr(compute_lifecycle, "request_retirement", retire)
    monkeypatch.setattr(cloud.manager, "_check_lease", check)
    timer = compute_maintenance.Visits(lambda: cloud.manager)
    with fleet.alone() if decision == "active controller" else nullcontext():
        timer.visit(handle, cloud.manager.record(handle), None)
    assert len(commits) == len(cloud.ended) == int(decision == "rejected")
    assert len(cloud.names()) + len(cloud.ended) == cloud.leases == 1


@pytest.mark.parametrize("guest_appears", ["before inspection", "before release"])
def test_existing_guest_disk_is_inspected_even_before_first_admission(cloud, monkeypatch, guest_appears):
    ident, handles = unfinished(cloud)
    handle = handles["work-1"]
    row = cloud.manager.record(handle)
    row["compute"]["guest_options"] = {}
    if guest_appears == "before inspection":
        row["compute"]["uml_identity"] = {"name": "work-1"}
    else:
        change = look.change

        def appeared(manager, key, edit, **kwargs):
            monkeypatch.setattr(look, "change", change)
            change(manager, key, lambda member: member.update(uml_identity={"name": "work-1"}))
            return change(manager, key, edit, **kwargs)

        monkeypatch.setattr(look, "change", appeared)
    cloud.manager._store(handle, {**row, "state": "running"})
    cloud.unsaved.add("work-1")
    answer, code = cloud.up("--cancel", ident)
    assert code and cloud.manager.record(handle) and not cloud.ended
    if guest_appears == "before release":
        assert answer["cancel_argv"][-1] == ident
        answer, code = cloud.up("--cancel", ident)
    assert answer["kept"] == ["work-1"] and cloud.looked == ["work-1"]


@pytest.mark.parametrize("sample", ["unreachable", "processor missing"])
def test_unusable_sample_releases_the_empty_host_even_on_a_shortfall(cloud, monkeypatch, sample):
    from dot_bridge import compute_guest

    def allocate(manager, args):
        assert not args.resume
        handle = cloud.lease(args.lease_name, args.fleet, admitted=False)
        look.change(manager, handle, lambda member: member.update(guest_options={}, admission="incomplete"))
        return {"state": "allocated", "handle": handle}, 0

    def measure(manager, worker, **kwargs):
        if sample == "unreachable":
            raise BridgeError("No usable observation.", code="env_bad_response")
        return worker, dict(at=time.time(), cpu=None, seconds=1.0)

    monkeypatch.setattr(compute_admission, "launch", allocate)
    monkeypatch.setattr(compute_guest, "stage_candidate", lambda *a: None)
    monkeypatch.setattr(look, "measure", measure)
    report, code = cloud.up("work", "--count", "1", "--over", "1", "--cpu", "wanted")
    assert code and not report["given_out"]
    assert not cloud.names() and cloud.ended == ["work-1"] and cloud.leases == 1
    assert report["continue_argv"] and not report.get("cancel_argv")


def test_journal_write_failure_still_attempts_release_of_rejected_hosts(cloud, monkeypatch):
    from dot_bridge import compute_guest

    def allocate(manager, args):
        handle = cloud.lease(args.lease_name, args.fleet, admitted=False)
        look.change(manager, handle, lambda member: member.update(guest_options={}, admission="incomplete"))
        return {"state": "allocated", "handle": handle}, 0

    save = compute_fleet.Fleet.save

    def full(fleet, **changes):
        if "unfit" in changes:
            raise OSError(28, "No space left")
        return save(fleet, **changes)

    monkeypatch.setattr(compute_fleet.Fleet, "save", full)
    monkeypatch.setattr(compute_admission, "launch", allocate)
    monkeypatch.setattr(compute_guest, "stage_candidate", lambda *a: None)
    monkeypatch.setattr(
        look, "measure", lambda manager, handle, **k: (handle, dict(at=time.time(), cpu=EPYC, seconds=1))
    )
    report, code = cloud.up("work", "--count", "1", "--over", "2", "--cpu", "wanted")
    assert code and report["given_out"] == []
    assert cloud.leases == len(cloud.ended) == 2 and not report["not_given_out"]


def test_capacity_counts_only_identified_leases_in_the_checked_profiles(cloud, monkeypatch):
    from dot_bridge import compute_capacity, mcp_compute, mcp_profile_leases

    first = cloud.lease("first")
    cloud.lease("unattributed")
    row = {**cloud.manager.record(first), "account": "offline", "environment_id": "shared"}
    cloud.manager._store(first, row)
    other = Environments(cloud.home / "second", None, None)
    other.path.parent.mkdir(parents=True)
    other._store("env-" + "a" * 32, row)
    other._store("env-" + "b" * 32, {**row, "environment_id": "another"})
    monkeypatch.setattr(mcp_profile_leases, "capacity", lambda *a, **k: 0)
    for homes, expected in (({cloud.home: "current"}, 1), ({cloud.home: "current", other.home: "second"}, 2)):
        report = {}
        compute_capacity.explain(cloud.manager, report, profiles=homes)
        assert report["capacity"]["recorded_leases"] == expected
        assert report["capacity"].get("partial") and "checked profile records" in report["detail"]
        view = mcp_compute.compact(report, 1, http=len(homes) == 1)
        assert view["capacity"]["partial"] and view["capacity"]["recorded_leases"] == expected


KEY_TABLE = [  # key, flag, what 0.2.5 does, what 0.2.4 did. Only a start without a key and without a flag differs.
    ("none", [], (False, True), "refused"),
    ("good", [], (True, False), (True, False)),
    ("bad", [], "refused", "refused"),
    ("none", ["--ephemeral-tailnet"], (False, True), (False, True)),
    ("good", ["--ephemeral-tailnet"], (False, True), (False, True)),
    ("bad", ["--ephemeral-tailnet"], (False, True), (False, True)),
    ("none", ["--persistent-tailnet"], "refused", "refused"),
    ("good", ["--persistent-tailnet"], (True, False), (True, False)),
    ("bad", ["--persistent-tailnet"], "refused", "refused"),
    ("none", ["--route", "tailnet"], "refused", "refused"),
    ("none", ["--route", "tailnet", "--ephemeral-tailnet"], "refused", None),
    ("none", ["--direct-tailnet"], "refused", "refused"),
    ("none", ["--direct-tailnet", "--ephemeral-tailnet"], "refused", None),
]


@pytest.mark.parametrize("fleet", [False, True])
@pytest.mark.parametrize("key, flags, now, before", KEY_TABLE)
def test_keys_and_tailnet_flags(tmp_path, monkeypatch, key, flags, now, before, fleet):
    assert before in (now, None) or not (key != "none" or flags)
    for name in ("DOT_BRIDGE_TS_CREDENTIAL_FILE", "DOT_BRIDGE_TS_OAUTH_FILE"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "key"
    if key != "none":
        path.write_text("tskey-api-synthetic" if key == "good" else "nothing of use", encoding="utf8")
        flags = [*flags, "--tailscale-credential-file", str(path)]
    args = cli._build_parser().parse_args(["compute", "up", "box", *flags])
    manager, asked = Environments(tmp_path, None, None), []
    manager.path.parent.mkdir(parents=True)
    if key != "none":
        manager.tailscale_credential_file = str(path)
    if fleet:
        options = {name: getattr(args, name) for name in compute_fleet.OPTIONS}
        if now == "refused":
            with pytest.raises(BridgeError) as found:
                compute_fleet.check_key(manager, options)
            assert found.value.code == "invalid_input"
        else:
            compute_fleet.check_key(manager, options)
        return

    def allocate(manager, begin, **options):
        monkeypatch.setattr(manager, "start", lambda **request: asked.append(request["compute_request"]) or {})
        return "c", begin("c")

    monkeypatch.setattr(configurations, "allocate", allocate)
    report, code = compute_admission.launch(manager, args)
    if now == "refused":
        assert code and report["reason"] == "invalid_input" and not asked, report
        return
    options = asked[0]["guest_options"]
    assert (options["persistent"], options["enrollment_optional"]) == now
    assert asked[0].get("tailscale_credential_file") == (None if key == "none" else str(path.resolve()))


@pytest.mark.parametrize("persistent", [False, True])
def test_a_later_key_keeps_the_kind_that_was_asked_for(tmp_path, persistent):
    """A lease that started with --ephemeral-tailnet and a key stays one when its admission is resumed."""
    options = compute_admission.joining_options({"persistent": persistent}, None, "/home/user/key")
    assert options == (persistent, not persistent)
    assert compute_admission.joining_options({"persistent": False}, None, None) == (True, False)
    assert compute_admission.joining_options({"persistent": True}, False, "/home/user/key") == (False, True)


def test_continue_preserves_guest_route_policy(cloud, monkeypatch):
    launch = compute_admission.launch
    calls = []

    def observe(manager, args):
        calls.append((args.via, args.no_fallback))
        return launch(manager, args)

    monkeypatch.setattr(compute_admission, "launch", observe)
    cloud.at = ("start", "work-1")
    out, code = cloud.up("work", "--count", "1", "--over", "1", "--via", "warp", "--no-fallback")
    assert code == 130
    out, code = cloud.up("--continue", out["id"])
    assert code == 0
    assert calls == [("warp", True), ("warp", True)]
