"""Keep new short waits visible during review."""

from pathlib import Path

from timing_inventory import findings


def test_inventory_recognises_short_waits():
    sample = """
def test_stream(monkeypatch, done):
    limit = 0.5
    monkeypatch.setattr(server, 'WAIT_S', limit)
    monkeypatch.setenv('READ_TIMEOUT', '2')
    done.wait(timeout=1)
    time.sleep(4)
    assert time.monotonic() - start < 4.5
    done.wait(timeout=3)
    assert time.monotonic() - start < 5
"""
    rows = list(findings(Path("test_sample.py"), sample))
    assert [(row.scope, row.subject, row.seconds) for row in rows] == [
        ("test_stream", "WAIT_S", 0.5),
        ("test_stream", "READ_TIMEOUT", 2),
        ("test_stream", "done.wait(timeout)", 1),
        ("test_stream", "time.sleep", 4),
        ("test_stream", "time.monotonic() - start", 4.5),
    ]
