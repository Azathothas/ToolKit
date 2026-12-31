# SPDX-License-Identifier: 0BSD
import json
import os
import shutil
import subprocess

import pytest

from dot_bridge import cli, compute_session, profiles, fileio
from dot_bridge.env_access import Environments

A, B, C = ["env-" + k * 32 for k in "abc"]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    homes = [tmp_path / "one folder", tmp_path / "two folders"]
    for h in homes:
        h.mkdir()
    places = [profiles.ProfileInfo(n, h) for h, n in zip(homes, ["first", "second"])]
    monkeypatch.setattr(profiles, "discover_profiles", lambda *a, **kw: tuple(places))

    def row(alias):
        return dict(state="running", compute={"class": "dot_draft", "alias": alias})

    records = {homes[0]: {A: row("dev"), C: row(None)}, homes[1]: {B: row("dev")}}
    monkeypatch.setattr(Environments, "records", lambda self, **kw: records[self.home])
    config = tmp_path / "with blanks.conf"
    argv = ["--codex-home", str(homes[0]), "compute", "ssh-config", "--all-profiles", "--output", str(config)]
    return config, argv, records


def test_distinct_and_private(setup, capsys):
    config, argv, records = setup
    before = b"# custom\r\nHost separate\r\n    User local"
    config.write_bytes(before)
    assert cli.main([*argv, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {r["host"] for r in report["hosts"]} == {"dev-first.dbr", "dev-second.dbr", C + ".dbr"}
    first = config.read_bytes()
    assert first.endswith(before) and b"Host *.dbr" not in first
    assert cli.main(argv) == 0
    assert first == config.read_bytes()
    if os.name != "nt":
        assert config.stat().st_mode & 0o777 == 0o600
    for ssh in {shutil.which("ssh"), compute_session.compute_keys.binary("ssh")} - {None}:
        for host, worker in [("dev-first", A), ("dev-second", B), (C, C)]:
            text = subprocess.check_output(
                [ssh, "-G", "-F", str(config), host + ".dbr"], stdin=subprocess.DEVNULL, text=True, timeout=10
            )
            assert "hostname " + worker + ".dbr" in text
            assert worker + ".dbr/client" in text
            assert "compute proxy " + worker + ".dbr" in text and "compute known-host " + worker + ".dbr" in text
            assert ("one folder" if worker != B else "two folders") in text
    del records[next(iter(records))][A]
    assert cli.main(argv) == 0
    assert config.read_bytes().endswith(before) and A.encode() not in config.read_bytes()


def test_unfinished_block_is_preserved(setup):
    config, argv, _ = setup
    assert cli.main(argv) == 0
    damaged = config.read_bytes().splitlines(keepends=True)[0] + b"# manual\n"
    config.write_bytes(damaged)
    assert cli.main(argv) != 0 and config.read_bytes() == damaged


def test_failed_private_write(setup, monkeypatch):
    config, argv, _ = setup
    config.write_bytes(b"# old")
    monkeypatch.setattr(fileio, "restrict_to_owner", lambda path: False)
    assert cli.main(argv) != 0 and config.read_bytes() == b"# old"


def test_reserved_name_and_same_profile_slug(setup, monkeypatch, capsys):
    _, argv, records = setup
    one, two = records
    records[one][C]["compute"]["alias"] = "dev-first"
    monkeypatch.setattr(
        profiles,
        "discover_profiles",
        lambda *a, **kw: (
            profiles.ProfileInfo("First", one),
            profiles.ProfileInfo("first!", two),
            profiles.ProfileInfo("shared", two),
        ),
    )
    assert cli.main([*argv[:-2], "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len({r["host"] for r in report["hosts"]}) == len(report["hosts"]) == 3
    assert report["config"].count("    ProxyCommand ") == 3


def test_existing_text_on_both_sides_and_concurrent_edit(setup, monkeypatch):
    config, argv, _ = setup
    assert cli.main(argv) == 0
    before = b"# before\r\n" + config.read_bytes() + b"# after\n"
    config.write_bytes(before)
    assert cli.main(argv) == 0 and config.read_bytes() == before
    replace = fileio.atomic_replace

    def changed(*args, **kwargs):
        config.write_bytes(b"# new")
        return replace(*args, **kwargs)

    monkeypatch.setattr(fileio, "atomic_replace", changed)
    assert cli.main(argv) != 0 and config.read_bytes() == b"# new"


def test_concurrent_commands_take_the_lease_snapshot_in_write_order(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace
    from dot_bridge import compute_ssh_profiles as config

    older_read, newer_started, newer_read, release = (Event() for _ in range(4))
    path = tmp_path / "config"
    path.write_bytes(b"Host custom\n    User local\n")
    args = SimpleNamespace(name=None, route="auto", output=path, as_json=True)

    def snapshot(home, route):
        if home.name == "older":
            older_read.set()
            assert release.wait(10)
        else:
            newer_read.set()
        return f"{config.BEGIN.decode()}\nHost {home.name}\n{config.END.decode()}\n", []

    writer = config.SettingsFile.writer

    def enter_writer(settings):
        if older_read.is_set():
            newer_started.set()
        return writer(settings)

    monkeypatch.setattr(config.SettingsFile, "writer", enter_writer)

    monkeypatch.setattr(config, "config_for", snapshot)
    with ThreadPoolExecutor(2) as pool:
        older = pool.submit(config.combined, tmp_path / "older", args)
        assert older_read.wait(10)
        later = pool.submit(config.combined, tmp_path / "newer", args)
        try:
            assert newer_started.wait(10)
            assert not newer_read.is_set()
        finally:
            release.set()
        older.result()
        later.result()
    assert b"Host newer" in path.read_bytes() and path.read_bytes().endswith(b"Host custom\n    User local\n")


def test_explicit_profile_file_controls_the_combined_hosts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    primary, other = tmp_path / "primary", tmp_path / "other"
    primary.mkdir()
    other.mkdir()
    selected = tmp_path / "selected.json"
    selected.write_text(json.dumps({"profiles": {"extra": {"codexHomeDir": str(other)}}}), encoding="utf-8")
    lease = {"state": "running", "compute": {"class": "dot_draft", "alias": "dev"}}
    monkeypatch.setattr(Environments, "records", lambda manager: {A: lease} if manager.home == other else {})
    assert (
        cli.main(
            [
                "--config",
                str(selected),
                "--codex-home",
                str(primary),
                "compute",
                "ssh-config",
                "--all-profiles",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["hosts"] == [{"host": "dev.dbr", "profile": "extra", "handle": A}]


@pytest.mark.parametrize("all_profiles", [True, False])
def test_tailnet_refuses_before_writing(setup, capsys, all_profiles):
    config, argv, _ = setup
    if not all_profiles:
        argv.remove("--all-profiles")
    config.write_bytes(b"# existing")
    assert cli.main([*argv, "--route", "tailnet", "--json"]) != 0
    report = json.loads(capsys.readouterr().out)
    assert "compute ssh LEASE --route tailnet" in report["detail"]
    assert report["next_argv"][-5:] == ["compute", "ssh", "LEASE", "--route", "tailnet"]
    assert config.read_bytes() == b"# existing"


@pytest.mark.parametrize("all_profiles", [False, True])
def test_output_describes_hosts_route_and_include(setup, capsys, all_profiles):
    config, argv, records = setup
    if not all_profiles:
        argv.remove("--all-profiles")
    assert cli.main([*argv, "--route", "portal", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["file"] == str(config) and report["route"] == "portal"
    assert {r["host"] for r in report["hosts"]} >= {C + ".dbr"}
    assert report["include"] == compute_session.include_line(config)
    for rows in records.values():
        rows.clear()
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert "0 hosts" in captured.err + captured.out
