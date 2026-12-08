"""The audit's failure modes, pinned down: Colab changing shape, throttling, and secrets in errors."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from gcprofile import colab, throttle
from gcprofile.colab import Assignment, ColabApi, ColabApiError, PublicApi, runtime_id_for
from gcprofile.config import Config
from gcprofile.errors import GcError, redact

from test_colab import FakeResponse, FakeSession, api_with


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(colab.time, "sleep", lambda _s: None)


# ---- strict decoding: a changed shape must never read as "no runtimes" ------------------------

@pytest.mark.parametrize("body", [{"items": []}, {"assignments": "nope"}, ["x"]])
def test_listing_in_unexpected_shape_raises(body):
    api = api_with([FakeResponse(200, body)])
    with pytest.raises(GcError) as caught:
        api.assignments()
    assert caught.value.reason == "schema_changed"


def test_listing_item_without_endpoint_or_url_raises():
    api = api_with([FakeResponse(200, {"assignments": [{"variant": 0}]})])
    with pytest.raises(GcError) as caught:
        api.assignments()
    assert caught.value.reason == "schema_changed"


def test_empty_listing_is_empty_when_the_meter_agrees():
    assert api_with([FakeResponse(200, {}), FakeResponse(200, {"consumptionRateHourly": 0})]).assignments() == []
    assert api_with([FakeResponse(200, {"assignments": []}),
                     FakeResponse(200, {"assignmentsCount": 0, "currentBalance": 1})]).assignments() == []


@pytest.mark.parametrize("meter", [FakeResponse(200, {"currentBalance": 1, "assignmentsCount": 2}),
                                   FakeResponse(500, "")])
def test_empty_listing_the_meter_contradicts_is_unverified(meter):
    # A degraded edge answering an empty 2xx must not read as "nothing to release".
    api = api_with([FakeResponse(200, ""), meter], retries=0)
    with pytest.raises(GcError) as caught:
        api.assignments()
    assert caught.value.reason == "listing_unverified"


def test_public_empty_listing_without_a_meter_is_empty():
    api = public_with([FakeResponse(200, {}), FakeResponse(404, "")])
    assert api.assignments() == []


def test_meter_without_known_fields_raises():
    api = api_with([FakeResponse(200, {"balanceV2": 3})])
    with pytest.raises(GcError) as caught:
        api.ccu_info()
    assert caught.value.reason == "meter_schema_changed"


def test_xssi_variants_are_stripped():
    assert colab._decode(")]}'\n{\"a\": 1}") == {"a": 1}
    assert colab._decode(")]}',\n{\"a\": 2}") == {"a": 2}


# ---- distinct failure reasons ---------------------------------------------------------------

class Headers(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def test_assign_503_html_is_throttled_and_not_retried():
    html = "<!DOCTYPE html><html><title>Error 503 (Service Unavailable)!!1</title></html>"
    api = api_with([
        FakeResponse(200, {"token": "t"}),
        FakeResponse(503, html, Headers({"Content-Type": "text/html; charset=UTF-8"})),
        FakeResponse(200, {"token": "again"}),  # the one reconcile GET with the same nbh: nothing landed
    ])
    with pytest.raises(ColabApiError) as caught:
        api.assign()
    assert caught.value.reason == "throttled"
    assert caught.value.details["title"].startswith("Error 503") and "body" not in caught.value.details
    assert [c[0] for c in api.session.calls] == ["GET", "POST", "GET"]  # no second POST


def test_error_info_reason_gets_its_own_slug():
    body = json.dumps({"error": {"code": 403, "details": [{"reason": "SERVICE_DISABLED"}]}})
    error = ColabApiError("GET", colab.PUBLIC_API + "/runtimes", 403, body)
    assert error.reason == "public_api_disabled" and error.details["errorInfo"] == "SERVICE_DISABLED"


def test_redirect_to_sign_in_is_auth_redirect():
    error = ColabApiError("GET", colab.COLAB + "/tun/m/assignments", 302, "",
                          headers=Headers({"Location": "https://accounts.google.com/ServiceLogin"}))
    assert error.reason == "auth_redirect"


def test_keep_alive_redirect_is_not_ok():
    api = api_with([])

    class Redirecting:
        def get(self, *a, **k):
            return FakeResponse(302, "")

    api.session = Redirecting()
    assert api.keep_alive("m-s-1") == "redirected"


# ---- two signals before "gone" ------------------------------------------------------------------

OTHER = {"assignments": [{"endpoint": "m-s-other", "runtimeProxyInfo": {"url": "https://o"}}]}


def test_confirm_gone_refuses_when_meter_disagrees(monkeypatch):
    api = api_with([FakeResponse(200, OTHER),
                    FakeResponse(200, {"currentBalance": 1, "consumptionRateHourly": 0.08, "assignmentsCount": 2})])
    monkeypatch.setattr(api, "proxy_alive", lambda *a: None)
    assert api.confirm_gone(endpoint="m-s-1") is False


def test_confirm_gone_is_unknown_without_a_meter(monkeypatch):
    api = api_with([FakeResponse(200, OTHER), FakeResponse(500, "")], retries=0)
    monkeypatch.setattr(api, "proxy_alive", lambda *a: None)
    assert api.confirm_gone(endpoint="m-s-1") is None


def test_confirm_gone_when_proxy_is_dead(monkeypatch):
    api = api_with([FakeResponse(200, {"assignments": []}), FakeResponse(200, {"consumptionRateHourly": 0})])
    monkeypatch.setattr(api, "proxy_alive", lambda *a: False)
    assert api.confirm_gone(endpoint="m-s-1", url="https://x", token="t") is True


@pytest.mark.parametrize("status, alive", [(200, True), (404, False), (410, False), (401, None), (403, None),
                                           (502, None), (503, None)])
def test_proxy_alive_only_404_410_mean_gone(monkeypatch, status, alive):
    # 401/403 is what an expired proxy token gets; 5xx a busy edge: neither proves "gone".
    monkeypatch.setattr(colab.requests, "get", lambda *a, **k: FakeResponse(status, ""))
    assert api_with([]).proxy_alive("https://x", "t") is alive


def test_proxy_alive_skips_an_expired_token(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("an expired token must not be tried")

    monkeypatch.setattr(colab.requests, "get", boom)
    expired = datetime.now(timezone.utc) - timedelta(minutes=1)
    assert api_with([]).proxy_alive("https://x", "t", expired) is None


def test_confirm_gone_false_while_listed():
    item = {"endpoint": "m-s-1", "runtimeProxyInfo": {"url": "https://u"}}
    api = api_with([FakeResponse(200, {"assignments": [item]})])
    assert api.confirm_gone(endpoint="m-s-1") is False


def test_verify_gone_needs_proof_after_404(monkeypatch):
    from gcprofile import runtimes

    api = api_with([FakeResponse(200, OTHER)] * 20)
    monkeypatch.setattr(api, "proxy_alive", lambda *a: True)  # still answering
    import time as real_time

    clock = iter(range(0, 10000, 10))
    monkeypatch.setattr(real_time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(real_time, "sleep", lambda s: None)
    assert runtimes.verify_gone(api, endpoint="m-s-1", released=None, url="u", token="t", wait=30) is None


def test_release_tracked_keeps_ledger_open_without_proof(two_profiles, monkeypatch):
    from gcprofile import ledger, runtimes

    profile = Config.load().resolve("alpha")
    ledger.record("runtime.create", profile="alpha", endpoint="m-s-9", key="m-s-9")

    class Api:
        backend = "tunnel"

        def unassign(self, endpoint, runtime_id=None):
            return None  # 404: unproven

    monkeypatch.setattr(runtimes, "verify_gone", lambda *a, **k: None)
    result = runtimes.release_tracked(Api(), profile, "m-s-9", name=None)
    assert result["error"]["reason"] == "release_unverified"
    assert any(i.get("endpoint") == "m-s-9" for i in ledger.open_items())


# ---- per-account budget and cooldown -------------------------------------------------------------

def test_budget_counts_recent_assigns_per_profile(two_profiles, monkeypatch):
    from gcprofile import ledger

    monkeypatch.setenv("GC_PROFILE_ASSIGN_BUDGET", "3")
    profile = Config.load().resolve("alpha")
    for _ in range(3):
        ledger.record("runtime.create", profile="alpha", endpoint="e", key="e")
    ledger.record("runtime.create", profile="beta", endpoint="f", key="f")
    with pytest.raises(GcError) as caught:
        throttle.check(profile)
    assert caught.value.reason == "assign_budget_exhausted" and caught.value.details["retryAfterSeconds"] > 0
    throttle.check(Config.load().resolve("beta"))  # the other account is unaffected


def test_cooldown_blocks_then_doubles_then_clears(two_profiles):
    profile = Config.load().resolve("alpha")
    first = throttle.note_throttled(profile)
    assert first["seconds"] == 30 * 60  # observed throttles lasted 9-27 min
    with pytest.raises(GcError) as caught:
        throttle.check(profile)
    assert caught.value.reason == "throttled"
    assert throttle.note_throttled(profile)["seconds"] == 60 * 60
    throttle.note_success(profile)
    throttle.check(profile)


def test_assign_tracked_records_throttle_and_cooldown(two_profiles):
    from gcprofile import ledger, runtimes

    profile = Config.load().resolve("alpha")

    class Api:
        backend = "tunnel"

        def ccu_info(self):
            return {"assignmentsCount": 0}

        def assign(self, shape, nbh):
            raise GcError("throttled", "503")

        def find(self, nbh, shape):
            return None

    with pytest.raises(GcError):
        runtimes.assign_tracked(Api(), profile, shape="standard", name="x", purpose="test")
    assert throttle.state(profile)["cooldownUntil"]
    assert ledger.entries()[-1]["reason"] == "throttled"


def test_up_profiles_fails_over(two_profiles, monkeypatch, capsys):
    from gcprofile import runtimes
    from gcprofile.cli import main

    calls = []

    def fake_up_one(profile, name, shape, args, out):
        calls.append(profile.name)
        if profile.name == "alpha":
            raise GcError("throttled", "alpha is throttled")
        return {"profile": profile.name, "name": name, "changed": True, "endpoint": "m-s-b", "shape": shape}

    monkeypatch.setattr(runtimes, "_up_one", fake_up_one)
    code = main(["up", "dev", "--profiles", "a-pro,b", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 0 and calls == ["alpha", "beta"]
    assert data["profile"] == "beta" and data["skippedProfiles"] == [{"profile": "alpha", "reason": "throttled"}]


# ---- public backend --------------------------------------------------------------------------------

def public_with(replies):
    api = PublicApi.__new__(PublicApi)
    api.session = FakeSession(replies)
    api.quota_project = "proj-1"
    api.retries = 1
    return api


RUNTIME = {"name": "runtimes/r-1234", "runtimeSpec": {"variant": "VARIANT_CPU", "accelerator": "NONE",
                                                      "shape": "SHAPE_HIGHMEM"},
           "connectionInfo": {"url": "https://x.colab.dev", "token": "T", "expireTime": "2099-01-01T00:00:00Z"}}


def test_public_listing_maps_runtimes_and_sends_quota_project():
    api = public_with([FakeResponse(200, {"runtimes": [RUNTIME]})])
    item = api.assignments()[0]
    assert (item.endpoint, item.runtime_id, item.shape, item.variant) == ("r-1234", "r-1234", "highmem", "cpu")
    assert api.session.calls[0][2]["headers"]["X-Goog-User-Project"] == "proj-1"


def test_public_assign_polls_operation_until_done():
    api = public_with([
        FakeResponse(200, {"name": "operations/op1", "done": False}),
        FakeResponse(200, {"name": "operations/op1", "done": True, "response": RUNTIME}),
    ])
    response, nbh = api.assign(shape="highmem")
    assert response["runtimeId"] == "r-1234" and response["runtimeProxyInfo"]["url"] == "https://x.colab.dev"
    method, url, kwargs = api.session.calls[0]
    assert method == "POST" and kwargs["params"]["runtimeId"] == runtime_id_for(nbh)
    assert json.loads(kwargs["data"])["runtimeSpec"]["shape"] == "SHAPE_HIGHMEM"
    assert api.session.calls[1][1].endswith("/v1/operations/op1:wait")


def test_public_assign_maps_failed_precondition():
    api = public_with([FakeResponse(200, {"name": "operations/op", "done": True,
                                          "error": {"code": 9, "message": "too many"}})])
    with pytest.raises(GcError) as caught:
        api.assign()
    assert caught.value.reason == "too_many_assignments"


def test_public_unassign_deletes_by_runtime_id():
    api = public_with([FakeResponse(200, {})])
    assert api.unassign("m-s-x", runtime_id="r-1234") is True
    method, url, kwargs = api.session.calls[0]
    assert method == "DELETE" and url.endswith("/runtimes/r-1234") and "allowMissing" not in kwargs["params"]


def test_public_unassign_404_is_unproven():
    # DELETE ?allowMissing=true answered success for ids that never existed (a tunnel runtime's).
    assert public_with([FakeResponse(404, "")]).unassign("x", runtime_id="r-1") is None


def test_runtime_id_matches_nbh_uuid():
    import uuid

    from gcprofile.colab import notebook_hash

    value = uuid.uuid4()
    assert runtime_id_for(notebook_hash(value)) == f"r-{value}"


def test_api_for_picks_backend(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    monkeypatch.setattr(colab.ColabApi, "__init__", lambda self, *a, **k: setattr(self, "session", None))
    monkeypatch.setenv("GC_PROFILE_BACKEND", "public")
    assert isinstance(colab.api_for(profile, credentials=object()), PublicApi)
    monkeypatch.setenv("GC_PROFILE_BACKEND", "tunnel")
    assert type(colab.api_for(profile, credentials=object())) is ColabApi
    with pytest.raises(GcError):
        colab.api_for(profile, credentials=object(), backend="carrier-pigeon")


# ---- secrets never reach output -----------------------------------------------------------------

def test_redaction_of_tokens_in_errors():
    text = ("GET https://x.colab.dev/api/contents/a?authuser=0&colab-runtime-proxy-token=SECRET123 failed; "
            "Authorization: Bearer ya29.abcdefghijkl tskey-auth-kAbC123-xyz {\"refresh_token\": \"1//0gabcdefghijklmnopqrstuv\"}")
    cleaned = redact(text)
    for secret in ("SECRET123", "ya29.abcdefghijkl", "tskey-auth-kAbC123", "1//0gabcdefghijklmnopqrstuv"):
        assert secret not in cleaned
    error = GcError("x", text, details={"body": text, "nested": [text]})
    assert "SECRET123" not in json.dumps(error.as_dict())


def test_internal_error_output_is_redacted(capsys, monkeypatch, two_profiles):
    from gcprofile import cli

    def boom(args, out):
        raise RuntimeError("leak colab-runtime-proxy-token=TOPSECRET in a URL")

    monkeypatch.setitem(cli.HANDLERS, "list", boom)
    cli.main(["list", "--json"])
    assert "TOPSECRET" not in capsys.readouterr().out


# ---- uploads replace, never append ------------------------------------------------------------------

def test_upload_chunks_start_with_one(two_profiles, monkeypatch):
    import io

    from gcprofile import runtimes

    sent = []

    class Client:
        def _request(self, method, path, params=None, json_data=None):
            sent.append(json_data["chunk"])

    monkeypatch.setattr(runtimes, "_contents", lambda p, n: Client())
    monkeypatch.setattr(runtimes, "UPLOAD_CHUNK", 4)
    profile = Config.load().resolve("alpha")
    runtimes.upload_stream(profile, "dev", "content/x", io.BytesIO(b"abc"), 3)
    assert sent == [1]
    sent.clear()
    runtimes.upload_stream(profile, "dev", "content/x", io.BytesIO(b"abcdefghij"), 10)
    assert sent == [1, 2, -1]


# ---- the official CLI gets the quota project and never self-updates ------------------------------

def test_keyring_injects_quota_project(tmp_path, monkeypatch):
    from gcprofile.keyring_backend import PROFILE_DIR_ENV, ProfileKeyring
    from gcprofile.secrets import SecretStore

    monkeypatch.setenv(PROFILE_DIR_ENV, str(tmp_path))
    SecretStore(tmp_path).put("token", b'{"refresh_token": "r"}')
    monkeypatch.setenv("GOOGLE_CLOUD_QUOTA_PROJECT", "proj-9")
    assert json.loads(ProfileKeyring().get_password("google-colab-cli", "oauth_token"))["quota_project_id"] == "proj-9"


def test_colab_update_passthrough_is_blocked(two_profiles):
    from gcprofile import upstream

    with pytest.raises(GcError) as caught:
        upstream.exec_passthrough(Config.load().resolve("alpha"), ["update"])
    assert caught.value.reason == "blocked_command"


def test_profile_env_isolates_gcloud(two_profiles):
    from gcprofile import upstream
    from gcprofile.config import profile_home

    env = upstream.profile_env(Config.load().resolve("alpha"))
    assert env["CLOUDSDK_CONFIG"].startswith(str(profile_home("alpha")))


def test_reserved_word_in_existing_file_still_loads(isolated):
    isolated.write_text(json.dumps({"profiles": {"adopt": {"aliases": []}}}))
    assert "adopt" in Config.load().profiles  # a future command word must not lock users out


def test_oauth_client_override(tmp_path, monkeypatch):
    from gcprofile import compat

    client = {"installed": {"client_id": "mine", "client_secret": "s", "auth_uri": "a", "token_uri": "t"}}
    path = tmp_path / "client.json"
    path.write_text(json.dumps(client))
    monkeypatch.setenv("GC_PROFILE_OAUTH_CLIENT", str(path))
    assert compat.oauth_client_config()["installed"]["client_id"] == "mine" and compat.using_own_client()


def test_blocked_client_is_not_token_revoked():
    from gcprofile import oauth

    assert oauth._client_blocked(Exception("('invalid_client: The OAuth client was deleted.')"))
    assert not oauth._client_blocked(Exception("invalid_grant: Token has been expired or revoked."))


def test_tailscale_pin_override(monkeypatch):
    from gcprofile import tailscale

    monkeypatch.setenv("GC_PROFILE_TAILSCALE_VERSION", "9.9.9")
    release = tailscale.pin()
    assert release["version"] == "9.9.9" and release["sha256"] == {}  # moved without checksums: refused
    monkeypatch.setenv("GC_PROFILE_TAILSCALE_SHA256_AMD64", "ab" * 32)
    assert tailscale.pin()["sha256"] == {"amd64": "ab" * 32}
