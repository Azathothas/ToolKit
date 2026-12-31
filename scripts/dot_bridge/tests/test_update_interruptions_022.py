# SPDX-License-Identifier: 0BSD
"""The release updater must preserve data and accept the next ordinary update command."""

import json
import os
import shutil
import subprocess
import time
import tomllib
import sys
from pathlib import Path

import pytest
from test_update_from_022 import FIXTURES, TAG, make_home, pc as pc, pytestmark as pytestmark, services, wait_for_visit


def version(pc):
    return json.loads(pc.run(pc.launcher, "version", "--json").stdout)["version"]


def share(pc):
    return json.loads(pc.run(pc.launcher, "gateway", "share", "list", "--json").stdout)


@pytest.mark.parametrize(
    "fault",
    [
        "network",
        "client-repair",
        "stage",
        "installer",
        "payload",
        "verified",
        "switch",
        "commit",
        "enospc",
        *([] if os.name == "nt" else ["lease", "owner"]),
    ],
)
def test_retry_after_interruption(pc, fault):
    cli = pc.launcher
    pc.run(cli, "gateway", "share", "set", "--codex", "--max", "3")
    before = share(pc)
    config = Path(pc.env["CODEX_HOME"]) / "config.toml"
    config.write_text('model_reasoning_effort = "high"\n', encoding="utf-8")
    args = [cli, "update", "--to", TAG, "--json"]
    run = pc.run(*args, expected=None, extra={"DOT_BRIDGE_TEST_FAILURE": fault})
    assert (Path(pc.env["CODEX_HOME"]) / "fault-hit").read_text() == fault
    if fault in ("network", "enospc"):
        assert run.returncode == 1 and json.loads(run.stdout)["error"]
    else:
        assert run.returncode == (97 if os.name == "nt" else -9)
    assert version(pc) == "0.2.2" and share(pc) == before
    retry = json.loads(pc.run(*args).stdout)
    assert retry["path_version"] == version(pc) == "0.2.5"
    assert share(pc) == before
    settings = tomllib.loads(config.read_text(encoding="utf-8-sig"))
    assert settings["model_reasoning_effort"] == "high"
    entry = settings["mcp_servers"]["dot_bridge"]
    packet = json.dumps({"id": 1, "method": "tools/list", "params": {}}) + "\n"
    listing = pc.run(entry["command"], *entry["args"], stdin=packet)
    assert json.loads(listing.stdout)["result"]["tools"]


def test_client_holds_installed_file(pc):
    cli = pc.launcher
    site = "Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages"
    package = pc.root / site / "dot_bridge/__init__.py"
    args = [cli, "update", "--to", TAG, "--json"]
    with package.open("rb") as handle:
        old = handle.read()
        if os.name == "nt":
            result = pc.run(*args, expected=1)
            report = json.loads(result.stdout)
            path = str(package)
            assert any(form.casefold() in report["error"].casefold() for form in (path, repr(path)[1:-1]))
            assert report["retry"]
            assert version(pc) == "0.2.2"
        else:
            pc.run(*args)
        handle.seek(0)
        assert handle.read() == old
    if os.name == "nt":
        pc.run(*args)
    assert version(pc) == "0.2.5"


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not shutil.which("bwrap"), reason="needs a private Linux tmpfs"
)
def test_full_selection_filesystem(pc):
    pc.run(pc.launcher, "gateway", "share", "set", "--codex", "--max", "3")
    result = pc.run(
        pc.launcher, "update", "--to", TAG, "--json", expected=None, extra={"DOT_BRIDGE_TEST_FAILURE": "verified"}
    )
    assert result.returncode == -9
    versions = pc.root / ".bridge-versions"
    stage = versions / TAG
    backing = pc.tmp / "verified-wheel"
    stage.rename(backing)
    pc.run(
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--bind",
        pc.tmp,
        pc.tmp,
        "--size",
        str(1024**2),
        "--tmpfs",
        versions,
        "--bind",
        backing,
        stage,
        "--",
        sys.executable,
        "-IB",
        FIXTURES / "full_disk.py",
        versions,
        pc.launcher,
        TAG,
    )


def test_crash_after_stopping_owned_gateway(pc):
    home = make_home(pc)
    pc.env["CODEX_HOME"] = str(home)
    args = [pc.launcher, "update", "--to", TAG, "--json"]
    with services(pc, home):
        cut = pc.run(*args, expected=None, extra={"DOT_BRIDGE_TEST_FAILURE": "stopped-gateway"})
        assert cut.returncode == (97 if os.name == "nt" else -9)
        assert (home / "fault-hit").read_text() == "stopped-gateway"
        assert version(pc) == "0.2.2"
        restored = json.loads(pc.run(pc.launcher, "gateway", "status", "--json").stdout)
        assert restored["healthy"] and restored["running_version"].startswith("0.2.2")
        report = json.loads(pc.run(*args).stdout)
        assert report["path_version"] == "0.2.5"
        if report["gateways"][str(home)].get("restart_pending"):
            assert report["gateways"][str(home)]["command"] and report["gateways"][str(home)]["then"]
        wait_for_visit(home, "0.2.5")


def test_updater_dies_while_uv_owns_the_stage(pc):
    import psutil

    home = Path(pc.env["CODEX_HOME"])
    args = [pc.launcher, "update", "--to", TAG, "--json"]
    with subprocess.Popen(
        args,
        cwd=pc.tmp,
        env=pc.env | {"DOT_BRIDGE_TEST_FAILURE": "uv-child"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as proc:
        installer = None
        try:
            end = time.monotonic() + 30
            while not (home / "installer-pid").exists():
                assert time.monotonic() < end and proc.poll() is None
                time.sleep(0.05)
            pid = int((home / "installer-pid").read_text())
            # The Windows console executable can have an interpreter between it and uv.
            children = psutil.Process(proc.pid).children(recursive=True)
            installer = next(p for p in children if p.pid == pid and p.name().lower() in ("uv", "uv.exe"))
            updater = installer.parent()
            assert updater is not None and (updater.pid == proc.pid or updater in children)
            updater.kill()
            proc.wait(20)
            assert version(pc) == "0.2.2"
        finally:
            if installer is not None and installer.is_running():
                installer.resume()
                installer.wait(60)
            if proc.poll() is None:
                proc.kill()
    assert json.loads(pc.run(*args).stdout)["path_version"] == version(pc) == "0.2.5"
