# SPDX-License-Identifier: 0BSD
"""Registration, the guarded way to the gateway and the supervisor of all tunnels."""

import asyncio
import contextlib
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from machine_harness import Gateway, LocalSupervisor, end_host, make_home, make_host, make_ssh, tunnel_pids, until

from dot_bridge import autostart, cli, machine_link, machine_supervisor, machines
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
        machines._change(place.home, lambda rows, *_: rows[name].update(token_sha256=digest))


def port_of(place, name="a"):
    return until(lambda: place.supervisor.value.ports.get(name))


def ask(place, method, path, token, body=None, *, machine="a", **headers):
    """A request as the machine sends it, without the SSH part of the way."""
    context = ssl.create_default_context(cafile=str(place.supervisor.root / "tls" / "ca.pem"))
    conn = http.client.HTTPSConnection("127.0.0.1", port_of(place, machine), timeout=20, context=context)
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
    turn["x-dot-bridge-environment"] = "managed"
    status, body = ask(place, "POST", "/v1/responses", "a" * 64, b"hi", **turn)
    assert status == 200 and b"model says hi" in body
    headers = place.gateway.seen[-1][1]
    assert headers["authorization"] == "Bearer " + place.gateway.token
    # The PC adds this one itself: a machine gets no container of the account and no folder of the PC.
    dots = {name: value for name, value in headers.items() if name.startswith("x-dot")}
    assert dots == {"x-dot-bridge-environment": "none", "x-dot-bridge-limit-wait": "1"}
    assert ask(place, "POST", "/v1/responses", "a" * 64, b"hi", **{"X-Dot-Bridge-Limit-Wait": "0"})[0] == 200
    assert place.gateway.seen[-1][1]["x-dot-bridge-limit-wait"] == "0"
    assert ask(place, "GET", "/v1/codex/models?client_version=1", "b" * 64, machine="b")[0] == 200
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
    assert ask(place, "POST", "/v1/responses", "b" * 64, b"", machine="a")[0] == 401  # another machine's token
    old = port_of(place)
    context = ssl.create_default_context(cafile=str(place.supervisor.root / "tls" / "ca.pem"))
    machines.remove(place.home, "a")
    conn = http.client.HTTPSConnection("127.0.0.1", old, timeout=20, context=context)
    with contextlib.suppress(OSError):  # refused at once, or the listener is gone already
        conn.request("POST", "/v1/responses", b"", {"Authorization": "Bearer " + "a" * 64})
        assert conn.getresponse().status == 401
    until(lambda: "a" not in place.supervisor.value.ports)
    assert ask(place, "POST", "/v1/responses", "b" * 64, b"", machine="b")[0] == 200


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
        argv = [
            "machine",
            "add",
            "a",
            *form,
            "--ssh-config",
            "/c/x/config",
            "--client",
            "/opt/client",
            "--ssh-program",
            "/c/bin/ssh",
        ]
        parsed = cli._build_parser().parse_args(msys_paths.convert_argv(argv, cli._build_parser(), cygpath=cygpath))
        assert parsed.ssh_program == r"C:\bin\ssh"
        assert parsed.machine_folder == "/workspace/x" and parsed.machine_client == "/opt/client"
        assert str(parsed.ssh_config).replace("/", "\\") == "C:\\x\\config"


def test_ssh_options_beat_the_users_file():
    row = dict(ssh="ssh", ssh_config="C:/x/config", host="h")
    argv = machine_link.ssh_argv(row, "cmd", "-o", "ClearAllForwardings=no")
    assert argv[:3] == ["ssh", "-F", "C:/x/config"] and argv[-2:] == ["h", "cmd"]
    for option in ("BatchMode=yes", "ServerAliveInterval=5", "ControlPath=none", "ClearAllForwardings=no"):
        assert option in argv
    assert '"' not in machine_link.BOOT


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


def test_a_list_that_is_missing_for_a_moment_ends_no_tunnel(place, monkeypatch):
    """On Windows the file has no name for a moment while another process replaces it."""
    register(place, "a")
    place.supervisor = LocalSupervisor(place.home)
    tasks = place.supervisor.value.tasks
    until(lambda: "a" in tasks)
    tunnel, path = tasks["a"], place.home / ".dot_bridge" / "machines" / "machines.json"
    path.rename(path.with_suffix(".away"))
    time.sleep(2.5)  # The supervisor looks once a second.
    path.with_suffix(".away").rename(path)
    time.sleep(1.5)
    assert tasks.get("a") is tunnel and machines.supervisor(place.home)
    monkeypatch.setattr(machine_supervisor, "MISSING_S", 1)
    path.rename(path.with_suffix(".away"))
    until(lambda: not machines.supervisor(place.home))
    path.with_suffix(".away").rename(path)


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
    [limits] = machines._advice(dict(client_alive_interval="15", ends_user_processes=False))
    assert f"{machine_supervisor.MAX_REQUESTS} model requests" in limits
    assert f"{machine_supervisor.MAX_PER_MINUTE} start in a minute" in limits


@linux
@pytest.mark.parametrize("honest", [True, False])
def test_client_install_checks_the_digest(place, monkeypatch, honest, capsys):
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
        host = make_host(place.folder, "m1", client=False, companion=False)

        def ensure(home, **kwargs):
            if not place.supervisor:
                place.supervisor = LocalSupervisor(home)

        monkeypatch.setattr(machines, "ensure_supervisor", ensure)
        config = place.home / "config.toml"
        config.write_text('model_provider = "openai"\n')
        args = [
            "--codex-home",
            str(place.home),
            "machine",
            "add",
            "m1",
            "--ssh-program",
            ssh,
            "--ssh-config",
            str(place.folder / "ssh_config"),
            "--install-client",
            "--json",
        ]
        assert cli.main(args) == (0 if honest else 1)
        report = json.loads(capsys.readouterr().out)
        assert report["registered"] and machines.machine(place.home, "m1")["ssh"] == ssh
        assert config.read_text() == 'model_provider = "openai"\n'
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


# --- the border between machines, and between a machine and this PC ---


def raw(place, head, body=b""):
    """The exact bytes of a request. Returns the status, or None if the connection just closed."""
    context = ssl.create_default_context(cafile=str(place.supervisor.root / "tls" / "ca.pem"))
    with (
        socket.create_connection(("127.0.0.1", port_of(place)), timeout=20) as plain,
        context.wrap_socket(plain, server_hostname="127.0.0.1") as link,
    ):
        link.sendall(head + b"\r\n\r\n" + body)
        reply = link.recv(4096)
    return int(reply.split(b" ")[1]) if reply else None


def test_header_that_only_the_gateway_would_split(place):
    register(place, "a", "a" * 64)
    place.supervisor = LocalSupervisor(place.home)
    good = b"POST /v1/responses HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + b"a" * 64 + b"\r\nContent-Length: 2"
    assert raw(place, good, b"hi") == 200
    seen = len(place.gateway.seen)
    for line in (
        b"X-A: a\nx-dot-bridge-force: 1",
        b"X-A: a\rx-dot-bridge-force: 1",
        b"X-A: a\x00b",
        b"X-A: a\r\n folded: b",
        b"X-A : a",
        b"X-A",
        b"Content-Length: 2",
        b"Authorization: Bearer " + b"a" * 64,
    ):
        assert raw(place, good + b"\r\n" + line, b"hi") == 400, line
    for start in (
        b"POST /v1/responses?x=1 HTTP/1.1",
        b"POST /v1/responses HTTP/1.0",
        b"POST  /v1/responses HTTP/1.1",
        b"POST /v1/../v1/responses HTTP/1.1",
        b"GET /v1/codex/models?client_version=1&include_hidden=true HTTP/1.1",
        b"POST /v1/responses\nX: y HTTP/1.1",
    ):
        assert raw(place, good.replace(b"POST /v1/responses HTTP/1.1", start), b"hi") == 403, start
    assert raw(place, good + b"\r\nTransfer-Encoding: chunked", b"hi") == 411
    assert raw(place, good.replace(b"Length: 2", b"Length: +2"), b"hi") == 411
    assert raw(place, good.replace(b"Length: 2", b"Length: 999999999999"), b"hi") == 413
    assert len(place.gateway.seen) == seen
    assert raw(place, good + b"\r\nX-Dot-Bridge-Plane: subagent\r\nCookie: a\r\nSession-Id: s", b"hi") == 200
    headers = place.gateway.seen[-1][1]
    assert headers["session-id"] == "s" and not {"cookie", "x-dot-bridge-plane"} & headers.keys()


def test_one_machine_cannot_use_up_what_others_need(place):
    register(place, "a", "a" * 64)
    register(place, "b", "b" * 64)
    place.supervisor = LocalSupervisor(place.home)
    place.gateway.mode = "limit"
    for number in range(machine_supervisor.MAX_NOTES + 20):
        turn = {"x-dot-bridge-machine-turn": f"{number:032x}"}
        assert ask(place, "POST", "/v1/responses", "a" * 64, b"", **turn)[0] == 400
    notes = place.supervisor.root / "outcomes"
    until(lambda: any(path.name.endswith(f"{number:032x}.json") for path in notes.glob("*.json")))
    assert len(list(notes.glob("*.json"))) == machine_supervisor.MAX_NOTES
    context = ssl.create_default_context(cafile=str(place.supervisor.root / "tls" / "ca.pem"))
    held = []
    for _ in range(machine_supervisor.MAX_STREAMS):
        plain = socket.create_connection(("127.0.0.1", port_of(place)), timeout=20)
        held.append(context.wrap_socket(plain, server_hostname="127.0.0.1"))
    until(lambda: len(place.supervisor.value.streams["a"]) == machine_supervisor.MAX_STREAMS)
    with pytest.raises((OSError, http.client.HTTPException)):
        ask(place, "GET", "/healthz", "a" * 64)
    assert ask(place, "GET", "/healthz", "b" * 64, machine="b")[0] == 200
    for link in held:
        link.close()


def test_requests_of_one_machine_leave_room_for_others(place, monkeypatch):
    """One gateway with 32 slots and 600 requests a minute serves every machine and the user's own client."""
    assert machine_supervisor.MAX_REQUESTS <= 16 and machine_supervisor.MAX_PER_MINUTE <= 300
    monkeypatch.setattr(machine_supervisor, "MAX_REQUESTS", 2)
    register(place, "a", "a" * 64)
    register(place, "b", "b" * 64)
    place.supervisor = LocalSupervisor(place.home)
    supervisor = place.supervisor.value
    release = threading.Event()

    def respond(handler):
        if handler.headers["Session-Id"] == "a":
            release.wait()
        handler.send(200, b"ok")

    def post(machine):
        return ask(place, "POST", "/v1/responses", machine * 64, machine=machine, **{"Session-Id": machine})[0]

    place.gateway.mode = respond
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = [pool.submit(post, "a") for _ in range(2)]
        try:
            until(lambda: len(place.gateway.seen) == 2)
            checked = threading.Event()
            authorize = supervisor.authorize

            def authorized(name, token):
                authorize(name, token)
                if name == "a":
                    asyncio.get_running_loop().call_soon(checked.set)

            monkeypatch.setattr(supervisor, "authorize", authorized)
            pending.append(pool.submit(post, "a"))
            assert checked.wait(20)
            assert post("b") == 200
            assert len(supervisor.recent["a"]) == 2
            assert [headers["session-id"] for _, headers, _ in place.gateway.seen] == ["a", "a", "b"]
        finally:
            release.set()
        assert [request.result() for request in pending] == [200] * 3


def test_request_rate_windows_are_per_machine(tmp_path, monkeypatch):
    supervisor = machine_supervisor.Supervisor(tmp_path, "test", "test")
    now, delays = 100.0, []
    monkeypatch.setattr(machine_supervisor, "MAX_PER_MINUTE", 2)

    async def advance(seconds):
        nonlocal now
        delays.append(seconds)
        now += seconds

    monkeypatch.setattr(machine_supervisor, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(machine_supervisor, "asyncio", SimpleNamespace(sleep=advance))

    async def requests():
        for name in ("a", "a", "b"):
            await supervisor.pace(name)
        assert delays == []
        await supervisor.pace("a")
        assert delays == [machine_supervisor.MINUTE_S]

    asyncio.run(requests())


def test_a_note_of_one_machine_is_not_read_for_another(place):
    turn = "1" * 32
    paths = {machine_link.outcome_path(place.folder, name, turn) for name in ("a", "b")}
    assert len(paths) == 2


HOSTILE = [None, True, -1, 10**40, 1e308, float("nan"), float("inf"), "", "\x1b[2J\nx", "\ud800", "y" * 70000, [], {}]
HOSTILE += [[[]], {"a": 1}, "dot_worker_limit", ["codex", 5, {}]]


def spoiled(value):
    """The value with every single field replaced by every hostile one."""
    if isinstance(value, dict):
        for key in value:
            for new in [*HOSTILE, *spoiled(value[key])]:
                yield {**value, key: new}
            yield {k: v for k, v in value.items() if k != key}
    elif isinstance(value, list):
        for index in range(len(value)):
            for new in [*HOSTILE, *spoiled(value[index])]:
                yield [*value[:index], new, *value[index + 1 :]]


def test_no_answer_of_a_machine_gets_through_unchecked():
    turn = dict(id="b" * 32, seq=1, state="finished", started_at=1.0, ended_at=2.0, exit_code=0, terminal="completed")
    turn.update(error="e", usage=dict(input_tokens=1), workdir="/w", answer="text", answer_bytes=4, log_tail="log")
    news = dict(turn="b" * 32, offset=5, data="{}")
    worker = dict(id="a" * 32, exists=True, turns=[turn], files="/f", last_event="{}", last_log="l", events=news)
    lead = dict(machine="m", worker="w")
    listed = dict(
        worker, turns=[dict(turn, by=lead)], name="n", named=True, by=lead, lead=True, model="m", effort="low"
    )
    listed.update(workdir="/w", prompt="p", at=1.0, request_tokens=5)
    facts = dict(dir="/d", python="3", architecture="x", client="/c", client_version="1", companion=True, free_mb=1)
    facts.update(
        cpus=1, gateway=True, gateway_reason="", client_alive_interval="0", ends_user_processes=False, clock=1.0
    )
    cases = dict(
        poll=dict(workers=[worker], tunnel=True),
        list=dict(workers=[listed]),
        start=dict(replayed=False, workdir="/w", worker=worker),
        lookup=dict(found=True, worker=worker),
        stop=dict(stopped=True, processes_left=0),
        prepare=dict(ready=True, client="/c"),
        check=facts,
        install=dict(installed="/c", version="1"),
    )
    request = dict(workers=[dict(id="a" * 32)], worker="a" * 32, turn="b" * 32)
    shapes = {}

    def shape(value):
        if isinstance(value, dict):
            return {key: shape(item) for key, item in value.items()}
        return [shape(item) for item in value] if isinstance(value, list) else None

    def harmless(value):
        if isinstance(value, dict):
            return all(harmless(item) for item in value.values())
        if isinstance(value, list):
            return all(harmless(item) for item in value)
        if isinstance(value, str):
            value.encode()
            return len(value) <= machine_link.ANSWER_CAP
        return value is None or isinstance(value, bool) or abs(value) < 2**54

    for op, good in cases.items():
        answer = machine_link.accept(dict(request, op=op), dict(result=good))
        shapes[op] = shape(answer["result"]).keys()
        for bad in [*HOSTILE, *spoiled(good)]:
            answer = machine_link.accept(dict(request, op=op), dict(result=bad))
            if "error" in answer:
                assert answer["error"]["code"] == "invalid_response"
            else:
                assert answer["result"].keys() <= shapes[op] | {"events", "token_needed"}
                assert harmless(answer["result"]), (op, bad)
    error = dict(code="machine_not_ready", message="m", missing=["codex"], reason="r")
    for bad in [*HOSTILE, *spoiled(error), dict(error, next_call="x", retry_safe=True)]:
        found = machine_link.accept(dict(op="start"), dict(error=bad))["error"]
        assert found.keys() <= {"code", "message", "missing", "reason"} and harmless(found)
        assert found["code"] in (*machine_link._CODES, "invalid_response")
        assert "\x1b" not in found["message"] and "\n" not in found["message"]


def test_lines_that_try_to_break_the_reader():
    mark = machine_link.MARK
    for line in (b"[" * 300_000, b'{"a":' * 300_000, b"9" * 5000, b"\xff\xfe", b"[]", b"1", b"null", b'"x"'):
        assert machine_link.parse_line(mark + line + b"\n") is None
    assert machine_link.parse_line(b"login banner {}\n") is None
    link = machine_supervisor.Link(None)
    for key in ([], {}, None, 1, "1", "x" * 100):
        link.answer(dict(id=key, result={}))  # nobody asked


def test_two_pcs_with_the_same_path_keep_apart(tmp_path, monkeypatch):
    """The second PC has its profile at the same path. Here the first one moves away to make room."""
    monkeypatch.setattr(machines, "_ssh", lambda: "ssh")
    home = tmp_path / "home"
    home.mkdir()
    first = machines.add(home, "m", host="h")["dir"]
    assert machines.add(home, "m", host="h")["dir"] == first  # stable for one PC
    home.rename(tmp_path / "other-pc")
    from dot_bridge import fileio

    fileio._private_dirs.clear()
    home.mkdir()
    assert machines.add(home, "m", host="h")["dir"] != first
    with pytest.raises(ValidationError):
        machines.add(home, "M", host="h")


@pytest.mark.skipif(not shutil.which("ssh"), reason="needs an ssh client")
def test_lines_of_the_users_ssh_config(tmp_path):
    config = tmp_path / "config"
    row = dict(ssh=machines._ssh(), ssh_config=config.as_posix(), host="h")
    config.write_text("Host h\n  HostName 127.0.0.1\n  RemoteCommand uptime\n  ForwardAgent yes\n")
    assert machine_link.config_conflicts(row) == []
    argv = machine_link.ssh_argv(row, "ours")
    assert "RemoteCommand=none" in argv and "ForwardAgent=no" in argv
    shown = subprocess.run([*argv[:-2], "-G", "h"], capture_output=True, text=True).stdout.lower()
    assert "remotecommand uptime" not in shown and "forwardagent no" in shown
    config.write_text("Host h\n  RemoteForward 9090 localhost:90\n  LocalForward 8080 localhost:80\n")
    lines = machine_link.config_conflicts(row)
    assert len(lines) == 2
    problem = machines._conflict(row, lines)
    assert "9090" in problem["what"] and "alias" in problem["do"]


@linux
def test_a_forward_in_the_users_config_never_opens(place, monkeypatch):
    ssh = make_ssh(place.folder)
    monkeypatch.setattr(machines, "_ssh", lambda: ssh)
    host = make_host(place.folder, "m1")
    config = place.folder / "ssh_config"
    config.write_text("RemoteForward 9090 localhost:90\n")
    machines.add(place.home, "m1", ssh_config=config, directory="~/dir")
    place.supervisor = LocalSupervisor(place.home)
    until(lambda: place.supervisor.value.states.get("m1", {}).get("reason") == "ssh_config_conflict")
    assert not (host / "calls").exists()
    report = machines.check(place.home, "m1", wait=1)
    assert not report["ready"] and "RemoteForward 9090" in report["problems"][0]["what"]


def test_a_wrong_clock_is_named():
    facts = dict(companion=True, client="/c", client_version="1", free_mb=9999, gateway=False)
    facts.update(gateway_reason="certificate")
    (problem,) = machines._problems("m", facts, {}, behind=60)
    assert "60 s behind" in problem["what"] and "clock" in problem["do"]


def test_texts_of_the_first_review():
    from dot_bridge import agent_spec

    assert agent_spec.TIMEOUT_DESCRIPTION.startswith("Model seconds")
    assert "machine remove m --force" in str(machines._unreachable("m", "x"))


def test_a_session_without_machines_loads_no_event_loop():
    code = "import sys, dot_bridge.machine_workers; print('asyncio' in sys.modules, 'psutil' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False False"


@linux
def test_foreground_worker_gateway_serves_a_machine(place, monkeypatch):
    from dot_bridge import gateway
    from types import SimpleNamespace

    register(place, "a", "c" * 64)
    root = place.home / ".dot_bridge"
    for name in ("managed.json", "managed-token.txt", "gateway-settings.json"):
        (root / name).unlink()
    # Standalone serve challenges have no managed instance.
    place.gateway.instance = ""
    token = place.folder / "gateway token"
    token.write_text(place.gateway.token)
    cfg = SimpleNamespace(
        host="127.0.0.1",
        principals=[
            SimpleNamespace(profile=None, token_sha256=machines.hashlib.sha256(token.read_bytes()).hexdigest())
        ],
        force_plane=None,
        default_plane="worker",
        allow_codex_credits=False,
        fallback_plane="none",
        worker_max=4,
    )
    cfg.allow_codex_credits = True
    with gateway.serving(place.home, place.gateway.port, config=cfg, token_files=[token]):
        assert machines.foreground_gateway(root) is None
    cfg.allow_codex_credits = False

    def unexpected(*args, **kwargs):
        pytest.fail("Started another gateway")

    monkeypatch.setattr(gateway, "manage", unexpected)
    with gateway.serving(place.home, place.gateway.port, config=cfg, token_files=[token]):
        assert machines.require_gateway(place.home)["port"] == place.gateway.port
        assert machines.gateway_catalog(place.home, place.gateway.port)
        place.supervisor = LocalSupervisor(place.home)
        status, body = ask(place, "POST", "/v1/responses", "c" * 64, b"work")
        assert status == 200 and b"model says work" in body
    assert not list(root.glob("serve-*.json"))


def test_busy_foreground_gateway_keeps_the_machine_on_its_profile(tmp_path, monkeypatch):
    from dot_bridge import gateway

    row = dict(port=18444, settings={})
    monkeypatch.setattr(machines, "foreground_gateway", lambda _: row)
    monkeypatch.setattr(machines, "foreground_token", lambda _: "test")
    monkeypatch.setattr(gateway, "_probe", lambda *args: None)
    monkeypatch.setattr(gateway, "manage", lambda *args, **kwargs: pytest.fail("started another gateway"))
    with pytest.raises(BridgeError) as refused:
        machines.require_gateway(tmp_path)
    assert refused.value.code == "gateway_busy"


@linux
def test_ssh_program_diagnostics_keep_private_output_out_of_logs(place, caplog):
    import logging

    program = place.folder / "ssh wrapper"
    private = "synthetic-private-wrapper-diagnostic"
    program.write_text(f"#!/bin/sh\necho 'Permission denied: {private}' >&2\nexit 255\n")
    program.chmod(0o700)
    machines.add(place.home, "m", ssh_program=str(program))
    caplog.set_level(logging.INFO, logger=machine_supervisor.log.name)
    place.supervisor = LocalSupervisor(place.home)
    until(lambda: place.supervisor.value.states.get("m", {}).get("state") == "waiting")
    with pytest.raises(BridgeError) as refused:
        machines.call(place.home, "m", "check", alone=True)
    assert private not in str(refused.value) and private not in caplog.text
    assert "permission denied" in str(refused.value).lower()


@linux
def test_ssh_timeout_is_bounded_when_a_helper_inherits_its_pipes(tmp_path):
    from pathlib import Path

    program = tmp_path / "quiet ssh"
    helper = tmp_path / "helper"
    program.write_text(f'#!/bin/sh\nsleep 4 &\necho $! > "{helper}"\nwait\n')
    program.chmod(0o700)
    started = time.monotonic()
    try:
        with pytest.raises(BridgeError, match="no answer in time"):
            machines._by_ssh("test", dict(host="test", ssh=str(program)), dict(op="check"), 0.5)
        assert time.monotonic() - started < 2
    finally:
        if helper.exists():
            pid = int(helper.read_text())
            with contextlib.suppress(ProcessLookupError):
                if Path(f"/proc/{pid}/cmdline").read_bytes() == b"sleep\x004\x00":
                    os.kill(pid, 15)


def test_refused_turn_survives_machine_note_pressure(place, monkeypatch):
    monkeypatch.setattr(machine_supervisor, "MAX_NOTES", 2)
    register(place, "a", "a" * 64)
    place.supervisor = LocalSupervisor(place.home)
    turn = {"x-dot-bridge-machine-turn": "1" * 32}
    place.gateway.mode = "policy"
    assert ask(place, "POST", "/v1/responses", "a" * 64, b"first", **turn)[0] == 400
    place.gateway.mode = "limit"
    for ident in ("2", "3"):
        ask(place, "POST", "/v1/responses", "a" * 64, b"other", **{"x-dot-bridge-machine-turn": ident * 32})
    status, data = ask(place, "POST", "/v1/responses", "a" * 64, b"first", **turn)
    assert sum(body == b"first" for _, _, body in place.gateway.seen) == 1
    assert status == 400 and data["error"]["code"] == "cyber_policy"


@linux
def test_a_helper_that_keeps_the_pipes_holds_up_no_tunnel(place):
    """An SSH proxy can outlive its SSH program. A cut line then came back late, and the supervisor ended late."""
    helper = place.folder / "helper.pid"
    program = place.folder / "ssh with a helper"
    program.write_text(
        f"#!/bin/sh\ncase \" $*\" in *' -G '*) exit 0;; esac\nsleep 60 & echo $! >>'{helper}'\nexec sleep 60\n"
    )
    program.chmod(0o700)
    for number in range(6):
        machines.add(place.home, f"m{number}", ssh_program=str(program))
    place.supervisor = LocalSupervisor(place.home)
    try:
        until(lambda: helper.exists() and len(helper.read_text().split()) == 6)
        pid = int(helper.read_text().split()[-1])
        began = time.monotonic()
        place.supervisor.close()
        assert time.monotonic() - began < 8
        os.kill(pid, 0)  # It still lives, so its end was not what ended the wait.
    finally:
        for number in helper.read_text().split():
            with contextlib.suppress(OSError):
                os.kill(int(number), 9)


@linux
@pytest.mark.parametrize("managed_running", [False, True])
def test_the_home_of_a_pool_starts_no_gateway_of_its_own(place, monkeypatch, managed_running):
    """The home of a pool. While its gateway was away for a moment, another one answered every worker with HTTP 401."""
    import asyncio

    from dot_bridge import gateway

    root = place.home / ".dot_bridge"
    (place.home / "auth.json").unlink()
    (root / "dot-pools.json").write_text("[]")
    assert machine_supervisor.Gateway(place.home).record() is None  # One of an earlier day can still run.
    if not managed_running:
        (root / "managed.json").unlink()
    monkeypatch.setattr(gateway, "manage", lambda *a, **k: pytest.fail("started another gateway"))
    with pytest.raises(BridgeError) as refused:
        machines.require_gateway(place.home)
    assert refused.value.code == "gateway_busy" and "dot_bridge serve" in str(refused.value)

    async def spawn(*args, **kwargs):
        pytest.fail("started another gateway")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(machine_supervisor.Gateway(place.home).start(None))


@linux
def test_check_names_a_gateway_without_the_service_at_once(place, monkeypatch, capsys):
    """The gateway ran, but the service was out of its reach. Each check took 65 seconds and blamed the tunnel."""
    ssh = make_ssh(place.folder)
    make_host(place.folder, "m1")
    monkeypatch.setattr(machines, "CATALOG_S", 1, raising=False)
    place.gateway.catalog_hold = 90

    def ensure(home, **kwargs):
        if not place.supervisor:
            place.supervisor = LocalSupervisor(home)

    monkeypatch.setattr(machines, "ensure_supervisor", ensure)
    args = ["--codex-home", str(place.home), "machine", "add", "m1", "--ssh-program", ssh]
    began = time.monotonic()
    assert cli.main([*args, "--ssh-config", str(place.folder / "ssh_config"), "--json"]) == 1
    assert time.monotonic() - began < 30
    problems = json.loads(capsys.readouterr().out)["problems"]
    assert (
        "no model list from the service" in problems[0]["what"] and "The machine itself answers" in problems[0]["what"]
    )
    assert not any("tunnel" in item["what"] for item in problems)


def test_departure_after_upload_closes_the_gateway_connection():
    import asyncio
    from unittest.mock import AsyncMock, Mock

    async def leave():
        client = asyncio.StreamReader()
        client.feed_data(b"order")
        gateway = Mock(drain=AsyncMock())
        task = asyncio.create_task(machine_supervisor.Supervisor.upload(client, gateway, 5))
        await asyncio.sleep(0)
        gateway.write.assert_called_once_with(b"order")
        gateway.close.assert_not_called()
        client.feed_eof()
        await asyncio.wait_for(task, 2)
        gateway.close.assert_called_once()

    asyncio.run(leave())


@pytest.mark.parametrize(
    "body, code", [(b'{"error": {"code": "dot_worker_limit"}}', "dot_worker_limit"), (b"plain text", "http_400")]
)
def test_reason_of_a_refusal_is_kept_when_the_client_leaves_at_the_status(body, code):
    async def run():
        far = asyncio.StreamReader()
        far.feed_data(b"HTTP/1.1 400 Bad Request\r\ncontent-length: %d\r\n\r\n" % len(body))
        order = []

        class Client:
            def write(self, data):
                order.append(data)
                if not far.at_eof():
                    far.feed_eof()  # The client left, so the way to the gateway is closed.

            async def drain(self):
                pass

        server = object.__new__(machine_supervisor.Supervisor)
        server.waiting = {}
        server.note = lambda name, turn, status, reason, *_: order.append(reason)

        def answer():
            if not far.at_eof() and not order:
                far.feed_data(body)
                far.feed_eof()

        asyncio.get_running_loop().call_later(0.05, answer)
        await asyncio.wait_for(server.download(far, Client(), "a", "f" * 32), 5)
        assert order[0] == code and b"".join(order[1:]).endswith(body)

    asyncio.run(run())


def test_machine_capacity_advice_respects_gateway_limit():
    from dot_bridge.gateway import WORKER_MAX_LIMITS, gateway_settings

    facts = dict(client_alive_interval="15", ends_user_processes=False)
    maximum = WORKER_MAX_LIMITS[1]
    at_limit = machines._advice(facts, maximum + 1, maximum)[-1]
    assert "--worker-max" not in at_limit and "wait" in at_limit
    advice = machines._advice(facts, maximum + 1, 16)[-1]
    words = advice.split("--worker-max ")[1].rstrip(".")
    args = cli._build_parser().parse_args(["gateway", "configure", "--port", "18426", "--worker-max", words])
    settings, _ = gateway_settings(args.mode, args.port, worker_max=args.worker_max, environ={})
    assert settings.worker_max == maximum


@pytest.mark.parametrize(
    "reason, remedy",
    [
        ("host key verification failed", "verify the host fingerprint"),
        ("connection refused", "check that the SSH server is listening"),
    ],
)
def test_first_connection_failure_gives_one_recovery(reason, remedy):
    message = str(machines._unreachable("second", f"ssh exit 255: {reason}"))
    assert remedy.lower() in message.lower()
    assert "machine check second" in message
    assert "--force" not in message


@pytest.mark.parametrize("name", ["_bad", ".bad", "-bad", "two words"])
def test_unregistered_invalid_name_cannot_be_recommended(tmp_path, name):
    for operation in (machines.machine, machines.add):
        with pytest.raises(ValidationError, match="start with a letter or digit"):
            operation(tmp_path, name)


@pytest.mark.parametrize("directory", ["/", "~/"])
def test_copied_registration_keeps_root_directory(tmp_path, directory):
    import shlex

    message = machines._foreign(tmp_path, "dev", dict(dir=directory + "old-dev", host="dev"))
    words = shlex.split(message.split("Run dot_bridge ")[1].split(" to register")[0])
    args = cli._build_parser().parse_args(words)
    assert args.machine_folder == directory


@pytest.mark.parametrize("copied", [False, True])
def test_machine_registration_advice_writes_the_selected_profile(tmp_path, monkeypatch, copied):
    import shlex
    from pathlib import Path

    home = tmp_path / "profile with spaces"
    if copied:
        original = tmp_path / "original"
        machines.add(original, "dev", directory="~/")
        shutil.copytree(original, home)
    else:
        home.mkdir()
    with pytest.raises(BridgeError) as refused:
        machines.machine(home, "dev")
    message = str(refused.value)
    line = message.split("Run ")[1].removesuffix(" on the PC.").removesuffix(" to register it anew for this one.")
    words = shlex.split(line)[1:]
    args = cli._build_parser().parse_args(words)
    assert args.codex_home and Path(args.codex_home) == home
    monkeypatch.setattr(machines, "check", lambda *a, **kw: {"ready": True})
    monkeypatch.setattr(machines, "_signin_note", lambda *a: None)
    assert cli.main([*words, "--json"]) == 0
    row = machines.machine(home, "dev")
    if copied:
        assert row["dir"].startswith("~/") and row["dir"] != machines.machine(original, "dev")["dir"]


@pytest.mark.parametrize("status,body", [(503, b""), (429, b"busy"), (500, b"?" * 300000)])
def test_error_status_precedes_close_on_a_slow_connection(status, body):
    async def run():
        far = asyncio.StreamReader()
        far.feed_data(f"HTTP/1.1 {status} -\r\nRetry-After: 15\r\nContent-Length: {len(body)}\r\n\r\n".encode())
        chunks, notes = [], []

        class Client:
            def write(self, data):
                chunks.append(data)
                if len(chunks) == 1:
                    far.feed_data(body)
                    far.feed_eof()

            async def drain(self):
                pass

        server = object.__new__(machine_supervisor.Supervisor)
        server.waiting = {}
        server.note = lambda *args: notes.append(args)
        await asyncio.wait_for(server.download(far, Client(), "a", "b"), 3)
        assert notes[0][2:5] == (status, f"http_{status}", "15")
        assert b"".join(chunks).split(b"\r\n\r\n", 1)[1] == body

    asyncio.run(run())


def test_a_wait_that_began_before_the_link_is_told_when_it_stands():
    server = object.__new__(machine_supervisor.Supervisor)
    server.links, server.machines = {}, {"a": {"dir": "~/dir"}, "b": {"dir": "~/dir"}}
    sent = []
    link = SimpleNamespace(send=sent.append)
    server.waiting = {"one": ("a", "t1", {"waiting_since": 5}), "two": ("b", "t2", {"waiting_since": 6})}
    server.tell("a", "t1", {"waiting_since": 5})
    assert not sent
    server.linked("a", link)
    assert [(note["op"], note["turn"], note["refusal"]) for note in sent] == [("note", "t1", {"waiting_since": 5})]


@pytest.mark.parametrize("pending_upload", [0, 100])
def test_departure_during_refusal_body_keeps_the_reason(pending_upload):
    from unittest.mock import AsyncMock, Mock

    async def run():
        far, client = asyncio.StreamReader(), asyncio.StreamReader()
        far.feed_data(b"HTTP/1.1 429 -\r\nRetry-After: 15\r\n\r\n")
        out = Mock(drain=AsyncMock(), close=far.feed_eof)
        asked = dict(headers={}, method="POST", target="/v1/responses", size=pending_upload, turn="b", wait=True)
        server = object.__new__(machine_supervisor.Supervisor)
        server.waiting = {}
        server.note = Mock()
        task = asyncio.create_task(
            server.relay(
                "a", asked, (far, out, {"port": 1}, "token"), client, Mock(drain=AsyncMock(side_effect=BrokenPipeError))
            )
        )
        await asyncio.sleep(0)
        client.feed_eof()
        await asyncio.sleep(0.01)
        far.feed_data(b'{"error":{"code":"dot_worker_limit"}}')
        far.feed_eof()
        with pytest.raises(BrokenPipeError):
            await task
        server.note.assert_called_once_with("a", "b", 429, "dot_worker_limit", "15", None, None)

    asyncio.run(run())


@pytest.mark.parametrize("header", ["Tue, 01 Jan 2030 01:00:00 GMT", "3600"])
def test_retry_header_and_service_reset_have_separate_deadlines(tmp_path, monkeypatch, header):
    from datetime import UTC, datetime
    from dot_bridge.machine_link import outcome_path

    now = datetime(2030, 1, 1, tzinfo=UTC)
    server = object.__new__(machine_supervisor.Supervisor)
    server.root, server.notes, server.machines, server.links = tmp_path, {}, {}, {}
    monkeypatch.setattr(machine_supervisor, "time", SimpleNamespace(time=now.timestamp))
    raw = b'{"error":{"code":"dot_worker_limit","resets_at":1893463200}}'
    reason, message, times = server.failure(raw, whole=True, timing=True)
    server.note("a", "b", 429, reason, header, message, times)
    note = json.loads(outcome_path(tmp_path, "a", "b").read_text())
    assert note["reset_in_s"] == 7200
    assert note["retry_in_s"] == 3600


def test_terminal_stream_error_records_one_retry_deadline():
    from unittest.mock import AsyncMock, Mock

    async def run():
        far = asyncio.StreamReader()
        far.feed_data(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nRetry-After: 60\r\n\r\n")
        event = b'data: {"type":"error","error":{"code":"dot_worker_limit"}}\n\n'
        chunks = iter([event, b": keepalive\n\n", b": bye\n\n", b""])

        def send(_):
            chunk = next(chunks)
            if chunk:
                far.feed_data(chunk)
            else:
                far.feed_eof()

        server = object.__new__(machine_supervisor.Supervisor)
        server.waiting = {}
        server.note = Mock()
        await server.download(far, Mock(write=send, drain=AsyncMock()), "a", "b")
        assert server.note.call_count == 1

    asyncio.run(run())
