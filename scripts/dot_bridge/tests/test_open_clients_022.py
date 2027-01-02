# SPDX-License-Identifier: 0BSD
"""Keep published MCP servers connected while the selected release works in their profile."""

import json
import os
import queue
import shutil
import platform
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import httpx
import psutil
import pytest
from ports import free_port
from test_update_from_022 import FIXTURES, TAG, make_home, pc as pc, pytestmark as requires_wheels, wait_for_visit


pytestmark = [
    requires_wheels,
    pytest.mark.skipif(
        platform.system() != "Linux" or platform.machine() != "x86_64",
        reason="uses the two pinned Linux x86-64 clients and local sshd",
    ),
]


class Client:
    def __init__(self, proc):
        self.proc = proc
        self.replies = queue.Queue()
        self.serial = 0
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.proc.stdout:
            self.replies.put(json.loads(line))
        self.replies.put(None)

    def request(self, method, **params):
        self.serial += 1
        packet = dict(jsonrpc="2.0", method=method, params=params, id=self.serial)
        self.proc.stdin.write(json.dumps(packet) + "\n")
        self.proc.stdin.flush()
        while True:
            reply = self.replies.get(timeout=45)
            assert reply is not None, f"The MCP process exited during {method}"
            if "method" not in reply:
                assert reply["id"] == self.serial and "result" in reply, list(reply)
                return reply["result"]

    def call(self, tool, *, refused=False, **arguments):
        reply = self.request("tools/call", name=tool, arguments=arguments)
        data = reply["structuredContent"]
        assert bool(reply["isError"]) == refused, (tool, data.get("error_code"), data.get("error"))
        return data

    def turn(self, project, prompt, *, refused=False):
        return self.call(
            "dot_project_run", project_id=project, prompt=prompt, plane="subagent", model="test-model", refused=refused
        )


@contextmanager
def connected(pc, label, expected, *, options=("--tool-set", "full", "--allow-codex-credits")):
    with subprocess.Popen(
        [pc.launcher, "mcp", *options],
        env=pc.env,
        cwd=pc.tmp,
        text=True,
        encoding="utf-8",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        client = Client(proc)
        try:
            result = client.request(
                "initialize", protocolVersion="2025-06-18", clientInfo={"name": label, "version": "1"}
            )
            assert result["serverInfo"]["version"] == expected
            yield client
        finally:
            proc.stdin.close()
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            client.reader.join(3)
        assert proc.returncode == 0


def installed(pc, python, code, *args):
    return pc.run(python, "-IB", "-c", code, *args).stdout


def install_service(pc):
    folder = pc.tmp / "stand-in"
    folder.mkdir()
    mirror = os.environ.get("DOT_BRIDGE_TEST_PODSSH")
    if not mirror:
        pytest.skip("requires the two pinned podssh binaries in DOT_BRIDGE_TEST_PODSSH")
    for source in (Path(os.environ["DOT_BRIDGE_TEST_PREVIOUS_PROJECT"]), Path(__file__).resolve().parents[1]):
        pin = json.loads((source / "src/dot_bridge/podssh.json").read_bytes())["linux-x86_64"]
        asset = Path(mirror) / pin["PinnedSha256"]
        assert asset.is_file(), "Missing pinned release asset"
        shutil.copyfile(asset, folder / asset.name)
    pc.env["UPGRADE_TEST_SHARED"] = str(folder)
    installed(
        pc,
        pc.root / pc.python,
        "import sys; from pathlib import Path; from installed_guard import protect; protect(Path(sys.prefix))",
    )
    return folder


@contextmanager
def live_services(pc, home):
    cli, port = pc.launcher, free_port()
    with subprocess.Popen(
        [pc.root / pc.python, "-IB", "-m", "dot_bridge.compute_maintenance", home],
        env=pc.env,
        cwd=pc.tmp,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as timer:
        try:
            wait_for_visit(home, "0.2.2")
            yield port, timer
        finally:
            pc.run(cli, "gateway", "stop", expected=None)
            pc.run(cli, "compute", "autostart", "stop", expected=None)
            if timer.poll() is None:
                timer.terminate()


def gateway_turn(http, project, prompt, expected=200):
    reply = http.post(
        f"/v1/projects/{project}/turns", json={"plane": "subagent", "prompt": prompt, "model": "test-model"}
    )
    data = reply.json()
    assert reply.status_code == expected, (reply.status_code, data.get("error"))
    return data


def prove_turns(pc, home, service, old, other, port, stack):
    answer = old.turn("continuing", "before-switch")
    assert json.loads(answer["text"]) == [None, "before-switch", "0.2.2"]
    thread = answer["thread_id"]
    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(other.turn, "in-flight", "cross-switch")
        try:
            ready(service / "turn-started")
            update = json.loads(pc.run(pc.launcher, "update", "--json").stdout)
            assert update["path_version"] == "0.2.6"
            installed(
                pc,
                pc.root / pc.python,
                "from dot_bridge.install_mcp import update_codex_provider_config as wire; import sys; from pathlib import Path; "
                "wire(Path(sys.argv[1]), base_url=sys.argv[2], set_default=True)",
                home,
                f"http://127.0.0.1:{port}/v1",
            )
            started = json.loads(
                pc.run(
                    pc.launcher,
                    "gateway",
                    "start",
                    "--mode",
                    "subagent",
                    "--allow-codex-credits",
                    "--port",
                    str(port),
                    "--no-idle-refresh",
                    "--json",
                ).stdout
            )
            assert started["healthy"]
            token = (home / ".dot_bridge/managed-token.txt").read_text().strip()
            http = stack.enter_context(
                httpx.Client(
                    base_url=f"http://127.0.0.1:{port}",
                    headers={"Authorization": "Bearer " + token},
                    trust_env=False,
                    timeout=35,
                )
            )
            wait_for_visit(home, "0.2.6")
            busy = http.post(
                "/v1/projects/in-flight/turns", json={"prompt": "retry", "plane": "subagent", "model": "test-model"}
            )
            assert busy.status_code != 200 and busy.json()["error"]["code"] == "busy"
        finally:
            (service / "finish-turn").touch()
        sent = pending.result()
        assert json.loads(sent["text"]) == [None, "cross-switch", "0.2.2"]
    retried = json.loads(
        pc.run(
            pc.launcher,
            "project",
            "run",
            "in-flight",
            "retry",
            "--plane",
            "subagent",
            "--model",
            "test-model",
            "--allow-codex-credits",
            "--json",
        ).stdout
    )
    assert retried["thread_id"] == sent["thread_id"] and json.loads(retried["text"]) == [
        "cross-switch",
        "retry",
        "0.2.6",
    ]
    response = gateway_turn(http, "continuing", "after-switch")
    assert response["thread_id"] == thread and json.loads(response["text"]) == [
        "before-switch",
        "after-switch",
        "0.2.6",
    ]
    returned = old.turn("continuing", "reply-from-old")
    assert returned["thread_id"] == thread and json.loads(returned["text"]) == [
        "after-switch",
        "reply-from-old",
        "0.2.2",
    ]

    pairs = int(os.environ.get("DOT_BRIDGE_TEST_OVERLAP_PAIRS", "5"))
    assert pairs > 0
    ledger = home / ".dot_bridge"
    active_rows = Counter((ledger / "analytics.jsonl").read_bytes().splitlines())
    assert active_rows
    segments = len(list(ledger.glob("analytics.[0-9]*.jsonl")))
    with ThreadPoolExecutor(2) as pool:
        left = pool.submit(old.turn, "old-stream", "overlap-old")
        right = pool.submit(gateway_turn, http, "new-stream", "overlap-new")
        assert json.loads(left.result()["text"])[2] == "0.2.2"
        assert json.loads(right.result()["text"])[2] == "0.2.6"
        for i in range(pairs):
            left = pool.submit(old.turn, "old-stream", f"old-{i}")
            right = pool.submit(gateway_turn, http, "new-stream", f"new-{i}")
            assert left.result()["status"] == right.result()["status"] == "completed"
    closed = list(ledger.glob("analytics.[0-9]*.jsonl"))
    assert len(closed) > segments
    rolled_over = Counter(line for segment in closed for line in segment.read_bytes().splitlines())
    assert not (active_rows - rolled_over), "A complete ledger row changed or disappeared during rotation"
    (service / "exhausted").touch()
    refusal = old.turn("old-stream", "refused-old", refused=True)
    assert "out_of_workspace_credits" in (refusal.get("error_code"), refusal.get("code"))
    denied = gateway_turn(http, "new-stream", "refused-new", expected=429)
    assert denied["error"]["code"] == "out_of_workspace_credits"
    (service / "exhausted").unlink()
    with closing(sqlite3.connect(service / "service.sqlite3")) as db:
        rows = db.execute("SELECT rowid, release FROM turns ORDER BY rowid").fetchall()
    assert len(rows) == 7 + 2 * pairs and {v for _, v in rows} == {"0.2.2", "0.2.6"}
    new_python = pc.root / ".bridge-versions" / TAG / "tools/dot-bridge" / pc.python
    code = """
from dot_bridge.analytics import AnalyticsLedger, hash_id
import json, sys
from pathlib import Path
rows = [r for r in AnalyticsLedger(Path(sys.argv[1])).read_records() if r.get("project_id") in ("continuing","new-stream","old-stream","in-flight")]
success = sorted((r["turn_id"], r["total_tokens"]) for r in rows if r["status"] == "completed")
assert success == sorted((hash_id(f"turn-{n}"),10+n) for n in range(1,int(sys.argv[2])+1))
assert sorted(r["project_id"] for r in rows if r.get("error_code") == "out_of_workspace_credits") == ["new-stream","old-stream"]
"""
    for python in (pc.root / pc.python, new_python):
        installed(pc, python, code, home, str(len(rows)))
    return new_python, http, response["profile"]


def ready(path, timeout=40):
    end = time.monotonic() + timeout
    while not path.is_file():
        assert time.monotonic() < end, f"Timed out waiting for {path.name}"
        time.sleep(0.03)


@contextmanager
def private_sshd(pc, folder):
    exe = shutil.which("sshd")
    assert exe, "The overlap rehearsal needs the local OpenSSH server"
    port = free_port()
    (folder / "port").write_text(str(port))
    config = folder / "sshd_config"
    config.write_text(
        f'ListenAddress 127.0.0.1\nPort {port}\nHostKey "{folder / "host"}"\n'
        f'AuthorizedKeysFile "{folder / "authorized"}"\nPidFile "{folder / "sshd.pid"}"\n'
        "PasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\n"
        "AllowTcpForwarding no\nAllowAgentForwarding no\nPermitUserRC no\nForceCommand /bin/true\n"
    )
    with subprocess.Popen([exe, "-D", "-e", "-f", config], env=pc.env, cwd=folder, stderr=subprocess.DEVNULL) as proc:
        try:
            for _ in range(200):
                assert proc.poll() is None
                if (folder / "sshd.pid").exists():
                    break
                time.sleep(0.025)
            assert (folder / "sshd.pid").exists()
            yield
        finally:
            proc.terminate()
            proc.wait(10)


@contextmanager
def pipe_process(pc, python, script, *args):
    with subprocess.Popen(
        [python, "-IB", FIXTURES / script, *args],
        cwd=pc.tmp,
        env=pc.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        try:
            yield proc
        finally:
            proc.stdin.close()
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)


def read_line(proc):
    import selectors

    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        assert selector.select(35), "Timed out waiting for the installed helper"
    line = proc.stdout.readline().strip()
    if not line:
        assert proc.poll() is not None
        # Limit diagnostics to the exception class. A failed OpenSSH command may include identity material.
        pytest.fail("Installed helper stopped: " + proc.stderr.read().splitlines()[-1].split(":")[0])
    return line


def pods(pc, new_python, folder, home):
    script = FIXTURES / "mixed_ssh.py"
    pc.run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", folder / "host")
    pc.run(new_python, "-IB", script, "prepare", folder)
    with private_sshd(pc, folder):
        with pipe_process(pc, pc.root / pc.python, script.name, "hold", folder) as old:
            assert read_line(old) == "ready"
            registry = home / ".dot_bridge/podssh/active.json"
            original = json.loads(registry.read_bytes())
            old_exe = Path(original["version"])
            # Keep the original client open while the new release examines a two-day-old installation marker.
            old_time = time.time() - 2 * 86400
            os.utime(old_exe.parent / "installed", (old_time, old_time))
            assert pc.run(new_python, "-IB", script, "blocked", folder).stdout.strip() == "draining"
            during = json.loads(registry.read_bytes())
            assert (
                during["drain"] and during["token"] == original["token"] and during["machines"] == original["machines"]
            )
            assert old_exe.is_file()
            # A real reuse updates the marker so both versions stay available after the drain.
            installed(
                pc,
                pc.root / pc.python,
                "from dot_bridge.podssh_package import install; from pathlib import Path; "
                "import sys; assert install(Path(sys.argv[1]))",
                home,
            )
            old.stdin.write("finish\n")
            old.stdin.flush()
            assert read_line(old) == "1.1.0-beta.4" and old.wait(15) == 0
        deadline = time.monotonic() + 12
        while registry.exists():
            assert time.monotonic() < deadline, "The old mux never drained"
            time.sleep(0.05)
        assert pc.run(new_python, "-IB", script, "run", folder).stdout.strip() == "1.1.0-beta.5"


def grants(pc, new_python, old, folder, home):
    (folder / "observe-grants").touch()
    state = folder / "grant.json"

    def inventory():
        reply = old.call("compute_list", offline=True, verbose=True)
        return {r["name"]: r for r in reply["resources"] if r["kind"] == "lease"}

    def phase(which):
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(pc.run, new_python, "-IB", FIXTURES / "mixed_lease.py", which, state)
            marker = folder / (which + ".ready")
            deadline = time.monotonic() + 30
            while not marker.exists():
                if work.done():
                    work.result()
                    pytest.fail("The lifecycle operation did not reach the stand-in")
                assert time.monotonic() < deadline
                time.sleep(0.03)
            try:
                at = inventory()
            finally:
                (folder / (which + ".seen")).touch()
            return at, work.result().stdout.strip()

    initial = inventory()
    creating, handle = phase("create")
    assert creating.keys() == initial.keys() | {handle}
    live = inventory()[handle]
    assert live["state"] == "running"
    renewing, grant = phase("renew")
    assert handle in renewing
    renewed = inventory()[handle]
    assert renewed["compute"]["service_expires_at"] != live["compute"]["service_expires_at"]
    assert float(grant) == json.loads(state.read_bytes())["grant"]
    pods(pc, new_python, folder, home)
    ending, _ = phase("end")
    assert handle in ending and inventory().keys() == initial.keys()


def unknown_fields(pc, old, new_python, home):
    script = FIXTURES / "mixed_records.py"
    with pipe_process(pc, pc.root / pc.python, script.name, "stale") as writer:
        assert read_line(writer) == "ready"
        pc.run(new_python, "-IB", script, "extend-schema")
        foreign = "env-" + "e" * 32
        path = home / ".dot_bridge/env/leases.json"
        prior = json.loads(path.read_bytes())[foreign]
        writer.stdin.write("write\n")
        writer.stdin.flush()
        assert read_line(writer) == "stored" and writer.wait(15) == 0
        pc.run(pc.root / pc.python, "-IB", script, "refuse")
        assert json.loads(path.read_bytes())[foreign] == prior
    reply = old.turn("future-project", "do-not-submit", refused=True)
    assert reply["error_code"] == "invalid_registry"
    continued = old.turn("continuing", "old-writes-again")
    assert json.loads(continued["text"])[0] == "reply-from-old"
    pc.run(new_python, "-IB", script, "check")


def listing(pc, old, home):
    directory = home / ".dot_bridge/mcp-front"
    with connected(pc, "codex", "0.2.6", options=("--tool-set", "compute")) as new:
        tools = new.request("tools/list")["tools"]
        assert any(t["name"] == "compute_list" for t in tools)
    before = {p: p.read_bytes() for p in directory.glob("*.json")}
    identities = {p: p.stat().st_ino for p in before}
    times = {p: p.stat().st_mtime_ns for p in before}
    assert before and any('["tools/list"]' in json.loads(raw)["answers"] for raw in before.values())
    assert old.request("tools/list")["tools"]
    with connected(pc, "claude-code", "0.2.6", options=("--tool-set", "compute")) as again:
        assert again.request("tools/list")["tools"] == tools
        assert again.call("compute_list", offline=True)["exit_code"] == 0
    assert {p: p.read_bytes() for p in directory.glob("*.json")} == before
    assert all(p.stat().st_ino == inode for p, inode in identities.items())
    assert any(p.stat().st_mtime_ns > t for p, t in times.items()), "The new client did not reuse its listing"


def pauses(pc, home, http, account):
    cli = pc.launcher
    pc.run(cli, "gateway", "share", "set", "--account", account, "--max", "4")
    result = json.loads(
        pc.run(
            cli, "gateway", "share", "pause", "--account", account, "--credits", "both", "--allow-last", "--json"
        ).stdout
    )
    assert any(r.get("paused") and r["credits"] == "both" for r in result["shares"])
    assert "Older gateways" in result["message"] and "MCP connection" in result["message"]
    paused = gateway_turn(http, "new-stream", "paused-request", expected=429)
    assert paused["error"]["code"] == "gateway_share_limit"
    with closing(sqlite3.connect(home / ".dot_bridge/gateway-shares.sqlite3")) as db:
        before = db.execute("SELECT * FROM pauses").fetchall(), db.execute("SELECT * FROM codex_pauses").fetchall()
    source = """
import sys
from dot_bridge.cli import main
from dot_bridge.gateway_share import Shares, ShareLimit
from pathlib import Path
shares = Shares(Path(sys.argv[1]))
try:
    shares.admit([("account",sys.argv[2])], "new-visit")
except ShareLimit as exc:
    assert exc.code == "gateway_share_limit"
else:
    raise AssertionError("The retained version admitted a new conversation on a paused account")
shares.set("client", "other-client", 7, None)
raise SystemExit(main(["--codex-home", sys.argv[1], "gateway", "share", "pause", "--account", sys.argv[2]]))
"""
    refused = pc.run(pc.root / pc.python, "-IB", "-c", source, home, account, expected=2)
    assert "pause" in refused.stderr + refused.stdout
    with closing(sqlite3.connect(home / ".dot_bridge/gateway-shares.sqlite3")) as db:
        assert (
            db.execute("SELECT * FROM pauses").fetchall(),
            db.execute("SELECT * FROM codex_pauses").fetchall(),
        ) == before


def exercise(pc):
    service = install_service(pc)
    home = make_home(pc)
    pc.env["CODEX_HOME"] = str(home)
    with live_services(pc, home) as (port, timer):
        with ExitStack() as stack:
            old = stack.enter_context(connected(pc, "claude-code", "0.2.2"))
            other = stack.enter_context(connected(pc, "codex", "0.2.2"))
            clients = [psutil.Process(peer.proc.pid) for peer in (old, other)]
            new_python, http, account = prove_turns(pc, home, service, old, other, port, stack)
            assert all(p.is_running() for p in clients)
            assert timer.wait(15) == 0
            grants(pc, new_python, other, service, home)
            pauses(pc, home, http, account)
            listing(pc, old, home)
            assert other.call("dot_project_status", project_id="continuing")["session"]["turn_count"] == 3
            unknown_fields(pc, old, new_python, home)
            before = other.call("dot_project_status", project_id="continuing")["analytics"]
            assert before["completed"] == 4
        assert old.proc.returncode == other.proc.returncode == 0 and not any(p.is_running() for p in clients)
        with connected(pc, "codex", "0.2.6") as reopened:
            current = reopened.call("dot_project_status", project_id="continuing")
            assert (
                current["session"]["turn_count"] == 4 and current["analytics"]["total_tokens"] == before["total_tokens"]
            )
        assert json.loads(pc.run(pc.launcher, "gateway", "status", "--json").stdout)["healthy"]
        assert (
            installed(
                pc,
                new_python,
                "import sys; from pathlib import Path; from dot_bridge.compute_maintenance import alive; "
                "print(alive(Path(sys.argv[1])))",
                home,
            ).strip()
            == "True"
        )
    return home, new_python


def test_clients_survive_the_installed_upgrade(pc):
    exercise(pc)


def test_expired_release_waits_for_the_last_open_launcher(pc):
    from conftest import write_auth_json
    from dot_bridge.updater import writer

    install_service(pc)
    home = Path(pc.env["CODEX_HOME"])
    write_auth_json(home)
    # Start from a versioned installation of 0.2.2. Unlike the original uv anchor,
    # this copy becomes eligible for collection once an update selects another release.
    previous = pc.root / ".bridge-versions/dot-bridge-v0.2.2"
    installed(
        pc,
        pc.root / pc.python,
        "import sys; from pathlib import Path; from dot_bridge import updater; "
        "folder=Path(sys.argv[1]); folder.parent.mkdir(); updater.install_version(folder, "
        "[updater.find_uv(), 'tool', 'install', '--python', '3.13', sys.argv[2]]); "
        "updater.verify(folder/'bin/dot_bridge', folder.name); updater.point(folder.parent, folder.name)",
        previous,
        os.environ["DOT_BRIDGE_TEST_PREVIOUS_WHEEL"],
    )

    def selected():
        return json.loads(pc.run(pc.launcher, "version", "--json").stdout)["version"]

    with ExitStack() as clients:
        first = clients.enter_context(connected(pc, "claude-code", "0.2.2"))
        with connected(pc, "codex", "0.2.2") as second:
            readers = [psutil.Process(peer.proc.pid).children(recursive=True) for peer in (first, second)]
            assert all(any(Path(p.cmdline()[0]).is_relative_to(previous) for p in children) for children in readers)
            assert json.loads(pc.run(pc.launcher, "update", "--json").stdout)["path_version"] == "0.2.6"
            marker = previous / "inactive-since"
            assert marker.is_file()
            marker.write_text(str(time.time() - 48 * 3600), encoding="ascii")
            assert selected() == "0.2.6" and previous.is_dir()
            initial = first.turn("long-session", "from-first")
            assert second.turn("long-session", "from-second")["thread_id"] == initial["thread_id"]
        # Only the first client now holds this distribution. A collection pass still cannot retire it.
        assert second.proc.returncode == 0 and selected() == "0.2.6" and previous.is_dir()
        last = first.turn("long-session", "first-remains")
        assert json.loads(last["text"]) == ["from-second", "first-remains", "0.2.2"]
        # Finish publication before testing the new launcher's collection pass. A busy
        # anchor writer can prevent the outgoing launcher from collecting on exit.
        deadline = time.monotonic() + 60
        while not pc.launcher.resolve().is_relative_to(pc.root / ".bridge-first"):
            assert time.monotonic() < deadline, "The public launcher never switched to the new installation"
            time.sleep(0.05)

        with writer(pc.root, wait=True):
            clients.close()
            assert first.proc.returncode == 0 and previous.is_dir()
    assert selected() == "0.2.6"
    assert not previous.exists() and not previous.with_name(previous.name + ".retired").exists()
    with connected(pc, "codex", "0.2.6") as next_client:
        reply = next_client.turn("long-session", "after-retirement")
        assert reply["thread_id"] == initial["thread_id"]
        assert json.loads(reply["text"]) == ["first-remains", "after-retirement", "0.2.6"]
