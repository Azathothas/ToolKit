# SPDX-License-Identifier: 0BSD
"""configuration list shows every owned configuration and marks those linked to the profile."""

import json
from pathlib import Path

import pytest
from test_cloud_worker_env import ready_config
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_w3_c import Compute, FakeBackend

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge import owned_compute
from dot_bridge.container_lock import compute_root


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.delenv(cloud.ENV_OVERRIDE, raising=False)


def config(name, ident, **over):
    return ready_config(id="asenvcfg_" + ident, name=name, **over)


FOREIGN = config("someone else's", "foreign", is_owner=False)


@pytest.fixture
def account(tmp_path, services):
    """One lease on record uses "vm-pool 2". The service owns more than that."""
    asb = services[1]
    asb.auth.read.return_value.account_id = "fixture"
    asb.unary.return_value = {
        "data": {
            "values": [
                config("vm-pool 2", "pool2"),
                config("dot-bridge compute 3", "compute1"),
                config("dot-bridge compute 4", "compute4", status="building"),
                FOREIGN,
            ]
        }
    }
    folder = tmp_path / ".dot_bridge/env"
    folder.mkdir(parents=True)
    lease = dict(
        mode="draft", state="running", account=compute_root(tmp_path, asb).name, environment_config_id="asenvcfg_pool2"
    )
    (folder / "leases.json").write_text(json.dumps({"env-" + "a" * 32: lease}))
    return asb


def test_list_shows_unlinked_configurations(tmp_path, capsys, account):
    code, out = invoke(tmp_path, capsys, "configuration", "list")
    assert code == 0 and out["status"] == "complete"
    rows = {r["name"]: r for r in out["configurations"]}
    assert {name: (r["linked"], r["state"]) for name, r in rows.items()} == {
        "vm-pool 2": (True, "ready"),
        "dot-bridge compute 3": (False, "ready"),
        "dot-bridge compute 4": (False, "present"),
    }
    assert "lease" in rows["dot-bridge compute 3"]["reason"] and rows["dot-bridge compute 3"]["action"] is None
    assert (out["count"], out["linked_count"], out["unlinked_count"], out["unknown_link_count"]) == (3, 1, 2, 0)
    assert out["summary"] == "1 linked, 2 more owned at the service."
    # One listing answers everything.
    assert [c.args[0] for c in account.unary.call_args_list] == [cloud.CONFIG_METHODS["LIST"]]
    from dot_bridge import cli

    assert cli.main(["--codex-home", str(tmp_path), "configuration", "list"]) == 0
    assert "1 linked, 2 more owned at the service." in capsys.readouterr().out


def test_compute_ls_stays_scoped_to_the_profile(tmp_path, capsys, account):
    _, out = invoke(tmp_path, capsys, "compute", "list")
    assert [r["name"] for r in out["resources"] if r["kind"] == "configuration"] == ["vm-pool 2"]


def test_list_does_not_claim_links_it_could_not_check(tmp_path, capsys, account):
    (tmp_path / ".dot_bridge/env/leases.json").write_text("not json")
    code, out = invoke(tmp_path, capsys, "configuration", "list")
    assert code and out["status"] == "partial" and out["count"] == 3
    assert {r["linked"] for r in out["configurations"]} == {None}
    assert (out["linked_count"], out["unlinked_count"], out["unknown_link_count"]) == (0, 0, 3)
    assert out["summary"].startswith("0 linked, 0 more owned at the service. 3 ")


def test_failed_listing_reports_no_counts(tmp_path, capsys, account):
    account.unary.side_effect = cloud.CloudEnvConfigError("incomplete")
    code, out = invoke(tmp_path, capsys, "configuration", "list")
    assert code and out["status"] == "partial" and out["errors"]["configurations"]
    assert "owned at the service" not in out["summary"]


def test_default_configurations_are_linked_with_their_own_reason(tmp_path, capsys, account):
    account.unary.return_value["data"]["values"] += [
        config(cloud.CONFIG_NAME, "main"),
        config(cloud.OFFLINE_CONFIG_NAME, "offline"),
    ]
    _, out = invoke(tmp_path, capsys, "configuration", "list")
    rows = {r["name"]: r for r in out["configurations"]}
    for name in (cloud.CONFIG_NAME, cloud.OFFLINE_CONFIG_NAME):
        assert rows[name]["linked"] is True and rows[name]["reason"].startswith("Default for ")
    assert out["summary"] == "3 linked, 2 more owned at the service."
    # The profile inventory keeps its scope.
    _, out = invoke(tmp_path, capsys, "compute", "list")
    assert [r["name"] for r in out["resources"] if r["kind"] == "configuration"] == ["vm-pool 2"]


def test_configuration_chosen_by_the_environment_is_linked(tmp_path, capsys, account, monkeypatch):
    monkeypatch.setenv(cloud.ENV_OVERRIDE, "dot-bridge compute 3")
    _, out = invoke(tmp_path, capsys, "configuration", "list")
    row = next(r for r in out["configurations"] if r["name"] == "dot-bridge compute 3")
    assert row["linked"] is True and cloud.ENV_OVERRIDE in row["reason"]


class Running(Compute):
    def __init__(self, *configs):
        super().__init__()
        self.configs = configs

    def unary(self, method, request=None, **opts):
        if method.endswith("/ListConfigs"):
            return {"data": {"values": list(self.configs)}}
        if method.endswith("/ReadConfig"):
            return {"config": next(c for c in self.configs if c["id"] == request["environment_config_id"])}
        return super().unary(method, request, **opts)


@pytest.mark.parametrize("chosen", [cloud.CONFIG_NAME, "dot-bridge compute"])
def test_a_running_fork_links_its_configuration(tmp_path, chosen):
    """The lease stays the proof after the selection has changed."""
    asb = Running(config(cloud.CONFIG_NAME, "main"), config("dot-bridge compute", "compute1", install_script="other"))
    if chosen != cloud.CONFIG_NAME:
        cloud.write_selection(tmp_path, chosen)
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    lease = manager.start()["worker"]
    cloud.write_selection(tmp_path, None)
    report = owned_compute.inventory(tmp_path, FakeBackend(), asb, configurations_only=True)
    row = next(r for r in report["configurations"] if r["name"] == chosen)
    assert row["linked"] is True and row["reason"] == f"Lease {lease} is on record (running)."


def test_compute_up_uses_its_default_and_pending_snapshots(tmp_path, capsys, account):
    values = account.unary.return_value["data"]["values"]
    values.append(config("dot-bridge compute", "compute1"))
    name = "dot-bridge compute 4"
    record = dict(name=name, config="asenvcfg_compute4", generation="g", worker="env-" + "b" * 32)
    cloud._snapshot_pending(tmp_path, name).write_text(json.dumps(record))
    _, out = invoke(tmp_path, capsys, "configuration", "list")
    rows = {r["name"]: (r["linked"], r["reason"]) for r in out["configurations"]}
    assert rows["dot-bridge compute"] == (True, "Default for compute up.")
    assert rows[name] == (True, "A snapshot of it is pending.") and rows["dot-bridge compute 3"][0] is False


def test_a_fork_lease_without_a_configuration_id_is_unknown(tmp_path, capsys, account):
    """Leases of earlier versions keep only where the choice came from."""
    path = tmp_path / ".dot_bridge/env/leases.json"
    rows = json.loads(path.read_text())
    root = next(iter(rows.values()))["account"]
    rows["env-" + "b" * 32] = dict(
        mode="fork", state="running", account=root, configuration=dict(source="selected:named", fallback=False)
    )
    path.write_text(json.dumps(rows))
    _, out = invoke(tmp_path, capsys, "configuration", "list")
    assert {r["name"]: r["linked"] for r in out["configurations"]} == {
        "vm-pool 2": True,
        "dot-bridge compute 3": None,
        "dot-bridge compute 4": None,
    }
    assert out["status"] == "complete" and out["unknown_link_count"] == 2


def test_compute_list_includes_idle_publications_of_this_profile(tmp_path, capsys, account):
    path = tmp_path / ".dot_bridge/cloud-readiness.json"
    path.write_text(
        json.dumps(
            {
                "account": compute_root(tmp_path, account).name,
                "publications": {"asenvcfg_compute1": {"name": "dot-bridge compute 3"}},
            }
        )
    )
    _, out = invoke(tmp_path, capsys, "compute", "list")
    assert {r["name"] for r in out["resources"] if r["kind"] == "configuration"} == {
        "vm-pool 2",
        "dot-bridge compute 3",
    }


def test_inventory_reads_unchanged_lease_map_once(tmp_path, account, monkeypatch):
    reads = []
    records = env.Environments.records

    def counted(self, **kwargs):
        reads.append(self.path)
        return records(self, **kwargs)

    monkeypatch.setattr(env.Environments, "records", counted)
    report = owned_compute.inventory(tmp_path, None, account)
    assert any(row["kind"] == "lease" for row in report["resources"])
    assert len(reads) == 1


def test_inventory_shares_the_launcher_and_timer_state_across_leases(tmp_path, account, monkeypatch):
    from dot_bridge.compute_draft import SCHEMA
    from dot_bridge import compute_autostart, install_mcp
    from unittest.mock import Mock

    registry = tmp_path / ".dot_bridge/env/leases.json"
    lease = dict(
        mode="draft", state="running", compute={"schema": SCHEMA, "admission": "admitted", "class": "dot_draft"}
    )
    registry.write_text(json.dumps({"env-" + ch * 32: lease for ch in "ab"}))
    command = Mock(return_value="bridge")
    timer = Mock(return_value="off")
    monkeypatch.setattr(compute_autostart, "state", timer)
    monkeypatch.setattr(owned_compute, "launcher_command", command)
    monkeypatch.setattr(install_mcp, "launcher_command", command)
    report = owned_compute.inventory(tmp_path, None, account, offline=True)
    assert [r["compute"]["autostart"] for r in report["resources"] if r["kind"] == "lease"] == ["off", "off"]
    command.assert_called_once()
    timer.assert_called_once_with(tmp_path)


def test_inventory_discovers_the_holder_profile_once(tmp_path, account, monkeypatch):
    from dot_bridge import compute_draft, slot_holders
    from unittest.mock import Mock

    profiles = Mock(return_value={tmp_path: "local"})
    monkeypatch.setattr(slot_holders, "_profiles", profiles)
    member = {"class": "dot_draft", "schema": compute_draft.SCHEMA, "reservation": {"session": "held"}}
    registry = tmp_path / ".dot_bridge/env/leases.json"
    lease = dict(mode="draft", state="running", compute=member)
    registry.write_text(json.dumps({"env-" + ch * 32: lease for ch in "ab"}))

    def labels():
        report = owned_compute.inventory(tmp_path, None, account, offline=True)
        return [row["compute"]["holder"]["profile"] for row in report["resources"] if row["kind"] == "lease"]

    assert labels() == ["local", "local"]
    profiles.assert_called_once()
    profiles.return_value = {tmp_path: None}
    assert labels() == [None, None]
