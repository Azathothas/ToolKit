"""What a login to a lease costs, and what it never saves."""

import os
import stat
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import compute_checkpoint, compute_dial, compute_portal
from dot_bridge import compute_guest as guest
from dot_bridge import compute_keys as keys
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport
from dot_bridge.compute_socket import Unreachable
from dot_bridge.errors import AuthError, BridgeError, ValidationError
from dot_bridge.msys_paths import MARKER_ENV

ORIGIN = "https://lease.chatgpt.site"


# --- what a login costs, and what it never saves ----------------------------------------------------------------


@pytest.mark.parametrize("verb", ["proxy", "known-host"])
def test_a_run_of_git_bash_takes_the_complete_command_line(tmp_path, monkeypatch, verb):
    """That one converts the paths and takes the mark away. Else every program that a login starts inherits it."""
    monkeypatch.delenv(MARKER_ENV, raising=False)
    argv = ["--codex-home", str(tmp_path), "compute", verb, "dev.dbr"]
    assert compute_dial.recognize(argv).handle == "dev.dbr"
    monkeypatch.setenv(MARKER_ENV, "1")
    assert compute_dial.recognize(argv) is None


def proven(lease, age, **changes):  # noqa: F811
    """An admitted lease whose last complete live proof is `age` seconds old."""
    host = keys.identity(lease.m.home, HANDLE[:-1] + "c")
    keys.identity(lease.m.home, HANDLE)
    keys.pin(lease.m.home, HANDLE, HANDLE, host)
    with (
        keys.directory(lease.m.home, HANDLE) as folder,
        folder.stage("portal-token", b"b" * 64, overwrite=False) as one,
    ):
        one[0]()
    row = admitted_row(lease)
    row["compute"]["ssh"]["host_key"] = host
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    row["compute"]["proof"].update(live=True)
    for clock in ("wall", "mono"):
        row["compute"]["proof"][clock] -= age
    row["compute"].update(changes)
    lease.m._store(HANDLE, row)
    return row


@pytest.fixture
def dialed(lease, monkeypatch):  # noqa: F811
    """The proxy with a counted proof and a counted portal; nothing is copied."""
    seen = SimpleNamespace(
        live=Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000)), portal=Mock(return_value="socket")
    )
    monkeypatch.setattr(admission, "live_proof", seen.live)
    monkeypatch.setattr(transport, "portal_socket", seen.portal)
    monkeypatch.setattr(transport, "stdio", lambda: (None, None))
    monkeypatch.setattr(transport, "pump", Mock(return_value=None))
    monkeypatch.setattr(session.time, "sleep", lambda s: None)
    monkeypatch.delenv(session.TICKET_ENV, raising=False)
    return seen


@pytest.mark.parametrize("age, proofs", [(5, 0), (150, 0), (179, 0), (185, 1), (299, 1)])
def test_a_login_uses_the_proof_of_the_last_three_minutes(lease, dialed, age, proofs):  # noqa: F811
    proven(lease, age)
    session.proxy(lease.m, HANDLE + ".dbr")
    assert dialed.live.call_count == proofs and dialed.portal.call_count == 1


@pytest.mark.parametrize(
    "why", ["replaced", "restart", "refused since", "other key", "other portal", "clock", "expiry"]
)
def test_a_standing_proof_is_worth_nothing_once_something_changed(lease, dialed, why):  # noqa: F811
    row = proven(lease, 5)
    member = row["compute"]
    if why == "replaced":
        member["replaced"] = {"changed": ["boot_id"]}
    if why == "restart":
        member["restart"] = {"at": time.time()}
    if why == "refused since":
        member["admission_revision"] = 1
    if why == "other key":
        member["proof"]["host_key"] = "ssh-ed25519 other"
    if why == "other portal":
        member["proof"]["origin"] = "https://other.chatgpt.site"
    if why == "clock":
        member["proof"]["mono"] -= 60
    if why == "expiry":
        member["grant"] = time.time() + 5
    lease.m._store(HANDLE, row)
    dialed.live.side_effect = BridgeError("no", code="environment_unverified")
    with pytest.raises(BridgeError):
        session.proxy(lease.m, HANDLE)
    dialed.portal.assert_not_called()


def test_a_replaced_machine_is_named_when_the_dial_on_a_standing_proof_fails(lease, dialed):  # noqa: F811
    """The machine was replaced after the last proof: its portal does not know our token."""
    proven(lease, 100)
    dialed.portal.side_effect = refusal(403)
    dialed.live.side_effect = session.Replaced(
        "Replaced.", code="environment_replaced", details={"reason": "replaced", "changed": ["host_key"]}
    )
    with pytest.raises(session.Replaced):
        session.proxy(lease.m, HANDLE)
    assert dialed.portal.call_count == 1 and lease.m.record(HANDLE)["compute"]["replaced"]["changed"] == ["host_key"]
    with pytest.raises(session.Replaced):
        session.proxy(lease.m, HANDLE)
    assert dialed.portal.call_count == 1  # From now on nothing is dialed at all.


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_a_container_that_restarts_right_after_a_proof_is_no_refusal(lease, dialed, capsys, status):  # noqa: F811
    """The entry of a stopped container can answer like the entry of a lease that is gone."""
    proven(lease, 2)
    dialed.portal.side_effect = refusal(status)
    dialed.live.side_effect = BridgeError(
        "Compute draft is unavailable.", code="environment_unverified", details={"reason": "container_stopped"}
    )
    assert session.run_proxy(lease.m, HANDLE) == 75
    assert "container_stopped" in capsys.readouterr().err
    assert lease.m.record(HANDLE)["compute"]["admission"] == "admitted"


def test_a_refusal_after_a_new_proof_is_final(lease, dialed):  # noqa: F811
    proven(lease, 2)
    dialed.portal.side_effect = refusal(403)
    assert session.run_proxy(lease.m, HANDLE) == 77
    assert dialed.live.call_count == 1 and dialed.portal.call_count == 2


def test_a_portal_that_was_away_for_a_moment_is_dialed_again_after_the_check(lease, dialed):  # noqa: F811
    proven(lease, 100)
    dialed.portal.side_effect = [refusal(502), refusal(502), "socket"]
    assert session.proxy(lease.m, HANDLE) == 0
    assert dialed.live.call_count == 1 and dialed.portal.call_count == 3


@pytest.mark.parametrize("age", [5, 100])
def test_a_network_that_is_away_does_not_end_a_login_on_a_standing_proof(lease, dialed, age):  # noqa: F811
    """Neither the portal nor the service answers for a moment. The base waited there, too."""
    proven(lease, age)
    dialed.live.side_effect = httpx.ConnectError("no network")
    away = Unreachable("no answer from the portal (gaierror). Check the network")
    dialed.portal.side_effect = [away, away, away, "socket"]
    assert session.run_proxy(lease.m, HANDLE) == 0
    member = lease.m.record(HANDLE)["compute"]
    assert "proof" in member and member["admission"] == "admitted"


# --- a guest whose router or relay started again -----------------------------------------------------------------


class Guest:
    """A guest behind today's relay: the relay serves only the router that it was started for."""

    def __init__(self, lease, monkeypatch):  # noqa: F811
        self.m, self.now, self.dials, self.starts = lease.m, time.time(), 0, 0
        self.router = {"pid": 10, "birth": "100"}
        self.relay = dict(self.router)
        proven(lease, 0, guest_options={"net": "podnet"}, uml_identity={"name": "g"})
        row = lease.m.record(HANDLE)
        self.listener = {"port": 2022, "life": "1", "boot_id": "boot-1", "host_key": row["compute"]["ssh"]["host_key"]}
        row["compute"]["ssh"].update(self.listener, **self.router)
        row["compute"]["checkpoint"] = {"verified_at": self.now}
        row["compute"]["checks"]["guest_tailnet"] = {"ok": False, "reason": "skipped_unconfigured"}
        lease.m._store(HANDLE, row)

        def live(*args):
            seen = {**self.listener, **self.router}
            assert guest.router_only(lease.m.record(HANDLE)["compute"]["ssh"], seen)
            return seen, self.now + 9000

        def portal(*args, **options):
            self.dials += 1
            if self.relay != self.router:
                raise refusal(502)
            return "socket"

        def start(manager, worker, row):
            self.starts += 1
            self.relay = {k: row["compute"]["ssh"][k] for k in ("pid", "birth")}
            row["compute"].pop("relay_due", None)
            manager._store(worker, row)

        clock = SimpleNamespace(**{k: getattr(time, k) for k in ("gmtime", "strftime")})
        clock.time = lambda: self.now
        clock.monotonic = lambda: self.now - clock_base
        clock.sleep = lambda s: setattr(self, "now", self.now + s)
        clock_base = self.now - time.monotonic()
        for module in (session, admission, lifecycle):
            monkeypatch.setattr(module, "time", clock)
        monkeypatch.setattr(admission, "live_proof", live)
        monkeypatch.setattr(transport, "portal_socket", portal)
        monkeypatch.setattr(guest, "seen", lambda *a, **k: {**self.listener, **self.router})
        monkeypatch.setattr(session, "start_portal", start)
        monkeypatch.setattr(compute_checkpoint, "copy_outputs", lambda *a: {"verified_at": self.now})
        monkeypatch.setattr(lifecycle, "proof", lambda *a, **k: None)
        monkeypatch.setattr(lifecycle, "guest_deadline", lambda m, w, r, grant, clock: grant)
        monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: self.now + 9000)

    def new_router(self):
        self.router = {"pid": self.router["pid"] + 1, "birth": str(int(self.router["birth"]) + 100)}

    def timer(self):
        lifecycle.maintain(self.m, HANDLE, self.m.record(HANDLE))


@pytest.fixture
def restarting(lease, dialed, monkeypatch):  # noqa: F811
    return Guest(lease, monkeypatch)


@pytest.mark.parametrize("quiet", [2, 100, 170, 200], ids="{}s after a proof".format)
def test_a_login_opens_the_portal_again_for_a_new_router(restarting, quiet):
    """Each redial made the proof young again, so the timer never repaired it: 75 for as long as somebody dialed."""
    restarting.now += quiet
    restarting.new_router()
    assert session.run_proxy(restarting.m, HANDLE) == 0
    member = restarting.m.record(HANDLE)["compute"]
    assert restarting.starts == 1 and restarting.dials == 2
    assert member["ssh"]["pid"] == restarting.router["pid"] and "relay_due" not in member


def test_a_dead_relay_is_started_again_by_a_login(restarting):
    restarting.now += 100
    restarting.relay = None
    assert session.run_proxy(restarting.m, HANDLE) == 0 and restarting.starts == 1


def test_a_client_that_redials_does_not_keep_the_timer_from_the_repair(restarting, monkeypatch):
    """The login cannot start the relay itself here. The timer visits the lease every 30 s."""
    restarting.now += 100
    restarting.new_router()
    monkeypatch.setattr(session, "reopen_portal", lambda *a: None, raising=False)
    end, visit, codes = restarting.now + 600, restarting.now + 30, []
    while restarting.now < end and 0 not in codes:
        codes.append(session.run_proxy(restarting.m, HANDLE))
        restarting.now += 1
        if restarting.now >= visit:
            restarting.timer()
            visit = restarting.now + 30
    assert codes[-1] == 0 and restarting.starts == 1 and len(codes) <= 3


def test_somebody_who_only_looks_does_not_keep_the_timer_from_the_repair(restarting):
    """`compute status` proves the lease, too, and a proof with a new router says that the relay is an old one."""
    restarting.new_router()
    admission.prove(restarting.m, HANDLE, restarting.m.record(HANDLE))
    restarting.now += 5
    restarting.timer()
    assert restarting.starts == 1 and restarting.relay == restarting.router


def test_a_failed_dial_makes_the_proof_no_younger(restarting, monkeypatch):
    restarting.now += 100
    before = restarting.m.record(HANDLE)["compute"]["proof"]
    restarting.relay = None
    monkeypatch.setattr(session, "start_portal", Mock(side_effect=OSError("busy")))
    assert session.run_proxy(restarting.m, HANDLE) == 75
    member = restarting.m.record(HANDLE)["compute"]
    assert member["proof"] == before and member["relay_due"] is True


def test_a_guest_that_the_user_stopped_is_not_proven_at_every_visit(restarting, monkeypatch):
    row = restarting.m.record(HANDLE)
    row["compute"].update(relay_due=True, guest_stopped=True)
    restarting.m._store(HANDLE, row)
    live = Mock(side_effect=admission.live_proof)
    monkeypatch.setattr(admission, "live_proof", live)
    for _ in range(3):
        restarting.now += 30
        restarting.timer()
    assert live.call_count == 0
    restarting.now += 40  # Its proof is 120 s old now, as with every lease.
    restarting.timer()
    assert live.call_count == 1 and restarting.starts == 0


def test_the_first_refusal_of_the_service_has_its_own_reason(lease, dialed, capsys):  # noqa: F811
    """The proof after the failed dial had recorded it, and a second record of it hid the reason."""
    proven(lease, 100)
    dialed.portal.side_effect = refusal(401)
    dialed.live.side_effect = AuthError("Sign in again.", code="reauth_required")
    for _ in range(2):
        assert session.run_proxy(lease.m, HANDLE) == 77
        assert "compute proxy: reauth_required: Sign in again. " in capsys.readouterr().err


def test_known_host_accepts_the_proof_that_its_proxy_used(lease, dialed):  # noqa: F811
    row = proven(lease, 200)
    assert session.known_host(lease.m, HANDLE) == f"{HANDLE} {row['compute']['ssh']['host_key']}"
    dialed.live.assert_not_called()


@pytest.mark.parametrize("program", [False, True])
def test_compute_ssh_in_a_terminal_uses_the_standing_proof_and_a_program_does_not(lease, dialed, monkeypatch, program):  # noqa: F811
    proven(lease, 100)
    monkeypatch.setattr(session, "ssh", Mock(return_value=subprocess.CompletedProcess([], 0, b"", b"")))
    args = SimpleNamespace(handle=HANDLE, route="auto", as_json=False, compute_action="ssh", remote_command=["true"])
    if program:
        args.capture = lambda argv, env: subprocess.CompletedProcess(argv, 0, b"", b"")
    assert admission.connect(lease.m, args) == (None, 0)
    assert dialed.live.call_count == int(program)


def test_compute_ssh_starts_no_program_for_the_host_key(lease):  # noqa: F811
    """OpenSSH starts KnownHostsCommand twice for a login: each one is another interpreter."""
    row = proven(lease, 1)
    argv, _ = session.ssh_invocation(lease.m, HANDLE, row, "portal", ["true"])
    options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
    pins = (lease.m.home / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr") / "known_hosts").as_posix()
    assert f'UserKnownHostsFile="{pins}"' in options and "HostKeyAlias=" + HANDLE in options
    assert "StrictHostKeyChecking=yes" in options and "GlobalKnownHostsFile=none" in options
    assert not any(option.startswith("KnownHostsCommand") for option in options)
    assert "    HostKeyAlgorithms ssh-ed25519" in session.ssh_config(lease.m.home).splitlines()


# --- the portal's session -----------------------------------------------------------------------------------------


def refusal(status):
    error = ValidationError(f"Refused (HTTP {status}).")
    error.status_code = status
    error.response = SimpleNamespace(status_code=status)
    return error


@pytest.fixture
def signed_in(lease, monkeypatch):  # noqa: F811
    """The real sign-in and the real cookie file, against counted answers of the portal."""
    keys.identity(lease.m.home, HANDLE)
    login = SimpleNamespace(access_token="bearer-1", claims=SimpleNamespace(is_expired=lambda **k: False))
    seen = SimpleNamespace(logins=0, dialed=[], refuse=set(), attributes="Max-Age=7200", login=login)
    asb = Mock()
    asb.auth.read.side_effect = lambda **k: seen.login
    asb._headers.side_effect = lambda **k: ({"Authorization": "Bearer " + seen.login.access_token}, "")

    def post(request):
        seen.logins += 1
        cookie = f"__Host-portals_native_0=c{seen.logins}; Path=/; Secure; HttpOnly; {seen.attributes}"
        return httpx.Response(204, headers={"Set-Cookie": cookie})

    real = compute_portal.session_cookie
    monkeypatch.setattr(transport, "session_cookie", lambda *a, **k: real(*a, transport=httpx.MockTransport(post), **k))

    def connector(uri, **options):
        cookie = options["additional_headers"]["Cookie"].partition("=")[2]
        seen.dialed.append(cookie)
        if status := next((s for c, s in seen.refuse if c == cookie), None):
            raise refusal(status)
        return "socket"

    def dial(origin=ORIGIN):
        kept = compute_portal.KeptSession(lease.m.home, HANDLE)
        return transport.portal_socket(asb, origin, "a" * 64, connector=connector, kept=kept)

    seen.dial, seen.file = dial, lease.m.home / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr") / "portal-session"
    return seen


def test_the_portal_session_is_kept_and_as_private_as_the_login(signed_in):
    assert [signed_in.dial() for _ in range(3)] == ["socket"] * 3
    assert signed_in.logins == 1 and signed_in.dialed == ["c1"] * 3
    kept = signed_in.file.read_text()
    assert "bearer-1" not in kept and "a" * 64 not in kept
    if os.name != "nt":
        assert stat.S_IMODE(signed_in.file.stat().st_mode) == 0o600
        assert stat.S_IMODE(signed_in.file.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("change", ["other login", "expired login", "other portal", "too old", "short life", "damaged"])
def test_a_kept_session_ends_with_what_it_was_made_for(signed_in, monkeypatch, change):
    if change == "short life":
        signed_in.attributes = "Max-Age=30"
    signed_in.dial()
    origin = "https://other.chatgpt.site" if change == "other portal" else ORIGIN
    if change == "other login":
        signed_in.login.access_token = "bearer-2"
    if change == "expired login":
        signed_in.login.claims.is_expired = lambda **k: True
    if change == "damaged":
        signed_in.file.write_text("{")
    if change == "too old":
        now = time.time()
        monkeypatch.setattr(compute_portal.time, "time", lambda: now + 3601)
    signed_in.dial(origin)
    assert signed_in.logins == 2 and signed_in.dialed == ["c1", "c2"]


@pytest.mark.parametrize("status, logins", [(401, 2), (403, 2), (302, 2), (404, 2), (429, 1), (502, 1)])
def test_only_a_refusal_ends_a_kept_session_early(signed_in, status, logins):
    signed_in.dial()
    signed_in.refuse = {("c1", status)}
    if logins == 2:
        assert signed_in.dial() == signed_in.dial() == "socket"
    else:
        with pytest.raises(ValidationError):
            signed_in.dial()
    assert signed_in.logins == logins


def test_a_refusal_after_a_new_sign_in_stands(signed_in):
    signed_in.dial()
    signed_in.refuse = {("c1", 403), ("c2", 403)}
    with pytest.raises(ValidationError):
        signed_in.dial()
    assert signed_in.dialed == ["c1", "c1", "c2"]


def test_the_kept_session_goes_with_the_lease(signed_in, lease):  # noqa: F811
    signed_in.dial()
    # A login that was killed while it stored the session left this.
    (signed_in.file.parent / (".dot-bridge-" + "0" * 32)).write_bytes(signed_in.file.read_bytes())
    keys.erase(lease.m.home, HANDLE)
    assert not signed_in.file.parent.exists()


def test_first_blocked_handshake_reports_progress_before_any_retry(lease, dialed, monkeypatch):  # noqa: F811
    import io
    import threading
    import sys

    noticed = threading.Event()

    class Messages(io.StringIO):
        def write(self, message):
            if "waiting" in message:
                noticed.set()
            return super().write(message)

    def open_socket(*args, **kwargs):
        assert noticed.wait(1), "first handshake stayed silent"
        return "socket"

    proven(lease, 5)
    monkeypatch.setattr(sys, "stderr", Messages())
    monkeypatch.setattr(session, "SETUP_NOTICE_SECONDS", 0.02, raising=False)
    dialed.portal.side_effect = open_socket
    assert session.proxy(lease.m, HANDLE, "portal") == 0
    assert dialed.portal.call_count == 1


@pytest.mark.parametrize("ancestor", ["scp", "scp.exe", "rsync"])
def test_stock_copy_hint_is_only_on_stderr(ancestor, monkeypatch, capsys):
    import psutil

    monkeypatch.setattr(psutil.Process, "parents", lambda self: [SimpleNamespace(name=lambda: ancestor)])
    monkeypatch.setattr(session, "helper", lambda *args: 0)
    assert session.run_proxy(None, "dev.dbr") == 0
    stdout, stderr = capsys.readouterr()
    assert not stdout
    if ancestor.startswith("scp"):
        from dot_bridge.cli import _build_parser
        import shlex

        [hint] = stderr.splitlines()
        command = hint[hint.index("dot_bridge ") :].removesuffix(".")
        assert command == "dot_bridge compute copy --help"
        with pytest.raises(SystemExit) as result:
            _build_parser().parse_args(shlex.split(command)[1:])
        assert result.value.code == 0
    else:
        assert not stderr
