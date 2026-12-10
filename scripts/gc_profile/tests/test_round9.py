"""Audit round 9 (J1 = round 9, finding 1; V = relayed from the vps-setup session), offline.

Helpers come from the lifecycle and colab tests: a fake Colab behind every code path, a fake clock for
the keep-alive supervisor, fake HTTP for the API clients.
"""

import io
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gcprofile import colab as colab_module
from gcprofile import compat, keepalive, kernel, ledger, measure, runtimes, tailscale
from gcprofile.colab import ColabApiError
from gcprofile.config import Config, sessions_path
from gcprofile.errors import AuthRequired, GcError, redact
from gcprofile.output import Output

from test_colab import FakeResponse, api_with
from test_guest_scripts import probe as guest_probe
from test_lifecycle import (FakeApi, ago, colab, created, events, failing_assign, fake_kernel, listing,  # noqa: F401
                            profile, session, supervise)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_api_sleep(monkeypatch):
    monkeypatch.setattr(colab_module.time, "sleep", lambda _s: None)


# ---- J1: a listing that cannot be read is unknown; the no-op still runs ---------------------------------

@pytest.mark.parametrize("failure", ["listing", "grant"])
def test_a_listing_error_does_not_fail_the_cycle(colab, monkeypatch, failure):
    if failure == "listing":
        colab["alpha"] = FakeApi("m-s-1")
        colab["alpha"].listing_error = GcError("schema_changed", "Colab's runtime listing has an unexpected shape.")
    else:
        colab["alpha"] = AuthRequired("alpha", reason="network")  # api_for itself fails (an OAuth refresh)
    session("dev", "m-s-1")
    state, calls = supervise(monkeypatch, mode="exec", max_hours=1)
    assert len(calls) == 3 and state["failures"] == 0 and state["stopReason"] == "max_hours"
    assert "lastListingErrorAt" in state and "lastOkAt" in state


def test_a_listing_error_with_a_failing_noop_is_a_failed_cycle(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1")
    colab["alpha"].listing_error = GcError("network", "down")
    session("dev", "m-s-1")

    def broken():
        raise GcError("kernel_unreachable", "no")

    state, _ = supervise(monkeypatch, mode="exec", executes=broken)
    assert state["stopReason"] == "too_many_failures"


def _expiring(minutes):
    store = runtimes._store(profile())
    kernel._update(store, "dev", token_expires_at=datetime.now(timezone.utc) + timedelta(minutes=minutes))


def test_a_failed_token_refresh_keeps_a_token_that_still_works(colab):
    session("dev", "m-s-1")
    _expiring(2)  # within the refresh margin: it would be refreshed from the listing
    colab["alpha"].listing_error = GcError("auth_redirect", "sign-in page")
    _store, state = kernel._fresh_state(profile(), "dev")
    assert state.token == "T" and state.endpoint == "m-s-1"
    _expiring(-1)  # expired: nothing to fall back on
    with pytest.raises(GcError) as caught:
        kernel._fresh_state(profile(), "dev")
    assert caught.value.reason == "auth_redirect"


def test_a_runtime_the_listing_shows_gone_still_stops_the_supervisor(colab, monkeypatch):
    colab["alpha"] = FakeApi(proxy=False)  # not listed, and its own proxy says 404
    session("dev", "m-s-1")
    state, calls = supervise(monkeypatch, mode="exec")
    assert state["stopReason"] == "runtime_gone" and calls == []


# ---- J3: a torn sessions.json is unknown, never "removed" ------------------------------------------------

def test_a_torn_sessions_file_does_not_stop_the_supervisor(colab, monkeypatch):
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    path = sessions_path("alpha")
    path.write_text('{"dev": {"name": "dev", "tok', encoding="utf-8")
    path.with_name("sessions.gc.json").unlink()  # round 12: gc_profile's own copy is gone too
    state, calls = supervise(monkeypatch, mode="exec", max_hours=1, endpoint="m-s-1")
    assert state["stopReason"] == "max_hours" and "sessionsUnreadableAt" in state
    # K9 (round 10): the no-op still runs, through the listing's proxy URL and token for the bound endpoint.
    assert calls and all(c.get("direct") == "https://m-s-1.colab.dev" for c in calls)


def test_sessions_survive_a_torn_plain_file(colab):
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    sessions_path("alpha").write_text('{"dev": {"na', encoding="utf-8")  # a write cut short
    assert set(runtimes._local_sessions(profile())) == {"dev", "w2"}
    assert compat.read_sessions(runtimes._store(profile())).keys() == {"dev", "w2"}


def test_an_unreadable_sessions_file_is_never_written_over(colab):
    session("dev", "m-s-1")
    path = sessions_path("alpha")
    for torn in (path, path.with_name("sessions.gc.json")):  # round 12: gc_profile's copy, not a .bak
        torn.write_text("{", encoding="utf-8")
    assert compat.read_sessions(runtimes._store(profile())) is None
    with pytest.raises(GcError) as caught:
        session("w2", "m-s-2")
    assert caught.value.reason == "sessions_unreadable" and path.read_text(encoding="utf-8") == "{"


def test_ps_and_doctor_flag_a_lost_or_unreadable_session(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    created("m-s-1", name="w1")  # listed, known by name, but no local session
    code, _, err, data = run_cli("ps", json_out=True)
    assert code == 0 and data["runtimes"][0]["sessionMissing"] is True and "ps --repair restores it" in err
    session("dev", "m-s-9")
    path = sessions_path("alpha")
    for torn in (path, path.with_name("sessions.gc.json")):
        torn.write_text("{", encoding="utf-8")
    _, _, err, _ = run_cli("ps", json_out=True)
    assert "does not parse" in err
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "sessions alpha" and c["state"] == "warn" for c in data["checks"])


# ---- J4: on an allocation, a throttle stays a throttle ------------------------------------------------------

RATE_LIMITED = json.dumps({"error": {"code": 429, "details": [
    {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "RATE_LIMIT_EXCEEDED"}]}})


def test_a_rate_limit_errorinfo_on_assign_stays_throttled():
    error = ColabApiError("POST", "https://colab.research.google.com/tun/m/assign", 429, RATE_LIMITED,
                          context="assign")
    assert error.reason == "throttled" and error.details["errorInfo"] == "RATE_LIMIT_EXCEEDED"
    other = ColabApiError("GET", "https://colab.research.google.com/tun/m/assignments", 429, RATE_LIMITED)
    assert other.reason == "rate_limited"


def test_a_public_create_refused_as_resource_exhausted_is_throttled():
    from test_robustness import public_with

    api = public_with([FakeResponse(200, {"name": "operations/op", "done": True,
                                          "error": {"code": 8, "message": "quota"}})])
    with pytest.raises(GcError) as caught:
        api.assign()
    assert caught.value.reason == "throttled" and api.assign_refused is True
    assert "throttled" in runtimes.FAILOVER and "throttled" in runtimes.BUDGET


# ---- J6: nothing that grants access leaves the process unredacted ------------------------------------------

SECRET = "s3cr3t-value-1234567890"


def test_the_whole_json_answer_is_redacted(capsys):
    out = Output(json_mode=True)
    out.result({"url": f"https://x.colab.dev/api?colab-runtime-proxy-token={SECRET}&authuser=0",
                "rows": [{"tail": f"GET /files?token={SECRET}"}], "token": SECRET})
    out.finish()
    text = capsys.readouterr().out
    assert SECRET not in text and "authuser=0" in text


def test_redact_covers_tokens_in_query_strings():
    assert SECRET not in redact(f"wss://h/api/kernels/1/channels?session_id=2&token={SECRET}")
    assert SECRET not in redact(f"https://h/?key={SECRET}")
    assert redact("https://h/?nbh=abc&authuser=0") == "https://h/?nbh=abc&authuser=0"


def test_keepalive_log_lines_are_redacted(colab, monkeypatch, capsys):
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")

    def leaky():
        raise RuntimeError(f"GET https://x/api/kernels?colab-runtime-proxy-token={SECRET} failed")

    supervise(monkeypatch, mode="exec", max_hours=0.2, executes=leaky)
    assert SECRET not in capsys.readouterr().out


def test_ledger_lines_and_measurement_files_are_redacted(two_profiles, tmp_path):
    ledger.record("tailscale.leave", profile="alpha", endpoint="m-s-1", key="ts/m-s-1",
                  attempts=[{"tail": f"tskey-auth-{SECRET}"}], note=f"?token={SECRET}")
    measure.write_json(tmp_path / "manifest.json", {"error": {"message": f"Bearer {SECRET}"}})
    measure.append_jsonl(tmp_path / "polls.jsonl", {"error": f"https://h/?colab-runtime-proxy-token={SECRET}"})
    assert SECRET not in ledger.ledger_path().read_text(encoding="utf-8")
    assert SECRET not in (tmp_path / "manifest.json").read_text(encoding="utf-8")
    assert SECRET not in (tmp_path / "polls.jsonl").read_text(encoding="utf-8")


# ---- J7: a failed compaction never fails the record that triggered it ------------------------------------------

def test_a_failed_compaction_does_not_escape_record(isolated, monkeypatch):
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    monkeypatch.setattr(ledger, "KEEP_RECENT", timedelta(seconds=-1))

    def refused(*a, **k):
        raise PermissionError("the file is being used by another process")

    monkeypatch.setattr(ledger, "atomic_write", refused)
    ledger.record("auth.login", profile="alpha")
    entry = ledger.record("auth.logout", profile="alpha")
    assert entry["event"] == "auth.logout" and [e["event"] for e in ledger.entries()][-1] == "auth.logout"


# ---- J8: names that would collide on Windows or macOS -------------------------------------------------------

def test_a_session_name_differing_only_in_case_is_refused(colab, run_cli):
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    code, _, _, data = run_cli("up", "Dev", json_out=True)
    assert code == 1 and data["error"]["reason"] == "session_exists" and colab["alpha"].assigned == []
    code, _, _, data = run_cli("adopt", "m-s-1", "--name", "DEV", json_out=True)
    assert code == 1 and data["error"]["reason"] == "session_exists"


@pytest.mark.parametrize("name", ["con", "NUL", "aux.txt", "com1", "lpt9.log"])
def test_windows_device_names_are_refused(colab, run_cli, name):
    code, _, _, data = run_cli("up", name, json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage" and colab["alpha"].assigned == []
    code, _, _, data = run_cli("add", name, json_out=True)
    assert code != 0 and "device name" in data["error"]["message"]
    code, _, _, data = run_cli("rename", "beta", name, json_out=True)
    assert code == 2 and "device name" in data["error"]["message"]


# ---- J9: a meter reply without a rate or a count says nothing ------------------------------------------------

def test_an_empty_meter_reply_is_not_a_second_gone_signal():
    api = api_with([FakeResponse(200, {"assignments": [{"endpoint": "m-s-other"}]}), FakeResponse(200, {})])
    api.proxy_alive = lambda *a, **k: None
    assert api.confirm_gone(endpoint="m-s-1") is None
    api = api_with([FakeResponse(200, {}), FakeResponse(200, {})], retries=0)
    with pytest.raises(GcError) as caught:
        api.assignments()
    assert caught.value.reason == "listing_unverified"


def test_ps_keeps_ledger_orphans_on_an_empty_meter_reply(colab, run_cli, monkeypatch):
    created("m-s-orphan")
    colab["alpha"].live = [listing("m-s-1")]
    monkeypatch.setattr(colab["alpha"], "ccu_info", lambda: {})
    run_cli("ps")
    assert any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())


# ---- J10: no failover over an assign of unknown outcome --------------------------------------------------------

def test_up_profiles_does_not_fail_over_an_assign_that_may_still_land(colab, run_cli):
    failing_assign(colab["alpha"], ColabApiError("POST", "https://x/tun/m/assign", 502, "", context="assign"))
    code, _, _, data = run_cli("up", "w1", "--profiles", "alpha,beta", json_out=True)
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt"
    assert data["error"]["details"]["assignError"]["details"]["assignOutcome"] == "unknown"
    assert colab["beta"].assigned == []


def test_up_profiles_still_fails_over_a_refused_assign(colab, run_cli):
    failing_assign(colab["alpha"], ColabApiError("POST", "https://x/tun/m/assign", 412, "", context="assign"))
    code, _, _, data = run_cli("up", "w1", "--profiles", "alpha,beta", json_out=True)
    assert code == 0 and data["profile"] == "beta" and data["skippedProfiles"][0]["profile"] == "alpha"


# ---- J11: the runtime cap is a setting; Colab's 412 decides ----------------------------------------------------

def test_the_runtime_cap_can_be_raised_lowered_or_turned_off(colab, run_cli, monkeypatch):
    api = colab["alpha"]
    api.meter = 3
    with pytest.raises(GcError) as caught:
        runtimes._check_cap(api, profile())
    assert caught.value.details["cap"] == 3 and "--max-runtimes" in caught.value.hint
    monkeypatch.setenv("GC_PROFILE_MAX_RUNTIMES", "5")
    runtimes._check_cap(api, profile())  # under the raised cap: Colab decides
    monkeypatch.setenv("GC_PROFILE_MAX_RUNTIMES", "0")
    api.meter = 9
    runtimes._check_cap(api, profile())  # off
    code, _, _, _ = run_cli("set", "alpha", "--max-runtimes", "2", json_out=True)
    assert code == 0 and Config.load().profiles["alpha"]["maxRuntimes"] == 2
    api.meter = 2
    with pytest.raises(GcError):
        runtimes._check_cap(api, profile())  # the profile's own setting wins over the environment
    monkeypatch.setenv("GC_PROFILE_MAX_RUNTIMES", "x")
    run_cli("set", "alpha", "--max-runtimes", "", json_out=True)
    with pytest.raises(GcError) as caught:
        runtimes._check_cap(api, profile())
    assert caught.value.reason == "usage"


# ---- J12: a Tailscale OAuth client secret, and tags ------------------------------------------------------------

CLIENT_SECRET = "tskey-client-kAbC123CNTRL-" + SECRET
ACCESS_TOKEN = "oauth-access-" + SECRET
MINTED = "tskey-auth-minted-" + SECRET


class FakeHttp:
    def __init__(self):
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == tailscale.OAUTH_TOKEN_URL:
            return SimpleNamespace(status_code=200, text="", json=lambda: {"access_token": ACCESS_TOKEN})
        return SimpleNamespace(status_code=200, text="", json=lambda: {"key": MINTED})


def test_an_oauth_client_secret_mints_a_tagged_ephemeral_key(monkeypatch):
    http = FakeHttp()
    monkeypatch.setattr("requests.post", http.post)
    key, minter = tailscale.mint(CLIENT_SECRET, ["tag:colab"], "gc_profile h")
    assert (key, minter) == (MINTED, "oauth")
    (token_url, token_call), (keys_url, keys_call) = http.calls
    assert token_url == "https://api.tailscale.com/api/v2/oauth/token"
    assert token_call["data"]["grant_type"] == "client_credentials" and token_call["data"]["client_secret"] == CLIENT_SECRET
    assert keys_url == tailscale.TAILNET_API and keys_call["headers"]["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    create = keys_call["json"]["capabilities"]["devices"]["create"]
    assert create == {"reusable": False, "ephemeral": True, "preauthorized": True, "tags": ["tag:colab"]}


def test_tailscale_up_with_an_oauth_secret(two_profiles, monkeypatch, tmp_path, run_cli):
    monkeypatch.delenv("TS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("TS_AUTH_KEY_FILE", raising=False)
    http = FakeHttp()
    monkeypatch.setattr("requests.post", http.post)
    session("dev", "m-s-1")
    secret_file = tmp_path / "oauth"
    secret_file.write_text(CLIENT_SECRET)
    code, _, _, data = run_cli("tailscale", "up", "dev", "--api-key-file", str(secret_file), json_out=True)
    assert code == 2 and "--tag" in data["error"]["message"] and http.calls == []
    staged = []

    class Contents:
        def _request(self, method, path, **kwargs):
            staged.append((method, kwargs))

    monkeypatch.setattr(runtimes, "_contents", lambda p, n: Contents())
    codes = []

    def execute(profile_, name, code_, *a, **k):
        codes.append(code_)
        if len(codes) == 1:
            return kernel.ExecResult(0, 'GCP_RESULT {"ok": true, "version": "1"}\n')
        return kernel.ExecResult(0, 'GCP_RESULT {"ok": true, "ips": ["100.64.0.1"], "socket": "/run/ts.sock", '
                                    '"proxy": null}\n')

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    code, out, err, data = run_cli("tailscale", "up", "dev", "--api-key-file", str(secret_file), "--tag", "tag:colab",
                                   "--tag", "tag:fleet", json_out=True)
    assert code == 0 and data["joined"] is True
    assert "'--advertise-tags=tag:colab,tag:fleet'" in codes[1]
    join = events("tailscale.join")[-1]
    assert (join["keySource"], join["minter"], join["tags"], join["socket"]) == (
        "minted", "oauth", ["tag:colab", "tag:fleet"], "/run/ts.sock")
    everything = out + err + ledger.ledger_path().read_text(encoding="utf-8") + "".join(codes)
    assert SECRET not in everything  # neither the secret, the access token nor the key
    assert staged[0][0] == "PUT"  # the minted key travels as a staged file, as before


def test_a_bad_tag_is_refused(two_profiles, run_cli):
    session("dev", "m-s-1")
    code, _, _, data = run_cli("tailscale", "up", "dev", "--tag", "colab", json_out=True)
    assert code == 2 and "ACL tag" in data["error"]["message"]


# ---- J13, J14: resume every profile, every supervisor, until its first deadline ----------------------------------

def _dead(name, who="alpha", **fields):
    state = {"state": "running", "pid": 2 ** 30, "intervalMinutes": 20, "mode": "exec", **fields}
    keepalive._state_path(profile(who), name).write_text(json.dumps(state))


def test_resume_keeps_going_past_a_failed_start_and_reports_each(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    _dead("dev", endpoint="m-s-1")
    _dead("w2", endpoint="m-s-2")
    started = []

    def start(p, name, **k):
        if name == "dev":
            raise GcError("lock_timeout", "busy")
        started.append(name)
        return {"name": name, "state": "running", "pid": 1, "changed": True}

    monkeypatch.setattr(keepalive, "start", start)
    code, _, _, data = run_cli("keepalive", "resume", json_out=True)
    rows = {r["name"]: r for r in data["resumed"]}
    assert started == ["w2"] and rows["w2"]["resumed"] is True
    assert rows["dev"]["resumed"] is False and rows["dev"]["error"]["reason"] == "lock_timeout"
    assert code == 1 and data["error"]["reason"] == "partial_failure"


def test_resume_carries_the_first_deadline_forward(colab, monkeypatch):
    session("dev", "m-s-1")
    first = ago(120)  # once: two calls a second apart would differ (round 13, N10)
    _dead("dev", endpoint="m-s-1", startedAt=first, maxHours=5)
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append(k) or {"name": name})
    keepalive.resume(profile())
    assert 2.9 < started[0]["max_hours"] < 3.01
    assert started[0]["deadline_at"] == ledger.parse_at(first) + timedelta(hours=5)


def test_resume_past_the_deadline_records_the_stop_instead(colab, monkeypatch):
    session("dev", "m-s-1")
    _dead("dev", endpoint="m-s-1", deadlineAt=ago(5))
    monkeypatch.setattr(keepalive, "start", lambda *a, **k: pytest.fail("resumed past its --max-hours"))
    rows = keepalive.resume(profile())
    assert rows[0]["resumed"] is False and rows[0]["skipped"] == "max_hours"
    assert keepalive.status(profile(), "dev")["stopReason"] == "max_hours"
    assert events("keepalive.stop")[-1]["reason"] == "max_hours"


def test_start_records_its_deadline(colab, monkeypatch):
    from test_lifecycle import FakePopen

    monkeypatch.setattr(keepalive.subprocess, "Popen", FakePopen)
    session("dev", "m-s-1")
    status = keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=2)
    at = ledger.parse_at(status["deadlineAt"])
    assert abs((at - datetime.now(timezone.utc)) - timedelta(hours=2)) < timedelta(minutes=1)


def test_resume_all_profiles(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")
    session("w2", "m-s-2", who="beta")
    _dead("dev", endpoint="m-s-1")
    _dead("w2", who="beta", endpoint="m-s-2")
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append((p.name, name)) or {"name": name})
    code, _, _, data = run_cli("keepalive", "resume", "--all-profiles", json_out=True)
    assert code == 0 and sorted(started) == [("alpha", "dev"), ("beta", "w2")]
    assert {(r["profile"], r["name"]) for r in data["resumed"]} == {("alpha", "dev"), ("beta", "w2")}
    code, _, _, data = run_cli("keepalive", "resume", "--all-profiles", "-p", "alpha", json_out=True)
    assert code == 2


# ---- J15: an exec clears only the running marker it set -----------------------------------------------------------

def test_a_busy_kernel_keeps_the_running_marker_of_the_exec_that_set_it(two_profiles, monkeypatch):
    fake_kernel(monkeypatch, lambda runtime, code, hook: (_ for _ in ()).throw(TimeoutError("queued")))
    _store, state = kernel._fresh_state(profile(), "dev")
    state.running = "gc_profile exec"  # another exec, still running its cell
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "pass")
    assert caught.value.reason == "kernel_busy" and state.running == "gc_profile exec"


# ---- J16: one spelling of every stop reason, in the state file and the ledger alike -----------------------------

def test_stop_reasons_are_one_spelling_everywhere(colab):
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "running", "pid": 2 ** 30}))
    answer = keepalive.stop(profile(), "dev", reason="runtime released")  # an older caller's spelling
    state = keepalive.status(profile(), "dev")
    assert state["stopReason"] == events("keepalive.stop")[-1]["reason"] == keepalive.RUNTIME_RELEASED
    assert state["stopMethod"] == "dead" and answer["exited"] is True
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "stopped",
                                                                    "stopReason": "session replaced"}))
    assert keepalive.status(profile(), "dev")["stopReason"] == "session_replaced"  # an older file still reads


# ---- J17: expectedReclaimAt is not later than the earliest reclaim measured ----------------------------------------

def test_the_reclaim_estimate_is_before_the_earliest_measured_reclaim():
    assert runtimes.IDLE_RECLAIM < timedelta(minutes=176.3)


# ---- J18: every measurement directory is in the measurements table -----------------------------------------------

def test_the_measurements_table_lists_every_directory():
    readme = (ROOT / "measurements" / "README.md").read_text(encoding="utf-8")
    # The raw run directories stayed out of ToolKit (they name accounts); one added later is listed again.
    table = readme.split("| directory | what |", 1)[1].split("\n\n", 1)[0] if "| directory | what |" in readme else ""
    for folder in (p for p in (ROOT / "measurements").iterdir() if p.is_dir()):
        assert f"[`{folder.name}/`]" in table, folder.name


# ---- V11: the tailnet leave in `down` waits for the keep-alive, says why it failed, retries once ------------------

def test_down_stops_the_keepalive_before_leaving_and_reports_why_it_failed(colab, run_cli, monkeypatch):
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    ledger.record("tailscale.join", profile="alpha", name="dev", endpoint="m-s-1", key="ts/m-s-1", hostname="h",
                  keySource="minted", socket="/run/ts-joined.sock")
    order = []
    monkeypatch.setattr(keepalive, "stop", lambda p, name, reason=None: order.append(("stop", reason)) or
                        {"name": name, "exited": True})

    def execute(profile_, name, code, *a, **k):
        order.append(("exec", code))
        return kernel.ExecResult(0, 'GCP_RESULT {"ok": false, "reason": "tailscaled_gone", "socket": '
                                    '"/run/ts-joined.sock", "socketExists": false, "daemons": 0}\n')

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    code, _, err, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and [step for step, _ in order] == ["stop", "exec"]  # no retry: no daemon to log out
    assert order[0][1] == keepalive.RUNTIME_RELEASED and "sock = '/run/ts-joined.sock'" in order[1][1]
    left = data["runtimes"][0]["tailscale"]
    assert left["left"] is False and left["reason"] == "tailscaled_gone" and "not running" in left["message"]
    record = events("tailscale.leave")[-1]
    assert record["reason"] == "tailscaled_gone" and record["attempts"][0]["guest"]["daemons"] == 0
    assert "not logged out (tailscaled_gone)" in record["note"] and "tailscaled is not running" in err


def test_a_failed_leave_is_retried_once_after_interrupting_a_busy_kernel(two_profiles, monkeypatch):
    ledger.record("tailscale.join", profile="alpha", endpoint="m-s-1", key="ts/m-s-1", hostname="h",
                  keySource="file")
    answers = [GcError("kernel_busy", "busy"), kernel.ExecResult(0, 'GCP_RESULT {"ok": true}\n')]
    monkeypatch.setattr(runtimes, "_exec_capture", lambda *a, **k: (lambda r: (_ for _ in ()).throw(r)
                                                                    if isinstance(r, Exception) else r)(answers.pop(0)))
    interrupted = []
    monkeypatch.setattr(kernel, "interrupt", lambda p, name: interrupted.append(name) or True)
    monkeypatch.setattr(tailscale, "LEAVE_RETRY_SECONDS", 0)
    answer = tailscale.leave_before_release(profile(), "dev", "m-s-1", Output(quiet=True))
    assert answer["left"] is True and len(answer["attempts"]) == 2 and interrupted == ["dev"]
    assert answer["attempts"][0]["reason"] == "kernel_busy" and answer["attempts"][0]["interrupted"] is True
    assert events("tailscale.leave")[-1]["ok"] is True


def _run_guest(code, monkeypatch, *, procs, logout=None):
    import builtins

    real_open = builtins.open

    def fake_open(path, *a, **k):
        if str(path).startswith("/proc/"):
            pid = str(path).split("/")[2]
            if pid not in procs:
                raise OSError(path)
            return io.BytesIO(procs[pid])
        return real_open(path, *a, **k)

    ran = []

    def fake_run(argv, **kwargs):
        ran.append(argv)
        if "logout" in argv:
            return logout
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(os, "listdir", lambda path: list(procs) if path == "/proc" else [])
    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(subprocess, "run", fake_run)
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    exec(compile(code, "guest", "exec"), {})
    monkeypatch.undo()
    return json.loads(out.getvalue().split("GCP_RESULT ", 1)[1]), ran


def test_the_guest_leave_names_its_socket_and_a_missing_daemon(monkeypatch, tmp_path):
    sock = tmp_path / "ts.sock"
    sock.touch()
    code = tailscale.guest_down_code(str(sock))
    assert f"sock = {str(sock)!r}" in code and tailscale.guest_socket() not in code
    result, ran = _run_guest(code, monkeypatch, procs={"9": b"/usr/bin/python3\0"})
    assert result == {"socket": str(sock), "socketExists": True, "daemons": 0, "ok": False,
                      "reason": "tailscaled_gone"}
    assert not any("logout" in argv for argv in ran)
    daemon = {"7": b"/opt/gc_profile/tailscale/tailscaled\0--socket\0x\0"}
    result, _ = _run_guest(code, monkeypatch, procs=daemon,
                           logout=subprocess.CompletedProcess([], 1, "", "logout: not logged in"))
    assert (result["reason"], result["exit"], result["stderr"]) == ("logout_failed", 1, "logout: not logged in")


# ---- V12: a half-built kernel client is safe to garbage-collect -------------------------------------------------------

def test_a_half_constructed_kernel_client_stops_quietly(caplog):
    compat.colab_runtime_class()  # what every exec goes through
    cls = compat.kernel_client_class()
    client = cls.__new__(cls)  # its constructor failed before it set _manager (a stale kernel id, a 401)
    client.stop()
    with caplog.at_level(logging.DEBUG):
        client.__del__()
    assert not [r for r in caplog.records if "Failed to stop" in r.getMessage()]


# ---- V13: the fleet probe records overlayfs on a tmpfs too ---------------------------------------------------------

def test_the_fleet_probe_tries_overlay_on_the_root_and_on_a_tmpfs(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(guest_probe, "run", lambda argv, timeout=None: calls.append(argv) or {"rc": 0})
    monkeypatch.setattr(guest_probe.shutil, "which", lambda name: "/usr/bin/" + name)
    result = guest_probe._fleet_overlay_tests(str(tmp_path))
    assert result == {"overlayMount": {"ok": True}, "overlayMountTmpfs": {"ok": True},
                      "overlayUnshare": {"ok": True}, "overlayPrivateNamespace": True}
    probe_unshare, root, on_tmpfs = calls
    assert probe_unshare == ["unshare", "-m", "true"]
    assert root[:4] == ["unshare", "-m", "mount", "-t"] and on_tmpfs[:4] == ["unshare", "-m", "sh", "-c"]
    assert "mount -t tmpfs" in on_tmpfs[4] and "upperdir=$1/u" in on_tmpfs[4]
    calls.clear()
    monkeypatch.setattr(guest_probe.shutil, "which", lambda name: None)
    guest_probe._fleet_overlay_tests(str(tmp_path / "x") if (tmp_path / "x").mkdir() is None else "")
    assert [argv[0] for argv in calls] == ["mount", "sh", "umount", "umount", "umount"]  # no namespace: unmounted
