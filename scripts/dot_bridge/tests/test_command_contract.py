"""The commands with --json that other programs build on: what each one answers.

One row for each thing that a tool did with inner functions before. A key that is missing here breaks somebody's
script: add keys, never rename or remove one. The right column is the type, or a tuple of types."""

import json
import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_lease_locks import live  # noqa: F401

from dot_bridge import __version__, cli, env_access, owned_compute
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge.compute_errors import InventoryReadError
from dot_bridge.env_access import EnvAccess, Target

TEXT, NUMBER, MAYBE = str, (int, float), (str, type(None))
# Every compute command answers with this report.
REPORT = {
    "schema": TEXT,
    "state": TEXT,
    "reason": TEXT,
    "profile": MAYBE,
    "handle": MAYBE,
    "name": MAYBE,
    "next_argv": (list, type(None)),
}
LEASE = {
    **REPORT,
    "condition": TEXT,
    "allocated_at": TEXT,
    "service_expires_at": TEXT,
    "expires_at": TEXT,
    "remaining_seconds": int,
    "age_seconds": int,
    "platform_up_seconds": int,
    "lifetime": TEXT,
    "kept_until": MAYBE,
    "short_grant": bool,
    "timer": (dict, type(None)),
    "autostart": TEXT,
    "restarted": (dict, type(None)),
    "machine": dict,
}
MACHINE = {
    "size": TEXT,
    "cpus": int,
    "memory_bytes": int,
    "disk_bytes": int,
    "disk_used_percent": int,
    "processes": int,
    "process_limit": int,
    "process_percent": int,
    "kernel": TEXT,
    "observed_at": TEXT,
    "observed_seconds_ago": int,
}
LS_ROW = {"kind": TEXT, "name": TEXT, "state": TEXT, "lease_class": TEXT, "profile": TEXT, "compute": dict}
FACTS = dict(
    cpus=4,
    memory_bytes=2**34,
    disk_bytes=10**11,
    disk_used_bytes=10**10,
    disk_free_bytes=9 * 10**10,
    processes=9,
    process_limit=32_000,
    kernel="6.12",
)


def holds(answer, contract):
    wrong = {k: answer.get(k, "missing") for k, kind in contract.items() if not isinstance(answer.get(k, ...), kind)}
    assert not wrong, wrong


@pytest.fixture
def run(live, monkeypatch, capsys):  # noqa: F811
    """The command line on one named lease. `run(...)` gives the JSON of stdout and the exit code."""
    row = live.m.record(HANDLE)
    row["compute"].update(alias="dev", machine={**FACTS, "at": time.time()}, admitted_at=time.time())
    live.m._store(HANDLE, row)
    monkeypatch.setattr(env_access, "Environments", lambda *a: live.m)
    monkeypatch.setattr(maintenance, "alive", lambda home: True)

    def call(*argv):
        code = cli.main(["--codex-home", str(live.m.home), *argv, "--json"])
        return json.loads(capsys.readouterr().out), code

    call.lease = live
    return call


def test_status_has_the_end_of_the_lease_and_on_request_the_environment(run):
    out, code = run("compute", "status", "dev")
    holds(out, LEASE)
    holds(out["machine"], MACHINE)
    assert code == 0 and (out["schema"], out["name"], out["handle"]) == ("compute/1", "dev", HANDLE)
    assert out["service_expires_at"].endswith("Z") and "environment_id" not in out
    assert run("compute", "status", "dev", "--show-ids")[0]["environment_id"] == "env-id"


def test_the_seconds_that_are_left_do_not_depend_on_the_clock_of_the_pc(run):
    before = run("compute", "status", "dev")[0]["remaining_seconds"]
    m = run.lease.m
    m.service.status.service_offset = m.asb.unary.service_offset = lambda: 3600  # The service is an hour ahead.
    assert before - 3605 <= run("compute", "status", "dev")[0]["remaining_seconds"] <= before - 3595


def test_ls_lists_every_lease_without_a_connection(run, monkeypatch):
    # This profile is not signed in. That is the only thing that ls has to complain about here.
    out, code = run("compute", "list", "--offline")
    assert code == 1 and out["errors"] == {"account_slot": "auth_error"}, out["errors"]
    monkeypatch.setattr(owned_compute, "compute_root", lambda home, asb: run.lease.m.home / "slots")
    out, code = run("compute", "list", "--offline")
    row = next(r for r in out["resources"] if r["kind"] == "lease")
    holds(out, {"status": TEXT, "resources": list, "errors": dict, "error_classes": dict})
    holds(row, LS_ROW)
    holds(row["compute"], LEASE)
    assert code == 0, out["errors"]
    assert (row["name"], row["lease_class"], row["state"]) == (HANDLE, "draft", "running")


def test_extend_tells_the_old_and_the_new_end_and_asks_once(run):
    asb, row = run.lease.m.asb, run.lease.m.record(HANDLE)
    asb.unary.side_effect = lambda method, *a, **k: {} if "Resume" in method else spec(row, int(time.time() + 21_600))
    out, code = run("compute", "extend", "dev", "--ttl", "5h")
    holds(out, {**LEASE, "previous_expires_at": TEXT})
    assert code == 0 and out["reason"] == "lease_extended" and out["previous_expires_at"] < out["expires_at"]
    sent = [c for c in asb.unary.call_args_list if c.args[0].endswith("ResumeManagedEnvironment")]
    assert len(sent) == 1


def test_keep_and_its_end(run):
    out, code = run("compute", "keep", "dev", "--for", "48h")
    holds(out, {**LEASE, "timer_process": TEXT})
    assert code == 0 and out["reason"] == "lease_kept" and out["kept_until"].endswith("Z")
    assert run("compute", "keep", "dev", "--off")[0]["kept_until"] is None


def test_down_and_its_refusal(run, monkeypatch):
    work = {
        "exit_code": 0,
        "stdout": json.dumps({"complete": True, "repositories": [], "data": [], "looked_in": ["/w"]}),
    }
    monkeypatch.setattr(run.lease.m.service, "execute", lambda *a, **k: {"exit_code": 1, "stdout": ""})
    out, code = run("compute", "down", "dev")
    holds(out, {**LEASE, "detail": TEXT, "cause": TEXT, "error_class": TEXT})
    assert code == 1 and (out["state"], out["reason"]) == ("refused", "unsaved_unknown") and "unsaved" not in out
    lost = json.loads(work["stdout"]) | {"data": [{"path": "/w/a", "files": 1, "bytes": 2}]}
    lost = {"exit_code": 0, "stdout": json.dumps(lost)}
    monkeypatch.setattr(run.lease.m.service, "execute", lambda *a, **k: lost)
    out, code = run("compute", "down", "dev")
    holds(out, {**LEASE, "detail": TEXT, "unsaved": dict, "error_class": TEXT})
    holds(out["unsaved"], {"complete": bool, "repositories": list, "data": list})
    assert code == 1 and (out["state"], out["reason"]) == ("refused", "unsaved_work")
    monkeypatch.setattr(run.lease.m.service, "execute", lambda *a, **k: work)
    monkeypatch.setattr(
        run.lease.m, "_stop", lambda worker, row: run.lease.m._store(worker, None) or {"phase": "deleted"}
    )
    out, code = run("compute", "down", "dev")
    holds(out, {**REPORT, "retirement": dict})
    assert code == 0 and out["state"] == "released" and out["retirement"]["lease_absent"] is True
    out, code = run("compute", "down", HANDLE)
    assert code == 0 and (out["state"], out["reason"]) == ("released", "no_active_record")


def test_up_answers_with_the_lease_or_a_reason(run, monkeypatch):
    m = run.lease.m
    monkeypatch.setattr(admission, "launch", lambda manager, args: (admission.derive(m, HANDLE, m.record(HANDLE)), 0))
    out, code = run("compute", "up", "dev", "--plain", "--no-autostart")
    holds(out, {**LEASE, "ssh_argv": list, "attach_argv": list, "routes": dict, "core_checks": dict, "advice": list})
    assert code == 0 and out["state"] == "ready" and out["autostart"] == "not_registered"


def test_up_runs_a_setup_script_and_never_loses_the_machine_over_it(run, monkeypatch, tmp_path, capsys):
    from dot_bridge import compute_job
    from dot_bridge.errors import BridgeError

    m, started, ran = run.lease.m, [], []

    def launch(manager, args):
        started.append(1)
        return admission.derive(m, HANDLE, m.record(HANDLE)), 0

    monkeypatch.setattr(admission, "launch", launch)
    file = tmp_path / "tools.sh"
    file.write_text("echo hi\n")
    answers = [{"state": "ended", "exit_code": 0}, {"state": "ended", "exit_code": 4}, BridgeError("cut", code="lost")]

    def setup(manager, machine, name, data, show):
        ran.append((machine, name, data))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(compute_job, "setup", setup)
    words = ("compute", "up", "dev", "--plain", "--no-autostart", "--setup", str(file))
    out, code = run(*words)
    assert code == 0 and out["state"] == "ready" and out["setup"] == {"state": "ended", "exit_code": 0}
    assert ran == [(HANDLE, "tools.sh", b"echo hi\n")]
    out, code = run(*words)
    assert code == 1 and out["state"] == "ready" and out["setup"]["exit_code"] == 4
    out, code = run(*words)
    assert code == 1 and out["state"] == "ready" and out["setup"]["detail"] == "lost: cut"
    assert len(started) == 3 and run("compute", "up", "dev", "--plain", "--no-autostart")[0].get("setup") is None
    assert (
        cli.main(["--codex-home", str(m.home), *words[:-1], str(tmp_path / "missing"), "--json"]) and len(started) == 4
    )


def test_a_partial_list_of_computers_has_a_code_of_its_own(run, monkeypatch):
    """A tool had to read this text to tell a fault of the moment from a lasting one."""

    def start(**options):
        raise InventoryReadError("Incomplete computer inventory.")

    monkeypatch.setattr(run.lease.m, "start", start)
    monkeypatch.setattr(admission, "allocation_recovery", lambda *a: ["x"])
    out, code = run("compute", "up", "test", "--plain", "--compute-configuration", "dot-bridge compute")
    holds(out, {**REPORT, "detail": TEXT, "error_class": TEXT})
    assert code == 1 and out["cause"] == "computer_inventory_incomplete"


def test_autostart_and_ssh_names(run, monkeypatch):
    from dot_bridge import compute_autostart

    entry = dict(registered=False, drift=False, name="x")
    monkeypatch.setattr(compute_autostart, "registration", lambda *a, **k: dict(entry))
    out, code = run("compute", "autostart", "status")
    holds(out, {"registered": bool, "autostart": TEXT, "leases": int, "timer_running": bool})
    assert code == 0 and out["leases"] == 1


# --- the direct commands ------------------------------------------------------------------------------------


@pytest.fixture
def direct(run, monkeypatch):
    """env commands on one environment, whose service is a stand-in."""
    service = SimpleNamespace(
        status=lambda env, **k: {"phase": "running", "status": "connected"},
        execute=lambda env, argv, **k: {"exit_code": 3, "stdout": "out", "stderr": "err"},
    )
    target = Target("worker", "env-raw", worker=HANDLE, started=time.time(), mode="draft")
    access = EnvAccess(run.lease.m.home, run.lease.m.asb, target)
    access.service = service
    monkeypatch.setattr(access.attachment, "ensure", lambda: None)
    monkeypatch.setattr(env_access, "open_target", lambda *a, **k: access)
    monkeypatch.setattr("dot_bridge.agents.require_inputs_ready", lambda access: None)
    monkeypatch.setattr(run.lease.m, "released_status", lambda worker: None, raising=False)
    monkeypatch.setattr(run.lease.m, "pending_status", lambda worker: None, raising=False)
    return run


def test_env_status_and_exec(direct):
    out, code = direct("env", "status", "--worker", HANDLE)
    holds(out, {"phase": TEXT, "status": TEXT, "lifecycle": dict, "target": dict})
    assert code == 0 and "environment_id" not in out and "env-raw" not in json.dumps(out)
    assert direct("env", "status", "--worker", HANDLE, "--show-ids")[0]["environment_id"] == "env-raw"


def test_env_exec(direct, capsys, monkeypatch):
    argv = ["--codex-home", str(direct.lease.m.home), "env", "exec", "--worker", HANDLE, "--json", "--", "true"]
    assert cli.main(argv) == 3
    out = json.loads(capsys.readouterr().out)
    holds(out, {"exit_code": int, "stdout": TEXT, "stderr": TEXT, "stdout_truncated": bool, "stderr_truncated": bool})


def test_env_start_and_stop(direct, monkeypatch):
    m = direct.lease.m
    started = {"worker": HANDLE, "phase": "running", "lifecycle": env_access.lifecycle(time.time(), "running", "draft")}
    monkeypatch.setattr(m, "start", lambda **options: started)
    monkeypatch.setattr(
        m, "stop", lambda worker, **o: {"worker": worker, "lifecycle": env_access.lifecycle(1, "released", "draft")}
    )
    monkeypatch.setattr(env_access, "Environments", lambda *a: m)
    m._store(HANDLE, {key: value for key, value in m.record(HANDLE).items() if key != "compute"})
    out, code = direct("env", "start", "--draft")
    holds(out, {"worker": TEXT, "lifecycle": dict})
    assert code == 0
    out, code = direct("env", "stop", "--worker", HANDLE)
    assert code == 0 and out["lifecycle"]["state"] == "released"


def test_env_copies_name_the_size_and_the_checksum(tmp_path, monkeypatch):
    from test_cloud_env import EnvAsb

    asb, source = EnvAsb(), tmp_path / "a.bin"
    source.write_bytes(b"x" * 1000)
    access = EnvAccess(tmp_path, asb, Target("worker", "ccarenv_1", worker=HANDLE, started=1.0, mode="draft"))
    monkeypatch.setattr(access.attachment, "ensure", lambda: None)
    for out in (access.push(source, "/workspace/a.bin"), access.pull("/workspace/a.bin", tmp_path / "b.bin")):
        holds(out, {"bytes": int, "sha256": TEXT})


def test_version(run):
    out, code = run("version")
    assert code == 0 and out["version"] == __version__


def test_the_report_keeps_its_keys(tmp_path):
    """Everything in `result` is part of the interface, also where it has no value yet."""
    keys = (
        "schema state reason profile handle name condition lease_class route_requested route_chosen route_reason "
        "routes checks core_checks tool_checks allocated_at requested_expires_at service_expires_at expires_at "
        "remaining_seconds short_grant lifetime kept_until age_seconds platform_up_seconds machine shares restarted timer "
        "autostart checkpoint worker retry_after_s ssh_argv attach_argv recovery_argv worker_action_argv next_argv"
    )
    assert set(keys.split()) <= set(lifecycle.result(tmp_path))


def test_interrupted_setup_keeps_the_ready_report(run, monkeypatch, tmp_path):
    from dot_bridge import compute_job

    m = run.lease.m
    monkeypatch.setattr(admission, "launch", lambda *args: (admission.derive(m, HANDLE, m.record(HANDLE)), 0))

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(compute_job, "setup", interrupted)
    file = tmp_path / "some tools"
    file.write_text("sleep 300")
    report, code = run("compute", "up", "--resume", HANDLE, "--plain", "--no-autostart", "--setup", str(file))
    assert code == 130 and report["handle"] == HANDLE
    assert report["setup"]["reason"] == "interrupted"
    # Nobody can wait for a job that did not start yet. This one waits for the run or starts it.
    assert report["setup"]["next_argv"] == [*admission.prefix(m), "up", "--resume", HANDLE, "--setup", str(file)]


def test_setup_busy_is_a_structured_result_on_resume(run, monkeypatch, tmp_path):
    from dot_bridge import compute_job
    from dot_bridge.errors import BridgeError

    m = run.lease.m
    monkeypatch.setattr(admission, "launch", lambda *args: (admission.derive(m, HANDLE, m.record(HANDLE)), 0))

    def busy(*args):
        raise BridgeError("already active", code="job_runs")

    monkeypatch.setattr(compute_job, "setup", busy)
    file = tmp_path / "my script"
    file.write_text("true")
    result, code = run("compute", "up", "--resume", HANDLE, "--setup", str(file))
    assert code == 1 and result["setup"]["state"] == "not_started"
    assert result["setup"]["reason"] == "job_runs"
    assert result["setup"]["wait_argv"] == [*admission.prefix(m), "job", "wait", HANDLE, "setup"]
    # The end of the other script says nothing about this one, which did not start.
    assert result["setup"]["next_argv"] == [*admission.prefix(m), "up", "--resume", HANDLE, "--setup", str(file)]


def test_json_log_cursor_waits_for_delivered_output(run, monkeypatch):
    from test_compute_job import ENDED, page
    from dot_bridge import compute_job

    home = run.lease.m.home
    monkeypatch.setattr(compute_job, "ask", lambda *a, **kw: ({"job": ENDED, "output": page(b"abc")}, 0))
    emit = cli._emit

    def check(payload, **options):
        assert compute_job.seen(home, "dev/" + ENDED["id"]) == 0
        emit(payload, **options)

    monkeypatch.setattr(cli, "_emit", check)
    assert run("compute", "job", "log", "dev", "build")[0]["text"] == "abc"
    assert compute_job.seen(home, "dev/" + ENDED["id"]) == 3


def test_job_json_quotes_nonprinting_unicode_without_changing_the_value(run, monkeypatch):
    from test_compute_job import ENDED
    from dot_bridge import compute_job

    message = "first\u0085second"
    monkeypatch.setattr(compute_job, "ask", lambda *a: ({"jobs": [dict(ENDED, last_line=message)]}, 0))
    emit = cli._emit

    def inspect(payload, **options):
        import sys

        emit(payload, **options)
        assert message not in sys.stdout.getvalue()

    monkeypatch.setattr(cli, "_emit", inspect)
    result, code = run("compute", "job", "list", "dev")
    assert code == 0 and result["machines"][0]["jobs"][0]["last_line"] == message


def test_unconfirmed_setup_keeps_the_launching_profile(run, monkeypatch, tmp_path):
    from dot_bridge import compute_job

    manager = run.lease.m
    monkeypatch.setattr(
        admission, "launch", lambda *args: (admission.derive(manager, HANDLE, manager.record(HANDLE)), 0)
    )
    monkeypatch.setattr(compute_job, "setup", lambda *args: dict(state="unknown", reason="start_unconfirmed"))
    script = tmp_path / "setup script"
    script.write_bytes(b"true")
    report, code = run("compute", "up", "--resume", HANDLE, "--setup", str(script))
    assert code == 1
    assert report["setup"]["next_argv"] == [
        *admission.prefix(manager),
        "up",
        "--resume",
        HANDLE,
        "--setup",
        str(script),
    ]


def test_job_wait_counts_the_cli_timer_preflight(run, monkeypatch):
    from dot_bridge import compute_calls, compute_job
    from dot_bridge.upstream import current_deadline

    now = [10.0]
    monkeypatch.setattr(compute_job, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def timer(_manager):
        now[0] = min(now[0] + 15, current_deadline() or float("inf"))

    monkeypatch.setattr(maintenance, "ensure_for_leases", timer)
    monkeypatch.setattr(compute_calls, "_connect", lambda *args: pytest.fail("deadline restarted after preflight"))
    result, code = run("compute", "job", "wait", "dev", "run", "--timeout", "1s")
    assert (result["reason"], code, now[0]) == ("wait_timeout", compute_job.STILL_RUNS, 11.0)


def test_replace_rejects_empty_setup_timeout_before_selection(run, monkeypatch, tmp_path):
    from dot_bridge import compute_replace

    script = tmp_path / "setup.sh"
    script.write_bytes(b"exit 0")
    monkeypatch.setattr(compute_replace, "snapshot", lambda *a: pytest.fail("ignored explicit timeout"))
    out, code = run("compute", "replace", "dev", "--setup", str(script), "--setup-timeout=", "--yes")
    assert code and "duration" in str(out)
