"""Audit round 27 (AC1 = round 27, finding 1), offline."""

from gcprofile import compat, kernel, ledger, runtimes, tailscale, throttle
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, profile, session  # noqa: F401
from test_round21 import joined, leaves, open_joins
from test_round24 import _gone_at_exec
from test_round25 import _ended


def _open_runtimes():
    return {i.get("endpoint") for i in ledger.open_items() if i.get("event") == "runtime.create"}


def _relisted(endpoint):
    return [e for e in events("runtime.create") if e.get("endpoint") == endpoint and e.get("purpose") == "relisted"]


def _still_listed(api, monkeypatch, *, fail=True):
    """The unassign fails (or answers but does nothing) and the runtime stays listed: verify_gone ends False."""
    def unassign(endpoint, runtime_id=None):
        if fail:
            raise GcError("http_503", "Backend returned HTTP 503")
        return True

    api.unassign = unassign
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: False)


# ---- AC1: a recorded end is proof only while the check cannot decide; a listed runtime is reopened ----------------

def test_down_all_of_a_listed_runtime_with_a_stale_end_fails_and_reopens_it(colab, run_cli, monkeypatch):  # AC1
    api = colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="tunnel", shape="standard")
    joined("m-s-1", "file")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1", note="meter")  # wrong
    _still_listed(api, monkeypatch)
    monkeypatch.setattr(tailscale, "leave_before_release", lambda *a, **k: None)  # the leave is not this test's
    code, _, _, data = run_cli("down", "--all", json_out=True)
    row = data["runtimes"][0]
    assert code == 1 and data["ok"] is False
    assert row["error"]["reason"] == "release_unverified" and "still lists it" in row["error"]["message"]
    assert row["error"]["details"]["unassignError"]["reason"] == "http_503"
    assert row["verifiedGone"] is False and row["alreadyGone"] is False and "warning" not in row
    assert "dev" in runtimes._local_sessions(profile()) and open_joins() == {"m-s-1"}
    assert "m-s-1" in _open_runtimes() and "m-s-1" not in ledger.ended()
    relisted = _relisted("m-s-1")
    assert len(relisted) == 1 and relisted[0]["assignedAt"] is None and relisted[0]["name"] == "dev"
    assert relisted[0]["backend"] == "tunnel" and relisted[0]["shape"] == "standard"
    # The next down finds it open: it fails as any unverified release does (here: the unassign's own error).
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 1 and data["runtimes"][0]["error"]["reason"] == "http_503"
    assert len(_relisted("m-s-1")) == 1 and "m-s-1" in _open_runtimes()


def test_down_after_a_wrong_leave_verdict_of_a_listed_runtime_fails_and_reopens_it(colab, run_cli,
                                                                                    monkeypatch):  # AC1
    api = colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    _gone_at_exec(monkeypatch)
    monkeypatch.setattr(kernel, "_gone", lambda *a, **k: True)  # the leave finds it gone (wrongly): runtime.gone
    _still_listed(api, monkeypatch, fail=False)
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 1 and row["error"]["reason"] == "release_unverified" and "details" not in row["error"]
    assert row["verifiedGone"] is False and row["alreadyGone"] is False
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.gone"]  # the leave's, and no second end record
    assert "m-s-1" in _open_runtimes() and len(_relisted("m-s-1")) == 1
    # The leave dropped its session: ps names the listed runtime again (managed, sessionMissing: --repair).
    code, _, err, data = run_cli("ps", json_out=True)
    assert code == 0 and data["relisted"] == []  # reopened already
    assert [(r["endpoint"], r["managed"], r["sessionMissing"]) for r in data["runtimes"]] == [("m-s-1", True, True)]
    assert "ps --repair restores it" in err


def test_down_whose_check_cannot_decide_still_trusts_the_recorded_end(colab, run_cli, monkeypatch):  # AC1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1", note="ps")
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)  # the AB1 rule, unchanged for None
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and row["error"] is None and row["verifiedGone"] is True and row["alreadyGone"] is True
    assert row["warning"]["reason"] == "release_unverified" and not _relisted("m-s-1")


def test_ps_reopens_a_listed_runtime_whose_end_the_ledger_records(colab, run_cli):  # AC1
    colab["alpha"] = FakeApi("m-s-1")  # listed; m-s-2 is not
    session("dev", "m-s-1")
    session("old", "m-s-2")
    created("m-s-1", name="dev", labels={"team": "a"})
    created("m-s-2", name="old")
    joined("m-s-1", "minted")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1", note="meter")  # wrong
    ledger.record("runtime.release", profile="alpha", name="old", endpoint="m-s-2", key="m-s-2")
    before = throttle.state(profile())["recentAssigns"]
    code, _, err, data = run_cli("ps", json_out=True)
    assert code == 0
    assert "m-s-1 is listed by Colab, yet the ledger recorded its end (runtime.gone" in err
    assert [(r["endpoint"], r["name"], r["end"], r["reopened"]) for r in data["relisted"]] == [
        ("m-s-1", "dev", "runtime.gone", True)]
    relisted = _relisted("m-s-1")
    assert len(relisted) == 1 and relisted[0]["assignedAt"] is None and relisted[0]["labels"] == {"team": "a"}
    assert "m-s-1" in _open_runtimes() and "m-s-1" not in ledger.ended()
    assert open_joins() == {"m-s-1"}  # its join is not closed as an ended runtime's
    assert [(r["endpoint"], r["name"], r["managed"]) for r in data["runtimes"]] == [("m-s-1", "dev", True)]
    assert "dev" in runtimes._local_sessions(profile())
    # The ledger's word (V19(a)) still prunes a session whose runtime is NOT listed, without reopening it.
    assert "old" not in runtimes._local_sessions(profile()) and not _relisted("m-s-2")
    assert [g["endpoint"] for g in data["gone"]] == ["m-s-2"]
    assert throttle.state(profile())["recentAssigns"] == before  # the relisted record assigns nothing
    _, _, err, data = run_cli("ps", json_out=True)  # said once
    assert data["relisted"] == [] and "is listed by Colab" not in err and len(_relisted("m-s-1")) == 1


def test_ps_no_prune_warns_about_a_stale_end_but_writes_nothing(colab, run_cli):  # AC1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1", note="meter")
    count = len(ledger.entries())
    code, _, err, data = run_cli("ps", "--no-prune", json_out=True)
    assert code == 0 and "left the ledger as is (--no-prune)" in err
    assert [r["reopened"] for r in data["relisted"]] == [False] and len(ledger.entries()) == count


def test_a_relisted_record_never_counts_against_the_budget(colab):  # AC1
    created("m-s-1", name="dev", nbh="n1")
    before = throttle.state(profile())["recentAssigns"]
    runtimes.reopen_relisted(profile(), "m-s-1", {"event": "runtime.gone", "at": "2026-01-01T00:00:00Z"})
    ledger.record("runtime.create", profile="alpha", endpoint="m-s-2", key="m-s-2", purpose="relisted")  # no null
    assert throttle.state(profile())["recentAssigns"] == before


# ---- AC2: a failed leave attempt keeps its output's tail once ------------------------------------------------------

def test_a_failed_leave_attempt_keeps_its_tail_once(colab, monkeypatch):  # AC2
    session("dev", "m-s-1")
    joined("m-s-1", "file")

    def fail(*a, **k):
        raise GcError("kernel_lost", "The kernel went away mid-run.", details={"stdout": "o" * 1000, "stderr": "e"})

    monkeypatch.setattr(runtimes, "_exec_capture", fail)
    attempt = tailscale.leave(profile(), "dev", "m-s-1", retry=False)["attempts"][0]
    assert "tail" not in attempt
    assert attempt["error"]["details"]["tail"] == {"stdout": "o" * 300, "stderr": "e"}


# ---- AC3: a failed `tailscale down` raises with 4 KiB of output, and settles a minted join first ------------------

def test_a_failed_tailscale_down_keeps_more_output_and_closes_a_minted_join(colab, run_cli, monkeypatch):  # AC3
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    joined("m-s-1", "minted")
    output = "o" * 10_000 + "END"

    def fail(*a, **k):
        raise GcError("kernel_lost", "The kernel went away mid-run.", details={"stdout": output, "stderr": "e" * 50})

    monkeypatch.setattr(runtimes, "_exec_capture", fail)
    code, _, _, data = run_cli("tailscale", "down", "dev", json_out=True)
    assert code == 1 and data["error"]["reason"] == "kernel_lost"
    details = data["error"]["details"]
    assert details["tail"] == {"stdout": output[-tailscale.LEAVE_ERROR_TAIL:], "stderr": "e" * 50}
    assert tailscale.LEAVE_ERROR_TAIL == 4096 and "stdout" not in details
    leave = leaves("m-s-1")[-1]
    assert leave["ok"] is False and leave["reason"] == "kernel_lost" and not open_joins()
    assert leave["attempts"][0]["error"]["details"]["tail"]["stdout"] == output[-300:]  # the record stays small


def test_a_failed_tailscale_down_leaves_a_file_keys_join_open(colab, run_cli, monkeypatch):  # AC3
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    joined("m-s-1", "file")
    monkeypatch.setattr(runtimes, "_exec_capture",
                        lambda *a, **k: (_ for _ in ()).throw(GcError("kernel_lost", "gone mid-run")))
    code, _, _, data = run_cli("tailscale", "down", "dev", json_out=True)
    assert code == 1 and data["error"]["reason"] == "kernel_lost"
    assert open_joins() == {"m-s-1"} and not leaves("m-s-1")


# ---- AC4: the history log check reads upstream's default folder and State's logger -------------------------------

class _OtherFolder:
    def __init__(self, log_dir: str = "/var/log/colab-cli"):
        self.log_dir = log_dir


class _NoDefault:
    def __init__(self, log_dir):
        self.log_dir = log_dir


class _StateWithItsOwnFolder:
    @property
    def history(self):
        return HistoryLogger("~/elsewhere")  # noqa: F821 (read as source, never run)


def test_history_problems_reports_a_default_folder_not_under_home(monkeypatch):  # AC4
    assert compat.history_problems() == []  # the installed upstream
    for logger, shown in ((_OtherFolder, "'/var/log/colab-cli'"), (_NoDefault, "<class 'inspect._empty'>")):
        monkeypatch.setattr(compat, "_HistoryLogger", logger)
        assert compat._history_dir() == "~/.config/colab-cli/history"  # still the pinned folder to read
        problems = compat.history_problems()
        assert any("default log_dir is" in p and shown in p and "not a path under ~" in p for p in problems)
    monkeypatch.setattr(compat, "_HistoryLogger", None)
    assert any("default log_dir is None" in p for p in compat.history_problems())


def test_history_problems_reports_a_state_whose_logger_has_its_own_folder(monkeypatch):  # AC4
    import colab_cli.common

    monkeypatch.setattr(_StateWithItsOwnFolder, "prune_session", colab_cli.common.State.prune_session, raising=False)
    monkeypatch.setattr(colab_cli.common, "State", _StateWithItsOwnFolder)
    assert compat.history_problems() == ["common.py State no longer makes its HistoryLogger() with the default folder"]
