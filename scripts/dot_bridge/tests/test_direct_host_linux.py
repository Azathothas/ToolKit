"""The shipped lease daemon under a PID 1 that never reaps: sessions leave no zombies, TCP forwards work."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dot_bridge import compute_session as session
from dot_bridge.cloud_worker_env import SOURCE_DIR
from dot_bridge.compute_host import PROCESSES

LAB = Path(__file__).parent / "fixtures/direct_host_lab.py"
SESSIONS = int(os.environ.get("DOT_BRIDGE_TEST_SESSIONS", "200"))


@pytest.fixture(scope="module")
def seen(tmp_path_factory):
    if not sys.platform.startswith("linux") or not Path("/usr/sbin/sshd").is_file():
        pytest.skip("Needs Linux with an OpenSSH server.")
    init = ["unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--mount-proc"]
    login = ["unshare", "--user", "--map-user=1000", "--map-group=1000"]
    if subprocess.run([*init, *login, "true"]).returncode:
        pytest.skip("Needs nested unprivileged user namespaces with their own /proc.")
    folder = tmp_path_factory.mktemp("lab")
    for name in ("lease-sshd.py", "lease-sshd.conf"):
        shutil.copy(SOURCE_DIR / name, folder)
    (folder / "processes.py").write_text(PROCESSES)
    (folder / "identity.py").write_text(session.GUEST_IDENTITY)
    (folder / "end_relay.py").write_text(session.END_RELAY)
    # The system Python, as on a lease.
    argv = ["/usr/bin/python3", "-IB", str(LAB), str(folder), str(SESSIONS)]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60 + SESSIONS)
    assert done.returncode == 0, done.stdout + done.stderr
    print(done.stdout)
    return json.loads(done.stdout.splitlines()[-1])


def test_sessions_and_detached_jobs_leave_no_zombies(seen):
    assert not seen["failures"]
    assert seen["after"]["zombies"] <= 5 and seen["after"]["count"] <= seen["before"]["count"] + 5, seen


def test_a_users_pkill_does_not_end_the_reaping_and_status_sees_when_it_ends(seen):
    # The lab sent SIGTERM to the reaper before the sessions above.
    assert seen["reaper_name"] == "dbr-reaper"
    assert (seen["reaped"], seen["reaped_after_kill"]) == (True, False)


def test_the_reaper_outlives_the_daemon_only_for_running_jobs(seen):
    assert seen["reaper"] == {"pid1": False, "with_job": True, "after_job": False}


def test_the_server_of_a_restarted_machine_comes_back_with_its_key_port_and_reaper(seen):
    assert seen["again"] == {"same": True, "login": "agent", "parent": "dbr-reaper"}


def test_a_dead_server_is_told_from_another_machine_and_comes_back(seen):
    ended, running = seen["ended"], seen["running"]
    stored = {"ssh": {k: running[k] for k in ("pid", "birth", "port")}, "workspace_id": "ab" * 16}
    for state in (ended, running):
        state["workspace"] = "ab" * 16  # the lab has no /workspace of its own
    assert session.listener_ended(stored, ended) and not session.listener_ended(stored, running)
    assert all(ended[k] == running[k] for k in ("boot_id", "host_fingerprint", "port")), (ended, running)
    assert running["daemon"] and running["lease_listening"] and running["pid"] != ended["pid"]
    assert seen["relays"] == {"ours": False, "other": True, "code": 0}


def test_local_and_remote_tcp_forwards_work_and_agent_forwarding_does_not(seen):
    assert (seen["-L"], seen["-R"], seen["agent"]) == ("forwarded", "forwarded", "none")
