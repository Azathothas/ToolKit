"""The platform's own tunnel as one more way to a lease: when it is used, what it never does, and how it looks."""

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_dial import dialed, proven, refusal  # noqa: F401
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli, compute_dial
from dot_bridge import compute_admission as admission
from dot_bridge import compute_calls as calls
from dot_bridge import compute_guest_tailnet as tailnet
from dot_bridge import compute_keys as keys
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_platform as platform
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport
from dot_bridge.compute_socket import Unreachable
from dot_bridge.errors import AuthError, BridgeError
from dot_bridge.runtime_env import CodexCandidate

AWAY = Unreachable("no answer from the portal (gaierror). Check the network")
OPENED = SimpleNamespace(name="tunnel")
UNOPENED = platform.Stream._unopened
UNOPENED_FAULT = platform.unreachable("No.")


@pytest.fixture
def clock(monkeypatch):
    """Waiting costs nothing here, but it counts."""
    now = SimpleNamespace(slept=0.0)
    real = time.monotonic
    fake = SimpleNamespace(**{k: getattr(time, k) for k in ("time", "gmtime", "strftime")})
    fake.monotonic = lambda: real() + now.slept
    fake.sleep = lambda s: setattr(now, "slept", now.slept + s)
    monkeypatch.setattr(session, "time", fake)
    return now


@pytest.fixture
def tunnel(lease, dialed, clock, monkeypatch):  # noqa: F811
    """A lease with a counted portal, a counted proof and a counted tunnel. `pumped` is what the login got."""
    seen = SimpleNamespace(m=lease.m, portal=dialed.portal, live=dialed.live, clock=clock, pumped=[])
    seen.connect = Mock(return_value=OPENED)
    monkeypatch.setattr(platform, "connect", seen.connect)
    monkeypatch.setattr(transport, "pump", lambda ws, *stdio: seen.pumped.append(ws))
    seen.record = lambda: lease.m.record(HANDLE)["compute"]
    return seen


# --- a portal that fails ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault, word",
    [
        (AWAY, "service_unreachable"),
        (refusal(502), "machine_offline"),
        (refusal(403), "portal_refused"),
        (refusal(404), "portal_missing"),
        (ImportError("needs python-socks"), "missing_package"),
    ],
    ids=["no network to the portal", "502", "403", "404", "a SOCKS proxy"],
)
@pytest.mark.parametrize("age", [5, 100])
def test_a_login_goes_on_when_the_portal_fails(lease, tunnel, capsys, fault, word, age):  # noqa: F811
    proven(lease, age)
    tunnel.portal.side_effect = fault
    assert session.run_proxy(tunnel.m, HANDLE) == 0 and tunnel.pumped == [OPENED]
    said = capsys.readouterr().err.splitlines()
    assert said[-1] == f"dot_bridge compute proxy: the portal failed ({word}). Using the platform route."
    assert "proof" in tunnel.record()


def test_a_portal_that_works_costs_nothing_more(lease, tunnel, monkeypatch):  # noqa: F811
    proven(lease, 5)
    asked = Mock(side_effect=AssertionError("a program was looked for"))
    monkeypatch.setattr(platform, "program_argv", asked)
    assert session.run_proxy(tunnel.m, HANDLE) == 0 and tunnel.pumped == ["socket"]
    assert tunnel.connect.call_count == 0 and "platform" not in tunnel.record()


@pytest.mark.parametrize("fault, code", [(AWAY, 75), (refusal(502), 75), (refusal(404), 77)])
def test_when_both_fail_the_portal_has_the_last_word(lease, tunnel, capsys, fault, code):  # noqa: F811
    """The exit code is the one of before. The other way says its reason in a line above."""
    proven(lease, 5)
    tunnel.portal.side_effect = fault
    tunnel.connect.side_effect = platform.unreachable("HTTP 503: the platform's tunnel does not reach the machine now.")
    assert session.run_proxy(tunnel.m, HANDLE) == code
    *before, last = capsys.readouterr().err.splitlines()
    assert sum("the platform route failed too: platform_unreachable: HTTP 503" in line for line in before) == 1
    assert last.startswith("dot_bridge compute proxy: " + session.failure(fault)[0])
    assert tunnel.pumped == []


def test_the_portal_gets_the_rest_of_the_time_after_a_failed_tunnel(lease, tunnel):  # noqa: F811
    proven(lease, 5)
    tunnel.portal.side_effect = lambda *a, **k: "socket" if tunnel.clock.slept > 30 else (_ for _ in ()).throw(AWAY)
    tunnel.connect.side_effect = platform.unreachable("No.")
    assert session.run_proxy(tunnel.m, HANDLE) == 0 and tunnel.pumped == ["socket"]


def test_without_the_program_nothing_is_said_about_it(lease, tunnel, capsys):  # noqa: F811
    proven(lease, 5)
    tunnel.portal.side_effect = refusal(404)
    missing = BridgeError("No.", code="environment_unverified", details={"reason": "tunnel_program_missing"})
    tunnel.connect.side_effect = missing
    assert session.run_proxy(tunnel.m, HANDLE) == 77
    assert len(capsys.readouterr().err.splitlines()) == 1


@pytest.mark.parametrize("why", ["--route portal", "certify", "export", "host"])
def test_who_names_the_portal_or_checks_it_gets_no_other_way(lease, tunnel, monkeypatch, why):  # noqa: F811
    row = proven(lease, 5)
    route, options = "portal" if why == "--route portal" else "auto", {}
    if why == "host":
        row["compute"].update(host_ssh={"port": 2222}, host_setup={"ok": True}, guest_options={"net": "podnet"})
        options, kind = {"host_plane": True}, "host"
    else:
        kind = why
    if why != "--route portal":
        monkeypatch.setenv(session.TICKET_ENV, admission.issue(row["compute"], kind))
    lease.m._store(HANDLE, row)
    tunnel.portal.side_effect = AWAY
    assert session.run_proxy(tunnel.m, HANDLE, route, **options) == 75
    assert tunnel.connect.call_count == 0 and tunnel.pumped == []


# --- by its name ----------------------------------------------------------------------------------------------------


def test_by_name_the_portal_is_not_touched(lease, tunnel):  # noqa: F811
    proven(lease, 5)
    assert session.run_proxy(tunnel.m, HANDLE, "platform") == 0 and tunnel.pumped == [OPENED]
    assert tunnel.portal.call_count == 0


@pytest.mark.parametrize(
    "status, code, word",
    [
        (b"400", 77, "platform_refused"),
        (b"401", 77, "platform_refused"),
        (b"404", 75, "platform_unreachable"),
        (b"503", 75, "platform_unreachable"),
    ],
)
def test_a_failure_of_this_way_says_nothing_about_the_lease(lease, tunnel, capsys, status, code, word):  # noqa: F811
    """404 also comes while a machine starts again, and 503 also after its end."""
    before = proven(lease, 5)["compute"]
    said = SimpleNamespace(said=b"Error: WebSocket upgrade rejected with status " + status, late=False)
    tunnel.connect.side_effect = lambda *a, **k: (_ for _ in ()).throw(UNOPENED(said, 20))
    assert session.run_proxy(tunnel.m, HANDLE, "platform") == code
    last = capsys.readouterr().err.splitlines()[-1]
    assert last.startswith(f"dot_bridge compute proxy: {word}: HTTP {status.decode()}: ")
    member = tunnel.record()
    assert member["proof"] == before["proof"] and member.get("admission_revision", 0) == 0


def test_a_pc_without_the_program_says_so(lease, dialed, capsys):  # noqa: F811
    proven(lease, 5)
    assert session.run_proxy(lease.m, HANDLE, "platform") == 78
    assert "compute proxy: tunnel_program_missing: " in capsys.readouterr().err


def test_a_machine_that_started_again_is_named(lease, tunnel, capsys):  # noqa: F811
    """The platform's server is there again, and the one of the lease is not yet. The proof says why."""
    proven(lease, 100)
    tunnel.connect.side_effect = platform.unreachable("stdio forwarding failed")
    tunnel.live.side_effect = session.Restarted("Again.", code="lease_restarted", details={"reason": "restarted"})
    assert session.run_proxy(tunnel.m, HANDLE, "platform") == 75
    assert "compute proxy: lease_restarted: " in capsys.readouterr().err.splitlines()[-1]


# --- the pause ------------------------------------------------------------------------------------------------------


@pytest.fixture
def dialer(lease, monkeypatch):  # noqa: F811
    """The real `connect` with a stand-in for the stream. `fault` is what each start ends with."""
    seen = SimpleNamespace(m=lease.m, starts=[], fault=platform.unreachable("No answer."), now=time.time())

    def stream(argv, env, limit, started):
        seen.starts.append(limit)
        if seen.fault:
            raise seen.fault
        return OPENED

    monkeypatch.setattr(platform, "Stream", stream)
    monkeypatch.setattr(platform, "program_argv", lambda home: ["client"])
    monkeypatch.setattr(platform, "tunnel_home", lambda auth, home, renew=True: (auth.read(), home)[1])
    fake = SimpleNamespace(time=lambda: seen.now, monotonic=time.monotonic, sleep=lambda s: None)
    monkeypatch.setattr(platform, "time", fake)
    seen.row = proven(lease, 5)
    seen.member = lambda: lease.m.record(HANDLE)["compute"]

    def closed(check=None, stumbled=None):
        raise seen.portal

    def login():
        return platform.race(lease.m, HANDLE, lease.m.record(HANDLE), time.monotonic() + 100, closed)

    def fails():
        with pytest.raises(ConnectionError) as fault:
            login()
        assert fault.value is AWAY

    seen.login, seen.fails, seen.portal = login, fails, AWAY
    return seen


def test_a_failure_pauses_this_way_and_each_further_one_doubles_the_pause(dialer):
    pauses = []
    for _ in range(9):
        dialer.fails()
        assert len(dialer.starts) == 1
        dialer.starts.clear()
        note = dialer.member()["platform"]
        pauses.append(round(note["paused_until"] - dialer.now))
        dialer.now = note["paused_until"] - 1
        dialer.fails()
        assert dialer.starts == []  # Nothing is tried in the pause.
        dialer.now += 2
    assert pauses == [60, 120, 240, 480, 600, 600, 600, 600, 600]


def test_one_dropped_login_pauses_nothing(dialer):
    """Many logins began at once, and the server dropped this one. The others came through."""
    dialer.fault = None
    platform.dialed(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    dialer.fault, good = platform.unreachable("Connection closed"), dialer.member()["platform"]
    dialer.fails()
    assert dialer.member()["platform"] == good and not platform.paused(dialer.member())
    dialer.now += 61
    dialer.fails()
    assert platform.paused(dialer.member())


def test_failures_of_long_ago_do_not_count(dialer):
    for _ in range(6):
        dialer.fails()
        dialer.now = dialer.member()["platform"]["paused_until"] + 1
    assert dialer.member()["platform"]["fails"] == 6
    dialer.now += platform.AGED_S
    dialer.fails()
    note = dialer.member()["platform"]
    assert note["fails"] == 1 and round(note["paused_until"] - dialer.now) == 60


def test_a_pause_of_another_clock_does_not_count(dialer):
    dialer.now += 86400
    dialer.fails()
    dialer.now -= 86400
    assert not platform.paused(dialer.member())


@pytest.mark.parametrize(
    "said, late, limit, starts",
    [
        (b"kex_exchange_identification: Connection closed by remote host", False, 5, 3),
        (b"kex_exchange_identification: Connection closed by remote host", False, 0, 1),
        (b"Error: WebSocket upgrade rejected with status 404", False, 5, 1),
        (b"Error: WebSocket upgrade rejected with status 401", False, 5, 1),
        (b"", True, 5, 1),
    ],
    ids=["dropped", "ended later", "404", "401", "no answer"],
)
def test_only_a_login_that_the_server_dropped_comes_back(dialer, monkeypatch, said, late, limit, starts):
    """The tunnel's own answer is the same a second later, and asking again would cost time."""
    monkeypatch.setattr(platform, "DROPPED_S", limit)
    dialer.fault = UNOPENED(SimpleNamespace(said=said, late=late), 20)
    dialer.fails()
    assert len(dialer.starts) == starts


def test_status_and_ls_name_a_portal_that_fails(dialer):
    dialer.fault = None
    dialer.portal = refusal(404)
    dialer.login()
    row = dialer.m.record(HANDLE)
    assert admission.derive(dialer.m, HANDLE, row)["routes"]["platform"]["portal_failed"] == "portal_missing"
    text = "The portal failed when a login last used it (portal_missing). Logins use the platform route."
    assert text in lifecycle.projection(dialer.m.home, HANDLE, row)["warning"]
    # A login that starts with this route says nothing about the portal.
    dialer.now += 40
    platform.dialed(dialer.m, HANDLE, row, time.monotonic() + 100)
    row = dialer.m.record(HANDLE)
    assert text in lifecycle.projection(dialer.m.home, HANDLE, row)["warning"]
    row["compute"]["platform"]["portal_failed_at"] -= platform.LONGEST_PAUSE_S
    assert "portal failed" not in (lifecycle.projection(dialer.m.home, HANDLE, row).get("warning") or "")


def test_a_success_ends_the_pause(dialer):
    dialer.fails()
    dialer.fault = None
    assert platform.dialed(dialer.m, HANDLE, dialer.row, time.monotonic() + 100) is OPENED  # By its name it is tried.
    assert dialer.member()["platform"] == {"ok": True, "at": dialer.now, "reason": "connected"}
    assert dialer.login() is OPENED


def test_tries_within_one_pause_count_once(dialer):
    """A login by the name of the route repeats for a minute."""
    for _ in range(5):
        with pytest.raises(BridgeError):
            platform.dialed(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    assert dialer.member()["platform"]["fails"] == 1


def test_a_refused_account_is_asked_again_only_after_the_longest_pause(dialer):
    dialer.fault = BridgeError("No.", code="environment_unverified", details={"reason": "platform_refused"})
    dialer.fails()
    note = dialer.member()["platform"]
    assert note["reason"] == "platform_refused" and round(note["paused_until"] - dialer.now) == 600


def test_a_success_is_written_down_only_now_and_then(dialer, monkeypatch):
    """40 logins at the same moment would wait for each other here."""
    dialer.fault = None
    stored = Mock(side_effect=dialer.m._store)
    monkeypatch.setattr(dialer.m, "_store", stored)
    for later in (0, 1, 20, 70):
        row = dialer.m.record(HANDLE)
        dialer.now += later
        platform.dialed(dialer.m, HANDLE, row, time.monotonic() + 100)
    assert stored.call_count == 2


# --- the race ---------------------------------------------------------------------------------------------------------


class Opened:
    """An open connection of one of the two routes."""

    def __init__(self, name):
        self.name, self.ended = name, threading.Event()

    def close(self):
        pass

    def stop(self):
        self.ended.set()


class Way:
    """A route that opens, or fails with `fault`, after `seconds`."""

    def __init__(self, name, seconds=0.0, fault=None):
        self.seconds, self.fault, self.opened, self.calls = seconds, fault, Opened(name), 0
        self.abandon = Mock()

    def __call__(self, *args, started=lambda stream: None, **options):
        self.calls += 1
        started(self)
        time.sleep(self.seconds)
        if self.fault:
            raise self.fault
        return self.opened


@pytest.fixture
def race(lease, dialed, monkeypatch):  # noqa: F811
    """`compute proxy` with two stand-ins and real time, at a third of the real limits."""
    proven(lease, 5)
    seen = SimpleNamespace(m=lease.m, pumped=[], live=dialed.live)

    def run(tunnel, portal):
        seen.tunnel, seen.portal = tunnel, portal
        monkeypatch.setattr(platform, "connect", tunnel)
        monkeypatch.setattr(transport, "portal_socket", portal)
        begun = time.monotonic()
        code = session.run_proxy(lease.m, HANDLE)
        seen.took = time.monotonic() - begun
        return code

    def portal_failed(ago):
        row = lease.m.record(HANDLE)
        seen = {"portal_failed": "machine_offline", "portal_failed_at": time.time() - ago}
        row["compute"]["platform"] = {"ok": True, "at": time.time() - ago, "reason": "connected", **seen}
        lease.m._store(HANDLE, row)

    seen.portal_failed = portal_failed
    monkeypatch.setattr(platform, "BESIDE_S", 1.0)
    monkeypatch.setattr(platform, "SLOW_S", 1.5)
    monkeypatch.setattr(session.time, "sleep", time_sleep)
    monkeypatch.setattr(transport, "pump", lambda ws, *stdio: seen.pumped.append(ws.name))
    seen.run, seen.note = run, lambda: lease.m.record(HANDLE)["compute"].get("platform")
    return seen


time_sleep = time.sleep


def test_a_portal_that_opens_in_time_is_alone(race):
    assert race.run(Way("tunnel"), Way("portal", 0.5)) == 0
    assert race.pumped == ["portal"] and race.tunnel.calls == 0 and race.note() is None


@pytest.mark.parametrize(
    "fault, word",
    [(AWAY, "service_unreachable"), (refusal(503), "machine_offline"), (refusal(404), "portal_missing")],
    ids=["cannot be reached", "503", "404"],
)
def test_a_portal_that_fails_costs_no_time(race, capsys, fault, word):
    assert race.run(Way("tunnel"), Way("portal", fault=fault)) == 0
    assert race.pumped == ["tunnel"] and race.took < 1.0 and race.note()["portal_failed"] == word
    said = capsys.readouterr().err.splitlines()
    assert said == [f"dot_bridge compute proxy: the portal failed ({word}). Using the platform route."]


def test_a_portal_that_hangs_gets_company(race, capsys):
    """It took the connection and never answered. That cost 42 seconds, and then 20 for each login."""
    assert race.run(Way("tunnel", 0.3), Way("portal", 4.0, AWAY)) == 0
    assert race.pumped == ["tunnel"] and 1.0 <= race.took < 3.0 and race.note()["portal_failed"] == "portal_slow"
    assert "the portal failed (portal_slow)" in capsys.readouterr().err
    assert race.run(Way("tunnel", 0.3), Way("portal", 4.0, AWAY)) == 0
    assert race.portal.calls == 0 and race.took < 1.0 and capsys.readouterr().err == ""


def test_after_some_minutes_the_portal_is_first_again(race):
    race.portal_failed(platform.LATELY_S - 9)
    assert race.run(Way("tunnel"), Way("portal")) == 0 and race.portal.calls == 0
    race.portal_failed(platform.LATELY_S + 9)
    assert race.run(Way("tunnel"), Way("portal")) == 0 and race.tunnel.calls == 0
    assert race.pumped == ["tunnel", "portal"]
    assert race.note()["ok"] is True and "portal_failed" not in race.note()  # So nobody is warned any more.


def test_a_portal_that_is_full_is_no_fault(race, capsys):
    """The relay takes four connections. Many logins at once would each say that the portal failed."""
    assert race.run(Way("tunnel"), Way("portal", fault=refusal(429))) == 0
    assert race.pumped == ["tunnel"] and race.took < 1.0 and capsys.readouterr().err == ""
    row = race.m.record(HANDLE)
    assert "portal failed" not in (lifecycle.projection(race.m.home, HANDLE, row).get("warning") or "")
    assert race.run(Way("tunnel"), Way("portal")) == 0 and race.portal.calls == 0  # It is still full.


@pytest.mark.parametrize(
    "reason", ["platform_unreachable", "platform_refused", "tunnel_program_missing", "platform_crowded"]
)
def test_a_tunnel_that_was_first_and_fails_costs_no_time(race, reason):
    code = (
        "upstream_unavailable" if reason in ("platform_unreachable", "platform_crowded") else "environment_unverified"
    )
    fault = BridgeError("No.", code=code, details={"reason": reason})
    race.portal_failed(200)
    assert race.run(Way("tunnel", fault=fault), Way("portal")) == 0
    assert race.pumped == ["portal"] and race.took < 1.0
    # A PC without the program and many logins at once say nothing about the route.
    good = reason in ("tunnel_program_missing", "platform_crowded")
    assert race.note()["reason"] == ("connected" if good else reason)


def test_a_tunnel_that_loses_against_a_good_portal_is_not_blamed(race):
    assert race.run(Way("tunnel", 3.0), Way("portal", 1.6)) == 0
    assert race.pumped == ["portal"] and race.tunnel.calls == 1 and race.note() is None
    assert race.tunnel.abandon.call_count == 1 and race.tunnel.opened.ended.wait(9)


def test_a_tunnel_that_stays_silent_is_left_out_for_a_while(race):
    assert race.run(Way("tunnel", 6.0), Way("portal", 3.0)) == 0
    assert race.pumped == ["portal"] and race.took < 5.0
    assert race.note()["reason"] == "platform_slow" and race.note()["paused_until"] > time.time()
    assert race.run(Way("tunnel"), Way("portal", 1.5)) == 0 and race.tunnel.calls == 0


def test_the_first_open_route_wins_also_when_both_are_on_their_way(race):
    assert race.run(Way("tunnel", 0.8), Way("portal", 4.0)) == 0
    assert race.pumped == ["tunnel"] and race.portal.calls == 1 and race.took < 4.0
    assert race.note()["ok"] is True and race.portal.opened.ended.wait(9)


def test_the_tries_of_the_portal_end_when_the_tunnel_is_open(race):
    assert race.run(Way("tunnel", 2.0), Way("portal", fault=AWAY)) == 0
    calls = race.portal.calls
    time_sleep(2.5)
    assert calls > 1 and race.portal.calls == calls


def test_a_portal_that_comes_back_wins_against_a_slow_tunnel(race):
    portal = Way("portal", fault=AWAY)
    threading.Timer(0.5, setattr, (portal, "fault", None)).start()
    assert race.run(Way("tunnel", 4.0), portal) == 0
    assert race.pumped == ["portal"] and portal.calls > 1 and race.took < 3.0


def test_a_machine_that_was_replaced_ends_the_login_at_once(race, capsys):
    """The proof after a failed portal is final. The tunnel, which is still on its way, cannot change it."""
    row = race.m.record(HANDLE)
    row["compute"]["proof"].update({clock: row["compute"]["proof"][clock] - 100 for clock in ("wall", "mono")})
    race.m._store(HANDLE, row)
    changed = {"reason": "replaced", "changed": ["host_key"]}
    race.live.side_effect = session.Replaced("Replaced.", code="environment_replaced", details=changed)
    assert race.run(Way("tunnel", 5.0), Way("portal", fault=refusal(404))) == 77
    assert race.took < 4.0 and race.pumped == [] and race.tunnel.abandon.call_count == 1
    assert "environment_replaced" in capsys.readouterr().err


def test_the_loser_never_reports_before_the_winner(monkeypatch):
    """Then its end looked like a fault of the platform route, and paused it."""
    real = platform.queue.SimpleQueue

    class Queue:
        def __init__(self):
            self.real, self.get = real(), None

        def put(self, item):
            time_sleep(0 if isinstance(item[1], Exception) else 0.3)
            self.real.put(item)

    monkeypatch.setattr(platform.queue, "SimpleQueue", Queue)
    lanes = platform.Lanes()

    def asks():
        while True:
            lanes.check()
            time_sleep(0.01)

    lanes.enter(platform.ROUTE, asks)
    lanes.enter(platform.PORTAL, lambda: "open")
    assert lanes.results.real.get(timeout=9) == (platform.PORTAL, "open")
    name, fault = lanes.results.real.get(timeout=9)
    assert name == platform.ROUTE and isinstance(fault, platform.Superseded)


def test_ctrl_c_ends_a_tunnel_that_is_on_its_way(race, monkeypatch):
    """It runs in a session of its own and hears nothing of Ctrl-C. It stayed for up to 20 seconds."""
    real = platform.queue.SimpleQueue

    class Queue:
        def __init__(self):
            self.real, self.until = real(), time.monotonic() + 1.5
            self.put = self.real.put

        def get(self, timeout):
            if time.monotonic() > self.until:
                raise KeyboardInterrupt
            return self.real.get(timeout=timeout)

    monkeypatch.setattr(platform.queue, "SimpleQueue", Queue)
    assert race.run(Way("tunnel", 4.0), Way("portal", 4.0)) == session.INTERRUPTED
    assert race.pumped == [] and race.tunnel.abandon.call_count == 1


def test_no_tunnel_starts_when_the_portal_opened_during_the_version_check(race, monkeypatch):
    """The end of a short command then left the tunnel on Linux for up to 20 seconds."""
    stream, real, checked = Mock(side_effect=AssertionError("too late")), platform.connect, threading.Event()

    def version(home):
        time_sleep(1.0)
        checked.set()
        return ["client"]

    monkeypatch.setattr(platform, "program_argv", version)
    monkeypatch.setattr(platform, "tunnel_home", lambda auth, home, renew: home)
    monkeypatch.setattr(platform, "Stream", stream)
    assert race.run(real, Way("portal", 1.4)) == 0
    assert race.pumped == ["portal"] and checked.wait(5)
    time_sleep(0.5)
    assert stream.call_count == 0 and race.note() is None


def test_when_both_fail_the_portal_says_why(race, capsys):
    fault = platform.unreachable("HTTP 503: no.")
    assert race.run(Way("tunnel", 0.5, fault), Way("portal", fault=refusal(404))) == 77
    assert "compute proxy: portal_missing: " in capsys.readouterr().err.splitlines()[-1]
    assert race.pumped == [] and race.note()["reason"] == "platform_unreachable"


def test_nothing_is_dialed_before_the_lease_is_proven(race):
    row = race.m.record(HANDLE)
    row["compute"].pop("proof")
    race.m._store(HANDLE, row)
    race.live.side_effect = session.Replaced(
        "Replaced.", code="environment_replaced", details={"reason": "replaced", "changed": ["host_key"]}
    )
    assert race.run(Way("tunnel"), Way("portal")) == 77 and race.tunnel.calls == race.portal.calls == 0


def test_only_some_logins_open_a_tunnel_at_the_same_time(dialer, monkeypatch):
    """The platform's server drops logins when more than 10 are unfinished. The others wait for their turn."""
    inside, most, lock, results = [0], [0], threading.Lock(), []

    def stream(argv, env, limit, started):
        with lock:
            inside[0] += 1
            most[0] = max(most[0], inside[0])
        time_sleep(0.3)
        with lock:
            inside[0] -= 1
        return OPENED

    monkeypatch.setattr(platform, "Stream", stream)
    monkeypatch.setattr(platform, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=time_sleep))

    def login():
        results.append(platform.connect(dialer.m, HANDLE, dialer.row, time.monotonic() + 100))

    threads = [threading.Thread(target=login) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [OPENED] * 30 and 1 < most[0] <= platform.OPENINGS < 10


def test_a_login_that_waits_for_its_turn_gives_way_to_the_portal(race, monkeypatch):
    """It is no fault of the route, so nothing is paused."""
    held = [race.m._lease_lock(HANDLE, f"tunnel{n}") for n in range(platform.OPENINGS)]
    for lock in held:
        lock.acquire()
    stream, real = Mock(side_effect=AssertionError("no place was free")), platform.connect
    monkeypatch.setattr(platform, "program_argv", lambda home: ["client"])
    monkeypatch.setattr(platform, "tunnel_home", lambda auth, home, renew: home)
    monkeypatch.setattr(platform, "Stream", stream)
    before = threading.active_count()
    assert race.run(real, Way("portal", 2.0)) == 0
    assert race.pumped == ["portal"] and race.note() is None
    until = time.monotonic() + 5
    while threading.active_count() > before and time.monotonic() < until:
        time_sleep(0.05)
    assert threading.active_count() <= before and stream.call_count == 0  # It does not wait on for nothing.
    for lock in held:
        lock.release()


# --- the program and its command -------------------------------------------------------------------------------------


def test_the_command_has_no_secret_and_the_program_only_this_login(lease, monkeypatch):  # noqa: F811
    monkeypatch.setenv(session.TICKET_ENV, "ticket")
    monkeypatch.setenv("CODEX_HOME", "C:/another/profile")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "another login")
    row = proven(lease, 5)
    argv = platform.server_argv(["client"], row)
    options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
    assert "ProxyCommand=client tcp-tunnel --environment-id env-id --port 22 --transport websocket" in options
    assert {"ForwardAgent=no", "IdentityAgent=none", "PubkeyAuthentication=no"} <= set(options) and "-i" not in argv
    assert argv[-3:] == ["-W", "127.0.0.1:20480", "agent@machine"]
    assert "ServerAliveInterval=15" in options  # The service cuts a tunnel after 300 s without a byte.
    with keys.directory(lease.m.home, HANDLE) as folder:
        assert session.portal_token(folder) not in str(argv)
    env = platform.environment(lease.m.home)
    assert env["CODEX_HOME"] == str(lease.m.home.resolve()) and session.TICKET_ENV not in env
    assert "CODEX_ACCESS_TOKEN" not in env


def login_of(left=86400, **changed):
    """A login whose access key ends in `left` seconds."""
    claims = SimpleNamespace(iat=1000, is_expired=lambda skew_seconds: left < skew_seconds)
    fields = dict(access_token="access-1", refresh_token="renews", account_id="me", last_refresh_at=1.0, claims=claims)
    key = SimpleNamespace(**{**fields, **changed})
    return key, Mock(read=Mock(return_value=key))


def test_a_tunnel_never_gets_the_key_that_renews_the_login(tmp_path):
    """Forty tunnels at once would be forty renewals with one key, and the service can end the login for that."""
    home = tmp_path / "profile"
    key, auth = login_of()
    for word in ("access-1", "access-2"):
        key.access_token = word
        folder = platform.tunnel_home(auth, home)
        text = (folder / "auth.json").read_text()
        assert json.loads(text)["tokens"]["access_token"] == word and "renews" not in text
        # What the program (0.177.4 and 0.180) needs for a login that it never renews. Each one was left out once.
        login = json.loads(text)
        assert login["auth_mode"] == "chatgptAuthTokens" and login["last_refresh"] == "1970-01-01T00:00:01Z"
        assert login["tokens"] == dict(access_token=word, id_token=word, account_id="me", refresh_token="")
        assert platform.environment(folder)["CODEX_HOME"] == str(folder) != str(home)
    if os.name != "nt":
        assert (folder / "auth.json").stat().st_mode & 0o777 == 0o600
    auth.read.side_effect = AuthError("Sign in again.", code="reauth_required")
    with pytest.raises(AuthError):
        platform.tunnel_home(auth, home)


def test_the_login_of_the_tunnels_is_written_only_when_it_changed(tmp_path, monkeypatch):
    """Also if the profile does not say when it was renewed: a time of now would be another one at each login."""
    _, auth = login_of(last_refresh_at=None)
    written = Mock(side_effect=platform.atomic_write_bytes)
    monkeypatch.setattr(platform, "atomic_write_bytes", written)
    for _ in range(3):
        folder = platform.tunnel_home(auth, tmp_path)
        time_sleep(0.5)
    assert written.call_count == 1 and "1970-01-01T00:16:40Z" in (folder / "auth.json").read_text()


@pytest.mark.parametrize("other", ["writes the same", "writes nothing"])
def test_two_logins_that_write_at_the_same_moment(tmp_path, monkeypatch, other):
    """Windows refuses to replace a file that somebody has open."""
    _, auth = login_of()
    real = platform.atomic_write_bytes

    def write(path, data, **options):
        if other == "writes the same":
            real(path, data, **options)
        raise PermissionError(13, "in use")

    monkeypatch.setattr(platform, "atomic_write_bytes", write)
    if other == "writes the same":
        assert platform.holds(platform.tunnel_home(auth, tmp_path) / "auth.json", b"") is False
    else:
        with pytest.raises(BridgeError) as fault:
            platform.tunnel_home(auth, tmp_path)
        assert session.failure(fault.value)[2] == 75


@pytest.mark.parametrize("left, tunnel", [(86400, True), (290, False), (-5, False)])
def test_a_tunnel_beside_the_portal_never_starts_a_renewal(tmp_path, left, tunnel):
    """OpenSSH ends `compute proxy` when a short command is done. In the middle of a renewal the new key was lost."""
    _, auth = login_of(left)
    if tunnel:
        platform.tunnel_home(auth, tmp_path, renew=False)
    else:
        with pytest.raises(BridgeError) as fault:
            platform.tunnel_home(auth, tmp_path, renew=False)
        assert fault.value.details["reason"] == "login_renewal_due"
    assert [call.kwargs for call in auth.read.call_args_list] == [{"refresh_if_expired": False}]


def test_a_login_that_is_due_goes_to_the_portal_and_blames_nobody(race, monkeypatch):
    due = BridgeError("Due.", code="upstream_unavailable", details={"reason": "login_renewal_due"})
    assert race.run(Way("tunnel", fault=due), Way("portal", 1.5)) == 0
    assert race.pumped == ["portal"] and race.tunnel.calls == 1 and race.note() is None


def test_a_login_that_is_due_is_renewed_when_only_the_tunnel_is_left(race, capsys):
    """Nothing runs beside the process then, so a renewal is as safe as in every other command."""
    renewed = []

    def tunnel(*args, renew=True, **options):
        renewed.append(renew)
        if not renew:
            raise BridgeError("Due.", code="upstream_unavailable", details={"reason": "login_renewal_due"})
        return Opened("tunnel")

    assert race.run(tunnel, Way("portal", fault=refusal(404))) == 0
    assert race.pumped == ["tunnel"] and renewed == [False, True] and race.note()["portal_failed"] == "portal_missing"
    assert "the portal failed (portal_missing). Using the platform route." in capsys.readouterr().err


@pytest.mark.parametrize("name", ["env & calc", "env;id", "--help", "env\nid", "", None])
def test_only_a_plain_environment_id_gets_into_a_command(lease, name):  # noqa: F811
    with pytest.raises(BridgeError, match="Invalid environment id"):
        platform.server_argv(["client"], {**proven(lease, 5), "environment_id": name})


NOTE = "c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE"


def test_openssh_gets_no_note_about_the_handles_of_its_parent(tmp_path, monkeypatch):
    """OpenSSH on Windows starts `compute proxy` with this note, and `compute proxy` starts another OpenSSH. With the
    note that one never answered. Seen with a real server; without one both cases look the same."""
    monkeypatch.setenv(NOTE, "AAAAAAICAwA=")
    assert NOTE.upper() not in {name.upper() for name in platform.environment(tmp_path)}


@pytest.mark.parametrize("token", [None, "t"])
def test_a_login_into_a_pipe_of_ours_gets_no_such_note(lease, monkeypatch, token):  # noqa: F811
    """The whole bridge can run below a login to a Windows PC, and has the note then. A login that shows its output to
    the user has the handles of the parent, so it keeps the note."""
    proven(lease, 5)
    monkeypatch.setenv(NOTE, "AAAAAAICAjI=")
    seen = []
    done = subprocess.CompletedProcess([], 0, b"", b"")
    started = SimpleNamespace(**vars(subprocess))
    started.run = lambda argv, **options: seen.append(options.get("env")) or done

    class Started(Exception):
        """The child would run now."""

    def popen(argv, **options):
        seen.append(options.get("env"))
        raise Started

    started.Popen = popen
    monkeypatch.setattr(session.ssh_family, "run", started.run)
    monkeypatch.setattr(calls, "subprocess", started)
    row = lease.m.record(HANDLE)
    with session.ticket(token):
        session.ssh(lease.m, HANDLE, row, "portal", ["true"], capture_output=True)
        with (
            pytest.raises(Started),
            calls._spawn(*session.ssh_invocation(lease.m, HANDLE, row, "portal", ["true"]), None),
        ):
            pass
        session.ssh(lease.m, HANDLE, row, "portal", ["true"])
    has = [NOTE.upper() in {name.upper() for name in (os.environ if env is None else env)} for env in seen]
    assert has == [False, False, True]
    assert all(env.get(session.TICKET_ENV) == token and "PATH" in {n.upper() for n in env} for env in seen[:2])


@pytest.mark.parametrize(
    "said, good",
    [
        ("codex-cli 0.167.0", False),
        ("codex-cli 0.177.0", True),
        ("codex-cli 0.180.0-alpha.5.1", True),
        ("codex-cli 1.0.0", True),
        ("Usage: another program", False),
        ("", False),
    ],
)
def test_the_program_is_found_by_its_version(tmp_path, monkeypatch, said, good):
    versions, asked = {"old": "codex-cli 0.150.0", "this": said}, []
    for name in versions:
        (tmp_path / name).write_text("program")

    def run(argv, env, timeout):
        assert argv[1:] == ["--version"] and env["CODEX_HOME"] == str(tmp_path.resolve() / ".dot_bridge" / "tunnel")
        asked.append(Path(argv[0]).name)
        return SimpleNamespace(returncode=0, stdout=versions[Path(argv[0]).name])

    found = [CodexCandidate(str(tmp_path / name), "path") for name in versions]
    monkeypatch.setattr(platform, "codex_candidates", lambda **k: found)
    monkeypatch.setattr(platform, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(platform, "run_subprocess_tree_safe", run)
    this = [str(tmp_path / "this")] if good else None
    assert platform.program_argv(tmp_path) == this and asked == ["old", "this"]
    # A program that was new enough is not started again to ask for its version, until its file changes.
    assert platform.program_argv(tmp_path) == this and len(asked) == (2 if good else 4)
    (tmp_path / "this").write_text("another program")
    assert platform.program_argv(tmp_path) == this and len(asked) == (4 if good else 6)


def test_an_ended_login_stops_before_the_program_starts(dialer):
    dialer.m.asb.auth.read.side_effect = AuthError("Sign in again.", code="reauth_required")
    with pytest.raises(AuthError):
        platform.connect(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    assert dialer.starts == [] and "platform" not in dialer.member()


# --- the stream, with real processes --------------------------------------------------------------------------------


def child(program):
    return [sys.executable, "-I", "-u", "-c", program]


def opened(program, limit=20):
    return platform.Stream(child(program), dict(os.environ), limit)


ECHO = """
import os
os.write(1,b"SSH-2.0-machine\\r\\n")
while data := os.read(0,65536):
    while data: data = data[os.write(1,data):]
"""


def test_the_stream_carries_every_byte_and_ends_without_a_complaint():
    data = os.urandom(3 << 20) + b"\r\n\x1a\n\0"
    got, out = [], SimpleNamespace(write=lambda part: got.append(part), flush=lambda: None)
    source = SimpleNamespace(left=data)

    def read(n):
        part, source.left = source.left[:n], source.left[n:]
        return part

    source.read = read
    stream = opened(ECHO)
    assert transport.pump(stream, source, out) is None
    assert b"".join(got) == b"SSH-2.0-machine\r\n" + data and stream.proc.poll() == 0


def blocked_source():
    """A client that is still there and says nothing."""
    ends = os.pipe()
    return os.fdopen(ends[0], "rb", 0), os.fdopen(ends[1], "wb", 0)


@pytest.mark.parametrize("ending, lost", [(0, None), (255, "the connection over the platform's tunnel broke")])
def test_a_connection_that_breaks_is_lost_and_one_that_was_closed_is_not(ending, lost):
    source, client = blocked_source()
    stream = opened(f"import os,sys; os.write(1,b'SSH-2.0-machine'); sys.exit({ending})")
    try:
        assert transport.pump(stream, source, SimpleNamespace(write=lambda part: None, flush=lambda: None)) == lost
    finally:
        client.close()


@pytest.mark.parametrize(
    "program, word, text",
    [
        ("import sys; print('CONNECT rejected with status 403', file=sys.stderr); sys.exit(255)", "refused", "403"),
        ("import sys; print('stdio forwarding failed', file=sys.stderr); sys.exit(255)", "unreachable", "stdio"),
        ("print('<html>')", "unreachable", "did not open"),
        ("import time; time.sleep(60)", "unreachable", "No answer"),
    ],
    ids=["refused", "no server of the lease", "not a machine", "silent"],
)
def test_a_tunnel_without_a_machine_behind_it_is_no_connection(program, word, text):
    begun = time.monotonic()
    with pytest.raises(BridgeError, match=text) as fault:
        opened(program, limit=2 if "sleep" in program else 20)
    assert fault.value.details["reason"] == "platform_" + word and time.monotonic() - begun < 30


def alive(pid):
    from dot_bridge.auth import _born

    return _born(pid) is not None  # A zombie, which some containers keep for good, has ended.


def test_the_end_of_a_login_leaves_no_process():
    """OpenSSH starts the tunnel as its child. Here the child would go on for a minute."""
    grandchild = "import subprocess,sys,os; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
    grandchild += "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
    stream = opened(grandchild + "os.write(1,b'SSH-%d ' % p.pid); os.read(0,1)")
    pid = int(stream.recv()[4:])
    assert alive(pid)
    stream.stop()
    until = time.monotonic() + 10
    while alive(pid) and time.monotonic() < until:
        time.sleep(0.1)
    assert not alive(pid) and stream.proc.poll() is not None


# --- compute ssh, status, ls and the command line --------------------------------------------------------------------


def arguments(route="auto", **more):
    fields = dict(handle=HANDLE, route=route, as_json=False, compute_action="ssh", remote_command=["true"])
    return SimpleNamespace(**{**fields, **more})


@pytest.fixture
def client(lease, tunnel, monkeypatch):  # noqa: F811
    """`compute ssh` with a counted OpenSSH: `ran` has the route and the ProxyCommand of each call."""
    tunnel.ran, tunnel.codes = [], []

    def ssh(manager, worker, row, route, command, **kwargs):
        argv, _ = session.ssh_invocation(manager, worker, row, route, command)
        proxy = next((word for word in argv if word.startswith("ProxyCommand=")), None)
        tunnel.ran.append((route, proxy and proxy.split(" compute proxy ")[1]))
        return subprocess.CompletedProcess(argv, tunnel.codes.pop(0) if tunnel.codes else 0, b"", b"Connection refused")

    monkeypatch.setattr(session, "ssh", ssh)
    proven(lease, 5)
    return tunnel


def test_compute_ssh_lets_the_login_itself_choose(client):
    assert admission.connect(client.m, arguments()) == (None, 0)
    assert client.ran == [("auto", f"{HANDLE}.dbr")]


@pytest.mark.parametrize("copies", [False, True])
def test_the_tools_let_the_login_itself_choose(client, monkeypatch, tmp_path, copies):
    ran = []
    monkeypatch.setattr(calls, "ensure_for_leases", lambda manager: None)
    monkeypatch.setattr(
        calls.Capture,
        "__call__",
        lambda self, argv, env: ran.append(argv) or SimpleNamespace(returncode=9, stdout=b"", stderr=b""),
    )
    (tmp_path / "file").write_bytes(b"x")
    with suppress(BridgeError, AttributeError):
        calls.push(client.m, HANDLE, str(tmp_path / "file"), "x") if copies else calls.run(client.m, HANDLE, ["true"])
    command = next(word for word in ran[0] if word.startswith("ProxyCommand="))
    assert command.endswith(f" compute proxy {HANDLE}.dbr")


@pytest.mark.parametrize("route", ["portal", "platform"])
def test_compute_ssh_with_a_named_route_uses_that_one(client, route):
    assert admission.connect(client.m, arguments(route)) == (None, 0)
    assert client.ran == [(route, f"--route {route} {HANDLE}.dbr")]


def test_the_command_that_status_shows_keeps_the_automatic_change(client):
    """People and agents copy it. A name in it would hold them on a portal that is down."""
    row = client.m.record(HANDLE)
    assert admission.derive(client.m, HANDLE, row)["ssh_argv"][-2:] == ["--route", "auto"]
    row["compute"]["route_requested"] = "portal"
    assert admission.derive(client.m, HANDLE, row)["ssh_argv"][-2:] == ["--route", "portal"]


@pytest.mark.parametrize("route", ["auto", "platform"])
def test_openssh_waits_for_the_reason_of_its_proxy(client, route):
    argv, _ = session.ssh_invocation(client.m, HANDLE, client.m.record(HANDLE), route, ["true"])
    limit = next(int(word.split("=")[1]) for word in argv if word.startswith("ConnectTimeout="))
    assert limit > session.SETUP_SECONDS


def test_the_report_names_the_route(client):
    out, code = admission.connect(client.m, arguments("platform", as_json=True))
    assert code == 0 and out["route_chosen"] == "platform" and out["route_reason"] == "named"
    assert out["ssh_argv"][-2:] == ["--route", "platform"] == out["next_argv"][-2:]


def enrolled(m):
    row = m.record(HANDLE)
    row["compute"]["routes"]["tailnet"] = {"ok": True}
    row["compute"]["guest_node"] = {"node_sha": "x"}
    m._store(HANDLE, row)


@pytest.mark.parametrize("captured", [False, True])
def test_a_guest_in_the_tailnet_is_logged_in_to_once(client, captured):
    """A login that only looks whether the portal works costs as much as the login itself: 4.4 s of 10.4 (MEASURED)."""
    enrolled(client.m)
    client.codes.append(255)
    ran, more = [], {}
    if captured:
        more["capture"] = lambda argv, env: ran.append(argv) or SimpleNamespace(returncode=255)
    assert admission.connect(client.m, arguments(**more)) == (None, 255)
    assert (len(ran), client.ran) == ((1, []) if captured else (0, [("auto", f"{HANDLE}.dbr")]))


# --- the tailnet of an enrolled guest, behind both --------------------------------------------------------------------


@pytest.fixture
def server():
    """An SSH server as far as `Wire` looks: it speaks first. Then it answers in capitals until the client is done."""
    door = socket.create_server(("127.0.0.1", 0))
    seen = SimpleNamespace(port=door.getsockname()[1], first=b"SSH-2.0-guest\r\n", calls=0)

    def serve():
        with suppress(OSError):
            while True:
                taken = door.accept()[0]
                seen.calls += 1
                with taken:
                    for part in (seen.first[:2], seen.first[2:]):
                        taken.sendall(part)
                        time_sleep(0.05)
                    while data := taken.recv(1 << 16):
                        taken.sendall(data.upper())

    threading.Thread(target=serve, daemon=True).start()
    yield seen
    door.close()


@pytest.fixture
def home(server, monkeypatch):
    """The guest is this server for the tailnet."""
    monkeypatch.setattr(tailnet, "ssh_target", lambda manager, member: "127.0.0.1")
    monkeypatch.setattr(tailnet, "SSH_PORT", server.port)
    monkeypatch.setattr(tailnet.Wire, "name", "tailnet", raising=False)
    return server


@pytest.mark.parametrize("fault", [AWAY, refusal(404), refusal(403), ImportError("needs python-socks")])
@pytest.mark.parametrize("left_out", [False, True])
def test_an_enrolled_guest_is_reached_whatever_the_portal_says(lease, tunnel, home, capsys, fault, left_out):  # noqa: F811
    """The portal says nothing about the guest, so its proof stays."""
    row = proven(lease, 5)
    if left_out:
        row["compute"]["platform"] = {"ok": False, "at": time.time(), "paused_until": time.time() + 60, "fails": 1}
        lease.m._store(HANDLE, row)
    enrolled(lease.m)
    tunnel.portal.side_effect = fault
    tunnel.connect.side_effect = platform.unreachable("No.")
    assert session.run_proxy(tunnel.m, HANDLE) == 0
    assert [way.name for way in tunnel.pumped] == ["tailnet"] and tunnel.connect.call_count == (not left_out)
    assert capsys.readouterr().err.splitlines()[-1].endswith("Using the tailnet.")
    assert "proof" in tunnel.record() and "portal_failed" not in tunnel.record().get("platform", {})
    tunnel.pumped[0].stop()


def test_a_portal_that_works_never_asks_the_tailnet(lease, tunnel, monkeypatch):  # noqa: F811
    proven(lease, 5)
    enrolled(lease.m)
    monkeypatch.setattr(tailnet, "ssh_target", Mock(side_effect=AssertionError("the tailnet was asked")))
    assert session.run_proxy(tunnel.m, HANDLE) == 0 and tunnel.pumped == ["socket"]


@pytest.mark.parametrize("wrong", ["no login", "another way"])
def test_only_a_way_that_passed_its_checks_is_taken(lease, tunnel, home, wrong):  # noqa: F811
    row = proven(lease, 5)
    enrolled(lease.m)
    row = lease.m.record(HANDLE)
    row["compute"]["routes"]["tailnet"] = {"ok": wrong == "another way"}
    lease.m._store(HANDLE, row)
    tunnel.portal.side_effect = refusal(404)
    tunnel.connect.side_effect = platform.unreachable("No.")
    assert session.run_proxy(tunnel.m, HANDLE, "portal" if wrong == "another way" else "auto") == 77
    assert home.calls == 0


@pytest.mark.parametrize("why", ["offline", "no ssh"])
def test_when_all_fail_the_portal_has_the_last_word(lease, tunnel, home, monkeypatch, capsys, why):  # noqa: F811
    proven(lease, 5)
    enrolled(lease.m)
    tunnel.portal.side_effect = refusal(404)
    tunnel.connect.side_effect = platform.unreachable("No.")
    if why == "offline":
        monkeypatch.setattr(tailnet, "ssh_target", Mock(side_effect=ConnectionError("Enrolled peer is offline.")))
    else:
        home.first = b"HTTP/1.1 400\r\n"
    assert session.run_proxy(tunnel.m, HANDLE) == 77 and tunnel.pumped == []
    said = capsys.readouterr().err
    assert "the tailnet failed too: " in said and "the platform route failed too: " in said
    assert said.splitlines()[-1].startswith("dot_bridge compute proxy: portal_missing")


OVER = BridgeError("The service has ended this lease.", code="environment_unverified", details={"reason": "deleted"})


@pytest.mark.parametrize("left_out", [False, True])
def test_no_guest_is_reached_past_the_service_that_ended_its_lease(race, home, capsys, left_out):
    """The guest still runs, and the last proof is some seconds old. The portal asks the service again, and so does the
    way that does not touch it: it must not be open before the answer is there."""
    enrolled(race.m)
    if left_out:
        row = race.m.record(HANDLE)
        row["compute"]["platform"] = {"ok": False, "at": time.time(), "paused_until": time.time() + 60, "fails": 1}
        race.m._store(HANDLE, row)

    def refused(*args, **options):
        time.sleep(1.0)
        raise session.Replaced("Gone.", code="environment_replaced", details={"reason": "replaced", "changed": []})

    race.live.side_effect = refused
    assert race.run(Way("tunnel", fault=UNOPENED_FAULT), Way("portal", fault=refusal(403))) == 77
    assert race.pumped == [] and home.calls == 0 and "proof" not in race.m.record(HANDLE)["compute"]
    assert "environment_replaced" in capsys.readouterr().err
    # From now on nobody dials at all.
    assert race.run(Way("tunnel"), Way("portal")) == 77 and race.pumped == [] and race.portal.calls == 0


def test_a_lease_that_ends_during_the_login_ends_every_way(race, home, capsys):
    """`compute down` runs beside a login whose ways are all slow. The way over the tailnet hears of it first."""
    enrolled(race.m)

    def down():
        row = race.m.record(HANDLE)
        row["state"] = "cleanup_pending"
        race.m._store(HANDLE, row)

    threading.Timer(0.5, down).start()
    assert race.run(Way("tunnel", 3.5), Way("portal", 3.5)) == 77
    assert race.pumped == [] and home.calls == 0 and race.took < 3.4 and "lease_ended" in capsys.readouterr().err


def test_a_service_that_is_away_does_not_close_the_tailnet(race, home):
    """That is what this way is for: the proof of the last minutes counts, as for every login."""
    enrolled(race.m)
    race.live.side_effect = AWAY
    assert race.run(Way("tunnel", fault=UNOPENED_FAULT), Way("portal", fault=AWAY)) == 0
    assert race.pumped == ["tailnet"] and race.live.called


@pytest.mark.parametrize("alone", ["named", "the only one"])
def test_compute_ssh_over_the_tailnet_alone_asks_the_service(client, alone):
    """No ProxyCommand runs on this way, so nothing behind it would find out that the lease is over."""
    enrolled(client.m)
    if alone != "named":
        row = client.m.record(HANDLE)
        row["compute"]["routes"]["portal"] = {"ok": False, "reason": "portal_closed"}
        client.m._store(HANDLE, row)
    client.live.side_effect = OVER
    out, code = admission.connect(client.m, arguments("tailnet" if alone == "named" else "auto"))
    assert code == 1 and out["state"] == "refused" and client.ran == [] and client.live.call_count == 1


def test_two_ways_that_hang_get_the_tailnet_beside_them(race, home, capsys):
    enrolled(race.m)
    assert race.run(Way("tunnel", 6.0), Way("portal", 6.0, AWAY)) == 0
    assert race.pumped == ["tailnet"] and 2.0 <= race.took < 4.0 and race.tunnel.abandon.call_count == 1
    assert "the portal failed (portal_slow). Using the tailnet." in capsys.readouterr().err


def test_the_bytes_over_the_tailnet_arrive_unchanged(home):
    way, out = tailnet.Wire("127.0.0.1"), io.BytesIO()
    sent = os.urandom(300_000).lower()
    assert transport.pump(way, io.BytesIO(sent), out) is None
    assert out.getvalue() == home.first + sent.upper() and way.sock.fileno() == -1


def test_a_connection_that_breaks_is_no_end(home):
    way, never = tailnet.Wire("127.0.0.1"), threading.Event()
    way.sock.close()
    way.sock = Mock(recv=Mock(side_effect=ConnectionResetError))
    source = SimpleNamespace(read=lambda size: never.wait(5) and b"")
    assert transport.pump(way, source, io.BytesIO()) == "the connection over the tailnet broke"


def test_status_and_ls_show_this_way_like_the_others(dialer):
    def shown():
        row = dialer.m.record(HANDLE)
        reports = admission.derive(dialer.m, HANDLE, row), lifecycle.projection(dialer.m.home, HANDLE, row)
        assert reports[0]["route_chosen"] == "portal" and reports[0]["routes"] == reports[1]["routes"]
        assert reports[0]["routes"]["portal"] == {"ok": True}
        return reports[0]["routes"]["platform"]

    assert shown() == {"ok": None, "reason": "on_demand"}
    dialer.fails()
    assert shown() == {**dialer.member()["platform"], "ok": False, "reason": "platform_unreachable"}
    dialer.fault = None
    platform.dialed(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    assert shown()["ok"] is True


def test_a_note_beside_a_running_admission_is_kept(dialer):
    """The holder of the work lock has an older copy of the record, and stores it later."""
    held = dialer.m.record(HANDLE)
    dialer.fails()
    held["compute"]["machine"] = {"at": 1}
    dialer.m._store(HANDLE, held)
    assert dialer.member()["platform"]["ok"] is False and dialer.member()["machine"] == {"at": 1}


def test_the_command_line_and_the_stanza_name_the_way(tmp_path):
    parser = cli._build_parser()
    for verb in ("ssh", "attach", "proxy"):
        assert parser.parse_args(["compute", verb, "dev", "--route", "platform"]).route == "platform"
        assert parser.parse_args(["compute", verb, "dev"]).route == "auto"
    plain = ["--codex-home", "x", "compute", "proxy", "dev"]
    assert compute_dial.recognize(plain).route is None
    assert compute_dial.recognize([*plain, "--route", "platform"]).route == "platform"
    assert compute_dial.recognize(["compute", "known-host", "dev", "--route", "platform"]) is None
    assert " compute proxy --route platform %n" in session.ssh_config(tmp_path, "platform")
    assert " compute proxy --route portal %n" in session.ssh_config(tmp_path, "portal")
    assert " compute proxy %n" in session.ssh_config(tmp_path)


# --- an admission without the portal --------------------------------------------------------------------------------


@pytest.fixture
def admitting(lease, monkeypatch):  # noqa: F811
    """The certification of a machine whose routes pass or fail as `works` says."""
    seen = SimpleNamespace(m=lease.m, works={"portal": False, "platform": True}, tried=[])

    def certify(manager, worker, row, route, wrong, prepare):
        assert wrong.is_file(), "without the file OpenSSH offers no key, and nothing is checked"
        seen.tried.append((route, session._TICKET.get()))
        if not seen.works[route]:
            raise seen.error

    seen.error = BridgeError("SSH login failed.", code="environment_unverified")
    monkeypatch.setattr(admission, "certify", certify)
    monkeypatch.setattr(admission, "owner_check", lambda *a: {"ok": True, "at": time.time(), "reason": "verified"})
    good = {"ok": True, "at": time.time(), "reason": "verified"}
    seen.checks = Mock(return_value={f"R{i}": dict(good) for i in range(3, 8)})
    monkeypatch.setattr(admission, "guest_checks", seen.checks)
    monkeypatch.setattr(platform, "program_argv", lambda home: ["client"])
    proven(lease, 5, admission="certifying")
    return seen


def certified(admitting):
    row = admitting.m.record(HANDLE)
    with session.ticket(admission.issue(row["compute"], "certify")):
        admission.certification(admitting.m, HANDLE, row)
    return admitting.m.record(HANDLE)


def test_a_machine_is_admitted_over_the_platform_when_the_portal_is_closed(admitting):
    row = certified(admitting)
    member = row["compute"]
    assert [route for route, _ in admitting.tried] == ["portal", "platform"]
    assert member["checks"]["R2"]["ok"] and admitting.checks.call_args.args[3] == "platform"
    # The failed portal had ended the ticket of the pass. This route got its own.
    assert admission.valid_ticket(member, admitting.tried[1][1])["kind"] == "certify"
    member.update(admission="admitted", timer={"last_tick": time.time()})
    out = admission.derive(admitting.m, HANDLE, row)
    assert out["state"] == "degraded" and out["route_chosen"] == "platform" and not out["routes"]["portal"]["ok"]
    assert out["ssh_argv"][-2:] == ["--route", "auto"]  # So the portal is used again as soon as it is open.
    assert out["reason"] == "portal_closed" and "compute up --resume" in out["detail"]


def test_a_short_fault_of_the_portal_is_repeated_before_the_platform_admits(admitting, monkeypatch):
    """`compute up` tries three times. The first version was content with a lease without a portal after 30 seconds."""
    admitting.error = BridgeError("SSH command failed (exit 255).", code="upstream_unavailable")
    waits, passes = [], []

    def admit(manager, worker, row):
        passes.append(row)
        with session.ticket(admission.issue(row["compute"], "certify")):
            return admission.certification(manager, worker, row)

    monkeypatch.setattr(admission, "admit", admit)
    monkeypatch.setattr(admission, "check_row", lambda *a: None)
    # `subprocess` waits for ssh-keygen with the same function, in very short steps.
    monkeypatch.setattr(admission.time, "sleep", lambda s: waits.append(s) if s >= 1 else time_sleep(s))
    admission.admit_steadily(admitting.m, HANDLE, admitting.m.record(HANDLE))
    routes = [route for route, _ in admitting.tried]
    assert routes == ["portal"] * 3 + ["platform"] and waits == list(admission.ADMIT_WAITS)
    admitting.tried.clear()
    admit(admitting.m, HANDLE, admitting.m.record(HANDLE))  # The timer has one try for each visit.
    assert [route for route, _ in admitting.tried] == ["portal", "platform"]


@pytest.mark.parametrize("works", [{"portal": True}, {"portal": False, "platform": False}])
def test_the_portal_decides_if_it_works_or_nothing_does(admitting, works):
    admitting.works = works
    member = certified(admitting)["compute"]
    assert member["checks"]["R2"]["ok"] is works["portal"] and "platform" not in member["routes"]


@pytest.mark.parametrize("alone", [True, False])
def test_resume_checks_the_portal_again(lease, tunnel, monkeypatch, alone):  # noqa: F811
    row = proven(lease, 5)
    if alone:
        row["compute"]["routes"].update(portal={"ok": False}, platform={"ok": True, "at": 1.0})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr("dot_bridge.compute_maintenance.ensure", lambda home: "running")
    monkeypatch.setattr("dot_bridge.cloud_worker_env.compute_config_name", lambda name: True)
    report = {"ssh_argv": ["x"], "core_checks": {}, "reason": "ready"}
    monkeypatch.setattr(lifecycle, "command", lambda *a: (report, 0))
    seen = admission.resume(lease.m, HANDLE, arguments(), None, lambda text: None)
    assert seen == (None if alone else (report, 0))


@pytest.mark.parametrize("origin", ["https://lease.chatgpt.site", None])
@pytest.mark.parametrize("portal", ["open again", "closed"])
def test_a_machine_admitted_that_way_uses_the_portal_when_it_opens(lease, tunnel, portal, origin):  # noqa: F811
    row = proven(lease, 5)
    row["compute"]["routes"].update(portal={"ok": False}, platform={"ok": True, "at": 1.0})
    row["compute"]["ssh"]["origin"] = row["compute"]["proof"]["origin"] = origin
    lease.m._store(HANDLE, row)
    if portal == "closed":
        tunnel.portal.side_effect = refusal(404)
    assert session.run_proxy(tunnel.m, HANDLE) == 0
    assert tunnel.pumped == ["socket" if origin and portal == "open again" else OPENED]


def test_the_guard_of_the_tests_refuses_a_real_program():
    with pytest.raises(RuntimeError, match="no real tunnel"):
        subprocess.run(["codex", "tcp-tunnel", "--help"], check=False)


def test_named_full_portal_explains_the_first_refusal(lease, tunnel, capsys):  # noqa: F811
    proven(lease, 5)

    def connect(*args, **kwargs):
        if tunnel.portal.call_count == 1:
            raise refusal(429)
        assert "32 connections" in capsys.readouterr().err
        return "socket"

    tunnel.portal.side_effect = connect
    assert session.run_proxy(tunnel.m, HANDLE, "portal") == 0


def test_platform_fallback_checks_use_a_current_ticket(admitting):
    def guest_checks(manager, worker, row, route, **kwargs):
        assert admission.valid_ticket(row["compute"], session._TICKET.get()), "admission refused its own checks"
        return {f"R{i}": {"ok": True} for i in range(3, 8)}

    admitting.checks.side_effect = guest_checks
    certified(admitting)


def test_usable_is_published_from_the_first_proven_route(admitting, tunnel, monkeypatch, capsys):
    from threading import Event

    released = Event()
    monkeypatch.setattr(platform, "BESIDE_S", 0.05)
    announced = []
    row = admitting.m.record(HANDLE)
    row["compute"]["guest_options"] = {}
    admitting.m._store(HANDLE, row)

    def certify(manager, worker, row, route, wrong, prepare):
        prepare()
        if route == "portal":
            assert released.wait(2), "platform waited behind portal"
            raise TimeoutError()

    monkeypatch.setattr(admission, "certify", certify)
    monkeypatch.setattr(admission.compute_session, "start_portal", lambda *a: None)
    monkeypatch.setattr(
        admission, "live_proof", lambda *a: ({"boot_id": row["compute"]["ssh"]["boot_id"]}, time.time() + 9000)
    )

    def ready(out):
        from test_compute_routes import args_for

        announced.append(out)
        try:
            result, code = admission.connect(admitting.m, args_for(as_json=True))
            assert code == 0 and result["route_chosen"] == "platform", (result.get("detail"), result.get("cause"))
            assert session.run_proxy(admitting.m, HANDLE) == 0
            assert tunnel.pumped == [OPENED] and not tunnel.portal.called
            assert len(capsys.readouterr().err.splitlines()) <= 1
        finally:
            released.set()

    with admission.announcing(ready), session.ticket(admission.issue(row["compute"], "certify")):
        admission.first_routes(admitting.m, HANDLE, row, Path("wrong"), lambda: None, {"ok": True})
    assert announced[0]["state"] == "usable" and announced[0]["route_chosen"] == "platform"
    assert announced[0]["ready_seconds"] is None and announced[0]["usable_seconds"] >= 0


def test_check_failure_after_usable_is_visible_in_status_top_and_events(admitting, monkeypatch):
    from dot_bridge import compute_top, event_sources

    row = admitting.m.record(HANDLE)
    member = row["compute"]
    member.update(usable_at=time.time(), guest_options={"enrollment_optional": True})
    before = dict(member)
    member["checks"]["R3"] = {"ok": False, "reason": "attach_failed"}
    member["checks"]["guest_tailnet"] = {"ok": False, "reason": "skipped_unconfigured"}
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({"boot_id": member["ssh"]["boot_id"]}, time.time() + 9000))
    admitting.m._store(HANDLE, row)
    row = admission.commit(admitting.m, HANDLE, row)
    status = admission.derive(admitting.m, HANDLE, row)
    assert "R3" in status["condition"] and status["ready_seconds"] is not None
    top = compute_top.machine(admitting.m.home, "profile", HANDLE, row, time.time())
    assert "R3" in top["state"]
    changes = event_sources.lease_changes(HANDLE, before, row["compute"], time.time())
    assert any(kind == "lease.checks_failed" and "R3" in value["checks"] for kind, _, value in changes)


@pytest.mark.parametrize("requested", ["auto", "tailnet"])
def test_degraded_tailnet_does_not_start_the_ready_clock(admitting, monkeypatch, requested):
    row = admitting.m.record(HANDLE)
    member = row["compute"]
    member.update(usable_at=time.time(), guest_options={"persistent": True}, guest_node={"node_sha": "node"})
    member["route_requested"] = requested
    member["checks"]["guest_tailnet"] = (
        {"ok": True} if requested == "tailnet" else {"ok": False, "error_class": admission.Outcome.TRANSIENT.value}
    )
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({"boot_id": member["ssh"]["boot_id"]}, time.time() + 9000))
    admitting.m._store(HANDLE, row)
    row = admission.commit(admitting.m, HANDLE, row)
    status = admission.derive(admitting.m, HANDLE, row)
    assert status["state"] == "degraded" and bool(status["ssh_argv"]) == (requested == "auto")
    assert status["ready_seconds"] is None
