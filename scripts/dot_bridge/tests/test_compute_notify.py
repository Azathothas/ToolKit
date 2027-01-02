import json
import sys
import time
import threading
from types import SimpleNamespace

from conftest import write_auth_json
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_top import facts
from test_lease_locks import live  # noqa: F401

from dot_bridge import compute_notify, compute_maintenance, compute_lifecycle


def test_hanging_callback_allows_renewal_and_survives_restart(tmp_path, monkeypatch):
    home = tmp_path
    root = home / ".dot_bridge/env"
    root.mkdir(parents=True)
    output = home / "received"
    script = home / "receiver.py"
    script.write_text(
        "import sys, time\nfrom pathlib import Path\nwith Path(sys.argv[1]).open('a') as f: f.write(sys.stdin.readline())\ntime.sleep(10)"
    )
    (home / "config.toml").write_text(
        "[dot_bridge.compute]\non_fault = "
        + json.dumps([sys.executable, str(script), str(output)])
        + '\nprogram_timeout = "1s"'
    )
    fault = dict(code="lost", lease="dev", profile="p", text="Lost")
    report = dict(faults=[fault], unread=[])
    monkeypatch.setattr("dot_bridge.compute_health.look", lambda *a, **kw: report)
    visits = SimpleNamespace()
    compute_notify.poll(home, visits)

    def until(predicate):
        end = time.monotonic() + 5
        while not predicate():
            assert time.monotonic() < end
            time.sleep(0.01)

    until(output.exists)
    renewed = threading.Event()
    monkeypatch.setattr(compute_lifecycle, "renew", lambda *a: renewed.set())
    thread = compute_maintenance.Renewal(lambda: SimpleNamespace(home=home), "dev", {"compute": {}}, 1)
    thread.start()
    assert renewed.wait(0.5)
    thread.join()
    until(lambda: compute_notify.failure(home))
    report.update(faults=[], unread=[{"profile": "p"}])
    compute_notify.poll(home, SimpleNamespace()).join()
    report.update(faults=[fault], unread=[])
    compute_notify.poll(home, SimpleNamespace()).join()
    report["faults"] = []
    final = SimpleNamespace()
    compute_notify.poll(home, final).join()
    final.deliveries.shutdown()
    until(lambda: len(output.read_text().splitlines()) == 2)
    assert [json.loads(line)["state"] for line in output.read_text().splitlines()] == ["begun", "ended"]


def test_restart_drains_an_undelivered_transition(tmp_path, monkeypatch):
    from dot_bridge import compute_notify as notify

    profile = tmp_path
    (profile / ".dot_bridge/env").mkdir(parents=True)
    (profile / "config.toml").write_text('[dot_bridge.compute]\non_fault=["receiver"]')
    issue = dict(code="lost", lease="dev", profile="p")
    monkeypatch.setattr("dot_bridge.compute_health.look", lambda *a, **kw: dict(faults=[issue], unread=[]))
    queued = []

    class Interrupted:
        def submit(self, func, *args):
            queued.append(args)

    notify.poll(profile, SimpleNamespace(deliveries=Interrupted())).join()
    assert queued
    delivered = []
    monkeypatch.setattr(notify, "deliver", lambda home, cmd, event: delivered.append(event))
    fresh = SimpleNamespace()
    notify.poll(profile, fresh).join()
    assert hasattr(fresh, "deliveries")
    fresh.deliveries.shutdown()
    assert delivered == [dict(issue, state="begun")]


def test_timer_renews_again_while_receiver_runs(tmp_path, monkeypatch):
    from test_lease_repair import run_timer

    home = tmp_path
    (home / ".dot_bridge/env").mkdir(parents=True)
    started, finish = home / "started", home / "finish"
    script = home / "receiver.py"
    script.write_text(
        "import sys,time\nfrom pathlib import Path\nsys.stdin.readline()\nPath(sys.argv[1]).touch()\nwhile not Path(sys.argv[2]).exists(): time.sleep(.01)"
    )
    (home / "config.toml").write_text(
        "[dot_bridge.compute]\non_fault=" + json.dumps([sys.executable, str(script), str(started), str(finish)])
    )
    worker = "env-" + "b" * 32
    rows = {worker: dict(state="running", mode="draft", compute={"schema": 2, "admission": "admitted"})}
    manager = SimpleNamespace(home=home, records=lambda **kw: dict(rows), _check_lease=lambda *a, **kw: None)
    after_start = threading.Event()

    def renew(*_):
        if started.exists() and not finish.exists():
            after_start.set()

    monkeypatch.setattr(compute_lifecycle, "renew", renew)
    monkeypatch.setattr(compute_maintenance, "PASS_S", 0.02)
    monkeypatch.setattr(compute_maintenance, "CALM_GAP_S", 0)
    monkeypatch.setattr(
        compute_maintenance.Visits,
        "renewal_wanted",
        lambda self, w, *a: w not in self.renewals or not self.renewals[w].is_alive(),
    )
    monkeypatch.setattr(
        "dot_bridge.compute_health.look",
        lambda *a, **kw: dict(faults=[dict(code="lost", lease="dev", profile="p")], unread=[]),
    )
    thread = run_timer(monkeypatch, manager)
    try:
        assert after_start.wait(5)
    finally:
        finish.touch()
        rows.clear()
        thread.join(10)
    assert not thread.is_alive()


def test_scan_error_clears_without_delivery(tmp_path, monkeypatch):
    compute_notify.path(tmp_path, "unused").parent.mkdir(parents=True)
    config = tmp_path / "config.toml"
    visits = SimpleNamespace()
    monkeypatch.setattr(compute_notify, "observe", lambda *a: None)
    for valid in ('[dot_bridge.compute]\non_fault=["receiver"]', ""):
        config.write_text("[")
        compute_notify.scan(tmp_path, visits, None)
        assert compute_notify.failure(tmp_path)
        config.write_text(valid)
        compute_notify.scan(tmp_path, visits, None)
        assert compute_notify.failure(tmp_path) is None


def test_poll_limits_health_scans(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\non_fault=["receiver"]')
    calls = []
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(compute_notify, "scan", lambda *a: calls.append(clock[0]))
    visits = SimpleNamespace()
    for step in range(13):
        clock[0] = 100 + step * 5
        thread = compute_notify.poll(tmp_path, visits)
        if thread:
            thread.join()
    assert calls == [100, 160]


def test_timed_out_receiver_cleans_up_child(tmp_path, monkeypatch):
    import os
    import psutil

    root = compute_notify.path(tmp_path, "unused").parent
    root.mkdir(parents=True)
    receiver = tmp_path / "receive.py"
    target = tmp_path / "child"
    receiver.write_text(
        "import sys, subprocess, time\nfrom pathlib import Path\np = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])\nPath(sys.argv[1]).write_text(str(p.pid))\ntime.sleep(60)"
    )
    argv = [sys.executable, str(receiver), str(target)]
    if os.name == "nt":
        wrapper = tmp_path / "receive.cmd"
        wrapper.write_text("@echo off\n" + __import__("subprocess").list2cmdline(argv))
        argv = [str(wrapper)]
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nprogram_timeout = "2s"')
    compute_notify.deliver(tmp_path, argv, {})
    child = int(target.read_text())
    try:
        assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE
    finally:
        if psutil.pid_exists(child):
            psutil.Process(child).kill()


def test_private_fields_stay_out_of_callback(tmp_path, monkeypatch):
    from dot_bridge import compute_health

    worker = "env-" + "a" * 32
    fault = compute_health.issue(tmp_path, "work", worker, "start_incomplete", detail=f"Check {tmp_path} / {worker}.")
    captured = []
    monkeypatch.setattr(
        "dot_bridge.ssh_family.run", lambda *args, input, **kw: captured.append(input) or SimpleNamespace(returncode=0)
    )
    compute_notify.deliver(tmp_path, ["receiver"], fault)
    event = json.loads(captured[0])
    assert event["code"] == "start_incomplete" and event["profile"] == "work"
    assert worker not in captured[0].decode() and str(tmp_path) not in captured[0].decode()
    assert event["repair_argv"] is None


def test_disabled_hook_clears_health_with_no_running_timer(tmp_path):
    root = compute_notify.path(tmp_path, "unused").parent
    root.mkdir(parents=True)
    compute_notify.save(root / "fault-program-error.json", "The notification program exited with status 1.")
    for setting in (None, "[dot_bridge.compute]"):
        if setting is not None:
            (tmp_path / "config.toml").write_text(setting)
        assert compute_notify.failure(tmp_path) is None


def test_callback_does_not_start_a_persistent_ssh_keeper(tmp_path, monkeypatch):
    from dot_bridge import ssh_family

    monkeypatch.setattr(ssh_family, "_keeper", lambda: (_ for _ in ()).throw(AssertionError("shared SSH keeper")))
    compute_notify.deliver(tmp_path, [sys.executable, "-c", "pass"], {})


def test_disabling_callback_stops_pending_deliveries(tmp_path, monkeypatch):
    root = compute_notify.path(tmp_path, "unused").parent
    root.mkdir(parents=True)
    config = tmp_path / "config.toml"
    config.write_text('[dot_bridge.compute]\non_fault=["receiver"]')
    issues = [dict(code="lost", lease=name, profile="p") for name in ("first", "second")]
    monkeypatch.setattr("dot_bridge.compute_health.look", lambda *a, **kw: dict(faults=issues, unread=[]))
    delivered = []

    def receive(*args):
        delivered.append(args[-1])
        config.unlink(missing_ok=True)

    monkeypatch.setattr(compute_notify, "deliver", receive)
    visits = SimpleNamespace()
    compute_notify.poll(tmp_path, visits).join()
    visits.deliveries.shutdown()
    assert len(delivered) == 1 and len(compute_notify.journal(tmp_path)["pending"]) == 1


def test_healthy_scan_clears_prior_scan_diagnostic_from_delivery_file(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text('[dot_bridge.compute]\non_fault=["receiver"]')
    file = compute_notify.path(tmp_path, "fault-program-error.json")
    file.parent.mkdir(parents=True)
    compute_notify.save(file, "Could not process fault notifications (OSError).")
    monkeypatch.setattr(compute_notify, "observe", lambda *a: None)
    compute_notify.scan(tmp_path, SimpleNamespace(), None)
    assert compute_notify.failure(tmp_path) is None
    compute_notify.save(file, "The notification program exited with status 1.")
    compute_notify.scan(tmp_path, SimpleNamespace(), None)
    assert compute_notify.failure(tmp_path)


def test_on_fault_tells_of_a_lost_a_short_and_an_unfit_lease(live, monkeypatch):  # noqa: F811
    """Once when it begins and once when it ends. The records are those that the timer writes."""
    from dot_bridge import compute_fitness

    write_auth_json(live.m.home)
    row = facts(live.m)
    (live.m.home / "config.toml").write_text('[dot_bridge.compute]\non_fault=["receiver"]')
    told = []
    monkeypatch.setattr(compute_notify, "deliver", lambda home, argv, event: told.append(event))
    monkeypatch.setattr(compute_maintenance, "alive", lambda home: True)
    unfit = {"value": None}
    monkeypatch.setattr(compute_fitness, "verdict", lambda member, now: unfit["value"])

    def observe():
        visits = SimpleNamespace()
        compute_notify.poll(live.m.home, visits).join()
        if hasattr(visits, "deliveries"):
            visits.deliveries.shutdown()
        codes = {(e["code"], e["state"]) for e in told} & {
            (code, state) for code in ("lost", "ends_soon", "lease_unfit") for state in ("begun", "ended")
        }
        told.clear()
        return codes

    assert observe() == set()
    changed = dict(stopped_since=time.time() - 50, grant=time.time() + 600, keep={"off": True}, ttl_seconds=1)
    before = {key: row["compute"].get(key) for key in changed}
    row["compute"].update(changed)
    live.m._store(HANDLE, row)
    slow = {"seconds": 9.0, "ratio": 3.0, "at": time.time(), "since": time.time()}
    unfit["value"] = {"causes": {"slow": slow}, "since": time.time()}
    assert observe() == {("lost", "begun"), ("ends_soon", "begun"), ("lease_unfit", "begun")}
    assert observe() == set()
    for key, value in before.items():
        row["compute"].pop(key) if value is None else row["compute"].update({key: value})
    live.m._store(HANDLE, row)
    unfit["value"] = None
    assert observe() == {("lost", "ended"), ("ends_soon", "ended"), ("lease_unfit", "ended")}


def test_a_running_program_is_a_remark_of_health(tmp_path, monkeypatch):
    from dot_bridge import compute_health

    root = compute_notify.path(tmp_path, "unused").parent
    root.mkdir(parents=True)
    compute_notify.save(root / "fault-transitions.json", dict(active={}, pending=[{"code": "lost"}]))
    seen = []

    def deliver(*args):
        seen.extend(compute_health.look(tmp_path, places={tmp_path: "p"}, local=False)["remarks"])

    monkeypatch.setattr(compute_notify, "deliver", deliver)
    compute_notify.drain(tmp_path, ["receiver"], compute_notify.config_stamp(tmp_path))
    (remark,) = seen
    assert remark["code"] == "notification_running" and "running since" in remark["text"]
    assert not compute_health.look(tmp_path, places={tmp_path: "p"}, local=False)["remarks"]
