# SPDX-License-Identifier: 0BSD
"""`compute copy` between two machines over the relay, with a loopback stand-in for podnet."""

import contextlib
import hashlib
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_compute_copy import folders, relay as rendezvous, ssh_config  # noqa: F401

from dot_bridge import compute_copy as copy, copy_files
from dot_bridge.cli import _build_parser
from dot_bridge.copy_files import PIECE
from dot_bridge.errors import ValidationError

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="both ends of the relay way are Linux")
STAND_IN = Path(__file__).parent / "fixtures/relay_podnet.py"


def snapshot(root):
    return {
        p.relative_to(root): None if p.is_dir() else hashlib.sha256(p.read_bytes()).digest() for p in root.rglob("*")
    }


@pytest.fixture
def hub(tmp_path, monkeypatch, folders):  # noqa: F811
    """The relay. `this.podnet` is what the bridge gives to the machines, and the program is in their cache already."""
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    place, cache = Path(tempfile.mkdtemp(prefix="hub-")), tmp_path / ".cache"  # Sockets need a short path.
    (cache / "dot-bridge").mkdir(parents=True)
    digest = hashlib.sha256(STAND_IN.read_bytes()).hexdigest()
    program = cache / "dot-bridge" / f"podnet-{digest}"
    shutil.copy(STAND_IN, program)
    program.chmod(0o700)
    monkeypatch.setenv("RELAY_HUB", str(place))
    monkeypatch.setenv("HOME", str(tmp_path))
    this = SimpleNamespace(place=place, program=program, podnet={"sha256": digest, "sources": []})
    # The two local peers share a private stand-in for their RAM directories.
    # Keep it near the hub so the peer's Unix socket address also fits.
    this.scratch = place / "ram"
    this.scratch.mkdir()
    peer = "import relay_copy\nrelay_copy.places = lambda: [relay_copy.Path(os.environ['RELAY_HUB']) / 'ram']\n"
    monkeypatch.setattr(copy, "BOOT", copy.BOOT.replace("import copy_peer", peer + "import copy_peer"))
    grant = {"via": copy.RELAY, "podnet": this.podnet}
    monkeypatch.setattr(copy, "over_relay", lambda: copy.contextlib.nullcontext(grant))
    this.src, this.dst = folders

    def processes(*verbs):
        found = []
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with copy.contextlib.suppress(OSError):
                line = Path(f"/proc/{pid}/cmdline").read_bytes()
                if str(program).encode() in line and any(f"\0{verb}\0".encode() in line for verb in verbs):
                    found.append(int(pid))
        return found

    def clean():
        """Nothing of the copy is left on either machine or at the relay."""
        until = time.monotonic() + 15
        while time.monotonic() < until:
            left = [
                *place.glob("p-*"),
                *this.scratch.glob("dot-bridge-copy-*"),
            ]
            if not left and not processes("node", "connect"):
                return True
            time.sleep(0.05)
        return False

    def run(source=None, target=None, streams=4, via=None, stop=None, say=None):
        ends = [copy.Endpoint("ssh", str(source or this.src)), copy.Endpoint("ssh", str(target or this.dst))]
        argv = [sys.executable, "-IB", "-c", copy.BOOT]
        this.said = []
        return copy.one(ends, lambda end: argv, None, streams, lambda last: None, say or this.said.append, stop, via)

    this.processes, this.clean, this.run = processes, clean, run
    yield this
    for pid in processes("node", "connect"):
        os.kill(pid, signal.SIGKILL)
    shutil.rmtree(place)


def fill(path, size):
    path.write_bytes(os.urandom(size))
    return path


def test_a_tree_with_all_kinds_of_names_and_sizes_arrives_equal(hub):
    src = hub.src
    (src / "empty file").touch()
    (src / "empty folder").mkdir()
    (src / "Gr\u00fc\u00dfe aus K\u00f6ln").mkdir()
    fill(src / "Gr\u00fc\u00dfe aus K\u00f6ln/two\nlines and a space", 3 * PIECE + 21)
    fill(src / "exactly one piece", PIECE)
    fill(src / "one byte more than small", copy_files.SMALL_FILE + 1)
    for number in range(12):
        fill(src / f"middle {number}", 300_000 + number)
    for number in range(2000):
        folder = src / f"many/{number % 40}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{number}.txt").write_text(f"{number}\n" * (number % 50))
    with (src / "sparse").open("wb") as file:
        file.seek(200 * PIECE)
        file.write(b"!")
    result, code = hub.run(streams=8)
    assert code == 0 and (result["via"], result["streams"], result["pairs"]) == ("relay", 8, 2)
    assert snapshot(hub.dst) == snapshot(src)
    assert (hub.dst / "sparse").stat().st_blocks * 512 < 4 * PIECE
    assert "over the public relay of podnet" in hub.said[0]
    assert "over the relay 127.0.0.1 with 8 connections in 2 pairs" in copy.told_end(result)  # What podnet reports.
    assert hub.clean()
    again, _ = hub.run(streams=8)
    assert again["sent"] == 0 and snapshot(hub.dst) == snapshot(src)
    assert not list(hub.dst.rglob(".dot-bridge-copy-*"))


def test_a_small_copy_opens_only_what_it_needs(hub, monkeypatch):
    fill(hub.src / "note", 100)
    result, _ = hub.run(streams=None)
    assert (result["streams"], result["pairs"]) == (1, 1) and snapshot(hub.dst) == snapshot(hub.src)
    from dot_bridge import relay_copy as relay

    monkeypatch.setattr(relay.os, "sched_getaffinity", lambda pid: range(5))
    assert [relay.connections(None, sizes) for sizes in ([], [300 << 20], [10] * 400, [9 << 20])] == [1, 16, 7, 3]
    assert (relay.connections(None), relay.connections(3, [1]), relay.connections(None, [1 << 40])) == (16, 3, 16)
    for processors, most in ((1, 2), (2, 4), (3, 16), (64, 16)):
        monkeypatch.setattr(relay.os, "sched_getaffinity", lambda pid, processors=processors: range(processors))
        assert relay.connections(None) == most


def test_a_break_in_the_middle_goes_on_with_what_is_there(hub):
    fill(hub.src / "large", 24 * PIECE)
    (hub.place / "cut").write_text(str(9 * PIECE))
    result, code = hub.run()
    assert code == 0 and "connection lost, reconnecting" in hub.said
    assert 0 < result["sent"] < 23 * PIECE and snapshot(hub.dst) == snapshot(hub.src)
    assert result["interruptions"] == 1 and "had to be sent" not in copy.told_end(result)
    assert hub.clean()


@pytest.fixture
def ssh(tmp_path):
    """A program in the place of ssh. It does not reach the machine in the tries that are named."""

    def make(*fails):
        count = tmp_path / "logins"
        program = f"""import os,sys
n=os.path.getsize({str(count)!r}) if os.path.exists({str(count)!r}) else 0
open({str(count)!r},'a').write('x')
if n in {fails!r}: sys.exit(255)
os.execv(sys.argv[1],sys.argv[1:])"""
        return [sys.executable, "-c", program, sys.executable, "-IB", "-c", copy.BOOT]

    return make


def between(hub, argv, **options):
    """A copy between box1 and box2, which both start with these words."""
    ends = [copy.Endpoint("ssh", str(hub.src), "box1"), copy.Endpoint("ssh", str(hub.dst), "box2")]
    hub.said = []
    return copy.one(ends, lambda end: argv, None, 4, lambda last: None, hub.said.append, via="relay", **options)


def test_a_line_that_is_away_right_after_a_break_is_waited_for(hub, ssh, monkeypatch):
    fill(hub.src / "large", 24 * PIECE)
    (hub.place / "cut").write_text(str(9 * PIECE))
    pauses = []
    monkeypatch.setattr(copy, "pause", lambda seconds, stop: pauses.append(seconds), raising=False)
    result, code = between(hub, ssh(2, 3, 4, 5, 6))  # The logins 0 and 1 are those of the first try.
    assert code == 0 and snapshot(hub.dst) == snapshot(hub.src) and result["interruptions"] == 1
    assert pauses[0] == 1 and set(pauses[1:]) == {5}
    assert [text for text in hub.said if "cannot be reached" in text] == [hub.said[2]]
    assert not any("not a lease" in text for text in hub.said)


def test_a_line_that_stays_away_ends_the_copy_as_a_break(hub, ssh, monkeypatch):
    fill(hub.src / "large", 24 * PIECE)
    (hub.place / "cut").write_text(str(9 * PIECE))
    monkeypatch.setattr(copy, "pause", lambda seconds, stop: time.sleep(0.05), raising=False)
    monkeypatch.setattr(copy, "AWAY_S", 0.5, raising=False)
    assert between(hub, ssh(*range(2, 500))) == (None, 75) and "repeat the command" in hub.said[-1]


def test_a_wrong_name_is_told_at_the_first_login(hub, ssh):
    fill(hub.src / "file", 10)
    with pytest.raises(copy.TransferError, match="^box1: .* not a lease"):
        between(hub, ssh(0, 1))
    assert len(hub.said) == 1


def test_a_connection_that_falls_silent_is_a_break(hub, monkeypatch):
    fill(hub.src / "large", 60 * PIECE)
    (hub.place / "slow").touch()
    monkeypatch.setattr(copy, "IDLE_TIMEOUT", 6)

    def freeze():
        while not (parts := list(hub.dst.glob(".dot-bridge-copy-*/data"))) or parts[0].stat().st_blocks < 6 * 2048:
            time.sleep(0.01)
        os.kill(hub.processes("connect")[0], signal.SIGSTOP)
        (hub.place / "slow").unlink()

    threading.Thread(target=freeze, daemon=True).start()
    result, code = hub.run()
    assert code == 0 and "connection lost, reconnecting" in hub.said and snapshot(hub.dst) == snapshot(hub.src)


# An SSH whose machine does not notice that the PC is gone: the input of the program there stays open.
DEAF = """import os,sys,subprocess,threading
r,w=os.pipe()
o,q=os.pipe()
subprocess.Popen(['sleep','40'],pass_fds=(w,o),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
c=subprocess.Popen(sys.argv[1:],stdin=r,stdout=q,start_new_session=True)
os.close(r);os.close(q)
def feed():
    while d:=os.read(0,65536): os.write(w,d)
threading.Thread(target=feed,daemon=True).start()
while d:=os.read(o,65536): os.write(1,d)
sys.exit(c.wait())
"""


def cut_the_line(hub, blocks):
    """End both SSH programs of the PC. The two machines go on and know nothing of it."""
    while not (parts := list(hub.dst.glob(".dot-bridge-copy-*/data"))) or parts[0].stat().st_blocks < blocks * 2048:
        time.sleep(0.01)
    for line in Path("/proc").glob("[0-9]*/cmdline"):
        with copy.contextlib.suppress(OSError):
            words = line.read_bytes().split(b"\0")
            if words[1:3] == [b"-c", DEAF.encode()] and words[-2:] == [os.fsencode(hub.place), b""]:
                os.kill(int(line.parent.name), signal.SIGKILL)


def test_a_line_that_breaks_unnoticed_there_does_not_leave_two_copies(hub):
    fill(hub.src / "large", 150 * PIECE)
    (hub.place / "slow").touch()
    old = []

    def cut():
        cut_the_line(hub, 12)
        old.extend(hub.processes("node", "connect"))
        time.sleep(5)  # The old helpers are still at work when the new ones come.
        (hub.place / "slow").unlink()

    threading.Thread(target=cut, daemon=True).start()
    result, code = between(hub, [sys.executable, "-c", DEAF, sys.executable, "-IB", "-c", copy.BOOT, str(hub.place)])
    assert code == 0 and result["interruptions"] == 1 and result["sent"] < 150 * PIECE
    assert snapshot(hub.dst) == snapshot(hub.src) and hub.clean()  # Also nothing of the old try.
    assert old and not any(Path(f"/proc/{pid}").exists() and pid in hub.processes("node", "connect") for pid in old)


def test_a_try_that_does_not_give_way_is_named(monkeypatch):
    from dot_bridge import copy_peer

    monkeypatch.setattr(copy_peer, "TAKE_OVER_S", 0.5)
    cfg = {"copy": os.urandom(8).hex(), "source": False}
    old = copy_peer.take_over(cfg)
    try:
        with pytest.raises(TimeoutError, match="try before still runs on this machine and did not end within 0.5 s"):
            copy_peer.take_over(cfg)
        copy_peer.take_over({**cfg, "source": True}).close()  # The other end of the same copy.
    finally:
        old.close()
    copy_peer.take_over(cfg).close()


def test_a_second_copy_to_one_target_is_refused_in_words(hub):
    for name in "ab":
        fill(hub.src / name, 30 * PIECE)
    hold = hub.place / "hold"
    hold.touch()
    first = []
    thread = threading.Thread(target=lambda: first.append(hub.run(hub.src / "a", hub.dst / "x")))
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not list(hub.dst.glob(".dot-bridge-copy-*/data")):
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.01)
        with pytest.raises(copy.TransferError, match="Another copy writes to this target now"):
            hub.run(hub.src / "b", hub.dst / "x")
    finally:
        hold.unlink()
        thread.join()
    assert first[0][1] == 0 and (hub.dst / "x").read_bytes() == (hub.src / "a").read_bytes()


def test_a_file_that_changes_while_it_is_read_is_refused_with_the_reason(hub):
    source, target = fill(hub.src / "live", 24 * PIECE), hub.dst / "live"
    target.write_bytes(b"old")
    (hub.place / "slow").touch()

    def change():
        while not list(hub.dst.glob(".dot-bridge-copy-*/data")):
            time.sleep(0.01)
        time.sleep(0.5)
        with source.open("r+b") as file:
            file.write(b"changed")

    threading.Thread(target=change, daemon=True).start()
    with pytest.raises(copy.TransferError, match="Source changed during"):
        hub.run(source, target)
    assert target.read_bytes() == b"old" and "connection lost, reconnecting" not in hub.said
    assert hub.clean()


def test_a_damaged_target_gets_only_the_damaged_piece(hub):
    source, target = fill(hub.src / "file", 9 * PIECE + 5), hub.dst / "file"
    hub.run(source, target)
    with target.open("r+b") as file:
        file.seek(4 * PIECE + 7)
        file.write(b"damage")
    result, _ = hub.run(source, target)
    assert result["sent"] == PIECE and target.read_bytes() == source.read_bytes()


@pytest.fixture
def count(monkeypatch):
    """What the relay says about the places of a node."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    said = SimpleNamespace(sessions=64, asked=[])

    class Status(BaseHTTPRequestHandler):
        def do_GET(self):
            said.asked.append((self.path, self.headers["X-Relay-Token"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"online":true,"sessions":%d}' % said.sessions)

        def log_message(self, *words):
            pass

    with HTTPServer(("127.0.0.1", 0), Status) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("RELAY_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        yield said
        server.shutdown()


def test_a_full_node_is_named_and_the_next_way_is_taken(hub, monkeypatch, count):
    fill(hub.src / "file", PIECE)
    (hub.place / "full").touch()
    with pytest.raises(copy.TransferError, match="the node of the source is full: 64 of 64 places") as caught:
        hub.run(via="relay")
    assert caught.value.unreached and count.asked[0][0].startswith("/v1/status/p-") and count.asked[0][1]
    count.sessions = 3
    with pytest.raises(copy.TransferError, match="without a byte. 3 of 64 places of its node are taken"):
        hub.run(via="relay")
    with rendezvous() as (_, grant):
        monkeypatch.setattr(copy, "pairing", lambda streams: copy.contextlib.nullcontext(grant))
        result, code = hub.run(streams=2)
    assert code == 0 and result["via"] == "rendezvous" and snapshot(hub.dst) == snapshot(hub.src)
    assert "before a byte had moved" in hub.said[1] and "rendezvous" in hub.said[2]
    assert hub.clean()


def test_the_reason_of_the_relay_comes_first(hub, monkeypatch):
    fill(hub.src / "file", 10)
    (hub.place / "refuse").write_text("error: the relay answered HTTP 500\n")
    with pytest.raises(copy.TransferError, match="^the relay gave no pair: error: the relay answered HTTP 500"):
        hub.run(via="relay")
    monkeypatch.setattr(copy.rdvlib, "load_store", lambda: {})
    with pytest.raises(OSError, match=r"^the relay gave no pair: .*HTTP 500\. The next way .*operator store.*--via pc"):
        hub.run()
    assert hub.clean()


def test_a_copy_needs_nothing_newer_than_python_3_10(hub):
    """What came with 3.11 is taken away, and the files are read with the rules of 3.10."""
    import ast

    for name in ("copy_peer", "copy_files", "relay_copy"):
        source = Path(copy.__file__).with_name(f"{name}.py").read_text(encoding="utf8")
        ast.parse(source, feature_version=(3, 10))
    fill(hub.src / "file", 3 * PIECE)
    older = "import hashlib,contextlib\ndel hashlib.file_digest, contextlib.chdir\n" + copy.BOOT
    assert between(hub, [sys.executable, "-IB", "-c", older])[1] == 0
    assert snapshot(hub.dst) == snapshot(hub.src)


def test_a_program_with_another_digest_is_never_started(hub):
    fill(hub.src / "file", 10)
    hub.program.write_text("#!/bin/sh\ntouch started\n")
    with pytest.raises(copy.TransferError, match="podnet could not be downloaded") as caught:
        hub.run(via="relay")
    assert caught.value.unreached and not list(hub.dst.iterdir())


@pytest.mark.parametrize("which", ["source", "target", "keeper of the source", "keeper of the target", "connection"])
def test_a_killed_end_leaves_nothing_and_the_copy_goes_on(hub, which, monkeypatch):
    """The keeper is the first process of an end: SSH started it, and it waits for the working one."""
    if which == "keeper of the source":
        # Linux can close the keeper's pipe before reparenting its worker. Keep
        # the old parent visible to relay_copy while delivering the real EOF.
        delayed_reparent = (
            "import relay_copy, types\n"
            "relay_copy.os = types.SimpleNamespace(**vars(os))\n"
            "relay_copy.os.getppid = lambda parent=os.getpid(): parent\n"
        )
        monkeypatch.setattr(copy, "BOOT", copy.BOOT.replace("import copy_peer", delayed_reparent + "import copy_peer"))
    fill(hub.src / "large", 40 * PIECE)
    (hub.place / "slow").touch()
    seen = {}

    def parent(pid):
        return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])

    def kill():
        while not (parts := list(hub.dst.glob(".dot-bridge-copy-*/data"))) or parts[0].stat().st_blocks < 6 * 2048:
            time.sleep(0.01)
        nodes, connections = hub.processes("node"), hub.processes("connect")
        seen["tokens"] = [f.read_text() for f in hub.place.glob("p-*.token")]
        seen["lines"] = []
        for command in Path("/proc").glob("[0-9]*/cmdline"):
            with copy.contextlib.suppress(FileNotFoundError, PermissionError, ProcessLookupError):
                seen["lines"].append(command.read_bytes())
        worker = {"source": parent(nodes[0]), "target": parent(connections[0]), "connection": connections[0]}
        victim = worker.get(which.split()[-1])
        os.kill(parent(victim) if which.startswith("keeper") else victim, signal.SIGKILL)
        (hub.place / "slow").unlink()

    killer = threading.Thread(target=kill, daemon=True)
    killer.start()
    result, code = hub.run()
    killer.join()
    assert code == 0 and snapshot(hub.dst) == snapshot(hub.src)
    # The worker can finish verification while its keeper is dying.
    if "endpoint_warning" in result and "interruptions" not in result:
        assert hub.said.count(result["endpoint_warning"]) == 1
        assert "connection lost, reconnecting" not in hub.said
        assert result["sent"] == 40 * PIECE
    else:
        assert hub.said.count("connection lost, reconnecting") == 1
        assert result["sent"] < 40 * PIECE
    assert seen["tokens"] and not any(token.encode() in line for token in seen["tokens"] for line in seen["lines"])
    assert hub.clean()


def test_a_tls_connection_that_ends_is_a_break_and_a_wrong_certificate_is_not(monkeypatch):
    import ssl

    from dot_bridge import copy_peer

    monkeypatch.setattr(copy_peer.files, "message", lambda value: None)
    for error, code in (
        (ssl.SSLEOFError("EOF occurred in violation of protocol"), 75),
        (ssl.SSLError("decryption failed or bad record mac"), 75),
        (ssl.SSLCertVerificationError("self-signed certificate"), 1),
        (OSError("Source changed during copy"), 1),
    ):
        assert copy_peer.report(error) == code


def test_the_reason_of_the_source_is_waited_for(folders, monkeypatch):  # noqa: F811
    """The target ends first, and the thread that reads the source is slow."""
    setup = "import sys; b=sys.stdin.buffer; b.read(int(b.readline())); b.readline(); print('{}', flush=True); b.readline(); "
    source = setup + """print('{"error": "Source changed during copy", "exit": 1}', flush=True); sys.exit(1)"""
    commands = [[sys.executable, "-c", script] for script in (source, setup + "sys.exit(75)")]

    def loads(line):
        if b"Source changed" in line:
            time.sleep(1)
        return copy_files.json.loads(line)

    monkeypatch.setattr(copy, "json", SimpleNamespace(loads=loads, dumps=copy_files.json.dumps))
    ends = [copy.Endpoint("ssh", "/a"), copy.Endpoint("ssh", "/b")]
    with pytest.raises(copy.TransferError, match="Source changed") as caught:
        copy.transfer(ends, commands, None, {"via": copy.RELAY, "podnet": {}}, 1)
    assert not caught.value.retryable


def test_a_source_that_still_cleans_up_does_not_make_a_break_permanent(folders):  # noqa: F811
    """The target was killed before its first word about progress, and the source needs longer than the PC waits."""
    setup = "import sys,time; b=sys.stdin.buffer; b.read(int(b.readline())); b.readline(); print('{}', flush=True); b.readline(); "
    commands = [[sys.executable, "-c", setup + end] for end in ("time.sleep(5)", "sys.exit(75)")]
    ends = [copy.Endpoint("ssh", "/a"), copy.Endpoint("ssh", "/b")]
    with pytest.raises(copy.TransferError) as caught:
        copy.transfer(ends, commands, None, {"via": copy.RELAY, "podnet": {}}, 1)
    assert caught.value.retryable and not caught.value.moved
    assert (
        not copy.TransferError("refused", [1, 75]).retryable
        and not copy.TransferError("no login", [255, None]).retryable
    )


@pytest.mark.parametrize("clock_offset", [-86400, 86400])
def test_what_two_kills_at_once_left_is_removed_by_the_next_copy(hub, clock_offset):
    from dot_bridge import relay_copy as relay

    fill(hub.src / "file", 10)
    left = hub.scratch / f"dot-bridge-copy-{os.getuid()}-left"
    (left / "state/relay").mkdir(parents=True)
    (left / "state/relay/pair-p-left.json").write_text("{}")
    (hub.place / "p-left.token").write_text("x")
    timestamp = time.time() + clock_offset
    os.utime(left, (timestamp, timestamp))
    try:
        with relay.held(left):
            hub.run()
            assert left.exists()  # Somebody still looks after it.
        os.utime(left, (timestamp, timestamp))
        hub.run()
        assert not left.exists() and not (hub.place / "p-left.token").exists()
    finally:
        shutil.rmtree(left, ignore_errors=True)


@pytest.fixture
def curl(hub, tmp_path, monkeypatch):
    """A curl that needs three seconds to bring the program."""
    good, tools = tmp_path / "good", tmp_path / "tools"
    hub.program.rename(good)
    tools.mkdir()
    (tools / "curl").write_text(
        f'#!/bin/sh\necho x >> {tmp_path}/downloads\nwhile [ "$1" != -o ]; do shift; done\n'
        f'head -c 1000 {good} > "$2"; sleep 3; cat {good} > "$2"\n'
    )
    (tools / "curl").chmod(0o700)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    hub.podnet["sources"] = ["https://example.invalid/podnet"]
    hub.downloads = lambda: len((tmp_path / "downloads").read_text().split())
    return hub


def test_a_kill_during_the_download_leaves_no_second_file(curl):
    fill(curl.src / "file", 10)
    folder, killed = curl.program.parent, []
    home = f"HOME={os.environ['HOME']}".encode() + b"\0"  # Only the helpers of this test.

    def kill():
        while not (parts := [f for f in folder.iterdir() if f.stat().st_size == 1000]):
            time.sleep(0.01)
        for line in Path("/proc").glob("[0-9]*/cmdline"):
            with copy.contextlib.suppress(OSError):
                if b"copy_peer.main()" in line.read_bytes() and home in (line.parent / "environ").read_bytes():
                    os.kill(int(line.parent.name), signal.SIGKILL)
                    killed.append(parts[0].name)

    threading.Thread(target=kill, daemon=True).start()
    with pytest.raises(copy.TransferError):
        curl.run(via="relay")
    assert killed and curl.run(via="relay")[1] == 0
    time.sleep(3.5)  # The curl of the killed one would have ended by now.
    assert [file.name for file in folder.iterdir()] == [curl.program.name]
    assert snapshot(curl.dst) == snapshot(curl.src)


def test_several_first_copies_at_once_download_once(curl):
    from concurrent.futures import ThreadPoolExecutor

    for number in range(3):
        fill(curl.src / f"f{number}", 100)
    with ThreadPoolExecutor(3) as pool:
        done = list(pool.map(lambda n: curl.run(curl.src / f"f{n}", curl.dst / f"f{n}"), range(3)))
    assert [code for _, code in done] == [0] * 3 and curl.downloads() == 1
    assert [file.name for file in curl.program.parent.iterdir()] == [curl.program.name]


def test_a_home_without_a_place_for_the_program_leads_to_the_next_way(hub):
    fill(hub.src / "file", 10)
    shutil.rmtree(hub.program.parent)
    hub.program.parent.write_text("a file")
    with pytest.raises(copy.TransferError, match="no place in the home folder") as caught:
        hub.run(via="relay")
    assert caught.value.unreached


def test_text_is_sent_deflated_and_arrives_equal(hub):
    (hub.src / "log").write_bytes(b"".join(b"%d a line of a log\n" % n for n in range(400_000)))
    (hub.src / "small").write_bytes(b"many equal words " * 1000)
    result, _ = hub.run()
    assert result["sent"] * 3 < result["bytes"] and snapshot(hub.dst) == snapshot(hub.src)


def test_four_copies_at_once(hub):
    from concurrent.futures import ThreadPoolExecutor

    for number in range(4):
        fill(hub.src / f"f{number}", 5 * PIECE + number)
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda n: hub.run(hub.src / f"f{n}", hub.dst / f"f{n}"), range(4)))
    assert [code for _, code in done] == [0] * 4 and snapshot(hub.dst) == snapshot(hub.src)
    assert hub.clean()


def test_no_slow_connection_is_left_alone_with_a_large_order(tmp_path):
    """Nine connections need 5 ms for a piece and one needs 50 ms. The slow one must not hold the end of the copy."""
    from queue import Queue

    source, target = fill(tmp_path / "source", 120 * PIECE), tmp_path / "target"
    rows = copy_files.inventory(source)
    sums, orders = copy_files.Sums([size for _, size, _ in rows]), []

    class Channel:
        def __init__(self, delay):
            self.delay, self.asked, self.answers = delay, Queue(), Queue()
            threading.Thread(target=self.work, daemon=True).start()

        def work(self):
            end = SimpleNamespace(recv=self.asked.get, send=self.answer)
            copy_files.serve(end, source, rows, sums)

        def answer(self, data):
            time.sleep(self.delay)
            self.answers.put(bytes(data))

        def send(self, data):
            orders.append((self.delay, len(data) // copy_files.REQUEST.size))
            self.asked.put(bytes(data))

        def recv(self):
            return self.answers.get(timeout=20)

    channels = [Channel(0.05 if number == 9 else 0.005) for number in range(10)]
    copy_files.receive(channels, target, {"name": "source", "entries": [([], 120 * PIECE)]}, lambda event: None)
    assert target.read_bytes() == source.read_bytes()
    sizes = [size for _, size in orders if size]
    assert max(sizes) == 3 and set(sizes[-20:]) == {1}


def test_both_ends_compare_one_checksum_of_the_whole_copy(tmp_path):
    fill(tmp_path / "file", 100)
    rows = copy_files.inventory(tmp_path / "file")
    good = copy_files.Sums([100])
    good.put(0, 0, hashlib.sha256((tmp_path / "file").read_bytes()).digest())

    class Channel:
        def __init__(self, closing):
            piece = copy_files.REQUEST.pack(0, 0, bytes(32))
            self.requests, self.replies = [piece, copy_files.REQUEST.pack(0, copy_files.VERIFY, closing), b""], []

        def recv(self):
            return self.requests.pop(0)

        def send(self, data):
            self.replies.append(bytes(data))

    right, wrong = Channel(good.total()), Channel(bytes(32))
    copy_files.serve(right, tmp_path / "file", rows)
    assert right.replies[-1] == b"verified"
    with pytest.raises(OSError, match="same checksum"):
        copy_files.serve(wrong, tmp_path / "file", rows)
    assert b"verified" not in wrong.replies


def test_a_disk_that_gives_back_other_bytes_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(
        copy_files, "write_at", lambda file, offset, data: os.pwrite(file.fileno(), b"x" * len(data), offset)
    )
    with (tmp_path / "f").open("w+b", buffering=0) as file, pytest.raises(OSError, match="other bytes"):
        copy_files.store(file, 0, b"right", hashlib.sha256(b"right").digest())


def test_a_name_is_a_lease_or_one_of_the_ssh_configuration():
    manager = SimpleNamespace(records=lambda **options: {"env-" + "a" * 32: {"compute": {"alias": "dev"}}})
    for value, kind, host in (
        ("dev:/x", "lease", "dev.dbr"),
        ("other.dbr:/x", "lease", "other.dbr"),
        ("env-" + "a" * 32 + ":/x", "lease", "env-" + "a" * 32 + ".dbr"),
        ("box1:/x", "ssh", "box1"),
        ("me@Box.example:x y", "ssh", "me@Box.example"),
        ("./a:b", "local", ""),
        ("-oProxyCommand=x:/y", "local", ""),
    ):
        found = copy.endpoint(value, manager)
        assert (found.kind, found.host) == (kind, host), value


def test_a_copy_does_not_go_on_with_an_empty_disk(tmp_path, monkeypatch, capsys):
    """The machine is found with a new disk after the first break. Nothing is started there a second time."""
    from dot_bridge import cli

    handle, tries = "env-" + "a" * 32, []
    row = {"compute": {"alias": "dev"}}
    manager = SimpleNamespace(records=lambda **options: {handle: row}, record=lambda worker: row, home=tmp_path)
    monkeypatch.setattr(copy.compute_session, "ssh_config", lambda home: "")
    monkeypatch.setattr(copy, "time", SimpleNamespace(sleep=lambda seconds: None, monotonic=time.monotonic))

    def transfer(*words, **options):
        tries.append(1)
        row["compute"]["replaced"] = {"reason": "new_disk", "changed": ["workspace"]}
        raise copy.TransferError("cut", [0, 75], moved=True)

    monkeypatch.setattr(copy, "transfer", transfer)
    monkeypatch.setattr("dot_bridge.compute_writers.activity", lambda *args: contextlib.nullcontext())
    words = ["compute", "copy", "./file", "dev:/data"]
    report, code = copy.command(manager, _build_parser().parse_args(words))
    assert code and report["reason"] == "new_disk" and report["detail"].startswith("NEW DISK") and len(tries) == 1
    report, code = copy.command(manager, _build_parser().parse_args([*words, "--to", "dev.dbr:/other", "--json"]))
    assert code == cli.NEW_DISK_EXIT == copy.NEW_DISK and len(tries) == 1
    assert all("NEW DISK" in one["reason"] for one in report["receivers"])


@pytest.fixture
def two_hosts(ssh_config, monkeypatch, tmp_path):  # noqa: F811
    """`compute copy` with the user's configuration of ssh: both names lead to the same local server."""
    wrapper = tmp_path / "ssh-user"
    wrapper.write_text(f'#!/bin/sh\nexec {shutil.which("ssh")} -F {ssh_config[-1]} "$@"\n')
    wrapper.chmod(0o700)
    monkeypatch.setattr(copy.compute_keys, "binary", lambda name: str(wrapper))
    manager = SimpleNamespace(records=dict, home=tmp_path)

    def run(*words):
        return copy.command(manager, _build_parser().parse_args(["compute", "copy", *words, "--json"]))

    return run


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder that this user cannot write")
def test_a_problem_names_the_machine_and_the_folder(hub):
    source, locked = fill(hub.src / "file", 10), hub.dst / "locked"
    locked.mkdir(mode=0o500)
    argv = [sys.executable, "-IB", "-c", copy.BOOT]

    def reason(source, target):
        ends = [copy.Endpoint("ssh", str(source), "box1"), copy.Endpoint("ssh", str(target), "box2")]
        with pytest.raises(copy.TransferError) as caught:
            copy.one(ends, lambda end: argv, None, 1, lambda last: None, hub.said.append, via="relay")
        return str(caught.value)

    hub.said = []
    assert reason(source, locked / "x") == f"box2: Permission denied: {locked}"
    assert reason(source, hub.dst / "no/x") == f"box2: No such file or directory: {hub.dst / 'no'}"
    assert reason(hub.src / "none", hub.dst / "x") == f"box1: No such file or directory: {hub.src / 'none'}"


def test_a_machine_that_ssh_does_not_reach_is_named(folders):  # noqa: F811
    ends = [copy.Endpoint("ssh", str(folders[0]), "typo"), copy.Endpoint("ssh", str(folders[1]), "box2")]
    gone = [sys.executable, "-c", "import sys; sys.stdin.close(); sys.exit(255)"]
    grant = {"via": copy.RELAY, "podnet": {}}
    for _ in range(3):
        with pytest.raises(copy.TransferError, match="^typo: Endpoint ended .* not a lease .*SSH above") as caught:
            copy.transfer(ends, [gone, gone], None, grant, 1)
        assert not caught.value.retryable and not caught.value.unreached


def test_lines_that_a_login_prints_do_not_stop_a_copy(folders):  # noqa: F811
    src, dst = folders
    fill(src / "file", 100)
    ends = [copy.Endpoint("ssh", str(src)), copy.Endpoint("local", str(dst))]
    noisy = [sys.executable, "-IBc", "print('Welcome to box1!\\n42', flush=True)\n" + copy.BOOT]
    word = copy.heard
    seen = []

    def heard(process, progress):
        seen.append(word(process, progress))
        raise copy.TransferError("far enough", [1])

    with pytest.MonkeyPatch.context() as patch, pytest.raises(copy.TransferError, match="far enough"):
        patch.setattr(copy, "heard", heard)
        copy.transfer(ends, [noisy, noisy], ["unused"], None, 1)
    assert seen[0]["manifest"]["entries"][1] == [["file"], 100]


def test_through_this_pc_between_two_hosts(folders, two_hosts, capsys):  # noqa: F811
    src, dst = folders
    fill(src / "large", 9 * PIECE + 3)
    (src / "note").write_text("x")
    result, code = two_hosts(f"copy-test:{src}", f"ssh://copy-test{dst}", "--via", "pc", "--streams", "9")
    err = capsys.readouterr().err
    assert code == 0 and result["via"] == "pc" and snapshot(dst) == snapshot(src)
    assert "through this PC" in err and "2 streams instead of 9" in err and "MB/s through this PC" in err


def test_from_this_pc_to_a_host_of_the_ssh_configuration(folders, two_hosts):  # noqa: F811
    src, dst = folders
    fill(src / "file", 2 * PIECE + 3)
    result, code = two_hosts(str(src / "file"), f"copy-test:{dst / 'file'}")
    assert code == 0 and result["via"] == "ssh" and snapshot(dst) == snapshot(src)
    with pytest.raises(ValidationError, match="has only one"):
        two_hosts(str(src / "file"), f"copy-test:{dst / 'file'}", "--via", "relay")


def test_relay_child_that_ignores_termination_is_reaped(monkeypatch):
    import subprocess

    from dot_bridge import relay_copy

    monkeypatch.setattr(relay_copy, "CLOSE_S", 0.1)
    link = relay_copy.Link.__new__(relay_copy.Link)
    script = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(2)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as link.child:
        assert link.child.stdout.readline() == b"ready\n"
        link.close()
        assert link.child.returncode == -signal.SIGKILL


def test_a_cut_targets_only_the_ssh_processes_of_this_copy(hub, monkeypatch):
    # Model two simultaneous runs without signalling a real process.
    proc = hub.place / "proc"
    for pid, owner in ((101, hub.place), (102, hub.place.parent / "other-hub")):
        folder = proc / str(pid)
        folder.mkdir(parents=True)
        (folder / "cmdline").write_bytes(
            b"\0".join(
                os.fsencode(arg)
                for arg in [sys.executable, "-c", DEAF, sys.executable, "-IB", "-c", copy.BOOT, str(owner), ""]
            )
        )
    directory = hub.dst / ".dot-bridge-copy-test"
    directory.mkdir()
    (directory / "data").touch()
    glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda path, pattern: glob(proc if path == Path("/proc") else path, pattern))
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    cut_the_line(hub, 0)
    assert killed == [101]


def test_a_shared_cache_cannot_select_another_architectures_router(hub, monkeypatch):
    from dot_bridge import relay_copy as relay

    monkeypatch.setattr(relay.os, "uname", lambda: SimpleNamespace(machine="aarch64"))
    with pytest.raises(relay.Unreached, match="x86_64.*aarch64"):
        relay.podnet(hub.podnet["sha256"], [], lambda: None)


@pytest.mark.parametrize("status", [69, 255])
def test_a_stalled_receiver_reconnects_without_publishing_partial_bytes(hub, monkeypatch, status):
    source = fill(hub.src / "payload", 12 * PIECE)
    target = hub.dst / source.name
    target.write_bytes(b"earlier")
    (hub.place / "slow").touch()
    # End this established receiver after one progress acknowledgement. The second try runs normally.
    cut = f"""
from pathlib import Path
import time
send_event = copy_peer.files.message
slow = Path(os.environ['RELAY_HUB']) / 'slow'
def event(word):
    send_event(word)
    if word.get('sent') and not word.get('published') and slow.exists():
        slow.unlink()
        time.sleep(2)
        os._exit({status})
copy_peer.files.message = event
"""
    monkeypatch.setattr(copy, "BOOT", copy.BOOT.replace("copy_peer.main()", cut + "\ncopy_peer.main()"))
    notices = []

    def say(message):
        notices.append(message)
        if "reconnecting" in message:
            assert target.read_bytes() == b"earlier"

    result, code = hub.run(source, target, streams=1, via="relay", say=say)
    assert code == 0 and result["interruptions"] == 1
    assert notices.count("connection lost, reconnecting") == 1
    assert snapshot(hub.src) == snapshot(hub.dst) and hub.clean()


def test_status_uses_only_the_relay_token(hub, count):
    from dot_bridge import relay_copy

    (hub.place / "two").touch()
    pair = relay_copy.pair(hub.program, hub.scratch)
    assert pair["token"].startswith("layer-ways1+\n")
    assert relay_copy.taken(pair) == (count.sessions, 64)
    assert count.asked[0][1] == "relay-only"
    fill(hub.src / "note", 100)
    result, code = hub.run(streams=1, via="relay")
    assert code == 0 and snapshot(hub.dst) == snapshot(hub.src)
    assert "relay-only" not in str([result, hub.said])


def test_stop_notifies_operators_before_forced_cleanup(tmp_path, monkeypatch):
    from dot_bridge import relay_copy as relay

    state = tmp_path / "state/relay"
    state.mkdir(parents=True)
    (state / "pair-fixture.json").write_text("{}")
    events = []
    monkeypatch.setattr(relay, "finish", lambda program, verb, *args: events.append(verb))
    monkeypatch.setattr(relay, "give_back", lambda *args: events.append("stop"))
    relay.tidy(None, tmp_path)
    assert events == ["stop", "node"]
    assert "token file" in relay.refusal({}, 66, 0, "unknown")


@pytest.mark.parametrize("tree", [False, True])
@pytest.mark.parametrize("end", ["source", "receiver"])
def test_keeper_killed_after_publication_does_not_repeat_copy(hub, monkeypatch, tree, end):
    payload = fill(hub.src / "payload", PIECE + 1)
    # Both keepers have a worker. Kill the chosen keeper after its worker
    # finished and the receiver flushed its final event, even on a fast host.
    late = f"""
import time
published = relay_copy.Path(os.environ['RELAY_HUB']) / 'published'
message = copy_peer.files.message
def observe(word):
    message(word)
    if word.get('published'):
        published.touch()
copy_peer.files.message = observe
over_relay = copy_peer.over_relay
def run(cfg):
    if cfg['source'] == {end == "source"}:
        tidy = relay_copy.tidy
        def die(*args):
            tidy(*args)
            limit = time.monotonic() + 30
            while not published.exists():
                assert time.monotonic() < limit
                time.sleep(0.01)
            os.kill(os.getpid(), 9)
        relay_copy.tidy = die
    over_relay(cfg)
copy_peer.over_relay = run
"""
    monkeypatch.setattr(copy, "BOOT", copy.BOOT.replace("copy_peer.main()", late + "\ncopy_peer.main()"))
    result, code = hub.run(hub.src if tree else payload, streams=1)
    assert code == 0 and "interruptions" not in result
    assert end + " ended unexpectedly" in result["endpoint_warning"]
    assert hub.said.count(result["endpoint_warning"]) == 1
    assert snapshot(hub.src) == snapshot(hub.dst) and hub.clean()


@pytest.mark.parametrize(
    "sessions,limit,full",
    [(16, None, False), (63, None, False), (64, None, True), (16, 16, True), (63, 128, False), (1024, 1024, True)],
)
def test_node_capacity_comes_from_status(monkeypatch, sessions, limit, full):
    import io, json
    from dot_bridge import relay_copy as relay

    status = {"sessions": sessions}
    if limit is not None:
        status["max_sessions"] = limit
    monkeypatch.setattr(relay.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(status).encode()))
    message = relay.refusal(dict(relay="https://relay.invalid", name="test", relay_token="fixture"), 0, 1, "")
    assert ("is full" in message) == full
    assert f"{sessions} of {limit or 64}" in message


@pytest.mark.parametrize("status", [69, 74, 75])
@pytest.mark.parametrize("received", [False, True])
def test_a_connection_is_tried_again_only_before_data(monkeypatch, received, status):
    from dot_bridge import relay_copy as relay

    links = []

    def link(*args):
        item = SimpleNamespace(
            child=SimpleNamespace(returncode=status), began=time.monotonic(), received=received, close=lambda: ""
        )
        links.append(item)
        return item

    def greet(item):
        if len(links) == 1:
            raise EOFError
        return "open"

    monkeypatch.setattr(relay, "Link", link)
    monkeypatch.setattr(relay.time, "sleep", lambda seconds: None)
    if received:
        with pytest.raises(EOFError):
            relay.connect(None, None, {"name": "pair"}, {}, greet)
        assert len(links) == 1
    else:
        assert relay.connect(None, None, {"name": "pair"}, {}, greet)[1] == "open"
        assert len(links) == 2


def test_busy_node_stops_at_retry_deadline(monkeypatch):
    from dot_bridge import relay_copy as relay

    attempts = []

    def link(*args):
        attempts.append(len(attempts))
        return SimpleNamespace(child=SimpleNamespace(returncode=75), began=0, received=False, close=lambda: "busy")

    def greet(item):
        raise EOFError

    clock = [0]
    monkeypatch.setattr(relay, "Link", link)
    monkeypatch.setattr(relay.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(relay.time, "sleep", lambda delay: clock.__setitem__(0, relay.TRY_S))
    with pytest.raises(relay.Unreached, match="busy"):
        relay.connect(None, None, {}, {}, greet)
    assert len(attempts) == 1
