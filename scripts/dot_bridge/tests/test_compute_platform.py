"""The platform's own tunnel as one more way to a lease: when it is used, what it never does, and how it looks."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_dial import dialed, proven, refusal  # noqa: F401
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli, compute_dial
from dot_bridge import compute_admission as admission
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


# --- `auto`: the portal first, this way when it fails -------------------------------------------------------------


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
    assert "proof" in tunnel.record() and tunnel.clock.slept <= platform.AFTER_PORTAL_S


def test_a_portal_that_works_costs_nothing_more(lease, tunnel, monkeypatch):  # noqa: F811
    proven(lease, 5)
    asked = Mock(side_effect=AssertionError("a program was looked for"))
    monkeypatch.setattr(platform, "program_argv", asked)
    assert session.run_proxy(tunnel.m, HANDLE) == 0 and tunnel.pumped == ["socket"]
    assert tunnel.connect.call_count == 0 and "platform" not in tunnel.record()


def test_a_short_fault_of_the_portal_stays_with_the_portal(lease, tunnel):  # noqa: F811
    proven(lease, 5)
    tunnel.portal.side_effect = [AWAY, AWAY, "socket"]
    assert session.run_proxy(tunnel.m, HANDLE) == 0 and tunnel.pumped == ["socket"]
    assert tunnel.connect.call_count == 0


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


@pytest.mark.parametrize("why", ["silent", "failed a moment ago"])
def test_a_portal_that_used_up_its_time_gets_no_second_try_before(lease, tunnel, why):  # noqa: F811
    """A portal that takes the connection and never answers costs 15 to 20 s for each try."""
    row = proven(lease, 5)
    if why == "silent":

        def fails(*args, **kwargs):
            tunnel.clock.slept += 20
            raise AWAY
    else:
        row["compute"]["platform"] = {"ok": True, "at": time.time() - 30, "portal_failed": "machine_offline"}
        lease.m._store(HANDLE, row)
        fails = AWAY
    tunnel.portal.side_effect = fails
    assert session.run_proxy(tunnel.m, HANDLE) == 0
    assert tunnel.pumped == [OPENED] and tunnel.portal.call_count == 1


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
    [(b"401", 77, "platform_refused"), (b"404", 75, "platform_unreachable"), (b"503", 75, "platform_unreachable")],
)
def test_a_failure_of_this_way_says_nothing_about_the_lease(lease, tunnel, capsys, status, code, word):  # noqa: F811
    """404 is also what the tunnel says while a machine starts again."""
    before = proven(lease, 5)["compute"]
    said = SimpleNamespace(said=b"Error: WebSocket upgrade rejected with status " + status, late=False)
    tunnel.connect.side_effect = lambda *a: (_ for _ in ()).throw(platform.Stream._unopened(said, 20))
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

    def stream(argv, env, limit):
        seen.starts.append(next(word for word in argv if word.startswith("ProxyCommand=")).rsplit(" ", 1)[1])
        if seen.fault:
            raise seen.fault
        return OPENED

    monkeypatch.setattr(platform, "Stream", stream)
    monkeypatch.setattr(platform, "program_argv", lambda home: ["client"])
    monkeypatch.setattr(platform, "tunnel_home", lambda auth, home: (auth.read(), home)[1])
    fake = SimpleNamespace(time=lambda: seen.now, monotonic=time.monotonic, sleep=lambda s: None)
    monkeypatch.setattr(platform, "time", fake)
    seen.row = proven(lease, 5)
    seen.member = lambda: lease.m.record(HANDLE)["compute"]

    def instead():
        with pytest.raises(ConnectionError) as fault:
            platform.instead(lease.m, HANDLE, seen.row, time.monotonic() + 100, AWAY)
        assert fault.value is AWAY

    seen.instead = instead
    return seen


def test_a_failure_pauses_this_way_and_each_further_one_doubles_the_pause(dialer):
    pauses = []
    for _ in range(9):
        dialer.instead()
        # Each transport by its name, never `auto`. The third one is for a login that a busy server dropped.
        assert dialer.starts == ["websocket", "connect", "websocket"]
        dialer.starts.clear()
        note = dialer.member()["platform"]
        pauses.append(round(note["paused_until"] - dialer.now))
        dialer.now = note["paused_until"] - 1
        dialer.instead()
        assert dialer.starts == []  # Nothing is tried in the pause.
        dialer.now += 2
    assert pauses == [60, 120, 240, 480, 600, 600, 600, 600, 600]


def test_one_dropped_login_pauses_nothing(dialer):
    """Many logins began at once, and the server dropped this one. The others came through."""
    dialer.fault = None
    platform.connect(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    dialer.fault, good = platform.unreachable("Connection closed"), dialer.member()["platform"]
    dialer.instead()
    assert dialer.member()["platform"] == good and not platform.paused(dialer.member())
    dialer.now += 61
    dialer.instead()
    assert platform.paused(dialer.member())


def test_a_pause_of_another_clock_does_not_count(dialer):
    dialer.now += 86400
    dialer.instead()
    dialer.now -= 86400
    assert not platform.paused(dialer.member())


def test_a_slow_failure_is_not_tried_a_third_time(dialer, monkeypatch):
    monkeypatch.setattr(platform, "QUICK_S", 0)
    dialer.instead()
    assert dialer.starts == ["websocket", "connect"]


def test_status_and_ls_name_a_portal_that_fails(dialer):
    dialer.fault = None
    platform.instead(dialer.m, HANDLE, dialer.row, time.monotonic() + 100, refusal(404))
    row = dialer.m.record(HANDLE)
    assert admission.derive(dialer.m, HANDLE, row)["routes"]["platform"]["portal_failed"] == "portal_missing"
    text = "The portal failed at the last login (portal_missing). Logins use the platform route."
    assert text in lifecycle.projection(dialer.m.home, HANDLE, row)["warning"]
    row["compute"]["platform"]["at"] -= platform.LONGEST_PAUSE_S
    assert "portal failed" not in (lifecycle.projection(dialer.m.home, HANDLE, row).get("warning") or "")


def test_a_success_ends_the_pause(dialer):
    dialer.instead()
    dialer.fault = None
    assert platform.connect(dialer.m, HANDLE, dialer.row, time.monotonic() + 100) is OPENED  # By its name it is tried.
    assert dialer.member()["platform"] == {"ok": True, "at": dialer.now, "reason": "connected"}
    assert platform.instead(dialer.m, HANDLE, dialer.row, time.monotonic() + 100, AWAY) is OPENED


def test_tries_within_one_pause_count_once(dialer):
    """A login by the name of the route repeats for a minute."""
    for _ in range(5):
        with pytest.raises(BridgeError):
            platform.connect(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    assert dialer.member()["platform"]["fails"] == 1


def test_a_refused_account_is_not_asked_twice(dialer):
    dialer.fault = BridgeError("No.", code="environment_unverified", details={"reason": "platform_refused"})
    dialer.instead()
    assert dialer.starts == ["websocket"] and dialer.member()["platform"]["reason"] == "platform_refused"


# --- the program and its command -------------------------------------------------------------------------------------


def test_the_command_has_no_secret_and_the_program_only_this_login(lease, monkeypatch):  # noqa: F811
    monkeypatch.setenv(session.TICKET_ENV, "ticket")
    monkeypatch.setenv("CODEX_HOME", "C:/another/profile")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "another login")
    row = proven(lease, 5)
    argv = platform.server_argv(["client"], row, "websocket")
    options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
    assert "ProxyCommand=client tcp-tunnel --environment-id env-id --port 22 --transport websocket" in options
    assert {"ForwardAgent=no", "IdentityAgent=none", "PubkeyAuthentication=no"} <= set(options) and "-i" not in argv
    assert argv[-3:] == ["-W", "127.0.0.1:20480", "agent@machine"]
    with keys.directory(lease.m.home, HANDLE) as folder:
        assert session.portal_token(folder) not in str(argv)
    env = platform.environment(lease.m.home)
    assert env["CODEX_HOME"] == str(lease.m.home.resolve()) and session.TICKET_ENV not in env
    assert "CODEX_ACCESS_TOKEN" not in env


def test_a_tunnel_never_gets_the_key_that_renews_the_login(tmp_path):
    """Forty tunnels at once would be forty renewals with one key, and the service can end the login for that."""
    home = tmp_path / "profile"
    key = SimpleNamespace(access_token="access-1", refresh_token="renews", account_id="me", last_refresh_at=1.0)
    auth = Mock(read=Mock(return_value=key))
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


@pytest.mark.parametrize("name", ["env & calc", "env;id", "--help", "env\nid", "", None])
def test_only_a_plain_environment_id_gets_into_a_command(lease, name):  # noqa: F811
    with pytest.raises(BridgeError, match="Invalid environment id"):
        platform.server_argv(["client"], {**proven(lease, 5), "environment_id": name}, "websocket")


def test_openssh_gets_no_note_about_the_handles_of_its_parent(tmp_path, monkeypatch):
    """OpenSSH on Windows starts `compute proxy` with this note, and `compute proxy` starts another OpenSSH. With the
    note that one never answered. Seen with a real server; without one both cases look the same."""
    note = "c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE"
    monkeypatch.setenv(note, "AAAAAAICAwA=")
    assert note.upper() not in {name.upper() for name in platform.environment(tmp_path)}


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
    versions = {"old": "codex-cli 0.150.0", "this": said}

    def run(argv, env, timeout):
        assert argv[1:] == ["--version"] and env["CODEX_HOME"] == str(tmp_path.resolve())
        return SimpleNamespace(returncode=0, stdout=versions[argv[0]])

    monkeypatch.setattr(platform, "codex_candidates", lambda **k: [CodexCandidate(name, "path") for name in versions])
    monkeypatch.setattr(platform, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(platform, "run_subprocess_tree_safe", run)
    assert platform.program_argv(tmp_path) == (["this"] if good else None)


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
    from dot_bridge.worker_plane import _process_start

    return bool(_process_start(pid))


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
    tunnel.ran, tunnel.codes = [], {}

    def ssh(manager, worker, row, route, command, **kwargs):
        argv, _ = session.ssh_invocation(manager, worker, row, route, command)
        proxy = next((word for word in argv if word.startswith("ProxyCommand=")), None)
        tunnel.ran.append((route, proxy and proxy.split(" compute proxy ")[1]))
        return subprocess.CompletedProcess(argv, tunnel.codes.get(route, 0), b"", b"Connection refused")

    monkeypatch.setattr(session, "ssh", ssh)
    proven(lease, 5)
    return tunnel


def test_compute_ssh_lets_the_login_itself_go_on(client):
    assert admission.connect(client.m, arguments()) == (None, 0)
    assert client.ran == [("auto", HANDLE + ".dbr")]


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


@pytest.mark.parametrize(
    "tailnet, program, ends", [(0, ["x"], "tailnet"), (255, ["x"], "platform"), (255, None, "tailnet")]
)
def test_the_tailnet_comes_before_the_platform(client, monkeypatch, tailnet, program, ends):
    row = client.m.record(HANDLE)
    row["compute"]["routes"]["tailnet"] = {"ok": True}
    row["compute"]["guest_node"] = {"node_sha": "x"}
    client.m._store(HANDLE, row)
    monkeypatch.setattr("dot_bridge.compute_guest_tailnet.ssh_target", lambda *a: "node")
    monkeypatch.setattr(admission, "authority_check", lambda *a, **k: __import__("contextlib").nullcontext())
    monkeypatch.setattr(platform, "program_argv", lambda home: program)
    client.codes.update(portal=255, tailnet=tailnet)
    admission.connect(client.m, arguments())
    assert [route for route, _ in client.ran] == ["portal", "tailnet", ends]


@pytest.mark.parametrize("word", ["portal_missing: HTTP 404", "portal_refused: HTTP 403", "missing_package"])
@pytest.mark.parametrize("tailnet, ends", [(0, "tailnet"), (255, "platform")])
def test_an_enrolled_guest_goes_on_whatever_the_portal_said(client, monkeypatch, word, tailnet, ends):
    """The line is the one of our own ProxyCommand. The portal says nothing about the guest, so its proof stays."""
    row = client.m.record(HANDLE)
    row["compute"]["routes"]["tailnet"] = {"ok": True}
    row["compute"]["guest_node"] = {"node_sha": "x"}
    client.m._store(HANDLE, row)
    ran, codes = [], {"portal": 255, "tailnet": tailnet}

    def ssh(manager, worker, row, route, command, **kwargs):
        ran.append(route)
        said = f"dot_bridge compute proxy: {word}. Trying again does not help.\nConnection closed by UNKNOWN port 65535"
        return subprocess.CompletedProcess([], codes.get(route, 0), b"", said.encode())

    monkeypatch.setattr(session, "ssh", ssh)
    monkeypatch.setattr(platform, "program_argv", lambda home: ["client"])
    assert admission.connect(client.m, arguments())[0] is None
    assert ran == ["portal", "tailnet", ends] and "proof" in client.record()


def test_status_and_ls_show_this_way_like_the_others(dialer):
    def shown():
        row = dialer.m.record(HANDLE)
        reports = admission.derive(dialer.m, HANDLE, row), lifecycle.projection(dialer.m.home, HANDLE, row)
        assert reports[0]["route_chosen"] == "portal" and reports[0]["routes"] == reports[1]["routes"]
        assert reports[0]["routes"]["portal"] == {"ok": True}
        return reports[0]["routes"]["platform"]

    assert shown() == {"ok": None, "reason": "on_demand"}
    dialer.instead()
    assert shown() == {**dialer.member()["platform"], "ok": False, "reason": "platform_unreachable"}
    dialer.fault = None
    platform.connect(dialer.m, HANDLE, dialer.row, time.monotonic() + 100)
    assert shown()["ok"] is True


def test_a_note_beside_a_running_admission_is_kept(dialer):
    """The holder of the work lock has an older copy of the record, and stores it later."""
    held = dialer.m.record(HANDLE)
    dialer.instead()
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
        seen.tried.append((route, session._TICKET.get()))
        if not seen.works[route]:
            raise BridgeError("SSH login failed.", code="environment_unverified")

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
    monkeypatch.setattr(admission, "compute_config_name", lambda name: True)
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
