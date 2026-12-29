# SPDX-License-Identifier: 0BSD
import json

from dot_bridge import cli, runtime_env


def test_local_doctor_reads_once(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    reads = []
    real = Path.is_file

    def count(path):
        if path == tmp_path / "auth.json":
            reads.append(path)
        return real(path)

    monkeypatch.setattr(Path, "is_file", count)
    probes = []
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **k: probes.append(1) or [])
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "post-install" in report["auth"]["error"]
    assert len(reads) == len(probes) == 1


def test_local_scope_does_not_probe_for_login(tmp_path, monkeypatch):
    from dot_bridge import dot_limits

    def unexpected():
        raise AssertionError("discarded errors must not start a process")

    monkeypatch.setattr(runtime_env, "find_codex_binary", unexpected)
    assert dot_limits.scope(tmp_path) is None


def test_contract_stdout_is_a_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: None)
    assert cli.main(["--codex-home", str(tmp_path), "contract"]) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["next_command"] in err


def test_copy_tries_each_configured_destination(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext

    from dot_bridge import compute_copy

    monkeypatch.setattr(compute_copy, "routes", lambda manager: nullcontext((lambda end: [], [])))

    def transfer(ends, *args, **kwargs):
        if ends[1].host == "bad.dbr":
            raise OSError("route failed")
        return {"bytes": 1}

    monkeypatch.setattr(compute_copy, "transfer", transfer)
    assert (
        cli.main(
            ["--codex-home", str(tmp_path), "compute", "copy", "file", "bad.dbr:/a", "--to", "other.dbr:/b", "--json"]
        )
        == 1
    )
    rows = json.loads(capsys.readouterr().out)["receivers"]
    assert [r["exit_code"] for r in rows] == [1, 0]
    assert "route failed" in rows[0]["reason"]


def test_up_refuses_wrong_options_before_login(tmp_path, monkeypatch, capsys):
    from dot_bridge import compute_configurations

    def unexpected(*args, **kwargs):
        raise AssertionError("forecast")

    monkeypatch.setattr(compute_configurations, "forecast", unexpected)
    for args, expected in [
        (["work", "--over", "0"], "--over"),
        (["work", "work"], "distinct"),
        (["work", "--plain", "--size", "2v2g2d"], "--size"),
        (["work", "--ttl", "0"], "TTL"),
        (["work", "--size", "bad"], "size"),
        (["work", "--setup", str(tmp_path / "missing")], "setup"),
        (["work", "--count", "0"], "--count"),
        (["work", "--count", "2", "--over", "1"], "--over"),
    ]:
        assert cli.main(["--codex-home", str(tmp_path), "compute", "up", *args, "--json"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert expected in data["detail"], data
        if "--count" in args:
            assert data["machines"] == []


def test_signed_out_batch_refuses_before_forecast_or_save(tmp_path, monkeypatch, capsys):
    from dot_bridge import compute_configurations, compute_fleet

    def unexpected(*args, **kwargs):
        raise AssertionError("started planning")

    monkeypatch.setattr(compute_configurations, "forecast", unexpected)
    monkeypatch.setattr(compute_fleet, "places", unexpected)
    for words in [["one", "two"], ["work", "--count", "2"]]:
        assert cli.main(["--codex-home", str(tmp_path), "compute", "up", *words, "--json"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["reason"] == "auth_error" and data["next_argv"]
        if "--count" in words:
            assert data["schema"] == "compute-fleet/1" and data["machines"] == [] and data["given_out"] == []
            assert not compute_fleet.open_lists(tmp_path)
        else:
            assert [m["name"] for m in data["machines"]] == words


def test_malformed_count_keeps_fleet_shape(tmp_path, capsys):
    for flags in [["--count", "bad"], ["--count=bad"]]:
        assert cli.main(["--codex-home", str(tmp_path), "compute", "up", "work", *flags, "--json"]) == 2
        report = json.loads(capsys.readouterr().out)
        assert report["machines"] == [] and "--count" in report["detail"]


def test_usage_uses_one_login_step(tmp_path, monkeypatch, capsys):
    probes = []

    def select():
        probes.append(1)
        return str(tmp_path / "selected client") if len(probes) == 1 else None

    monkeypatch.setattr(runtime_env, "find_codex_binary", select)
    assert cli.main(["--codex-home", str(tmp_path), "usage", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "selected client" in report["next_command"]
    assert len(probes) == 1


def test_quota_uses_one_step_per_missing_profile(tmp_path, monkeypatch, capsys):
    probes = []
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: probes.append(1) or None)
    assert cli.main(["--codex-home", str(tmp_path), "quota", "--all-profiles", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["profiles"]
    assert len(probes) == sum("next_command" in row for row in rows)


def test_models_without_defaults_still_emits_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: None)
    assert cli.main(["--codex-home", str(tmp_path), "models"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["next_command"] in err


def test_expired_doctor_scopes_recovery(tmp_path, monkeypatch, capsys):
    from conftest import write_auth_json

    home = tmp_path / "one profile"
    write_auth_json(home, exp=1)
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **kw: [])
    assert cli.main(["--codex-home", str(home), "doctor", "--local-only", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert any("expired" in item and "post-install" in item and str(home) in item for item in report["issues"])


def test_windows_step_does_not_guess_the_shell(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import post_install as post

    monkeypatch.setattr(post, "os", SimpleNamespace(name="nt"))
    home = tmp_path / "one\u2019s home"
    client = tmp_path / "a client"
    monkeypatch.delenv("MSYSTEM", raising=False)
    step = post.sign_in_step(home, client)
    assert "one\u2019\u2019s home" in step.command and step.argv[-1] in step.command
    without = [post.sign_in_step(home, binary) for binary in (client, None)]
    monkeypatch.setenv("MSYSTEM", "MINGW64")  # Handed down by any Git Bash above, whatever the person types into.
    assert [post.sign_in_step(home, binary) for binary in (client, None)] == without


def test_shell_step_runs_for_home_with_blanks(tmp_path):
    import os
    import subprocess

    import pytest

    from dot_bridge.post_install import sign_in_step

    if os.name == "nt":
        pytest.skip("POSIX shell")
    home = tmp_path / "one's home"
    client = tmp_path / "test program"
    stub = tmp_path / "dot_bridge"
    for path in (client, stub):
        path.write_text("""#!/bin/sh
printf '%s\\n' "$CODEX_HOME" "$@"
""")
        path.chmod(0o700)
    for binary, expected in [(client, [str(home), "login"]), (None, ["", "--codex-home", str(home), "post-install"])]:
        step = sign_in_step(home, binary)
        for argv in (["sh", "-c", step.command], step.argv):
            out = subprocess.check_output(argv, env={"PATH": str(tmp_path) + os.pathsep + os.defpath}, text=True)
            assert out.splitlines() == expected
