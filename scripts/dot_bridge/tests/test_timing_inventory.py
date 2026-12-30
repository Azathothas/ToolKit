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


def test_new_wait_reports_the_test_and_line():
    from timing_inventory import changes

    source = "def test_new():\n    request(timeout=.25)\n    request(timeout=.25)\n"
    rows = list(findings("test_example.py", source))
    assert changes(rows, [rows[0]._replace(line=99)]) == [rows[1]]


def test_no_new_short_waits():
    from timing_inventory import ROOT, Row, changes, inventory

    baseline = []
    for line in (ROOT / "timing_inventory.tsv").read_text(encoding="utf-8").splitlines():
        path, number, scope, subject, seconds = line.split("\t")
        baseline.append(Row(path, int(number), scope, subject, float(seconds)))
    added = changes(inventory(), baseline)
    assert not added, "\n" + "\n".join(f"{r.path}:{r.line} {r.scope}: {r.subject} ({r.seconds:g}s)" for r in added)
