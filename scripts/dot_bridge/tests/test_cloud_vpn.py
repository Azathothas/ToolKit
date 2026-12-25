"""The service's own VPN of a draft (#191)."""

import json
from types import SimpleNamespace

import httpx
import pytest
from test_compute_draft import lease  # noqa: F401

from dot_bridge.asb import AsbClient
from dot_bridge.cloud_vpn import CloudVpn, VpnConflict, VpnRefused, VpnUnsupported
from dot_bridge.errors import AsbRpcError

KEY = "tskey-auth-kSTANDIN1CNTRL-abcdefghijkl"
IDS = ("asenvcfg_mine", "asdraft~1")
OFFER = [{"provider": "tailscale", "auth_methods": ["auth_key"]}]


class Service:
    """The three requests as they were answered on 2026-12-25."""

    def __init__(self):
        self.requests, self.fail = [], []
        self.connection, self.revision, self.offers = None, 1, OFFER

    def __call__(self, request):
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url, body))
        if self.fail:
            fault = self.fail.pop(0)
            if isinstance(fault, Exception):
                raise fault
            return httpx.Response(fault, json={"error": {"message": f"echo {body}"}})
        if request.method == "GET":
            return httpx.Response(200, json=self.facts() | {"capabilities": self.offers})
        if request.method == "POST":
            if body["expected_draft_revision"] != self.revision:
                return httpx.Response(409, json={})
            if "connection_id" in body or "expected_etag" in body:
                return httpx.Response(400, json={"error": {"message": "environment request is invalid"}})
            self.revision += 1
            self.connection = {"id": "p~cevpn_1", "etag": f"e{self.revision}", "configured": True}
            return httpx.Response(200, json=self.facts())
        self.revision += 1
        return httpx.Response(200, json={"draft": {"revision": self.revision}})

    def facts(self):
        return {"connection": self.connection, "base_version_id": "v1", "draft_revision": self.revision}


@pytest.fixture
def cloud(lease, monkeypatch):  # noqa: F811
    monkeypatch.setattr("dot_bridge.upstream.random.uniform", lambda a, b: 0)
    service = Service()
    with httpx.Client(transport=httpx.MockTransport(service)) as http:
        adapter = AsbClient(lease.m.asb.auth, http_client=http)
        monkeypatch.setattr(adapter, "_headers", lambda **kw: ({"Authorization": "Bearer x"}, "x"))
        yield SimpleNamespace(vpn=CloudVpn(adapter), service=service)


def test_a_key_is_stored_with_the_version_that_was_read_and_travels_only_in_the_body(cloud):
    state = cloud.vpn.read(*IDS)
    assert state == {"supported": True, "base": "v1", "revision": 1}
    saved = cloud.vpn.save(*IDS, KEY, state)
    cloud.vpn.restart(*IDS, saved)
    (_, read, _), (_, _, first), (verb, url, body) = cloud.service.requests
    assert str(read).endswith("/v1/environment-configs/asenvcfg_mine/vpn?draft_id=asdraft~1")
    assert first == {
        "draft_id": "asdraft~1",
        "base_version_id": "v1",
        "expected_draft_revision": 1,
        "provider": "tailscale",
        "auth_method": "auth_key",
        "auth_key": KEY,
    }
    assert verb == "PATCH" and url.path == "/v1/environment-configs/asenvcfg_mine/drafts/asdraft~1"
    # Storing has attached it already, so only the container has to start again.
    assert body == {"base_version_id": "v1", "expected_revision": 2, "update_container": True}
    assert KEY not in repr(saved) and all(KEY not in str(url) for _, url, _ in cloud.service.requests)


def test_a_second_key_is_taken_and_an_old_reading_is_not(cloud):
    old = cloud.vpn.read(*IDS)
    cloud.vpn.save(*IDS, KEY, old)
    cloud.vpn.save(*IDS, KEY, cloud.vpn.read(*IDS))
    with pytest.raises(VpnConflict) as caught:
        cloud.vpn.save(*IDS, KEY, old)
    assert KEY not in str(caught.value)


def test_the_vpn_is_taken_away_with_an_empty_id(cloud):
    cloud.vpn.restart(*IDS, cloud.vpn.read(*IDS), detach=True)
    assert cloud.service.requests[-1][2] == {
        "base_version_id": "v1",
        "expected_revision": 1,
        "update_container": True,
        "vpn_connection_id": "",
    }


@pytest.mark.parametrize("offers", [None, [], [{"provider": "openvpn", "auth_methods": ["auth_key"]}]])
def test_an_account_without_the_offer_gets_a_named_error_and_sends_no_key(cloud, offers):
    cloud.service.offers = offers
    with pytest.raises(VpnUnsupported):
        cloud.vpn.save(*IDS, KEY, cloud.vpn.read(*IDS))
    assert [verb for verb, *_ in cloud.service.requests] == ["GET"]


@pytest.mark.parametrize("fault", [503, 504, httpx.ReadTimeout("late")])
def test_a_read_is_repeated_and_a_store_never_is(cloud, fault):
    cloud.service.fail = [fault]
    state = cloud.vpn.read(*IDS)
    assert len(cloud.service.requests) == 2
    cloud.service.fail = [fault]
    with pytest.raises(AsbRpcError) as caught:
        cloud.vpn.save(*IDS, KEY, state)
    assert len(cloud.service.requests) == 3
    # The stand-in repeats the request in its error. Nothing of it may come through.
    assert KEY not in str(caught.value) + repr(caught.value.details)


def test_only_a_key_for_devices_is_sent_and_only_to_a_plain_id(cloud):
    state = cloud.vpn.read(*IDS)
    with pytest.raises(VpnRefused):
        cloud.vpn.save(*IDS, "tskey-api-something", state)
    with pytest.raises(VpnRefused):
        cloud.vpn.read("a/../b", "d")
    assert len(cloud.service.requests) == 1
