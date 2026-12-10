import json
import os

import pytest

from gcprofile.cli import _command_index, _split, split_argv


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


@pytest.mark.parametrize("argv, head, tail", [
    (["sh", "dev", "--", "echo", "--json", "-p", "x"], ["sh", "dev"], ["echo", "--json", "-p", "x"]),
    (["-p", "a", "exec", "--", "print(1)"], ["-p", "a", "exec"], ["print(1)"]),
    (["exec", "dev", "-f", "x.py"], ["exec", "dev", "-f", "x.py"], None),
    (["colab", "--", "sessions", "--json"], ["colab"], ["sessions", "--json"]),
    (["colab", "sessions"], ["colab"], ["sessions"]),
    (["list", "--", "x"], ["list", "--", "x"], None),
])
def test_split_argv(argv, head, tail):
    assert split_argv(argv) == (head, tail)


def test_json_flag_inside_remote_command_is_not_ours(capsys, two_profiles):
    from gcprofile.cli import main

    code = main(["sh", "nosuch", "--", "echo", "--json"])
    captured = capsys.readouterr()
    assert code != 0 and not captured.out.lstrip().startswith("{")


def test_exec_options_after_target_are_parsed(capsys, two_profiles):
    from gcprofile.cli import build_parser

    args = build_parser().parse_args(["exec", "dev", "-f", "x.py", "--timeout", "5"])
    assert (args.target, args.file, args.timeout, args.code) == ("dev", "x.py", 5.0, [])


def test_internal_error_is_one_json_object(capsys, monkeypatch, two_profiles):
    from gcprofile import cli

    def boom(args, out):
        raise RuntimeError("kaboom")

    monkeypatch.setitem(cli.HANDLERS, "list", boom)
    assert cli.main(["list", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["reason"] == "internal" and "kaboom" in data["error"]["message"]


def test_add_sets_aside_leftover_data(run_cli, two_profiles):
    from gcprofile.config import ensure_profile_layout, profile_dir
    from gcprofile.secrets import SecretStore

    SecretStore(ensure_profile_layout("gamma")).put("token", b"old account")
    code, _, _, data = run_cli("add", "gamma", "--email", "g@example.com", json_out=True)
    assert code == 0 and data["setAside"]
    assert not SecretStore(profile_dir("gamma")).exists("token")


def test_remove_refuses_with_live_session(run_cli, two_profiles):
    from gcprofile.config import sessions_path

    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"dev": {"name": "dev", "token": "t", "url": "u", "endpoint": "m-s-1"}}))
    code, _, _, data = run_cli("remove", "alpha", json_out=True)
    assert code == 1 and data["error"]["reason"] == "profile_busy"
    code, _, _, data = run_cli("rename", "alpha", "omega", json_out=True)
    assert code == 1 and data["error"]["reason"] == "profile_busy"


def test_split():
    assert _split(["a,b", " c ", "a"]) == ["a", "b", "c"]


def test_doctor_offline_json(run_cli, two_profiles):
    code, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert code == 0
    names = [c["check"] for c in data["checks"]]
    assert "google-colab-cli" in names and "profile alpha" in names


# ---- H4: local paths under Git Bash ------------------------------------------------------------------

def test_msys_paths_get_their_windows_form():
    from gcprofile.cli import msys_path

    assert msys_path("/c/Users/user/data.tar") == "C:\\Users\\user\\data.tar"
    assert msys_path("/d") == "D:\\"
    for unchanged in ("C:/x", "rel/x", "-", "//server/share/x", "~/x"):
        assert msys_path(unchanged) == unchanged


@pytest.mark.skipif(os.name != "nt", reason="the sh launcher asks for this under Git Bash on Windows only")
def test_only_local_path_arguments_are_converted(monkeypatch):
    from argparse import Namespace

    from gcprofile.cli import native_paths

    args = Namespace(target="dev", local="/c/Users/user/x.tar", remote="/content/x", file="-", dirs=["/c/runs"])
    native_paths(args)  # not asked to: nothing changes
    assert args.local == "/c/Users/user/x.tar"
    monkeypatch.setenv("GC_PROFILE_MSYS_ARGS", "1")
    native_paths(args)
    assert (args.local, args.remote, args.file, args.dirs) == ("C:\\Users\\user\\x.tar", "/content/x", "-", ["C:\\runs"])
    assert "GC_PROFILE_MSYS_ARGS" not in os.environ  # not inherited by what gc_profile starts
