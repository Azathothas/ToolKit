# SPDX-License-Identifier: 0BSD
"""What a review of `compute up --count` and of the build line found, as tests. Each fault failed before its repair."""

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_compute_fleet import cloud as cloud
from test_compute_fleet import EPYC

from dot_bridge import cloud_env, compute_fleet, compute_fleet_end, compute_job, compute_lifecycle, compute_machine
from dot_bridge import compute_fleet_look as look
from dot_bridge import compute_repeat, compute_unsaved, machines, work_placement
from dot_bridge.errors import BridgeError

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the program of the machine")
EMPTY = dict(looked_in=["/workspace"], complete=True, unfinished=[], repositories=[], data=[])


def handles(manager):
    return {row["compute"]["alias"]: handle for handle, row in manager.records().items()}


# --- 1. the wrong machine ---------------------------------------------------------------------------------------------


def three_of_four(cloud):
    cloud.bad = {name: {"missing": ["git"]} for name in ("work-1", "work-2", "work-3")}
    out, code = cloud.up("work", "--count", "4", "--over", "5")
    assert code == 1 and "work-1" in out["not_given_out"]
    cloud.bad, cloud.seconds = {}, {"work-1": 5.0}
    return out


def test_continue_keeps_a_machine_with_unsaved_work(cloud):
    out = three_of_four(cloud)
    cloud.unsaved = {"work-1"}  # Somebody worked there. `--cancel` asks the same guard and keeps it.
    cloud.up("--continue", out["id"])
    assert "work-1" in cloud.names()


def test_continue_keeps_a_machine_that_the_user_renews(cloud):
    out = three_of_four(cloud)
    keep = compute_lifecycle.keep_request("48h")  # What `compute keep work-1 --for 48h` stores.
    look.change(cloud.manager, handles(cloud.manager)["work-1"], lambda member: member.update(keep=keep))
    cloud.up("--continue", out["id"])
    assert "work-1" in cloud.names()


def test_a_job_without_a_name_never_goes_to_a_spare_machine(cloud, monkeypatch):
    """`compute job start -- CMD` takes the idlest lease. That is a spare one of a running `--count`."""
    user = cloud.lease("mine")
    spare = cloud.lease("work-9", fleet="work-1228-1")
    monkeypatch.setattr(machines, "load", lambda home: {})
    monkeypatch.setattr(compute_job, "ask", lambda m, handle, verb: ({"jobs": []}, 0))
    monkeypatch.setattr(compute_machine, "condition", lambda row: "running")
    loads = {"mine": 0.9, "work-9": 0.0}
    monkeypatch.setattr(compute_machine, "report", lambda member, now: {"load": [loads[member["alias"]]], "cpus": 4})
    assert work_placement.choose(cloud.manager, False)["machine"] == user != spare


@linux
def test_cancel_keeps_a_machine_with_outputs_and_names_them(cloud, tmp_path, monkeypatch):
    """The real program of the look, with the arguments that `cancel` gives to the guard."""
    cloud.at = ("check", None)
    out, _ = cloud.up("work", "--count", "1", "--over", "1")
    work, home = tmp_path / "machine", tmp_path / "user"
    (work / "outputs").mkdir(parents=True)
    home.mkdir()
    (work / "outputs" / "result.csv").write_text("a day of work")
    looks = []

    def remains(manager, handle, *, skip_copy=False, **options):
        outputs = json.dumps([] if skip_copy else ["outputs"])  # As compute_fleet_end.remains does.
        argv = [sys.executable, "-IB", "-c", compute_unsaved.LOOK, outputs, "20", handle, str(work), str(home / "shm")]
        env = {"PATH": os.environ["PATH"], "HOME": str(home)}
        found = json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)
        looks.append((skip_copy, found["data"]))
        return {"state": "found" if found["data"] else "empty", "unsaved": found}

    monkeypatch.setattr(compute_fleet_end, "remains", remains)
    out, code = cloud.up("--cancel", out["id"])  # The stand-in of `down` asserts skip_copy=True: nothing is copied.
    assert cloud.names() == ["work-1"] and code == 1 and out["kept"] == ["work-1"], looks
    assert "outputs" in out["machines"][0]["detail"]


def several(cloud, monkeypatch, left):
    monkeypatch.setattr(compute_fleet_end, "remains", left)
    monkeypatch.setattr("dot_bridge.compute_share.tell_before_end", lambda *a: None)
    ended = []

    def down(manager, lease, say, **options):
        from dot_bridge.compute_session import resolve_handle

        handle = resolve_handle(manager, lease)
        manager._store(handle, None)
        ended.append(handle)
        return {"state": "released", "reason": "lease_reconciled"}, 0

    monkeypatch.setattr(compute_lifecycle, "down", down)
    return ended


def down_args(*names, **changes):
    options = dict(handle=names[0], more_handles=list(names[1:]), save=None, include_credentials=False)
    return SimpleNamespace(**{**options, "skip_copy": False, "yes": False, **changes})


def test_down_of_several_never_ends_a_new_machine_with_an_old_name(cloud, monkeypatch):
    first, _ = cloud.lease("a"), cloud.lease("b")
    ended = several(cloud, monkeypatch, lambda m, name, **o: {"state": "unknown", "why": "it did not answer"})
    fresh = []

    def ask(question):  # The question stands. Meanwhile `a` ends by itself and another command takes the name.
        cloud.manager._store(first, None)
        fresh.append(cloud.lease("a"))
        return True

    compute_fleet_end.down_several(cloud.manager, down_args("a", "b"), ask=ask, say=lambda text: None)
    assert fresh[0] not in ended


def test_the_mark_does_not_come_back_from_a_writer_with_an_older_copy(cloud):
    """The lease timer read the record before the hand-over and stores its visit after it."""
    handle = cloud.lease("work-1", fleet="work-1228-1")
    fleet = compute_fleet.Fleet(cloud.home, "work-1228-1", {"options": {"keep": "48h"}, "giving": {}})
    timer = cloud.manager.record(handle)
    compute_fleet.hand_over(cloud.manager, fleet, handle)
    timer["compute"]["timer"] = {"last_tick": time.time(), "next_due": 0}
    cloud.manager._store(handle, timer)
    member = cloud.manager.record(handle)["compute"]
    assert "fleet" not in member and member["keep"]["until"] and member["timer"]
    with pytest.raises(BridgeError):
        compute_fleet.end_one(cloud.manager, fleet, handle)


def test_a_copied_list_ends_nothing(cloud):
    out = three_of_four(cloud)
    folder, before = compute_fleet.folder(cloud.home), cloud.names()
    (folder / "copy.json").write_text((folder / f"{out['id']}.json").read_text())
    cloud.up("--cancel", "copy")
    assert cloud.names() == before and not cloud.ended


# --- 2. what stays behind ---------------------------------------------------------------------------------------------


def test_one_lease_that_ends_during_the_call_costs_only_itself(cloud, monkeypatch):
    choose = compute_fleet.Call.choose

    def then_one_ends(call, order, wanted):
        good = choose(call, order, wanted)
        cloud.manager._store(handles(cloud.manager)[good[0]], None)  # `compute down`, or the end of its grant.
        return good

    monkeypatch.setattr(compute_fleet.Call, "choose", then_one_ends)
    out, _ = cloud.up("work", "--count", "3")  # Here one ends in each round, until no spare one is left.
    assert len(out["given_out"]) == 2 and len(cloud.names()) == 2 and out["continue_argv"]


def test_continue_reads_a_list_that_another_command_has_just_finished(cloud, monkeypatch):
    out = three_of_four(cloud)
    alone, leases, state = compute_fleet.Fleet.alone, [], {"first": True}

    def late(fleet):
        if state.pop("first", False):  # Between the read of the list and its lock the other command does all.
            cloud.up("--continue", out["id"])
            leases.append(cloud.leases)
        return alone(fleet)

    monkeypatch.setattr(compute_fleet.Fleet, "alone", late)
    try:
        cloud.up("--continue", out["id"])
    except BridgeError:
        pass
    assert cloud.leases == leases[0]


# --- 4. the measure ---------------------------------------------------------------------------------------------------


def test_a_measurement_that_failed_ends_no_machine_if_cpu_was_named(cloud, monkeypatch):
    def offline(manager, lease):
        raise BridgeError("The service does not answer.", code="upstream_unavailable")

    monkeypatch.setattr(look, "measure", offline)
    out, code = cloud.up("work", "--count", "2", "--over", "4", "--cpu", "9V74")
    details = {one["detail"] for one in out["machines"]}
    assert code == 1 and not cloud.ended, details


def speeds(cpu, *seconds):
    return {f"{cpu}{n}": {"seconds": value, "cpu": cpu} for n, value in enumerate(seconds)}


def test_a_good_xeon_among_epycs_is_not_called_slow():
    """The times of the live run of the builder: EPYC 0.83 to 0.85 s, Xeon up to 1.31 s."""
    ratio = look.compare({**speeds("epyc", 0.83, 0.84, 0.85, 0.84), **speeds("xeon", 1.31)})
    assert ratio["xeon0"] is None and not look.is_slow(ratio["xeon0"]) and ratio["epyc0"]


def test_slow_needs_four_machines_of_one_processor():
    """The rule of the parent. The review wanted the word for two machines, too."""
    assert set(look.compare(speeds("epyc", 1.0, 1.1, 2.9)).values()) == {None}
    ratio = look.compare(speeds("epyc", 1.0, 1.1, 1.0, 2.9))
    assert look.is_slow(ratio["epyc3"]) and not look.is_slow(ratio["epyc1"])


def test_a_neighbour_in_one_round_makes_no_good_machine_slow():
    found = dict(disks=[900], cpus=4, cpu=EPYC, load=0.1, boot="b")
    good = look.read_speed(json.dumps({**found, "rounds": [0.84, 0.84]}))
    disturbed = look.read_speed(json.dumps({**found, "rounds": [0.84, 2.4]}))
    ratio = look.compare({"a": good, "b": good, "c": good, "d": disturbed})
    assert ratio["d"] == 1.0
    assert "uneven, 0.84 s and 2.40 s" in look.measure_table({"machines": [{"name": "d", **disturbed, "ratio": 1.0}]})


# --- 5. down --yes and down of several --------------------------------------------------------------------------------


def test_the_look_of_yes_gives_the_service_no_more_than_15_seconds():
    asked = []

    def unary(method, request, *, timeout):
        asked.append(timeout)
        raise ValueError("no answer")

    service = cloud_env.EnvService(SimpleNamespace(unary=unary))
    row = {"environment_id": "e", "compute": {"generation": "env-" + "0" * 32}}
    with pytest.raises(compute_unsaved.Undecided):
        compute_unsaved.look(SimpleNamespace(service=service), row, ["outputs"], limit=compute_fleet_end.QUICK_S)
    assert max(asked) <= compute_fleet_end.QUICK_S


def test_yes_for_several_machines_takes_the_short_look(cloud, monkeypatch):
    cloud.lease("a"), cloud.lease("b")
    seen = []

    def remains(manager, name, *, skip_copy=False, quick=False):
        seen.append(quick)
        return {"state": "empty", "unsaved": EMPTY}

    several(cloud, monkeypatch, remains)
    compute_fleet_end.down_several(cloud.manager, down_args("a", "b", yes=True), ask=None, say=lambda text: None)
    assert seen == [True, True]


def test_the_same_down_of_several_can_be_repeated(cloud, monkeypatch):
    """`a` ended, the end of `b` was not confirmed. The same command again must end `b`."""
    b = cloud.lease("b")
    ended = several(cloud, monkeypatch, lambda m, name, **o: {"state": "empty", "unsaved": EMPTY})
    try:
        compute_fleet_end.down_several(cloud.manager, down_args("a", "b"), ask=None, say=lambda text: None)
    except BridgeError:
        pass
    assert ended == [b]


def test_volumes_are_not_lost_without_a_question(cloud, monkeypatch):
    cloud.lease("a"), cloud.lease("b")
    held = {"containers": [], "volumes": [["pgdata", 10**10]], "files": [], "large_files": 0, "missed": []}
    left = {"state": "empty", "unsaved": EMPTY, "holdings": held}
    ended = several(cloud, monkeypatch, lambda m, name, **o: dict(left))
    compute_fleet_end.down_several(cloud.manager, down_args("a", "b"), ask=None, say=lambda text: None)
    assert not ended


# --- 3. the line ------------------------------------------------------------------------------------------------------


@linux
def test_the_line_holds_when_its_waiters_are_killed(tmp_path):
    path, log = tmp_path / "build.lock", tmp_path / "log"
    program = (
        "import sys,time,os\nfrom dot_bridge.compute_repeat import take\n"
        "with take(sys.argv[1], 60):\n"
        " fd=os.open(sys.argv[2],os.O_CREAT|os.O_WRONLY|os.O_APPEND)\n"
        " os.write(fd,b'in %d\\n'%os.getpid()); time.sleep(0.15); os.write(fd,b'out %d\\n'%os.getpid())\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(compute_repeat.__file__).parents[1])}
    crowd = [subprocess.Popen([sys.executable, "-c", program, str(path), str(log)], env=env) for _ in range(20)]
    time.sleep(1.5)
    killed = random.Random(7).sample(crowd, 8)
    for one in killed:
        one.kill()
        time.sleep(0.05)
    codes = [one.wait(60) for one in crowd]
    dead = {one.pid for one in killed}
    assert all(code == 0 for one, code in zip(crowd, codes, strict=True) if one.pid not in dead)
    inside = None
    for word, pid in (line.split() for line in log.read_text().splitlines()):
        if word == "in":
            assert inside is None or int(inside) in dead
            inside = pid
        else:
            assert inside == pid
            inside = None
    with compute_repeat.take(
        path, 5
    ):  # One that was killed can have been the last in the line. The next one removes it.
        pass
    assert not list(path.with_suffix(".queue").glob("*.ticket"))
