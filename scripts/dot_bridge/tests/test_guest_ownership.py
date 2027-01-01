"""The guest belongs to its user (#156), and its network and Tailscale start for a known reason (#153, #164, PNT-1)."""

import base64
import hashlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import history
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row, args_for
from test_podnet_warp import ARGV, RUN

from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import endpoint, guest_up, podnet, stage, trust, verify

posix = pytest.mark.skipif(os.name == "nt", reason="needs POSIX owners, modes, links and sockets")
run_program = subprocess.run  # Some tests below replace it.
NOTHING = "{ :; }"  # The body of a shell function that does nothing.
AGENT = "/home" + "/agent"  # The account of the service in its containers.
NODE = {"device_ref": "owned", "node_sha": node.tw.sha("owned"), "tag": "tag:test"}


# --- admission: identity and an SSH answer (#156) ----------------------------------------------------------


def certified(f, monkeypatch, *, remote, enroll=None):
    """One certification and commit of an enrolled guest whose identity and SSH routes are proven."""
    row = admitted_row(f, guest_options={"persistent": True}, guest_node=dict(NODE), guest_net="podnet")
    monkeypatch.setattr(guest, "execute", lambda *a: "{}")
    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(admission, "clock_check", lambda sample: None)
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(admission, "certify", Mock())
    monkeypatch.setattr(node, "enroll", enroll or Mock())
    monkeypatch.setattr(admission.subprocess, "run", Mock())
    row["compute"]["admission"] = "certifying"
    f.m._store(HANDLE, row)
    admission.certification(f.m, HANDLE, row)
    row["compute"]["timer"]["last_tick"] = admission.time.time()
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, row["compute"]["grant"])))
    f.m._store(HANDLE, row)
    return admission.derive(f.m, HANDLE, admission.commit(f.m, HANDLE, f.m.record(HANDLE)))


def nothing_works(manager, worker, row, route, argv, check=True, **kwargs):
    if argv == ["sh", "-c", "command -v tmux || true"] or not check:
        return ""
    raise BridgeError("SSH command failed (exit 127). not found", code="environment_unverified")


def test_a_guest_whose_user_removed_every_tool_stays_ready(lease, monkeypatch):  # noqa: F811
    report = certified(lease, monkeypatch, remote=nothing_works)
    assert report["state"] == "ready", report.get("causes")
    assert report["ssh_argv"] and set(report["core_checks"]) == {"R1", "R2", "R8", "guest_tailnet"}
    advice = {line.partition(":")[0]: line for line in report["advice"]}
    assert set(advice) == {"attach", "tools", "network", "sudo", "tls", "container"}
    assert "apt-get install tmux" in advice["attach"] and "ssh works" in advice["attach"]
    assert admission.ready_line({**report, "route_chosen": "portal"}).count("\nnote: ") == 6


def test_no_ssh_answer_still_refuses(lease, monkeypatch):  # noqa: F811
    def remote(*args, **kwargs):
        raise AssertionError("no route is certified")

    monkeypatch.setattr(admission, "guest_checks", remote)
    row = admitted_row(lease, guest_options={"persistent": True}, guest_node=dict(NODE), admission="certifying")
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(admission.subprocess, "run", Mock())
    monkeypatch.setattr(admission, "certify", Mock(side_effect=ConnectionError("no answer")))
    admission.certification(lease.m, HANDLE, row)
    lease.m._store(HANDLE, row)
    report = admission.derive(lease.m, HANDLE, admission.commit(lease.m, HANDLE, lease.m.record(HANDLE)))
    assert report["state"] == "degraded" and report["ssh_argv"] is None


@pytest.mark.parametrize("definitive", [False, True])
def test_after_a_restart_a_node_that_is_not_back_does_not_lock_the_portal(lease, monkeypatch, definitive):  # noqa: F811
    """#160: the lease stayed locked for 19 and 92 minutes although SSH over the portal had passed."""
    code = "environment_unverified" if definitive else "upstream_unavailable"
    failed = BridgeError("node", code=code, details={"reason": "guest_node_offline"})
    report = certified(lease, monkeypatch, remote=nothing_works, enroll=Mock(side_effect=failed))
    assert report["state"] == "degraded" and bool(report["ssh_argv"]) is not definitive
    assert report["causes"][0]["check"] == "guest_tailnet"


def test_attach_says_what_is_missing_and_opens_the_session_that_a_restart_ended(lease, monkeypatch):  # noqa: F811
    certified(lease, monkeypatch, remote=nothing_works)
    ssh = Mock(return_value=NS(returncode=0))
    monkeypatch.setattr(session, "ssh", ssh)
    admission.connect(lease.m, args_for("attach", command=[]))
    program = ssh.call_args.args[-1]
    assert program[:2] == ["sh", "-c"] and "new-session -d -s main" in program[2]
    if os.name == "posix":
        said = run_program(["/bin/sh", *program[1:]], env={"PATH": "/nowhere"}, capture_output=True, text=True)
        assert said.returncode == 127 and "sudo apt-get install tmux" in said.stderr


def test_the_guest_directory_is_made_without_tmux(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease, guest_options={"persistent": True})
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", lambda *a: row["compute"]["grant"])
    monkeypatch.setattr(session, "setup", Mock())
    monkeypatch.setattr(admission, "certification", Mock(return_value=True))
    direct = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(guest, "direct", direct)
    assert admission.admit(lease.m, HANDLE, row)
    program = direct.call_args.args[2][2]
    if os.name == "posix":
        standins = f"test() {NOTHING}; sync() {NOTHING}; tmux() {{ false; }}; mkdir() {NOTHING}"
        done = subprocess.run(["/bin/bash", "-c", f"{standins}; {program}"], capture_output=True)
        assert done.returncode == 0


def test_how_the_last_life_ended_reaches_status(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease, guest_options={"net": "podnet", "ram_percent": 80})
    end = {
        "at": "2026-12-25T01:02:03Z",
        "lived_s": 90,
        "cause": "the guest kernel ended itself: it lost a host thread",
        "console": "um: peer 10.1.2.3 gone: the guest ends",
        "evidence": "20261225T010203Z.txt",
    }
    seen = dict(
        name="g", host_key="ssh-ed25519 x", machine_id="a" * 32, boot_id="a" * 32, port=2022, pid=7, birth="1",
        host_fingerprint="guest", network="podnet", engine="inproc", guest_end={**end, "extra": "x" * 9000},
    )  # fmt: skip
    monkeypatch.setattr(guest, "prepare", lambda *a: "c" * 64)
    monkeypatch.setattr(guest, "reserve_allocation", Mock())
    monkeypatch.setattr(guest, "seen", lambda *a, **k: dict(seen))
    for name in ("pin", "fingerprint", "identity"):
        monkeypatch.setattr(guest.compute_keys, name, lambda *a: "fixture")
    guest.setup(lease.m, HANDLE, row, "platform")
    shown = admission.derive(lease.m, HANDLE, lease.m.record(HANDLE))["guest_end"]
    assert shown == {**end, "console": "um: peer [redacted] gone: the guest ends"}
    assert guest.guest_end({"at": 1}) is None and guest.guest_end(None) is None


def test_the_hostname_and_the_login_keys_are_the_users(tmp_path, monkeypatch):
    key = "ssh-ed25519 " + "A" * 68
    (tmp_path / "known_hosts").write_bytes(b"[127.0.0.1]:2022 " + key.encode() + b"\n")
    (tmp_path / "allocation.json").write_text('{"name": "allocated"}')
    monkeypatch.setattr(guest_up, "LEASE", tmp_path)
    monkeypatch.setattr(guest_up, "ssh", lambda *a, **kw: NS(stdout="b" * 32 + "\n"))
    assert guest_up.identity() == {"host_key": key, "machine_id": "b" * 32, "name": "allocated"}


@pytest.mark.parametrize("curl", [True, False])
def test_a_guest_without_python_is_not_refused(tmp_path, monkeypatch, capsys, curl):
    commands = []

    def ssh(command, **kwargs):
        commands.append(command)
        if command.startswith("/usr/bin/python3 -I") or (not curl and "exec curl" in command):
            raise subprocess.CalledProcessError(127, "ssh", stderr=b"not found")

    monkeypatch.setitem(sys.modules, "trust", trust)
    monkeypatch.setattr(guest_up, "ssh", ssh)
    monkeypatch.setattr(guest_up, "INBOX", tmp_path)
    monkeypatch.setattr(guest_up, "VM", tmp_path)
    monkeypatch.setattr(guest_up, "guest_engine", lambda: "inproc")
    monkeypatch.setattr(guest_up, "record_router", lambda: None)
    monkeypatch.setattr(guest_up, "start_forward", lambda: None)
    line = "ssh-ed25519 " + base64.b64encode(b"key").decode()
    for name in ("proxy-ca.pem", "authorized_keys", "key.pub"):
        (tmp_path / name).write_text(line)
    monkeypatch.setattr(guest_up, "ssh", lambda c, **kw: NS(stdout="x") if c.startswith("ss ") else ssh(c, **kw))
    assert guest_up.check_guest("passt", {"ca_sha256": "c" * 64}, observed={"name": "g"})["network"] == "passt"
    said = capsys.readouterr().err
    assert "python3 is missing" in said and ("HTTPS was not checked" in said) is not curl
    assert "exec curl" in commands[-1] and commands[-1].endswith("https://pypi.org/simple/pip/")


@pytest.mark.parametrize("code,ends", [(127, False), (1, True)])
def test_only_a_failed_probe_takes_a_guest_off_its_router(monkeypatch, code, ends):
    """`up`, which the lease timer uses, kills the guest on PodnetUnavailable and starts it on passt."""
    monkeypatch.setitem(sys.modules, "trust", trust)
    monkeypatch.setitem(guest_up.PERIODIC, "on", True)
    monkeypatch.setattr(guest_up, "ssh", Mock(side_effect=subprocess.CalledProcessError(code, "ssh", stderr=b"")))
    if ends:
        with pytest.raises(guest_up.PodnetUnavailable):
            guest_up.egress("podnet")
    else:
        guest_up.egress("podnet")


@pytest.mark.parametrize("status,code", [(200, 0), (503, 1), (None, 1)])
def test_the_https_probe_needs_only_python(status, code):
    class Reply(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Reply)
    url = f"http://127.0.0.1:{server.server_port}/"
    if status:
        threading.Thread(target=server.handle_request, daemon=True).start()
    else:
        server.server_close()
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    done = subprocess.run([sys.executable, "-I", "-c", trust.HTTPS_PROBE, url], env=env, capture_output=True)
    server.server_close()
    assert done.returncode == code


# --- the certificate first, then tailscaled (#153) ---------------------------------------------------------


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """trust.main() on a tree of its own. `run` records the programs."""
    ran = []
    pem = Path(trust.__file__).with_name("isrg-root-x1.crt").read_bytes()
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))).hexdigest()

    def root(path):
        return Path(path) if Path(path).is_relative_to(tmp_path) else tmp_path / str(path).lstrip("/")

    state = NS(ran=ran, root=root, digest=digest, unit="ActiveState=active\nActiveEnterTimestampMonotonic=1\n")

    def run(argv, **kwargs):
        ran.append(argv)
        if argv[0] == "update-ca-certificates":
            root(trust.BUNDLE).parent.mkdir(parents=True, exist_ok=True)
            root(trust.BUNDLE).write_bytes(pem)
        if argv[:2] == ["/usr/sbin/sshd", "-t"] and state.__dict__.get("sshd_broken") and kwargs["check"]:
            raise subprocess.CalledProcessError(1, argv)
        code = 255 if argv[1:2] == ["-G"] and state.__dict__.get("sshd_old") else 0
        return NS(stdout=state.unit if argv[:3] == ["systemctl", "show", "tailscaled"] else "", returncode=code)

    def check(net="podnet"):
        ran.clear()
        monkeypatch.setattr(trust.sys, "argv", ["trust", digest, net, "inproc", key_digest])
        monkeypatch.setattr(trust.sys, "stdin", NS(buffer=NS(read=lambda: pem)))
        trust.main()
        return ran

    (root("/sys/block") / "ubda").mkdir(parents=True)
    key = b"key"
    key_digest = hashlib.sha256(key).hexdigest()
    for home in ("/root", AGENT):
        (root(home) / ".ssh").mkdir(parents=True)
        (root(home) / ".ssh/authorized_keys").write_text("ssh-ed25519 " + base64.b64encode(key).decode() + "\n")
    monkeypatch.setattr(trust, "Path", root)
    monkeypatch.setattr(trust.subprocess, "run", run)
    monkeypatch.setattr(trust, "anchor", lambda data, fingerprint: pem)
    monkeypatch.setattr(trust.os, "getuid", lambda: 0, raising=False)
    state.check = check
    return state


RESTART = ["systemctl", "restart", "tailscaled"]


@posix
def test_tailscaled_starts_again_once_the_certificate_is_there(machine):
    ran = machine.check()
    assert ran.index(["update-ca-certificates"]) < ran.index(RESTART)
    # Now it is younger than the certificate: a check must not take the user's connections down.
    started = trust.boot_seconds("CLOCK_MONOTONIC") + 60
    machine.unit = f"ActiveState=active\nActiveEnterTimestampMonotonic={int(started * 1e6)}\n"
    ran = machine.check()
    assert RESTART not in ran and ["update-ca-certificates"] not in ran
    machine.unit = "ActiveState=inactive\nActiveEnterTimestampMonotonic=0\n"
    assert RESTART not in machine.check()


@posix
def test_later_checks_leave_the_users_keys_and_ssh_server_alone(machine):
    keys = machine.root(AGENT + "/.ssh/authorized_keys")
    ours = keys.read_text()
    keys.write_text(ours + "ssh-rsa AAAA user\n")
    with pytest.raises(ValueError, match="login key"):
        machine.check()  # The first setup: only the bridge has touched this machine.
    keys.write_text(ours)
    machine.check()
    keys.write_text(ours + "ssh-rsa AAAA user\n")
    machine.sshd_broken = True
    assert ["systemctl", "reload", "ssh"] not in machine.check()
    assert keys.read_text().endswith("user\n")


@posix
def test_a_newer_ssh_server_shuts_nobody_out_after_broken_logins(machine):
    """The user can bring the guest to a newer Ubuntu. The next check then writes the setting that is known there."""
    settings = machine.root("/etc/ssh/sshd_config.d/00-compute-guest.conf")
    machine.sshd_old = True
    machine.check()
    assert "PerSourcePenalties" not in settings.read_text()
    machine.sshd_old = False
    assert ["systemctl", "reload", "ssh"] in machine.check()
    assert "PerSourcePenalties no\n" in settings.read_text()


@posix
def test_the_tls_drill_names_missing_and_failing_clients_and_never_stops(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("mktemp", "rm", "sha256sum"):
        (tools / name).symlink_to(shutil.which(name))
    (tools / "curl").write_text("#!/bin/sh\nexit 0\n")
    (tools / "curl").chmod(0o755)
    text = (Path(trust.__file__).with_name("tls_drill.sh")).read_text()
    text = text.replace("/sys/block/ubda", str(tmp_path)).replace(
        "https://pypi.org/simple", "http://127.0.0.1:9/simple"
    )
    done = subprocess.run(
        ["/bin/sh", "-s", "--", "inproc", "0" * 64],
        input=text,
        env={"PATH": str(tools)},
        capture_output=True,
        text=True,
    )
    said = dict(reversed(line.split()) for line in done.stdout.splitlines() if line.startswith("compute-tls-"))
    assert done.returncode == 0, done.stderr
    assert said["curl"] == "compute-tls-ok" and said["requests"] == "compute-tls-failed"
    assert {n for n, v in said.items() if v == "compute-tls-missing"} == {"certificate", "node", "uv", "docker"}


# --- the router ----------------------------------------------------------------------------------------------


@posix
def test_a_failed_start_with_the_way_for_tailscale_is_followed_by_one_without(tmp_path):
    argv = [str(tmp_path / "net.sock") if word == str(RUN / "net.sock") else word for word in ARGV]
    route, rules = tmp_path / "podnet-route.yml", tmp_path / "route.rules"
    options = podnet.prepare(tmp_path, argv, "out")
    assert options[3:] == ["--ready-file", str(tmp_path / "podnet-ready.json"), "--start-timeout", "60"]
    lines = route.read_text().splitlines()
    assert "    via: out" in lines and f"    rules: {rules}" in lines and "  warp: warp" in lines
    assert rules.read_text() == (
        "domain:tailscale.com=warp\ndomain:.tailscale.com=warp\ncidr:198.18.0.0/15=out\ncidr:0.0.0.0/0=warp\n"
    )
    assert (tmp_path / "podnet-wait").exists()
    # The installer did not take the marker away, so that router never became ready.
    podnet.prepare(tmp_path, argv, "out")
    assert "warp" not in route.read_text() and "rules" not in route.read_text()
    podnet.prepare(tmp_path, argv, "out")
    assert "rules" in route.read_text()
    podnet.prepare(tmp_path, argv, "warp")
    assert "  warp: warp:lanes=4" in route.read_text().splitlines() and "rules" not in route.read_text()


@posix
@pytest.mark.parametrize("old", [{"previous": True}, {"waits": False}])
def test_the_previous_router_and_installer_get_only_what_they_know(tmp_path, old):
    argv = [str(tmp_path / "net.sock") if word == str(RUN / "net.sock") else word for word in ARGV]
    assert podnet.prepare(tmp_path, argv, "out", **old) == ["route", "--config", str(tmp_path / "podnet-route.yml")]
    text = (tmp_path / "podnet-route.yml").read_text()
    assert "warp" not in text and ("udp:" in text) is ("waits" in old)
    assert not (tmp_path / "podnet-wait").exists()


def test_every_router_pin_is_accepted_and_nothing_else():
    pins = verify.read_pins()
    every = {value for name, value in pins.items() if name.startswith("PIN_PODNET")}
    assert podnet.accepted(pins) == verify.accepted(pins, "PODNET") == every == endpoint.router_digests(pins)
    assert every >= {pins["PIN_PODNET"], pins["PIN_PODNET_PREVIOUS"]}


@pytest.fixture
def container(tmp_path, monkeypatch):
    """stage.py on a workspace of its own, with a snapshot that was baked with the previous router."""
    workspace = tmp_path / "w"
    baked = workspace / "compute-guest-in"
    baked.mkdir(parents=True, mode=0o755)
    sha = lambda data: hashlib.sha256(data).hexdigest()  # noqa: E731
    pins = {"PODNET": sha(b"new"), "PODNET_PREVIOUS": sha(b"old")}
    for name in ("setup.sh", "kit.pin", "resize2fs", "debugfs", "e2fsck"):
        (baked / name).write_bytes(name.encode())
        pins[name.upper().replace(".", "_")] = sha(name.encode())
    (baked / "podnet").write_bytes(b"old")
    fetched = workspace / HANDLE / "fetched"  # compute_guest.fetch_files brings the current one before the first start.
    fetched.mkdir(parents=True, mode=0o700)
    (workspace / HANDLE).chmod(0o700)
    (fetched / sha(b"new")).write_bytes(b"new")
    (baked / "proxy-ca.pem").write_bytes(b"pem")
    (baked / "proxy-ca.sha256").write_text("c" * 64)
    real = os.open
    monkeypatch.setattr(stage.os, "open", lambda p, *a, **kw: real(workspace if p == "/workspace" else p, *a, **kw))
    text = "".join(f"PIN_{k}={v}\n" for k, v in pins.items()).encode()
    kit = {"pins.env": text, "guest_up.py": b"newer"}
    whole = lambda pins, program: guest.kit_digest({"pins.env": sha(pins), "guest_up.py": sha(program)})  # noqa: E731
    known = [whole(text, b"newer"), whole(b"earlier pins", b"earlier")]

    def run(*, report_kit=False):
        result = stage.stage(HANDLE, "ssh-ed25519 " + "A" * 68, kit, "podnet", known, report_kit=report_kit)
        assert result == "c" * 64 + (" " + known[0] if report_kit else "")
        return workspace / HANDLE

    return run


@posix
def test_a_start_on_a_snapshot_with_the_previous_router_takes_the_current_one_or_nothing(container):
    root = container()
    assert (root / "in/podnet").read_bytes() == b"new"
    (root / "in/podnet").write_bytes(b"old")
    container()
    assert (root / "in/podnet").read_bytes() == b"new"
    for path in (root / "fetched").iterdir():
        path.unlink()
    container()  # The lease has it.
    (root / "in/podnet").write_bytes(b"old")
    with pytest.raises(ValueError, match="incorrect guest artifact: podnet"):
        container()


@contextmanager
def guest_that_runs(root):
    """Its supervisor listens on this socket."""
    import socket

    cwd = os.getcwd()
    with socket.socket(socket.AF_UNIX) as listener:
        os.chdir(root)
        try:
            listener.bind("guest.sock")
        finally:
            os.chdir(cwd)
        listener.listen(1)
        yield


def contents(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@posix
def test_a_running_guest_keeps_the_kit_that_started_it(container):
    root = container()
    (root / "kit/guest_up.py").write_bytes(b"earlier")
    (root / "kit/pins.env").write_bytes(b"earlier pins")
    with guest_that_runs(root):
        container()
        assert (root / "kit/guest_up.py").read_bytes() == b"earlier"
    container()
    assert (root / "kit/guest_up.py").read_bytes() == b"newer"


@posix
@pytest.mark.parametrize("program", [b"of a later version", b"earlier"])
def test_nothing_is_written_under_a_running_guest_with_another_kit(container, program):
    """One file that this bridge does not know, or a mix of two kits that it knows: each file alone would pass."""
    root = container()
    (root / "kit/guest_up.py").write_bytes(program)
    before = contents(root)
    with guest_that_runs(root):
        with pytest.raises(stage.UnknownKit, match="Nothing was changed"):
            container()
        assert contents(root) == before
    container()  # It was shut down. Now it gets the kit of this version.
    assert (root / "kit/guest_up.py").read_bytes() == b"newer"


@posix
def test_a_guest_never_starts_with_a_mix_of_two_kits(tmp_path):
    """A full disk can end the staging between two files. Each of them alone would be known."""
    root = tmp_path / HANDLE / "kit"
    root.mkdir(parents=True)
    (root / "guest_up.py").write_text("def main(receipt): print('started')")
    (root / "pins.env").write_text("one")
    digests = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in root.iterdir()}
    code = guest.VERIFY.replace('Path("/workspace")', f"Path({str(tmp_path)!r})")

    def start(kits):
        asked = json.dumps({"files": sorted(digests), "kits": kits})
        argv = [sys.executable, "-IB", "-c", code, HANDLE, asked, "up"]
        return subprocess.run(argv, capture_output=True, text=True)

    assert start([guest.kit_digest(digests)]).stdout == "started\n"
    mixed = start(
        [guest.kit_digest({**digests, "pins.env": "a" * 64}), guest.kit_digest({**digests, "guest_up.py": "b" * 64})]
    )
    assert mixed.returncode == guest.KIT_CHANGED_EXIT and not mixed.stdout and "another version" in mixed.stderr


def test_the_code_names_the_kit_that_it_was_built_with():
    """After a change of a kit file: the old KIT_DIGEST goes into PREVIOUS_KITS if machines run with it."""
    files = {name: hashlib.sha256(body).hexdigest() for name, body in guest.payload().items()}
    staging = hashlib.sha256((guest.KIT / "stage.py").read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert (guest.kit_digest(files), staging) == (guest.KIT_DIGEST, guest.STAGE_DIGEST)
    assert guest.known_kits({})[0] == guest.KIT_DIGEST and len(set(guest.PREVIOUS_KITS)) == len(guest.PREVIOUS_KITS)


# The kit of the guests that ran the kernel of 2026-12-18 when the release with Linux 7.4 came.
KIT_OF_BEFORE = {
    "release_cache.py": "2567f4e5b4d89ea6adccc16dee431435c921bc05279fcf818d12a8b2a2be4cad",  # PinnedSha256
    "endpoint.py": "9cb754fc00db3a1b73a51d8605aeb8ad3c2f617acbb614affe01d69ee9167943",  # PinnedSha256
    "portal.py": "6bc882142790959bb3ecceec0ee1bd6cfcd376e623bcc9910d721a0019771880",  # PinnedSha256
    "guest-up": "90393e140d5a79909e91d32b417cd70758d94a084004a6f888af61292544106a",  # PinnedSha256
    "guest_up.py": "6a109f131b6b1c904562a1ebe642a21e36158874de7bf27f378f355f911f3554",  # PinnedSha256
    "sizing.py": "49cd26a7fd6c89c944bf88be96827ceb1381b8ac689784d88279efed01881e92",  # PinnedSha256
    "verify.py": "29bd8b6e284d961551777f4fc191803647f0af1cc322981b3524591a5c809403",  # PinnedSha256
    "ssh_client.py": "859bee2c6182528b3c97c661dd62e9dd5347aa5ebebcb260652781b7ab006940",  # PinnedSha256
    "trust.py": "c446cc5f1238e591c72e006ca0e88ce4a7cf86fef94097ca6fc933d4d941150e",  # PinnedSha256
    "podnet.py": "871e73cbcbd1a8a9f468f8ff8ded1ab1b75b36b56d287e49fc4992c18e05d380",  # PinnedSha256
    "pins.env": "96ed0c6f9e5355d4c74ede4e26dbd521fe7355e0588853e6d8fab1877f7b2fd0",  # PinnedSha256
    "tls_drill.sh": "5009d941b4941c3b108e50539a916702a59c6d22b4c3b6887667fa5183f9eb1f",  # PinnedSha256
}


def test_a_new_release_knows_the_kits_that_run_today():
    moved = "730407ef2d3453a59fdd226c2592369b5207db895298128270943d555f401781"  # PinnedSha256, the router pin by hand
    assert set(KIT_OF_BEFORE) == set(guest.payload())
    assert guest.kit_digest(KIT_OF_BEFORE) in guest.known_kits({})
    assert guest.kit_digest({**KIT_OF_BEFORE, "pins.env": moved}) in guest.known_kits({})


def test_the_kit_and_the_snapshots_of_the_first_linux_7_4_build_are_known():
    package = Path(__file__).resolve().parents[1]

    def digest(name):
        path = f"e14a8a7c:./src/dot_bridge/guest_kit/{name}"
        return hashlib.sha256(subprocess.check_output(["git", "show", path], cwd=package)).hexdigest()

    history.need("e14a8a7c")
    pins = verify.read_pins()
    assert guest.kit_digest({name: digest(name) for name in guest.FILES}) in guest.known_kits({})
    assert digest("vm/setup.sh") in verify.accepted(pins, "SETUP_SH")
    assert digest("vm/kit.pin") in verify.accepted(pins, "KIT_PIN")


# --- our own relay is only the fallback (#153) -----------------------------------------------------------------


def enrolled(monkeypatch, *, probe=b"direct\n", record=None, states=("Running",), relay="https://relay.example"):
    service = Mock()
    service.config = NS(
        tag="tag:test", tailbridge_url="https://fixture.invalid/x", tailbridge_sha256="d" * 64, control_relay=relay,
        derp_ws_stock=True, fallback=None, key_expiry_s=300,
    )  # fmt: skip
    service.require_api.return_value.tagged_devices.return_value = []
    service.require_api.return_value.mint_key.return_value = ("id", "fixture-key")
    service._confirm_owned.return_value = True
    monkeypatch.setattr(node, "workers", lambda *a: service)
    monkeypatch.setattr(node, "local", lambda *a, **kw: None)
    monkeypatch.setattr(node, "NODE_WAIT_S", 0, raising=False)
    states, log = list(states), []

    def ssh(manager, worker, row, route, argv, **kwargs):
        text = " ".join(argv)
        if "derpmap" in text:
            log.append("probe")
            return NS(returncode=0, stdout=probe)
        if "NATIVE=stock:" in text:
            log.append("install " + (argv[8] or "direct"))
            return NS(returncode=0, stdout=b"NATIVE=stock:1,ids:1")
        if "cloud stop" in text and "NATIVE" not in text:
            log.append("restart")
            return NS(returncode=0, stdout=b"")
        if node.HANDOFF in argv:
            return NS(returncode=0, stdout=(argv[5] + " " + argv[4]).encode())
        if "status --json" in text:
            state = states.pop(0) if len(states) > 1 else states[0]
            data = {"BackendState": state, "Self": {"ID": "owned", "Tags": ["tag:test"]}}
            return NS(returncode=0, stdout=json.dumps(data).encode())
        if argv[0] == "python3":
            return NS(returncode=0, stdout=json.dumps({"environment.sh": "e" * 64}).encode())
        return NS(returncode=0, stdout=b"")

    monkeypatch.setattr(session, "ssh", ssh)
    row = {"compute": {"uml_identity": {"name": "guest"}, "guest_options": {"persistent": True}}}
    if record is not None:
        row["compute"]["guest_node"] = {
            **NODE, "managed": {"environment.sh": "e" * 64}, "native_ids": True, "stock": False, **record
        }  # fmt: skip
    join = node.enroll  # certified() puts another one in its place.
    return lambda: join(Mock(), HANDLE, row, "portal"), log, row["compute"]


@pytest.mark.parametrize("probe,used", [(b"direct\n", "direct"), (b"relayed\n", "https://relay.example")])
def test_the_relay_is_used_only_where_tailscale_does_not_work_without_it(monkeypatch, probe, used):
    enroll, log, member = enrolled(monkeypatch, probe=probe)
    assert enroll() == "joined"
    assert log == ["probe", "install " + used]
    assert member["guest_node"]["relayed"] is (used != "direct")


def test_without_a_relay_nothing_is_probed(monkeypatch):
    enroll, log, _ = enrolled(monkeypatch, relay=None)
    assert enroll() == "joined" and log == ["install direct"]


def test_a_node_that_is_stuck_after_a_restart_is_started_again(monkeypatch):
    """#160: NoState for 85 minutes, until somebody restarted that one service."""
    enroll, log, _ = enrolled(monkeypatch, record={}, states=("NoState", "Running"))
    assert enroll() == "joined" and log == ["restart"]


def test_a_node_whose_own_way_is_gone_moves_to_the_relay(monkeypatch):
    enroll, log, member = enrolled(
        monkeypatch, probe=b"relayed\n", record={"relayed": False}, states=("NoState", "NoState", "Running")
    )
    assert enroll() == "joined"
    assert log == ["restart", "probe", "install https://relay.example"] and member["guest_node"]["relayed"] is True


@pytest.mark.parametrize(
    "code,said,cause",
    [
        (3, b"REASON=missing_curl\n", "needs curl in the guest: sudo apt-get install curl"),
        (3, b"REASON=control_unreachable_000\n", "control_unreachable_000"),
        (4, b"PRIMARY_FAILED=download\nSTEP=download\n", "(download)"),
        (5, b"STEP=install\nLOG=x\n", "(install)"),
    ],
    ids=["curl_removed", "no_control_plane", "download", "install"],
)
def test_a_failed_move_to_the_relay_does_not_lock_the_portal(lease, monkeypatch, code, said, cause):  # noqa: F811
    """The same lock as #160, on the way to the relay. A curl that the user removed is enough to fail the move."""
    enroll, _, member = enrolled(monkeypatch, probe=b"relayed\n", record={"relayed": False}, states=("NoState",))
    answers = session.ssh

    def ssh(manager, worker, row, route, argv, **kwargs):
        if "NATIVE=stock:" in " ".join(argv):
            return NS(returncode=code, stdout=said)
        return answers(manager, worker, row, route, argv, **kwargs)

    monkeypatch.setattr(session, "ssh", ssh)
    report = certified(lease, monkeypatch, remote=nothing_works, enroll=lambda *a: enroll())
    found = report["causes"][0]
    assert report["ssh_argv"] and report["admission"] == "admitted", found
    assert found["check"] == "guest_tailnet" and found["error_class"] == "transient" and cause in found["detail"]
    assert member["guest_node"]["relayed"] is False


def test_an_offline_node_names_its_state_and_closes_only_its_route(monkeypatch):
    enroll, log, _ = enrolled(monkeypatch, record={}, states=("NoState",))
    verdict = admission.observe(enroll)
    assert verdict["error_class"] == "transient" and verdict["reason"] == "guest_node_offline"
    assert "NoState" in verdict["detail"] and log == ["restart"]


def test_enrollment_names_the_missing_program(monkeypatch):
    enroll, _, _ = enrolled(monkeypatch, relay=None)
    answers = session.ssh

    def ssh(manager, worker, row, route, argv, **kwargs):
        if "NATIVE=stock:" in " ".join(argv):
            return NS(returncode=3, stdout=b"HOME_DIR=x\nREASON=missing_curl\n")
        return answers(manager, worker, row, route, argv, **kwargs)

    monkeypatch.setattr(session, "ssh", ssh)
    with pytest.raises(BridgeError, match="needs curl in the guest: sudo apt-get install curl"):
        enroll()


def test_the_direct_probe_reads_only_the_upgrade(monkeypatch, capsys):
    import http.client

    seen = {}

    class Connection:
        def __init__(self, host, **kwargs):
            self.host = host

        def request(self, method, path, headers):
            self.path = path

        def getresponse(self):
            if self.path == "/derpmap/default":
                nodes = {str(i): {"Nodes": [{"HostName": f"derp{i}"}]} for i in (1, 2)}
                return NS(read=lambda n: json.dumps({"Regions": nodes}).encode())
            if self.host == "derp1":
                raise ConnectionResetError
            return NS(status=seen["status"])

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    for status, answer in ((101, "direct"), (403, "relayed"), (426, "relayed")):
        seen["status"] = status
        exec(node.DERP_PROBE, {})
        assert capsys.readouterr().out.strip() == answer


# --- passt proves its listener (PNT-1) ---------------------------------------------------------------------------

PASST = b"pinned passt"


def _stat(pid, comm, ppid, birth):
    return f"{pid} ({comm}) S {ppid} " + " ".join(["0"] * 17) + f" {birth} 0 0\n"


def _proc(tmp_path, *, listeners=(("tcp", "0100007F", "777"),), passt_birth="4242", ns_pid=7, depth=2):
    """A /proc where passt (PID 100) is non-dumpable: it has stat and status but no root, exe or fd links."""
    proc = tmp_path / "proc"
    net = proc / "net"
    net.mkdir(parents=True)
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    rows = {"tcp": [], "tcp6": []}
    for table, address, inode in listeners:
        rows[table].append(f"   0: {address}:07E6 {'0' * len(address)}:0000 0A 0:0 00:0 0 1000 0 {inode}\n")
    for table in ("tcp", "tcp6"):
        (net / table).write_text(header + "".join(rows[table]))
    leased = tmp_path / "parent-root/workspace/lease"
    (leased / "vm/bin").mkdir(parents=True)
    (leased / "vm/run").mkdir(parents=True)
    (leased / "vm/bin/passt").write_bytes(PASST)
    uid = os.getuid()
    parent = proc / "50"
    parent.mkdir()
    (parent / "root").symlink_to(tmp_path / "parent-root")
    (parent / "stat").write_text(_stat(50, "bash", 1, "4000"))
    (parent / "status").write_text(f"Name:\tbash\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nNSpid:\t50\t3\n")
    passt = proc / "100"
    passt.mkdir()
    (passt / "stat").write_text(_stat(100, "passt", 50, passt_birth))
    ns = "\t".join(["100", *(["9"] * (depth - 2)), str(ns_pid)])
    (passt / "status").write_text(f"Name:\tpasst\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nNSpid:\t{ns}\n")
    return proc, leased


def _record(leased):
    path = leased / "vm/run/passt-spawn.json"
    path.write_text(json.dumps({"pid": 7, "birth": "4242", "listeners": ["777"]}))
    path.chmod(0o600)


PINS = {"PIN_PODNET": "0" * 64, "PIN_PASST": hashlib.sha256(PASST).hexdigest()}


@posix
@pytest.mark.parametrize(
    "case",
    [None, "no_record", "foreign_beside", "foreign_instead", "birth", "ns_pid", "deeper", "binary", "other_lease"],
)
def test_the_spawned_passt_owns_its_listener_and_no_other_process_does(tmp_path, case):
    listeners = (("tcp", "0100007F", "777"),)
    if case == "foreign_beside":
        listeners += (("tcp6", "0" * 24 + "01000000", "888"),)
    if case == "foreign_instead":
        listeners = (("tcp", "0100007F", "999"),)
    proc, leased = _proc(
        tmp_path,
        listeners=listeners,
        passt_birth="1" if case == "birth" else "4242",
        ns_pid=8 if case == "ns_pid" else 7,
        depth=3 if case == "deeper" else 2,
    )
    if case != "no_record":
        _record(leased)
    if case == "binary":
        (leased / "vm/bin/passt").write_bytes(b"another build")
    if case == "other_lease":
        (tmp_path / "other-root/workspace/lease").mkdir(parents=True)
        (proc / "50/root").unlink()
        (proc / "50/root").symlink_to(tmp_path / "other-root")
    if case is None:
        assert endpoint.router(leased, PINS, proc) == {"pid": 100, "birth": "4242", "port": 2022}
        return
    with pytest.raises(ValueError, match="does not own the loopback listener|executable changed"):
        endpoint.router(leased, PINS, proc)


@posix
def test_the_supervisor_records_the_spawned_passt(tmp_path, monkeypatch):
    proc, leased = _proc(tmp_path)
    monkeypatch.setitem(sys.modules, "endpoint", endpoint)
    monkeypatch.setattr(guest_up, "VM", leased / "vm")
    # Inside the guest namespace passt has the PID that the installer recorded.
    (proc / "7").symlink_to(proc / "100")
    (leased / "vm/run/passt.pid").write_text("7\n")
    (leased / "vm/run").chmod(0o755)
    assert guest_up.record_router(proc) == {"pid": 7, "birth": "4242", "listeners": ["777"]}
    (proc / "7").unlink()  # Outside that namespace the process has only its other PID.
    assert endpoint.router(leased, PINS, proc)["pid"] == 100
    (proc / "7").symlink_to(proc / "100")
    (proc / "100/stat").write_text(_stat(100, "sleep", 50, "4242"))
    with pytest.raises(ValueError, match="not the spawned passt"):
        guest_up.record_router(proc)


@posix
def test_status_identifies_the_verified_fallback_router(tmp_path, monkeypatch, lease):  # noqa: F811
    proc, root = _proc(tmp_path)
    binary = root / "in/podnet"
    binary.parent.mkdir()
    binary.write_bytes(b"previous router")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    pid = proc / "100"
    (pid / "root").symlink_to(tmp_path / "parent-root")
    (pid / "exe").symlink_to(binary)
    (pid / "fd").mkdir()
    (pid / "fd/3").symlink_to("socket:[777]")
    observed = endpoint.router(root, {**PINS, "PIN_PODNET_PREVIOUS": digest}, proc)
    assert observed["podnet_sha256"] == digest

    # Use the packaged release addresses and substitute the simulated binary's digest.
    manifest = (guest.KIT / "vm/kit.pin").read_text()
    (tmp_path / "vm").mkdir()
    (tmp_path / "vm/kit.pin").write_text(manifest.replace(verify.read_pins()["PIN_PODNET_PREVIOUS"], digest))
    monkeypatch.setattr(guest, "KIT", tmp_path)
    monkeypatch.setattr(guest, "execute", lambda *args: json.dumps(observed))
    monkeypatch.setattr(guest, "local", lambda *args: None)
    result = guest.control(lease.m, HANDLE, lease.row, "status")
    assert result["podnet_version"] == "v0.4.0-beta.32"


@pytest.mark.parametrize("manifest", [None, "podnet=bad private-detail"])
def test_verified_guest_status_survives_a_missing_or_damaged_local_manifest(
    lease,  # noqa: F811
    tmp_path,
    monkeypatch,
    manifest,
):
    observed = {"state": "running", "podnet_sha256": "a" * 64}
    monkeypatch.setattr(guest, "KIT", tmp_path)
    monkeypatch.setattr(guest, "execute", lambda *args: json.dumps(observed))
    monkeypatch.setattr(guest, "local", lambda *args: None)
    if manifest is not None:
        (tmp_path / "vm").mkdir()
        (tmp_path / "vm/kit.pin").write_text(manifest, encoding="utf-8")
    result = guest.control(lease.m, HANDLE, lease.row, "status")
    assert result["state"] == "running" and result["podnet_sha256"] == observed["podnet_sha256"]
    assert "podnet_version" not in result and "kit.pin" in result["podnet_version_error"]
    assert "private-detail" not in str(result)


@posix
def test_guest_stage_reuses_verified_payload_digests_in_the_receipt(container, monkeypatch):
    sha = hashlib.sha256
    digested = []

    def counted(data=b"", **kwargs):
        if data == b"newer":
            digested.append(1)
        return sha(data, **kwargs)

    monkeypatch.setattr(hashlib, "sha256", counted)
    container(report_kit=True)
    assert digested == [1]


@posix
def test_warp_only_leaves_proxy_out_of_system_and_docker_trust(machine):
    for _ in range(2):
        ran = machine.check("warp")
        assert ["update-ca-certificates"] not in ran and RESTART not in ran
        assert machine.root("/usr/local/share/compute-proxy.pem").is_file()
        assert not machine.root("/usr/local/share/ca-certificates/compute-proxy.crt").exists()
        assert not machine.root("/etc/docker/certs.d/registry-1.docker.io/compute-proxy.crt").exists()


@posix
@pytest.mark.parametrize("saved,way", [({}, "out"), ({"via": "warp"}, "warp"), ({"via": "warp"}, "out")])
def test_legacy_route_receipt_reads_disk_policy_without_restart(tmp_path, saved, way, monkeypatch):
    from dot_bridge import compute_tls
    from dot_bridge.compute_replace_candidates import guest_options

    root = tmp_path / HANDLE
    kit = root / "kit"
    kit.mkdir(parents=True)
    (root / "settings.json").write_text(json.dumps({"net": "podnet", **saved}))
    program = (
        "import json,sys\ndef main(receipt):\n"
        "    assert receipt and sys.argv[1:] == ['up', '--lease', " + repr(HANDLE) + "]\n"
        "    print(json.dumps(" + repr({"network": "podnet", "route": way, "host_key": "key"}) + "))\n"
    )
    (kit / "guest_up.py").write_text(program)
    (kit / "guest_up.py").chmod(0o600)
    digest = guest.kit_digest({"guest_up.py": hashlib.sha256(program.encode()).hexdigest()})
    monkeypatch.setattr(guest, "FILES", ["guest_up.py"])
    monkeypatch.setattr(guest, "known_kits", lambda member: [guest.KIT_DIGEST, digest])
    monkeypatch.setattr(guest, "input_digests", lambda files: {"setup.sh": "0" * 64})  # Newer ones than it has.
    monkeypatch.setattr(guest, "local", lambda *args: None)

    def execute(manager, row, argv, timeout):
        argv[3] = argv[3].replace('Path("/workspace")', f"Path({str(tmp_path)!r})")
        return subprocess.check_output([sys.executable, *argv[1:]], text=True)

    monkeypatch.setattr(guest, "execute", execute)
    member = {"guest_options": {"net": "podnet"}}
    monkeypatch.chdir(root)
    with socket.socket(socket.AF_UNIX) as supervisor:  # It runs, so it keeps its kit.
        supervisor.bind("guest.sock")
        supervisor.listen()
        receipt = guest.control(None, HANDLE, {"compute": member}, "up")
    guest.record_network(member, receipt)
    expected = saved.get("via", "out")
    assert member["guest_options"]["via"] == expected
    assert guest_options(member)["via"] == expected
    assert bool(compute_tls.warning(member, "test")) == (expected != way)


@posix
@pytest.mark.parametrize("active,expected", [("warp", "out"), ("out", "out")])
def test_verified_receipt_reads_only_the_active_network(tmp_path, active, expected, monkeypatch):
    from dot_bridge import compute_tls

    root = tmp_path / HANDLE
    kit = root / "kit"
    kit.mkdir(parents=True)
    receipt = {"network": "podnet", "route": active, "host_key": "key", "birth": "42", "podnet_sha256": "b" * 64}
    program = "import json\ndef main(receipt): print(json.dumps(" + repr(receipt) + "))\n"
    (kit / "guest_up.py").write_text(program)
    (kit / "guest_up.py").chmod(0o600)
    ready = root / "vm/run/podnet-ready.json"
    ready.parent.mkdir(parents=True)
    ready.write_text(
        json.dumps(
            {
                "exe_sha256": receipt["podnet_sha256"],
                "start_ticks": 42,
                "networks": [{"name": "out"}, {"name": "warp", "fallback": "out", "fallback_in_use": True}],
            }
        )
    )
    digest = guest.kit_digest({"guest_up.py": hashlib.sha256(program.encode()).hexdigest()})
    monkeypatch.setattr(guest, "FILES", ["guest_up.py"])
    monkeypatch.setattr(guest, "known_kits", lambda member: [digest])
    monkeypatch.setattr(guest, "input_digests", lambda files: {})
    monkeypatch.setattr(guest, "local", lambda *args: None)

    def execute(manager, row, argv, timeout):
        argv[3] = argv[3].replace('Path("/workspace")', f"Path({str(tmp_path)!r})")
        return subprocess.check_output([sys.executable, *argv[1:]], text=True)

    monkeypatch.setattr(guest, "execute", execute)
    member = {"guest_options": {"via": active}}

    def observe():
        manager = NS(_store=lambda *args: None)
        return compute_tls.way_in_use(guest.control(manager, HANDLE, {"compute": member}, "up"))

    assert observe() == expected
    ready.write_text(ready.read_text().replace('"start_ticks": 42', '"start_ticks": 41'))
    assert observe() == active
    ready.unlink()
    os.mkfifo(ready)
    assert observe() == active


@posix
def test_timer_route_read_is_bounded_on_the_machine(tmp_path, monkeypatch):
    root = tmp_path / HANDLE / "vm/run"
    root.mkdir(parents=True)
    ready = root / "podnet-ready.json"
    state = {
        "exe_sha256": "b" * 64,
        "start_ticks": 42,
        "networks": [{"name": "warp", "fallback": "out", "fallback_in_use": True}],
    }
    ready.write_text(json.dumps({**state, "padding": "x" * 70000}))
    manager = Mock()

    def execute(env, argv, **kw):
        argv[3] = argv[3].replace('Path("/workspace")', f"Path({str(tmp_path)!r})")
        done = subprocess.run([sys.executable, *argv[1:]], capture_output=True, text=True, timeout=3)
        assert len(done.stdout) < 500
        return {"exit_code": done.returncode, "stdout": done.stdout}

    manager.service.execute.side_effect = execute
    manager.service.read_file.side_effect = lambda *a, **kw: ready.read_bytes()
    member = {
        "guest_optional_route": {"route": "warp", "birth": "42", "digest": state["exe_sha256"]},
        "guest_route": {"way": "warp", "since": 1},
    }
    row = {"compute": member, "environment_id": "test"}
    guest.refresh_route(manager, HANDLE, row)
    assert member["guest_route"]["way"] == "warp"
    ready.write_text(json.dumps(state))
    guest.refresh_route(manager, HANDLE, row)
    assert member["guest_route"]["way"] == "out"


def test_a_strict_guest_on_warp_is_drilled_as_strict(lease, monkeypatch):  # noqa: F811
    seen = []

    def remote(manager, worker, row, route, argv, check=True, **kwargs):
        seen.append(argv)
        return nothing_works(manager, worker, row, route, argv, check, **kwargs)

    strict_guest = {"persistent": True, "via": "warp", "fallback": False}
    row = admitted_row(lease, guest_options=strict_guest, guest_node=dict(NODE), guest_net="podnet")
    row["compute"].update(guest_route={"way": "warp", "since": 1}, admission="certifying")
    monkeypatch.setattr(guest, "execute", lambda *a: "{}")
    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(admission, "clock_check", lambda sample: None)
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(admission, "certify", Mock())
    monkeypatch.setattr(node, "enroll", Mock())
    monkeypatch.setattr(admission.subprocess, "run", Mock())
    lease.m._store(HANDLE, row)
    admission.certification(lease.m, HANDLE, row)
    drills = [argv for argv in seen if argv[:3] == ["sh", "-s", "--"]]
    assert drills and drills[0][-1] == "strict"


def test_only_released_kits_stay_known():
    # A kit between 0.2.4 and the next release never ran on anybody's machine. The first six digits name each.
    unreleased = ("c4e52a", "9678ec", "35bc22", "183a33", "93876e")
    assert not [kit for kit in guest.PREVIOUS_KITS if kit.startswith(unreleased)]
    released = "cf6820c8e42a7604966406d74b76449d4708e1c7025e73bdff425cce0da30314"  # PinnedSha256, 0.2.3 and 0.2.4
    assert released in guest.PREVIOUS_KITS


@posix
def test_the_users_own_trust_in_the_proxy_only_warns_in_a_strict_guest(machine, capsys):
    pem = Path(trust.__file__).with_name("isrg-root-x1.crt").read_bytes()
    machine.check("warp")
    bundle = machine.root(trust.BUNDLE)
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_bytes(pem)  # Installed by the user of the guest.
    machine.check("warp")
    assert "guest-up: warning:" in capsys.readouterr().err


@posix
@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
def test_the_drill_of_a_strict_guest_accepts_the_users_own_trust_in_the_proxy(tmp_path):
    source = (Path(trust.__file__).with_name("tls_drill.sh")).read_text(encoding="utf-8")
    found = source[source.index("certificate() {") : source.index("python=/usr/bin/python3")]
    anchor = Path(trust.__file__).with_name("isrg-root-x1.crt")
    found = found.replace("/usr/local/share/compute-proxy.pem", str(anchor))
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(anchor.read_text("ascii"))).hexdigest()
    program = f'bundle="{anchor}"\n{found}certificate "$1" strict'
    done = subprocess.run(["sh", "-c", program, "sh", digest], capture_output=True, text=True)
    assert done.returncode == 0 and "warning" in done.stderr, done.stderr
    assert subprocess.run(["sh", "-c", program, "sh", "0" * 64], capture_output=True).returncode != 0


@posix
def test_the_users_own_trust_in_the_proxy_reaches_status_and_check(monkeypatch, tmp_path):
    from dot_bridge import compute_guest, compute_tls

    for name in ("in", "vm"):
        (tmp_path / name).mkdir()
    key = "ssh-ed25519 " + base64.b64encode(b"k" * 51).decode()
    for name in ("in/authorized_keys", "vm/key.pub"):
        (tmp_path / name).write_text(key)
    (tmp_path / "in/proxy-ca.pem").write_bytes(b"ca")
    said = [b""]
    monkeypatch.setattr(guest_up, "INBOX", tmp_path / "in")
    monkeypatch.setattr(guest_up, "VM", tmp_path / "vm")
    monkeypatch.setattr(guest_up, "HERE", Path(trust.__file__).parent)
    monkeypatch.setattr(guest_up, "ssh", lambda *a, **kw: NS(stderr=said[0]))
    monkeypatch.setattr(guest_up, "egress", lambda network: None)
    monkeypatch.setattr(guest_up, "guest_engine", lambda: "inproc")
    monkeypatch.setattr(guest_up.Path, "exists", lambda self: True)
    (tmp_path / "vm/run").mkdir()
    (tmp_path / "vm/run/passt.pid").write_text(str(os.getpid()))
    config = {"fallback": False, "ca_sha256": "a" * 64}
    member = {"guest_options": {"net": "podnet", "via": "warp", "fallback": False}}
    for warned in (True, False):
        said[0] = (
            b"guest-up: warning: this strict guest trusts the certificate of the platform's proxy\n" if warned else b""
        )
        reply = guest_up.check_guest("warp", config, {"name": "g"})
        assert reply["proxy_trusted"] is warned
        compute_guest.record_network(member, reply)
        found = [item["reason"] for item in compute_tls.findings(member, "dev")]
        assert ("proxy_trusted" in found) is warned


@pytest.mark.parametrize("writable", [False, True])
def test_early_login_waits_for_workspace_write(lease, monkeypatch, writable):  # noqa: F811
    row = admitted_row(lease, guest_options={}, admission="allocating")
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", lambda *a: row["compute"]["grant"])
    monkeypatch.setattr(session, "setup", Mock())
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({"boot_id": "boot-1"}, row["compute"]["grant"]))
    direct = Mock(return_value={"exit_code": 0, "stdout": "compute-workspace " + ("open" if writable else "closed")})
    monkeypatch.setattr(guest, "direct", direct)

    def certify(manager, worker, row):
        admission.usable(manager, worker, row, "portal", {"ok": True}, {"ok": True})
        return True

    monkeypatch.setattr(admission, "certification", certify)
    notices = []
    with admission.announcing(notices.append):
        assert admission.admit(lease.m, HANDLE, row)
    assert bool(notices) == writable
    assert guest.FOLDER_DRILL.decode() in direct.call_args.args[2][2]
