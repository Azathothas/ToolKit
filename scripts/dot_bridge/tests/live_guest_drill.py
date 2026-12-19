"""Run one paid UML drill on the dedicated compute configuration. Invoke explicitly as a script."""

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime

from dot_bridge.asb import AsbClient
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.cloud_worker_env import ConfigService, build_spec, published_manifest
from dot_bridge.compute_draft import operation, proof
from dot_bridge.env_access import Environments
from dot_bridge.profiles import resolve_profile

CONFIG = "dot-bridge compute"
TREE = """
import hashlib,os,stat
from pathlib import Path
root=Path.home()/".config"
h=hashlib.sha256()
def visit(path):
    info=path.lstat()
    h.update(repr((str(path.relative_to(root)),info.st_mode,info.st_uid,info.st_gid,info.st_size,info.st_mtime_ns)).encode())
    if stat.S_ISLNK(info.st_mode): h.update(os.fsencode(os.readlink(path)))
    elif stat.S_ISREG(info.st_mode):
        with path.open("rb") as f: h.update(hashlib.file_digest(f,"sha256").digest())
    elif stat.S_ISDIR(info.st_mode):
        for child in sorted(path.iterdir()): visit(child)
if os.path.lexists(root): visit(root)
else: h.update(b"absent")
print(h.hexdigest())
"""


def emit(step, **data):
    print(json.dumps(dict(utc=datetime.now(UTC).isoformat(), step=step, **data)), flush=True)


def drill(profile, persistent):
    home = resolve_profile(profile=profile).codex_home
    prefix = [sys.executable, "-IB", "-m", "dot_bridge", "--codex-home", str(home), "--json", "compute"]

    def cli(*args):
        p = subprocess.run([*prefix, *args], capture_output=True, timeout=2400)
        if p.returncode != 0:
            raise RuntimeError("compute " + args[0] + " failed")
        return json.loads(p.stdout)

    auth = AuthManager(home)
    with DotsBackendClient(auth) as backend, AsbClient(auth) as asb:
        svc = ConfigService(asb)
        named = [c for c in svc.list() if c.get("name") == CONFIG]
        if len(named) != 1:
            raise RuntimeError("dedicated configuration is ambiguous or absent")
        cfg = svc.read(named[0]["id"])
        if not published_manifest(asb, home, cfg, build_spec()):
            emit("preflight", configuration=CONFIG, compatible_publication=False, allocated=False)
            return 2
        manager = Environments(home, backend, asb)
        lease = manager.start(
            draft=True,
            compute_config=CONFIG,
            compute_request={
                "ttl_seconds": 7200,
                "route": "auto",
                "outputs": ["outputs"],
                "guest_options": {"persistent": persistent, "net": "podnet", "ram_percent": 80, "size": None},
            },
        )
        handle = lease["worker"]
        original = None

        def tree():
            with operation(manager, handle):
                row = manager.record(handle)
                proof(manager, handle, row, running=True)
                result = manager.service.execute(
                    row["environment_id"], ["python3", "-IB", "-c", TREE], cwd="/workspace"
                )
                if result.get("exit_code") != 0:
                    raise RuntimeError("protected-tree observation failed")
                return result["stdout"].strip()

        try:
            original = tree()
            initial = None
            for action in ("initial", "restart", "reset"):
                if action == "restart":
                    cli("guest-up", handle, "restart")
                if action == "reset":
                    cli("guest-up", handle, "kill")
                    cli("guest-up", handle, "up")
                ready = cli("up", "--resume", handle)
                if ready.get("state") != "ready":
                    raise RuntimeError("admission did not reach READY")
                row = manager.record(handle)["compute"]
                node = (row.get("guest_node") or {}).get("node_sha")
                identity = (row["uml_identity"], node)
                if initial is not None and initial != identity:
                    raise RuntimeError("guest identity changed")
                initial = identity
                session = subprocess.run(
                    [*prefix[:-2], "compute", "ssh", handle, "--", "id", "-un"], capture_output=True, timeout=120
                )
                if session.returncode != 0 or session.stdout.strip() != b"agent":
                    raise RuntimeError("guest SSH failed")
                if tree() != original:
                    raise RuntimeError("protected container configuration changed")
                emit(
                    action,
                    ready=True,
                    ssh=True,
                    identity_match=True,
                    tls=ready["checks"]["guest_tls"]["clients"],
                    tailnet=bool(node),
                    config_tree_unchanged=True,
                )
        finally:
            try:
                down = cli("down", handle)
                emit("down", state=down.get("state"))
            finally:
                reap = cli("reap", handle)
                if manager.record(handle) is not None:
                    raise RuntimeError("lease record still present")
                emit("reap", state=reap.get("state"), absent=True)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--persistent-tailnet", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    for key in list(os.environ):
        if key.upper().startswith("CLAUDE"):
            del os.environ[key]
    try:
        result = drill(args.profile, args.persistent_tailnet)
    except Exception as exc:
        # Service details and subprocess output can name a device or a lease.
        emit("failed", error=type(exc).__name__)
        result = 1
    raise SystemExit(result)
