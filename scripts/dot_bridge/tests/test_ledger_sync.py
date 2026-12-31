# SPDX-License-Identifier: 0BSD
import errno
import json
import os
import subprocess
import sys

from dot_bridge import cli, status
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.profiles import ProfileContext


def test_ledger_sync_warning(tmp_path, monkeypatch, caplog):
    tmp_path = tmp_path / "profile & work"
    tmp_path.mkdir()
    ledger = AnalyticsLedger(tmp_path)
    peer = AnalyticsLedger(tmp_path)

    def record(writer):
        return writer.record_turn(profile="default", plane="worker", status="completed")

    record(peer)
    sync = os.fsync
    cause = errno.ENOSPC

    def failing(fd):
        if os.path.samestat(os.fstat(fd), ledger.ledger_path.stat()):
            raise OSError(cause, "private error detail")
        sync(fd)

    monkeypatch.setattr(os, "fsync", failing)
    for writer in (ledger, peer, ledger):
        assert record(writer)["status"] == "completed"
    warnings = [r for r in caplog.messages if "fsync" in r]
    assert len(warnings) == 1 and "ENOSPC" in warnings[0]
    screen = status.status_screen(tmp_path)
    finding = screen["ledger_sync"]
    cold = subprocess.check_output(
        [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path), "status", "--json"], text=True
    )
    assert json.loads(cold)["ledger_sync"] == finding
    assert warnings[0] == finding["message"]
    assert "Free space" in status.status_text(screen)
    assert ledger.summarize()["ledger_sync"] == finding
    args = cli._build_parser().parse_args(["doctor", "--json"])
    from types import SimpleNamespace
    from dot_bridge import doctor as diagnostics

    monkeypatch.setattr(diagnostics, "sys", SimpleNamespace(platform="win32"))
    doctor = cli._run_doctor(args, ProfileContext("default", tmp_path, "test"))
    assert doctor["ledger_sync"] == finding
    assert doctor["advisories"].count(finding["message"]) == 1
    assert doctor["advisories"].count(diagnostics.ssh_path_advisory(tmp_path)) == 1

    cause = errno.EIO
    record(peer)
    assert status.status_screen(tmp_path)["ledger_sync"]["cause"] == "EIO"
    monkeypatch.setattr(os, "fsync", sync)
    record(ledger)
    assert "ledger_sync" not in status.status_screen(tmp_path)
    monkeypatch.setattr(os, "fsync", failing)
    record(ledger)
    assert status.status_screen(tmp_path)["ledger_sync"]["cause"] == "EIO"
    assert len([r for r in caplog.messages if "fsync" in r]) == 2
    assert "private error detail" not in caplog.text
    assert len(ledger.ledger_path.read_bytes().splitlines()) == 7


def test_existing_data_at_warning_path_survives_an_append(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    occupied = ledger.state_dir / "analytics.jsonl.fsync"
    occupied.write_bytes(b"keep")
    ledger.record_turn(profile="default", plane="room", status="completed")
    assert occupied.read_bytes() == b"keep"
    assert "ledger_sync" not in ledger.summarize()


def test_sync_warning_preserves_legacy_directory_and_creates_private_markers(tmp_path, monkeypatch):
    import stat
    import pytest
    from dot_bridge import ledger_sync

    if os.name != "posix":
        pytest.skip("POSIX permission bits")
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir(mode=0o755)
    ledger.state_dir.chmod(0o755)
    sync = os.fsync

    def full(fd):
        if ledger.ledger_path.exists() and os.path.samestat(os.fstat(fd), ledger.ledger_path.stat()):
            raise OSError(errno.ENOSPC, "full")
        sync(fd)

    monkeypatch.setattr(os, "fsync", full)
    ledger.record_turn(profile="default", plane="room", status="completed")
    assert stat.S_IMODE(ledger.state_dir.stat().st_mode) == 0o755
    for name in (ledger_sync.ACTIVE, ledger_sync.PREFIX + "ENOSPC"):
        assert stat.S_IMODE((ledger.state_dir / name).stat().st_mode) == 0o600
