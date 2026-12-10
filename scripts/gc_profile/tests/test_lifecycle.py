"""Runtime lifecycle end to end, offline: a fake Colab behind up/ps/down/adopt/keep-alive/measure.

Each test names the audit finding it pins down (A1 = round 1, finding 1).
"""

import io
import json
import os
import signal
from argparse import Namespace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from gcprofile import cli, keepalive, kernel, ledger, runtimes, throttle
from gcprofile.colab import Assignment, ColabApi, ColabApiError
from gcprofile.config import Config, ensure_profile_layout, profile_dir
from gcprofile.errors import AuthRequired, GcError
from gcprofile.output import Output
from gcprofile.secrets import SecretStore


def listing(endpoint, shape=0, variant=0):
    return Assignment.from_listing({"endpoint": endpoint, "variant": variant, "machineShape": shape,
                                    "runtimeProxyInfo": {"url": f"https://{endpoint}.colab.dev", "token": "T",
                                                         "tokenExpiresInSeconds": 3600}})


class FakeApi:
    """Colab as gc_profile sees it: a listing, a meter, assign/unassign/find, keep-alive."""

    confirm_gone = ColabApi.confirm_gone
    gone_signal = ColabApi.gone_signal
    meter_agrees = ColabApi.meter_agrees
    refresh_proxy = ColabApi.refresh_proxy

    def __init__(self, *endpoints, meter=None, proxy=None, ping="ok", backend="tunnel"):
        self.live = [listing(e) for e in endpoints]
        self.meter = meter  # None: as many as listed; "down": unavailable; an int: that count
        self.proxy = proxy
        self.ping = ping
        self.backend = backend
        self.assigned, self.unassigned, self.landed = [], [], {}
        self.listing_error = None
        self.unassign_error = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def close(self):
        pass

    def assignments(self):
        if self.listing_error:
            raise self.listing_error
        return list(self.live)

    def ccu_info(self):
        if self.meter == "down":
            raise GcError("unavailable", "meter down")
        count = len(self.live) if self.meter is None else self.meter
        return {"currentBalance": 10.0, "consumptionRateHourly": 0.1, "assignmentsCount": count}

    def proxy_alive(self, url, token, expires=None):
        return self.proxy

    def assign(self, shape="standard", nbh=None):
        item = listing(f"m-s-new{len(self.assigned)}", 1 if shape == "highmem" else 0)
        self.assigned.append(item.endpoint)
        self.live.append(item)
        return item.response(), nbh

    def find(self, nbh, shape="standard"):
        return self.landed.get(nbh)

    def unassign(self, endpoint, runtime_id=None):
        if self.unassign_error:
            self.live = [i for i in self.live if i.endpoint != endpoint]
            raise self.unassign_error
        self.unassigned.append(endpoint)
        self.live = [i for i in self.live if i.endpoint != endpoint]
        return True

    def keep_alive(self, endpoint):
        return self.ping


@pytest.fixture
def colab(two_profiles, monkeypatch):
    """apis[profile] is that profile's fake Colab; every code path gets it."""
    apis = {"alpha": FakeApi(), "beta": FakeApi()}

    def api(profile, *args, **kwargs):
        chosen = apis[profile.name]
        if isinstance(chosen, Exception):
            raise chosen
        return chosen

    monkeypatch.setattr(runtimes, "_api", api)
    monkeypatch.setattr("gcprofile.colab.api_for", api)
    for name in ("alpha", "beta"):
        SecretStore(ensure_profile_layout(name)).put("token", b"{}")
    return apis


def profile(name="alpha"):
    return Config.load().resolve(name)


def session(name, endpoint, who="alpha", shape="standard"):
    runtimes._write_session(profile(who), name, listing(endpoint, 1 if shape == "highmem" else 0).response(), shape)


def created(endpoint, who="alpha", **fields):
    ledger.record("runtime.create", profile=who, endpoint=endpoint, key=endpoint, **fields)


def events(kind):
    return [e for e in ledger.entries() if e["event"] == kind]


def age_orphan_misses(who="alpha", minutes=4):
    """A runtime the meter alone says is gone is closed only once a check at least 3 min earlier missed it too (round 19,
    U6): move the checks so far back."""
    path = profile_dir(who) / "missed.json"
    path.write_text(json.dumps({e: ago(minutes) for e in json.loads(path.read_text(encoding="utf-8"))}),
                    encoding="utf-8")


# ---- A1: "ok" and the exit code come from one place --------------------------------------------

def test_result_envelope_couples_ok_and_exit_code(capsys):
    out = Output(json_mode=True)
    out.result({"x": 1}, error={"reason": "boom", "message": "failed"})
    assert out.finish() == 1
    data = json.loads(capsys.readouterr().out)
    assert data == {"ok": False, "exitCode": 1, "error": {"reason": "boom", "message": "failed"}, "x": 1}
    out.result({"remoteExitCode": 3}, remote_exit_code=3)
    assert out.finish() == 3 and json.loads(capsys.readouterr().out)["ok"] is True
    with pytest.raises(ValueError):
        out.result({"ok": False})


def test_handler_returning_a_code_after_its_result_is_a_bug(two_profiles, monkeypatch, run_cli):
    def handler(args, out):
        out.result({"done": True})
        return 1

    monkeypatch.setitem(cli.HANDLERS, "list", handler)
    code, _, _, data = run_cli("list", json_out=True)
    assert code == 1 and data["ok"] is False and data["error"]["reason"] == "internal"


def test_an_error_after_the_result_replaces_it(two_profiles, monkeypatch, run_cli):
    def handler(args, out):
        out.result({"done": True})
        raise GcError("late", "failed after all")

    monkeypatch.setitem(cli.HANDLERS, "list", handler)
    code, _, _, data = run_cli("list", json_out=True)  # json.loads: exactly one object
    assert code == 1 and data["error"]["reason"] == "late" and "done" not in data


def test_ps_single_profile_failure_is_the_answer(colab, run_cli):
    colab["alpha"].listing_error = GcError("schema_changed", "changed")
    code, _, _, data = run_cli("ps", json_out=True)
    assert code == 1 and data["ok"] is False and data["error"]["reason"] == "schema_changed"
    assert "runtimes" not in data  # never "ok, zero runtimes"


def test_ps_all_with_one_failing_profile_is_partial(colab, run_cli):
    colab["alpha"].live = [listing("m-s-a")]
    colab["beta"].listing_error = GcError("throttled", "no")
    code, _, _, data = run_cli("ps", "--all", json_out=True)
    assert code == 1 and data["ok"] is False and data["error"]["reason"] == "partial_failure"
    assert data["partial"] is True and [r["endpoint"] for r in data["runtimes"]] == ["m-s-a"]


def test_down_unverified_release_is_not_ok(colab, run_cli, monkeypatch):
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1")
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 1 and data["ok"] is False and data["error"]["reason"] == "release_unverified"
    assert "dev" in runtimes._local_sessions(profile())  # it may still bill: the name stays


def test_tailscale_failure_carries_a_reason(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")
    monkeypatch.setattr(runtimes, "_exec_capture",
                        lambda *a, **k: kernel.ExecResult(0, 'GCP_RESULT {"ok": false, "backend": null}\n'))
    code, _, _, data = run_cli("tailscale", "status", "dev", json_out=True)
    assert code == 1 and data["ok"] is False and data["running"] is False
    assert data["error"]["reason"] == "tailscale_not_running"


def test_whoami_all_fails_when_rows_fail(colab, run_cli, monkeypatch):  # A24
    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: (_ for _ in ()).throw(AuthRequired(p.name)))
    code, _, _, data = run_cli("whoami", "--all", json_out=True)
    assert code == 1 and data["error"]["reason"] == "partial_failure" and len(data["profiles"]) == 2


# ---- A2: an assign leaves a trace before the POST; ps/down reconcile it --------------------------

def test_assign_is_announced_before_the_post(colab):
    api = colab["alpha"]
    seen = []
    original = api.assign
    api.assign = lambda **k: (seen.append([e["event"] for e in ledger.entries()]), original(**k))[1]
    runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    assert seen[0][-1] == "runtime.assigning"
    assert [i["event"] for i in ledger.open_items()] == ["runtime.create"]


def test_ps_reconciles_a_killed_assign(colab, run_cli):
    ledger.record("runtime.assigning", profile="alpha", name="w1", nbh="N1", shape="standard", backend="tunnel",
                  pid=2 ** 30)  # a process that is gone
    colab["alpha"].live = [listing("m-s-landed")]
    colab["alpha"].landed["N1"] = {"endpoint": "m-s-landed"}
    code, _, _, data = run_cli("ps", json_out=True)
    assert code == 0 and data["runtimes"][0]["managed"] is True
    assert events("runtime.create")[-1]["endpoint"] == "m-s-landed"
    assert not [i for i in ledger.open_items() if i["event"] == "runtime.assigning"]


def test_down_all_releases_a_reconciled_runtime(colab, run_cli):
    ledger.record("runtime.assigning", profile="alpha", nbh="N1", backend="tunnel", pid=2 ** 30)
    colab["alpha"].live = [listing("m-s-landed")]
    colab["alpha"].landed["N1"] = {"endpoint": "m-s-landed"}
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 0 and colab["alpha"].unassigned == ["m-s-landed"] and data["skippedForeign"] == []


def test_abandoned_intent_is_closed_and_a_live_one_left_alone(colab):
    old = "2020-01-01T00:00:00Z"
    ledger.record("runtime.assigning", profile="alpha", nbh="DEAD", backend="tunnel", pid=2 ** 30, at=old)
    ledger.record("runtime.assigning", profile="alpha", nbh="YOUNG", backend="tunnel", pid=2 ** 30)  # B1
    ledger.record("runtime.assigning", profile="alpha", nbh="BUSY", backend="tunnel")  # this process, just now
    asked = []
    colab["alpha"].find = lambda nbh, shape="standard": asked.append(nbh)
    runtimes.reconcile_intents(colab["alpha"], profile(), Output(quiet=True))
    assert asked == ["DEAD", "YOUNG"] and [e["nbh"] for e in events("runtime.create_failed")] == ["DEAD"]
    # Its process is gone, but Colab may still complete it: open until ASSIGN_GRACE has passed.
    assert [i["nbh"] for i in ledger.open_items()] == ["YOUNG", "BUSY"]


def test_sigterm_unwinds_like_ctrl_c():
    names = [n for n in ("SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, n)]
    before = {n: signal.getsignal(getattr(signal, n)) for n in names}
    try:
        cli._interrupt_on_termination()
        with pytest.raises(KeyboardInterrupt):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        for n, handler in before.items():
            signal.signal(getattr(signal, n), handler)


# ---- A3, A25, A8, A18, A35: up ---------------------------------------------------------------------

def test_up_wait_failure_still_names_the_runtime(colab, run_cli, monkeypatch):
    def broken(*a, **k):
        raise GcError("kernel_unreachable", "no kernel")

    monkeypatch.setattr(runtimes, "_exec_capture", broken)
    code, _, _, data = run_cli("up", "w1", "--wait", json_out=True)
    assert code == 1 and data["ok"] is False and data["endpoint"] == "m-s-new0" and data["changed"] is True
    assert data["error"]["reason"] == "kernel_unreachable" and data["error"]["details"]["assigned"] is True


def test_up_existing_name_with_another_shape_is_refused(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    session("w1", "m-s-1")
    code, _, _, data = run_cli("up", "w1", "--shape", "highmem", json_out=True)
    assert code == 1 and data["error"]["reason"] == "session_exists_different_shape"
    code, _, _, data = run_cli("up", "w1", json_out=True)  # no shape asked: the live one
    assert code == 0 and data["changed"] is False and colab["alpha"].assigned == []


def test_up_profiles_is_idempotent_across_accounts(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    session("w1", "m-s-1")
    code, _, _, data = run_cli("up", "w1", "--profiles", "b,a-pro", json_out=True)
    assert code == 0 and data["profile"] == "alpha" and data["changed"] is False
    assert colab["alpha"].assigned == colab["beta"].assigned == []


@pytest.mark.parametrize("argv", [["up", "w1", "--profiles", ","], ["up", "w1", "-p", "alpha", "--profiles", "b"]])
def test_up_profiles_usage_errors(colab, run_cli, argv):
    code, _, _, data = run_cli(*argv, json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage"


def test_up_labels_reach_the_ledger_and_ps(colab, run_cli):
    run_cli("up", "w1", "--label", "team=x", "--label", "job=7")
    code, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["labels"] == {"team": "x", "job": "7"}


# ---- A4: re-rolls never leave a nameless runtime billing ----------------------------------------

def test_reroll_stops_when_a_release_is_unverified(colab, monkeypatch):
    monkeypatch.setattr(runtimes, "_cpu_model", lambda p, n: "Intel")
    monkeypatch.setattr(runtimes, "release_tracked", lambda *a, **k: {
        "released": False, "verifiedGone": None, "error": {"reason": "release_unverified", "message": "?"}})
    with pytest.raises(GcError) as caught:
        runtimes._assign_matching(colab["alpha"], profile(), "w1", "standard",
                                  Namespace(cpu="EPYC", max_tries=3, force=False, label=[]), Output(quiet=True))
    assert caught.value.reason == "reroll_release_failed" and len(colab["alpha"].assigned) == 1
    assert caught.value.details["attempts"][0]["release"]["error"]["reason"] == "release_unverified"
    assert "w1" in runtimes._local_sessions(profile())


# ---- A7, A19: releases --------------------------------------------------------------------------------

def test_release_refuses_a_runtime_of_another_backend(colab):
    created("m-s-1", backend="tunnel")
    public = FakeApi("m-s-1", backend="public")
    result = runtimes.release_tracked(public, profile(), "m-s-1", name=None)
    assert result["error"]["reason"] == "backend_mismatch" and public.unassigned == []


def test_down_routes_through_the_creating_backend(colab, run_cli, monkeypatch):
    created("m-s-1", backend="tunnel")
    session("dev", "m-s-1")
    tunnel = FakeApi("m-s-1")
    colab["alpha"] = FakeApi("m-s-1", backend="public")
    monkeypatch.setattr(runtimes, "_api", lambda p, backend=None: tunnel if backend == "tunnel" else colab[p.name])
    code, _, _, _ = run_cli("down", "dev", json_out=True)
    assert code == 0 and tunnel.unassigned == ["m-s-1"] and colab["alpha"].unassigned == []


def test_tunnel_assign_has_no_made_up_runtime_id():
    from test_colab import FakeResponse, api_with

    api = api_with([FakeResponse(200, {"token": "x"}), FakeResponse(200, {"endpoint": "m-s-9"})])
    response, _ = api.assign()
    assert "runtimeId" not in response


def test_a_failed_unassign_of_a_verifiably_gone_runtime_is_done(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    colab["alpha"].unassign_error = GcError("network", "reset")
    session("dev", "m-s-1")
    created("m-s-1")
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and data["runtimes"][0]["warning"]["reason"] == "network"
    assert data["runtimes"][0]["alreadyGone"] is False  # the failed call may have released it: not known
    assert "dev" not in runtimes._local_sessions(profile()) and events("runtime.gone")


# ---- A9, A20, A31: the assign budget --------------------------------------------------------------

def test_budget_defaults_under_the_observed_onset():
    assert throttle.budget() == (5, timedelta(minutes=20))


def test_cap_is_checked_before_asking_colab(colab):
    api = FakeApi("m-s-1", "m-s-2", "m-s-3")
    with pytest.raises(GcError) as caught:
        runtimes.assign_tracked(api, profile(), shape="standard", name="w4", purpose="up")
    assert caught.value.reason == "too_many_assignments" and caught.value.details["local"] is True
    assert api.assigned == [] and ledger.entries() == []


def test_budget_counts_each_nbh_once_and_skips_adoptions(colab, monkeypatch):
    monkeypatch.setenv("GC_PROFILE_ASSIGN_BUDGET", "2")
    ledger.record("runtime.create", profile="alpha", endpoint="e1", key="e1", nbh="N1")
    ledger.record("runtime.create_failed", profile="alpha", nbh="N1", reason="network")  # same attempt
    ledger.record("runtime.create", profile="alpha", endpoint="e2", key="e2", purpose="adopt")
    assert throttle.state(profile())["recentAssigns"] == 1
    throttle.check(profile())


def test_assign_429_is_a_throttle():
    assert ColabApiError("POST", "https://colab.research.google.com/tun/m/assign", 429, "",
                         context="assign").reason == "throttled"
    assert ColabApiError("GET", "https://colab.research.google.com/tun/m/ccu-info", 429, "").reason == "rate_limited"


def test_assign_holds_the_profile_lock(colab, monkeypatch):
    held = []
    api = colab["alpha"]
    original = api.assign

    def assign(**kwargs):
        held.append((profile_dir("alpha") / "locks" / "assign.lock").exists())
        return original(**kwargs)

    api.assign = assign
    runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    assert held == [True]


# ---- A6: exec timeouts interrupt the cell they started ------------------------------------------

class FakeKernelClient:
    def __init__(self):
        self.interrupts = 0

    def interrupt(self, timeout=None):
        self.interrupts += 1


def fake_kernel(monkeypatch, behaviour):
    state = SimpleNamespace(url="https://u", token="T", kernel_id=None, endpoint="m-s-1", token_expires_at=None)
    store = SimpleNamespace(get=lambda name: state, add=lambda s: None, remove=lambda name: None,
                            update_if=lambda name, endpoint=None, **fields: state)
    runtimes_made = []

    class Runtime:
        started = False
        store_history = True

        def __init__(self, url, token, **kwargs):
            self.kernel_client = FakeKernelClient()
            runtimes_made.append(self)

        def execute_code(self, code, output_hook=None, timeout=None):
            return behaviour(self, code, output_hook)

        def stop(self):
            pass

    monkeypatch.setattr(kernel, "_fresh_state", lambda p, n, endpoint=None, **_: (store, state))
    monkeypatch.setattr(kernel, "_runtime_class", lambda: Runtime)
    return runtimes_made


def test_exec_timeout_interrupts_the_started_cell_and_keeps_partial_output(two_profiles, monkeypatch):
    def behaviour(runtime, code, hook):
        if code == kernel.PRELUDE:
            return []
        hook({"output_type": "stream", "name": "stdout", "text": "half way\n"})
        runtime.started = True
        raise TimeoutError("no message for 5s")

    made = fake_kernel(monkeypatch, behaviour)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "work()", timeout=5)
    assert caught.value.reason == "exec_idle_timeout" and made[0].kernel_client.interrupts == 1
    assert caught.value.details["stdout"] == "half way\n" and caught.value.details["interrupted"] is True


def test_a_queued_cell_is_never_interrupted(two_profiles, monkeypatch):
    def behaviour(runtime, code, hook):
        if code == kernel.PRELUDE:
            return []
        raise TimeoutError("queued")  # never started: the running cell is someone else's

    made = fake_kernel(monkeypatch, behaviour)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "work()", timeout=5)
    assert made[0].kernel_client.interrupts == 0 and caught.value.details["interrupted"] is False


def test_ctrl_c_interrupts_and_reports_130(two_profiles, monkeypatch):
    def behaviour(runtime, code, hook):
        if code == kernel.PRELUDE:
            return []
        runtime.started = True
        raise KeyboardInterrupt

    made = fake_kernel(monkeypatch, behaviour)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "work()")
    assert caught.value.exit_code == 130 and made[0].kernel_client.interrupts == 1


def test_busy_kernel_is_not_unreachable(two_profiles, monkeypatch):
    def behaviour(runtime, code, hook):
        raise TimeoutError("prelude queued")

    fake_kernel(monkeypatch, behaviour)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x")
    assert caught.value.reason == "kernel_busy"


def test_kernel_404_with_a_second_signal_is_runtime_gone(two_profiles, monkeypatch):
    class NotFound(Exception):
        status_code = 404

    def behaviour(runtime, code, hook):
        raise NotFound()

    fake_kernel(monkeypatch, behaviour)
    monkeypatch.setattr(kernel, "_status", lambda error: 404)
    monkeypatch.setattr(kernel, "_gone", lambda *a: True)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x")
    assert caught.value.reason == "runtime_gone"


# ---- A30: stdin only on request ------------------------------------------------------------------

def test_exec_without_code_never_waits_on_stdin(two_profiles, run_cli, monkeypatch):
    session("dev", "m-s-1")
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: pytest.fail("stdin read"), isatty=lambda: False))
    code, _, _, data = run_cli("exec", "dev", json_out=True)
    assert code == 2 and "-f -" in data["error"]["message"]


def test_exec_reads_stdin_with_f_dash_as_utf8(monkeypatch):  # B4: not the console code page
    code = "print('\u00e9')\n"
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(code.encode("utf-8")), encoding="cp1252"))
    assert runtimes._code_from(Namespace(file="-", code=[])) == code


# ---- A11, A17, A16: the keep-alive supervisor -------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def supervise(monkeypatch, *, mode="both", max_hours=2.0, executes=None, interval=20, endpoint=None):
    clock = Clock()
    monkeypatch.setattr(keepalive.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(keepalive.time, "sleep", clock.sleep)
    monkeypatch.setattr(keepalive.signal, "signal", lambda *a: None)
    calls = []

    def execute(*a, **k):
        calls.append(k)
        if executes:
            return executes()
        return kernel.ExecResult(0)

    def execute_direct(url, token, code, **k):  # K9: the no-op through the listing's proxy, no session
        calls.append({"direct": url, **k})
        if executes:
            return executes()
        return kernel.ExecResult(0)

    monkeypatch.setattr(kernel, "execute", execute)
    monkeypatch.setattr(kernel, "execute_direct", execute_direct)
    # The record keepalive.start leaves for the supervisor it spawns (round 12: it runs only for one of its own).
    if (keepalive.read_json(keepalive._state_path(profile(), "dev"), default=None) or {}).get("state")             not in keepalive.LIVE:
        keepalive._merge(profile(), "dev", state="starting", startingPid=os.getpid(),
                         startingPidStarted=keepalive.process_started(os.getpid()))
    keepalive.run(profile(), "dev", interval_minutes=interval, mode=mode, max_hours=max_hours, endpoint=endpoint)
    return keepalive.status(profile(), "dev"), calls


def test_keepalive_without_a_ping_route_switches_to_exec(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1", ping="unsupported", backend="public")
    session("dev", "m-s-1")
    state, calls = supervise(monkeypatch, max_hours=1)
    assert state["effectiveMode"] == "exec" and state["stopReason"] == "max_hours" and len(calls) == 3
    assert events("keepalive.degraded")


def test_keepalive_degrades_after_ping_failures(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1", ping="http-404")
    session("dev", "m-s-1")
    state, _ = supervise(monkeypatch, max_hours=2)
    assert state["effectiveMode"] == "exec" and "degraded" in state and state["failures"] == 0


def test_keepalive_stops_when_the_runtime_is_gone(colab, monkeypatch):
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    state, calls = supervise(monkeypatch)
    assert state["stopReason"] == "runtime_gone" and calls == [] and events("runtime.gone")
    assert "dev" not in runtimes._local_sessions(profile())  # F1: it owns the end, so it prunes too


def test_keepalive_gives_up_after_repeated_failures(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")

    def broken():
        raise GcError("kernel_unreachable", "no")

    state, _ = supervise(monkeypatch, mode="exec", executes=broken)
    assert state["stopReason"] == "too_many_failures" and state["failures"] == keepalive.MAX_FAILURES


def test_keepalive_counts_a_busy_kernel_as_alive(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")

    def busy():
        raise GcError("kernel_busy", "busy")

    state, _ = supervise(monkeypatch, mode="exec", max_hours=1, executes=busy)
    assert state["failures"] == 0 and state["stopReason"] == "max_hours"
    assert kernel.last_activity(profile(), "m-s-1") is not None  # F5: a running cell is kernel activity


def test_keepalive_stop_file_ends_it(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")

    def stop_after_first():
        keepalive._stop_path(profile(), "dev").write_text("now")
        return kernel.ExecResult(0)

    state, calls = supervise(monkeypatch, mode="exec", executes=stop_after_first)
    assert state["stopReason"] == "requested" and len(calls) == 1


def test_keepalive_ping_mode_is_refused_on_public(colab):
    cfg = Config.load()
    cfg.profiles["alpha"]["backend"] = "public"
    cfg.save("test")
    with pytest.raises(GcError) as caught:
        keepalive.start(profile(), "dev", interval_minutes=20, mode="ping", max_hours=1)
    assert caught.value.reason == "bad_keepalive"


def test_ps_flags_a_dead_supervisor(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "running", "pid": 2 ** 30}))
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepaliveDead"] is True


# ---- A16: ps pruning, orphans, repair; down --all; adopt ------------------------------------------

def test_ps_prunes_only_with_a_second_signal(colab, run_cli):
    session("one", "m-s-one")
    session("two", "m-s-two")
    colab["alpha"].live = [listing("m-s-other")]
    colab["alpha"].proxy = None
    colab["alpha"].meter = 2  # the meter counts one more than listed: something is still there
    run_cli("ps", json_out=True)
    assert set(runtimes._local_sessions(profile())) == {"one", "two"}
    colab["alpha"].meter = 1
    run_cli("ps", json_out=True)
    assert set(runtimes._local_sessions(profile())) == {"one", "two"}  # one check: not yet (round 20, V1)
    age_orphan_misses()
    run_cli("ps", json_out=True)
    assert runtimes._local_sessions(profile()) == {}


def test_ps_closes_ledger_orphans_only_when_the_meter_agrees(colab, run_cli):
    created("m-s-orphan")
    colab["alpha"].live = [listing("m-s-1")]
    colab["alpha"].meter = "down"
    run_cli("ps")
    assert any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())
    colab["alpha"].meter = None
    run_cli("ps")
    assert any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())  # one check: not yet (U6)
    age_orphan_misses()
    run_cli("ps")
    assert not any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())


def test_ps_repair_restores_a_lost_session(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    created("m-s-1", name="w1")
    code, _, _, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and data["runtimes"][0]["name"] == "w1" and "w1" in runtimes._local_sessions(profile())


def test_down_all_leaves_foreign_runtimes_unless_asked(colab, run_cli):
    colab["alpha"].live = [listing("m-s-mine"), listing("m-s-browser")]
    created("m-s-mine")
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 0 and colab["alpha"].unassigned == ["m-s-mine"] and data["skippedForeign"] == ["m-s-browser"]
    code, _, _, data = run_cli("down", "--all", "--include-foreign", json_out=True)
    assert colab["alpha"].unassigned == ["m-s-mine", "m-s-browser"]


def test_down_all_profiles_with_a_label(colab, run_cli):
    colab["alpha"].live = [listing("m-s-a1"), listing("m-s-a2")]
    colab["beta"].live = [listing("m-s-b1")]
    created("m-s-a1", labels={"job": "7"})
    created("m-s-a2", labels={"job": "8"})
    created("m-s-b1", who="beta", labels={"job": "7"})
    code, _, _, data = run_cli("down", "--all-profiles", "--label", "job=7", json_out=True)
    assert code == 0 and colab["alpha"].unassigned == ["m-s-a1"] and colab["beta"].unassigned == ["m-s-b1"]
    assert {r["profile"] for r in data["runtimes"]} == {"alpha", "beta"}


def test_down_on_an_empty_listing_the_meter_contradicts_fails(colab, run_cli):  # A10
    colab["alpha"].listing_error = GcError("listing_unverified", "meter counts 2")
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 1 and data["error"]["reason"] == "listing_unverified"


def test_adopt_one_and_all_unnamed(colab, run_cli):
    colab["alpha"].live = [listing("m-s-aaa111"), listing("m-s-bbb222"), listing("m-g-gpu", variant=1, shape=5)]
    code, _, _, data = run_cli("adopt", "m-s-aaa111", "--name", "nb", json_out=True)
    assert code == 0 and data["name"] == "nb"
    code, _, _, data = run_cli("adopt", "--all-unnamed", json_out=True)
    assert [a["endpoint"] for a in data["adopted"]] == ["m-s-bbb222"] and data["skipped"][0]["endpoint"] == "m-g-gpu"
    assert set(runtimes._local_sessions(profile())) == {"nb", data["adopted"][0]["name"]}
    assert throttle.state(profile())["recentAssigns"] == 0  # adopting assigns nothing


# ---- A13, A22, A32, A34: files -------------------------------------------------------------------------

class Streamed:
    def __init__(self, status, chunks=()):
        self.status_code = status
        self.chunks = chunks

    def iter_content(self, size):
        return iter(self.chunks)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def test_get_streams_large_files_to_disk(two_profiles, monkeypatch, tmp_path):
    state = SimpleNamespace(url="https://u", token="T")
    monkeypatch.setattr(kernel, "_fresh_state", lambda p, n, endpoint=None, **_: (None, state))
    asked = []
    monkeypatch.setattr("requests.get", lambda url, **k: (asked.append((url, k["stream"])),
                                                           Streamed(200, [b"ab", b"cd"]))[1])
    size = runtimes._download(profile(), "dev", "content/out.txt", tmp_path / "out.txt")
    assert size == 4 and (tmp_path / "out.txt").read_bytes() == b"abcd"
    assert asked == [("https://u/files/content/out.txt", True)]


def test_get_falls_back_to_the_contents_api_on_404(two_profiles, monkeypatch, tmp_path):
    state = SimpleNamespace(url="https://u", token="T")
    monkeypatch.setattr(kernel, "_fresh_state", lambda p, n, endpoint=None, **_: (None, state))
    monkeypatch.setattr("requests.get", lambda url, **k: Streamed(404))

    class Contents:
        def _request(self, method, path, params=None):
            if path.endswith("missing"):
                raise FileNotFoundError(path)
            return {"type": "file", "format": "base64", "content": "aGk="}

    monkeypatch.setattr(runtimes, "_contents", lambda p, n: Contents())
    assert runtimes._download(profile(), "dev", "content/.hidden", tmp_path / "h") == 2
    with pytest.raises(GcError) as caught:
        runtimes._download(profile(), "dev", "content/missing", tmp_path / "m")
    assert caught.value.reason == "remote_not_found"


def test_get_default_name_is_safe_on_windows(monkeypatch):
    monkeypatch.setattr(runtimes.os, "name", "nt")
    assert runtimes._local_name('a:b*c?.txt.') == "a_b_c_.txt"


def test_upload_refuses_a_file_that_shrinks(two_profiles, monkeypatch):
    monkeypatch.setattr(runtimes, "_contents", lambda p, n: SimpleNamespace(_request=lambda *a, **k: None))
    monkeypatch.setattr(runtimes, "UPLOAD_CHUNK", 4)
    with pytest.raises(GcError) as caught:
        runtimes.upload_stream(profile(), "dev", "content/x", io.BytesIO(b"abcdef"), 100)
    assert caught.value.reason == "upload_source_changed"


def test_ssh_config_write_replaces_only_its_own_block(colab, run_cli, monkeypatch, tmp_path):
    from gcprofile.config import data_dir

    session("dev", "m-s-1")
    monkeypatch.setattr(runtimes, "ssh_key", lambda p: tmp_path / "id_ed25519")
    target = data_dir() / "ssh_config"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("Host other\n    User me\n\nHost gc-alpha-dev\n    HostName old\n    User old\n")
    run_cli("ssh-config", "dev", "--write")
    text = target.read_text()
    assert "Host other\n    User me\n" in text and "HostName old" not in text and text.count("Host gc-alpha-dev") == 1


# ---- A15, A21: measurements always close what they open ---------------------------------------------

def test_lifetime_release_failure_fails_and_keeps_the_session(colab, run_cli, monkeypatch, tmp_path):
    calls = {"n": 0}

    def api(p, *a, **k):
        calls["n"] += 1
        if calls["n"] > 1:
            raise AuthRequired(p.name)  # signed out while it ran
        return colab["alpha"]

    monkeypatch.setattr("gcprofile.colab.api_for", api)
    monkeypatch.setattr("gcprofile.measure.time.sleep", lambda s: None)
    code, _, _, data = run_cli("measure", "lifetime", "--max-hours", "0.000000001", "--out", str(tmp_path),
                               json_out=True)
    assert code == 1 and data["error"]["reason"] == "auth_required" and data["released"]["error"]
    assert any(name.startswith("life") for name in runtimes._local_sessions(profile()))
    assert events("measure.finish")[-1]["ok"] is False
    assert json.loads((tmp_path / data["run"] / "manifest.json").read_text())["released"]["error"]


def test_measure_run_that_cannot_sign_in_opens_nothing(colab, run_cli, monkeypatch, tmp_path):
    colab["alpha"] = AuthRequired("alpha")
    runs = tmp_path / "runs"
    code, _, _, data = run_cli("measure", "run", "--out", str(runs), json_out=True)
    assert code == 1 and data["runs"][0]["error"]["reason"] == "auth_required"
    assert not events("measure.start") and list(runs.iterdir()) == []


# ---- A23: tailscale -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("source, closed", [("minted", True), ("file", False)])
def test_failed_leave_closes_only_ephemeral_joins(two_profiles, monkeypatch, source, closed):
    from gcprofile import tailscale

    ledger.record("tailscale.join", profile="alpha", endpoint="m-s-1", key="ts/m-s-1", hostname="h", keySource=source)
    monkeypatch.setattr(runtimes, "_exec_capture", lambda *a, **k: (_ for _ in ()).throw(GcError("kernel_lost", "x")))
    monkeypatch.setattr(tailscale, "LEAVE_RETRY_SECONDS", 0)
    assert tailscale.leave_before_release(profile(), "dev", "m-s-1", Output(quiet=True))["left"] is False
    assert bool(events("tailscale.leave")) is closed


def test_tailscale_up_deletes_the_staged_key_if_the_join_never_ran(two_profiles, monkeypatch, tmp_path, run_cli):
    monkeypatch.delenv("TS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("TS_AUTH_KEY_FILE", raising=False)
    session("dev", "m-s-1")
    key = tmp_path / "key"
    key.write_text("tskey-auth-abc123")
    deleted = []

    class Contents:
        def _request(self, method, path, **kwargs):
            if method == "DELETE":
                deleted.append(path)

    monkeypatch.setattr(runtimes, "_contents", lambda p, n: Contents())
    results = iter([kernel.ExecResult(0, 'GCP_RESULT {"ok": true, "version": "1"}\n')])

    def execute(profile_, name, code, *a, **k):
        try:
            return next(results)
        except StopIteration:
            raise GcError("kernel_lost", "went away") from None

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    code, _, _, data = run_cli("tailscale", "up", "dev", "--authkey-file", str(key), json_out=True)
    assert code == 1 and len(deleted) == 1 and deleted[0].startswith("tmp/gc_ts_")
    assert not events("tailscale.join")


# ---- A27: the official CLI's own runtimes reach the ledger --------------------------------------------

def test_colab_passthrough_ledgers_what_it_creates(colab, monkeypatch):
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    monkeypatch.setattr(upstream, "_tee", lambda p, argv, env: (session("gpu1", "m-g-1"), (0, ""))[1])
    assert cli.main(["colab", "--", "new", "-s", "gpu1"]) == 0
    entry = events("runtime.create")[-1]
    assert entry["endpoint"] == "m-g-1" and entry["purpose"] == "colab"
    monkeypatch.setattr(upstream, "_call", lambda p, argv: session("dev2", "m-s-2") or 0)
    assert cli.main(["colab", "--", "exec", "-s", "dev2", "print(1)"]) == 0  # auto-created: ledgered too
    assert events("runtime.create")[-1]["endpoint"] == "m-s-2"


def test_colab_new_honours_the_cooldown(colab, monkeypatch, capsys):
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    monkeypatch.setattr(upstream, "run_teeing_stderr", lambda *a, **k: pytest.fail("must not assign"))
    throttle.note_throttled(profile())
    assert cli.main(["--json", "colab", "--", "new"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "throttled"


# ---- A29: the ledger and the meter history stay bounded -----------------------------------------------

def test_ledger_compaction_keeps_open_items_and_recent_lines(isolated, monkeypatch):
    from gcprofile.config import ledger_path

    old = "2020-01-01T00:00:00Z"
    ledger.record("runtime.create", endpoint="e1", key="e1", at=old)
    ledger.record("runtime.release", endpoint="e1", key="e1", at=old)
    ledger.record("runtime.create", endpoint="e2", key="e2", at=old)
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    ledger.record("auth.login", profile="x")
    live = [e["event"] + ":" + e.get("endpoint", "") for e in ledger.entries()]
    assert live == ["runtime.create:e2", "auth.login:"]
    archived = ledger_path().with_name("ledger.archive.jsonl").read_text().splitlines()
    assert len(archived) == 2 and [i["endpoint"] for i in ledger.open_items()] == ["e2"]


def test_usage_history_rolls_over(isolated, monkeypatch):
    from gcprofile.config import usage_path

    ledger.usage_sample("p", {"currentBalance": 1}, source="t")
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    ledger.usage_sample("p", {"currentBalance": 2}, source="t")
    assert len(list(usage_path().parent.glob("usage-*.jsonl"))) == 1
    assert [r["balance"] for r in ledger.usage_history()] == [1, 2]  # B19: rolled-over samples still count



# ---- A12: the unproven public backend is named, not assumed ----------------------------------------

def test_doctor_warns_about_the_public_backend(colab, run_cli):
    cfg = Config.load()
    cfg.profiles["beta"]["backend"] = "auto"
    cfg.save("test")
    code, _, _, data = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in data["checks"] if c["check"] == "backend beta")
    assert check["state"] == "warn" and "unverified" in check["detail"]
    assert not any(c["check"] == "backend alpha" for c in data["checks"])


def test_get_maps_an_unwritable_local_path(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")

    def refuse(*a, **k):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(runtimes, "_download", refuse)
    code, _, _, data = run_cli("get", "dev", "x.txt", json_out=True)
    assert code == 2 and data["error"]["reason"] == "local_write_failed"


def test_concurrency_holds_until_refused_then_releases_all(colab, run_cli, tmp_path, monkeypatch):
    api = colab["alpha"]
    original = api.assign

    def capped(**kwargs):
        if len(api.live) >= 3:
            raise GcError("too_many_assignments", "412")
        return original(**kwargs)

    api.assign = capped
    code, _, _, data = run_cli("measure", "concurrency", "--out", str(tmp_path / "runs"), json_out=True)
    assert code == 0 and data["maxHeld"] == 3 and data["limitReached"] is True
    assert sorted(api.unassigned) == sorted(api.assigned) and api.live == []
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)  # the signals disagree
    code, _, _, data = run_cli("measure", "concurrency", "--max", "1", "--out", str(tmp_path / "runs2"), json_out=True)
    assert code == 1 and data["error"]["reason"] == "release_unverified" and data["releaseFailures"] == 1


# ==== audit round 2 (B1 = round 2, finding 1) ===========================================================

def failing_assign(api, error, *, posted=True):
    def assign(**kwargs):
        api.assign_posted = posted
        raise error
    api.assign = assign


# ---- B1, B14, B15: an assign's intent closes only when its outcome is known ----------------------------

@pytest.mark.parametrize("error", [GcError("network", "connection reset"), KeyboardInterrupt(),
                                   ColabApiError("POST", "https://x/tun/m/assign", 502, "", context="assign")])
def test_unknown_outcome_assign_keeps_its_intent_open(colab, error):
    api = colab["alpha"]
    failing_assign(api, error)
    with pytest.raises(type(error)) as caught:
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    assert not events("runtime.create_failed")
    assert [i["event"] for i in ledger.open_items()] == ["runtime.assigning"]
    if isinstance(error, GcError):
        assert caught.value.details["assignOutcome"] == "unknown"
    assert throttle.state(profile())["recentAssigns"] == 1  # it may have reached Colab: it counts


def test_unknown_outcome_assign_is_recorded_when_it_lands_later(colab, run_cli):
    api = colab["alpha"]
    failing_assign(api, GcError("network", "reset"))
    with pytest.raises(GcError):
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    nbh = ledger.open_items()[0]["nbh"]
    api.live, api.landed[nbh] = [listing("m-s-late")], {"endpoint": "m-s-late"}  # Colab finished it after all
    intent = {k: v for k, v in ledger.open_items()[0].items() if k not in ("event", "at")}
    ledger.record("runtime.assigning", **{**intent, "pid": 2 ** 30})  # as if that process had died
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 0 and api.unassigned == ["m-s-late"]


def test_refused_assign_closes_its_intent_with_the_cooldown(colab):  # B15
    api = colab["alpha"]
    failing_assign(api, ColabApiError("POST", "https://x/tun/m/assign", 503, "", context="assign"))
    with pytest.raises(GcError) as caught:
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    assert caught.value.reason == "throttled" and caught.value.details["retryAfterSeconds"] == 30 * 60
    assert events("runtime.create_failed")[-1]["reason"] == "throttled" and not ledger.open_items()


def test_assign_failing_before_its_post_is_closed_and_not_counted(colab):  # B14
    api = colab["alpha"]
    failing_assign(api, GcError("network", "preflight GET failed"), posted=False)
    api.find = lambda *a, **k: pytest.fail("nothing can have landed")
    with pytest.raises(GcError):
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    assert events("runtime.create_failed")[-1]["posted"] is False and not ledger.open_items()
    assert throttle.state(profile())["recentAssigns"] == 0


def test_tunnel_assign_says_whether_it_posted():
    from test_colab import FakeResponse, api_with

    api = api_with([FakeResponse(401, {})])
    with pytest.raises(GcError):
        api.assign()
    assert api.assign_posted is False
    api = api_with([FakeResponse(200, {"token": "x"}), FakeResponse(200, {"endpoint": "m-s-9"})])
    api.assign()
    assert api.assign_posted is True


# ---- B2: retrying `up NAME` after a killed up never makes a duplicate -----------------------------------

def test_retried_up_takes_over_the_runtime_a_killed_up_got(colab, run_cli):
    ledger.record("runtime.assigning", profile="alpha", name="w1", nbh="N1", shape="standard", backend="tunnel",
                  purpose="up", pid=2 ** 30)
    colab["alpha"].live = [listing("m-s-landed")]
    colab["alpha"].landed["N1"] = {"endpoint": "m-s-landed"}
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["changed"] is False and data["recovered"] is True
    assert data["endpoint"] == "m-s-landed" and colab["alpha"].assigned == []
    assert runtimes._local_sessions(profile())["w1"].endpoint == "m-s-landed"


def test_retried_up_takes_over_a_recorded_runtime_without_a_session(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    created("m-s-1", name="w1", nbh="N1")  # killed between the ledger and the session file
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["recovered"] is True and colab["alpha"].assigned == []


def test_retried_up_assigns_once_the_killed_ones_grace_has_passed(colab, run_cli):
    ledger.record("runtime.assigning", profile="alpha", name="w1", nbh="N1", backend="tunnel", pid=2 ** 30,
                  at="2020-01-01T00:00:00Z")
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["changed"] is True and colab["alpha"].assigned == ["m-s-new0"]
    assert events("runtime.create_failed")[-1]["reason"] == "abandoned"


# ==== audit round 3 (C1 = round 3, finding 1) ===========================================================

# ---- C4: a retried `up NAME` never assigns while the first one's outcome is unknown ------------------------

def in_doubt(who="alpha", name="w1", nbh="N1"):
    ledger.record("runtime.assigning", profile=who, name=name, nbh=nbh, shape="standard", backend="tunnel",
                  purpose="up", pid=2 ** 30)  # its process is gone, the grace is not


def test_retried_up_refuses_while_the_first_assign_is_in_doubt(colab, run_cli, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    in_doubt()
    asked = []
    colab["alpha"].find = lambda nbh, shape="standard": asked.append(nbh)
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt" and colab["alpha"].assigned == []
    details = data["error"]["details"]
    assert len(asked) == 1 + runtimes.IN_DOUBT_POLLS and 0 < details["retryAfterSeconds"] <= 15 * 60
    assert [p["nbh"] for p in details["pendingAssigns"]] == ["N1"]
    code, _, _, data = run_cli("up", "w1", "--force", json_out=True)  # on purpose: assign anyway
    assert code == 0 and colab["alpha"].assigned == ["m-s-new0"]


def test_retried_up_takes_over_an_assign_that_lands_while_it_asks(colab, run_cli, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    in_doubt()
    answers = [None, {"endpoint": "m-s-late"}]
    colab["alpha"].live = [listing("m-s-late")]
    colab["alpha"].find = lambda nbh, shape="standard": answers.pop(0)
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["recovered"] is True and data["endpoint"] == "m-s-late"
    assert colab["alpha"].assigned == []


# ---- C2: an account that cannot be checked for NAME is left out of --profiles, not the whole up ---------------

def test_up_profiles_fails_over_past_an_account_it_cannot_check(colab, run_cli):
    created("m-s-reclaimed", name="w1", nbh="OLD")  # open until ps runs; Colab reclaimed it
    colab["alpha"] = GcError("token_revoked", "revoked")
    code, _, _, data = run_cli("up", "w1", "--profiles", "alpha,beta", json_out=True)
    assert code == 0 and data["profile"] == "beta" and colab["beta"].assigned == ["m-s-new0"]
    assert data["skippedProfiles"] == [{"profile": "alpha", "reason": "recovery_failed", "cause": "token_revoked"}]


def test_up_profiles_refuses_when_an_account_it_cannot_check_has_name_in_doubt(colab, run_cli):
    in_doubt()
    colab["alpha"] = GcError("token_revoked", "revoked")
    code, _, _, data = run_cli("up", "w1", "--profiles", "alpha,beta", json_out=True)
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt" and colab["beta"].assigned == []
    assert data["error"]["details"]["cause"]["reason"] == "token_revoked"


def test_up_profiles_with_no_account_it_can_check_fails_with_the_cause(colab, run_cli):
    created("m-s-a", name="w1", nbh="A")
    created("m-s-b", who="beta", name="w1", nbh="B")
    colab["alpha"] = colab["beta"] = GcError("unavailable", "outage")
    code, _, _, data = run_cli("up", "w1", "--profiles", "alpha,beta", json_out=True)
    assert code == 1 and data["error"]["reason"] == "unavailable"
    assert len(data["error"]["details"]["skippedProfiles"]) == 2


# ---- C5: sweeps never report success over what may still bill unseen ------------------------------------------

def test_down_all_is_partial_while_an_assign_is_in_doubt(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    created("m-s-1", name="dev")
    in_doubt()
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 1 and data["error"]["reason"] == "partial_failure" and colab["alpha"].unassigned == ["m-s-1"]
    assert [p["nbh"] for p in data["pendingAssigns"]] == ["N1"]
    code, _, _, data = run_cli("down", "--all", json_out=True)  # nothing left to release but the doubt
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt"
    code, _, _, data = run_cli("ps", json_out=True)  # ps lists it, and that is not a failure
    assert code == 0 and data["pendingAssigns"][0]["name"] == "w1"
    code, _, err, _ = run_cli("ps")
    assert "may still land" in err


def test_sweeps_fail_over_a_skipped_profile_with_open_runtimes(colab, run_cli):
    SecretStore(profile_dir("beta")).delete("token")
    created("m-s-b", who="beta", name="w1")
    for argv in (["down", "--all-profiles"], ["ps", "--all"]):
        code, _, _, data = run_cli(*argv, json_out=True)
        assert code == 1 and data["problems"][-1]["error"]["reason"] == "not_signed_in", argv
        assert data["skippedProfiles"] == [{"profile": "beta", "reason": "not_signed_in", "openRuntimes": 1}]
    code, _, _, data = run_cli("usage", "--all", json_out=True)  # not a runtime sweep: flagged only
    assert data["skippedProfiles"][0]["openRuntimes"] == 1


# ---- C6: a --cpu re-roll blames the budget only when it is the budget ------------------------------------------

def test_cpu_reroll_cut_short_by_a_revoked_grant_says_so(colab, run_cli, monkeypatch):
    monkeypatch.setattr(runtimes, "_cpu_model", lambda p, n: "Intel")
    api = colab["alpha"]
    original = api.assign

    def assign(**kwargs):
        if api.assigned:
            raise GcError("token_revoked", "revoked")
        return original(**kwargs)

    api.assign = assign
    code, _, _, data = run_cli("up", "w1", "--cpu", "EPYC", "--profiles", "a-pro,b", json_out=True)
    assert code == 1 and data["error"]["reason"] == "token_revoked" and colab["beta"].assigned == []
    assert len(data["error"]["details"]["attempts"]) == 1 and "budgetLimited" not in data["error"]["details"]


# ---- C7, C8 -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("source", ["-", "file"])
def test_exec_code_with_a_bom_loses_it(monkeypatch, tmp_path, source):  # what Windows PowerShell 5.1 writes
    code = "print('\u00e9')\n"
    raw = b"\xef\xbb\xbf" + code.encode("utf-8")
    if source == "-":
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))
    else:
        source = tmp_path / "cell.py"
        source.write_bytes(raw)
    assert runtimes._code_from(Namespace(file=str(source), code=[])) == code


def test_ps_all_names_the_profile_to_resume(colab, run_cli):
    colab["beta"].live = [listing("m-s-1")]
    session("dev", "m-s-1", who="beta")
    keepalive._state_path(profile("beta"), "dev").write_text(json.dumps({"state": "running", "pid": 2 ** 30}))
    _, _, err, _ = run_cli("ps", "--all")
    assert "gc_profile -p beta keepalive resume" in err and "-p alpha" not in err


# ---- B3: sweeps name the profiles they skip, and fail when they reach none --------------------------------

@pytest.mark.parametrize("argv", [["ps", "--all"], ["down", "--all-profiles"], ["usage", "--all"],
                                  ["whoami", "--all"]])
def test_sweeps_fail_when_no_profile_is_signed_in(two_profiles, run_cli, argv):
    code, _, _, data = run_cli(*argv, json_out=True)
    assert code == 1 and data["error"]["reason"] == "no_signed_in_profiles"
    assert {s["profile"] for s in data["error"]["details"]["skippedProfiles"]} == {"alpha", "beta"}


def test_sweeps_name_the_profiles_they_skip(colab, run_cli):
    SecretStore(profile_dir("beta")).delete("token")
    for argv in (["ps", "--all"], ["down", "--all-profiles"]):
        code, _, _, data = run_cli(*argv, json_out=True)
        assert code == 0 and data["skippedProfiles"] == [{"profile": "beta", "reason": "not_signed_in"}]


# ---- B5: a keep-alive that gave up is visible and resumable ------------------------------------------------

def test_a_keepalive_that_gave_up_is_flagged_and_resumed(colab, run_cli, monkeypatch):
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "stopped", "stopReason": "too_many_failures", "intervalMinutes": 15, "mode": "exec", "maxHours": 5}))
    _, _, _, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    assert row["keepaliveStopped"] is True and row["keepaliveStopReason"] == "too_many_failures"
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "keepalive alpha/dev" and c["state"] == "warn" for c in data["checks"])
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append((name, k)) or {"name": name})
    run_cli("keepalive", "resume", json_out=True)
    assert started == [("dev", {"interval_minutes": 15.0, "mode": "exec", "max_hours": 5.0, "experiment": None,
                                "deadline_at": None, "release_at_end": False, "drive_token": False})]
    # (a file from before deadlines: its own max hours; from before round 28: no release at end, no Drive token)


def test_a_keepalive_stopped_on_purpose_is_not_flagged(colab, run_cli, monkeypatch):
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "stopped", "stopReason": "max_hours"}))
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepaliveStopped"] is False
    monkeypatch.setattr(keepalive, "start", lambda *a, **k: pytest.fail("nothing to resume"))
    run_cli("keepalive", "resume", json_out=True)


def test_ps_prune_records_why_the_keepalive_stopped(colab, run_cli):  # B19
    session("dev", "m-s-1")
    colab["alpha"].proxy = False  # the runtime's own proxy says it is gone
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "running", "pid": 2 ** 30}))
    run_cli("ps", json_out=True)
    assert events("keepalive.stop")[-1]["reason"] == "runtime_gone"


# ---- B6: a release is verified through a briefly unverifiable listing ---------------------------------------

def test_verify_gone_retries_an_unverified_listing(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    api = FakeApi()
    answers = [GcError("listing_unverified", "the meter lags"), None]

    def assignments():
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return []

    api.assignments = assignments
    assert runtimes.verify_gone(api, endpoint="m-s-1", released=True) is True


# ---- B8: --cpu re-rolls stay inside the assign budget and never fail over -----------------------------------

def test_cpu_reroll_stops_at_the_assign_budget(colab, monkeypatch):
    monkeypatch.setenv("GC_PROFILE_ASSIGN_BUDGET", "3")
    created("m-s-old", nbh="OLD")  # one assign already made in the window
    monkeypatch.setattr(runtimes, "_cpu_model", lambda p, n: "Intel")
    with pytest.raises(GcError) as caught:
        runtimes._assign_matching(colab["alpha"], profile(), "w1", "standard",
                                  Namespace(cpu="EPYC", max_tries=5, force=False, label=[]), Output(quiet=True))
    assert caught.value.reason == "cpu_not_matched" and caught.value.details["budgetLimited"] is True
    assert len(colab["alpha"].assigned) == 2 and len(caught.value.details["attempts"]) == 2


def test_cpu_reroll_refused_midway_does_not_fail_over(colab, run_cli, monkeypatch):
    monkeypatch.setattr(runtimes, "_cpu_model", lambda p, n: "Intel")
    api = colab["alpha"]
    original = api.assign

    def assign(**kwargs):
        if api.assigned:
            api.assign_posted = True
            raise ColabApiError("POST", "https://x/tun/m/assign", 503, "", context="assign")
        return original(**kwargs)

    api.assign = assign
    code, _, _, data = run_cli("up", "w1", "--cpu", "EPYC", "--profiles", "a-pro,b", json_out=True)
    assert code == 1 and data["error"]["reason"] == "cpu_not_matched"
    assert data["error"]["details"]["cause"]["reason"] == "throttled" and colab["beta"].assigned == []


# ---- B9: an interrupted cell kills the command it started ----------------------------------------------------

class FakeChild:
    pid = 4242

    def __init__(self, argv, **kwargs):
        assert kwargs["start_new_session"] is True
        chunks = [b"out\n"]
        self.stdout = SimpleNamespace(read1=lambda n: chunks.pop(0) if chunks else b"")
        self.stderr = SimpleNamespace(read1=lambda n: b"")
        self.returncode = None  # running until waited for

    def poll(self):
        return self.returncode

    def wait(self):
        self.returncode = 0
        return 0


@pytest.mark.parametrize("make_code", [lambda: runtimes._shell_wrapper("sleep 100"),
                                       lambda: __import__("gcprofile.measure").measure._run_code("probe.py", [])])
def test_an_interrupted_cell_kills_its_child_group(monkeypatch, make_code):
    child = FakeChild
    import os
    import subprocess
    import sys

    killed = []
    monkeypatch.setattr(subprocess, "Popen", child)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append(pid), raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)

    class Console:
        def __init__(self, interrupt):
            self.interrupt = interrupt

        def write(self, text):
            if text and self.interrupt:
                raise KeyboardInterrupt  # what the kernel raises in the cell on an interrupt

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stdout", Console(interrupt=False))
    exec(compile(make_code(), "<cell>", "exec"), {})
    assert killed == []  # a command that finishes keeps its background jobs
    monkeypatch.setattr(sys, "stdout", Console(interrupt=True))
    with pytest.raises(KeyboardInterrupt):
        exec(compile(make_code(), "<cell>", "exec"), {})
    assert killed == [4242]


def test_a_cell_ends_when_its_child_exits_not_when_a_background_job_lets_go(monkeypatch):  # C1
    """For real: the child leaves a grandchild that holds its stdout and stderr (`server &`)."""
    import sys
    import time

    lingering = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                 "'import sys, time; time.sleep(1.5); print(\"late\", flush=True); time.sleep(20)'], "
                 "stdout=sys.stdout, stderr=sys.stderr); print('started', flush=True); sys.exit(3)")
    code = runtimes.child_cell([sys.executable, "-c", lingering], epilogue="if _rc:\n    raise SystemExit(_rc)\n")
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    t0 = time.monotonic()
    with pytest.raises(SystemExit) as caught:
        exec(compile(code, "<cell>", "exec"), {})
    assert caught.value.code == 3 and time.monotonic() - t0 < 10
    assert stdout.getvalue().split() == ["started"]
    time.sleep(2)  # the job writes on after the cell: read and dropped, never blocked or queued for the next cell
    assert stdout.getvalue().split() == ["started"]


# ---- B10, B12: what reaches stdout ------------------------------------------------------------------------------

def test_stdout_keeps_lf_newlines(two_profiles, monkeypatch):
    import sys

    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="utf-8", newline=None)  # translates \n to os.linesep
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="utf-8"))
    assert cli.main(["version", "--json"]) == 0
    stdout.flush()
    assert b"\n" in raw.getvalue() and b"\r\n" not in raw.getvalue()


def test_proxy_errors_are_text_on_stderr_even_with_json_env(colab, run_cli, monkeypatch):
    monkeypatch.setenv("GC_PROFILE_JSON", "1")
    code, out, err, _ = run_cli("proxy", "gone")
    assert code == 1 and out == "" and "No runtime 'gone'" in err and not err.lstrip().startswith("{")


# ---- B13, B17: measurement runs ---------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [["measure", "concurrency"], ["measure", "lifetime"]])
def test_experiments_that_cannot_sign_in_open_nothing(colab, run_cli, tmp_path, argv):
    colab["alpha"] = AuthRequired("alpha")
    runs = tmp_path / "runs"
    code, _, _, data = run_cli(*argv, "--out", str(runs), json_out=True)
    assert code == 1 and data["error"]["reason"] == "auth_required"
    assert not events("measure.start") and list(runs.iterdir()) == []


def test_run_ids_are_unique_within_one_second(tmp_path, monkeypatch):
    from gcprofile import measure

    monkeypatch.setattr(measure, "stamp", lambda: "20260101T000000Z")
    first, second = measure._new_run_dir(tmp_path, "alpha-standard-1"), measure._new_run_dir(tmp_path, "alpha-standard-1")
    assert first[0] != second[0] and first[1].is_dir() and second[1].is_dir()


def test_a_crashing_run_does_not_lose_the_others(colab, run_cli, monkeypatch, tmp_path):
    from gcprofile import measure

    monkeypatch.setattr(measure, "_exec", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    code, _, _, data = run_cli("measure", "run", "--count", "2", "--out", str(tmp_path), json_out=True)
    assert code == 1 and [r["error"]["reason"] for r in data["runs"]] == ["internal", "internal"]
    assert len(colab["alpha"].unassigned) == 2 and colab["alpha"].live == []  # both released
    assert len(events("measure.finish")) == 2


# ---- B16: `colab new` goes through the assign safety net ---------------------------------------------------------

def test_colab_new_holds_the_lock_and_honours_a_throttle(colab, monkeypatch):
    import filelock

    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    seen = {}

    def run(p, argv, env=None, guard=None):
        try:
            filelock.FileLock(str(profile_dir("alpha") / "locks" / "assign.lock"), timeout=0).acquire()
            seen["locked"] = False
        except filelock.Timeout:
            seen["locked"] = True
        seen["env"] = env
        return 1, "[colab] Backend returned HTTP 503 while allocating a CPU runtime.\n"

    monkeypatch.setattr(upstream, "run_teeing_stderr", run)
    assert cli.main(["colab", "--", "new"]) == 1
    assert seen == {"locked": True, "env": {"COLAB_CLI_ASSIGN_RETRIES": "0"}}
    assert throttle.state(profile())["cooldownUntil"] and throttle.state(profile())["recentAssigns"] == 1
    assert events("runtime.create_failed")[-1]["reason"] == "throttled"


# ==== audit round 4 (D1 = round 4, finding 1) ===========================================================

# ---- D1: a cell slower than its child still gets every line ---------------------------------------------------

class SlowConsole:
    """A cell's stdout as the kernel has it: every flush is a round trip."""

    def __init__(self, delay):
        self.delay, self.parts = delay, []

    def write(self, text):
        self.parts.append(text)

    def flush(self):
        import time

        time.sleep(self.delay)

    def lines(self):
        return "".join(self.parts).split()


def test_a_chatty_childs_last_line_reaches_a_slow_cell(monkeypatch):  # D1
    import sys

    lines = 50000
    code = runtimes.child_cell([sys.executable, "-u", "-c", f"for i in range(1, {lines + 1}): print(i)"],
                               epilogue="assert _rc == 0\n")
    console = SlowConsole(0.001)
    monkeypatch.setattr(sys, "stdout", console)
    exec(compile(code, "<cell>", "exec"), {})
    assert console.lines()[-1] == str(lines) and len(console.lines()) == lines


def test_a_background_job_that_keeps_writing_ends_the_cell_at_the_cap(monkeypatch, tmp_path):  # D1
    import sys
    import time

    job = tmp_path / "job.py"
    job.write_text("import time\nfor _ in range(120):\n    print('tick', flush=True)\n    time.sleep(0.05)\n")
    child = tmp_path / "child.py"
    child.write_text(f"import subprocess, sys\nsubprocess.Popen([sys.executable, {str(job)!r}], stdout=sys.stdout)\n"
                     "print('started', flush=True)\n")
    monkeypatch.setattr(runtimes, "DRAIN_MAX_SECONDS", 2.0)
    code = runtimes.child_cell([sys.executable, str(child)])
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    t0 = time.monotonic()
    exec(compile(code, "<cell>", "exec"), {})
    assert 2.0 <= time.monotonic() - t0 < 5.0  # never quiet for DRAIN_SECONDS: the cap ends it
    words = stdout.getvalue().split()
    assert words[0] == "started" and set(words[1:]) == {"tick"}


# ---- D3: an intent nothing can settle does not stay open forever ----------------------------------------------

def ago(minutes):
    from datetime import datetime, timezone

    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


DISABLED = {"error": {"code": 403, "status": "PERMISSION_DENIED", "details": [
    {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}]}}


def forbidden(method="GET"):
    return ColabApiError(method, "https://colaboratory.googleapis.com/v1/runtimes", 403, json.dumps(DISABLED),
                         context="assign" if method == "POST" else "")


def test_a_refused_create_closes_its_intent_even_when_find_fails(colab):  # D3
    api = colab["alpha"]

    def assign(**kwargs):
        api.assign_posted = api.assign_refused = True
        raise forbidden("POST")

    def find(nbh, shape="standard"):
        raise forbidden()

    api.assign, api.find = assign, find
    with pytest.raises(GcError) as caught:
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up")
    assert caught.value.reason == "public_api_disabled" and "assignOutcome" not in caught.value.details
    assert events("runtime.create_failed")[-1]["reason"] == "public_api_disabled" and not ledger.open_items()


def test_apis_say_when_their_only_allocating_request_was_refused(monkeypatch):  # D3
    from test_colab import FakeResponse, api_with
    from test_robustness import public_with

    from gcprofile import colab as colab_module

    monkeypatch.setattr(colab_module.time, "sleep", lambda s: None)
    cases = [
        (public_with([FakeResponse(403, DISABLED)]), True),  # the POST itself: nothing was created
        (public_with([FakeResponse(200, {"name": "operations/op", "done": False}), FakeResponse(403, DISABLED)]),
         False),  # the operation it started cannot be polled: it may still finish
        (api_with([FakeResponse(200, {"token": "x"}), FakeResponse(412, {})]), True),
        # a POST of unknown outcome came first: refusing the second one settles nothing
        (api_with([FakeResponse(200, {"token": "x"}), FakeResponse(502, ""), FakeResponse(200, {"token": "y"}),
                   FakeResponse(200, {"token": "z"}), FakeResponse(412, {})]), False),
    ]
    for api, refused in cases:
        with pytest.raises(GcError):
            api.assign()
        assert api.assign_refused is refused


@pytest.fixture
def backends(colab, monkeypatch):
    """alpha has a tunnel and a public backend; each intent must be asked about through its own."""
    apis = {"tunnel": colab["alpha"], "public": FakeApi(backend="public")}
    monkeypatch.setattr(runtimes, "_api", lambda p, backend=None, **k: apis[backend or "tunnel"])
    return apis


def failing_find(error):
    def find(nbh, shape="standard"):
        raise error
    return find


def test_an_intent_colab_cannot_be_asked_about_is_closed_in_time(backends):  # D3
    backends["public"].find = failing_find(forbidden())
    backends["tunnel"].find = failing_find(GcError("unavailable", "outage"))
    dead = {"profile": "alpha", "pid": 2 ** 30, "shape": "standard"}
    ledger.record("runtime.assigning", **dead, nbh="PUB", backend="public", at=ago(20))  # refused outright
    ledger.record("runtime.assigning", **dead, nbh="PUB-YOUNG", backend="public", at=ago(5))
    ledger.record("runtime.assigning", **dead, nbh="OUTAGE", backend="tunnel", at=ago(20))
    ledger.record("runtime.assigning", **dead, nbh="OUTAGE-OLD", backend="tunnel", at=ago(50))
    runtimes.reconcile_intents(backends["tunnel"], profile(), Output(quiet=True))
    closed = {e["nbh"]: e for e in events("runtime.create_failed")}
    assert sorted(closed) == ["OUTAGE-OLD", "PUB"] and closed["PUB"]["cause"] == "public_api_disabled"
    pending = {p["nbh"]: p for p in runtimes._pending_assigns("alpha")}
    assert sorted(pending) == ["OUTAGE", "PUB-YOUNG"]
    assert 24 * 60 <= pending["OUTAGE"]["settlesInSeconds"] <= 25 * 60  # INTENT_MAX, not "retry in 60s" forever


def test_an_intent_of_another_backend_no_longer_blocks_sweeps_or_its_name(backends, run_cli):  # D3
    """The live case: an up on the public backend got 403 SERVICE_DISABLED, then the profile went back to tunnel."""
    backends["public"].find = failing_find(forbidden())
    ledger.record("runtime.assigning", profile="alpha", name="w1", nbh="PUB", shape="standard", backend="public",
                  pid=2 ** 30, at=ago(16))
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 0 and data["pendingAssigns"] == [] and not ledger.open_items()
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["changed"] is True


# ---- D4: a sweep fails only over assigns it would release ------------------------------------------------------

def test_a_sweep_does_not_fail_over_an_assign_another_process_is_making(colab, run_cli):  # D4
    ledger.record("runtime.assigning", profile="alpha", name="devbox", nbh="BUSY", shape="standard",
                  backend="tunnel")  # this (live) process, just now
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 0 and [(p["nbh"], p["inProgress"]) for p in data["pendingAssigns"]] == [("BUSY", True)]
    code, _, err, _ = run_cli("down", "--all")
    assert code == 0 and "in progress" in err


def test_a_labelled_sweep_fails_only_over_assigns_with_its_labels(colab, run_cli):  # D4
    ledger.record("runtime.assigning", profile="alpha", name="other", nbh="N1", shape="standard", backend="tunnel",
                  pid=2 ** 30, labels={"pool": "build"})
    code, _, _, data = run_cli("down", "--all", "--label", "pool=ephemeral", json_out=True)
    assert code == 0 and data["pendingAssigns"] == []
    ledger.record("runtime.assigning", profile="alpha", name="mine", nbh="N2", shape="standard", backend="tunnel",
                  pid=2 ** 30, labels={"pool": "ephemeral", "team": "x"})
    code, _, _, data = run_cli("down", "--all", "--label", "pool=ephemeral", json_out=True)
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt"
    assert [p["nbh"] for p in data["pendingAssigns"]] == ["N2"]


# ---- E2: only the API knows whether nothing can land under a failed assign ------------------------------------

def test_a_refusal_after_an_attempt_of_unknown_outcome_leaves_the_intent_open(two_profiles, monkeypatch):  # E2
    """Attempt 1 is a 502 (may still land under the nbh), attempt 2 is refused: the outcome stays unknown."""
    from test_colab import FakeResponse, api_with

    from gcprofile import colab as colab_module

    monkeypatch.setattr(colab_module.time, "sleep", lambda s: None)
    api = api_with([FakeResponse(200, {"token": "x"}), FakeResponse(502, ""), FakeResponse(200, {"token": "y"}),
                    FakeResponse(200, {"token": "z"}), FakeResponse(412, {}), FakeResponse(200, {"token": "w"})])
    with pytest.raises(GcError) as caught:
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up", force=True)
    assert caught.value.reason == "too_many_assignments" and caught.value.details["assignOutcome"] == "unknown"
    assert not events("runtime.create_failed") and [i["event"] for i in ledger.open_items()] == ["runtime.assigning"]


@pytest.mark.parametrize("status, closed", [(408, False), (409, False), (403, True)])
def test_a_stand_in_api_closes_an_intent_only_on_a_real_refusal(colab, status, closed):  # E2
    """409 says the assign was carried out, 408 that its outcome is unknown: neither closes the intent."""
    api = colab["alpha"]

    def assign(**kwargs):
        raise ColabApiError("POST", "https://colab.research.google.com/tun/m/assign", status, "{}", context="assign")

    api.assign = assign
    with pytest.raises(GcError):
        runtimes.assign_tracked(api, profile(), shape="standard", name="w1", purpose="up", force=True)
    assert bool(events("runtime.create_failed")) is closed and bool(ledger.open_items()) is not closed


# ---- E3: down NAME of a runtime the ledger already saw go is done, not an error ------------------------------

def test_down_of_a_runtime_already_pruned_succeeds(colab, run_cli):  # E3
    created("m-s-1", name="dev", at=ago(200))
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1",
                  note="confirmed gone at ps")
    for target in ("dev", "m-s-1"):
        code, _, _, data = run_cli("down", target, json_out=True)
        assert code == 0 and data["runtimes"] == [{"profile": "alpha", "name": "dev", "endpoint": "m-s-1",
                                                   "released": False, "verifiedGone": True, "alreadyGone": True,
                                                   "error": None}]
    assert colab["alpha"].unassigned == []
    code, _, _, data = run_cli("down", "never", json_out=True)  # never known: still an error
    assert code == 1 and data["error"]["reason"] == "session_not_found"


def test_down_of_a_name_reused_since_it_went_is_not_settled_by_the_old_record(colab, run_cli):  # E3
    created("m-s-1", name="dev")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    ledger.record("runtime.assigning", profile="alpha", name="dev", nbh="N1", shape="standard", backend="tunnel")
    code, _, _, data = run_cli("down", "dev", json_out=True)
    # Not settled by the old gone record, and not "never heard of it" either (round 28, dogfood): the assign of
    # the reused name may still land and bill.
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt"
    colab["alpha"].live = [listing("m-s-2")]  # a live runtime is released as usual
    session("dev", "m-s-2")
    created("m-s-2", name="dev")
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and data["runtimes"][0]["alreadyGone"] is False and colab["alpha"].unassigned == ["m-s-2"]


# ---- V2, E1: up and ps say when a runtime was assigned and when Colab is expected to reclaim it ---------------

def test_up_reports_when_the_runtime_was_assigned(colab, run_cli):  # V2
    from gcprofile.ledger import parse_at

    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["changed"] is True and data["createdAt"] == events("runtime.create")[-1]["at"]
    assert data["ageMinutes"] < 1
    assert parse_at(data["expectedReclaimAt"]) - parse_at(data["createdAt"]) == runtimes.IDLE_RECLAIM
    session("w2", "m-s-old")
    colab["alpha"].live.append(listing("m-s-old"))
    at = ago(100)
    created("m-s-old", name="w2", at=at)
    code, _, _, data = run_cli("up", "w2", json_out=True)  # a repeat: the original time, not now
    assert code == 0 and data["changed"] is False and data["createdAt"] == at
    assert 99 <= data["ageMinutes"] <= 101


def test_ps_shows_the_expected_reclaim_time(colab, run_cli):  # E1
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1", name="dev", at=ago(150))
    code, _, _, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and 149 <= row["ageMinutes"] <= 151 and row["expectedReclaimAt"] > row["createdAt"]
    code, out, _, _ = run_cli("ps")
    assert "RECLAIM" in out and ("~0h24m" in out or "~0h25m" in out)  # 175 min after the assignment


# ---- V3: tailscale on the runtime uses tailscale(1)'s default socket -----------------------------------------

def test_the_guest_finds_the_tailscaled_socket_new_or_legacy(tmp_path):  # V3
    from gcprofile import tailscale

    default, legacy = tmp_path / "default.sock", tmp_path / "legacy.sock"

    def pick():
        scope = {"os": __import__("os")}
        exec(tailscale.guest_socket(str(default), str(legacy)), scope)
        return scope["sock"]

    assert pick() == str(default)  # nothing runs yet: start it on the default socket
    legacy.touch()
    assert pick() == str(legacy)  # joined by an earlier version: keep using its daemon
    default.touch()
    assert pick() == str(default)
    for code in (tailscale.guest_up_code("/tmp/k", "h", True), tailscale.GUEST_DOWN, tailscale.GUEST_STATUS):
        compile(code, "guest", "exec")
        assert tailscale.guest_socket() in code
    up = tailscale.guest_up_code("/tmp/k", "h", True)
    assert "'/usr/local/bin/tailscale'" in up and repr(tailscale.LEGACY_SOCKET) in up
    assert tailscale.SOCKET == "/var/run/tailscale/tailscaled.sock"


def test_kernel_activity_moves_the_expected_reclaim_time(colab, run_cli, monkeypatch):  # E1
    """Colab reclaims a runtime ~3 h after its kernel last ran something; ping traffic does not count."""
    from gcprofile.ledger import parse_at

    fake_kernel(monkeypatch, lambda runtime, code, hook: (_ for _ in ()).throw(TimeoutError("queued")))
    with pytest.raises(GcError):
        kernel.execute(profile(), "dev", "x")  # never ran on the kernel: not activity
    assert kernel.last_activity(profile(), "m-s-1") is None
    fake_kernel(monkeypatch, lambda runtime, code, hook: [])
    kernel.execute(profile(), "dev", "x")
    assert kernel.last_activity(profile(), "m-s-1") is not None

    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1", name="dev", at=ago(150))
    code, _, _, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    assert row["lastKernelActivityAt"] == kernel.last_activity(profile(), "m-s-1")
    assert parse_at(row["expectedReclaimAt"]) - parse_at(row["lastKernelActivityAt"]) == runtimes.IDLE_RECLAIM
    assert kernel.last_activity(profile(), "../x") is None  # never a path outside the profile


# ---- round 6 ---------------------------------------------------------------------------------------------

def test_down_of_a_runtime_colab_reclaimed_unnoticed_is_already_gone(colab, run_cli, monkeypatch):  # F1, G7, G9
    session("dev", "m-s-1")  # still a local session: nothing pruned it, Colab no longer lists it
    created("m-s-1", name="dev")
    kernel.note_activity(profile(), "m-s-1")
    colab["alpha"].proxy = False
    monkeypatch.setattr(colab["alpha"], "unassign", lambda endpoint, runtime_id=None: None)  # the route's 404
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and (row["released"], row["verifiedGone"], row["alreadyGone"]) == (False, True, True)
    assert "dev" not in runtimes._local_sessions(profile())
    assert kernel.last_activity(profile(), "m-s-1") is None  # G7: its activity file went with it


def test_down_after_the_keepalive_saw_it_go_is_already_gone(colab, run_cli, monkeypatch, capsys):  # F1
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    supervise(monkeypatch)
    capsys.readouterr()  # the supervisor's log lines
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and data["runtimes"][0]["alreadyGone"] is True and colab["alpha"].unassigned == []


def test_ps_leaves_a_vanished_runtime_to_its_live_owner(colab, run_cli):  # G5
    colab["alpha"].proxy = False  # both runtimes are verifiably gone
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "running", "pid": os.getpid()}))
    ledger.record("measure.start", profile="alpha", run="R1", key="R1", kind="lifetime")
    session("life1", "m-s-2")
    created("m-s-2", name="life1", run="R1", purpose="lifetime")  # recorded by this (live) process
    created("m-s-3", name="life2", run="R1", purpose="lifetime")  # its session already gone
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and set(runtimes._local_sessions(profile())) == {"dev", "life1"}
    assert not events("runtime.gone") and not events("keepalive.stop")
    assert "its keep-alive" in err and "lifetime run R1" in err
    ledger.record("measure.finish", profile="alpha", run="R1", key="R1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "stopped"}))
    run_cli("ps", json_out=True)  # the owners are done: ps settles what is left
    assert runtimes._local_sessions(profile()) == {}
    age_orphan_misses()  # m-s-3 has no session: closed by a second check (U6)
    run_cli("ps", json_out=True)
    assert {e["endpoint"] for e in events("runtime.gone")} == {"m-s-1", "m-s-2", "m-s-3"}


def test_ps_no_prune_changes_nothing(colab, run_cli):  # G5
    colab["alpha"].proxy = False
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    created("m-s-orphan")
    ledger.record("runtime.assigning", profile="alpha", name="w", nbh="N1", shape="standard", backend="tunnel",
                  at=ago(60), pid=2 ** 30)
    colab["alpha"].landed["N1"] = listing("m-s-landed").response()
    before = ledger.entries()
    code, _, _, data = run_cli("ps", "--no-prune", json_out=True)
    assert code == 0 and ledger.entries() == before and "dev" in runtimes._local_sessions(profile())
    assert [p["nbh"] for p in data["pendingAssigns"]] == ["N1"]
    code, _, _, data = run_cli("ps", "--no-prune", "--repair", json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage"


def test_a_ping_only_keepalive_is_flagged_wherever_it_shows(colab, run_cli, monkeypatch):  # F2
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "mode": "ping", "intervalMinutes": 20}))
    code, _, err, data = run_cli("keepalive", "start", "dev", json_out=True)  # asks for exec, gets what runs
    assert code == 0 and data["changed"] is False and data["mode"] == "ping"
    assert "already has a keep-alive (ping, every 20 min)" in err and "only pings" in err
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepaliveIneffective"] is True
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "keepalive alpha/dev" and "ping mode" in c["detail"] for c in data["checks"])
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "dead", "mode": "ping"}))
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: {"name": name, "state": "running", **k})
    code, _, err, _ = run_cli("keepalive", "resume", json_out=True)
    assert code == 0 and "'dev': its keep-alive only pings" in err


def test_keepalive_intervals_stay_well_below_the_idle_reclaim(colab, run_cli, monkeypatch):  # F3, H2
    # Measured: reclaimed 176-186 min after the last kernel execution. One failed cycle (retried after
    # RETRY_MINUTES) must leave far less; even all but the last of MAX_FAILURES in a row stay below.
    assert keepalive.MAX_INTERVAL + keepalive.RETRY_MINUTES <= 100
    assert keepalive.MAX_INTERVAL + (keepalive.MAX_FAILURES - 1) * keepalive.RETRY_MINUTES <= 140
    code, _, _, data = run_cli("up", "w1", "--keepalive", "200", json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage" and not colab["alpha"].assigned
    with pytest.raises(GcError) as caught:
        keepalive.start(profile(), "dev", interval_minutes=150, mode="exec", max_hours=1)
    assert caught.value.reason == "bad_keepalive"
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "dead", "intervalMinutes": 200, "mode": "exec", "maxHours": 5}))
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append(k) or {"name": name})
    run_cli("keepalive", "resume", json_out=True)  # an old, too long interval is capped, not refused
    assert started[0]["interval_minutes"] == keepalive.MAX_INTERVAL


def test_up_times_the_reclaim_after_its_own_kernel_work(colab, run_cli, monkeypatch):  # F5
    def exec_capture(profile_, name, code, timeout=600, **kwargs):
        kernel.note_activity(profile_, runtimes._local_sessions(profile_)[name].endpoint)
        return kernel.ExecResult(0, "host 2\n")

    monkeypatch.setattr(runtimes, "_exec_capture", exec_capture)
    code, _, _, data = run_cli("up", "w1", "--wait", json_out=True)
    assert code == 0 and data["lastKernelActivityAt"] == kernel.last_activity(profile(), data["endpoint"])


def test_a_long_cell_keeps_noting_activity_while_it_runs(two_profiles, monkeypatch):  # F5
    import time

    monkeypatch.setattr(kernel, "ACTIVITY_BEAT", 0.01)
    seen = []

    def long_cell(runtime, code, hook):
        if code == "x":
            path = kernel._activity_path(profile(), "m-s-1")
            path.write_text("2000-01-01T00:00:00Z")  # as if the start of the cell were long ago
            time.sleep(0.3)
            seen.append(path.read_text())
        return []

    fake_kernel(monkeypatch, long_cell)
    kernel.execute(profile(), "dev", "x")
    assert len(seen) == 1 and seen[0] > "2000-01-01T00:00:00Z"


def test_a_cell_running_past_a_release_leaves_no_activity_file(two_profiles, monkeypatch):  # H6
    import time

    monkeypatch.setattr(kernel, "ACTIVITY_BEAT", 0.01)

    def long_cell(runtime, code, hook):
        if code == "x":
            kernel.forget_activity(profile(), "m-s-1")  # another process's `down` released it meanwhile
            time.sleep(0.2)
        return []

    fake_kernel(monkeypatch, long_cell)
    kernel.execute(profile(), "dev", "x")
    assert kernel.last_activity(profile(), "m-s-1") is None


def test_tailscale_runs_its_proxy_only_when_asked(colab, run_cli, monkeypatch):  # G3, G8
    from gcprofile import tailscale

    assert "localhost:1055" not in tailscale.guest_up_code("/k", "h", True)
    with_proxy = tailscale.guest_up_code("/k", "h", True, 1080)
    assert "'--socks5-server=localhost:1080'" in with_proxy and "localhost:1055" not in with_proxy
    compile(with_proxy, "guest", "exec")
    install = tailscale.guest_install_code(tailscale.pin())
    compile(install, "guest", "exec")
    assert "dict(filter='data') if hasattr(tarfile, 'data_filter') else dict()" in install

    # proxy_port() reads the running daemon's command line: older versions always ran the proxy.
    cmdlines = {"7": b"/opt/gc_profile/tailscale/tailscaled\0--socket\0s\0--socks5-server=localhost:1055\0",
                "9": b"/usr/bin/python3\0"}

    def fake_open(path, mode="r"):
        pid = path.split("/")[2]
        if pid not in cmdlines:
            raise OSError(path)
        return io.BytesIO(cmdlines[pid])

    def proxy_port():
        scope = {"os": SimpleNamespace(listdir=lambda _: ["self", "9", "7", "12"]), "open": fake_open}
        exec(tailscale.GUEST_PROXY_PORT, scope)
        return scope["proxy_port"]()

    assert proxy_port() == 1055
    cmdlines["7"] = b"/opt/gc_profile/tailscale/tailscaled\0--socket\0s\0--state=mem:\0"
    assert proxy_port() is None

    session("dev", "m-s-1")
    for argv in (("tailscale", "status", "dev", "--proxy"), ("tailscale", "up", "dev", "--proxy", "0")):
        code, _, _, data = run_cli(*argv, json_out=True)
        assert code == 2 and data["error"]["reason"] == "usage"
    monkeypatch.setattr(runtimes, "_exec_capture", lambda *a, **k: kernel.ExecResult(
        0, 'GCP_RESULT {"ok": true, "backend": "Running", "proxy": 1055}\n'))
    code, _, _, data = run_cli("tailscale", "status", "dev", json_out=True)  # joined by an older version
    assert code == 0 and data["proxy"] == 1055


# ---- H: round 7 -------------------------------------------------------------------------------------------

class FakePopen:
    """What keepalive.start spawns, recorded instead of run (its pid is this live process). It records itself
    at once, as a supervisor does at its start (record_self): start waits for that on every path."""

    spawned: list = []

    def __init__(self, argv, **kwargs):
        FakePopen.spawned.append(argv)
        self.pid = os.getpid()
        if "--spawn-token" in argv:
            keepalive.record_self(profile(argv[argv.index("-p") + 1]), argv[argv.index("run") + 1], self.pid,
                                  keepalive.process_started(self.pid), argv[argv.index("--spawn-token") + 1])

    def poll(self):
        return None


def test_a_supervisor_keeps_only_the_runtime_it_was_started_for(colab, monkeypatch):  # H1
    colab["alpha"] = FakeApi("m-s-1", "m-s-2")
    session("dev", "m-s-2")  # NAME was reclaimed and assigned again
    state, calls = supervise(monkeypatch, mode="exec", endpoint="m-s-1")
    assert state["stopReason"] == "session_replaced" and calls == []
    assert events("keepalive.stop")[-1]["reason"] == "session_replaced"


def test_a_supervisor_started_without_an_endpoint_adopts_the_first_one(colab, monkeypatch):  # H1
    colab["alpha"] = FakeApi("m-s-1", "m-s-2")
    session("dev", "m-s-1")

    def replaced_after_first():
        session("dev", "m-s-2")  # `up dev` after a reclaim, between two cycles
        return kernel.ExecResult(0)

    state, calls = supervise(monkeypatch, mode="exec", executes=replaced_after_first)
    assert state["endpoint"] == "m-s-1" and state["stopReason"] == "session_replaced" and len(calls) == 1


def test_start_replaces_a_supervisor_left_from_an_earlier_runtime(colab, monkeypatch):  # H1
    FakePopen.spawned = []
    monkeypatch.setattr(keepalive.subprocess, "Popen", FakePopen)
    stopped = []
    monkeypatch.setattr(keepalive, "stop", lambda p, name, reason=None: stopped.append((name, reason)))
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "endpoint": "m-s-1", "intervalMinutes": 20, "mode": "exec"}))
    assert keepalive.start(profile(), "dev", interval_minutes=10, mode="exec", max_hours=1)["changed"] is False
    session("dev", "m-s-2")
    status = keepalive.start(profile(), "dev", interval_minutes=10, mode="exec", max_hours=1)
    assert status["changed"] is True and status["endpoint"] == "m-s-2" and stopped == [("dev", "session_replaced")]
    argv = FakePopen.spawned[-1]
    assert argv[argv.index("--endpoint") + 1] == "m-s-2"
    assert events("keepalive.start")[-1]["endpoint"] == "m-s-2"


def test_ps_does_not_leave_an_orphan_to_a_supervisor_of_another_runtime(colab, run_cli):  # H1
    colab["alpha"].live = [listing("m-s-new")]
    created("m-s-old", name="w1")  # reclaimed; NAME now names m-s-new
    created("m-s-new", name="w1")
    session("w1", "m-s-new")
    keepalive._state_path(profile(), "w1").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "endpoint": "m-s-new", "intervalMinutes": 20, "mode": "exec"}))
    run_cli("ps", json_out=True)
    age_orphan_misses()  # closed by a second check (U6)
    code, _, _, data = run_cli("ps", json_out=True)
    assert code == 0 and [e["endpoint"] for e in events("runtime.gone")] == ["m-s-old"]
    assert data["runtimes"][0]["keepalive"]["endpoint"] == "m-s-new"  # its own supervisor, shown


def test_ps_shows_no_keepalive_left_from_an_earlier_runtime(colab, run_cli):  # H1
    colab["alpha"].live = [listing("m-s-new")]
    session("w1", "m-s-new")
    keepalive._state_path(profile(), "w1").write_text(json.dumps(
        {"state": "stopped", "stopReason": "too_many_failures", "endpoint": "m-s-old", "intervalMinutes": 20}))
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepalive"] is None and data["runtimes"][0]["keepaliveStopped"] is False
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert not any(c["check"] == "keepalive alpha/w1" for c in data["checks"])


def test_up_after_a_reclaim_stops_the_old_runtimes_keepalive(colab, run_cli):  # H1
    colab["alpha"].proxy = False
    session("w1", "m-s-1")
    created("m-s-1", name="w1")
    keepalive._state_path(profile(), "w1").write_text(json.dumps({"state": "running", "pid": 2 ** 30}))
    code, _, _, data = run_cli("up", "w1", json_out=True)
    assert code == 0 and data["changed"] is True and data["endpoint"] != "m-s-1"
    assert events("keepalive.stop")[-1]["reason"] == "runtime_gone"


def test_a_failed_cycle_is_retried_soon(colab, monkeypatch):  # H2
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    times, answers = [], [None, GcError("kernel_unreachable", "blip"), None, None]

    def flaky():
        times.append(keepalive.time.monotonic())
        answer = answers.pop(0) if answers else None
        if answer:
            raise answer
        return kernel.ExecResult(0)

    state, _ = supervise(monkeypatch, mode="exec", interval=keepalive.MAX_INTERVAL, max_hours=4, executes=flaky)
    ok = [t for i, t in enumerate(times) if i != 1]
    assert times[2] - times[1] == keepalive.RETRY_MINUTES * 60
    assert max(b - a for a, b in zip(ok, ok[1:])) <= (keepalive.MAX_INTERVAL + keepalive.RETRY_MINUTES) * 60
    assert state["failures"] == 0


def test_a_keepalive_too_seldom_to_make_up_a_failure_is_flagged(colab, run_cli):  # H2
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "mode": "exec", "intervalMinutes": 120}))  # before the cap
    code, _, err, _ = run_cli("ps")
    assert code == 0 and "runs every 120 min, too seldom" in err
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepaliveIneffective"] is True
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "keepalive alpha/dev" and "every 120 min" in c["detail"] for c in data["checks"])


def test_an_experiments_ping_keepalive_is_not_flagged(colab, run_cli):  # H6
    colab["alpha"].live = [listing("m-s-1")]
    session("life1", "m-s-1")
    keepalive._state_path(profile(), "life1").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "mode": "ping", "intervalMinutes": 20, "experiment": "R1"}))
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepaliveIneffective"] is False
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert not any(c["check"] == "keepalive alpha/life1" for c in data["checks"])


def test_a_measurement_pid_reused_by_another_process_owns_nothing(colab, run_cli):  # H3
    colab["alpha"].proxy = False
    ledger.record("measure.start", profile="alpha", run="R1", key="R1", kind="lifetime")
    assert events("measure.start")[-1]["pidStarted"] == keepalive.process_started(os.getpid())
    session("life1", "m-s-1")
    created("m-s-1", name="life1", run="R1", purpose="lifetime", pid=os.getpid(), pidStarted="another start")
    code, _, _, _ = run_cli("ps", json_out=True)
    assert code == 0 and runtimes._local_sessions(profile()) == {} and events("runtime.gone")


def test_a_measurement_older_than_any_can_run_owns_nothing(colab, run_cli):  # H3
    colab["alpha"].proxy = False
    ledger.record("measure.start", profile="alpha", run="R1", key="R1", kind="lifetime", at=ago(171 * 60))
    session("life1", "m-s-1")
    created("m-s-1", name="life1", run="R1", purpose="lifetime", pid=os.getpid())  # a line without pidStarted
    run_cli("ps", json_out=True)
    assert runtimes._local_sessions(profile()) == {} and events("runtime.gone")


def test_lifetime_marks_its_keepalive_as_the_experiments(colab, run_cli, monkeypatch, tmp_path):  # H6
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append(k) or {"name": name})
    monkeypatch.setattr("gcprofile.measure.time.sleep", lambda s: None)
    code, _, _, data = run_cli("measure", "lifetime", "--keepalive", "ping", "--max-hours", "0.000000001",
                               "--out", str(tmp_path), json_out=True)
    assert code == 0 and started[0]["experiment"] == data["run"] and started[0]["mode"] == "ping"


# ---- I: round 8 -------------------------------------------------------------------------------------------

def test_in_mode_both_a_good_ping_does_not_make_up_for_a_failed_exec(colab, monkeypatch):  # I1
    colab["alpha"] = FakeApi("m-s-1")  # the ping route answers 200 every time
    session("dev", "m-s-1")
    times = []

    def broken():
        times.append(keepalive.time.monotonic())
        raise GcError("kernel_unreachable", "no")

    state, _ = supervise(monkeypatch, mode="both", interval=keepalive.MAX_INTERVAL, max_hours=6, executes=broken)
    assert state["stopReason"] == "too_many_failures" and state["failures"] == keepalive.MAX_FAILURES
    assert {b - a for a, b in zip(times, times[1:])} == {keepalive.RETRY_MINUTES * 60}
    assert "lastPingOkAt" in state and "lastOkAt" not in state and keepalive.gave_up(state)


def test_a_ping_only_supervisor_counts_its_pings(colab, monkeypatch):  # I1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    state, calls = supervise(monkeypatch, mode="ping", max_hours=1)
    assert state["failures"] == 0 and state["stopReason"] == "max_hours" and calls == [] and "lastOkAt" in state


def test_resume_defaults_an_unknown_mode_to_exec(colab, monkeypatch):  # I1
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append(k) or {"name": name})
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "running", "pid": 2 ** 30}))
    keepalive.resume(profile())
    assert started[0]["mode"] == "exec"


def test_a_supervisor_runs_its_noop_only_on_its_own_runtime(colab, monkeypatch):  # I2
    colab["alpha"] = FakeApi("m-s-1", "m-s-2")
    session("dev", "m-s-1")

    def replaced_meanwhile():
        raise GcError("session_replaced", "'dev' is now m-s-2, not m-s-1.")  # `up dev` between check and exec

    state, calls = supervise(monkeypatch, mode="exec", executes=replaced_meanwhile)
    assert calls[0]["endpoint"] == "m-s-1" and len(calls) == 1
    assert state["stopReason"] == "session_replaced" and state.get("failures", 0) == 0
    session("dev", "m-s-2")
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "pass", endpoint="m-s-1")
    assert caught.value.reason == "session_replaced"
    assert kernel.last_activity(profile(), "m-s-2") is None


def test_a_supervisor_asked_to_stop_records_why(colab, monkeypatch):  # I3
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    monkeypatch.setattr(keepalive.signal, "signal", lambda *a: None)
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "running", "pid": 2 ** 30, "endpoint": "m-s-1", "intervalMinutes": 20, "mode": "exec"}))
    checks = []

    def is_ours(state):
        checks.append(state)
        if len(checks) == 2:  # stop() is waiting: the supervisor finds the stop file and exits on its own
            keepalive.run(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1, endpoint="m-s-1")
        return len(checks) == 1

    monkeypatch.setattr(keepalive, "_is_ours", is_ours)
    assert keepalive.stop(profile(), "dev", reason="session replaced")["terminated"] is False
    assert [e["reason"] for e in events("keepalive.stop")] == ["session_replaced"]
    assert keepalive.status(profile(), "dev")["stopReason"] == "session_replaced"
