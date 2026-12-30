# SPDX-License-Identifier: 0BSD
"""Count loopback TCP accepts and timer CPU during one simulated hour with twenty admitted leases."""

import contextlib
import hashlib
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = "exit 0"


class Service(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def respond(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if "computers" in self.path:
            self.respond({"items": []})
        else:
            self.respond({"items": [dict(id="sample", is_primary=True)]})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["content-length"])))
        req = payload["request"]
        name = payload["method"].rsplit("/", 1)[-1]
        if name == "ReadEnvironmentStatuses":
            self.respond(dict(data=dict(values=[dict(status="connected", observations=dict(phase="running"))])))
        elif name == "ReadOnboardingDraft":
            draft = req["draft_id"]
            self.respond(
                dict(
                    config=dict(
                        is_owner=True,
                        id=req["environment_config_id"],
                        environment_id=draft.replace("draft-", "machine-"),
                        draft=dict(id=draft, revision="1"),
                    )
                )
            )
        elif name == "ReadEnvironmentSpec":
            self.respond(dict(spec=dict(install_script=SCRIPT, lease_expires_at=dict(seconds=self.server.grant))))
        else:
            self.send_error(400)


class Counter(ThreadingHTTPServer):
    count = 0

    def get_request(self):
        pair = super().get_request()
        self.count += 1
        return pair


def server():
    with Counter(("127.0.0.1", 0), Service) as http:
        http.grant = int(sys.argv[1])
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        print(http.server_port, flush=True)
        sys.stdin.buffer.read(1)
        http.shutdown()
        thread.join()
        print(http.count, flush=True)


def measure(seconds=3600):
    import pytest
    from conftest import write_auth_json
    from test_compute_draft import HANDLE, CONFIG_SERVICE, lease
    from test_compute_routes import admitted_row
    from dot_bridge import cloud_worker_env, compute_maintenance as maintenance
    from dot_bridge.asb import AsbClient
    from dot_bridge.auth import AuthManager
    from dot_bridge.backend import DotsBackendClient
    from dot_bridge.env_access import Environments
    from speed_compute import leases
    from speed_workloads import child

    home = Path(os.environ["CODEX_HOME"])
    now = int(time.time())
    grant = now + 21600
    with pytest.MonkeyPatch.context() as mp, child([sys.executable, "-P", Path(__file__), str(grant)]) as proc:
        port = int(proc.stdout.readline())
        url = f"http://127.0.0.1:{port}"
        fixture = lease.__wrapped__(home, mp)
        row = admitted_row(fixture, clock=now, grant=grant)
        row["compute"]["publication"]["recipe"] = hashlib.sha256(SCRIPT.encode()).hexdigest()
        handles = leases(fixture.m, row, HANDLE)
        # The captured reservations stand in for the allocating service.
        mp.setattr(
            Environments,
            "_reservation",
            lambda self, rec: SimpleNamespace(
                holder=lambda: rec["compute"]["reservation"], released=lambda *a: False, mutex=contextlib.nullcontext()
            ),
        )
        mp.setattr(cloud_worker_env, "ConfigService", CONFIG_SERVICE)
        mp.setattr(maintenance, "_in_timer", True)
        write_auth_json(home, account_id="account", user_id="principal", refresh_token=None)
        auth = AuthManager(home)
        with DotsBackendClient(auth, base_url=url) as backend, AsbClient(auth, asb_url=url) as asb:
            visits = maintenance.Visits(lambda: Environments(home, backend, asb))
            if set(visits.leases()) != set(handles):
                raise ValueError("Timer did not see twenty leases")
            # Advance the transport's idle expiry and the scheduler together. Keep real time moving within a pass.
            mono = time.monotonic
            origin = mono()
            offset = 0

            def virtual_time():
                return mono() - origin + offset

            start = time.process_time()
            with (
                patch.object(time, "time", lambda: now + virtual_time()),
                patch.object(time, "monotonic", lambda: origin + virtual_time()),
            ):
                for elapsed in range(0, seconds, maintenance.PASS_S):
                    offset = elapsed - (mono() - origin)
                    if not visits.look():
                        raise ValueError("Timer stopped early")
                    for task in [*visits.threads.values(), *visits.renewals.values()]:
                        task.join(60)
                        if task.is_alive():
                            raise TimeoutError("Timer visit still running")
                    if visits.failures:
                        raise ValueError("Timer visit failed")
            cpu = time.process_time() - start
        proc.stdin.write(b"x")
        proc.stdin.flush()
        connections = int(proc.stdout.readline())
        if connections <= 0 or len(visits.started) != 20:
            raise ValueError("Incomplete timer workload")
    return {"timer CPU s/hour": cpu, "timer connections/hour": connections}


if __name__ == "__main__":
    server()
