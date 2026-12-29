"""Hand a real profile lock and journal between the two released timers and this checkout."""

import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row
from dot_bridge import compute_maintenance


@pytest.fixture(scope="module", params=["0.2.0", "0.2.1"])
def released(request, tmp_path_factory):
    ref = f"dot-bridge-v{request.param}:scripts/dot_bridge/src"
    project = Path(__file__).resolve().parents[3]
    if subprocess.run(["git", "cat-file", "-e", ref], cwd=project, capture_output=True).returncode:
        pytest.skip(f"Local {request.param} tag unavailable")
    source = subprocess.run(["git", "archive", ref, "dot_bridge"], cwd=project, capture_output=True, check=True)
    path = tmp_path_factory.mktemp("released")
    with tarfile.open(fileobj=io.BytesIO(source.stdout)) as tree:
        tree.extractall(path, filter="data")
    return path


ATTEMPT = """
import json, os, sys
from pathlib import Path
from types import SimpleNamespace
source, home, worker, clock, cut = sys.argv[1:]
sys.path.insert(0, source)
from dot_bridge import compute_lifecycle as life, compute_admission, compute_maintenance
from dot_bridge.env_access import Environments
assert Path(life.__file__).resolve().is_relative_to(Path(source).resolve())
home = Path(home)
service = home / "grant.json"
def resume(method, request, **kwargs):
    assert method.endswith("/ResumeManagedEnvironment")
    assert request == {"environment_id": "env-id"}
    grant, calls = json.loads(service.read_bytes())
    service.write_text(json.dumps([grant + 21600, calls + 1]))
    if cut in ("accepted", "full"):
        os._exit(91)
    return {}
manager = Environments(home, None, SimpleNamespace(unary=resume))
life.local = compute_admission.local = lambda *args: None
life.proof = lambda *args, **kw: None
life.grant_deadline = lambda *args: json.loads(service.read_bytes())[0]
save = manager._store
def store(worker, row):
    if cut == "full":
        import errno
        raise OSError(errno.ENOSPC, "full")
    save(worker, row)
    receipt = row["compute"]["renewal"]
    if cut == "intent" or cut == "verified" and "verified_grant" in receipt:
        os._exit(91)
manager._store = store
with compute_maintenance.timer_lock(home):
    print("locked", flush=True)
    assert sys.stdin.readline().strip() == "go"
    life.renew(manager, worker, float(clock), 3600)
"""


@pytest.mark.parametrize("first_old", [False, True])
@pytest.mark.parametrize("cut", ["intent", "accepted", "verified"])
def test_timer_handover_after_caller_dies(lease, released, first_old, cut):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import compute_lifecycle

    now = 1800000000
    grant = now + 1200
    row = admitted_row(lease, clock=now - 3600, grant=grant, ttl_seconds=12 * 3600)
    row["compute"]["service_allocated_at"] = row["create_at"]
    row["create_at"] -= 16 * 3600
    lease.m._store(HANDLE, row)
    home = lease.m.home
    (home / "grant.json").write_text(json.dumps([grant, 0]))
    current = Path(compute_lifecycle.__file__).parents[1]
    versions = (released, current) if first_old else (current, released)
    for source, clock, border, code in zip(versions, (now, now + 180), (cut, "recover"), (91, 0), strict=True):
        argv = [sys.executable, "-IB", "-c", ATTEMPT, str(source), str(home), HANDLE, str(clock), border]
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            with ThreadPoolExecutor(1) as reader:
                try:
                    assert reader.submit(proc.stdout.readline).result(timeout=20).strip() == "locked"
                    assert compute_maintenance.alive(home)
                    if cut == "intent" and border == cut:
                        peer = versions[1]
                        probe = (
                            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                            "from dot_bridge.compute_maintenance import alive; assert alive(Path(sys.argv[2]))"
                        )
                        subprocess.run(
                            [sys.executable, "-IB", "-c", probe, str(peer), str(home)], timeout=20, check=True
                        )
                    proc.communicate("go\n", timeout=20)
                    assert proc.returncode == code
                finally:
                    if proc.poll() is None:
                        proc.kill()
    assert json.loads((home / "grant.json").read_bytes()) == [grant + 21600, 1]
    assert lease.m.record(HANDLE)["compute"]["grant"] == grant + 21600


def test_released_timer_reconciles_a_current_emergency_dispatch(lease, released):  # noqa: F811
    from dot_bridge import compute_lifecycle

    now = 1800000000
    grant = now + 90
    admitted_row(lease, clock=now - 3600, grant=grant, ttl_seconds=12 * 3600)
    home = lease.m.home
    ledger = home / "grant.json"
    ledger.write_text(json.dumps([grant, 0]))
    current = Path(compute_lifecycle.__file__).parents[1]
    for source, clock, cut, expected in [(current, now, "full", 91), (released, now + 5, "recover", 0)]:
        argv = [sys.executable, "-IB", "-c", ATTEMPT, str(source), str(home), HANDLE, str(clock), cut]
        done = subprocess.run(argv, input="go\n", text=True, capture_output=True, timeout=20)
        assert done.returncode == expected, done.stderr
    assert json.loads(ledger.read_text()) == [grant + 21600, 1]
    assert lease.m.record(HANDLE)["compute"]["grant"] == grant + 21600


def test_timer_can_prepare_an_old_journal_without_changing_its_last_receipt(lease):  # noqa: F811
    row = admitted_row(lease, clock=1800000000)
    previous = dict(observed_grant=row["compute"]["grant"], dispatched=False, attempt_at=1800000001)
    row["compute"]["renewal"] = previous
    # Exactly a map a released writer can leave. An unrelated damaged sibling
    # must not interfere with the due grant or be rewritten as a lease.
    lease.m._save({HANDLE: row, "unrelated": ["malformed"]})
    compute_maintenance.prepare_handover(lease.m)
    stored = json.loads(lease.m.path.read_bytes())
    prepared = stored[HANDLE]["compute"]["renewal"]
    assert prepared["dispatched"] and "verified_grant" not in prepared and "attempt_at" not in prepared
    assert stored["unrelated"] == ["malformed"]
    assert lease.m.record(HANDLE)["compute"]["renewal"] == previous
    before = lease.m.path.stat().st_mtime_ns
    compute_maintenance.prepare_handover(lease.m)
    assert lease.m.path.stat().st_mtime_ns == before


def test_rearming_a_grant_read_by_a_released_timer_keeps_the_original_receipt(lease):  # noqa: F811
    row = admitted_row(lease, clock=1800000000)
    previous = {"attempt_at": 1800000001, "observed_grant": 1800003600, "verified_grant": row["compute"]["grant"]}
    row["compute"]["renewal"] = previous
    lease.m._store(HANDLE, row)
    raw = json.loads(lease.m.path.read_bytes())
    raw[HANDLE]["compute"]["grant"] += 3600
    lease.m._save(raw)
    compute_maintenance.prepare_handover(lease.m)
    assert lease.m.record(HANDLE)["compute"]["renewal"] == previous


def test_old_timer_honors_the_quiet_deadline(lease, released):  # noqa: F811
    now = 1800000000
    grant = now + 90
    admitted_row(lease, clock=now - 7200, grant=grant, ttl_seconds=3600, keep={"off": True}, quiet_until=now + 21600)
    home = lease.m.home
    ledger = home / "grant.json"
    ledger.write_text(json.dumps([grant, 0]))
    argv = [sys.executable, "-IB", "-c", ATTEMPT, str(released), str(home), HANDLE, str(now), "recover"]
    done = subprocess.run(argv, input="go\n", text=True, capture_output=True, timeout=20)
    assert done.returncode == 0, done.stderr
    assert json.loads(ledger.read_text())[1] == 1
    assert lease.m.record(HANDLE)["compute"]["keep"] == {"off": True}


def test_first_timer_pass_repairs_an_existing_service_allocation_for_older_readers(lease):  # noqa: F811
    now = 1800000000
    row = admitted_row(lease, clock=now - 3600)
    row["compute"]["service_allocated_at"] = row["create_at"]
    row["create_at"] -= 8 * 3600
    lease.m._save({HANDLE: row})
    compute_maintenance.prepare_handover(lease.m)
    prepared = json.loads(lease.m.path.read_bytes())[HANDLE]
    assert prepared["create_at"] == now - 3600


def test_timer_preparation_leaves_foreign_schema_bytes_untouched(lease):  # noqa: F811
    row = admitted_row(lease, clock=1800000000)
    row["compute"].update(schema=1, service_allocated_at=row["create_at"] + 28800)
    lease.m._save({HANDLE: row})
    original = lease.m.path.read_bytes()
    compute_maintenance.prepare_handover(lease.m)
    assert lease.m.path.read_bytes() == original
