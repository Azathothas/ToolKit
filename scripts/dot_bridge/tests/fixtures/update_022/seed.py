# SPDX-License-Identifier: 0BSD
"""Run in the released test environment, using its fleet service stand-in."""

import json
import os
from types import SimpleNamespace

from conftest import write_auth_json
from seed_fleet import test_make as make_fleet
from test_compute_fleet import cloud as cloud
from test_compute_share import Machine, host_key

from dot_bridge import (
    __version__,
    analytics,
    cloud_worker_env,
    compute_admission,
    compute_draft,
    compute_keys,
    compute_share,
)
from dot_bridge.auth import AuthManager
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.gateway_share import CODEX, Shares


def test_seed(cloud, monkeypatch):
    assert __version__ == "0.2.2"
    home = cloud.home
    monkeypatch.setattr(analytics, "LEDGER_ROTATE_BYTES", 3000)
    make_fleet(cloud, monkeypatch)
    write_auth_json(home)
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, os.environ["UPGRADE_TEST_USER_HOME"])
    cloud.manager.asb = SimpleNamespace(auth=AuthManager(home))
    root = compute_root(home, cloud.manager.asb)
    context = compute_draft.context(cloud.manager)
    publications = {}
    for index, (handle, row) in enumerate(sorted(cloud.manager.records().items()), 1):
        assert row["compute"]["admitted_at"]
        name = "dot-bridge compute" + (f" {index}" if index > 1 else "")
        config = f"asenvcfg_{index:08d}"
        publications[config] = {"config": config, "name": name}
        slot = ContainerLock.compute(root, config).acquire(client="env", worker=handle, session=handle)
        row.update(account=context["account"], environment_config_id=config)
        row["compute"].update(admission="admitted", reservation=slot, context=context)
        cloud.manager._store(handle, row)
    info = json.loads((home / "made.json").read_bytes())
    first, _, third = info["names"]
    worker = info["handles"][first]
    with compute_keys.directory(home, worker, create=True):
        pass
    public = host_key("stand-in")
    compute_keys.pin(home, worker, worker, public)
    row = cloud.manager.record(worker)
    row["compute"]["ssh"] = {"host_key": public}
    cloud.manager._store(worker, row)
    monkeypatch.setattr(compute_admission, "prove", lambda *args: None)
    monkeypatch.setattr(compute_share, "on_machine", Machine())
    # The fleet fixture bypasses admission. Check the persisted principal and reservation for the share.
    monkeypatch.setattr(compute_draft, "check_row", compute_share.check_row)
    receiver_key = None
    if os.name == "nt":
        # The released fleet has no SSH identities. Use the release's supplied-public-key path.
        receiver_key = home / "receiver.pub"
        receiver_key.write_text(host_key("receiver"), encoding="ascii")
        monkeypatch.setattr(compute_share, "own_client_key", lambda manager, worker: host_key(worker))
    report, code = compute_share.share(cloud.manager, third, "guest", key=receiver_key, folder=home / "share")
    assert code == 0, (report.get("reason"), report.get("detail"))
    cloud_worker_env.readiness_history(cloud.manager.asb, home, {"managed": True})
    receipt = home / ".dot_bridge/cloud-readiness.json"
    history = cloud_worker_env._pending_record(receipt)
    history["publications"] = publications
    cloud_worker_env._write_journal(receipt, history)
    limits = Shares(home)
    limits.set(*CODEX, 1, None)
    limits.admit([CODEX], "occupied")
    limits.close()
