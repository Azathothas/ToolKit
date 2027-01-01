"""The relay behind the owner portal: which program serves it, what it is told, and what brings it back."""

import contextlib
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from ports import free_port

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_session as session
from dot_bridge.compute_guest import KIT

LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Needs /proc and flock.")
LEASE = "env-" + "d" * 32
ORIGIN = "https://lease.chatgpt.site"
TOKEN = "c" * 64
VERIFIER = hashlib.sha256(bytes.fromhex(TOKEN)).hexdigest()

# Stands in for podportal: the flags, the owner file for each connection, the hand-over of the port.
PODPORTAL = """#!/usr/bin/env python3
import json, os, socket, sys, threading
words = sys.argv[1:]
verb = words.pop(0)
def flag(name): return words[words.index(name) + 1]
def ask(path, word):
    with socket.socket(socket.AF_UNIX) as old:
        old.settimeout(2); old.connect(path); old.sendall(word); return old.recv(100)
with open(os.path.expanduser("~/starts"), "a") as f: f.write(verb + chr(10))
if verb == "status":
    print(json.dumps({"pid": int(ask(flag("--socket"), b"status"))})); sys.exit()
targets = dict(words[i + 1].split("=@", 1) for i, w in enumerate(words) if w == "--target")
host, port = flag("--listen").rsplit(":", 1)
path = flag("--status-socket")
if "--replace" in words and os.path.exists(path):
    try: ask(path, b"replace")  # Its answer is the end of the connection.
    except OSError: pass
if len(open(flag("--token-sha256-file")).read()) != 64: sys.exit(78)
try: listener = socket.create_server((host, int(port)))
except OSError: sys.exit(75)
if os.path.exists(path): os.unlink(path)
status = socket.socket(socket.AF_UNIX); status.bind(path); status.listen()
def control():
    while True:
        c, _ = status.accept()
        if c.recv(100) == b"replace": os._exit(0)
        c.sendall(str(os.getpid()).encode()); c.close()
threading.Thread(target=control, daemon=True).start()
while True:
    c, _ = listener.accept()
    with c:
        payload = open(targets[next(iter(targets))], "rb").read()
        try: c.sendall(payload)
        except ConnectionError: pass  # A readiness probe may already have closed.
"""


def until(state, seconds=15):
    end = time.monotonic() + seconds
    while not (found := state()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.1)
    return found


def birth(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # Reaped before open or between open and read.
        return False


class Machine:
    """A machine whose programs lie in a home of its own. The relay's port is free on this host."""

    def __init__(self, home, *, podportal=PODPORTAL):
        self.home, self.port = home, free_port()
        self.root = home / ".local/state/dot-bridge-cloud-worker/leases" / LEASE
        self.root.mkdir(parents=True, mode=0o700)
        (home / ".local/bin").mkdir(parents=True)
        self.digest = "0" * 64
        if podportal:
            real = os.environ.get("DOT_BRIDGE_TEST_PODPORTAL")
            data = Path(real).read_bytes() if real else podportal.encode()
            self.digest = self.install("podportal", data)
        self.program = (KIT / "portal.py").read_text(encoding="utf8").replace("0.0.0.0:8080", f"127.0.0.1:{self.port}")
        # What the platform sets for its own programs.
        self.environment = {"PATH": os.environ["PATH"], "HOME": str(home), "RUST_LOG": "error", "CODEX_HOME": "/x"}

    def install(self, name, data):
        path = self.home / ".local/bin" / name
        path.write_bytes(data)
        path.chmod(0o755)
        return hashlib.sha256(data).hexdigest()

    def run(self, *argv, program=None):
        argv = [sys.executable, "-IB", "-c", program or self.program, *map(str, argv)]
        done = subprocess.run(argv, env=self.environment, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def plain(self, pid, pin=None, baked=None, *, port=20480):
        words = [*([f"baked={baked}"] if baked else []), "podportal=" + (self.digest if pin is None else pin)]
        return self.run("plain", LEASE, ORIGIN, port, pid, birth(pid), VERIFIER, *words)

    def start(self, pid, pin, baked=None):
        """The call for a guest, whose folder lies in the home here."""
        workspace = self.home / "workspace"
        (workspace / LEASE).mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = workspace / LEASE
        program = self.program.replace('Path("/workspace")', f"Path({str(workspace)!r})")
        words = [*([f"baked={baked}"] if baked else []), "podportal=" + pin]
        return self.run(LEASE, ORIGIN, pid, birth(pid), VERIFIER, "--guest-only", *words, program=program)

    def bake(self):
        """What the bake attested. Returns the digest that the lease of this machine has on the PC."""
        data = json.dumps({"files": {"podportal": ["/x/podportal", self.digest, "/x/podportal"]}}).encode()
        folder = self.home / ".local/share/dot-bridge-cloud-worker"
        folder.mkdir(parents=True)
        (folder / "compute-manifest.json").write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def guest(self, pid, digest=None):
        """`serve` for a guest whose kit has a stand-in for the proof of the router."""
        call = "\nserve(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], {'guest': tuple(sys.argv[5:])})\n"
        program = self.program.split('if __name__ == "__main__":')[0] + call
        return self.run(self.root, ORIGIN, VERIFIER, digest or self.digest, 2022, pid, birth(pid), program=program)

    @property
    def record(self):
        try:
            return json.loads((self.root / "guest-portal.json").read_bytes())
        except FileNotFoundError:
            return {}

    def owner(self, target):
        return json.loads((self.root / f"portal-{target}.json").read_bytes())

    def close(self):
        import fcntl

        # The keeper checks the record under this lock before replacing a dead relay.
        with open(self.root / "portal.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = self.record
            (self.root / "guest-portal.json").unlink(missing_ok=True)
            if pid := record.get("pid"):
                with contextlib.suppress(ProcessLookupError, FileNotFoundError):
                    fd = os.pidfd_open(pid)
                    try:
                        if birth(pid) == record["birth"]:
                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                    finally:
                        os.close(fd)
        with open(self.root / "portal-keeper.lock", "a") as keeper:
            fcntl.flock(keeper, fcntl.LOCK_EX)


@pytest.fixture
def machine(tmp_path):
    made = []

    def make(**options):
        made.append(Machine(tmp_path / f"home{len(made)}", **options))
        return made[-1]

    yield make
    for one in made:
        one.close()


@pytest.fixture
def router():
    """A process that stands in for the listener of the machine."""
    running = []

    def start():
        running.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"]))
        return running[-1]

    yield start
    for one in running:
        one.kill()
        one.wait()


@LINUX
def test_podportal_gets_its_settings_and_nothing_of_the_platform(machine, router):
    m, sshd = machine(), router()
    assert m.plain(sshd.pid) == ""
    argv = m.record["argv"]
    assert argv[:2] == [str(m.home / ".local/bin/podportal"), "serve"]
    settings = dict(zip(argv, argv[1:], strict=False))
    assert (settings["--max-connections"], settings["--stall-after"]) == ("32", "15m")
    assert settings["--origin"] == ORIGIN and settings["--token-header"] == "X-Dot-Lease-Token"
    assert settings["--target"] == f"lease=@{m.root}/portal-lease.json"
    assert m.owner("lease") == {"port": 20480, "pid": sshd.pid, "start": birth(sshd.pid)}
    assert (m.root / "portal-token.sha256").read_text() == VERIFIER
    process = Path(f"/proc/{m.record['pid']}")
    assert TOKEN.encode() not in (process / "cmdline").read_bytes() + (process / "environ").read_bytes()
    names = {row.split(b"=")[0] for row in (process / "environ").read_bytes().split(b"\0") if row}
    assert b"HOME" in names and not names & {b"RUST_LOG", b"CODEX_HOME"}
    for name in ("portal-lease.json", "portal-token.sha256", "guest-portal.json", "portal.log"):
        assert (m.root / name).stat().st_mode & 0o777 == 0o600, name


@LINUX
@pytest.mark.parametrize("baked", [False, True], ids=["current", "another-bake"])
def test_release_relay_checks_the_live_owner(machine, monkeypatch, baked):
    """Run with the release that the containers have and with v0.101.0, which another bake can have.

    The pin stays with the one of dot-bridge 0.2.4: pins.tsv is a part of the setup, and the releases before refuse a
    configuration with another setup."""
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    variable = "DOT_BRIDGE_TEST_PODPORTAL_OTHER" if baked else "DOT_BRIDGE_TEST_PODPORTAL"
    if not (program := os.environ.get(variable)):
        source = (
            "podportal of podcrates v0.101.0, verify it against the SHA256SUMS of that release"
            if baked
            else "podportal URL in the podportal row of cloud_worker/pins.tsv, verify its PINNED_SHA256"
        )
        pytest.skip(f"Download the {source} with sha256sum, and set {variable} to the downloaded file's path")
    monkeypatch.setenv("DOT_BRIDGE_TEST_PODPORTAL", program)
    m = machine()
    if baked:
        assert m.digest != cwe.portal_pin()
    target = """import socket
with socket.create_server(("127.0.0.1", 0)) as server:
    print(server.getsockname()[1], flush=True)
    while True:
        client, _ = server.accept()
        with client:
            client.sendall(b"ready")
"""
    with subprocess.Popen([sys.executable, "-c", target], stdout=subprocess.PIPE) as listener:
        try:
            port = int(listener.stdout.readline())
            assert m.plain(listener.pid, cwe.portal_pin(), m.bake() if baked else None, port=port) == ""
            assert m.record["digest"] == m.digest
            uri = f"ws://127.0.0.1:{m.port}/ws"
            options = dict(origin=ORIGIN, additional_headers={"X-Dot-Lease-Token": TOKEN}, proxy=None)
            with connect(uri, **options) as ws:
                assert ws.recv(timeout=5) == b"ready"
        finally:
            listener.kill()
            listener.wait(timeout=5)
    with pytest.raises(InvalidStatus) as refused:
        with connect(uri, **options):
            pass
    assert refused.value.response.status_code == 502
    assert json.loads(refused.value.response.body)["error"] == "owner_changed"
    status = [m.record["argv"][0], "status", "--socket", "portal.sock", "--json"]
    assert json.loads(subprocess.check_output(status, cwd=m.root))["pid"] == m.record["pid"]
    m.close()
    assert subprocess.run(status, cwd=m.root, capture_output=True).returncode != 0


@LINUX
def test_a_new_listener_needs_no_new_relay(machine, router):
    m, first = machine(), router()
    m.plain(first.pid)
    relay = m.record["pid"]
    second = router()
    m.plain(second.pid)
    assert m.record["pid"] == relay and m.owner("lease")["pid"] == second.pid
    m.plain(second.pid)
    assert m.record["pid"] == relay


@LINUX
def test_the_keeper_follows_the_router_and_brings_the_relay_back(machine, router):
    m, first = machine(), router()
    kit = m.root / "kit"
    kit.mkdir()
    (kit / "pins.env").write_text("# none\nPIN=1\n")
    proof = "import json\ndef router(root, pins):\n    assert pins == {'PIN': '1'}\n"
    (kit / "endpoint.py").write_text(proof + "    return json.loads((root / 'router').read_text())\n")
    m.guest(first.pid)
    m.guest(first.pid)  # A second call finds the keeper of the first.
    relay = m.record["pid"]
    first.kill()
    first.wait()
    time.sleep(2.5)  # Nobody proved a new router yet: the old owner stays, and the relay refuses.
    assert m.owner("guest")["pid"] == first.pid
    second = router()
    (m.root / "router").write_text(json.dumps({"port": 2022, "pid": second.pid, "birth": birth(second.pid)}))
    until(lambda: m.owner("guest")["pid"] == second.pid, 5)
    assert m.record["pid"] == relay
    m.guest(second.pid)
    assert m.record["pid"] == relay


@LINUX
def test_only_a_missing_keeper_is_started(machine, router):
    """The timer calls this every few minutes. In some containers nobody collects an ended process without a parent,
    and each needless keeper stayed there for good."""
    import fcntl

    def kept():
        with open(m.root / "portal-keeper.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True

    m, sshd = machine(), router()
    count = '    with open(os.path.expanduser("~/keepers"), "a") as f:\n        f.write("k")\n'
    m.program = m.program.replace("    router = guest_router(root)\n", count + "    router = guest_router(root)\n", 1)
    m.plain(sshd.pid)
    until(lambda: (m.root / "portal-keeper.lock").exists() and kept())
    m.plain(sshd.pid)
    m.plain(sshd.pid)
    time.sleep(0.5)
    assert (m.home / "keepers").read_text() == "k"


@LINUX
def test_a_new_podportal_takes_the_port_over_and_the_old_one_is_not_started_again(machine, router):
    m, sshd = machine(), router()
    m.plain(sshd.pid)
    old, program = m.record["pid"], m.home / ".local/bin/podportal"
    m.digest = m.install("podportal.new", program.read_bytes() + b"\n# another build\n")
    os.replace(m.home / ".local/bin/podportal.new", program)
    m.plain(sshd.pid)
    new = m.record["pid"]
    assert new != old and m.record["digest"] == m.digest
    until(lambda: not alive(old))
    time.sleep(2.5)
    assert m.record["pid"] == new and alive(new)


def serves(m):
    """The recorded relay runs, has the port, and is the only one that serves."""
    pid = m.record.get("pid")
    if not pid or not alive(pid):
        return False
    try:
        with socket.create_connection(("127.0.0.1", m.port), 2):
            return pid
    except OSError:
        return False


@LINUX
def test_the_relay_comes_back_after_five_deaths_in_a_row(machine, router):
    m, sshd = machine(), router()
    m.plain(sshd.pid)
    seen = [m.record["pid"]]
    for _ in range(5):
        os.kill(seen[-1], signal.SIGKILL)
        seen.append(until(lambda: (pid := serves(m)) and pid != seen[-1] and pid, 45))
    assert len(set(seen)) == 6
    m.plain(sshd.pid)
    assert m.record["pid"] == seen[-1]


def children(m):
    """Every podportal server that runs in the folder of this lease."""
    found = []
    for entry in Path("/proc").iterdir():
        try:
            if entry.name.isdigit() and (entry / "cwd").samefile(m.root) and alive(entry.name):
                words = (entry / "cmdline").read_bytes().split(b"\0")
                if b"serve" in words[:3] and b"--replace" in words:
                    found.append(int(entry.name))
        except OSError:
            continue
    return found


@LINUX
@pytest.mark.parametrize("victim", ["the new one", "the old one"])
def test_a_death_during_a_replacement_leaves_one_relay_that_serves(machine, router, victim):
    m, sshd = machine(), router()
    m.plain(sshd.pid)
    program = m.home / ".local/bin/podportal"
    with ThreadPoolExecutor(1) as pool:
        for _ in range(5):
            old = m.record["pid"]
            m.digest = m.install("podportal.new", program.read_bytes() + b"\n# another build\n")
            os.replace(m.home / ".local/bin/podportal.new", program)
            call = pool.submit(m.plain, sshd.pid)
            fresh = until(lambda: [pid for pid in children(m) if pid != old] or call.done())  # noqa: B023
            if fresh is not True:
                break
            assert call.result(60) == "", "a replacement that nobody disturbed"
        else:
            pytest.fail("each replacement was over before this test saw it")
        killed = old if victim == "the old one" else fresh[0]
        try:
            os.kill(killed, signal.SIGKILL)
        except ProcessLookupError:
            assert killed == old, "the old one had handed over and was gone"
        assert call.result(60) == ""
    # A killed process still counts as alive for an instant.
    pid = until(lambda: (now := serves(m)) != killed and now, 45)
    assert pid != old and m.record["digest"] == m.digest
    until(lambda: children(m) == [pid])


@LINUX
def test_refused_settings_are_reported_once_and_the_old_relay_goes_on(machine, router):
    m, sshd = machine(), router()
    m.plain(sshd.pid)
    old = m.record
    (m.home / "starts").unlink(missing_ok=True)
    refuses = (
        '#!/bin/sh\n[ "$1" = status ] || { echo serve >> ~/starts; exit 78; }\n'
        + f"echo '{json.dumps({'pid': old['pid']})}'\n"
    )
    digest = m.install("podportal.new", refuses.encode())
    os.replace(m.home / ".local/bin/podportal.new", m.home / ".local/bin/podportal")
    argv = ["plain", LEASE, ORIGIN, 20480, sshd.pid, birth(sshd.pid), VERIFIER, "podportal=" + digest]
    done = subprocess.run(
        [sys.executable, "-IB", "-c", m.program, *map(str, argv)],
        env=m.environment, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode and "refused its settings (exit 78)" in done.stderr
    assert (m.home / "starts").read_text().split() == ["serve"]
    assert m.record == old and serves(m) == old["pid"]


@LINUX
def test_a_dbrelay_without_a_record_gives_its_port_to_podportal(machine, router):
    """On a plain machine nothing noted the dbrelay that an earlier bridge started."""
    python = Path("/usr/bin/python3").resolve()
    if not python.is_file():
        pytest.skip("needs the system's Python")
    m, sshd = machine(), router()
    m.install("dbrelay", python.read_bytes())
    server = f"import socket, time\ns = socket.create_server(('127.0.0.1', {m.port}))\ntime.sleep(300)\n"
    (m.home / "ws-serve").write_text(server)
    argv = [str(m.home / ".local/bin/dbrelay"), "ws-serve", "-lease", LEASE]
    with subprocess.Popen(argv, cwd=m.home, env={"PYTHONHOME": "/usr"}) as relay:
        until(lambda: socket.socket().connect_ex(("127.0.0.1", m.port)) == 0)
        assert m.plain(sshd.pid) == "" and relay.wait(10) == -signal.SIGTERM
    assert serves(m) == m.record["pid"]


@LINUX
def test_a_relay_that_hangs_is_replaced_at_the_next_call(machine, router):
    """It still has the port, so a look at the port alone says that all is well."""
    m, sshd = machine(), router()
    m.plain(sshd.pid)
    hangs = m.record["pid"]
    os.kill(hangs, signal.SIGSTOP)
    m.plain(sshd.pid)
    assert m.record["pid"] != hangs and not alive(hangs)
    with socket.create_connection(("127.0.0.1", m.port), 5) as probe:
        assert probe


@LINUX
def test_a_machine_baked_without_podportal_says_so(machine, router):
    m = machine(podportal=None)
    assert m.plain(router().pid) == "no-podportal" and m.record == {}


@LINUX
@pytest.mark.parametrize("pin", ["f" * 64, ""], ids=["another podportal", "an open pin"])
@pytest.mark.parametrize("plane", ["plain", "start"])
def test_a_later_pin_leaves_a_running_machine_its_own_relay(machine, router, plane, pin):
    """The bridge on the PC was updated. The machine has the podportal of its bake until it is replaced."""
    m, listener = machine(), router()
    baked, call = m.bake(), getattr(m, plane)
    assert call(listener.pid, m.digest, baked) == ""
    first = m.record["pid"]
    assert serves(m) == first
    after = router()  # A new listener, too: the login has to reach it.
    assert call(after.pid, pin, baked) == ""
    target = "lease" if plane == "plain" else "guest"
    assert m.record["pid"] == first and serves(m) == first and m.owner(target)["pid"] == after.pid
    os.kill(first, signal.SIGKILL)
    assert until(lambda: serves(m) not in (None, first) and serves(m)) and m.record["digest"] == m.digest


@LINUX
def test_a_podportal_that_nobody_attested_is_not_started(machine, router):
    m, listener = machine(), router()
    baked = m.bake()
    for name, wrong in (("no manifest", None), ("another manifest", "a" * 64)):
        assert m.plain(listener.pid, "f" * 64, wrong) == "no-podportal", name
    m.install("podportal", b"something else")
    assert m.plain(listener.pid, "f" * 64, baked) == "no-podportal" and m.record == {}


@LINUX
def test_dbrelay_gets_nothing_of_the_platform_either(machine, tmp_path):
    m = machine(podportal=None)
    seen = tmp_path / "environment"
    program = f"#!{sys.executable}\nimport json, os\nopen({str(seen)!r}, 'w').write(json.dumps(dict(os.environ)))\n"
    m.install("dbrelay", program.encode())
    (m.root / "portal-token").write_text(TOKEN)
    script = session.RELAY.split("# Return only once")[0]
    argv = ["sh", "-c", script, "_", LEASE, ORIGIN, "20480", "1", "1"]
    platform = {"CODEX_CLI": "y", "CODEX_API_KEY_2": "secret"}
    subprocess.run(argv, env={**m.environment, **platform}, check=True, timeout=20)
    names = json.loads(until(lambda: seen.is_file() and seen.read_text()))
    assert names["DBRELAY_LEASE_TOKEN"] == TOKEN and not {"RUST_LOG", "CODEX_HOME", *platform} & set(names)


# --- one pin decides --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("pin", [None, "e" * 64])
@pytest.mark.parametrize("baked", [True, False])
@pytest.mark.parametrize("ran", [True, False])
def test_the_pin_and_the_bake_decide_which_program_serves_a_plain_machine(monkeypatch, pin, baked, ran):
    monkeypatch.setattr(cwe, "portal_pin", lambda: pin)
    member = {"publication": {"manifest": "d" * 64}, **({"podportal": True} if ran else {})}
    calls = []

    def shell(manager, row, argv):
        calls.append(argv)
        return "" if baked or argv[0] == "sh" else "no-podportal"

    monkeypatch.setattr(session, "shell", shell)
    endpoint = [LEASE, ORIGIN, "20480", "7", "99"]
    started = session.plain_podportal(None, {"compute": member}, endpoint, TOKEN)
    assert started is bool((pin or ran) and baked)
    if pin or ran:
        assert calls[0][4:] == ["plain", *endpoint, VERIFIER, "baked=" + "d" * 64, "podportal=" + (pin or "")]
        assert TOKEN not in " ".join(calls[0]) and member.get("podportal", False) is (baked or ran)
    else:
        assert calls == []  # No call is spent on a program that no bake has had yet.


def test_the_open_pin_is_the_only_row_that_may_lack_its_digest():
    text = (cwe.SOURCE_DIR / "pins.tsv").read_text(encoding="utf8")
    # The pin is closed in this version. The next relay without a release can open it again.
    pinned = next(line for line in text.splitlines() if line.startswith("podportal\t"))
    row = "podportal\t-\t-\t-\tbin\t-\talways"
    text = text.replace(pinned, row)
    assert next(r for r in cwe.parse_pins(text) if r["name"] == "podportal")["sha256"] == "-"
    closed = "podportal\t1.0\thttps://x/1.0/podportal\tPINNED_SHA256=" + "f" * 64 + "\tbin\t-\talways"
    rows = {r["name"]: r for r in cwe.parse_pins(text.replace(row, closed))}
    assert rows["podportal"]["sha256"] == "f" * 64
    for broken in (row.replace("podportal", "other"), row.replace("\t-\t-\t-\t", "\t1.0\t-\t-\t")):
        with pytest.raises(cwe.CloudEnvConfigError):
            cwe.parse_pins(text.replace(row, broken))


@LINUX
@pytest.mark.parametrize("version", ["-", "1.0"])
def test_the_installer_follows_the_pin(tmp_path, version):
    """The lines of userland.sh that install the relays, with stand-ins for the download and the build."""
    source = (cwe.SOURCE_DIR / "userland.sh").read_text(encoding="utf8")
    body = source.split('  install -m 755 "$build/dbrelay" "$BIN/dbrelay"\n', 1)[1]
    body = body.split('  install -m 644 "$CW_DIR/lease', 1)[0]
    script = f"""
        set -eu
        build={tmp_path}/build BIN={tmp_path}/bin; mkdir -p "$build" "$BIN"
        pin() {{ case $2 in 2) echo {version};; 3) echo https://x/podportal;; 4) echo {"a" * 64};; esac; }}
        fetch() {{ echo "$1 $2" > "$3"; }}
    """
    subprocess.run(["sh", "-c", textwrap.dedent(script) + body], check=True)
    assert (tmp_path / "bin/podportal").exists() is (version != "-")


@LINUX
def test_handover_ignores_a_record_for_an_unrelated_process(tmp_path, monkeypatch):
    from dot_bridge.guest_kit import portal

    pid = os.getpid()
    monkeypatch.setattr(portal, "recorded", lambda root: dict(pid=pid, birth=birth(pid), digest="old"))
    codes = iter([portal.PORT_TAKEN, None])
    monkeypatch.setattr(portal, "launch", lambda *_: next(codes))
    monkeypatch.setattr(portal, "dbrelays", lambda _: [])
    monkeypatch.setattr(portal, "running_pid", lambda _: None)
    monkeypatch.setattr(portal.os, "kill", lambda *_: pytest.fail("unrelated process selected"))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *_: pytest.fail("unrelated process selected"))
    portal.replace(tmp_path, [], {})
