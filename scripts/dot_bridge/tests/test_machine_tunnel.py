# SPDX-License-Identifier: 0BSD
"""Registration, the guarded way to the gateway and the supervisor of all tunnels."""

import http.client
import json
import os
import ssl
import sys
import tarfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from machine_harness import Gateway, LocalSupervisor, end_host, make_home, make_host, make_ssh, tunnel_pids, until

from dot_bridge import autostart, cli, machine_supervisor, machines
from dot_bridge.errors import BridgeError, ValidationError

linux = pytest.mark.skipif(sys.platform != "linux", reason="The machine side is a Linux program.")


@pytest.fixture
def place(tmp_path, monkeypatch):
    gateway = Gateway()
    home = make_home(tmp_path / "home", gateway)
    monkeypatch.setattr(machines, "_ssh", lambda: sys.executable)
    for name, value in dict(BEAT_S=0.3, SILENCE_S=2, START_GAP_S=0, GATEWAY_WAIT_S=2).items():
        monkeypatch.setattr(machine_supervisor, name, value)
    place = type("Place", (), dict(folder=tmp_path, gateway=gateway, home=home, supervisor=None))()
    yield place
    if place.supervisor:
        place.supervisor.close()
    gateway.close()
    if sys.platform == "linux":
        end_host(tmp_path / "hosts")


def register(place, name, token=None):
    machines.add(place.home, name, host="nowhere.invalid")
    if token:
        digest = machines.hashlib.sha256(token.encode()).hexdigest()
        machines._change(place.home, lambda rows: rows[name].update(token_sha256=digest))


def ask(place, method, path, token, body=None, **headers):
    """A request as the machine sends it, without the SSH part of the way."""
    context = ssl.create_default_context(cafile=str(place.supervisor.root / "tls" / "ca.pem"))
    conn = http.client.HTTPSConnection("127.0.0.1", place.supervisor.value.port, timeout=20, context=context)
    try:
        conn.request(method, path, body, {"Authorization": f"Bearer {token}", **headers})
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read() or b"{}") if reply.status >= 400 else reply.read()
    finally:
        conn.close()


def test_machine_token_allows_model_requests_only(place):
    register(place, "a", "a" * 64)
    register(place, "b", "b" * 64)
    place.supervisor = LocalSupervisor(place.home)
    turn = {"x-dot-bridge-machine-turn": "1" * 32, "x-dot-bridge-plane": "subagent", "x-dot-bridge-effort": "low"}
    status, body = ask(place, "POST", "/v1/responses", "a" * 64, b"hi", **turn)
    assert status == 200 and b"model says hi" in body
    headers = place.gateway.seen[-1][1]
    assert headers["authorization"] == "Bearer " + place.gateway.token
    assert not [name for name in headers if name.startswith("x-dot")]
    assert ask(place, "GET", "/v1/codex/models?client_version=1", "b" * 64)[0] == 200
    assert ask(place, "GET", "/healthz", "a" * 64)[0] == 200
    seen = len(place.gateway.seen)
    for method, path in (
        ("POST", "/mcp"),
        ("GET", "/v1/analytics"),
        ("GET", "/v1/quota"),
        ("POST", "/v1/projects/x/turns"),
        ("GET", "/v1/files/x"),
        ("POST", "/v1/messages"),
        ("GET", "/v1/responses"),
        ("GET", "/backend-api/wham/usage"),
    ):
        status, error = ask(place, method, path, "a" * 64, b"")
        assert (status, error["error"]["code"]) == (403, "machine_route_refused"), path
    for token in ("c" * 64, place.gateway.token, ""):
        status, error = ask(place, "POST", "/v1/responses", token, b"")
        assert (status, error["error"]["code"]) == (401, "machine_token_refused")
    assert len(place.gateway.seen) == seen
    machines.remove(place.home, "a")
    assert ask(place, "POST", "/v1/responses", "a" * 64, b"")[0] == 401
    assert ask(place, "POST", "/v1/responses", "b" * 64, b"")[0] == 200


def test_removal_cuts_a_running_stream(place):
    register(place, "a", "a" * 64)
    register(place, "b", "b" * 64)
    place.supervisor = LocalSupervisor(place.home)
    place.gateway.hold = 8
    results = []

    def run():
        try:
            results.append(ask(place, "POST", "/v1/responses", "a" * 64, b"slow"))
        except (OSError, http.client.HTTPException) as exc:
            results.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    until(lambda: place.gateway.seen)
    begun = time.monotonic()
    machines.remove(place.home, "a")
    thread.join(6)
    assert time.monotonic() - begun < 6 and isinstance(results[0], Exception)


def test_gateway_that_spends_codex_credits_is_refused(place):
    register(place, "a", "a" * 64)
    path = place.home / ".dot_bridge" / "managed.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()), settings=dict(allow_codex_credits=True))))
    place.supervisor = LocalSupervisor(place.home)
    status, error = ask(place, "POST", "/v1/responses", "a" * 64, b"x")
    assert (status, error["error"]["code"]) == (403, "machine_payer_refused") and not place.gateway.seen


def test_stranger_on_the_gateway_port_gets_no_token(place, monkeypatch):
    register(place, "a", "a" * 64)
    path = place.home / ".dot_bridge" / "managed.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()), instance="f" * 32)))
    place.supervisor = LocalSupervisor(place.home)
    started = []

    async def start(seen):
        started.append(seen)

    monkeypatch.setattr(place.supervisor.value.gateway, "start", start)
    status, error = ask(place, "POST", "/v1/responses", "a" * 64, b"x")
    assert (status, error["error"]["code"]) == (503, "gateway_unavailable")
    assert started and not place.gateway.seen


def test_registration(place, capsys):
    register(place, "a")
    with pytest.raises(ValidationError):
        machines.add(place.home, "a", host="other")
    for bad in (dict(name="-x"), dict(name="b", host="-oProxyCommand=x"), dict(name="b", ssh_config="missing")):
        with pytest.raises(ValidationError):
            machines.add(place.home, **bad)
    with pytest.raises(ValidationError):
        machines.add(place.home, "b", directory="relative")
    row = machines.load(place.home)["a"]
    assert row["dir"].startswith("~/.dot_bridge/machine/") and "token_sha256" not in row
    assert cli.main(["--codex-home", str(place.home), "machine", "list", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["machines"][0]["tunnel"] == {"state": "off"} and not shown["supervisor"]
    assert cli.main(["--codex-home", str(place.home), "machine", "remove", "a"]) == 0
    assert not machines.load(place.home)
    with pytest.raises(BridgeError) as gone:
        machines.machine(place.home, "a")
    assert gone.value.code == "machine_unknown"


def test_a_compute_lease_as_a_machine(place):
    """The lease's own SSH config with its pinned key and proxy. Forwards are allowed on the command line."""
    lease = "env-" + "a" * 32
    row = machines.add(place.home, "guest", lease=lease)
    text = machines.Path(row["ssh_config"]).read_text(encoding="utf8")
    assert row["host"] == lease + ".dbr" and row["lease"] == lease
    assert "Host *.dbr" in text and "compute proxy" in text and "KnownHostsCommand" in text
    with pytest.raises(ValidationError):
        machines.add(place.home, "other", lease=lease, host="h")
    with pytest.raises(BridgeError):
        machines.add(place.home, "other", lease="unknown-name")


def test_certificate_is_renewed_long_before_its_end(tmp_path):
    from dot_bridge.remote_mcp import prepare_tls

    prepare_tls(tmp_path)
    first = (tmp_path / "ca.pem").read_bytes()
    prepare_tls(tmp_path, days=60)
    assert (tmp_path / "ca.pem").read_bytes() == first
    prepare_tls(tmp_path, days=366)
    assert (tmp_path / "ca.pem").read_bytes() != first


def test_git_bash_paths_of_the_machine_commands():
    """Git Bash rewrites /workspace to a folder of its own installation before the program sees it."""
    from dot_bridge import msys_paths

    def cygpath(value):
        return "C:/Program Files/Git/" if value == "/" else None

    for form in (["--dir", "C:/Program Files/Git/workspace/x"], ["--dir=C:/Program Files/Git/workspace/x"]):
        argv = ["machine", "add", "a", *form, "--ssh-config", "/c/x/config", "--client", "/opt/client"]
        parsed = cli._build_parser().parse_args(msys_paths.convert_argv(argv, cli._build_parser(), cygpath=cygpath))
        assert parsed.machine_folder == "/workspace/x" and parsed.machine_client == "/opt/client"
        assert str(parsed.ssh_config).replace("/", "\\") == "C:\\x\\config"


def test_ssh_options_beat_the_users_file():
    row = dict(ssh="ssh", ssh_config="C:/x/config", host="h")
    argv = machine_supervisor.ssh_argv(row, "cmd", "-o", "ClearAllForwardings=no")
    assert argv[:3] == ["ssh", "-F", "C:/x/config"] and argv[-2:] == ["h", "cmd"]
    for option in ("BatchMode=yes", "ServerAliveInterval=5", "ControlPath=none", "ClearAllForwardings=no"):
        assert option in argv
    assert '"' not in machine_supervisor.BOOT


def test_scheduled_check_brings_the_supervisor_back(place, monkeypatch):
    called = []
    monkeypatch.setattr(autostart, "keep_supervisor", called.append)
    monkeypatch.setattr(autostart, "gateway_info", lambda *_: dict(running=True, owned=True, healthy=True))
    monkeypatch.setattr(autostart, "installed_command", lambda: place.folder / "dot_bridge")
    spec = autostart.scheduler.settings(place.home.resolve(), (place.folder / "dot_bridge").absolute())
    receipt = machines.Path(spec["helper"]).with_name("receipt.json")
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps(spec))
    assert autostart.registration(place.home, "check")["healthy"]
    assert called == [place.home]


def test_a_broken_supervisor_never_breaks_the_scheduled_check(place, monkeypatch, capsys):
    def fail(home, **_):
        raise BridgeError("no openssl", code="machine_not_ready")

    monkeypatch.setattr(machines, "ensure_supervisor", fail)
    machines.keep_supervisor(place.home)
    assert "no openssl" in capsys.readouterr().err


def test_one_supervisor_process_and_replacement_of_an_old_one(place, monkeypatch):
    from dot_bridge import gateway

    register(place, "a")
    try:
        first = machines.ensure_supervisor(place.home)
        assert machines.ensure_supervisor(place.home)["pid"] == first["pid"]
        monkeypatch.setattr(gateway, "_code_version", lambda: "newer")
        assert machines.ensure_supervisor(place.home)["pid"] == first["pid"]  # a session keeps what runs
        second = machines.ensure_supervisor(place.home, replace=True)
        assert second["pid"] != first["pid"] and second["version"] == "newer"
    finally:
        machines.remove(place.home, "a")
    until(lambda: not machines.supervisor(place.home))


@linux
def test_twenty_machines(place, monkeypatch):
    monkeypatch.setattr(machines, "_ssh", lambda: ssh)
    ssh = make_ssh(place.folder)
    hosts = {}
    for number in range(20):
        name = f"m{number}"
        hosts[name] = make_host(place.folder, name)
        machines.add(place.home, name, ssh_config=place.folder / "ssh_config", directory="~/dir")
    (hosts["m7"] / "down").touch()
    place.supervisor = LocalSupervisor(place.home)
    states = place.supervisor.value.states
    until(lambda: sum(s["state"] == "up" for s in states.values()) == 19, 60)
    ports = {s["port"] for s in states.values() if s["state"] == "up"}
    assert len(ports) == 19
    until(lambda: states["m7"]["attempts"] >= 3)
    until(lambda: states["m7"]["state"] == "waiting" and states["m7"]["reason"] == "ssh exit 255")
    (hosts["m7"] / "down").unlink()
    (place.supervisor.root / "wake-m7").touch()
    until(lambda: states["m7"]["state"] == "up")
    (old,) = tunnel_pids(hosts["m3"])
    os.kill(old, 9)
    until(lambda: tunnel_pids(hosts["m3"]) not in ([], [old]))
    assert machines.prepare(place.home, "m3")["ready"]
    machines.remove(place.home, "m5")
    until(lambda: not tunnel_pids(hosts["m5"]))
    assert len(tunnel_pids(hosts["m4"])) == 1


@linux
def test_check_reads_the_ssh_server_and_logind_settings(tmp_path, monkeypatch):
    from dot_bridge import machine_agent

    main, part = tmp_path / "sshd_config", tmp_path / "part.conf"
    main.write_text(f"Port 22\nInclude {part}\nClientAliveInterval 30\nMatch User x\n ClientAliveCountMax 9\n")
    part.write_text("# nothing\n")
    found = list(machine_agent.sshd_lines(main))
    assert ("clientaliveinterval", "30") in found and not [k for k, _ in found if k == "clientalivecountmax"]
    part.write_text("clientaliveinterval=0\n")
    assert next(v for k, v in machine_agent.sshd_lines(main) if k == "clientaliveinterval") == "0"
    facts = dict(client_alive_interval="0", ends_user_processes=True)
    advice = " ".join(machines._advice(facts))
    assert "ClientAliveInterval 15" in advice and "ClientAliveCountMax 2" in advice and "enable-linger" in advice
    assert not machines._advice(dict(client_alive_interval="15", ends_user_processes=False))


@linux
@pytest.mark.parametrize("honest", [True, False])
def test_client_install_checks_the_digest(place, monkeypatch, honest):
    release = place.folder / "release"
    release.mkdir()
    files = []
    for name in ("codex", "codex-code-mode-host"):
        program = release / f"{name}-test"
        program.write_text("#!/bin/sh\necho client 7.7.7\n")
        with tarfile.open(release / f"{name}.tgz", "w:gz") as bundle:
            bundle.add(program, program.name)
        digest = machines.hashlib.sha256((release / f"{name}.tgz").read_bytes()).hexdigest()
        files.append(dict(name=name, sha256=digest if honest else "0" * 64))
    web = ThreadingHTTPServer(("127.0.0.1", 0), lambda *args: SimpleHTTPRequestHandler(*args, directory=str(release)))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        for item in files:
            item["url"] = f"http://127.0.0.1:{web.server_port}/{item['name']}.tgz"
        monkeypatch.setattr(machines, "CLIENT_FILES", {os.uname().machine: files})
        ssh = make_ssh(place.folder)
        monkeypatch.setattr(machines, "_ssh", lambda: ssh)
        host = make_host(place.folder, "m1", client=False, companion=False)
        machines.add(place.home, "m1", ssh_config=place.folder / "ssh_config", directory="~/dir")
        place.supervisor = LocalSupervisor(place.home)
        report = machines.check(place.home, "m1", install=True)
        if honest:
            assert report["ready"] and report["client_version"] == "7.7.7", report
            assert str(host) in report["client"]
        else:
            assert "digest" in report["problems"][0]["what"]
            assert not list(host.rglob("codex*"))
    finally:
        web.shutdown()


def test_release_digests_cover_both_programs():
    for files in machines.CLIENT_FILES.values():
        assert [item["name"] for item in files] == ["codex", "codex-code-mode-host"]
        assert all(len(item["sha256"]) == 64 and machines.CLIENT_VERSION in item["url"] for item in files)
