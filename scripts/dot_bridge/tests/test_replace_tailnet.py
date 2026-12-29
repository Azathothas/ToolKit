# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import pytest

from dot_bridge import compute_replace_tailnet as cut
from dot_bridge.errors import BridgeError
from dot_bridge.tailnet_worker import sha
from test_tailnet_worker import FakeApi, FakePc, TAG


def enrolled(name, device):
    return dict(
        uml_identity=dict(name=name),
        guest_node=dict(host_sha=sha(name), tag=TAG, node_sha=sha(device), device_ref=device, persistent=True),
    )


def test_preflight_requires_enrollment_authority(monkeypatch):
    member = enrolled("work", "n-source")
    service = SimpleNamespace(
        config=SimpleNamespace(tag=TAG),
        require_api=lambda: (_ for _ in ()).throw(
            BridgeError("sensitive transport detail", code="upstream_unavailable")
        ),
    )
    monkeypatch.setattr(cut.guest, "workers", lambda *a: service)
    with pytest.raises(BridgeError, match="credential") as failure:
        cut.preflight(None, member, "a" * 24)
    assert "sensitive transport detail" not in str(failure.value)
    assert cut.preflight(None, {}, "a" * 24) is None


def test_foreign_dns_suffix_or_ambiguous_device_never_confirms():
    api, pc = FakeApi(), FakePc()
    node = dict(device="n1", tag=TAG, suffix="example.ts.net")
    api.devices["n1"] = dict(nodeId="n1", hostname="work", name="work.example.ts.net", tags=[TAG])
    pc.peers["p"] = dict(ID="wrong", HostName="work", DNSName="work.example.ts.net.", Tags=[TAG], Online=True)
    with pytest.raises(BridgeError):
        cut.confirm(SimpleNamespace(pc=pc, require_api=lambda: api), node, "work")
    pc.peers["p"]["ID"] = "n1"
    cut.confirm(SimpleNamespace(pc=pc, require_api=lambda: api), node, "work")
    api.devices["n1"]["name"] = "work.other.ts.net"
    with pytest.raises(BridgeError):
        cut.confirm(SimpleNamespace(pc=pc, require_api=lambda: api), node, "work")


def test_owner_without_local_client_uses_authoritative_device_name():
    from dot_bridge.tailnet_worker import TailnetUnavailable

    api = FakeApi()
    api.devices["id"] = dict(nodeId="id", hostname="moved", name="moved.example.ts.net", tags=[TAG])

    class Missing:
        def status(self):
            raise TailnetUnavailable("pc_tailscale_missing")

    service = SimpleNamespace(require_api=lambda: api, pc=Missing())
    cut.confirm(service, dict(device="id", suffix="example.ts.net", tag=TAG), "moved")
    with pytest.raises(BridgeError):
        cut.confirm(service, dict(device="id", suffix="other.ts.net", tag=TAG), "moved")


def test_propagation_wait_only_rechecks_the_observation(monkeypatch):
    api, pc = FakeApi(), FakePc()
    node = dict(device="n1", tag=TAG, suffix="example.ts.net")
    api.devices["n1"] = dict(nodeId="n1", hostname="work", name="work.example.ts.net", tags=[TAG])

    def propagate(_):
        pc.peers["n1"] = dict(ID="n1", DNSName="work.example.ts.net.", Online=True, Tags=[TAG])

    monkeypatch.setattr(cut.time, "sleep", propagate)
    cut.await_name(SimpleNamespace(require_api=lambda: api, pc=pc), node, "work")


def test_another_tag_cannot_hide_a_competing_name():
    api, pc = FakeApi(), FakePc()
    for device, tag in (("ours", TAG), ("foreign", "tag:other")):
        api.devices[device] = dict(nodeId=device, hostname="shared", name="shared.example.ts.net", tags=[tag])
    pc.peers["ours"] = dict(ID="ours", DNSName="shared.example.ts.net.", Tags=[TAG], Online=True)
    node = dict(device="ours", tag=TAG, suffix="example.ts.net")
    with pytest.raises(BridgeError):
        cut.confirm(SimpleNamespace(require_api=lambda: api, pc=pc), node, "shared")


def test_preflight_records_a_public_name_set_by_the_admin():
    api, pc = FakeApi(), FakePc()
    api.devices["ours"] = dict(nodeId="ours", hostname="guest", name="chosen.example.ts.net", tags=[TAG])
    pc.peers["ours"] = dict(ID="ours", HostName="guest", DNSName="chosen.example.ts.net.", Tags=[TAG], Online=True)
    svc = SimpleNamespace(config=SimpleNamespace(tag=TAG), require_api=lambda: api, pc=pc)
    node = cut.describe(svc, enrolled("guest", "ours"))
    assert node["name"] == "guest" and node["dns_label"] == "chosen"
