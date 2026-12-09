"""Audit round 24 (Z1 = round 24, finding 1), offline."""

from gcprofile import cli, kernel, runtimes, tailscale
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, fake_kernel, profile, session  # noqa: F401
from test_round12 import _official_store, official_cli, signed_in  # noqa: F401
from test_round21 import NotFound, joined, leaves, open_joins


def _gone_at_exec(monkeypatch):
    def gone(runtime, code, hook):
        raise NotFound()

    fake_kernel(monkeypatch, gone)
    monkeypatch.setattr(kernel, "_status", lambda error: 404)


# ---- Z1: a leave that finds the runtime gone carries the one-time tailnetWarning -------------------------------------

def test_tailscale_down_on_a_reclaimed_runtime_answers_the_tailnet_warning(colab, run_cli, monkeypatch):  # Z1
    colab["alpha"] = FakeApi(proxy=False)
    session("w1", "m-s-1")
    created("m-s-1", name="w1")
    joined("m-s-1", "file", name="w1")
    _gone_at_exec(monkeypatch)
    code, _, err, data = run_cli("tailscale", "down", "w1", json_out=True)
    assert code == 1 and data["error"]["reason"] == "runtime_gone" and data["error"]["hint"]
    assert "admin console" in data["error"]["details"]["tailnetWarning"]
    assert err.count("admin console") == 1 and not open_joins()  # said once: the join is closed
    _, _, err, data = run_cli("ps", json_out=True)
    assert data["tailnetWarnings"] == [] and "admin console" not in err


def test_down_whose_leave_finds_the_runtime_gone_puts_the_warning_on_its_row(colab, run_cli, monkeypatch):  # Z1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    _gone_at_exec(monkeypatch)
    monkeypatch.setattr(kernel, "_gone", lambda *a, **k: True)  # reclaimed between the listing and the leave
    code, _, err, data = run_cli("down", "dev", json_out=True)
    row = data["runtimes"][0]
    assert "admin console" in row["tailnetWarning"] and row["tailscale"]["tailnetWarning"] == row["tailnetWarning"]
    assert row["tailscale"]["reason"] == "runtime_gone" and "closed then" in row["tailscale"]["note"]
    assert err.count("admin console") == 1 and not open_joins()


def test_a_leave_whose_interrupt_finds_the_runtime_gone_keeps_the_warning(colab, run_cli, monkeypatch):  # Z1, Z3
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
    attempts = row["tailscale"]["attempts"]
    assert len(attempts) == 1 and attempts[0]["interrupted"] is False and attempts[0]["reason"] == "runtime_gone"
    assert "admin console" in row["tailnetWarning"] and err.count("admin console") == 1 and not open_joins()


def test_interrupt_raises_only_runtime_gone(colab, monkeypatch):  # Z1, Z3
    def raising(reason):
        def fresh_state(*a, **k):
            raise GcError(reason, reason)
        return fresh_state

    monkeypatch.setattr(kernel, "_fresh_state", raising("kernel_unreachable"))
    assert kernel.interrupt(profile(), "dev") is False
    monkeypatch.setattr(kernel, "_fresh_state", raising("runtime_gone"))
    try:
        kernel.interrupt(profile(), "dev")
    except GcError as error:
        assert error.reason == "runtime_gone"
    else:
        raise AssertionError("runtime_gone was swallowed")


# ---- Z2: a `colab stop` through the pass-through is a release, not a runtime gone by itself --------------------------

def test_a_passthrough_stop_is_recorded_as_a_verified_release(colab, signed_in, monkeypatch):  # Z2
    colab["alpha"] = FakeApi("m-s-2", proxy=False)
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    created("m-s-1", name="dev")
    joined("m-s-1", "minted")
    official_cli(monkeypatch, lambda argv: _official_store().remove("dev"))
    assert cli.main(["colab", "--", "stop", "-s", "dev"]) == 0
    assert "dev" not in runtimes._local_sessions(profile())
    released = [e for e in events("runtime.release") if e["endpoint"] == "m-s-1"]
    assert len(released) == 1 and released[0]["verifiedGone"] is True and not events("runtime.gone")
    assert leaves("m-s-1")[-1]["reason"] == "runtime_released" and not open_joins()
