"""Audit round 26 (AB1 = round 26, finding 1), offline."""

import pytest

from gcprofile import cli, kernel, ledger, runtimes, tailscale, upstream
from gcprofile.config import profile_home
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, fake_kernel, profile, session  # noqa: F401
from test_round12 import _official_store, official_cli, signed_in  # noqa: F401
from test_round21 import joined, leaves, open_joins
from test_round24 import _gone_at_exec
from test_round25 import _ctrl_c, _ended, _history


def _open_runtimes():
    return {i.get("endpoint") for i in ledger.open_items() if i.get("event") == "runtime.create"}


# ---- AB1: a runtime whose end the ledger records already is never reported open -----------------------------------

def test_down_after_a_leave_found_it_gone_is_done_though_the_check_disagrees(colab, run_cli, monkeypatch):  # AB1
    api = colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    _gone_at_exec(monkeypatch)
    monkeypatch.setattr(kernel, "_gone", lambda *a, **k: True)  # the leave finds it gone: runtime.gone then
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)  # the brief check: signals disagree
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and data["ok"] is True and row["error"] is None
    assert row["verifiedGone"] is True and row["alreadyGone"] is True
    assert row["warning"]["reason"] == "release_unverified" and "recorded already" in row["warning"]["message"]
    assert api.unassigned == ["m-s-1"]
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.gone"] and "m-s-1" not in _open_runtimes()
    assert "dev" not in runtimes._local_sessions(profile())


def test_an_unassign_error_after_the_leave_found_it_gone_is_a_warning(colab, run_cli, monkeypatch):  # AB1
    api = colab["alpha"] = FakeApi("m-s-1")
    api.unassign_error = GcError("unassign_failed", "HTTP 503")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    _gone_at_exec(monkeypatch)
    monkeypatch.setattr(kernel, "_gone", lambda *a, **k: True)
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and row["error"] is None and row["warning"]["reason"] == "unassign_failed"
    assert row["verifiedGone"] is True and row["alreadyGone"] is True


def test_down_of_a_runtime_another_check_ended_meanwhile_is_not_reported_open(colab, run_cli, monkeypatch):  # AB1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")

    def verify(*a, **k):  # a ps elsewhere saw it gone while this down waited
        ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1", note="ps")
        return None

    monkeypatch.setattr(runtimes, "verify_gone", verify)
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and row["error"] is None and row["verifiedGone"] is True
    assert row["warning"]["reason"] == "release_unverified" and "runtime.gone at" in row["warning"]["message"]
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.gone"]  # one end record, the other check's


def test_down_unverified_and_not_ended_still_fails(colab, run_cli, monkeypatch):  # AB1: the rule is unchanged
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 1 and data["runtimes"][0]["error"]["reason"] == "release_unverified"
    assert "m-s-1" in _open_runtimes()


# ---- AB2: the history log's folder, event and reasons come from compat; the exit code gates the fallback -----------

def test_the_history_path_follows_compat(colab, monkeypatch):  # AB2
    from gcprofile import compat

    assert upstream._history_path(profile(), "dev") == profile_home("alpha").joinpath(*compat.HISTORY_DIR, "dev.jsonl")
    monkeypatch.setattr(compat, "HISTORY_DIR", ("elsewhere",))
    assert upstream._history_path(profile(), "dev") == profile_home("alpha") / "elsewhere" / "dev.jsonl"


def test_a_failed_stop_without_history_is_no_release(colab, signed_in, monkeypatch, capsys):  # AB2
    api = colab["alpha"] = FakeApi("m-s-1", proxy=True)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")

    def stop(argv):  # it dropped the session, then failed: nothing (no history log) says it unassigned
        api.live = []
        _official_store().remove("dev")
        return 1

    official_cli(monkeypatch, stop)
    assert cli.main(["colab", "--", "stop", "-s", "dev"]) == 1
    assert not events("runtime.release") and "dev" in runtimes._local_sessions(profile())
    assert "kept 'dev'" in capsys.readouterr().err


def test_the_guard_gets_the_official_clis_exit_code(colab, monkeypatch):  # AB2
    seen = []
    monkeypatch.setattr(upstream, "_call", lambda p, argv: 3)
    original = upstream.SessionsGuard.__exit__
    monkeypatch.setattr(upstream.SessionsGuard, "__exit__", lambda self, *exc: seen.append(self.exit_code)
                        or original(self, *exc))
    assert upstream.exec_passthrough(profile(), ["stop", "-s", "dev"]) == 3
    assert seen == [3]


# ---- AB3: stop's options are read by the official CLI's own parser -----------------------------------------------

@pytest.mark.parametrize("words", [["stop", "-sdev"], ["stop", "--session=dev"], ["--auth", "adc", "stop", "-s", "dev"]])
def test_stop_s_in_any_form_is_a_release(colab, signed_in, monkeypatch, words):  # AB3
    api = colab["alpha"] = FakeApi("m-s-1", "m-s-2", proxy=True)
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    created("m-s-1", name="dev")

    def stop(argv):  # no history log: the session -s names is the stop's target
        api.unassign("m-s-1")
        _official_store().remove("dev")

    official_cli(monkeypatch, stop)
    assert cli.main(["colab", "--", *words]) == 0
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.release"]


def test_stop_options_read_by_the_official_parser():  # AB3
    assert upstream._stop_options(["stop", "-sdev"]) == {"session": "dev"}
    assert upstream._stop_options(["stop", "--all"]) == {"allSessions": True}
    assert upstream._stop_options(["stop", "--no-such-option"]) == {}


# ---- (a): a Ctrl-C during down's leave skips the leave, not the release ------------------------------------------

def test_a_ctrl_c_during_downs_leave_still_releases(colab, run_cli, monkeypatch):  # round 25 leftover (a)
    api = colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    _ctrl_c(monkeypatch)
    code, _, _, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and row["leaveSkipped"] == "interrupted" and row["released"] is True
    assert api.unassigned == ["m-s-1"] and [e["event"] for e in _ended("m-s-1")] == ["runtime.release"]


# ---- (b): a leave attempt keeps the tail of the partial output, not all of it ------------------------------------

def test_a_leave_attempt_keeps_only_the_tail_of_the_partial_output():  # round 25 leftover (b)
    error = GcError("interrupted", "Interrupted.", exit_code=130,
                    details={"stdout": "o" * 300_000, "stderr": "e" * 1000 + "END", "interrupted": True})
    kept = tailscale._error_dict(error)
    assert kept["exitCode"] == 130 and kept["details"]["interrupted"] is True
    assert "stdout" not in kept["details"] and "stderr" not in kept["details"]
    assert kept["details"]["tail"] == {"stdout": "o" * 300, "stderr": ("e" * 1000 + "END")[-300:]}


def test_downs_leave_record_is_small(colab, run_cli, monkeypatch):  # round 25 leftover (b)
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "minted")  # a minted key's leave is recorded, attempts and all
    _ctrl_c(monkeypatch, partial="x" * 100_000)
    code, out, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and len(out) < 10_000
    attempt = leaves("m-s-1")[0]["attempts"][0]
    assert attempt["error"]["details"]["tail"]["stdout"] == "x" * 300 and "stdout" not in attempt["error"]["details"]


# ---- (c): a stopped session Colab still lists is a release once a later check finds it gone ----------------------

def test_a_stop_colab_still_lists_is_released_when_ps_finds_it_gone(colab, signed_in, run_cli, monkeypatch):  # (c)
    api = colab["alpha"] = FakeApi("m-s-1", proxy=True)  # still listed, and its proxy answers, after the stop
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "minted")
    monkeypatch.setattr(upstream, "STOP_VERIFY_SECONDS", 0)

    def stop(argv):
        _official_store().remove("dev")
        _history("dev", "user_requested")

    official_cli(monkeypatch, stop)
    assert cli.main(["colab", "--", "stop", "-s", "dev"]) == 0
    assert "dev" in runtimes._local_sessions(profile()) and _ended("m-s-1") == []
    assert [e["endpoint"] for e in events("runtime.stop_requested")] == ["m-s-1"]
    api.live, api.proxy = [], False  # Colab lets it go; its proxy 404s
    run_cli("ps", json_out=True)
    ended = _ended("m-s-1")
    assert [e["event"] for e in ended] == ["runtime.release"] and ended[0]["verifiedGone"] is True
    assert leaves("m-s-1")[-1]["reason"] == "runtime_released" and not open_joins()


def test_a_stop_request_counts_only_for_its_own_runtime(colab):  # (c)
    ledger.record("runtime.stop_requested", profile="alpha", endpoint="m-s-1")
    assert ledger.stop_requested("m-s-1") and not ledger.stop_requested("m-s-2")
    created("m-s-1", name="dev")  # adopted again since: a new life
    assert not ledger.stop_requested("m-s-1")


def test_down_after_a_stop_colab_still_listed_records_the_stops_release(colab, signed_in, run_cli,
                                                                        monkeypatch):  # (c)
    api = colab["alpha"] = FakeApi("m-s-1", proxy=True)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    monkeypatch.setattr(upstream, "STOP_VERIFY_SECONDS", 0)

    def stop(argv):
        _official_store().remove("dev")
        _history("dev", "user_requested")

    official_cli(monkeypatch, stop)
    assert cli.main(["colab", "--", "stop", "-s", "dev"]) == 0

    def unassign(endpoint, runtime_id=None):  # 404: the stop released it already
        api.live = []
        return None

    api.unassign, api.proxy = unassign, False
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and data["runtimes"][0]["alreadyGone"] is True
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.release"]
