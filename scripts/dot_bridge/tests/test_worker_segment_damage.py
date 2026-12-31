# SPDX-License-Identifier: 0BSD
"""Check indexed counts against replay when retained segments change."""

import time

from dot_bridge import dot_limits, placement
from dot_bridge.analytics import AnalyticsLedger
from test_placement_history import row


def test_growing_retained_segment_with_a_repaired_prefix(tmp_path, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    first, boundary, new = row(now - 3, 10), row(now - 2, 20), row(now - 1, 40)
    path.write_bytes(first + boundary)
    assert placement.worker_usage(tmp_path)["tokens"] == 30
    path.write_bytes(row(now - 3, 11) + boundary + new)
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)


def test_complete_object_at_eof_matches_replay_through_repair(tmp_path, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    for path in (ledger.ledger_path, ledger.state_dir / "analytics.000000000001.jsonl"):
        complete = row(now - 10, 20).rstrip(b"\n")
        path.write_bytes(complete)
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        with path.open("ab") as stream:
            stream.write(b"broken\n" + row(now - 5, 10))
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        path.write_bytes(complete)
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        with path.open("ab") as stream:
            stream.write(b"\n" + row(now - 5, 10))
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        path.unlink()


def test_segment_repaired_during_a_cold_scan_matches_a_complete_snapshot(tmp_path, monkeypatch):
    from dot_bridge.placement_history import LedgerIndex

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    boundary = row(now - 2, 20)
    path.write_bytes(row(now - 3, 10) + boundary)
    manifest = LedgerIndex._manifest
    repaired = False

    def change_after_listing(index):
        nonlocal repaired
        files = manifest(index)
        if not repaired:
            repaired = True
            path.write_bytes(row(now - 3, 11) + boundary + row(now - 1, 40))
        return files

    monkeypatch.setattr(LedgerIndex, "_manifest", change_after_listing)
    # The complete snapshots have 30 and 71 tokens. Neither has 31.
    assert dot_limits.repeated_estimate(tmp_path)["tokens"] in (30, 71)
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)


def test_report_cutoff_preserves_repaired_refusal_samples(tmp_path, monkeypatch):
    import os
    from datetime import UTC, datetime
    from types import SimpleNamespace

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    segment = ledger.state_dir / "analytics.000000000001.jsonl"
    old = now - 9 * 86400
    hit = row(old + 1, 0, status="refused", error_code=dot_limits.WORKER)
    segment.write_bytes(row(old, 20) + hit)
    ledger.ledger_path.write_bytes(row(now - 5, 8))
    ledger.read_records()
    since = datetime.fromtimestamp(now - 86400, UTC).isoformat()
    assert [r["total_tokens"] for r in ledger.read_records(since=since)] == [8]

    # Some filesystems cannot identify the retained file. Its last row can
    # survive an in-place correction along with its size and write time.
    stamp = segment.stat()
    fstat = os.fstat

    def without_identity(fd):
        info = fstat(fd)
        if (info.st_dev, info.st_ino) == (stamp.st_dev, stamp.st_ino):
            return SimpleNamespace(
                st_dev=info.st_dev, st_ino=0, st_size=info.st_size, st_mtime_ns=info.st_mtime_ns, st_ctime_ns=0
            )
        return info

    monkeypatch.setattr(os, "fstat", without_identity)
    assert placement.worker_usage(tmp_path)["tokens_at_refusals"] == [20]
    segment.write_bytes(row(old, 30) + hit)
    os.utime(segment, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert [r["total_tokens"] for r in ledger.read_records(since=since)] == [8]
    usage = placement.worker_usage(tmp_path)
    assert usage["tokens_at_refusals"] == [30]
    assert usage == dot_limits.snapshot(tmp_path)["worker_usage"] == dot_limits.worker_estimate(tmp_path)


def test_retained_middle_row_repaired_in_one_clock_tick(tmp_path, monkeypatch):
    import os
    from dot_bridge import analytics

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    segment = ledger.state_dir / "analytics.000000000001.jsonl"
    first, last = row(now - 3, 10), row(now - 1, 40)
    segment.write_bytes(first + row(now - 2, 20) + last)
    stamp = segment.stat()
    tick = time.time_ns()
    metadata = analytics.ledger_metadata
    monkeypatch.setattr(analytics, "ledger_metadata", lambda f: (*metadata(f)[:4], tick))
    monkeypatch.setattr(time, "time_ns", lambda: tick)
    assert placement.worker_usage(tmp_path)["tokens"] == 70
    segment.write_bytes(first + row(now - 2, 30) + last)
    os.utime(segment, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    monkeypatch.setattr(time, "time_ns", lambda: tick + 86400 * 10**9)
    assert placement.worker_usage(tmp_path)["tokens"] == 80


def test_correction_during_a_capped_scan_is_seen_on_the_next_read(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace

    from dot_bridge import analytics, codex_limits, placement_history

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    now = time.time()
    prefix = row(now - 3, 10, padding="x" * 262144)
    old = row(now - 2, 20, plane="subagent")
    path.write_bytes(prefix + old + row(now - 1, 40, plane="subagent"))
    stamp = path.stat()
    tick = time.time_ns()
    metadata = analytics.ledger_metadata
    monkeypatch.setattr(analytics, "ledger_metadata", lambda f: (*metadata(f)[:4], tick))
    monkeypatch.setattr(time, "time_ns", lambda: tick)
    record = placement_history._record

    def repair(file, pos, raw):
        if raw == old:
            with path.open("r+b") as writer:
                writer.seek(len(prefix))
                writer.write(row(now - 2, 30, plane="subagent"))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return record(file, pos, raw)

    monkeypatch.setattr(placement_history, "_record", repair)
    reader = placement.Observations()
    member = SimpleNamespace(profile=SimpleNamespace(codex_home=tmp_path))
    assert reader.read(member, codex_limits, "model", None)[1] in ([20, 40], [30, 40])
    assert reader.read(member, codex_limits, "model", None)[1] == [30, 40]


def test_shrinking_closed_segment_ends_the_scan_and_counts_the_remaining_rows(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import placement_history

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    segment = ledger.state_dir / "analytics.000000000001.jsonl"
    now = time.time()
    first = row(now - 2, 10)
    segment.write_bytes(first + row(now - 1, 20))
    scan = placement_history.LedgerIndex._scan

    def interrupted(index, stream, *args, **kwargs):
        segment.write_bytes(first)
        reader = Mock(wraps=stream)
        ended = False

        def readline(size):
            nonlocal ended
            assert not ended, "the scanner read past EOF again"
            line = stream.readline(size)
            ended = not line
            return line

        reader.readline.side_effect = readline
        return scan(index, reader, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(placement_history.LedgerIndex, "_scan", interrupted)
        assert dot_limits.repeated_estimate(tmp_path)["tokens"] == 10
    assert placement.worker_usage(tmp_path)["tokens"] == 10


def test_ordinary_turns_read_zero_bytes_of_a_verified_closed_segment(tmp_path, monkeypatch):
    import os
    from contextlib import contextmanager
    from pathlib import Path
    from unittest.mock import Mock
    from dot_bridge import analytics

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    segment = ledger.state_dir / "analytics.000000000001.jsonl"
    now = time.time()
    segment.write_bytes(b"".join(row(now - 600 + n, 1, padding="x" * 65536) for n in range(512)))
    ledger.ledger_path.touch()
    assert placement.worker_usage(tmp_path)["tokens"] == 512
    opened = Path.open
    operations = []

    @contextmanager
    def metadata_only(path):
        with opened(path, "rb") as stream:

            class Handle:
                fileno = stream.fileno
                underlying = stream

                def __getattr__(self, name):
                    operations.append(name)
                    raise AssertionError(f"Unexpected segment operation: {name}")

            yield Handle()

    def track(path, *args, **kwargs):
        if path == segment and args == ("rb",):
            return metadata_only(path)
        return opened(path, *args, **kwargs)

    # Allow only the digest helper to access the bytes after an NTFS change-time update.
    segment_digest = analytics.segment_digest
    digest = Mock(side_effect=lambda handle, skip: segment_digest(handle.underlying, skip))
    monkeypatch.setattr(analytics, "segment_digest", digest)
    monkeypatch.setattr(Path, "open", track)
    for n in range(12):
        ledger.record_turn(
            profile="default",
            plane="worker",
            status="completed",
            response_id=str(n),
            usage={"total_tokens": 1},
            quota_log=lambda _: None,
        )
    assert placement.worker_usage(tmp_path)["tokens"] == 524
    assert digest.call_count <= (2 if os.name == "nt" else 0)
    assert operations == []


def test_change_time_alone_rechecks_closed_bytes_once(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import analytics, placement_history

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    segment = ledger.state_dir / "analytics.000000000001.jsonl"
    now = time.time()
    original = row(now - 2, 10) + row(now - 1, 20)
    segment.write_bytes(original)
    metadata = analytics.ledger_metadata
    with segment.open("rb") as stream:
        identity = metadata(stream)[:4]
    change = time.time_ns() - 10_000_000_000

    def observed(stream):
        if metadata(stream)[:2] == identity[:2]:
            return (*identity, change)
        return metadata(stream)

    monkeypatch.setattr(analytics, "ledger_metadata", observed)
    assert placement.worker_usage(tmp_path)["tokens"] == 30
    digest = Mock(wraps=analytics.segment_digest)
    parse = Mock(wraps=placement_history._record)
    monkeypatch.setattr(analytics, "segment_digest", digest)
    monkeypatch.setattr(placement_history, "_record", parse)
    change += 1
    assert placement.worker_usage(tmp_path)["tokens"] == 30
    digest.assert_called_once()
    parse.assert_not_called()
    digest.reset_mock()
    assert placement.worker_usage(tmp_path)["tokens"] == 30
    digest.assert_not_called()
    parse.assert_not_called()
    segment.write_bytes(row(now - 2, 11) + row(now - 1, 20))
    change += 1
    assert placement.worker_usage(tmp_path)["tokens"] == 31
    digest.assert_called_once()
    assert parse.call_count == 2


def test_read_advances_closed_segment_change_time_without_reparsing(tmp_path, monkeypatch):
    from dot_bridge import analytics, placement_history

    index = placement_history.LedgerIndex(tmp_path)
    index.ledger.state_dir.mkdir()
    segment = index.ledger.state_dir / "analytics.000000000001.jsonl"
    segment.write_bytes(row(time.time(), 10))
    index.ledger.ledger_path.touch()
    change = time.time_ns() - 10_000_000_000
    metadata = analytics.ledger_metadata

    def observed(handle):
        meta = metadata(handle)
        return (*meta[:4], change) if handle.name == str(segment) else meta

    digests = []
    digest = analytics.segment_digest

    def read_digest(handle, skip):
        nonlocal change
        result = digest(handle, skip)
        if not digests:
            change += 1
        digests.append(change)
        return result

    parsed = []
    record = placement_history._record

    def read_row(file, pos, raw):
        nonlocal change
        change += 1
        parsed.append(pos)
        return record(file, pos, raw)

    monkeypatch.setattr(analytics, "ledger_metadata", observed)
    monkeypatch.setattr(analytics, "segment_digest", read_digest)
    monkeypatch.setattr(placement_history, "_record", read_row)
    index.refresh(False)
    assert index.cursors[segment].metadata[4] == change
    for _ in range(12):
        index.refresh(False)
    assert parsed == [0]
    assert len(digests) == 2
