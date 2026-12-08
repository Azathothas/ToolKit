import json

import pytest

from gcprofile.cli import _command_index, _split


def test_list_empty_text(run_cli):
    code, out, err, _ = run_cli("list")
    assert code == 0
    assert "No profiles" in out


def test_default_command_is_list(run_cli, two_profiles):
    code, out, _, _ = run_cli()
    assert code == 0 and "alpha" in out and "beta" in out


def test_list_json_shape(run_cli, two_profiles):
    code, _, _, data = run_cli("list", json_out=True)
    assert code == 0 and data["ok"] is True
    assert [p["name"] for p in data["profiles"]] == ["alpha", "beta"]
    assert data["profiles"][0]["default"] is True
    assert data["profiles"][0]["signedIn"] is False


def test_add_set_use_remove_cycle(run_cli):
    assert run_cli("add", "work", "--email", "w@example.com", "--alias", "w,wk")[0] == 0
    assert run_cli("add", "home", "--alias", "h")[0] == 0
    code, _, _, data = run_cli("show", "wk", json_out=True)
    assert data["name"] == "work" and data["aliases"] == ["w", "wk"] and data["default"] is True
    run_cli("set", "work", "--remove-alias", "w", "--alias", "x", "--notes", "n", "--quota-project", "proj-1")
    _, _, _, data = run_cli("show", "work", json_out=True)
    assert data["aliases"] == ["wk", "x"] and data["notes"] == "n" and data["quotaProject"] == "proj-1"
    run_cli("set", "work", "--quota-project", "")
    _, _, _, data = run_cli("show", "work", json_out=True)
    assert data["quotaProject"] is None
    assert run_cli("use", "h")[0] == 0
    _, _, _, data = run_cli("list", json_out=True)
    assert data["default"] == "home"
    assert run_cli("remove", "home")[0] == 0
    _, _, _, data = run_cli("list", json_out=True)
    assert data["default"] == "work"


def test_add_duplicate_fails_with_reason(run_cli):
    run_cli("add", "work")
    code, _, _, data = run_cli("add", "work", json_out=True)
    assert code == 1 and data["ok"] is False and data["error"]["reason"] == "profile_exists"


def test_add_reserved_name_refused(run_cli):
    code, _, _, data = run_cli("add", "list", json_out=True)
    assert code == 1 and data["error"]["reason"] == "config_invalid"


def test_usage_error_exits_2(run_cli):
    code, _, err, _ = run_cli("show", "--bogus-flag")
    assert code == 2 and "unrecognized" in err


def test_usage_error_json(run_cli):
    code, _, _, data = run_cli("frobnicate", json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage"


def test_global_flags_after_command(run_cli, two_profiles):
    code, _, _, data = run_cli("show", "-p", "beta", json_out=True)
    assert code == 0 and data["name"] == "beta"


def test_rename_moves_and_reseals(run_cli, two_profiles):
    from gcprofile.config import profile_dir
    from gcprofile.secrets import SecretStore

    from gcprofile.config import ensure_profile_layout

    SecretStore(ensure_profile_layout("beta")).put("token", b'{"x": 1}')
    code, _, _, _ = run_cli("rename", "beta", "delta")
    assert code == 0
    assert not profile_dir("beta").exists()
    assert SecretStore(profile_dir("delta")).get("token") == b'{"x": 1}'


def test_remove_purge_deletes_dir(run_cli, two_profiles):
    from gcprofile.config import ensure_profile_layout, profile_dir

    ensure_profile_layout("beta")
    code, _, _, data = run_cli("remove", "beta", "--purge", json_out=True)
    assert code == 0 and data["purged"] is True and not profile_dir("beta").exists()


def test_ledger_records_profile_changes(run_cli):
    run_cli("add", "work")
    _, _, _, data = run_cli("ledger", json_out=True)
    assert any(e["event"] == "profile.change" and e["profile"] == "work" for e in data["entries"])


def test_path_json(run_cli, two_profiles):
    _, _, _, data = run_cli("path", "alpha", json_out=True)
    assert data["home"].endswith("home") and "alpha" in data["dir"]


def test_whoami_not_signed_in(run_cli, two_profiles):
    code, _, _, data = run_cli("whoami", json_out=True)
    assert code == 1 and data["profiles"][0]["error"]["reason"] == "auth_required"


def test_usage_not_signed_in(run_cli, two_profiles):
    code, _, _, data = run_cli("usage", json_out=True)
    assert code == 1 and data["profiles"][0]["ok"] is False


def test_colab_passthrough_requires_args(capsys, two_profiles):
    from gcprofile.cli import main

    # Everything after `colab` belongs to the official CLI, so --json goes first.
    assert main(["--json", "colab"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "usage"


def test_version_json(run_cli):
    code, _, _, data = run_cli("version", json_out=True)
    assert code == 0 and data["googleColabCli"] == "0.8.1"


@pytest.mark.parametrize("argv, expected", [
    (["-p", "x", "colab", "sessions"], 2),
    (["--json", "sh", "dev", "--", "echo", "colab"], 1),
    (["--config", "c.json", "list"], 2),
    (["-q"], None),
])
def test_command_index(argv, expected):
    assert _command_index(argv) == expected


def test_split():
    assert _split(["a,b", " c ", "a"]) == ["a", "b", "c"]


def test_doctor_offline_json(run_cli, two_profiles):
    code, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert code == 0
    names = [c["check"] for c in data["checks"]]
    assert "google-colab-cli" in names and "profile alpha" in names
