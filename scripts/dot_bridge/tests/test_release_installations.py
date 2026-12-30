# SPDX-License-Identifier: 0BSD
"""Installed Linux upgrade/rollback checks. Set DOT_BRIDGE_TEST_WHEEL and UV_CACHE_DIR (primed) to run."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import history
import pytest
import tomli_w
from conftest import write_auth_json
from test_client_entries import NAMES, saved
from test_setup_recipe import PACKAGE, TAG

from dot_bridge.runtime_env import MIN_CODEX_CLI_VERSION

WHEEL = os.environ.get("DOT_BRIDGE_TEST_WHEEL")
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not WHEEL, reason="requires Linux and a locally built test wheel"
)
WRITER = Path(__file__).with_name("release_home_writer.py")


@pytest.fixture(scope="module", params=["0.1.17", "0.1.20", "0.2.0"])
def old_source(request, tmp_path_factory):
    tree = tmp_path_factory.mktemp("release")
    root = PACKAGE.parents[1]
    history.need(TAG + request.param)
    archive = subprocess.check_output(
        ["git", "archive", TAG + request.param, "scripts/dot_bridge", "scripts/cg_profile", "skills"], cwd=root
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tree, filter="data")
    return request.param, tree / "scripts/dot_bridge"


@pytest.mark.parametrize("installer", ["install.sh", "uv"])
def test_install_and_return(tmp_path, old_source, installer):
    version, source = old_source
    uv = Path(shutil.which("uv")).resolve()
    uv_version = subprocess.check_output([uv, "--version"], text=True).split()[1]
    assert tuple(map(int, uv_version.split(".")[:2])) >= (0, 12), "Offline install.sh requires an existing uv >= 0.12"
    wheel = Path(WHEEL).resolve(strict=True)
    home = tmp_path / "home"
    profiles = {name: home / name for name in NAMES}
    for path in profiles.values():
        path.mkdir(parents=True)
    profile = profiles[NAMES[0]]
    tools = tmp_path / "tools"
    bins = tmp_path / "bin"
    bins.mkdir()
    codex = bins / "codex"
    codex.write_text(f'#!/bin/sh\n[ "$1" = "--version" ] || exit 1\necho "codex-cli {MIN_CODEX_CLI_VERSION}"\n')
    codex.chmod(0o755)
    env = {
        "HOME": str(home),
        "CODEX_HOME": str(profile),
        "TMPDIR": str(tmp_path),
        "DOT_BRIDGE_CODEX_BIN": str(codex),
        "PATH": os.pathsep.join([str(bins), str(uv.parent), "/usr/bin", "/bin"]),
        "PYTHONPATH": str(WRITER.parent / "offline"),
        "UV_CACHE_DIR": os.environ["UV_CACHE_DIR"],
        "UV_TOOL_DIR": str(tools),
        "UV_TOOL_BIN_DIR": str(bins),
        "UV_OFFLINE": "1",
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_PREFERENCE": "only-system",
        "UV_PYTHON_DOWNLOADS": "never",
    }
    cli = bins / "dot_bridge"
    python = tools / "dot-bridge/bin/python"

    def run(*argv, expected=0, stdin=""):
        result = subprocess.run(argv, env=env, cwd=home, input=stdin, capture_output=True, text=True, timeout=90)
        assert result.returncode == expected, (result.returncode, result.stderr, result.stdout)
        return result.stdout

    def inventory(subcommand, *, expects_timer=False):
        write_auth_json(profile, account_id="account", user_id="principal")
        try:
            report = json.loads(run(cli, "compute", subcommand, "--offline", "--json"))
            assert not report["errors"]
            doctor = json.loads(run(cli, "doctor", "--local-only", "--json", expected=int(expects_timer)))
            if expects_timer:
                # A machine lease exists but this offline home has never registered a timer.
                (issue,) = doctor["issues"]
                assert "lease timer does not run" in issue and "compute autostart check" in issue
            else:
                assert not doctor["issues"]
            return {r["name"] for r in report["resources"] if r["kind"] == "lease"}
        finally:
            (profile / "auth.json").unlink()

    def check_clients():
        configs = [json.loads(claude.read_bytes())["mcpServers"], tomllib.loads(config.read_text())["mcp_servers"]]
        hello = json.dumps({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}) + "\n"
        for entries in configs:
            assert set(entries) == set(NAMES)
            for name, entry in entries.items():
                assert str(profiles[name]) in entry["args"]
                reply = json.loads(run(entry["command"], *entry["args"], stdin=hello))
                assert reply["result"]["serverInfo"]

    install = [uv, "tool", "install", "--python", "3.13"]
    run(*install, source)
    original = json.loads(run(cli, "version", "--json"))
    assert original["version"] == version
    # Published updaters accept tags only. Rejecting the wheel must leave the old installation selected.
    rejected = json.loads(run(cli, "update", "--to", wheel, expected=1))
    assert rejected["error"] and json.loads(run(cli, "version", "--json")) == original
    old_handle = run(python, WRITER, "0.1.20.zip", "seed").strip()
    list_command = "list" if version == "0.2.0" else "ls"
    assert inventory(list_command) == {old_handle}

    entries = saved(cli, profiles, version)
    claude = home / ".claude.json"
    claude.write_text(json.dumps({"mcpServers": entries}))
    config = profile / "config.toml"
    config.write_text(tomli_w.dumps({"mcp_servers": entries}))

    if installer == "install.sh":
        # Reinstall over a published selection, including one with the same version number as the wheel.
        folder = tools / "dot-bridge/.bridge-versions" / (TAG + version)
        folder.parent.mkdir(exist_ok=True)
        run(
            python,
            "-IB",
            "-c",
            "import sys; from pathlib import Path; from dot_bridge import updater; "
            "folder = Path(sys.argv[1]); updater.install_version(folder, sys.argv[2:]); "
            "updater.point(folder.parent, folder.name)",
            folder,
            *install,
            source,
        )
        with (folder / "lease").open("rb") as reader:
            import fcntl

            fcntl.flock(reader, fcntl.LOCK_SH)
            run("sh", PACKAGE / "install.sh", "--yes", "--source", wheel, expected=10)
            assert Path(json.loads(run(cli, "version", "--json"))["source"]) == wheel
            assert (folder / "bin/dot_bridge").is_file()
    else:
        run(*install, "--force", wheel)
        run(cli, "post-install", "--yes", expected=10)
    installed = json.loads(run(cli, "version", "--json"))
    assert Path(installed["source"]) == wheel
    assert inventory("list") == {old_handle}
    check_clients()
    # install.sh publishes beside the retained interpreter. Exercise the release behind the public launcher.
    published_python = cli.resolve(strict=True).with_name("python")
    machine = run(published_python, WRITER, "0.2.0-base.zip", "job").strip()
    registry = profile / ".dot_bridge/env/leases.json"
    job = json.loads(registry.read_bytes())[machine]["compute"]["machine"]["jobs"]
    assert list(job.values()) == [["check", 0]]

    run(*install, "--force", source)
    assert json.loads(run(cli, "version", "--json")) == original
    assert inventory(list_command, expects_timer=version == "0.2.0") == {old_handle, machine}
    run(cli, "compute", "job", "list", expected=2)
    assert json.loads(registry.read_bytes())[machine]["compute"]["machine"]["jobs"] == job
    check_clients()
