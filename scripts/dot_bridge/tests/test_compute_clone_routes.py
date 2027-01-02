# SPDX-License-Identifier: 0BSD
import hashlib
import subprocess
import sys

import pytest
from dot_bridge import compute_clone_routes as routes


def test_choose_measured_streams_and_switch_on_slow_acknowledgements():
    samples = {("direct", 1): 10, ("direct", 4): 40, ("tailnet", 1): 30, ("tailnet", 4): 20, ("relay", 1): 0}
    choice = routes.rank(samples)
    assert choice[0] == ("direct", 4)
    assert routes.degraded(20, 40) is False
    assert routes.degraded(19, 40) is True
    assert ("relay", 1) not in choice


def test_transfer_resumes_after_a_lost_ack_and_checks_bytes(tmp_path, monkeypatch):
    source = tmp_path / "archive"
    source.write_bytes(b"12345678" * 25000)
    folder = tmp_path / "sink"
    folder.mkdir(mode=0o700)
    calls = []

    class Interrupted(routes.Peer):
        def put(self, offset, data):
            super().put(offset, data)
            calls.append(offset)
            if len(calls) == 1:
                raise ConnectionResetError()

    def start(road):
        args = [sys.executable, "-IB", routes.__file__, "receive", str(folder)]
        return (Interrupted if road == "direct" else routes.Peer)(args, proc=subprocess.Popen)

    monkeypatch.setattr(routes, "measure", lambda start, road, count, seconds: 10 if road == "direct" else 5)
    monkeypatch.setattr(routes, "BLOCK", 65536)
    result = routes.transfer(
        source, {"direct": ("unused",), "relay": ("unused",)}, start=start, sample_seconds=0.02, streams=(1,)
    )
    assert calls == [0]
    assert [d["road"] for d in result["decisions"]] == ["direct", "relay"]
    assert result["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert (folder / result["sha256"] / "archive").read_bytes() == source.read_bytes()
    again = routes.transfer(source, {"relay": ("unused",)}, start=start, sample_seconds=0.02, streams=(1,))
    assert again["sent_bytes"] == 0


def test_corrupt_receiver_receipt_is_not_success(tmp_path):
    payload = b"hello"
    digest = hashlib.sha256(payload).hexdigest()
    with routes.Peer([sys.executable, "-IB", routes.__file__, "receive", str(tmp_path)]) as peer:
        peer.begin(digest, len(payload), 1024)
        peer.put(0, b"other")
        with pytest.raises(routes.IntegrityError):
            peer.finish()
    assert not (tmp_path / digest / "archive").exists()


def test_ssh_roads_use_one_pinned_receiver_and_optional_jump(tmp_path):
    ways = routes.ssh_roads(
        tmp_path / "config", {"direct": "disk-direct", "relay": "disk-relay", "tailnet": "disk-tail"}, jump="middle"
    )
    assert set(ways) == {"direct", "relay", "tailnet", "via middle"}
    assert ways["via middle"][-2:] == ways["direct"][-2:]
    for argv in ways.values():
        assert "StrictHostKeyChecking=yes" in argv and "ForwardAgent=no" in argv
        assert "secret" not in argv
    assert ways["via middle"][ways["via middle"].index("-J") + 1] == "middle"
    with pytest.raises(ValueError):
        routes.ssh_roads(tmp_path / "config", {"direct": "-Fbad"})


def test_probes_move_real_bytes_on_each_stream(tmp_path):
    def open_peer(road):
        return routes.Peer([sys.executable, "-IB", routes.__file__, "receive", str(tmp_path)])

    for count in (1, 3):
        assert routes.measure(open_peer, "local", count, 0.05) > 0


def test_slow_receipts_move_remaining_bytes_to_another_road(tmp_path, monkeypatch):
    from itertools import count
    from types import SimpleNamespace

    clock = count(step=0.01)
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    source = tmp_path / "source"
    source.write_bytes(b"12345678" * 100)
    monkeypatch.setattr(routes, "measure", lambda start, road, count, seconds: 1e15 if road == "direct" else 10)
    monkeypatch.setattr(routes, "BLOCK", 256)
    argv = [sys.executable, "-IB", routes.__file__, "receive", str(tmp_path)]
    result = routes.transfer(source, {"direct": argv, "relay": argv}, sample_seconds=0.000001, streams=(1,))
    assert result["decisions"][1] == dict(road="relay", streams=1, offset=256, reason="below half the measured rate")


def test_disconnect_inside_one_block_resumes_at_exact_byte(tmp_path):
    payload = b"hello world"
    digest = hashlib.sha256(payload).hexdigest()
    argv = [sys.executable, "-IB", routes.__file__, "receive", str(tmp_path)]
    with routes.Peer(argv) as first:
        first.begin(digest, len(payload), 65536)
        assert first.request("need", 0, len(payload), digest) == "send"
        routes.header(first.child.stdin, ["data"])
        first.child.stdin.write(payload[:5])
        first.child.stdin.close()
        first.child.wait(5)
    with routes.Peer(argv) as second:
        second.begin(digest, len(payload), 65536)
        assert second.put(0, payload) == len(payload) - 5
        assert second.finish() == digest


def test_sixteen_streams_keep_working_past_a_slow_range(tmp_path, monkeypatch):
    from threading import Event

    source = tmp_path / "large"
    source.write_bytes(bytes(range(67)))
    monkeypatch.setattr(routes, "BLOCK", 2)
    measured = []

    def rate(start, road, count, seconds):
        measured.append(count)
        return count

    monkeypatch.setattr(routes, "measure", rate)
    advanced = Event()
    received = {}

    class Sink:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def begin(self, digest, size, block):
            self.digest = digest

        def put(self, offset, data):
            if offset == 0:
                assert advanced.wait(2)
            if offset >= 32:
                advanced.set()
            received[offset] = data
            return len(data)

        def finish(self):
            assert b"".join(received[k] for k in sorted(received)) == source.read_bytes()
            return self.digest

    report = routes.transfer(source, {"relay": []}, start=lambda _: Sink())
    assert {1, 4, 16} <= set(measured)
    assert report["decisions"][0]["streams"] == 16
    assert report["sent_bytes"] == 67


def test_repeated_breaks_resume_only_missing_bytes(tmp_path, monkeypatch):
    source = tmp_path / "archive"
    source.write_bytes(b"abcdefghij")
    sink = tmp_path / "sink"
    attempts = []
    sleeps = []
    monkeypatch.setattr(routes, "BLOCK", 4)
    monkeypatch.setattr(routes, "measure", lambda *args: 1)
    monkeypatch.setattr(routes.time, "sleep", sleeps.append)

    class Interrupted(routes.Peer):
        def put(self, offset, data):
            if offset == 4 and len(attempts) < 3:
                attempts.append(offset)
                raise routes.TransportError()
            return super().put(offset, data)

    def start(road):
        return Interrupted([sys.executable, "-IB", routes.__file__, "receive", str(sink)])

    result = routes.transfer(source, {"relay": []}, streams=(1,), start=start)
    assert result["sent_bytes"] == 10
    assert len(attempts) == 3 and sleeps and all(0 < s <= 30 for s in sleeps)
    assert (sink / result["sha256"] / "archive").read_bytes() == source.read_bytes()


def test_resume_search_does_not_scan_completed_blocks(tmp_path, monkeypatch):
    import io
    from pathlib import Path

    digest = hashlib.sha256(b"ab").hexdigest()
    calls = []
    original = Path.glob

    def checked(folder, *args):
        calls.append(folder)
        return original(folder, *args)

    monkeypatch.setattr(Path, "glob", checked)
    stream = io.BytesIO()
    routes.header(stream, ["begin", digest, 2, 1])
    for offset, byte in enumerate((b"a", b"b")):
        routes.header(stream, ["need", offset, 1, hashlib.sha256(byte).hexdigest()])
        routes.header(stream, ["data"])
        stream.write(byte)
    stream.seek(0)
    routes.receive(tmp_path / "sink", stream, io.BytesIO())
    assert tmp_path / "sink" / digest not in calls


def test_reconnect_repairs_an_earlier_gap_without_resending_other_ranges(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"abcdefghi")
    sink = tmp_path / "sink"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(routes, "BLOCK", 3)
    monkeypatch.setattr(routes, "measure", lambda *args: 1)
    monkeypatch.setattr(routes.time, "sleep", lambda _: None)
    moved = []

    class LostRange(routes.Peer):
        def put(self, offset, data):
            if offset == 6 and len(moved) == 2 and (sink / digest / "0-3").exists():
                (sink / digest / "0-3").unlink()
                raise routes.TransportError()
            size = super().put(offset, data)
            moved.append((offset, size))
            return size

    def start(road):
        return LostRange([sys.executable, "-IB", routes.__file__, "receive", str(sink)])

    result = routes.transfer(source, {"relay": []}, streams=(1,), start=start)
    assert [pos for pos, size in moved if size] == [0, 3, 0, 6]
    assert result["sent_bytes"] == 12
    assert (sink / digest / "archive").read_bytes() == source.read_bytes()


def test_receiver_closes_failed_archive_before_cleanup(tmp_path, monkeypatch):
    import io
    from pathlib import Path

    wire = io.BytesIO()
    routes.header(wire, ["begin", "0" * 64, 0, 1024])
    routes.header(wire, ["finish"])
    wire.seek(0)
    opened = []
    temporary = routes.tempfile.NamedTemporaryFile
    unlink = Path.unlink

    def track(*args, **kwargs):
        opened.append(temporary(*args, **kwargs))
        return opened[-1]

    def remove(path, **kwargs):
        assert opened[-1].closed
        unlink(path, **kwargs)

    monkeypatch.setattr(routes.tempfile, "NamedTemporaryFile", track)
    monkeypatch.setattr(Path, "unlink", remove)
    with pytest.raises(routes.IntegrityError):
        routes.receive(tmp_path, wire, io.BytesIO())
    assert opened and not Path(opened[-1].name).exists()


def test_delayed_sampler_still_measures_an_acknowledged_block(monkeypatch):
    from contextlib import nullcontext
    from itertools import count
    from types import SimpleNamespace

    clock = count(step=10)
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    probes = []

    def request(verb, length, data):
        assert verb == "probe" and len(data) == length
        probes.append(length)
        return length

    assert routes.measure(lambda _: nullcontext(SimpleNamespace(request=request)), "direct", 1, 5) > 0
    assert len(probes) == 2  # Warmup and at least one timed block.


def test_wire_root_bytes_independent_of_controller():
    from pathlib import PureWindowsPath
    from dot_bridge.compute_clone_wire import program

    assert program({}, root=PureWindowsPath("/")) == program({})


def test_probe_cut_and_safe_diagnosis(tmp_path, monkeypatch):
    source = tmp_path / "archive"
    source.write_bytes(b"data")
    monkeypatch.setattr(routes.time, "sleep", lambda _: None)
    bad = [sys.executable, "-c", "import sys;print('token private: Connection refused',file=sys.stderr)"]
    with pytest.raises(routes.TransportError, match="relay.*probe.*Connection refused") as why:
        routes.transfer(source, {"relay": bad}, streams=(1,))
    assert "private" not in str(why.value)


def test_probe_falls_back_to_individual_relay_when_pool_fails(tmp_path, monkeypatch):
    source = tmp_path / "payload"
    source.write_bytes(b"resume on an available pair")
    sink = tmp_path / "sink"
    sink.mkdir(mode=0o700)
    closed = [sys.executable, "-IS", "-c", "pass"]
    ready = [sys.executable, "-IB", routes.__file__, "receive", str(sink)]
    roads = {"relay": closed, "relay-1": closed, "relay-2": closed, "relay-3": ready}
    monkeypatch.setattr(routes.time, "sleep", lambda _: None)
    receipt = routes.transfer(source, roads, streams=(1,), sample_seconds=0.001)
    assert (sink / receipt["sha256"] / "archive").read_bytes() == source.read_bytes()
