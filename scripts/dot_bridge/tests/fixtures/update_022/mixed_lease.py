# SPDX-License-Identifier: 0BSD
"""Run with an installed interpreter. Only the configuration and machine service are stand-ins."""

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dot_bridge import cloud_worker_env, compute_draft, compute_lifecycle
from dot_bridge.auth import AuthManager
from dot_bridge.env_access import Environments

home, action = Path(os.environ["CODEX_HOME"]), sys.argv[1]
state = Path(sys.argv[2])
remote = json.loads(state.read_text()) if state.exists() else {}
ident, name = "asenvcfg_mixed", "dot-bridge compute 4"
script = cloud_worker_env.build_spec().install_script
publication = dict(
    config=ident,
    name=name,
    revision=1,
    version="v1",
    manifest="1" * 64,
    recipe=hashlib.sha256(script.encode()).hexdigest(),
)
draft = {"id": "draft-test", "base_version_id": "v1", "revision": "1"}
cfg = dict(
    id=ident,
    name=name,
    version_id="v1",
    is_owner=True,
    share_settings=cloud_worker_env.SHARE_PRIVATE,
    environment_id="stand-in-machine",
    draft=draft,
)


def wait_for_reader(phase):
    if not (state.parent / "observe-grants").exists():
        return
    (state.parent / (phase + ".ready")).touch()
    deadline = time.monotonic() + 25
    while not (state.parent / (phase + ".seen")).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("The old client did not inspect the lease")
        time.sleep(0.02)


def save():
    state.write_text(json.dumps(remote))


def unary(method, req, **options):
    assert req["environment_id"] == cfg["environment_id"] and remote["active"]
    if method.endswith("/ResumeManagedEnvironment"):
        wait_for_reader("renew")
        remote.update(grant=int(time.time()) + 4 * 3600, renewals=remote.get("renewals", 0) + 1)
        save()
        return {}
    assert method.endswith("/ReadEnvironmentSpec"), method
    return {
        "spec": {
            "environment_id": cfg["environment_id"],
            "install_script": script,
            "lease_expires_at": {"seconds": str(remote["grant"])},
        }
    }


def config_call(method, req):
    assert req["environment_config_id"] == ident and req["draft_id"] == draft["id"]
    if method == "READ_ONBOARDING":
        return {"config": cfg}
    assert method == "DISCARD_ONBOARDING" and remote["active"]
    wait_for_reader("end")
    remote["active"] = False
    save()
    return {}


def create(pool, row, store):
    now = time.time()
    row.update(environment_id=cfg["environment_id"], draft_id=draft["id"], create_intent=True, create_at=now)
    remote.update(grant=int(now) + 900, active=True)
    row["compute"].update(
        request={"environment_config_id": ident, "start_thread": False},
        response={"environment_id": cfg["environment_id"], "draft_id": draft["id"]},
        grant=remote["grant"],
        admitted_at=now,
        admission="admitted",
    )
    save()
    store()
    wait_for_reader("create")


def phase(*args, **kwargs):
    return dict(
        phase="running" if remote["active"] else "deleted", status="connected" if remote["active"] else "offline"
    )


manager = Environments(
    home, Mock(list_computers=lambda **_: {"items": []}), SimpleNamespace(auth=AuthManager(home), unary=unary)
)
manager.service.status = phase
manager._wait = phase
service = Mock()
service.named_id.return_value = ident
service.read.return_value = cfg
service._call.side_effect = config_call
with patch.object(cloud_worker_env, "ConfigService", return_value=service):
    if action == "create":
        with (
            patch.object(compute_draft, "publication", return_value=publication),
            patch.object(manager, "_create", create),
            patch.object(manager, "_ready_container", return_value={}),
        ):
            result = manager.start(
                draft=True,
                compute_config=name,
                compute_request=dict(alias="transient", ttl_seconds=1800, outputs=[], route="auto"),
            )
        remote["handle"] = result["worker"]
        save()
        print(remote["handle"])
    elif action == "renew":
        report, code = compute_lifecycle.compute_extend(manager, remote["handle"], "2h")
        assert code == 0 and report["reason"] == "lease_extended", (report.get("reason"), report.get("detail"))
        row = manager.record(remote["handle"])
        assert remote["renewals"] == 1 and row["compute"]["grant"] == remote["grant"]
        print(remote["grant"])
    elif action == "end":
        report, code = compute_lifecycle.command(manager, "down", remote["handle"], skip_copy=True)
        assert code == 0, (report.get("reason"), report.get("detail"))
        assert not remote["active"] and manager.record(remote["handle"]) is None
    else:
        raise ValueError(action)
