# SPDX-License-Identifier: 0BSD
import json
import time
import threading
import pytest

from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_extend import running  # noqa: F401
from test_compute_lifecycle import spec
from test_mcp_compute import server, call
from dot_bridge import cli, compute_lifecycle as life, compute_unsaved, compute_maintenance, mcp_compute
from dot_bridge.errors import AuthError


@pytest.fixture
def fleet(running, monkeypatch):  # noqa: F811
    from dot_bridge import compute_away as away

    m = running.m
    monkeypatch.setattr(away, "profiles", lambda context: {m.home: context.name})
    monkeypatch.setattr(away, "manager_for", lambda stack, home, args: m)
    monkeypatch.setattr(away, "fresh", lambda manager: manager)
    monkeypatch.setattr(mcp_compute, "environments", lambda *a: m)
    monkeypatch.setattr(compute_maintenance, "waiting_launcher", lambda: "Close programs to update.")
    monkeypatch.setattr(
        compute_unsaved,
        "look",
        lambda *a, **kw: dict(complete=True, repositories=[], data=[], unfinished_jobs=["build"]),
    )
    return running


def invoke(m, *args):
    return cli.main(["--codex-home", str(m.home), "compute", *args])


def test_away(fleet, capsys, monkeypatch):
    m, row = fleet.m, fleet.row
    monkeypatch.setattr(life.time, "time", lambda: 50000)
    monkeypatch.setattr(life, "recent_service_time", lambda ttl: 1100)
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    assert invoke(m, "away", "--until", life.utc(9001), "--json") == 1
    report = json.loads(capsys.readouterr().out)
    (entry,) = report["machines"]
    assert entry["service_expires_at"] == life.utc(9000)
    assert entry["unsaved"]["unfinished_jobs"] == ["build"]
    assert report["pending_update"] and "dev ends before." in report["summary"]
    assert "checkpoint" in entry["next_step"]
    assert m.record(HANDLE)["state"] == "running"
    m.asb.unary.side_effect = [spec(row, 9000), {}, spec(row, 9200)]
    assert invoke(m, "away", "--until", life.utc(9200)) == 0
    assert "Earliest verified grant" in capsys.readouterr().out.splitlines()[-1]


def test_refused(fleet, capsys):
    m, row = fleet.m, fleet.row
    m.asb.unary.side_effect = [spec(row, 1600), AuthError("Denied.")]
    assert invoke(m, "away", "--until", life.utc(2000), "--json") == 1
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["exit_code"] and entry["next_step"]
    assert m.record(HANDLE)["state"] == "running"


def test_twenty(tmp_path, monkeypatch, capsys):
    path = tmp_path / ".dot_bridge/env/leases.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                f"env-{i:032x}": dict(
                    state="running", mode="draft", compute={"schema": 2, "class": "dot_draft", "alias": f"dev{i}"}
                )
                for i in range(20)
            }
        )
    )
    active = peak = 0
    lock = threading.Lock()

    def extend(*args):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
        time.sleep(0.05)
        with lock:
            active -= 1
        return dict(service_expires_at=life.utc(time.time() + 3600)), 0

    monkeypatch.setattr(life, "compute_extend", extend)
    monkeypatch.setattr(compute_unsaved, "look", lambda *a, **kw: dict(complete=True, repositories=[], data=[]))
    start = time.monotonic()
    assert cli.main(["--codex-home", str(tmp_path), "compute", "away", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["machines"]) == 20
    assert 1 < peak < 20 and time.monotonic() - start < 5


def test_mcp_away(fleet):
    m, row = fleet.m, fleet.row
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    d = server(m.home)
    mcp_compute._owners(d, m.home)[HANDLE] = d._stdio_owner
    try:
        hidden, _ = call(d, "compute_away", http=True, scope=json.dumps(["client", "other"]))
        assert hidden["machines"] == []
        out, failed = call(d, "compute_away", until=life.utc(9000))
        assert not failed and out["machines"][0]["service_expires_at"] == life.utc(9000)
    finally:
        d.close()


def mark(m, at=1050):
    path = m.path.parent / "last-look.json"
    path.write_text(json.dumps(dict(at=at, local=at, machines={HANDLE: dict(name="dev", grant=1600)})))
    return path


def test_back(fleet, monkeypatch, capsys):
    m, row = fleet.m, fleet.row
    path = mark(m)
    row["compute"]["restarted"] = {"at": 1080, "count": 1}
    m._store(HANDLE, row)
    before = m.path.read_bytes(), path.read_bytes()
    m.asb.unary.return_value = spec(row, 9000)
    from dot_bridge import compute_guest

    reply = dict(exit_code=0, stdout=json.dumps(dict(jobs=[["old", 1000, 0], ["build", 1080, 7]], misses=[])))
    monkeypatch.setattr(compute_guest, "direct", lambda *a, **kw: reply)
    assert invoke(m, "back", "--json") == 0
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["state"] == "live" and entry["renewed_elsewhere"] and entry["restarted"]
    assert entry["jobs"] == [dict(name="build", ended_at=life.utc(1080), exit_code=7)]
    assert invoke(m, "back") == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) <= 10 and "build" in " ".join(lines)
    assert before == (m.path.read_bytes(), path.read_bytes())
    assert all(c.args[0].endswith("ReadEnvironmentSpec") for c in m.asb.unary.call_args_list)


def test_ended_in_gap(fleet, capsys):
    m = fleet.m
    mark(m)
    m.service.status.return_value = {"phase": "deleted"}
    m.service.status.service_offset = lambda: 700
    before = m.path.read_bytes()
    assert invoke(m, "back", "--json") == 0
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["state"] == "lost" and entry["last_grant"] == life.utc(1600)
    assert before == m.path.read_bytes() and not m.service.execute.called


def test_back_released(fleet, capsys):
    m = fleet.m
    mark(m)
    m._store(HANDLE, None)
    directory = m.path.parent / "released"
    directory.mkdir(exist_ok=True)
    (directory / HANDLE).write_text(json.dumps(dict(released_at=1080)))
    assert invoke(m, "back", "--json") == 0
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["state"] == "lost" and entry["released_at"] == life.utc(1080)


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="Linux lease program")
def test_read_receipts(tmp_path, monkeypatch):
    from dot_bridge.compute_back import RECEIPTS

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    folder = tmp_path / ".local/state/dot-bridge/jobs/build"
    folder.mkdir(parents=True)
    (folder / "job.json").write_text("{}")
    (folder / "end.json").write_text(json.dumps(dict(ended=1080, exit_code=7)))
    found = []
    exec(RECEIPTS, {"print": found.append})
    assert json.loads(found[0])["jobs"] == [["build", 1080, 7]]
    assert len(list(folder.parent.iterdir())) == 1


def test_mcp_back(fleet):
    m = fleet.m
    mark(m)
    m.service.status.return_value = {"phase": "starting"}
    m.asb.unary.return_value = spec(fleet.row, 1600)
    d = server(m.home)
    mcp_compute._owners(d, m.home)[HANDLE] = d._stdio_owner
    try:
        out, failed = call(d, "compute_back")
        assert not failed and out["machines"][0]["state"] == "starting"
    finally:
        d.close()


def test_last_timer_look_survives_resume(fleet, monkeypatch, capsys):
    m = fleet.m
    visits = compute_maintenance.Visits(lambda: m)
    visits.next_comparison = float("inf")
    visits.due[HANDLE] = 1200
    monkeypatch.setattr(visits, "begin_renewals", lambda *a: None)
    monkeypatch.setattr(visits, "look_at_ended", lambda *a: False)
    visits.look()
    path = m.path.parent / "last-look.json"
    assert json.loads(path.read_text())["local"] == 1100
    monkeypatch.setattr(life.time, "time", lambda: 4000)
    visits.due[HANDLE] = 4100
    visits.look()
    visits.look()
    assert json.loads(path.read_text())["local"] == 4000
    m.service.status.return_value = {"phase": "deleted"}
    assert invoke(m, "back", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert list(out["since"].values()) == [life.utc(1100)]
    assert out["machines"][0]["state"] == "lost"


def test_simulated_gap(fleet, monkeypatch, capsys):
    from dot_bridge import compute_away

    m = fleet.m
    waited = []

    def sleep(seconds):
        waited.append(seconds)
        assert compute_maintenance.paused(m.home, HANDLE)
        visits = compute_maintenance.Visits(lambda: m)
        visits.home = m.home
        monkeypatch.setattr(visits, "renewal_wanted", lambda *args: True)
        monkeypatch.setattr(visits, "renew", lambda *args: pytest.fail("timer renewed"))
        visits.begin_renewals({HANDLE: fleet.row}, 1100)
        with pytest.raises(life.RenewalPrecondition, match="away"):
            life.ask_to_renew(m, fleet.row, 1600)
        assert not m.asb.unary.called
        monkeypatch.setattr(life.time, "time", lambda: 1701)
        # A killed client would leave this file. Its time alone must release the timer.
        assert not compute_maintenance.paused(m.home, HANDLE)
        m.service.status.return_value = {"phase": "deleted"}

    monkeypatch.setattr(compute_away, "wait", sleep, raising=False)
    assert invoke(m, "away", "--test", "10m", "--json") == 0
    assert waited == [600]
    out = json.loads(capsys.readouterr().out)
    assert out["machines"][0]["state"] == "lost"
    assert list(out["since"].values()) == [life.utc(1100)]
    assert not m.asb.unary.called


def test_cancel_simulation(fleet, monkeypatch):
    from dot_bridge import compute_away

    m = fleet.m

    def interrupt(seconds):
        assert compute_maintenance.paused(m.home, HANDLE)
        raise KeyboardInterrupt

    monkeypatch.setattr(compute_away, "wait", interrupt, raising=False)
    from types import SimpleNamespace

    with pytest.raises(KeyboardInterrupt):
        compute_away.away(SimpleNamespace(name="current"), None, test="10m", manager=m, visible={HANDLE})
    assert not compute_maintenance.paused(m.home, HANDLE)


def test_mcp_simulation_is_scoped(fleet, monkeypatch):

    m = fleet.m
    m.service.status.return_value = {"phase": "deleted"}
    d = server(m.home)
    mcp_compute._owners(d, m.home)[HANDLE] = d._stdio_owner
    seen = []

    def wait(length):
        seen.append(length)
        assert compute_maintenance.paused(m.home, HANDLE)
        assert not compute_maintenance.paused(m.home, "env-" + "c" * 32)
        assert life.resume_grant(m, HANDLE, fleet.row, 1600, 1100, automatic_ahead=30) == 1600
        assert not m.asb.unary.called

    def environments(dispatcher, ctx):
        monkeypatch.setattr(ctx.cancel_event, "wait", wait)
        return m

    monkeypatch.setattr(mcp_compute, "environments", environments)
    try:
        out, failed = call(d, "compute_away", test="10m")
        assert not failed and seen == [600] and out["machines"][0]["state"] == "lost"
        assert not compute_maintenance.paused(m.home, HANDLE)
    finally:
        d.close()


def test_expired_mark_cannot_hold_renewal(fleet, monkeypatch):
    m = fleet.m
    path = m.path.parent / "away-test.json"
    import os
    from dot_bridge.codex_limits import _boot
    from dot_bridge.podssh_pool import identity

    mark = dict(
        start=1000,
        end=1600,
        tick=time.monotonic(),
        handles=[HANDLE],
        pid=os.getpid(),
        birth=identity(os.getpid())[1],
        boot=_boot(),
    )
    path.write_text(json.dumps(mark))
    assert compute_maintenance.paused(m.home, HANDLE)
    path.write_text(json.dumps(dict(mark, tick=time.monotonic() - 601)))
    life.ask_to_renew(m, fleet.row, 1600)
    assert m.asb.unary.call_count == 1
    path.write_text('{"start":1000,"end":Infinity,"tick":0,"handles":["' + HANDLE + '"]}')
    assert not compute_maintenance.paused(m.home, HANDLE)


@pytest.mark.parametrize("options, code", [([], 1), (["--until", life.utc(1599)], 0)])
def test_verified_unchanged_end_covers_request(fleet, capsys, options, code):
    m, row = fleet.m, fleet.row
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 1600)]
    assert invoke(m, "away", *options, "--json") == code
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["reason"] == "lease_not_extended"
    assert entry["service_expires_at"] == life.utc(1600)


def test_back_expired_uses_service_date(fleet, capsys):
    m, row = fleet.m, fleet.row
    mark(m)
    m.asb.unary.service_offset = lambda: 700
    m.asb.unary.return_value = spec(row, 1600)
    assert invoke(m, "back", "--json") == 0
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["state"] == "lost" and entry["ended_at"] == life.utc(1600)
    assert not m.service.execute.called


def test_no_target_reports_refusal(fleet, capsys):
    m, row = fleet.m, fleet.row
    m.asb.unary.side_effect = [spec(row, 1600), AuthError("Denied.")]
    assert invoke(m, "away", "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["exit_code"] == 1 and report["machines"][0]["exit_code"] == 1
    assert "unconfirmed" in report["summary"]


@pytest.mark.parametrize("options", [[], ["--until", life.utc(8000)]])
def test_partial_journal_failure(fleet, monkeypatch, capsys, options):
    from dot_bridge import compute_away

    rows = [
        dict(handle=HANDLE, name="first", service_expires_at=life.utc(9000), exit_code=0),
        dict(
            handle="env-" + "b" * 32,
            name="second",
            service_expires_at=life.utc(8500),
            reason="lease_journal_failed",
            exit_code=1,
        ),
    ]
    monkeypatch.setattr(compute_away, "fleet", lambda *a, **kw: rows)
    assert invoke(fleet.m, "away", *options, "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["machines"][1]["service_expires_at"] == life.utc(8500)
    assert "second" in report["summary"]


def test_process_exit_releases_simulated_pause(fleet):
    import subprocess
    import sys

    # Exit after publication, bypassing every Python cleanup handler.
    script = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
from dot_bridge import compute_away as away, compute_maintenance as timer
from dot_bridge.env_access import Environments
home = Path(sys.argv[1])
manager = Environments(home, None, None)
away.time.time = lambda: 1100
def stop(length):
    assert timer.paused(home, sys.argv[2])
    os._exit(0)
away.wait = stop
away.simulate(SimpleNamespace(name="current"), None, "10m", manager, None)
"""
    subprocess.run([sys.executable, "-c", script, str(fleet.m.home), HANDLE], check=True, timeout=20)
    assert compute_maintenance.pause_path(fleet.m.home).exists()
    assert not compute_maintenance.paused(fleet.m.home, HANDLE)


def test_unrecognized_running_lease_is_unconfirmed(fleet, capsys):
    m, row = fleet.m, fleet.row
    other = "env-" + "c" * 32
    records = json.loads(m.path.read_text())
    records[other] = dict(state="running", mode="draft", compute={"class": "dot_draft", "schema": 999})
    m.path.write_text(json.dumps(records))
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    assert invoke(m, "away", "--until", life.utc(8000), "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert other in report["summary"] and "unconfirmed" in report["summary"]
    assert m.asb.unary.call_count == 3


def test_visible_invalid_record_is_unconfirmed(fleet):
    from types import SimpleNamespace
    from dot_bridge import compute_away

    m = fleet.m
    private = "env-" + "c" * 32
    m.path.write_text(json.dumps({HANDLE: {}, private: {}}))
    report = compute_away.away(SimpleNamespace(name="current"), None, manager=m, visible={HANDLE}, http=True)
    assert report["exit_code"] == 1 and HANDLE in report["summary"]
    assert private not in str(report)


def test_grant_expires_while_waiting_for_fleet(fleet, monkeypatch, capsys):
    from dot_bridge import compute_away

    def visit(*a, **kw):
        rows = [dict(handle=HANDLE, name="first", service_expires_at=life.utc(1200), exit_code=0)]
        monkeypatch.setattr(life, "recent_service_time", lambda ttl: 1201)
        return rows

    monkeypatch.setattr(compute_away, "fleet", visit)
    assert invoke(fleet.m, "away", "--until", life.utc(1190), "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["machines"][0]["exit_code"] == 1
    assert "expired" in report["summary"] and "live until" not in report["summary"]


@pytest.mark.parametrize("released", ["yesterday", 1e99, True])
def test_invalid_release_time_is_unknown(fleet, capsys, released):
    m = fleet.m
    mark(m)
    m._store(HANDLE, None)
    directory = m.path.parent / "released"
    directory.mkdir(exist_ok=True)
    (directory / HANDLE).write_text(json.dumps(dict(released_at=released)))
    assert invoke(m, "back", "--json") == 0  # The history has the end, whatever the receipt says.
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["state"] == "lost" and entry["released_at"] == life.utc(1100)
    (record,) = (m.path.parent / "history").glob("*.json")
    record.unlink()
    assert invoke(m, "back", "--json") == 1
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert entry["state"] == "unknown" and entry["last_grant"] == life.utc(1600)


def test_damaged_timer_files_do_not_interrupt_checks(fleet, capsys):
    m = fleet.m
    compute_maintenance.pause_path(m.home).write_text("[" * 100000 + "]" * 100000)
    assert not compute_maintenance.paused(m.home, HANDLE)
    mark(m).write_text("[" * 100000 + "]" * 100000)
    m.service.status.return_value = {"phase": "deleted"}
    assert invoke(m, "back", "--json") == 0
    assert list(json.loads(capsys.readouterr().out)["since"].values()) == [None]


def test_checkpoint_instruction_selects_owning_profile(fleet, capsys):
    m, row = fleet.m, fleet.row
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    assert invoke(m, "away", "--json") == 0
    (entry,) = json.loads(capsys.readouterr().out)["machines"]
    assert "--codex-home" in entry["next_step"] and str(m.home) in entry["next_step"]


def test_away_tool_declares_expiry_risk(fleet):
    d = server(fleet.m.home)
    try:
        listed = d.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        tool = next(t for t in listed if t["name"] == "compute_away")
        assert tool["annotations"]["destructiveHint"] is True
    finally:
        d.close()


def test_away_allows_measured_renewal_time(fleet, monkeypatch, capsys):
    from dot_bridge.upstream import current_deadline

    def extend(*args):
        # compute_maintenance.Renewal records successful service attempts taking 6 to 12 seconds.
        if current_deadline() - time.monotonic() < 12:
            raise TimeoutError
        return dict(service_expires_at=life.utc(9000)), 0

    monkeypatch.setattr(life, "compute_extend", extend)
    assert invoke(fleet.m, "away", "--json") == 0
    assert json.loads(capsys.readouterr().out)["machines"][0]["exit_code"] == 0


def test_pause_at_dispatch_preserves_admission(fleet, monkeypatch):
    m, row = fleet.m, fleet.row
    checks = iter([False, True])
    monkeypatch.setattr(compute_maintenance, "paused", lambda *args: next(checks))
    m.asb.unary.return_value = spec(row, 1600)
    before = m.record(HANDLE)["compute"].get("admission_revision", 0)
    report, code = life.compute_extend(m, HANDLE)
    assert code == 1 and report["reason"] == "lease_busy"
    assert all(c.args[0].endswith("ReadEnvironmentSpec") for c in m.asb.unary.call_args_list)
    member = m.record(HANDLE)["compute"]
    assert member.get("admission_revision", 0) == before
    assert member["renewal"]["dispatched"] is False


@pytest.mark.skipif(not hasattr(__import__("os"), "WNOWAIT"), reason="Waiting without reaping needs waitid")
def test_unreaped_process_cannot_hold_renewal(fleet, monkeypatch):
    import os
    import subprocess
    import sys
    from dot_bridge import compute_away
    from types import SimpleNamespace

    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        monkeypatch.setattr(compute_away, "os", SimpleNamespace(getpid=lambda: child.pid))

        def exited(length):
            assert compute_maintenance.paused(fleet.m.home, HANDLE)
            child.stdin.close()
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            assert not compute_maintenance.paused(fleet.m.home, HANDLE)

        monkeypatch.setattr(compute_away, "wait", exited)
        fleet.m.service.status.return_value = {"phase": "deleted"}
        compute_away.simulate(SimpleNamespace(name="current"), None, "10m", fleet.m, None)


def test_previous_boot_cannot_pause_renewal(fleet, monkeypatch):
    from dot_bridge import compute_away
    from types import SimpleNamespace

    def after_reboot(length):
        path = compute_maintenance.pause_path(fleet.m.home)
        mark = json.loads(path.read_text())
        assert compute_maintenance.paused(fleet.m.home, HANDLE)
        path.write_text(json.dumps(dict(mark, boot="different-boot")))
        assert not compute_maintenance.paused(fleet.m.home, HANDLE)

    monkeypatch.setattr(compute_away, "wait", after_reboot)
    fleet.m.service.status.return_value = {"phase": "deleted"}
    compute_away.simulate(SimpleNamespace(name="current"), None, "10m", fleet.m, None)


def test_cancelled_mcp_rehearsal_releases_pause(fleet, monkeypatch):
    from dot_bridge import compute_away, fileio

    m = fleet.m
    d = server(m.home)
    mcp_compute._owners(d, m.home)[HANDLE] = d._stdio_owner
    publish = fileio.atomic_write_text
    slept = []

    def cancel_after_publication(path, *args, **kwargs):
        result = publish(path, *args, **kwargs)
        if path == compute_maintenance.pause_path(m.home):
            assert compute_maintenance.paused(m.home, HANDLE)
            assert d.cancel_request(1) == 0
        return result

    monkeypatch.setattr(fileio, "atomic_write_text", cancel_after_publication)
    monkeypatch.setattr(compute_away, "wait", slept.append)
    try:
        packet = dict(
            jsonrpc="2.0", id=1, method="tools/call", params=dict(name="compute_away", arguments={"test": "10m"})
        )
        reply = d.handle_message(packet)
        assert not slept
        assert reply["error"]["code"] == -32800
        assert not compute_maintenance.paused(m.home, HANDLE)
        assert not m.service.status.called
    finally:
        d.close()


def quiet_visits(m, monkeypatch):
    visits = compute_maintenance.Visits(lambda: m)
    visits.next_comparison = float("inf")
    visits.due[HANDLE] = float("inf")
    monkeypatch.setattr(visits, "begin_renewals", lambda *a: None)
    monkeypatch.setattr(visits, "look_at_ended", lambda *a: False)
    return visits


def test_a_hundred_quiet_passes_write_once_a_minute(fleet, monkeypatch):
    from dot_bridge import fileio

    m, writes, write = fleet.m, [], fileio.atomic_write_text
    path = m.path.parent / "last-look.json"

    def counted(target, *args, **options):
        if target == path:
            writes.append(life.time.time())
        return write(target, *args, **options)

    monkeypatch.setattr(fileio, "atomic_write_text", counted)
    visits, now = quiet_visits(m, monkeypatch), [1100]
    monkeypatch.setattr(life.time, "time", lambda: now[0])
    for _ in range(100):
        visits.look()
        now[0] += compute_maintenance.PASS_S
    assert writes == list(range(1100, 1600, 60))
    row = m.record(HANDLE)
    row["compute"]["grant"] += 60
    m._store(HANDLE, row)
    visits.look()
    assert writes[-1] == 1600  # A grant that changed does not wait.
    # A restart of the timer within that minute is no gap, and a longer one is.
    now[0] += 70
    quiet_visits(m, monkeypatch).look()
    assert "before" not in json.loads(path.read_text())
    now[0] += 80
    quiet_visits(m, monkeypatch).look()
    assert json.loads(path.read_text())["before"]["local"] == 1670


def test_back_says_how_exact_its_time_is(fleet, monkeypatch, capsys):
    m, now = fleet.m, [1100]
    monkeypatch.setattr(life.time, "time", lambda: now[0])
    visits = quiet_visits(m, monkeypatch)
    visits.look()
    m.service.status.return_value = {"phase": "deleted"}
    invoke(m, "back", "--json")
    assert list(json.loads(capsys.readouterr().out)["since_within_seconds"].values()) == [65]
    for now[0] in (1105, 4000):  # The same process slept and knows its last pass.
        visits.look()
    invoke(m, "back", "--json")
    out = json.loads(capsys.readouterr().out)
    assert list(out["since"].values()) == [life.utc(1105)]
    assert list(out["since_within_seconds"].values()) == [5]


def test_back_names_the_end_from_the_history(fleet, capsys):
    from dot_bridge import compute_history

    m = fleet.m
    mark(m)
    row = m.record(HANDLE)
    row["compute"]["closing"] = True
    compute_history.capture(m.home, HANDLE, row, ended=True, rows={})
    m._save({})
    assert invoke(m, "back", "--json") == 0
    (machine,) = json.loads(capsys.readouterr().out)["machines"]
    assert machine["state"] == "lost" and machine["end_reason"] == "down requested" and machine["released_at"]


@pytest.mark.parametrize("empty", [False, True])
def test_a_machine_made_during_the_rehearsal_is_renewed(fleet, monkeypatch, empty):
    """In a profile that had machines at the start, and in one that had none."""
    from types import SimpleNamespace
    from dot_bridge import compute_away

    m, made, waited = fleet.m, "env-" + "d" * 32, []
    if empty:
        m._save({})

    def wait(seconds):
        waited.append(seconds)
        m._store(made, json.loads(json.dumps(fleet.row)))
        assert compute_maintenance.paused(m.home, HANDLE) is not empty
        assert not compute_maintenance.paused(m.home, made)
        visits, renewed = compute_maintenance.Visits(lambda: m), []
        visits.home, visits.renewal_wanted = m.home, lambda *a: True
        visits.renew = lambda worker, row: renewed.append(worker)
        visits.begin_renewals(m.records(), 1100)
        assert made in renewed and (HANDLE in renewed) is False

    monkeypatch.setattr(compute_away, "wait", wait)
    monkeypatch.setattr("dot_bridge.compute_back.back", lambda *a, **kw: "report")
    assert compute_away.simulate(SimpleNamespace(name="p"), None, "10m", m, None) == "report"
    assert waited == ([] if empty else [600])
