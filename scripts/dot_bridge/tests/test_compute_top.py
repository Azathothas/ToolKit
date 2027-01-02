"""`compute top`: what the timers saw of every machine, and the reasons to act before one fails."""

import json
import os
import sys
import time
from unittest.mock import Mock

from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_lease_repair import machine  # noqa: F401
from test_machine_report import GB, GIB, SEEN, listing, watched

from dot_bridge import cli, compute_errors, compute_guest, compute_machine, compute_top, slot_holders
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

FULL = {
    **SEEN,
    "load": [6.2, 5.0],
    "memory_used_bytes": 8 * GIB,
    "memory_largest": None,
    "busy_us": 10**9,
    "net_in_bytes": 10**9,
    "net_out_bytes": 10**8,
    "boot": "boot-1",
    "grows": False,
}
# Scripts read these. Add keys, never rename or remove one.
KEYS = [
    "profile",
    "name",
    "handle",
    "state",
    "size",
    "observed_at",
    "observed_seconds_ago",
    "old",
    "cpus",
    "cpu_model",
    "cpu_type",
    "speed_seconds",
    "unfit",
    "download",
    "jobs_running",
    "workers_running",
    "cpu_percent",
    "load_1m",
    "load_5m",
    "memory_bytes",
    "memory_used_percent",
    "disk_bytes",
    "disk_free_bytes",
    "disk_used_percent",
    "disk_full_in_seconds",
    "disk_can_grow_to_bytes",
    "processes",
    "process_limit",
    "process_percent",
    "net_in_bytes_per_second",
    "net_out_bytes_per_second",
    "answer_seconds",
    "age_seconds",
    "platform_up_seconds",
    "expires_at",
    "remaining_seconds",
    "kept_until",
    "assigned_to",
    "given_out",
    "shares",
    "group",
    "kernel_old",
    "kernel_started_old",
    "router_old",
    "tls",
    "warnings",
]


@pytest.fixture(autouse=True)
def one_profile(monkeypatch):
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {})


def facts(m, **change):
    """What the timer stored about the machine."""
    row = m.record(HANDLE)
    seen = dict(
        SEEN,
        process_limit=32_000,
        at=time.time(),
        load=[1.0, 1.0],
        memory_used_bytes=8 * GIB,
        answer_s=0.6,
        boot="b",
        grows=False,
    )
    seen.pop("portal")
    row["compute"].update(alias="dev", machine={**seen, **change})
    row["compute"]["timer"] = {"last_tick": time.time(), "next_due": time.time() + 30}
    m._store(HANDLE, row)
    return row


def earlier(m, seconds, **change):
    """The last look was so long ago, and saw this."""
    row = m.record(HANDLE)
    row["compute"]["machine"].update(at=time.time() - seconds, **change)
    m._store(HANDLE, row)


def top(m, *argv):
    return cli.main(["--codex-home", str(m.home), "compute", "top", *argv])


def reasons(m):
    (row,) = compute_top.look(m.home)["machines"]
    return {found["reason"]: found["text"] for found in row["warnings"]}


def test_two_looks_of_the_timer_give_the_use_between_them(machine, monkeypatch, capsys):  # noqa: F811
    watched(machine.m, monkeypatch, **FULL)
    machine.visit()
    (row,) = compute_top.look(machine.m.home)["machines"]
    assert (row["load_1m"], row["memory_used_percent"], row["cpu_percent"]) == (6.2, 25, None)
    earlier(machine.m, 300)
    later = {**FULL, "busy_us": 10**9 + 300 * 8 * 10**6 // 2, "net_in_bytes": 10**9 + 300 * 2_000_000}
    watched(machine.m, monkeypatch, **later)
    machine.visit()
    (row,) = compute_top.look(machine.m.home)["machines"]
    assert row["cpu_percent"] in (49, 50) and row["net_out_bytes_per_second"] == 0
    assert 1_900_000 < row["net_in_bytes_per_second"] <= 2_000_000
    capsys.readouterr()
    assert top(machine.m) == 0
    shown = capsys.readouterr().out.splitlines()
    assert shown[0].split()[:6] == ["NAME", "STATE", "PROCESSOR", "SPEED", "WORK", "CPU"]
    assert "6.2/8" in shown[1] and "25% of 32G" in shown[1] and "50% of 100G" in shown[1] and "2.0MB / 0B" in shown[1]


def test_counters_of_another_boot_say_nothing(machine, monkeypatch):  # noqa: F811
    watched(machine.m, monkeypatch, **FULL)
    machine.visit()
    earlier(machine.m, 300)
    watched(machine.m, monkeypatch, **{**FULL, "boot": "boot-2", "busy_us": 2 * 10**9, "net_in_bytes": 2 * 10**9})
    machine.visit()
    (row,) = compute_top.look(machine.m.home)["machines"]
    assert row["cpu_percent"] is None and row["net_in_bytes_per_second"] is None and row["load_5m"] == 5.0


def test_top_asks_no_machine_no_service_and_no_sign_in(live, monkeypatch, capsys):  # noqa: F811
    facts(live.m)
    refuse = Mock(side_effect=AssertionError("top asked somebody"))
    monkeypatch.setattr("dot_bridge.cloud_env.EnvService._unary", refuse)
    monkeypatch.setattr("dot_bridge.auth.AuthManager.read", refuse)
    assert top(live.m, "--json") == 0
    answer = json.loads(capsys.readouterr().out)
    (row,) = answer["machines"]
    assert answer["schema"] == "compute-top/1" and answer["errors"] == {} and list(row) == KEYS
    assert (row["name"], row["state"], row["size"], row["old"]) == ("dev", "running", "8v32g100d", False)
    assert row["warnings"] == [] and row["expires_at"].endswith("Z")


def test_thirty_machines_on_three_profiles_and_one_that_cannot_be_read(live, tmp_path, monkeypatch, capsys):  # noqa: F811
    facts(live.m)
    rows = json.loads(live.m.path.read_text())
    places = {live.m.home: "first"}
    for name in ("second", "third", "broken"):
        home = tmp_path / name
        (home / ".dot_bridge/env").mkdir(parents=True)
        places[home] = name
        many = {}
        for n in range(15):
            handle = f"env-{n:032x}"
            row = json.loads(json.dumps(rows[HANDLE]))
            row["compute"].update(generation=handle, alias=f"{name}-{n}")
            many[handle] = row
        text = json.dumps(many) if name != "broken" else "{"
        (home / ".dot_bridge/env/leases.json").write_text(text)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: dict(places))
    monkeypatch.setattr("dot_bridge.env_access.REGISTRY_READ_WAIT_S", 0)
    started = time.monotonic()
    assert top(live.m, "--json") == 1
    assert time.monotonic() - started < 5
    answer = json.loads(capsys.readouterr().out)
    count = {name: sum(m["profile"] == name for m in answer["machines"]) for name in places.values()}
    assert count == {"first": 1, "second": 15, "third": 15, "broken": 0}
    assert list(answer["errors"]) == ["broken: leases"]
    assert top(live.m, "--json", "--this-profile") == 0
    assert len(json.loads(capsys.readouterr().out)["machines"]) == 1


def test_old_values_are_told_as_the_past(live, capsys):  # noqa: F811
    facts(live.m, at=time.time() - 7200, disk_used_bytes=95 * GB, disk_free_bytes=5 * GB, load=[99.0, 99.0])
    found = reasons(live.m)
    assert found["disk_high"].startswith("The disk was 95 percent full 2h00m ago") and "busy" not in found
    assert compute_top.look(live.m.home)["machines"][0]["old"] is True
    top(live.m)
    shown = capsys.readouterr().out
    assert "95%? of 100G" in shown and "2h00m ago" in shown and "? is a value of more than 15m ago" in shown


@pytest.mark.parametrize(
    "change,reason,words",
    [
        (dict(disk_used_bytes=85 * GB, disk_free_bytes=15 * GB), "disk_high", "85 percent full"),
        (
            # 10 GB in ten minutes, and 35 are left.
            dict(disk_used_bytes=65 * GB, disk_free_bytes=35 * GB, before=(600, 55 * GB)),
            "disk_filling",
            "65 percent full, and full in about 35m if it goes on like this",
        ),
        (dict(disk_used_bytes=65 * GB, disk_free_bytes=35 * GB, before=(600, 60 * GB)), None, None),
        (
            dict(memory_used_bytes=28 * GIB, memory_largest=["rustc", 9 * 10**9]),
            "memory_high",
            "88 percent in use. The largest program is rustc with 9.0 GB",
        ),
        (dict(memory_used_bytes=26 * GIB), None, None),
        (dict(processes=27_859), "processes_high", "27859 of about 32000"),
        (dict(load=[40.0, 32.0]), "busy", "load 32 on 8 processors"),
        (dict(load=[9.0, 9.0], answer_s=14.0), "busy", "answered after 14 s"),
        (dict(load=[0.1, 0.1], answer_s=14.0), None, None),  # A slow network, not a busy machine.
        (dict(host_free_bytes=1_200_000_000), "host_disk_high", "has 1.2 GB left"),
        (dict(missed={"since": 1, "count": 2}), "no_answer", "did not answer the last 2 looks"),
        (dict(missed={"since": 1, "count": 1}), None, None),
    ],
)
def test_the_reasons_come_before_the_machine_fails(live, change, reason, words):  # noqa: F811
    change = dict(change)
    if "before" in change:
        seconds, used = change.pop("before")
        change["earlier"] = {"at": time.time() - seconds, "disk_used_bytes": used}
    facts(live.m, **change)
    found = reasons(live.m)
    assert list(found) == ([reason] if reason else [])
    if reason:
        assert words in found[reason]
        assert words in listing(live.m)[1]["compute"]["warning"]  # ls and status say the same


def test_the_lease_itself_can_be_the_reason(live):  # noqa: F811
    row = facts(live.m)
    row["compute"].update(grant=time.time() + 600)
    row["compute"]["timer"] = {"last_tick": time.time() - 4000}
    live.m._store(HANDLE, row)
    found = reasons(live.m)
    assert (
        "Save declared outputs now" in found["ends_soon"] and "has not looked at it for 1h06m" in found["timer_silent"]
    )
    row = live.m.record(HANDLE)
    failed = {"at": time.time(), "reason": "service_unreachable", "detail": "No answer from the service."}
    row["compute"].update(grant=time.time() + 90_000)
    row["compute"]["timer"] = {"last_tick": time.time() - 60, "failed": failed}
    live.m._store(HANDLE, row)
    assert "No answer from the service" in reasons(live.m)["timer_hindered"]


def test_a_lease_of_another_build_says_who_looks_after_it(live):  # noqa: F811
    row = facts(live.m)
    row["compute"]["schema"] = 1
    rows = json.loads(live.m.path.read_text())
    live.m.path.write_text(json.dumps({**rows, HANDLE: row}))
    assert list(reasons(live.m)) == ["other_build"]


def test_a_machine_near_its_limit_is_looked_at_every_minute(machine, monkeypatch):  # noqa: F811
    for used, seconds, looks in ((50, 70, 0), (50, 250, 1), (90, 50, 0), (90, 70, 1)):
        watched(machine.m, monkeypatch, **{**FULL, "disk_used_bytes": used * GB, "disk_free_bytes": (100 - used) * GB})
        row = machine.m.record(HANDLE)
        row["compute"].pop("machine", None)
        machine.m._store(HANDLE, row)
        machine.visit()
        earlier(machine.m, seconds)
        calls = watched(machine.m, monkeypatch, **FULL)
        machine.visit()
        assert len(calls) == looks, (used, seconds)


def test_a_machine_that_stops_answering_keeps_its_values_and_says_so(machine, monkeypatch):  # noqa: F811
    watched(machine.m, monkeypatch, **FULL)
    machine.visit()
    earlier(machine.m, 300)
    broken = Mock(side_effect=BridgeError("busy", code="cloud_env_busy"))
    monkeypatch.setattr(machine.m.service, "execute", broken)
    for _ in range(3):
        assert not machine.visit()
    assert "last 3 looks" in reasons(machine.m)["no_answer"] and broken.call_count == 3
    watched(machine.m, monkeypatch, **FULL)
    machine.visit()
    assert "no_answer" not in reasons(machine.m)


def test_two_writers_keep_the_newer_look(live):  # noqa: F811
    facts(live.m, at=1000.0)
    timer = live.m.record(HANDLE)
    facts(live.m, at=3000.0)  # `compute grow` looked again while a visit was under way
    timer["compute"]["machine"] = {**timer["compute"]["machine"], "at": 2000.0}
    draft.check_row(live.m, HANDLE, timer)
    assert timer["compute"]["machine"]["at"] == 3000.0


def test_watch_shows_it_again_until_ctrl_c(live, monkeypatch, capsys):  # noqa: F811
    facts(live.m)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(compute_top.time, "sleep", sleep)
    assert top(live.m, "--watch", "5", "--json") == 0
    lines = capsys.readouterr().out.splitlines()
    assert waits == [5, 5, 5] and [json.loads(line)["machines"][0]["name"] for line in lines] == ["dev"] * 3
    waits.clear()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert top(live.m, "--watch") == 0
    shown = capsys.readouterr().out
    assert waits == [10, 10, 10] and shown.count("\x1b[H\x1b[2J") == 3 and shown.count("Ctrl-C ends it") == 3
    assert top(live.m, "--watch", "0") != 0


def test_a_busy_machine_is_not_called_unverified(lease, monkeypatch):  # noqa: F811
    """The service ends a command at its time limit without an exit status. That is no evidence about the lease."""
    monkeypatch.setattr(lease.m.service, "execute", lambda *a, **k: {"exit_code": None, "stdout": "", "stderr": ""})
    with pytest.raises(BridgeError) as failed:
        session.shell(lease.m, lease.m.record(HANDLE), ["true"])
    assert failed.value.code == "cloud_env_busy" and session.failure(failed.value)[2] == session.RETRY


def test_the_room_below_a_guest_comes_with_the_same_call(live, monkeypatch):  # noqa: F811
    row = facts(live.m)
    row["compute"].update(guest_options={}, uml_identity={"host_key": row["compute"]["ssh"]["host_key"]})
    row["compute"].pop("machine")
    live.m._store(HANDLE, row)
    room = {"host_free_bytes": 30 * GB, "image_bytes": 53 * GB, "image_used_bytes": 20 * GB}
    calls = []

    def execute(env, argv, **options):
        calls.append(argv)
        return {"exit_code": 0, "stdout": f"{json.dumps(room)}\n{argv[6]}\n{json.dumps({**FULL, 'grows': True})}"}

    monkeypatch.setattr(live.m.service, "execute", execute)
    compute_machine.observe(live.m, HANDLE, row)
    assert len(calls) == 1 and "st_blocks" in calls[0][3]
    # 20 GB are written and 30 are free. 2 of them stay free.
    assert lifecycle.projection(live.m.home, HANDLE, row)["machine"]["disk_can_grow_to_bytes"] == 53 * GB
    room["host_free_bytes"] = 60 * GB
    earlier(live.m, 400)
    row = live.m.record(HANDLE)
    compute_machine.observe(live.m, HANDLE, row)
    assert lifecycle.projection(live.m.home, HANDLE, row)["machine"]["disk_can_grow_to_bytes"] == 78 * GB


@pytest.mark.skipif(not hasattr(os, "statvfs"), reason="Needs the blocks of a file, as Linux tells them")
def test_the_program_reads_the_room_before_the_login(tmp_path, monkeypatch, capsys):
    """The real program, up to the start of ssh."""
    root = tmp_path / HANDLE
    (root / "vm").mkdir(parents=True)
    (root / "vm/key").write_text("x")
    (root / "vm/root.ext4").write_bytes(b"\0" * 8192)
    (root / "known_hosts").write_text("[127.0.0.1]:2022 KEY\n", newline="\n")
    started = []
    monkeypatch.setattr(os, "execv", lambda path, argv: started.append(argv))
    monkeypatch.setattr(sys, "argv", ["-c", HANDLE, "KEY", "MARK", "true"])
    program = compute_guest.DIRECT.replace("os.execv(", compute_guest.ROOM + "os.execv(", 1)
    exec(program.replace('"/workspace"', repr(str(tmp_path))), {"__name__": "x"})
    room = compute_guest.room_of(capsys.readouterr().out + "MARK\nother", "MARK")
    assert room["image_bytes"] == 8192 and room["host_free_bytes"] > 0 and started


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
def test_the_look_on_linux_has_every_value():
    import subprocess

    argv = [sys.executable, "-IB", "-c", compute_machine.OBSERVE]
    seen = [json.loads(subprocess.check_output(argv, text=True)) for _ in range(2)]
    for name in (*compute_machine.NUMBERS, *compute_machine.COUNTS):
        assert isinstance(seen[0][name], int) and seen[0][name] >= 0, name
    assert 0 < seen[0]["memory_used_bytes"] <= seen[0]["memory_bytes"] and len(seen[0]["load"]) == 2
    # The suite also runs in guests whose disk can grow.
    guest = os.access("/usr/lib/podos/vm-seed", os.X_OK) and any(Path("/sys/class/block").glob("ubd*/rescan"))
    assert seen[1]["busy_us"] >= seen[0]["busy_us"] and seen[0]["boot"] == seen[1]["boot"] and seen[0]["grows"] is guest


@pytest.mark.parametrize(
    "lie",
    [
        {"cpus": 0},
        {"cpus": -1},
        {"memory_bytes": 10**400},
        {"disk_used_bytes": 10**400},
        {"disk_free_bytes": -5},
        {"load": [float("nan"), 1.0]},
        {"load": [float("inf"), 1.0]},
        {"load": [1.0]},
        {"memory_largest": ["x", 10**400]},
    ],
)
def test_senseless_values_of_a_machine_are_no_values(machine, monkeypatch, lie):  # noqa: F811
    """A machine can be in other hands. What it says must not break the reports of its owner, nor its end."""
    watched(machine.m, monkeypatch, **FULL)
    machine.visit()
    earlier(machine.m, 300)
    watched(machine.m, monkeypatch, **{**FULL, **lie})
    machine.visit()
    machine.m.record(HANDLE)
    lifecycle.projection(machine.m.home, HANDLE, machine.m.record(HANDLE))
    answer = compute_top.look(machine.m.home)
    (row,) = answer["machines"]
    assert not answer["errors"] and row["cpus"] == FULL["cpus"] and row["memory_bytes"] == FULL["memory_bytes"]
    assert machine.m.record(HANDLE)["compute"]["machine"]["missed"]["count"] == 1


@pytest.mark.parametrize("damage", [{"admission": None}, {"alias": 7}, {"shares": {"bob": 7}}, {"machine": {"at": 1}}])
def test_one_damaged_lease_costs_no_other(live, damage):  # noqa: F811
    row = facts(live.m)
    path = live.m.home / ".dot_bridge/env/leases.json"
    rows = json.loads(path.read_text())
    other = HANDLE[:-1] + "b"
    rows[other] = json.loads(json.dumps(row))
    rows[other]["compute"].update(damage)
    path.write_text(json.dumps(rows))
    answer = compute_top.look(live.m.home)
    assert [one["handle"] for one in answer["machines"]] == [HANDLE] and other in "".join(answer["errors"])


@pytest.mark.parametrize("gone", ["expired", "replaced", "ending"])
def test_a_lease_that_ended_gives_no_advice_about_its_disk(live, gone):  # noqa: F811
    row = facts(live.m, disk_used_bytes=90 * GB, disk_free_bytes=10 * GB)
    assert "disk_high" in reasons(live.m)
    if gone == "expired":
        row["compute"]["grant"] = time.time() - 3600
    elif gone == "replaced":
        row["compute"]["replaced"] = {"at": time.time()}
    else:
        row["state"] = "cleanup_pending"
    live.m._store(HANDLE, row)
    assert "disk_high" not in reasons(live.m)


def test_the_growth_of_the_disk_is_never_that_of_a_moment():
    """Something else keeps the look at every minute. Files that come and go within a minute are no reason to act."""
    last, told, windows = {}, 0, []
    for minute in range(360):
        used = (60 + 3 * (minute % 7 == 0)) * GB
        seen = dict(FULL, disk_used_bytes=used, disk_free_bytes=100 * GB - used, at=10**9 + 60 * minute, answer_s=1)
        compute_machine.compare(seen, last)
        report = compute_machine.report({"machine": seen}, seen["at"])
        told += "disk_filling" in [found["reason"] for found in compute_machine.findings(report)]
        windows.append(seen["at"] - seen["earlier"]["at"] if "earlier" in seen else 0)
        last = seen
    assert not told and min(windows[4:]) >= 240 and max(windows) <= compute_machine.TREND_S


def test_no_word_of_a_machine_reaches_the_terminal_as_a_command(machine, monkeypatch, capsys):  # noqa: F811
    """A terminal takes some bytes for orders, for example to fill the clipboard, and a new line makes a false row."""
    wild = "7.4\x1b]52;c;ZXZpbA==\x07\x1b[2J\nfake  running\u202e"
    watched(machine.m, monkeypatch, **{**FULL, "kernel": wild, "memory_largest": [wild, 5]})
    machine.visit()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    for argv in (["list", "--offline"], ["top"]):
        cli.main(["--codex-home", str(machine.m.home), "compute", *argv])
        said = capsys.readouterr().out
        assert not set("\x1b\x07\u202e") & set(said) and "\nfake" not in said, argv
    assert compute_errors.stderr_detail(b"bad \x1b[2J\x07 thing \xc3\xa9") == "bad ?[2J? thing \u00e9"


@pytest.mark.parametrize("lie", [{"boot": "\ud800"}, {"kernel": "\ud800"}, {"memory_largest": ["\ud800", 5]}])
def test_half_a_letter_does_not_end_the_visits_of_the_timer(machine, monkeypatch, lie):  # noqa: F811
    """No file can hold it, so the record could not be stored, and no visit came as far as the copy of the outputs."""
    watched(machine.m, monkeypatch, **{**FULL, **lie})
    machine.visit()
    assert machine.m.record(HANDLE)["compute"]["machine"]["cpus"] == FULL["cpus"]


def test_each_runs_once_per_profile_even_when_aliases_match(live, tmp_path, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import compute_calls
    from threading import Barrier

    facts(live.m)
    second = tmp_path / "second"
    registry = second / ".dot_bridge/env/leases.json"
    registry.parent.mkdir(parents=True)
    registry.write_bytes(live.m.path.read_bytes())
    config = tmp_path / "fleet config.json"
    config.write_text(
        json.dumps(
            {
                "profiles": {
                    "first": {"codexHomeDir": str(live.m.home)},
                    "second": {"codexHomeDir": str(second)},
                    "duplicate": {"codexHomeDir": str(second)},
                }
            }
        )
    )
    together = Barrier(2)
    seen = []

    def run(manager, handle, argv, **options):
        seen.append((manager.home, handle, argv))
        together.wait(timeout=5)
        return {"exit_code": int(manager.home == second), "stdout": "answer", "stderr": ""}, 0

    monkeypatch.setattr(compute_calls, "run", run)
    assert (
        cli.main(["--config", str(config), "--profile", "first", "compute", "each", "--", "printf", "%s", "a b"]) == 1
    )
    results = json.loads(capsys.readouterr().out)["machines"]
    assert [(r["profile"], r["exit_code"]) for r in results] == [("first", 0), ("second", 1)]
    assert sorted(seen) == sorted((p, HANDLE, ["printf", "%s", "a b"]) for p in (live.m.home, second))


def test_local_assignment_is_visible_without_granting_access(live, capsys):  # noqa: F811
    facts(live.m)
    args = ["--codex-home", str(live.m.home), "compute", "assign", "dev"]
    assert cli.main([*args, "build team"]) == 0
    capsys.readouterr()
    assert top(live.m) == 0
    assert "Assigned to build team" in capsys.readouterr().out
    row = compute_top.look(live.m.home)["machines"][0]
    assert row["assigned_to"] == "build team" and row["shares"] == []
    assert cli.main([*args, "--clear"]) == 0
    assert compute_top.look(live.m.home)["machines"][0]["assigned_to"] is None


HELPER = "import time; time.sleep(90)"
STARTS_HELPER = "import subprocess,sys; child=subprocess.Popen([sys.executable, '-c', sys.argv[1]])"


def test_fleet_capture_deadline_includes_ssh_helpers():
    import subprocess
    from dot_bridge.compute_calls import Capture

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        Capture(0.6)([sys.executable, "-c", STARTS_HELPER + "; child.wait()", HELPER], None)
    # Measured on a machine with twelve busy programs for each core: two Pythons, one after the other, started in 5.6 s.
    # A capture that ignores its deadline ends with the helper, after 90 s.
    assert time.monotonic() - started < 30


def test_a_helper_that_stays_does_not_hold_up_a_command_that_succeeded():
    import contextlib
    import psutil
    from dot_bridge.compute_calls import Capture

    # It must neither keep the pipes open until the deadline nor turn success into a timeout. The helper lives longer.
    result = Capture(60)([sys.executable, "-c", STARTS_HELPER + "; print(child.pid)", HELPER], None)
    assert result.returncode == 0
    # Keep the capture deadline separate from the OS reaping its helper.
    with contextlib.suppress(psutil.NoSuchProcess):
        psutil.Process(int(result.stdout)).wait(timeout=30)


def test_each_keeps_bytes_and_exit_codes_across_a_partial_fleet(live, monkeypatch, capsys):  # noqa: F811
    import base64
    from dot_bridge import compute_calls

    handles = [f"env-{i:032x}" for i in range(30)]
    rows = [
        dict(name=str(i), handle=h, state="replaced" if i >= 27 else "running", warnings=[])
        for i, h in enumerate(handles)
    ]
    monkeypatch.setattr(compute_top, "profile_machines", lambda *args: (rows, {}))
    calls = []

    def connect(manager, handle, argv, route, capture):
        calls.append(handle)
        code = handles.index(handle)
        proc = capture([*argv, str(code)], None)
        return None, proc.returncode, proc, handle

    monkeypatch.setattr(compute_calls, "_connect", connect)
    program = (
        "import sys; assert not sys.stdin.buffer.read(1); "
        "assert sys.argv[1:3] == ['a b\\nc', '-n']; "
        "sys.stdout.buffer.write(bytes(range(256))); sys.stderr.write('text'); sys.exit(int(sys.argv[3]))"
    )
    args = [
        "--codex-home",
        str(live.m.home),
        "compute",
        "each",
        "--this-profile",
        "--",
        sys.executable,
        "-c",
        program,
        "a b\nc",
        "-n",
    ]
    assert cli.main(args) == 1
    machines = json.loads(capsys.readouterr().out)["machines"]
    assert sorted(calls) == handles[:27]
    assert [r.get("exit_code") for r in machines] == [*range(27), None, None, None]
    for row in machines[:27]:
        assert row["stderr"] == "text"
        assert row.get("stdout_encoding") == "base64"
        assert base64.b64decode(row["stdout"], validate=True) == bytes(range(256))


def test_fleet_refusal_keeps_the_enumerated_profile_and_name(live, monkeypatch, capsys):  # noqa: F811
    facts(live.m)
    read = compute_top.profile_machines

    def retire_after_inventory(*args):
        answer = read(*args)
        live.m._store(HANDLE, None)
        return answer

    monkeypatch.setattr(compute_top, "profile_machines", retire_after_inventory)
    assert cli.main(["--codex-home", str(live.m.home), "compute", "each", "--this-profile", "--", "true"]) == 1
    (row,) = json.loads(capsys.readouterr().out)["machines"]
    assert row["name"] == "dev" and row["handle"] == HANDLE
    assert row["profile"] != str(live.m.home) and row["reason"] == "no_active_record"


def test_each_reports_an_ambiguous_ssh_exit_without_suggesting_replay(live, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import compute_calls

    facts(live.m)

    def connect(manager, handle, argv, route, capture):
        proc = capture(argv, None)
        return None, proc.returncode, proc, handle

    monkeypatch.setattr(compute_calls, "_connect", connect)
    assert (
        cli.main(
            [
                "--codex-home",
                str(live.m.home),
                "compute",
                "each",
                "--this-profile",
                "--",
                sys.executable,
                "-c",
                "import sys; print('done'); sys.exit(255)",
            ]
        )
        == 1
    )
    (row,) = json.loads(capsys.readouterr().out)["machines"]
    assert row["exit_code"] == 255 and row["stdout"].strip() == "done"
    assert not row.get("transport_failure") and "remote command" in row["note"]


def test_operator_guide_shows_fleet_commands_and_copy_recovery():
    from pathlib import Path

    guide = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    for command in (
        "compute each --this-profile -- uptime",
        "compute assign LEASE --clear",
        "compute down LEASE --skip-copy",
    ):
        assert command in guide


def test_each_fails_when_the_registry_is_not_a_file(tmp_path, capsys):
    (tmp_path / ".dot_bridge/env/leases.json").mkdir(parents=True)
    code = cli.main(["--codex-home", str(tmp_path), "compute", "each", "--this-profile", "--", "true"])
    answer = json.loads(capsys.readouterr().out)
    assert code == 1 and answer["errors"] and not answer["machines"]


@pytest.mark.parametrize("reason", ["relay_down", "no_answer", "processes_high"])
def test_machine_warning_command_selects_the_affected_lease(reason):
    seen = dict(
        observed_seconds_ago=0,
        relay_failed="stopped",
        missed_looks=compute_machine.MISSED_LOOKS,
        disk_used_percent=0,
        process_percent=100,
        processes=100,
        process_limit=100,
        cpus=1,
    )
    warning = next(item["text"] for item in compute_machine.findings(seen, "dev") if item["reason"] == reason)
    assert "dot_bridge compute " in warning
    command = warning.split("dot_bridge ", 1)[1].split(" checks ")[0].split(" and replace")[0].rstrip(".")
    args = cli._build_parser().parse_args(command.split())
    if reason == "relay_down":
        assert args.compute_action == "up" and args.resume == "dev"
    else:
        assert args.compute_action == "checkpoint" and args.handle == "dev"


def test_assignment_keeps_a_foreign_fleet_member(lease):  # noqa: F811
    from dot_bridge import compute_top
    from dot_bridge.errors import ValidationError

    row = lease.m.record(HANDLE)
    row["compute"]["context"]["profile"] = str(lease.m.home / "other")
    row["compute"]["fleet"] = "standby"
    lease.m._store(HANDLE, row)
    before = lease.m.path.read_bytes()
    with pytest.raises(ValidationError):
        compute_top.assign(lease.m.home, HANDLE, "batch")
    assert lease.m.path.read_bytes() == before


def test_tls_fallback_visible_in_status_top_and_check(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_fleet_look as fleet, compute_lifecycle, compute_tls
    from types import SimpleNamespace

    facts(live.m)
    row = live.m.record(HANDLE)
    member = row["compute"]
    member["guest_options"] = {"via": "warp"}
    compute_tls.record(member, "out", [{"route": "warp", "detail": "egress failed"}])
    member["tls"] = {"state": "readable", "at": time.time(), "issuer": "test"}
    live.m._store(HANDLE, row)
    status = compute_lifecycle.projection(live.m.home, HANDLE, row)
    top = compute_top.look(live.m.home)
    entry = top["machines"][0]
    assert "READABLE" in compute_top.table(top)
    assert "egress failed" in reasons(live.m)["guest_route"]
    monkeypatch.setattr(fleet, "check_many", lambda *args: [dict(name="dev", handle=HANDLE, ok=True, faults=[])])
    report, code = fleet.check_command(live.m, SimpleNamespace(leases=["dev"], tools=None, as_json=True))
    check = report["machines"][0]
    assert code and "egress failed" in check["faults"][0]
    assert status["tls"] == entry["tls"] == check["tls"]
    assert status["tls"]["fallback"] and status["tls"]["way"] == "out"


def test_service_contract_visible_to_lease_owner(live, tmp_path, monkeypatch):  # noqa: F811
    from dot_bridge import compute_autostart, mcp_compute
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    account = live.m.record(HANDLE)["account"]
    root = tmp_path / ".dot_bridge/compute" / account
    root.mkdir(parents=True, exist_ok=True)
    finding = dict(kind="endpoint", old="https://service.invalid/grpc", seen="HTTP 404")
    (root / "service-contract.json").write_text(json.dumps({"active": finding}))
    report, _ = listing(live.m)
    top_report = compute_top.look(live.m.home, only=True)
    health = compute_autostart.timer_health(live.m.home)
    for output in (report, top_report, health):
        assert output["service_drift"][0]["seen"] == "HTTP 404"
    for table in (compute_top.table(top_report), compute_machine.table(report)):
        assert table.count("HTTP 404") == 1
    for http in (True, False):
        for owned in ([HANDLE], []):
            out = mcp_compute._listing(report, 0, verbose=False, http=http, owned=owned, scope_stdio=True)
            assert ("service_drift" in out) == bool(owned)
