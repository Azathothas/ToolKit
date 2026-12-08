import json
import uuid

import pytest
import requests

from gcprofile import colab
from gcprofile.colab import Assignment, ColabApi, ColabApiError, _decode, notebook_hash
from gcprofile.errors import GcError


def test_notebook_hash_matches_official_cli():
    from colab_cli.client import uuid_to_web_safe_base64

    value = uuid.uuid4()
    assert notebook_hash(value) == uuid_to_web_safe_base64(value)
    assert len(notebook_hash()) == 44


def test_decode_strips_xssi():
    assert _decode(")]}'\n{\"a\": 1}") == {"a": 1}
    assert _decode("") is None


def test_decode_refuses_non_json_200():
    # A login page served with 200 must not read as "no runtimes".
    with pytest.raises(GcError) as caught:
        _decode("<html>sign in</html>", "https://colab.research.google.com/tun/m/assignments?authuser=0")
    assert caught.value.reason == "unexpected_reply"


def test_assignment_from_listing_hides_token():
    item = Assignment.from_listing({"endpoint": "m-s-1", "variant": 0, "machineShape": 1, "accelerator": "NONE",
                                    "runtimeProxyInfo": {"url": "https://x.colab.dev", "token": "SECRET",
                                                         "tokenExpiresInSeconds": "3600"}})
    assert item.variant == "cpu" and item.shape == "highmem" and item.token_expires_in == 3600
    assert "SECRET" not in json.dumps(item.public())


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else ")]}'\n" + json.dumps(body)
        self.headers = headers or {}


class FakeSession:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        pass


def api_with(replies, retries=2):
    api = ColabApi.__new__(ColabApi)
    api.session = FakeSession(replies)
    api.quota_project = None
    api.retries = retries
    return api


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(colab.time, "sleep", lambda _s: None)


def test_tunnel_requests_carry_authuser_and_agent():
    api = api_with([FakeResponse(200, {"currentBalance": 1.5})])
    assert api.ccu_info() == {"currentBalance": 1.5}
    method, url, kwargs = api.session.calls[0]
    assert kwargs["params"]["authuser"] == "0"
    assert kwargs["headers"]["X-Colab-Client-Agent"] == "colab-cli"
    assert kwargs["allow_redirects"] is False


def test_post_always_has_a_body():
    api = api_with([FakeResponse(200, {"token": "x"}), FakeResponse(200, {})])
    api.unassign("m-s-1")
    method, _url, kwargs = api.session.calls[1]
    assert method == "POST" and kwargs["data"] == b"{}"
    assert kwargs["headers"]["X-Goog-Colab-Token"] == "x"


def test_assign_two_step_cpu_params():
    api = api_with([FakeResponse(200, {"token": "xsrf"}), FakeResponse(200, {"endpoint": "m-s-9"})])
    response, nbh = api.assign(shape="highmem")
    assert response["endpoint"] == "m-s-9"
    get_params = api.session.calls[0][2]["params"]
    assert get_params["variant"] == "DEFAULT" and get_params["accelerator"] == "NONE"
    assert get_params["shape"] == "hm" and get_params["nbh"] == nbh
    assert api.session.calls[1][2]["headers"]["X-Goog-Colab-Token"] == "xsrf"


def test_assign_standard_omits_shape():
    api = api_with([FakeResponse(200, {"token": "xsrf"}), FakeResponse(200, {"endpoint": "e"})])
    api.assign(shape="standard")
    assert "shape" not in api.session.calls[0][2]["params"]


def test_assign_adopts_existing_runtime():
    api = api_with([FakeResponse(200, {"endpoint": "m-s-old"})])
    response, _ = api.assign()
    assert response["endpoint"] == "m-s-old" and len(api.session.calls) == 1


def test_assign_reconciles_after_ambiguous_post():
    api = api_with([
        FakeResponse(200, {"token": "t1"}),
        requests.ReadTimeout("slow"),          # POST lost: may have landed
        FakeResponse(200, {"endpoint": "m-s-landed"}),  # re-GET with the same nbh adopts it
    ], retries=1)
    # The network error inside _request is retried at the transport level only for
    # GETs that set retry=True; the POST is retry=False and surfaces as GcError(network).
    response, _ = api.assign()
    assert response["endpoint"] == "m-s-landed"
    assert api.session.calls[0][2]["params"]["nbh"] == api.session.calls[2][2]["params"]["nbh"]


def test_assign_412_maps_to_too_many():
    api = api_with([FakeResponse(200, {"token": "t"}), FakeResponse(412, "")])
    with pytest.raises(ColabApiError) as caught:
        api.assign()
    assert caught.value.reason == "too_many_assignments"


def test_retryable_get_then_success():
    api = api_with([FakeResponse(503, ""), FakeResponse(200, {"assignments": []}),
                    FakeResponse(200, {"currentBalance": 1.0, "consumptionRateHourly": 0})])
    assert api.assignments() == []


def test_unassign_404_is_unproven_not_released():
    # A 404 may mean "already gone" or "route moved": the caller must confirm.
    api = api_with([FakeResponse(404, "")])
    assert api.unassign("m-s-gone") is None


def test_unassign_retries_5xx_post():
    api = api_with([FakeResponse(200, {"token": "t"}), FakeResponse(503, ""), FakeResponse(200, {})])
    assert api.unassign("m-s-1") is True


def test_assign_final_reconcile_adopts_landed_runtime():
    api = api_with([
        FakeResponse(200, {"token": "t1"}), FakeResponse(502, ""),          # attempt 1
        FakeResponse(200, {"token": "t2"}), FakeResponse(502, ""),          # attempt 2 (retries=1)
        FakeResponse(200, {"endpoint": "m-s-late"}),                         # last-word reconcile
    ], retries=1)
    response, _ = api.assign()
    assert response["endpoint"] == "m-s-late"


def test_find_returns_none_without_endpoint():
    api = api_with([FakeResponse(200, {"token": "x"})])
    assert api.find("nbh") is None


def test_unknown_shape_refused():
    with pytest.raises(GcError):
        api_with([]).assign(shape="huge")


def test_keep_alive_read_timeout_counts_as_ok():
    api = api_with([])

    class Slow:
        def get(self, *a, **k):
            raise requests.ReadTimeout()

    api.session = Slow()
    assert api.keep_alive("m-s-1") == "unknown"


def test_error_body_is_shortened():
    error = ColabApiError("GET", colab.COLAB + "/tun/m/ccu-info", 500, "x" * 5000)
    assert len(error.details["body"]) < 700 and error.reason == "provider_error"


def test_unassign_accepts_204():
    # Observed live: POST /tun/m/unassign/<endpoint> answers 204 No Content.
    api = api_with([FakeResponse(200, {"token": "t"}), FakeResponse(204, "")])
    assert api.unassign("m-s-1") is True


def test_a_404_after_a_failed_release_request_is_released_not_gone():  # H5
    # The first POST took effect but answered 5xx (or its reply was lost): the retry finds nothing to release.
    api = api_with([FakeResponse(200, {"token": "t"}), FakeResponse(503, ""), FakeResponse(404, "")])
    assert api.unassign("m-s-1") is True
    api = api_with([FakeResponse(200, {"token": "t"}), requests.ConnectionError("reset"), FakeResponse(404, "")])
    assert api.unassign("m-s-1") is True
    api = api_with([FakeResponse(200, {"token": "t"}), FakeResponse(404, "")])
    assert api.unassign("m-s-1") is None  # a first 404 stays unproven

    public = colab.PublicApi.__new__(colab.PublicApi)
    public.quota_project, public.retries = "q", 2
    public.session = FakeSession([FakeResponse(503, ""), FakeResponse(404, "")])
    assert public.unassign("m-s-1", runtime_id="r1") is True
    public.session = FakeSession([FakeResponse(404, "")])
    assert public.unassign("m-s-1", runtime_id="r1") is None


def test_a_release_retry_honours_retry_after_and_a_429_releases_nothing(monkeypatch):  # I4
    slept = []
    monkeypatch.setattr(colab.time, "sleep", slept.append)
    public = colab.PublicApi.__new__(colab.PublicApi)
    public.quota_project, public.retries = "q", 2
    # A 429 was refused unprocessed: a 404 after it is as unproven as a first one.
    public.session = FakeSession([FakeResponse(429, "", headers={"Retry-After": "7"}), FakeResponse(404, "")])
    assert public.unassign("m-s-1", runtime_id="r1") is None and slept == [7.0]
    public.session = FakeSession([FakeResponse(429, "", headers={"Retry-After": "9999"}), FakeResponse(503, ""),
                                  FakeResponse(404, "")])
    assert public.unassign("m-s-1", runtime_id="r1") is True and slept[1] == 120.0  # bounded
    public.session = FakeSession([FakeResponse(429, ""), FakeResponse(204, "")])
    assert public.unassign("m-s-1", runtime_id="r1") is True and slept[-1] == 3
