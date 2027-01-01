# SPDX-License-Identifier: 0BSD
"""After an update the programs of 0.2.4 that were open go on for hours, on the same records. Their Python starts the
selected release for each login proxy, so both versions answer one login. The released code runs here, no copy of it."""

import json
import os
import subprocess
import sys
import time

import history
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_host_login import host  # noqa: F401
from test_compute_routes import admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle, compute_session
from dot_bridge.errors import BridgeError

START = """
import json, sys, time
from pathlib import Path
from dot_bridge import compute_admission as admission, compute_draft, compute_lifecycle, __version__
from dot_bridge.env_access import Environments
assert __version__ == "0.2.4", __version__
worker = sys.argv[2]
manager = Environments(Path(sys.argv[1]), None, None)
errors = {}
row = manager.records(errors=errors)[worker]
member = row["compute"]
# The account of the sign-in is not the subject here.
admission.local = lambda manager, worker, row: row["compute"]
"""


@pytest.fixture(scope="module")
def released(tmp_path_factory):
    source = history.unpack(tmp_path_factory.mktemp("0.2.4"), "dot-bridge-v0.2.4", "src/dot_bridge") / "src"

    def run(home, code, *words):
        env = {**os.environ, "PYTHONPATH": str(source), "CODEX_HOME": str(home)}
        env[compute_session.TICKET_ENV] = words[0] if words else ""
        argv = [sys.executable, "-c", START + code, str(home), HANDLE, *words]
        done = subprocess.run(argv, env=env, cwd=home, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def test_a_container_login_of_a_running_024_gets_its_proxy(host, released, monkeypatch):  # noqa: F811
    """It checks the login first and then opens it, with one ticket."""
    assert host.login() == (None, 0)
    home = host.manager.home
    token = released(
        home, 'token = admission.issue(member, "host"); manager._store(worker, row); print(json.dumps(token))'
    )
    monkeypatch.setenv(compute_session.TICKET_ENV, token)
    for _ in ("the check", "the login"):
        assert admission.authorize(host.manager, HANDLE, purpose="host-proxy")[0] == HANDLE
    row = host.manager.record(HANDLE)
    row["compute"]["tickets"][admission._digest(token)]["expires"] = time.time() - 1
    host.manager._store(HANDLE, row)
    with pytest.raises(BridgeError, match="ticket"):
        admission.authorize(host.manager, HANDLE, purpose="host-proxy")


def new_record(lease, **fields):  # noqa: F811
    """A lease as this version stores it, with each field that 0.2.4 does not know."""
    now = time.time()
    row = admitted_row(lease, **fields)
    member = row["compute"]
    member.update(
        alias="dev",
        guest_options={"net": "podnet", "ram_percent": 80, "via": "warp", "fallback": False},
        uml_identity={"name": "g", "machine_id": "1" * 32, "host_key": "k"},
        guest_net="podnet",
        guest_engine="inproc",
        guest_kernel="f" * 64,
        guest_route={"way": "warp", "since": now},
        guest_optional_route={"route": "warp", "birth": "1", "digest": "b" * 64},
        guest_trusts_proxy=False,
        guest_fetch={"at": now, "files": [], "megabytes": 1.0, "seconds": 1.0},
        tls={"state": "whole", "at": now, "issuer": "test"},
        keep={"set_at": now, "until": None, "lead_seconds": 18000},
        host_proof={"wall": now, "mono": time.monotonic(), "binding": "b", "nonce": "n"},
        host_revision=1,
        proof={
            **dict(nonce="n", live=True, wall=now, mono=time.monotonic(), generation=HANDLE),
            **{key: member["ssh"].get(key) for key in ("origin", "host_key", "boot_id")},
            "admission_revision": member.get("admission_revision", 0),
        },
    )
    token = admission.issue(member, "session")
    lease.m._store(HANDLE, row)
    return token


@pytest.mark.parametrize("plain", [False, True])
def test_a_running_024_reads_lists_and_stores_a_record_of_this_version(lease, released, plain):  # noqa: F811
    token = new_record(lease)
    if plain:  # Its login needs no check of a guest, which this fixture has not got.
        row = lease.m.record(HANDLE)
        del row["compute"]["guest_options"]
        lease.m._store(HANDLE, row)
    before = lease.m.record(HANDLE)["compute"]
    told = released(
        lease.m.home,
        """
out = compute_lifecycle.projection(manager.home, worker, row)
told = dict(
    errors=errors,
    other=compute_draft.other_build(row),
    name=out["name"],
    condition=out["condition"],
    kept=out["kept_until"],
    ticket=admission.valid_ticket(member, sys.argv[3])["kind"],
    login=worker if "guest_options" in member else admission.authorize(manager, worker, purpose="proxy")[0],
    standing=admission.standing_proof(member, worker),
)
member["unsaved_attempt"] = 1
manager._store(worker, row)
print(json.dumps(told))
""",
        token,
    )
    assert told == dict(
        errors={},
        other=False,
        name="dev",
        condition="running",
        kept="until turned off",
        ticket="session",
        login=HANDLE,
        standing=True,
    )
    after = lease.m.record(HANDLE)["compute"]
    assert after.pop("unsaved_attempt") == 1 and after == before  # It carries what it does not know.


@pytest.mark.parametrize("left, due", [(20_000, False), (3000, True)])
def test_the_timer_of_a_running_024_still_renews(lease, released, left, due):  # noqa: F811
    """It knows no lead of its own, and renews a kept lease at its fixed time."""
    new_record(lease, grant=time.time() + left)
    code = "print(json.dumps(bool(compute_lifecycle.timer_renewal_due(row, time.time(), 60))))"
    assert released(lease.m.home, code) is due
    if due:
        row = lease.m.record(HANDLE)
        assert compute_lifecycle.timer_renewal_due(row, time.time(), 60, lease.m.home)
