"""Audit round 19 (U1 = round 19, finding 1), offline."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from gcprofile import cli, kernel, ledger, measure, runtimes, throttle
from gcprofile.colab import Assignment, ColabApi, PublicApi
from gcprofile.config import profile_dir
from gcprofile.errors import GcError

from test_lifecycle import (Clock, FakeApi, age_orphan_misses, colab, created, events, listing, profile,  # noqa: F401
                            session, supervise)
from test_round12 import official_cli, signed_in  # noqa: F401

PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)


def fresh(endpoint, token="NEW"):
    return Assignment.from_listing({"endpoint": endpoint, "variant": 0, "machineShape": 0,
                                    "runtimeProxyInfo": {"url": f"https://{endpoint}.colab.dev", "token": token,
                                                         "tokenExpiresInSeconds": 3600}})


class TokenApi(FakeApi):
    """A proxy that answers 200 to its current token only, and is not asked with one known to be expired."""

    def __init__(self, *endpoints, **kwargs):
        super().__init__(**kwargs)
        self.live = [fresh(e) for e in endpoints]
        self.asked = []

    def proxy_alive(self, url, token, expires=None):
        self.asked.append((url, token))
        if expires is not None and (expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)) <= \
                datetime.now(timezone.utc):
            return None
        return True if token == "NEW" else None


def expired_session(name="dev", endpoint="m-s-1"):
    session(name, endpoint)
    created(endpoint, name=name)
    runtimes._store(profile()).update_if(name, endpoint, token="OLD", token_expires_at=PAST)


# ---- U1: every listing that names a session keeps its proxy token fresh ---------------------------------------------

def test_ps_refreshes_an_ssh_only_sessions_token_so_a_glitch_cannot_drop_it(colab, run_cli):  # U1
    colab["alpha"] = api = TokenApi("m-s-1")
    expired_session()  # SSH only: no exec ever refreshed it
    code, _, _, _ = run_cli("ps", json_out=True)
    state = runtimes._local_sessions(profile())["dev"]
    assert code == 0 and state.token == "NEW" and state.token_expires_at > datetime.now(timezone.utc)
    api.live, api.meter = [], 0  # one glitch of the listing and the meter (one Colab service)
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and "still answers; kept" in err and api.asked[-1][1] == "NEW"
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone")


def test_a_ping_keepalive_cycle_refreshes_the_token(colab, monkeypatch):  # U1
    colab["alpha"] = TokenApi("m-s-1")
    expired_session()
    supervise(monkeypatch, mode="ping", max_hours=0.5)
    assert runtimes._local_sessions(profile())["dev"].token == "NEW"


def test_a_token_is_written_only_when_it_changed_or_nears_its_expiry():  # U1
    writes = []
    store = SimpleNamespace(update_if=lambda name, endpoint, **fields: writes.append(fields) or "written")
    later = datetime.now(timezone.utc) + timedelta(minutes=50)
    state = SimpleNamespace(endpoint="m-s-1", url="https://m-s-1.colab.dev", token="NEW", token_expires_at=later)
    assert kernel.remember_proxy(store, "dev", state, fresh("m-s-1")) is state and writes == []
    assert kernel.remember_proxy(store, "dev", state, fresh("m-s-1", token="NEWER")) == "written"
    state.token_expires_at = datetime.now(timezone.utc) + timedelta(minutes=2)  # within the refresh margin
    assert kernel.remember_proxy(store, "dev", state, fresh("m-s-1")) == "written"
    assert writes[-1]["token_expires_at"] > later


# ---- U2: a lifetime measurement asks the proxy, and confirms "gone" a second time ----------------------------------

def _lifetime(monkeypatch, run_cli, tmp_path, api, hidden):
    """measure lifetime polling every minute for 6 min; `hidden(seconds)`: the listing misses it then."""
    clock = Clock()
    clock.now = 0.0
    monkeypatch.setattr(measure, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    listed = api.assignments

    def assignments():
        return [] if hidden(clock.now) else listed()

    api.assignments = assignments
    api.meter = 0  # what the meter says while the listing misses it
    code, _, _, data = run_cli("measure", "lifetime", "--poll", "1", "--max-hours", "0.1", "--out", str(tmp_path),
                               json_out=True)
    polls = [json.loads(line) for line in (tmp_path / data["run"] / "polls.jsonl").read_text().splitlines()]
    return code, data, polls


def test_one_glitch_does_not_end_a_lifetime_run(colab, run_cli, monkeypatch, tmp_path):  # U2
    api = colab["alpha"]  # its proxy cannot be asked; the meter counts what is listed: one glitch fools both
    code, data, polls = _lifetime(monkeypatch, run_cli, tmp_path, api, lambda t: 110 <= t < 130)
    assert code == 0 and data["reclaimed"] is False and data["released"]["released"] is True
    assert [p["present"] for p in polls] == [True, False, True, True, True, True]
    assert "firstMissAt" in polls[1] and "firstMissAt" not in polls[2]


def test_a_lifetime_run_records_a_reclaim_confirmed_minutes_later(colab, run_cli, monkeypatch, tmp_path):  # U2
    api = colab["alpha"]
    code, data, polls = _lifetime(monkeypatch, run_cli, tmp_path, api, lambda t: t >= 110)
    assert code == 0 and data["reclaimed"] is True and data["survivedMinutes"] == 2.0  # the first miss
    assert len(polls) == 5 and len({p["firstMissAt"] for p in polls[1:]}) == 1  # confirmed 3 min later
    assert events("runtime.gone")[-1]["note"] == "reclaimed after 2.0 min"


def test_a_lifetime_gone_check_asks_the_runtimes_proxy(colab, run_cli, monkeypatch, tmp_path):  # U2
    colab["alpha"] = api = FakeApi(proxy=True)
    asked = []
    monkeypatch.setattr(api, "proxy_alive", lambda url, token, expires=None: asked.append((url, token)) or True)
    code, data, polls = _lifetime(monkeypatch, run_cli, tmp_path, api, lambda t: t >= 110)
    assert code == 0 and data["reclaimed"] is False and all(p["present"] for p in polls)
    assert asked and all(url and token for url, token in asked)


# ---- U3: on the public backend a reclaimed runtime can be confirmed gone, or forgotten --------------------------------

def test_the_public_backend_asks_the_proxy_even_with_an_expired_token(monkeypatch):  # U3a
    answers = []

    def get(url, **kwargs):
        answers.append(url)
        return SimpleNamespace(status_code=status)

    monkeypatch.setattr("gcprofile.colab.requests.get", get)
    public, tunnel = PublicApi.__new__(PublicApi), ColabApi.__new__(ColabApi)
    for status, verdict in ((404, False), (410, False), (401, None), (403, None), (200, True)):
        assert public.proxy_alive("https://r.colab.dev", "T", PAST) is verdict
    assert len(answers) == 5
    status = 404
    assert tunnel.proxy_alive("https://r.colab.dev", "T", PAST) is None and len(answers) == 5  # the meter stands in


def test_down_forget_is_the_escape_hatch_on_the_public_backend(colab, run_cli):  # U3b, U3c
    colab["alpha"] = FakeApi(proxy=None, backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    code, _, err, data = run_cli("up", "dev", json_out=True)
    assert code != 0 and data["error"]["reason"] == "meter_unavailable"
    assert "no second signal exists on the public backend" in data["error"]["message"]
    assert "--forget" in data["error"]["hint"]
    code, _, err, _ = run_cli("ps", json_out=True)
    assert "no second signal exists on the public backend" in err and "--forget" in err
    code, _, err, data = run_cli("down", "dev", "--forget", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and row["forgotten"] is True and row["verifiedGone"] is None and row["released"] is False
    assert "WITHOUT proof" in err and "dev" not in runtimes._local_sessions(profile())
    gone = events("runtime.gone")[-1]
    assert gone["verified"] is False and gone["forgotten"] is True and gone["endpoint"] == "m-s-1"
    assert not any(i.get("endpoint") == "m-s-1" for i in ledger.open_items())


def test_down_forget_refuses_a_listed_runtime_and_a_sweep(colab, run_cli):  # U3b
    colab["alpha"] = FakeApi("m-s-1", backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    code, _, _, data = run_cli("down", "dev", "--forget", json_out=True)
    assert code != 0 and data["error"]["reason"] == "still_listed"
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone")
    for argv in (["down", "--all", "--forget"], ["down", "--forget"]):
        code, _, _, data = run_cli(*argv, json_out=True)
        assert code == 2 and data["error"]["reason"] == "usage"


# ---- U4: an unassign that raised is verified by confirm_gone's rules ------------------------------------------------

def test_a_raised_unassign_with_an_answering_proxy_is_not_verified(colab):  # U4
    api = FakeApi(meter=0, proxy=True)
    lingering = {"endpoint": "m-s-1", "url": "https://m-s-1.colab.dev", "token": "T", "wait": 0}
    assert runtimes.verify_gone(api, released=None, **lingering) is True  # its unassign answered 404
    assert runtimes.verify_gone(api, released=None, failed=True, **lingering) is None
    api.proxy = False
    assert runtimes.verify_gone(api, released=None, failed=True, **lingering) is True
    api.proxy = None  # cannot be asked: the meter stands in, as in confirm_gone
    assert runtimes.verify_gone(api, released=None, failed=True, **lingering) is True
    colab["alpha"] = FakeApi("m-s-1", proxy=True)
    colab["alpha"].unassign_error = GcError("network", "reset")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    result = runtimes.release_tracked(colab["alpha"], profile(), "m-s-1", name="dev",
                                      state=runtimes._local_sessions(profile())["dev"])
    assert result["verifiedGone"] is None and result["error"]["reason"] == "network"
    assert not events("runtime.gone") and not events("runtime.release")


# ---- U5: the assign budget counts assigns, not records of runtimes found later ---------------------------------------

def test_the_budget_skips_reconciled_records(colab):  # U5
    ledger.record("runtime.create", profile="alpha", endpoint="e1", key="e1", purpose="reconciled", assignedAt=None)
    ledger.record("runtime.create", profile="alpha", endpoint="e2", key="e2", purpose="colab", assignedAt=None)
    assert throttle.state(profile())["recentAssigns"] == 0
    ledger.record("runtime.create", profile="alpha", endpoint="e3", key="e3", purpose="colab")
    assert throttle.state(profile())["recentAssigns"] == 1


# ---- U6: ps closes a ledger orphan only after a second check ------------------------------------------------------------

def test_ps_closes_an_orphan_only_when_an_earlier_check_missed_it_too(colab, run_cli):  # U6
    created("m-s-orphan")
    colab["alpha"].live = [listing("m-s-1")]
    run_cli("ps")
    run_cli("ps")  # a second check, but not 3 min later
    assert any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())
    age_orphan_misses()
    colab["alpha"].live.append(listing("m-s-orphan"))  # listed again: its miss is forgotten
    run_cli("ps")
    colab["alpha"].live.pop()
    run_cli("ps")
    assert any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())
    age_orphan_misses()
    run_cli("ps")
    assert not any(i.get("endpoint") == "m-s-orphan" for i in ledger.open_items())
    assert not (profile_dir("alpha") / "orphans-missed.json").exists()  # nothing left to remember


# ---- U7: an SSH session takes back only its own start note ---------------------------------------------------------

def test_a_failed_ssh_session_never_takes_back_another_sessions_note(colab, signed_in, monkeypatch):  # U7
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    monkeypatch.setattr("gcprofile.fsutil.iso", lambda *a: "2030-01-01T00:00:00Z")  # both in the same second

    def another_session_starts(argv):
        kernel.note_activity(profile(), "m-s-1", source="ssh")
        return 255  # this one never connected

    official_cli(monkeypatch, another_session_starts)
    assert cli.main(["ssh", "dev"]) == 255
    assert kernel._raw_activity(profile(), "m-s-1") == "2030-01-01T00:00:00Z ssh"
    noted = kernel.note_activity(profile(), "m-s-1", source="proxy", nonce=True)
    assert noted != "2030-01-01T00:00:00Z proxy" and kernel.activity(profile(), "m-s-1") == \
        ("2030-01-01T00:00:00Z", "proxy")


# ---- U8: only a lock timeout reads as a busy assign lock ----------------------------------------------------------------

@pytest.mark.parametrize("failure, warned", [(GcError("lock_timeout", "held"), False),
                                             (GcError("corrupt_file", "odd"), True),
                                             (PermissionError("denied"), True)])
def test_assign_busy_warns_on_a_lock_that_fails_otherwise(colab, monkeypatch, failure, warned):  # U8
    def locked(*a, **k):
        raise failure

    monkeypatch.setattr(throttle, "locked", locked)
    said = []
    assert throttle.assign_busy(profile(), said.append) is True
    assert bool(said) is warned
