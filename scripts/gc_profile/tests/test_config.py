import json

import pytest

from gcprofile.config import Config, data_dir, ensure_profile_layout, profile_home, validate
from gcprofile.errors import GcError, UsageError


def test_missing_file_is_empty(isolated):
    config = Config.load()
    assert config.profiles == {}
    assert config.default is None
    assert config.digest is None


def test_resolve_by_name_alias_email_case_insensitive(two_profiles):
    config = Config.load()
    assert config.resolve("ALPHA").name == "alpha"
    assert config.resolve("A-Pro").name == "alpha"
    assert config.resolve("Beta@Example.com").name == "beta"
    assert config.resolve(None).name == "alpha"


def test_resolve_env_overrides_default(two_profiles, monkeypatch):
    monkeypatch.setenv("GC_PROFILE", "b")
    assert Config.load().resolve(None).name == "beta"


def test_resolve_unknown_lists_known(two_profiles):
    with pytest.raises(GcError) as caught:
        Config.load().resolve("nope")
    assert caught.value.reason == "profile_not_found"
    assert "alpha" in caught.value.message and "beta" in caught.value.message


def test_resolve_without_default_and_several_profiles(two_profiles):
    data = json.loads(two_profiles.read_text())
    data["default"] = None
    two_profiles.write_text(json.dumps(data))
    with pytest.raises(UsageError):
        Config.load().resolve(None)


def test_single_profile_is_implicit_default(isolated):
    isolated.write_text(json.dumps({"version": 1, "profiles": {"solo": {"aliases": []}}}))
    assert Config.load().resolve(None).name == "solo"


@pytest.mark.parametrize("profiles, fragment", [
    ({"bad name": {}}, "name must match"),
    ({"list": {}}, "reserved"),
    ({"x": {"aliases": ["y"]}, "y": {}}, "already used"),
    ({"x": {"email": "e@x.com"}, "z": {"email": "E@X.com"}}, "already used"),
    ({"x": {"email": "not-an-email"}}, "not an email"),
    ({"x": {"aliases": "nope"}}, "list of strings"),
    ({"x": {"aliases": ["all"]}}, "unreserved"),
    ({"sh": {}}, "reserved"),
    ({"x.": {}}, "name must match"),
])
def test_validate_rejects(profiles, fragment):
    problems = validate({"profiles": profiles})
    assert any(fragment in p for p in problems), problems


def test_default_must_exist():
    assert any("default" in p for p in validate({"profiles": {"a": {}}, "default": "b"}))


def test_newer_schema_is_refused(isolated):
    isolated.write_text(json.dumps({"version": 99, "profiles": {}}))
    with pytest.raises(GcError) as caught:
        Config.load()
    assert caught.value.reason == "config_newer"


def test_invalid_file_is_refused_not_rewritten(isolated):
    isolated.write_text(json.dumps({"profiles": {"a": {"aliases": ["b"]}, "b": {}}}))
    before = isolated.read_bytes()
    with pytest.raises(GcError):
        Config.load()
    assert isolated.read_bytes() == before


def test_save_preserves_unknown_keys_and_backs_up(two_profiles):
    config = Config.load()
    config.profiles["alpha"]["notes"] = "hello"
    assert config.save("test") is True
    data = json.loads(two_profiles.read_text())
    assert data["profiles"]["beta"]["custom"] == {"kept": True}
    assert data["profiles"]["alpha"]["notes"] == "hello"
    backups = list((data_dir() / "backups").glob("gc_profiles.*.test.json"))
    assert len(backups) == 1
    # an unchanged save touches nothing
    assert Config.load().save("noop") is False


def test_save_detects_concurrent_edit(two_profiles):
    first = Config.load()
    second = Config.load()
    first.profiles["alpha"]["notes"] = "one"
    first.save("one")
    second.profiles["alpha"]["notes"] = "two"
    with pytest.raises(GcError) as caught:
        second.save("two")
    assert caught.value.reason == "config_changed"


def test_add_first_profile_becomes_default(isolated):
    config = Config.load()
    config.add("first", email=None, aliases=["f"])
    config.save("add")
    assert Config.load().default == "first"


def test_remove_moves_default(two_profiles):
    config = Config.load()
    config.remove("alpha")
    config.save("rm")
    assert Config.load().default == "beta"


def test_rename_keeps_order_and_default(two_profiles):
    config = Config.load()
    config.rename("alpha", "gamma")
    config.save("rename")
    reloaded = Config.load()
    assert list(reloaded.profiles) == ["gamma", "beta"]
    assert reloaded.default == "gamma"


def test_layout_pins_upstream_settings(two_profiles):
    root = ensure_profile_layout("alpha")
    settings = profile_home("alpha") / ".config" / "colab-cli" / "settings.json"
    assert json.loads(settings.read_text())["enable_update_check"] is False
    assert (root / "secrets").is_dir()
    # idempotent
    ensure_profile_layout("alpha")
