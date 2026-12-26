"""Regressions for #158: a Dot whose cloud workspace was never provisioned lists `openai_cloud` with a null id."""

from types import SimpleNamespace

import pytest

from dot_bridge import env_access
from dot_bridge.cloud_env import computer_environment
from dot_bridge.errors import BridgeError

PC = "env-pc-" + "a" * 8


def _backend(rows, **top):
    listing = {"computers": rows, "next_cursor": None, **top}
    return SimpleNamespace(list_computers=lambda **kw: listing)


def _unprovisioned():
    return {"kind": "openai_cloud", "environment_id": None, "display_name": "cloud"}


def _pc():
    return {"kind": "user", "status": "connected", "environment_id": PC}


def test_unprovisioned_cloud_row_is_not_an_account_computer():
    backend = _backend([_unprovisioned(), _pc()], cloud_environment_id=None)
    assert env_access._verified_computers(backend) == {PC}
    assert env_access._timed_inventory(backend) == {PC}
    assert env_access._other_environments(backend, {"env-draft"}) == {"env-draft"}


def test_pc_target_still_resolves_and_the_cloud_target_reports_none():
    backend = _backend([_unprovisioned(), _pc()], cloud_environment_id=None)
    assert computer_environment(backend, "user") == PC
    with pytest.raises(BridgeError) as err:
        computer_environment(backend, "openai_cloud")
    assert err.value.code == "environment_not_found"


@pytest.mark.parametrize(
    "rows, top",
    [
        # The listing claims a cloud environment, yet the row has none: still inconsistent.
        ([_unprovisioned(), _pc()], {"cloud_environment_id": "env-cloud"}),
        # The listing does not say whether a cloud environment exists.
        ([_unprovisioned(), _pc()], {}),
        # A PC row without an id is never dropped.
        ([{"kind": "user", "status": "connected", "environment_id": None}], {"cloud_environment_id": None}),
        # A cloud row with no id field at all is never dropped.
        ([{"kind": "openai_cloud"}, _pc()], {"cloud_environment_id": None}),
    ],
)
def test_other_rows_without_an_id_still_refuse(rows, top):
    with pytest.raises(BridgeError) as err:
        env_access._verified_computers(_backend(rows, **top))
    assert err.value.code == "environment_unverified"


def test_new_configuration_checks_inventory_before_creating(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from dataclasses import replace
    from dot_bridge import backend, cloud_worker_env as cloud

    class Service:
        def find_named(self, name):
            return []

    monkeypatch.setattr(
        backend,
        "DotsBackendClient",
        lambda auth: nullcontext(_backend([_unprovisioned()], cloud_environment_id="env-existing")),
    )
    monkeypatch.setattr(cloud, "_create_here", lambda *args: pytest.fail("created before inventory check"))
    with pytest.raises(BridgeError, match="environment"):
        cloud._create_compute(
            SimpleNamespace(auth=object()),
            Service(),
            tmp_path,
            replace(cloud.build_spec(), name=cloud.COMPUTE_CONFIG_NAME),
            True,
            60,
            False,
        )


def test_invalid_cloud_row_names_the_field_and_the_kind():
    with pytest.raises(BridgeError, match="openai_cloud.*environment_id"):
        env_access._verified_computers(_backend([_unprovisioned()], cloud_environment_id="env-existing"))
