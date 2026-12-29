"""`compute list` and status tell the size, disk, processes, kernel and restarts of a machine without a login."""

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_lease_repair import machine  # noqa: F401

from dot_bridge import cli, compute_checkpoint, compute_guest, compute_machine, mcp_compute, owned_compute
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

GIB, GB = 2**30, 10**9
SEEN = dict(
    cpus=8,
    memory_bytes=32 * GIB,
    disk_bytes=100 * GB,
    disk_used_bytes=50 * GB,
    disk_free_bytes=50 * GB,
    processes=120,
    process_limit=4_194_304,
    kernel="6.12.8",
    portal=True,
)


def watched(m, monkeypatch, **change):
    """The machine answers the one command of the timer's observation."""
    calls = []

    def execute(env, argv, **options):
        calls.append(argv)
        return {"exit_code": 0, "stdout": json.dumps({**SEEN, **change})}

    monkeypatch.setattr(m.service, "execute", Mock(side_effect=execute))
    return calls


def listing(m, backend=None):
    report = owned_compute.inventory(m.home, backend, m.asb, offline=True)
    return report, next(r for r in report["resources"] if r["kind"] == "lease")


def test_the_visit_of_the_timer_observes_the_machine_and_ls_asks_nobody(machine, monkeypatch):  # noqa: F811
    calls = watched(machine.m, monkeypatch)
    assert not machine.visit() and len(calls) == 1
    for name in ("execute", "status"):
        monkeypatch.setattr(machine.m.service, name, Mock(side_effect=AssertionError("ls asked the machine")))
    _, row = listing(machine.m)
    seen = row["compute"]["machine"]
    assert (seen["size"], seen["disk_used_percent"], seen["kernel"]) == ("8v32g100d", 50, "6.12.8")
    assert (seen["process_limit"], seen["process_percent"]) == (32_000, 0) and seen["observed_seconds_ago"] < 60
    assert row["compute"]["age_seconds"] < 60 and row["compute"]["expires_at"] and row["compute"]["lifetime"]
    assert row["compute"]["condition"] == "running" and row["profile"] == "current"
    assert "warning" not in row["compute"]


def test_the_observation_has_its_own_pace_and_never_fails_a_visit(machine, monkeypatch):  # noqa: F811
    calls = watched(machine.m, monkeypatch)
    for _ in range(3):
        machine.visit()
    assert len(calls) == 1
    before = machine.compute()["machine"]
    row = machine.m.record(HANDLE)
    row["compute"]["machine"]["at"] -= 1000
    machine.m._store(HANDLE, row)
    for broken in (Mock(side_effect=BridgeError("offline", code="cloud_env_offline")), Mock(return_value={})):
        monkeypatch.setattr(machine.m.service, "execute", broken)
        assert not machine.visit() and broken.called
    assert machine.compute()["machine"]["kernel"] == before["kernel"]
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 0 and out["machine"]["observed_seconds_ago"] >= 1000


def test_the_gateways_short_check_does_not_observe(machine, monkeypatch):  # noqa: F811
    from dot_bridge.upstream import request_deadline

    calls = watched(machine.m, monkeypatch)
    with request_deadline(time.monotonic() + 10):
        machine.visit()
    assert not calls


@pytest.mark.parametrize(
    "change,words",
    [
        (dict(disk_used_bytes=85 * GB, disk_free_bytes=15 * GB), "The disk is 85 percent full"),
        (dict(processes=19_200), "19200 of about 32000 processes exist"),
        (dict(disk_used_bytes=84 * GB, disk_free_bytes=16 * GB, processes=19_100), None),
    ],
)
def test_warnings_start_at_85_percent_disk_and_at_60_percent_processes(machine, monkeypatch, change, words):  # noqa: F811
    watched(machine.m, monkeypatch, **change)
    machine.visit()
    warning = listing(machine.m)[1]["compute"].get("warning")
    assert (words in warning) if words else warning is None


def test_status_of_a_plain_machine_warns_once_about_processes(machine, monkeypatch):  # noqa: F811
    watched(machine.m, monkeypatch, processes=20_000, disk_used_bytes=95 * GB, disk_free_bytes=5 * GB)
    machine.visit()
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps({"count": 21_000, "zombies": 0, "reaped": True}))
    out, _ = lifecycle.command(machine.m, "status", HANDLE)
    assert "21000 of about 32000" in out["warning"] and "20000 of" not in out["warning"]
    assert "disk is 95 percent full" in out["warning"]


def test_a_guest_is_observed_inside_with_the_limit_of_its_kernel(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_machine

    row = live.m.record(HANDLE)
    row["compute"]["guest_options"] = {}
    live.m._store(HANDLE, row)
    reply = {"exit_code": 0, "stdout": json.dumps({**SEEN, "process_limit": 32_768, "processes": 20_000})}
    direct = Mock(return_value=reply)
    monkeypatch.setattr(compute_guest, "direct", direct)
    compute_machine.observe(live.m, HANDLE, row)
    assert direct.call_args.args[2][4:] == ["/usr/bin/python3", "-IB", "-c", compute_machine.OBSERVE]
    assert not live.m.service.execute.called
    out = listing(live.m)[1]["compute"]
    assert out["machine"]["process_limit"] == 32_768 and "20000 of about 32768" in out["warning"]


FOLDERS = {
    "as delivered": ("0:755", True),
    "not there": ("", True),
    "of the user": ("1000:755", False),
    "closed by somebody": ("0:700", False),
    "open for all": ("0:1777", False),
    "of another user": ("1001:755", False),
}


@pytest.mark.skipif(os.name == "nt", reason="the line runs in a guest")
@pytest.mark.parametrize("kind", FOLDERS)
@pytest.mark.parametrize("when", ["admission", "visit"])
def test_the_folder_that_every_text_names_belongs_to_the_user_of_a_guest(live, monkeypatch, tmp_path, kind, when):  # noqa: F811
    """The real line with stand-ins for stat and sudo. Only the folder changes hands, never what is in it."""
    from dot_bridge import compute_machine

    rights, taken = FOLDERS[kind]
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, body in {
        "stat": f'[ -n "{rights}" ] || exit 1; echo {rights}',
        "sudo": f'printf "%s\\n" "$*" >> {tmp_path}/asked; exit 1',
    }.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    ran = []

    def direct(manager, row, argv, **options):
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(tmp_path)}
        ran.append(subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30))
        return {"exit_code": ran[-1].returncode, "stdout": ran[-1].stdout}

    row = live.m.record(HANDLE)
    row["compute"]["guest_options"] = {}
    live.m._store(HANDLE, row)
    monkeypatch.setattr(compute_guest, "direct", direct)
    if when == "visit":
        assert compute_machine.look(live.m, row)["cpus"] >= 1 and ran[0].stderr == ""
    else:
        monkeypatch.setattr(admission.compute_session, "setup", lambda *a: None)
        monkeypatch.setattr(admission, "certification", lambda *a: True)
        with contextlib.suppress(BridgeError):  # /workspace/outputs cannot be made here.
            admission.admit(live.m, HANDLE, row)
    asked = (tmp_path / "asked").read_text().splitlines() if (tmp_path / "asked").exists() else []
    line = "-n install -d -o agent -g agent /workspace"
    assert (line in asked) == taken and not any("chown" in one or "-R" in one for one in asked), asked


def test_every_folder_that_the_texts_name_for_a_copy_is_the_one_of_the_user():
    """The place that is writable is /workspace. A text that names another one would fail for its reader."""
    from dot_bridge import compute_group, compute_machine, compute_share, reference, share_folder

    copies = re.compile(r"(?:scp|rsync)\b[^\n`]*?[\w}]:(/[^\s`'\"]*)")
    for module in (reference, share_folder, compute_share, compute_group):
        found = copies.findall(Path(module.__file__).read_text(encoding="utf8"))
        assert all(place.startswith("/workspace/") for place in found), (module.__name__, found)
        assert found or module in (compute_share, compute_group)
    assert compute_machine.OWN_WORKSPACE.count("/workspace") == 2


def test_a_dead_relay_of_a_plain_machine_starts_again_without_a_command(machine, monkeypatch):  # noqa: F811
    started = Mock()
    monkeypatch.setattr(session, "start_portal", started)
    watched(machine.m, monkeypatch, portal=False)
    machine.visit()
    assert started.call_count == 1 and machine.compute()["machine"]["cpus"] == 8


def test_a_relay_that_does_not_start_costs_neither_copies_nor_the_timer(machine, monkeypatch):  # noqa: F811
    broken = Mock(side_effect=BridgeError("The relay did not start.", code="compute_portal_unavailable"))
    monkeypatch.setattr(session, "start_portal", broken)
    copied = Mock(side_effect=lambda *a, **k: {"verified_at": time.time(), "files": 1})
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copied)
    watched(machine.m, monkeypatch, portal=False)
    row = machine.m.record(HANDLE)
    row["compute"]["checkpoint"] = {"verified_at": time.time() - 600, "files": 1}  # the next copy is due
    machine.m._store(HANDLE, row)
    assert not machine.visit() and copied.called
    assert broken.call_count == 1 and machine.compute()["machine"]["cpus"] == 8
    out = listing(machine.m)[1]["compute"]
    assert "The relay did not start" in out["machine"]["relay_failed"] and "logins fail" in out["warning"]
    row = machine.m.record(HANDLE)
    row["compute"]["machine"]["at"] -= 70  # tried again after a minute, not at every visit
    machine.m._store(HANDLE, row)
    broken.side_effect = None
    machine.visit()
    assert broken.call_count == 2 and "relay_failed" not in machine.compute()["machine"]


def test_ls_tells_an_ended_grant_and_the_age_of_the_look(machine, monkeypatch, capsys):  # noqa: F811
    watched(machine.m, monkeypatch, disk_used_bytes=95 * GB, disk_free_bytes=5 * GB)
    machine.visit()
    row = machine.m.record(HANDLE)
    row["compute"].update(alias="dev", grant=time.time() - 7200)
    row["compute"]["machine"]["at"] -= 7200
    row["compute"]["timer"] = {**(row["compute"].get("timer") or {}), "last_tick": time.time() - 7200}
    machine.m._store(HANDLE, row)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    cli.main(["--codex-home", str(machine.m.home), "compute", "list", "--offline"])
    out = capsys.readouterr().out
    line = out.splitlines()[1]
    assert line.split()[:2] == ["dev", "expired"] and "2h00m ago" in line and "ended 20" in line, out
    assert "in 0m" not in line and "was 95 percent full 2h00m ago" in out and "has not looked at it for 2h" in out, out


def test_a_restart_is_told_in_one_sentence_with_its_time(machine, monkeypatch):  # noqa: F811
    watched(machine.m, monkeypatch)
    machine.restart("boot-2")
    lifecycle.command(machine.m, "status", HANDLE)
    pending = listing(machine.m)[1]["compute"]
    assert pending["condition"] == "repairing" and pending["restarted"]["count"] == 1
    machine.visit()
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    text = out["restarted"]["detail"]
    assert code == 0 and out["restarted"]["at"] in text and text.count(".") <= 4, text
    assert "last minute" in text and "lost or empty" in text and "fsync" in text
    assert listing(machine.m)[1]["compute"]["restarted"]["detail"] == text
    row = machine.m.record(HANDLE)
    row["compute"]["guest_options"] = {}
    assert (
        "all its sessions and programs ended"
        in lifecycle.projection(machine.m.home, HANDLE, row)["restarted"]["detail"]
    )


def test_the_platform_time_starts_again_with_the_container_and_not_with_the_guest():
    from dot_bridge.compute_session import LISTENER_ENDED, count_restart

    plain = {"create_at": 100.0, "compute": {}}
    guest = {"create_at": 100.0, "compute": {"guest_options": {}}}
    assert compute_machine.platform_start(plain) == compute_machine.platform_start(guest) == 100.0
    count_restart(plain["compute"], 200.0, LISTENER_ENDED)  # Only the SSH server of the bridge.
    count_restart(guest["compute"], 200.0)  # Only the guest.
    assert compute_machine.platform_start(plain) == compute_machine.platform_start(guest) == 100.0
    count_restart(plain["compute"], 300.0)
    count_restart(guest["compute"], 300.0, container=True)
    assert compute_machine.platform_start(plain) == compute_machine.platform_start(guest) == 300.0
    for at in (400.0, 500.0):
        count_restart(guest["compute"], at)
        assert compute_machine.platform_start(guest) == 300.0 and guest["compute"]["restarted"]["at"] == at
    guest["compute"]["restart"] = {"at": 600.0, "reason": "restarted", "container": True}  # It is not back yet.
    assert compute_machine.platform_start(guest) == 600.0
    # 0.2.0 stored no time of the container under a later restart of the guest.
    old = {"create_at": 100.0, "compute": {"guest_options": {}, "restarted": {"at": 300.0, "count": 2}}}
    assert compute_machine.platform_start(old) is None


def test_the_table_names_the_platform_time_only_after_a_restart():
    text = compute_machine.age_text
    assert text({"age_seconds": 180000, "platform_up_seconds": 180000}) == "2d2h"
    assert text({"age_seconds": 180000, "platform_up_seconds": 14100}) == "2d2h, up 3h55m"
    assert text({"age_seconds": 60, "platform_up_seconds": None}) == "1m" and text({}) is None


def test_ls_is_a_table_for_a_person_and_json_for_a_program(machine, monkeypatch, capsys):  # noqa: F811
    watched(machine.m, monkeypatch, disk_used_bytes=95 * GB, disk_free_bytes=5 * GB)
    row = machine.m.record(HANDLE)
    row["compute"].update(alias="dev", keep={"until": None, "set_at": time.time()})
    machine.m._store(HANDLE, row)
    machine.visit()
    argv = ["--codex-home", str(machine.m.home), "compute", "list", "--offline"]
    cli.main(argv)
    assert json.loads(capsys.readouterr().out)["resources"]
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    cli.main(argv)
    lines = capsys.readouterr().out.splitlines()
    columns = ["NAME", "STATE", "SIZE", "PROCESSOR", "SPEED", "DISK", "PROCS", "SEEN", "AGE", "ENDS", "KERNEL"]
    assert lines[0].split() == [*columns, "PROFILE", "UNFIT", "DOWNLOAD"]
    assert (
        lines[1].split()[:7] == ["dev", "running", "8v32g100d", "-", "-", "95%", "0%"]
        and "kept until turned off" in lines[1]
    )
    assert "6.12.8" in lines[1] and any(line.startswith("dev: The disk is 95 percent full") for line in lines)
    cli.main([*argv, "--json"])
    assert json.loads(capsys.readouterr().out)["resources"]


def test_http_clients_see_the_machine_of_their_lease(machine, monkeypatch):  # noqa: F811
    watched(machine.m, monkeypatch)
    machine.visit()
    out = mcp_compute.compact(listing(machine.m)[1]["compute"], 0, http=True)
    assert out["machine"]["size"] == "8v32g100d" and out["age_seconds"] >= 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
def test_the_program_runs_on_linux():
    from dot_bridge.compute_machine import NUMBERS, OBSERVE

    seen = json.loads(subprocess.check_output([sys.executable, "-IB", "-c", OBSERVE], text=True))
    assert all(isinstance(seen[name], int) and seen[name] > 0 for name in NUMBERS) and seen["kernel"]
    assert isinstance(seen["portal"], bool)


def test_timer_reports_three_completed_runs_during_save(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_draft, compute_maintenance, events

    manager = live.m
    row = manager.record(HANDLE)
    row["compute"]["guest_options"] = {}
    manager._store(HANDLE, row)
    jobs = {"00000001": ["setup.1", 3], "00000002": ["setup", 0], "00000003": ["build", 0]}
    clock = Mock(return_value=time.time())
    monkeypatch.setattr(compute_machine, "time", Mock(time=clock, monotonic=time.monotonic))

    def read(manager, row, argv, **kw):
        assert argv == ["/usr/bin/python3", "-IB", "-c", compute_machine.OBSERVE]
        return {"exit_code": 0, "stdout": json.dumps(SEEN | {"jobs": jobs, "portal": False})}

    direct = Mock(side_effect=read)
    monkeypatch.setattr(compute_guest, "direct", direct)
    monkeypatch.setattr(compute_draft, "proof", Mock())
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    monkeypatch.setattr(compute_maintenance, "LOCK_WAIT_S", 0)
    visits = compute_maintenance.Visits(lambda: manager)
    with compute_draft.operation(manager, HANDLE, action="saving work"):

        def visit():
            visits.visit(HANDLE, manager.record(HANDLE), None)

        visit()
        assert direct.call_count == 1
        clock.return_value += compute_machine.OBSERVE_S - 1
        visit()
        assert direct.call_count == 1
        clock.return_value += 1
        previous = jobs.pop("00000001")
        visit()
        jobs["00000001"] = previous
        clock.return_value += compute_machine.OBSERVE_S
        visit()
        assert direct.call_count == 3
        news = [r for r in events.read(manager.home, None) if r["kind"] == "job.finished"]
        assert sorted((r["subject"].split("/")[-1], r["value"]) for r in news) == [
            ("build", 0),
            ("setup", 0),
            ("setup.1", 3),
        ]
