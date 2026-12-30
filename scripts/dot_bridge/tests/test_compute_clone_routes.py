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
