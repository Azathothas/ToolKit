# SPDX-License-Identifier: 0BSD
"""A busy draft slot counts the free configurations that it passed over for their name or setup."""

import pytest
from test_config_listing import FOREIGN, config
from test_config_listing import isolate as isolate
from test_w3_c import Compute, FakeBackend

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.errors import CloudEnvBusyError


class Listed(Compute):
    def __init__(self, *configs):
        super().__init__()
        self.configs = configs

    def unary(self, method, request=None, **opts):
        if method.endswith("/ListConfigs"):
            self.unary_calls.append(("ListConfigs", request))
            return {"data": {"values": list(self.configs)}}
        return super().unary(method, request, **opts)


def refusal(home, *configs, before=None):
    """The text of env start --draft while a lease holds the only usable configuration."""
    asb = Listed(config("vm-pool 2", "pool2"), *configs)
    manager = env.Environments(home, FakeBackend(), asb)
    manager.start(draft=True)
    if before:
        before(compute_root(home, asb))
    asb.unary_calls.clear()
    with pytest.raises(CloudEnvBusyError) as err:
        manager.start(draft=True)
    assert [name for name, _ in asb.unary_calls].count("ListConfigs") == 1
    assert {r["environment_config_id"] for r in manager.records().values()} == {"asenvcfg_pool2"}
    assert err.value.retry_after
    return str(err.value)


def test_busy_names_passed_over_configurations(tmp_path):
    text = refusal(
        tmp_path,
        config("dot-bridge compute", "compute1", install_script="other"),
        config("dot-bridge compute 3", "compute3"),
        config("vm-pool 3", "pool3", start_skill="old"),
        # None of these is free, owned and excluded by its setup alone.
        config("dot-bridge compute 5", "compute5", draft={"id": "edit"}),
        config("dot-bridge compute 6", "compute6", status="building"),
        config("private project", "project", secrets={"values": ["one"]}),
        config(cloud.OFFLINE_CONFIG_NAME, "offline", network_policy={"disabled": {}}),
        FOREIGN,
    )
    assert text.startswith("No free compute slot. ")
    assert "3 free configurations" in text and "dot_bridge cloudenv pool add 1" in text


def test_busy_offers_update_for_an_earlier_release(tmp_path, monkeypatch):
    old = config(cloud.CONFIG_NAME, "main", start_skill="old")
    monkeypatch.setitem(cloud.RELEASE_FINGERPRINTS, "test", cloud.config_view(old)["fingerprint"])
    text = refusal(tmp_path, old)
    assert "1 free configuration " in text and "dot_bridge cloudenv update" in text


def test_busy_never_offers_to_replace_custom_content(tmp_path):
    text = refusal(tmp_path, config(cloud.CONFIG_NAME, "main", start_skill="my own"))
    assert "cloudenv update" not in text and "dot_bridge cloudenv pool add 1" in text


def test_busy_skips_configurations_that_another_lease_holds(tmp_path):
    def hold(root):
        lock = ContainerLock.compute(root, "asenvcfg_compute1")
        lock.acquire(client="env", session="other", worker="other")
        ContainerLock.compute(root, "asenvcfg_compute2").dir.mkdir(parents=True)
        ContainerLock.compute(root, "asenvcfg_compute2").note_refused(300)
        broken = ContainerLock.compute(root, "asenvcfg_compute3")
        broken.dir.mkdir(parents=True)
        broken.path.write_text("not json")

    text = refusal(
        tmp_path,
        config("dot-bridge compute", "compute1"),
        config("dot-bridge compute 2", "compute2"),
        config("dot-bridge compute 3", "compute3"),
        before=hold,
    )
    assert text == "No free compute slot."
