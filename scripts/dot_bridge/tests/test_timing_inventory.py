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
        try:
            value = float(seconds)
        except ValueError:
            value = seconds
        baseline.append(Row(path, int(number), scope, subject, value))
    rows = list(inventory())
    added = changes(rows, baseline)
    assert not added, "\n" + "\n".join(f"{r.path}:{r.line} {r.scope}: {r.subject} ({r.seconds}s)" for r in added)
    assert not changes(baseline, rows), "Remove obsolete entries from timing_inventory.tsv"


def test_inventory_follows_helpers_and_deadline_expressions():
    source = """
from time import sleep as pause
def connect(peer, seconds):
    pass
@pytest.mark.parametrize("port, timeout_ms", [(1234, 250)])
def test_login(monkeypatch, delay, timeout_ms):
    scale: int = 10
    connect(peer, 5 / scale)
    stop = time.monotonic() + 2
    os.environ['LOGIN_WAIT_S'] = '1'
    launch(['--connect-timeout', '0.25'])
    pause(delay)
    launch([python, '-c', 'import time; time.sleep(.1)'])
"""
    sites = {(row.subject, row.seconds) for row in findings("test_login.py", source)}
    assert sites == {
        ("parametrize(timeout_ms)", 0.25),
        ("connect(seconds)", 0.5),
        ("time.monotonic() + offset", 2),
        ("LOGIN_WAIT_S", 1),
        ("--connect-timeout", 0.25),
        ("time.sleep", "delay"),
        ("embedded time.sleep", 0.1),
    }


def test_imported_constructor_and_function_resolve_positional_seconds(tmp_path):
    lib = tmp_path / "helpers.py"
    lib.write_text("class Budget:\n    def __init__(self, timeout, cancel): pass\ndef fetch(port, timeout_ms): pass\n")
    source = """
import helpers as h
from helpers import Budget as Window
def test_read():
    Window(.2, None)
    h.fetch(1, 500)
    h.fetch(1, 3500)
"""
    sites = list(findings("test_client.py", source, root=tmp_path))
    assert [(site.subject, site.seconds) for site in sites] == [("Window(timeout)", 0.2), ("h.fetch(timeout_ms)", 0.5)]


def test_sleep_in_a_shell_standin_is_a_timing_site():
    source = """
def test_service():
    spawn(['sh', '-c', 'echo ready; sleep 0.8; echo done'])
    spawn(['sleep', '5'])
"""
    rows = findings("test_service.py", source)
    assert [(site.subject, site.seconds) for site in rows] == [("shell sleep", 0.8), ("shell sleep", 5)]


def test_duration_compared_in_milliseconds_reports_seconds():
    source = """
from time import perf_counter_ns as tick
def test_response():
    began = tick()
    measurement = (tick() - began) / 1_000_000
    assert measurement < 2500
    assert 5000 > measurement
"""
    rows = findings("test_response.py", source)
    assert [(site.subject, site.seconds) for site in rows] == [("measurement", 2.5)]


def test_saved_sleep_and_generated_sleep_are_visible():
    source = """
saved_sleep = time.sleep
def test_peer(delay):
    saved_sleep(delay)
    launch("import time, sys; time.sleep(float(sys.argv[1]))")
"""
    rows = findings("test_peer.py", source)
    assert [(site.subject, site.seconds) for site in rows] == [
        ("time.sleep", "delay"),
        ("embedded time.sleep", "computed"),
    ]


def test_inventory_names_replaced_sleeps_and_deadlines_from_saved_timestamps():
    source = """
def test_setup(monkeypatch):
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    monkeypatch.setattr('worker.poll.sleep', move_clock)
    start = time.monotonic()
    ready_by = start + 0.25
"""
    rows = findings("test_setup.py", source)
    assert [(r.subject, r.seconds) for r in rows] == [
        ("worker.time.sleep", 0),
        ("worker.poll.sleep", "replacement"),
        ("start + offset", 0.25),
    ]
