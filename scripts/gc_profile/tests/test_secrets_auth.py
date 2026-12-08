import json
import os
import threading
import urllib.request

import pytest

from gcprofile import oauth
from gcprofile.config import Config, ensure_profile_layout, profile_dir
from gcprofile.errors import AuthRequired, GcError
from gcprofile.keyring_backend import PROFILE_DIR_ENV, ProfileKeyring
from gcprofile.secrets import SecretStore


def test_secret_roundtrip_and_names(tmp_path):
    store = SecretStore(tmp_path)
    assert store.get("token") is None
    store.put("token", b"hello")
    assert store.get("token") == b"hello"
    assert store.names() == ["token"]
    raw = next((tmp_path / "secrets").iterdir()).read_bytes()
    if os.name == "nt":
        assert b"hello" not in raw  # DPAPI-sealed at rest
    assert store.delete("token") is True and store.delete("token") is False


@pytest.mark.skipif(os.name != "nt", reason="DPAPI binding is Windows-only")
def test_sealed_secret_is_bound_to_its_slot(tmp_path):
    store = SecretStore(tmp_path)
    store.put("token", b"hello")
    sealed = store._path("token")
    (tmp_path / "secrets" / "other.dpapi").write_bytes(sealed.read_bytes())
    with pytest.raises(GcError) as caught:
        store.get("other")
    assert caught.value.reason == "secret_unreadable"


def test_secret_name_validation(tmp_path):
    with pytest.raises(ValueError):
        SecretStore(tmp_path).put("../escape", b"x")


def test_keyring_backend_maps_upstream_slot(tmp_path, monkeypatch):
    monkeypatch.setenv(PROFILE_DIR_ENV, str(tmp_path))
    ring = ProfileKeyring()
    ring.set_password("google-colab-cli", "oauth_token", '{"t": 1}')
    assert SecretStore(tmp_path).get("token") == b'{"t": 1}'
    assert ring.get_password("google-colab-cli", "oauth_token") == '{"t": 1}'
    ring.set_password("other", "user", "pw")
    assert ring.get_password("other", "user") == "pw"
    ring.delete_password("other", "user")
    assert ring.get_password("other", "user") is None


def test_keyring_backend_needs_profile(monkeypatch):
    monkeypatch.delenv(PROFILE_DIR_ENV, raising=False)
    with pytest.raises(RuntimeError):
        ProfileKeyring().get_password("a", "b")


@pytest.mark.parametrize("text, code", [
    ("4/0Abc-def_GHI", "4/0Abc-def_GHI"),
    ("  4/0Abc  ", "4/0Abc"),
    ("https://sdk.cloud.google.com/applicationdefaultauthcode.html?code=4%2F0XyZ&scope=x", "4/0XyZ"),
    ("http://localhost:1234/?state=s&code=abc", "abc"),
])
def test_extract_code(text, code):
    assert oauth._extract_code(text) == code


def test_load_credentials_requires_login(two_profiles):
    profile = Config.load().resolve("alpha")
    with pytest.raises(AuthRequired):
        oauth.load_credentials(profile)


def test_complete_remote_without_pending(two_profiles):
    profile = Config.load().resolve("alpha")
    with pytest.raises(GcError) as caught:
        oauth.complete_remote(profile, "code")
    assert caught.value.reason == "no_pending_login"


def test_begin_remote_stores_pkce_and_hints_email(two_profiles):
    profile = Config.load().resolve("alpha")
    url = oauth.begin_remote(profile)
    assert "login_hint=alpha%40example.com" in url and "token_usage=remote" in url
    assert "code_challenge=" in url and "access_type=offline" in url
    pending = json.loads(SecretStore(profile_dir("alpha")).get("pending-login"))
    assert pending["verifier"] and pending["redirect"] == oauth.REMOTE_REDIRECT_URI


def test_pending_login_expires(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    oauth.begin_remote(profile)
    monkeypatch.setattr(oauth.time, "time", lambda: 10**12)
    with pytest.raises(GcError) as caught:
        oauth.complete_remote(profile, "code")
    assert caught.value.reason == "pending_login_expired"


def test_loopback_catches_code_and_checks_state(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    seen = {}
    monkeypatch.setattr(oauth, "_exchange", lambda flow, code: seen.setdefault("code", code) or "creds")

    def announce(url):
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
        redirect = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["redirect_uri"][0]

        def hit():
            urllib.request.urlopen(f"{redirect.replace('localhost', '127.0.0.1')}?state={state}&code=THECODE",
                                   timeout=10).read()
        threading.Thread(target=hit, daemon=True).start()

    import urllib.parse  # noqa: F401  (used in announce)

    result = oauth.login_loopback(profile, announce=announce, open_browser=False, timeout=20)
    assert seen["code"] == "THECODE" and result in ("creds", "THECODE")


def test_loopback_ignores_forged_state_then_accepts_real(two_profiles, monkeypatch):
    import urllib.error
    import urllib.parse

    profile = Config.load().resolve("alpha")
    seen = {}
    monkeypatch.setattr(oauth, "_exchange", lambda flow, code: seen.setdefault("code", code))

    def announce(url):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        redirect, state = query["redirect_uri"][0], query["state"][0]
        assert redirect.startswith("http://127.0.0.1:")

        def hit():
            try:
                urllib.request.urlopen(f"{redirect}?state=forged&code=EVIL", timeout=10).read()
            except urllib.error.HTTPError as error:
                seen["forged_status"] = error.code
            urllib.request.urlopen(f"{redirect}?state={state}&code=GOOD", timeout=10).read()
        threading.Thread(target=hit, daemon=True).start()

    oauth.login_loopback(profile, announce=announce, open_browser=False, timeout=20)
    assert seen == {"forged_status": 404, "code": "GOOD"}


def test_loopback_times_out_cleanly(two_profiles):
    profile = Config.load().resolve("alpha")
    with pytest.raises(GcError) as caught:
        oauth.login_loopback(profile, announce=lambda url: None, open_browser=False, timeout=1)
    assert caught.value.reason == "oauth_timeout"


class FakeCreds:
    refresh_token = "r"
    granted_scopes = list(oauth.REQUIRED_SCOPES)
    scopes = None

    def to_json(self):
        return json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s", "token": "t"})


def test_finish_refuses_other_account(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    monkeypatch.setattr(oauth, "userinfo", lambda c: oauth.Identity("mallory@example.com", "1", True))
    with pytest.raises(GcError) as caught:
        oauth.finish(profile, FakeCreds())
    assert caught.value.reason == "account_mismatch"
    assert not SecretStore(profile_dir("alpha")).exists("token")


def test_finish_saves_matching_account(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    monkeypatch.setattr(oauth, "userinfo", lambda c: oauth.Identity("Alpha@Example.com", "1", True))
    account, _ = oauth.finish(profile, FakeCreds())
    assert account["email"] == "Alpha@Example.com"
    assert SecretStore(profile_dir("alpha")).exists("token")
    assert oauth.load_account(profile)["sub"] == "1"


def test_finish_requires_colab_scope(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    monkeypatch.setattr(oauth, "userinfo", lambda c: oauth.Identity("alpha@example.com", "1", True))
    creds = FakeCreds()
    creds.granted_scopes = ["openid"]
    with pytest.raises(GcError) as caught:
        oauth.finish(profile, creds)
    assert caught.value.reason == "scope_missing"


def test_load_credentials_refuses_grant_for_another_email(two_profiles):
    from gcprofile.fsutil import write_json

    profile = Config.load().resolve("alpha")
    SecretStore(ensure_profile_layout("alpha")).put("token", FakeCreds().to_json().encode())
    write_json(oauth.account_path(profile), {"email": "someone-else@example.com"})
    with pytest.raises(GcError) as caught:
        oauth.load_credentials(profile)
    assert caught.value.reason == "account_mismatch"


def test_finish_runs_before_save_check(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    monkeypatch.setattr(oauth, "userinfo", lambda c: oauth.Identity("alpha@example.com", "1", True))

    def refuse(email):
        raise GcError("email_in_use", "taken")

    with pytest.raises(GcError):
        oauth.finish(profile, FakeCreds(), before_save=refuse)
    assert not SecretStore(profile_dir("alpha")).exists("token")


def test_logout_removes_everything(two_profiles, monkeypatch):
    profile = Config.load().resolve("alpha")
    store = SecretStore(ensure_profile_layout("alpha"))
    store.put("token", b'{"refresh_token": "r"}')
    store.put("pending-login", b"{}")
    result = oauth.logout(profile, revoke=False)
    assert result == {"removed": True, "revoked": None}
    assert store.names() == []
