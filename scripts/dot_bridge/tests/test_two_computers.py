# SPDX-License-Identifier: 0BSD
"""Two computers of one account have running leases on one configuration, and one of them publishes a new revision."""

import ast
import hashlib
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_cloud_worker_env import ready_config

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_draft as compute
from dot_bridge import compute_host, owned_compute
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import env_access as env
from dot_bridge.errors import AsbRpcError

ACCOUNT = hashlib.sha256(b"account").hexdigest()
LATER = "the installer of a later release"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Service:
    """One configuration, and the drafts that were started from it. Each draft keeps the version of its start."""

    def __init__(self):
        self.cfg = ready_config(version_id="v1", latest_ready_version_id="v1", version_revision="1")
        self.script, self.drafts, self.phases = self.cfg["install_script"], {}, {}

    def publish(self):
        self.cfg.update(version_id="v2", latest_ready_version_id="v2", version_revision="2", install_script=LATER)
        self.script = LATER

    def read(self, ident):
        return dict(self.cfg)

    def _call(self, name, request):
        if (draft := self.drafts.get(request["draft_id"])) is None:
            raise AsbRpcError("draft not found", rpc_code="5", status_code=404)
        if name == "DISCARD_ONBOARDING":
            del self.drafts[request["draft_id"]]
            self.phases[draft["environment"]] = "deleted"
            return {}
        shown = {"id": request["draft_id"], "base_version_id": draft["version"], "revision": "1"}
        return {"config": {**self.cfg, "environment_id": draft["environment"], "draft": shown}}

    def unary(self, method, request, **kw):
        assert method.endswith("ReadEnvironmentSpec")
        (draft,) = [one for one in self.drafts.values() if one["environment"] == request["environment_id"]]
        return {"spec": {"install_script": draft["script"], "lease_expires_at": "2099-01-01T00:00:00Z"}}

    def status(self, environment, **kw):
        return {"phase": self.phases.get(environment, "running"), "status": "connected"}


@pytest.fixture
def account(monkeypatch):
    service = Service()
    monkeypatch.setattr(cwe, "ConfigService", lambda _: service)
    monkeypatch.setitem(cwe.BOUND_RECIPES, sha(LATER), ("0" * 16, "0" * 64))
    return service


def start(service, home, letter, monkeypatch):
    """A computer with a lease on what the configuration is now."""
    home.mkdir()
    handle, machine = "env-" + letter * 32, "machine-" + letter
    claims = SimpleNamespace(chatgpt_user_id="principal", chatgpt_account_id="account")
    asb = SimpleNamespace(
        unary=service.unary,
        auth=SimpleNamespace(codex_home=home, read=lambda **kw: SimpleNamespace(account_id="account", claims=claims)),
    )
    manager = env.Environments(home, Mock(list_computers=lambda **kw: {"items": []}), asb)
    manager.path.parent.mkdir(parents=True)
    manager.service = Mock(status=service.status)
    slot = Mock(mutex=nullcontext())
    slot.holder.return_value = held = {"session": handle, "worker": handle}
    slot.release.return_value, slot.released.return_value = "released", False
    monkeypatch.setattr(manager, "_reservation", lambda row: slot)
    cfg = service.cfg
    service.drafts["draft-" + letter] = dict(
        version=cfg["version_id"], environment=machine, script=cfg["install_script"]
    )
    response = {"draft_id": "draft-" + letter, "environment_id": machine}
    row = dict(mode="draft", state="running", created=1.0, create_at=1.0, account=ACCOUNT, owner=None)
    row.update(response, create_intent=True, environment_config_id=cfg["id"])
    row["compute"] = dict(
        schema=compute.SCHEMA,
        generation=handle,
        reservation=dict(held),
        publication=dict(
            config=cfg["id"],
            name=cfg["name"],
            version=cfg["version_id"],
            revision=int(cfg["version_revision"]),
            manifest="1" * 64,
            recipe=sha(cfg["install_script"]),
        ),
        context=compute.context(manager),
        request={"environment_config_id": cfg["id"], "start_thread": False},
        response=response,
        **{"class": "dot_draft"},
    )
    manager._store(handle, row)
    return SimpleNamespace(m=manager, handle=handle, machine=machine, script=cfg["install_script"])


def works(pc, listing):
    """The checks before a login and a command, a copy, a renewal, a program repair and a visit of the timer."""
    row = pc.m.record(pc.handle)
    assert compute.proof(pc.m, pc.handle, row, running=True)[1]["phase"] == "running"
    checkpoint.check_machine(pc.m, pc.handle, row)
    assert lifecycle.grant_deadline(pc.m, row) > 4e9
    assert lifecycle.machine_spec(pc.m, row)["install_script"] == pc.script
    assert bool(compute_host.installer(pc.m, row)) == (pc.script != LATER)
    assert pc.m._check_lease(pc.handle, row) is False and pc.m.gc()["active"] == [pc.handle]
    assert not owned_compute._configuration_ownership(pc.m, pc.handle, row, [listing])
    return True


def test_a_new_revision_of_one_computer_leaves_the_machines_of_both_usable(account, tmp_path, monkeypatch):
    first, second = (start(account, tmp_path / f"pc{one}", one, monkeypatch) for one in "ab")
    both = first, second
    assert all(works(pc, account.cfg) for pc in both)
    # The first computer updates: an edit, a build, then the new revision.
    account.cfg.update(status="building", draft={"id": "edit", "base_version_id": "v1", "revision": "7"})
    assert all(works(pc, account.cfg) for pc in both)
    del account.cfg["draft"]
    account.publish()
    account.cfg["status"] = "ready"
    assert all(works(pc, account.cfg) for pc in both)
    # Its next machine is made from the new revision, beside the old ones.
    third = start(account, tmp_path / "pc1-later", "c", monkeypatch)
    assert third.script == LATER and all(works(pc, account.cfg) for pc in (*both, third))
    # Each owner ends exactly his own machine.
    assert second.m.stop(second.handle)["phase"] == "deleted" and not second.m.records()
    assert set(account.drafts) == {"draft-a", "draft-c"} and works(first, account.cfg) and works(third, account.cfg)


def test_only_a_new_configuration_a_start_and_an_end_look_at_the_service():
    """A check of a running lease that reads the configuration breaks at the next update of another computer."""
    found = set()
    for path in Path(compute.__file__).parent.glob("compute_*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if isinstance(node, ast.FunctionDef):
                names = {part.id for part in ast.walk(node) if isinstance(part, ast.Name)}
                if names & {"ConfigService", "surviving_configuration"}:
                    found.add(f"{path.stem}.{node.name}")
    # The first one is called by the second one only. The third ends a machine whose lease has ended before.
    ends = {"compute_draft.draft_ended", "compute_draft._stop", "compute_revive.discard"}
    assert found == {"compute_configurations._listed", "compute_draft.proof", *ends}
    source = Path(compute.__file__).read_text(encoding="utf8")
    assert source.count("service.read(") == 1  # Only if the draft of a lease that ends is gone.
