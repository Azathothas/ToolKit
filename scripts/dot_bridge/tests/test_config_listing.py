# SPDX-License-Identifier: 0BSD
"""cloudenv list shows every owned configuration and marks those linked to the profile."""

import json
from pathlib import Path

import pytest
from test_cloud_worker_env import ready_config
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services

from dot_bridge import cloud_worker_env as cloud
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
                config("dot-bridge compute", "compute1"),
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
    code, out = invoke(tmp_path, capsys, "cloudenv", "list")
    assert code == 0 and out["status"] == "complete"
    rows = {r["name"]: r for r in out["configurations"]}
    assert {name: (r["linked"], r["state"]) for name, r in rows.items()} == {
        "vm-pool 2": (True, "ready"),
        "dot-bridge compute": (False, "ready"),
        "dot-bridge compute 4": (False, "present"),
    }
    assert "lease" in rows["dot-bridge compute"]["reason"] and rows["dot-bridge compute"]["action"] is None
    assert (out["count"], out["linked_count"], out["unlinked_count"]) == (3, 1, 2)
    assert out["summary"] == "1 linked, 2 more owned at the service."
    # One listing answers everything.
    assert [c.args[0] for c in account.unary.call_args_list] == [cloud.CONFIG_METHODS["LIST"]]
    from dot_bridge import cli

    assert cli.main(["--codex-home", str(tmp_path), "cloudenv", "list"]) == 0
    assert "1 linked, 2 more owned at the service." in capsys.readouterr().out


def test_compute_ls_stays_scoped_to_the_profile(tmp_path, capsys, account):
    _, out = invoke(tmp_path, capsys, "compute", "ls")
    assert [r["name"] for r in out["resources"] if r["kind"] == "configuration"] == ["vm-pool 2"]


def test_list_does_not_claim_links_it_could_not_check(tmp_path, capsys, account):
    (tmp_path / ".dot_bridge/env/leases.json").write_text("not json")
    code, out = invoke(tmp_path, capsys, "cloudenv", "list")
    assert code and out["status"] == "partial" and out["count"] == 3
    assert {r["linked"] for r in out["configurations"]} == {None}
    assert "could not be read" in out["summary"]


def test_failed_listing_reports_no_counts(tmp_path, capsys, account):
    account.unary.side_effect = cloud.CloudEnvConfigError("incomplete")
    code, out = invoke(tmp_path, capsys, "cloudenv", "list")
    assert code and out["status"] == "partial" and out["errors"]["configurations"]
    assert "owned at the service" not in out["summary"]
