"""Audit round 25 (AA1 = round 25, finding 1), offline."""

import pytest

from gcprofile import cli, kernel, ledger, runtimes, tailscale
from gcprofile.config import profile_home
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, fake_kernel, profile, session  # noqa: F401
from test_round12 import _official_store, official_cli, signed_in  # noqa: F401
from test_round21 import joined, leaves, open_joins
from test_round24 import _gone_at_exec


def _history(name, reason):
    """What the official CLI logs as it drops a session: user_requested (its stop) or pruned (its sync)."""
    from colab_cli.history import HistoryLogger

    folder = profile_home("alpha") / ".config" / "colab-cli" / "history"
    HistoryLogger(str(folder)).log_event(name, "session_terminated", {"reason": reason})


def _ended(endpoint):
    return [e for e in ledger.entries() if e["event"] in ("runtime.release", "runtime.gone")
            and e.get("endpoint") == endpoint]


# ---- AA1: a `colab stop` is a release at once, though its proxy still answers; a prune in it is not --------------

@pytest.mark.parametrize("logged", [True, False])
def test_a_stopped_session_is_a_release_while_its_proxy_still_answers(colab, signed_in, monkeypatch, logged):  # AA1
    api = colab["alpha"] = FakeApi("m-s-1", "m-s-2", proxy=True)  # the proxy lingers ~2.3 min after an unassign
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    created("m-s-1", name="dev")
    joined("m-s-1", "minted")

    def stop(argv):
        api.unassign("m-s-1")
        _official_store().remove("dev")
        if logged:  # without its history log, the session -s names is the stop's target
            _history("dev", "user_requested")

    official_cli(monkeypatch, stop)
    assert cli.main(["colab", "--", "stop", "-s", "dev"]) == 0
    assert "dev" not in runtimes._local_sessions(profile())
    ended = _ended("m-s-1")
    assert [e["event"] for e in ended] == ["runtime.release"] and ended[0]["verifiedGone"] is True
    assert leaves("m-s-1")[-1]["reason"] == "runtime_released" and not open_joins()


def test_stop_all_records_its_prune_as_gone_not_released(colab, signed_in, monkeypatch, capsys):  # AA1
    api = colab["alpha"] = FakeApi("m-s-1", "m-s-3")  # m-s-2 was reclaimed before the stop: upstream prunes it
    api.proxy_alive = lambda url, token, expires=None: "m-s-2" not in url  # its proxy 404s, the stopped one's 200s
    for name, endpoint in (("dev", "m-s-1"), ("w2", "m-s-2"), ("w3", "m-s-3")):
        session(name, endpoint)
        created(endpoint, name=name)

    def stop_all(argv):  # sync_sessions prunes w2, then each listed one is stopped
        _official_store().remove("w2")
        _history("w2", "pruned")
        for name, endpoint in (("dev", "m-s-1"), ("w3", "m-s-3")):
            api.unassign(endpoint)
            _official_store().remove(name)
            _history(name, "user_requested")

    official_cli(monkeypatch, stop_all)
    assert cli.main(["colab", "--", "stop", "--all"]) == 0
    assert runtimes._local_sessions(profile()) == {}
    for endpoint in ("m-s-1", "m-s-3"):
        assert [e["event"] for e in _ended(endpoint)] == ["runtime.release"]
    assert [e["event"] for e in _ended("m-s-2")] == ["runtime.gone"]  # a reclaim, not a release


def test_stop_all_keeps_a_prune_its_proxy_still_answers_for(colab, signed_in, monkeypatch, capsys):  # AA1
    api = colab["alpha"] = FakeApi("m-s-1", proxy=True)
    session("dev", "m-s-1")
    session("w2", "m-s-2")  # not listed: a prune, which takes the ordinary path (and its proxy answers)

    def stop_all(argv):
        _official_store().remove("w2")
        _history("w2", "pruned")
        api.unassign("m-s-1")
        _official_store().remove("dev")
        _history("dev", "user_requested")

    official_cli(monkeypatch, stop_all)
    assert cli.main(["colab", "--", "stop", "--all"]) == 0
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.release"]
    assert _ended("m-s-2") == [] and "w2" in runtimes._local_sessions(profile())
    assert "kept 'w2'" in capsys.readouterr().err


def test_stop_all_without_history_releases_nothing_on_its_word(colab, signed_in, monkeypatch, capsys):  # AA1
    api = colab["alpha"] = FakeApi("m-s-1", proxy=True)
    session("dev", "m-s-1")
    session("w2", "m-s-2")

    def stop_all(argv):  # no history log to tell its prune from its stop: neither is called a release
        _official_store().remove("w2")
        api.unassign("m-s-1")
        _official_store().remove("dev")

    official_cli(monkeypatch, stop_all)
    assert cli.main(["colab", "--", "stop", "--all"]) == 0
    assert not events("runtime.release")


# ---- AA2: `tailscale down` keeps the leave's exit code (130 for a Ctrl-C) and details ------------------------------

def _ctrl_c(monkeypatch, partial="half way\n"):
    def behaviour(runtime, code, hook):
        if code == kernel.PRELUDE:
            return []
        hook({"output_type": "stream", "name": "stdout", "text": partial})
        runtime.started = True
        raise KeyboardInterrupt

    return fake_kernel(monkeypatch, behaviour)


def test_an_interrupted_tailscale_down_exits_130(colab, run_cli, monkeypatch):  # AA2
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    joined("m-s-1", "file")
    _ctrl_c(monkeypatch)
    code, _, _, data = run_cli("tailscale", "down", "dev", json_out=True)
    assert code == 130 and data["ok"] is False and data["exitCode"] == 130
    assert data["error"]["reason"] == "interrupted"
    # Of the partial output only its tail (round 26: a leave attempt never keeps all of it).
    assert data["error"]["details"]["tail"]["stdout"] == "half way\n" and data["error"]["details"]["interrupted"] is True


# ---- AA3: a Ctrl-C during down's leave is not retried -------------------------------------------------------------

def test_an_interrupted_leave_is_not_retried(colab, monkeypatch):  # AA3
    session("dev", "m-s-1")
    joined("m-s-1", "file")
    made = _ctrl_c(monkeypatch)
    monkeypatch.setattr(tailscale, "LEAVE_RETRY_SECONDS", 0)
    left = tailscale.leave(profile(), "dev", "m-s-1")
    assert left["left"] is False and len(left["attempts"]) == 1 and len(made) == 1
    assert left["attempts"][0]["reason"] == "interrupted" and left["attempts"][0]["error"]["exitCode"] == 130


# ---- AA4: an interrupt that finds the runtime gone keeps the attempt's own cause ----------------------------------

def test_the_interrupts_error_sits_beside_the_attempts_own(colab, run_cli, monkeypatch):  # AA4
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")

    def busy(runtime, code, hook):
        raise TimeoutError()  # the prelude never starts: kernel_busy

    fake_kernel(monkeypatch, busy)
    fresh = kernel._fresh_state
    calls = []

    def fresh_state(p, n, endpoint=None, **kw):
        calls.append(n)
        if len(calls) == 2:  # the interrupt's: Colab says it is gone now
            raise GcError("runtime_gone", "gone", details=kernel._forget_gone(p, n, "m-s-1"))
        return fresh(p, n, endpoint, **kw)

    monkeypatch.setattr(kernel, "_fresh_state", fresh_state)
    monkeypatch.setattr(tailscale, "LEAVE_RETRY_SECONDS", 0)
    code, _, err, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    attempt = row["tailscale"]["attempts"][0]
    assert attempt["reason"] == "runtime_gone" and attempt["error"]["reason"] == "kernel_busy"
    assert attempt["interruptError"]["reason"] == "runtime_gone"
    assert "admin console" in attempt["interruptError"]["details"]["tailnetWarning"]
    assert "admin console" in row["tailnetWarning"] and err.count("admin console") == 1
    assert row["tailscale"]["message"].endswith(": gone")  # the interrupt's message: what ended it


# ---- AA5: a leave that found the runtime gone leaves the ledger one end record ------------------------------------

def test_down_after_a_leave_found_it_gone_writes_one_end_record(colab, run_cli, monkeypatch):  # AA5
    api = colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    _gone_at_exec(monkeypatch)
    monkeypatch.setattr(kernel, "_gone", lambda *a, **k: True)  # reclaimed between the listing and the leave
    waits = []
    verify = runtimes.verify_gone
    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: waits.append(k["wait"]) or verify(*a, **k))
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and data["runtimes"][0]["verifiedGone"] is True
    assert api.unassigned == ["m-s-1"] and waits == [5]  # still unassigned, verified briefly
    assert [e["event"] for e in _ended("m-s-1")] == ["runtime.gone"]
