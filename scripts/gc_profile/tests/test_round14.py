"""Audit round 14 (O1 = round 14, finding 1), offline: the simpler session store, and what it fixes.

The official CLI is stood in for as in test_round12.py: its own plain StateStore on the profile's sessions.json,
inside a real SessionsGuard (or begin_passthrough/end_passthrough, as the guard calls them).
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gcprofile import cli, fsutil, kernel, keepalive, ledger, runtimes, upstream
from gcprofile.config import sessions_path
from gcprofile.errors import GcError
from gcprofile.sessionstore import absorb

from test_lifecycle import FakeApi, colab, created, events, fake_kernel, listing, profile, session  # noqa: F401
from test_round12 import (_entry, _gc, _gc_data, _names, _official_add, _official_store, _plain,  # noqa: F401
                          official_cli, signed_in)


def _store():
    return runtimes._store(profile())


def _endpoints() -> dict:
    return {name: state.endpoint for name, state in runtimes._local_sessions(profile()).items()}


def _state(name, endpoint, token="T"):
    from colab_cli.state import SessionState

    return SessionState(**_entry(name, endpoint, token))


def _release(name, endpoint):
    """What `down` does: the release in the ledger first, then the session."""
    ledger.record("runtime.release", profile="alpha", name=name, endpoint=endpoint, key=endpoint)
    _store().remove_if(name, endpoint)


# ---- the two-way rule ---------------------------------------------------------------------------------------------

def _full(name, endpoint, **fields):
    """An entry as the official CLI writes it back (every field)."""
    from colab_cli.state import SessionState

    return SessionState(**{**_entry(name, endpoint), **fields}).model_dump(mode="json")


def test_absorb_takes_additions_and_fresher_tokens_never_removals_or_replacements():  # round 14
    a, b = _full("a", "m-a"), _full("b", "m-b")
    none = set

    assert absorb({"a": a}, {"a": a, "b": b}, none) == {"a": a, "b": b}       # an addition
    assert absorb({"a": a, "b": b}, {"a": a}, none) == {"a": a, "b": b}       # never a removal
    assert absorb({"a": a}, {"b": b}, lambda: {"m-b"}) == {"a": a}            # never a released endpoint
    # A new runtime under a name gc_profile uses (in any case) for another: never a replacement, a name of its own.
    taken = absorb({"a": a}, {"A": _full("A", "m-new1")}, none)
    assert taken["a"] == a and taken["a-mnew1"]["endpoint"] == "m-new1" and taken["a-mnew1"]["name"] == "a-mnew1"
    # Matched by endpoint, never by name: a fresher token lands on gc_profile's name for that runtime.
    ahead = fsutil.iso(datetime.now(timezone.utc) + timedelta(hours=1))  # round 15: and still ahead
    fresher = _full("other", "m-a", token="T2", token_expires_at=ahead)
    assert absorb({"a": a}, {"other": fresher}, none)["a"]["token"] == "T2"
    older = _full("a", "m-a", token="T0", token_expires_at="2026-12-08T11:00:00Z")
    assert absorb({"a": a}, {"a": older}, none) == {"a": a}
    # A kernel id only where gc_profile has none; the official CLI's display fields as it wrote them.
    assert absorb({"a": a}, {"a": {**a, "kernel_id": "k1", "running": "exec(x)"}}, none)["a"]["kernel_id"] == "k1"
    assert absorb({"a": {**a, "kernel_id": "k2"}}, {"a": {**a, "kernel_id": "k1"}}, none)["a"]["kernel_id"] == "k2"
    asked = []
    absorb({"a": a}, {"a": a}, lambda: asked.append(1) or set())
    assert asked == []  # the ledger is read only for an endpoint gc_profile lacks


# ---- O1: a prune on one listing never kills a keep-alive -------------------------------------------------------

@pytest.mark.parametrize("listed", [True, False], ids=["still-listed", "gone"])
def test_a_session_the_official_cli_drops_is_kept_until_colab_confirms_it_gone(colab, signed_in, monkeypatch,
                                                                              capsys, listed):  # O1
    colab["alpha"] = FakeApi(*(["m-s-1", "m-s-2"] if listed else ["m-s-2"]), proxy=False)
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    # upstream sync_sessions: one listing that missed dev, and its session is pruned by name.
    official_cli(monkeypatch, lambda argv: _official_store().remove("dev"))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert _names() == ({"dev", "w2"} if listed else {"w2"})
    assert set(_plain()) == _names()  # mirrored again either way
    assert bool([e for e in events("runtime.gone") if e["endpoint"] == "m-s-1"]) is not listed
    if listed:
        assert "kept 'dev'" in capsys.readouterr().err


def test_a_keepalive_outlives_the_official_clis_prune_of_its_session(colab, signed_in, monkeypatch):  # O1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    official_cli(monkeypatch, lambda argv: _official_store().remove("dev"))
    assert cli.main(["colab", "--", "status"]) == 0
    # The supervisor stops when NAME's session is gone from a sessions file that parses: it is not.
    assert runtimes._local_sessions(profile())["dev"].endpoint == "m-s-1"


# ---- O5 / O11: the ledger is the list of what never comes back --------------------------------------------------

def test_a_stale_write_back_after_down_and_up_keeps_the_new_runtime(colab):  # O5 (round 13's N1, scenario A)
    session("x", "m-e1")
    handed = _store().begin_passthrough(require=True)  # a long pass-through
    stale = _official_store().get("x")       # the official CLI's get_session: read, then a network refresh...
    _release("x", "m-e1")                     # gc_profile down x
    session("x", "m-e2")                      # gc_profile up x: a new runtime under the name
    stale.token = "T-refreshed"
    _official_store().add(stale)              # ...and its write-back of the old x
    assert _endpoints() == {"x": "m-e2"}
    _store().end_passthrough(handed)
    assert _endpoints() == {"x": "m-e2"} and _plain()["x"]["endpoint"] == "m-e2"
    assert "tombstones" not in _gc_data()


def test_a_write_back_after_down_does_not_bring_the_session_back(colab):  # O5 (N1, scenario B)
    session("dev", "m-s-1")
    handed = _store().begin_passthrough(require=False)
    session("y", "m-f1")
    stale = _official_store().get("y")
    _release("y", "m-f1")
    _official_store().add(stale)
    _store().end_passthrough(handed)
    assert _endpoints() == {"dev": "m-s-1"} and set(_plain()) == {"dev"}


def test_a_prune_by_name_after_a_replacement_keeps_the_new_runtime(colab):  # O5 (N1, scenario C)
    session("z", "m-g1")
    handed = _store().begin_passthrough(require=False)
    _official_store().list()
    _release("z", "m-g1")
    session("z", "m-g2")
    _official_store().remove("z")  # the prune of the old z, by name, removes the new one from its file
    _store().end_passthrough(handed)
    assert _endpoints() == {"z": "m-g2"} and _plain()["z"]["endpoint"] == "m-g2"


def test_the_official_clis_own_replacement_comes_under_a_name_of_its_own_and_is_recorded(colab, signed_in,
                                                                                       monkeypatch):  # round 14
    colab["alpha"] = FakeApi("m-b")  # b's runtime is still up: the official CLI's by-name replacement is not a stop
    session("b", "m-b")
    official_cli(monkeypatch, lambda argv: (_official_store().add(_state("b", "m-b2")),
                                            _official_store().add(_state("c", "m-c")))[1])
    # Round 15: `run -s b` is refused up front; a name taken meanwhile (a parallel up) still comes this way.
    assert cli.main(["colab", "--", "run", "x.py"]) == 0
    assert _endpoints() == {"b": "m-b", "a-mb2": "m-b2", "c": "m-c"}  # nothing it created goes unnamed
    recorded = {e["endpoint"]: e for e in events("runtime.create") if e.get("purpose") == "colab"}
    assert set(recorded) == {"m-b2", "m-c"} and recorded["m-b2"]["name"] == "a-mb2"


def test_an_old_file_with_tombstones_and_a_generation_still_reads(colab):  # O11
    session("dev", "m-s-1")
    data = _gc_data()
    data.update(generation=41, tombstones={"m-old": fsutil.iso()}, base={})
    _gc().write_text(json.dumps(data), encoding="utf-8")
    assert _names() == {"dev"}
    session("w2", "m-s-2")
    assert set(_gc_data()) == {"format", "generation", "sessions"}  # no tombstones written back


def test_released_endpoints_outlast_a_compaction_for_keep_recent(isolated, monkeypatch):  # O5
    old = fsutil.iso(datetime.now(timezone.utc) - ledger.KEEP_RECENT - timedelta(days=1))
    recent = fsutil.iso(datetime.now(timezone.utc) - timedelta(days=5))  # past the old two days
    path = isolated.parent / "ledger.jsonl"
    monkeypatch.setattr("gcprofile.ledger.ledger_path", lambda: path)
    rows = []
    for endpoint, at in (("m-old", old), ("m-recent", recent)):
        rows += [{"event": "runtime.create", "at": at, "endpoint": endpoint, "key": endpoint},
                 {"event": "runtime.release", "at": at, "endpoint": endpoint, "key": endpoint}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    ledger.record("profile.change", note="compact now")
    assert ledger.released_endpoints() == {"m-recent"}
    assert ledger.KEEP_RECENT >= timedelta(days=7)


def test_adopt_brings_back_a_runtime_the_ledger_called_gone(colab, run_cli):  # round 14: only gc_profile's own write
    colab["alpha"].live = [listing("m-s-1")]
    created("m-s-1", name="dev")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    code, _, _, data = run_cli("adopt", "m-s-1", "--name", "dev", json_out=True)
    assert code == 0 and _endpoints() == {"dev": "m-s-1"}


# ---- O12: no journal on disk; old ones go ------------------------------------------------------------------------

def test_a_passthrough_leaves_nothing_on_disk_and_sweeps_old_journals(colab, signed_in, monkeypatch):  # O12
    session("dev", "m-s-1")
    folder = sessions_path("alpha").parent
    journals = folder / "sessions.passthroughs"
    journals.mkdir()
    (journals / "dead.json").write_text(json.dumps({"id": "dead", "pid": 2 ** 30, "command": "stop"}),
                                        encoding="utf-8")
    during = []
    official_cli(monkeypatch, lambda argv: during.append(sorted(p.name for p in folder.iterdir())))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert not journals.exists()
    assert during == [sorted(p.name for p in folder.iterdir())]  # nothing more while it ran than after
    # An old journal never witnesses a removal: a session missing from the plain file stays.
    data = _plain()
    del data["dev"]
    sessions_path("alpha").write_text(json.dumps(data), encoding="utf-8")
    assert _names() == {"dev"}


# ---- the one-time import, and no backup --------------------------------------------------------------------------

def test_a_profile_never_migrated_reads_its_plain_file_as_it_is(colab):  # round 14 (acct2)
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = Path(str(path) + ".bak")
    path.write_text(json.dumps({"a": _entry("a", "m-a")}), encoding="utf-8")
    backup.write_text(json.dumps({"a": _entry("a", "m-stopped"), "b": _entry("b", "m-b")}), encoding="utf-8")
    os.utime(backup, (time.time() + 60, time.time() + 60))  # newer: still never read
    assert _endpoints() == {"a": "m-a"} and not _gc().exists()  # a read writes nothing
    session("w2", "m-s-2")
    assert set(_gc_data()["sessions"]) == {"a", "w2"} and not backup.exists()  # imported; the backup is gone
    path.write_text('{"a": {"na', encoding="utf-8")
    assert _names() == {"a", "w2"}  # from now on gc_profile's copy decides


def test_a_torn_plain_file_with_no_copy_of_ours_is_unreadable(colab):  # round 14
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"a": {"na', encoding="utf-8")
    Path(str(path) + ".bak").write_text(json.dumps({"a": _entry("a", "m-a")}), encoding="utf-8")
    assert _store().sessions_or_none() is None
    path.write_text("  ", encoding="utf-8")
    assert _store().sessions_or_none() == {}  # blank: none yet


# ---- a damaged copy of ours: sessions_unreadable, then ps --repair ------------------------------------------------

def test_a_damaged_copy_is_unreadable_and_ps_repair_rebuilds_it(colab, run_cli):  # round 14
    colab["alpha"].live = [listing("m-s-1"), listing("m-s-2"), listing("m-x")]
    session("dev", "m-s-1")
    created("m-s-2", name="w2")  # a runtime the ledger knows by name, missing from the plain file too
    _gc().write_text("{", encoding="utf-8")
    with pytest.raises(GcError) as caught:
        session("w3", "m-s-3")
    assert caught.value.reason == "sessions_unreadable" and "ps --repair" in caught.value.hint
    code, _, _, data = run_cli("up", "w3", json_out=True)
    assert code == 1 and data["error"]["reason"] == "sessions_unreadable" and colab["alpha"].assigned == []
    _, _, _, doctor = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in doctor["checks"] if c["check"] == "session store alpha")
    assert check["state"] == "warn" and "ps --repair" in check["fix"]
    code, _, err, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and "aside" in err
    assert _endpoints() == {"dev": "m-s-1", "w2": "m-s-2"}  # the plain file's, and the ledger's by name
    assert {r["endpoint"]: r["name"] for r in data["runtimes"]} == {"m-s-1": "dev", "m-s-2": "w2", "m-x": None}
    [aside] = _gc().parent.glob("sessions.gc.json.damaged-*")  # round 15: a unique name
    assert aside.read_text(encoding="utf-8") == "{"
    _, _, _, doctor = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in doctor["checks"] if c["check"] == "session store alpha")
    assert check["state"] == "warn" and "sessions.gc.json.damaged" in check["detail"]


def test_ps_repair_with_no_file_that_parses_starts_from_the_ledger(colab, run_cli):  # round 14
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    for path in (sessions_path("alpha"), _gc()):
        path.write_text("{", encoding="utf-8")
    code, _, _, _ = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and _endpoints() == {"dev": "m-s-1"}


# ---- O2 / O6: the official CLI's words, read by its own parser ---------------------------------------------------

@pytest.mark.parametrize("words", [["-c", "x.json", "new"], ["--client-oauth-config=x.json", "sessions"],
                                   ["--config", "other.json", "sessions"], ["--public-api", "exec", "-s", "dev"],
                                   ["--no-public-api", "new"]])
def test_options_that_change_the_sessions_file_client_or_backend_are_refused(colab, signed_in, monkeypatch,
                                                                             capsys, words):  # O2, O6
    ran = official_cli(monkeypatch, lambda argv: None)
    monkeypatch.setattr(upstream, "_tee", lambda p, argv, env: ran.append(argv) or (0, ""))
    assert cli.main(["colab", "--", *words]) == 2 and ran == []
    assert "cannot be given to the official CLI" in capsys.readouterr().err


def test_the_command_is_found_past_global_options_and_aliases(colab, signed_in, monkeypatch):  # O2
    assert upstream.command_word(["--auth", "adc", "--logtostderr", "start", "-s", "x"]) == "new"
    assert upstream.command_word(["ssh", "dev", "--", "ls", "-c", "x"]) == "ssh"
    assert upstream.command_word(["--", "new"]) == "new" and upstream.command_word([]) is None
    # `start` is `new`: the assign lock, budget, cooldown and cap, and the guard's recovery.
    teed = []
    monkeypatch.setattr(upstream, "_tee", lambda p, argv, env: teed.append((argv, env)) or (0, ""))
    checked = []
    monkeypatch.setattr("gcprofile.throttle.check", lambda p: checked.append(p.name))
    assert cli.main(["colab", "--", "--auth", "adc", "start", "-s", "x"]) == 0
    assert checked == ["alpha"] and teed[0][1] == {"COLAB_CLI_ASSIGN_RETRIES": "0"}
    # `update` stays blocked behind a global option too.
    official_cli(monkeypatch, lambda argv: None)
    assert cli.main(["colab", "--", "--logtostderr", "update"]) == 2


def test_the_recorded_backend_is_the_one_the_profile_runs_the_official_cli_on(colab, signed_in, monkeypatch):  # O6
    from gcprofile.config import Config

    assert upstream.profile_env(Config.load().resolve("alpha"))["COLAB_CLI_PUBLIC_API"] == "0"
    assert upstream.PASSTHROUGH_BACKEND == "tunnel"
    monkeypatch.setattr(upstream, "PASSTHROUGH_BACKEND", "public")
    official_cli(monkeypatch, lambda argv: _official_add("gpu", "m-g-1"))
    assert cli.main(["colab", "--", "run", "x.py"]) == 0
    assert [e["backend"] for e in events("runtime.create") if e.get("purpose") == "colab"] == ["public"]


# ---- O3: an exec's session writes never decide its result --------------------------------------------------------

def test_an_exec_writes_no_running_marker_and_survives_a_failed_kernel_id_write(two_profiles, monkeypatch,
                                                                                capsys):  # O3
    writes = []

    def update_if(name, endpoint=None, **fields):
        writes.append(fields)
        raise GcError("sessions_write_failed", "held open")

    def behaviour(runtime, code, hook):
        if code == kernel.PRELUDE:
            runtime.on_kernel("k-1")  # the kernel started: its id is recorded, best effort
            return []
        hook({"output_type": "stream", "name": "stdout", "text": "ok\n"})
        return []

    fake_kernel(monkeypatch, behaviour)
    store, _state_ = kernel._fresh_state(profile(), "dev")
    store.update_if = update_if
    real_class = kernel._runtime_class()

    class Runtime(real_class):
        def __init__(self, url, token, **kwargs):
            super().__init__(url, token, **kwargs)
            self.on_kernel = kwargs["on_kernel_started"]

    monkeypatch.setattr(kernel, "_runtime_class", lambda: Runtime)
    result = kernel.execute(profile(), "dev", "print('ok')")
    assert result.exit_code == 0 and result.stdout == "ok\n"
    assert writes == [{"kernel_id": "k-1"}]  # no `running` marker, before or after
    assert "could not record the kernel id" in capsys.readouterr().err


# ---- O4: adopt confirms a runtime recorded unnamed ---------------------------------------------------------------

def test_adopt_names_an_unconfirmed_passthrough_runtime_so_it_is_gc_profiles(colab, run_cli):  # O4
    colab["alpha"].live = [listing("m-s-9")]
    ledger.record("runtime.create", profile="alpha", endpoint="m-s-9", key="m-s-9", backend="tunnel",
                  purpose="passthrough", unconfirmed=True)
    code, _, _, _ = run_cli("adopt", "m-s-9", "--name", "found", json_out=True)
    assert code == 0
    latest = runtimes._created("m-s-9")
    assert latest["name"] == "found" and not latest.get("unconfirmed")
    # Now ps --repair, missing_sessions and down --all treat it as gc_profile's.
    _store().remove_if("found", "m-s-9")
    assert runtimes.missing_sessions(profile(), colab["alpha"].live, {}) == [{"name": "found", "endpoint": "m-s-9"}]
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert code == 0 and colab["alpha"].unassigned == ["m-s-9"]


# ---- O8: a token refresh that lands on nothing -------------------------------------------------------------------

@pytest.mark.parametrize("then", ["replaced", "removed"])
def test_a_token_refresh_raced_by_down_or_up_never_goes_on_with_the_old_session(colab, monkeypatch, then):  # O8
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    store = _store()
    store.update_if("dev", token_expires_at=None)  # unknown expiry: refreshed from the listing
    real = FakeApi.refresh_proxy

    def refresh(api, endpoint, url=None):
        live = real(api, endpoint, url=url)
        if then == "replaced":
            _release("dev", "m-s-1")
            session("dev", "m-s-2")
        else:
            _release("dev", "m-s-1")
        return live

    monkeypatch.setattr(FakeApi, "refresh_proxy", refresh)
    with pytest.raises(GcError) as caught:
        kernel._fresh_state(profile(), "dev")
    assert caught.value.reason == {"replaced": "session_replaced", "removed": "session_not_found"}[then]
    assert store.get("dev") is None or store.get("dev").endpoint == "m-s-2"


# ---- O10: damaged records set aside are swept by start too ------------------------------------------------------

def test_start_sweeps_old_damaged_records(colab, monkeypatch):  # O10
    from gcprofile import spawn

    session("dev", "m-s-1")
    folder = keepalive._dir(profile())
    old = folder / "gone.json.damaged-20261001T000000Z"
    old.write_text("{", encoding="utf-8")
    ancient = time.time() - 31 * 86400
    os.utime(old, (ancient, ancient))
    # A pid that runs nothing: never this test's own process.
    monkeypatch.setattr(spawn, "spawn_detached", lambda argv, **kwargs: {"pid": 4000001, "path": "detached"})
    keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert not old.exists()


# ---- O13: the README's cut-short list is MAY_ASSIGN --------------------------------------------------------------

def test_the_readme_names_every_command_whose_cut_short_write_is_recovered():  # O13
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| `colab -- ARGS...`"))
    recovered = row[row.index("its write cut short"):].split(" is recorded")[0]
    assert all(f"`{command}`" in recovered for command in upstream.MAY_ASSIGN), recovered
