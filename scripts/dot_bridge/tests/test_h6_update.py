# SPDX-License-Identifier: 0BSD
import argparse
import json
import os
import re
import shlex
import shutil
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from dot_bridge import updater, upgrade_install
from dot_bridge.release_layout import VERSIONS, selected
from dot_bridge.updater import base_version as real_base_version


@pytest.fixture
def layout(tmp_path):
    root = tmp_path / "tools/dot-bridge"
    bins = tmp_path / "bin"
    root.mkdir(parents=True)
    bins.mkdir()
    (root / "Lib").mkdir()
    (root / "Lib/held").write_bytes(b"working")
    paths = [bins / name for name in sorted(upgrade_install.NAMES)]
    (root / "uv-receipt.toml").write_text(
        "\n".join("[[tool.entrypoints]]\ninstall-path = " + json.dumps(str(path)) for path in paths)
    )
    for path in paths:
        path.write_text(path.name)
    return root, bins


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
def test_held_file_blocks_before_uv(layout):
    root, bins = layout
    with (root / "Lib/held").open("rb"), pytest.raises(PermissionError):
        upgrade_install.replace(root, bins, lambda: pytest.fail("uv started"), lambda: None)
    assert (root / "Lib/held").read_bytes() == b"working"
    assert not root.with_name(".dot-bridge-rollback").exists()


@pytest.mark.parametrize("bad_version", [True, False])
def test_replace_checks_and_restores_all_launchers(layout, bad_version):
    root, bins = layout

    def install(candidate, private_bin):
        assert root.exists()
        candidate.mkdir(parents=True)
        private_bin.mkdir()
        (candidate / "new").touch()
        for name in upgrade_install.NAMES:
            (private_bin / name).write_bytes(b"new")

    def verify(candidate, private_bin):
        assert (candidate / "new").exists()
        assert all((bins / n).read_text() == n for n in upgrade_install.NAMES)
        if bad_version:
            raise ValueError("wrong version")

    if bad_version:
        with pytest.raises(ValueError, match="wrong version"):
            upgrade_install.replace(root, bins, install, verify)
        assert (root / "Lib/held").read_bytes() == b"working"
        assert all(p.read_text() == p.name for p in bins.iterdir())
    else:
        upgrade_install.replace(root, bins, install, verify)
        assert (upgrade_install.current(root)[1] / "new").exists()
        assert (root / "Lib/held").read_bytes() == b"working"
        assert all((bins / n).read_bytes() == b"new" for n in upgrade_install.NAMES)
    for marker in root.parent.glob(".dot-bridge-retire-*/inactive-since"):
        marker.write_text("1")
    upgrade_install.retire(root, bins)
    assert root.exists() == bad_version


def test_recover_interrupted_install(layout):
    root, bins = layout
    stage = root.with_name(".dot-bridge-rollback")
    stage.mkdir()
    (stage / "owner.json").write_text(json.dumps([str(root), str(bins)]))
    for path in bins.iterdir():
        shutil.copy2(path, stage / path.name)
        path.write_bytes(b"partial")
    (stage / "launchers.json").write_text(json.dumps(sorted(upgrade_install.NAMES)))
    root.rename(stage / "environment")
    root.mkdir()
    upgrade_install.recover(root, bins)
    upgrade_install.recover(root, bins)
    assert (root / "Lib/held").read_bytes() == b"working"
    assert all(p.read_text() == p.name for p in bins.iterdir())
    assert not stage.exists()


@pytest.fixture
def update(tmp_path, monkeypatch):
    root = tmp_path / "tool"
    root.mkdir()
    (root / "uv-receipt.toml").touch()
    launcher = tmp_path / ("dot_bridge.exe" if os.name == "nt" else "dot_bridge")
    launcher.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(launcher.parent) + os.pathsep + os.environ["PATH"])
    home = tmp_path / "profile"
    home.mkdir()
    tag = "dot-bridge-v2.0.0"
    args = SimpleNamespace(
        to=tag, profile=None, cg_config=None, codex_home=home, force=False, unattended=True, dry_run=False
    )
    monkeypatch.setattr(updater, "install_root", lambda: root)
    monkeypatch.setattr(updater, "public_launcher", lambda _: launcher)
    monkeypatch.setattr(updater, "base_version", lambda *_: (updater.__version__, None))
    # Serve only the two discovery requests for the published test release.
    row = {"tag_name": tag, "draft": False, "prerelease": False}
    routes = {
        f"{updater.API}/tags/{tag}": row,
        f"{updater.API}?per_page=100&page=1": [row],
    }

    def metadata(url, timeout):
        if url not in routes:
            raise HTTPError(url, 404, "Not Found", {}, None)
        return BytesIO(json.dumps(routes[url]).encode())

    monkeypatch.setattr(updater.release_archive.release_opener, "open", metadata)
    monkeypatch.setattr(updater.shutil, "which", lambda _: str(launcher))
    monkeypatch.setattr(updater, "resolve_profile", lambda **kw: SimpleNamespace(codex_home=home, discovered=[]))
    monkeypatch.setattr(updater, "clients", lambda *a, **kw: {})

    def install_version(folder, _command):
        folder.mkdir()
        (folder / "lease").touch()

    monkeypatch.setattr(updater, "install_version", install_version)
    monkeypatch.setattr(updater, "verify", lambda *_: None)
    monkeypatch.setattr(updater, "replace_first", lambda *_: None)
    return args, root, home, launcher


def test_update_fixture_refuses_an_unpublished_tag(update):
    with pytest.raises(ValueError, match="HTTP 404"):
        updater.release("dot-bridge-v9.9.9")


def words_of(command):
    """The words that the shell of this system makes of a printed command."""
    if os.name != "nt":
        return shlex.split(command)
    return [quoted.replace("''", "'") or bare for quoted, bare in re.findall(r"'((?:[^']|'')*)'|(\S+)", command)]


def test_retry_repeats_every_option_of_the_update(tmp_path):
    from dot_bridge.cli import _build_parser

    parser = _build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    given = ["update"]
    for action in commands.choices["update"]._actions:
        if not isinstance(action, argparse._HelpAction):
            given.append(action.option_strings[-1])
            if action.nargs != 0:
                given.append(list(action.choices)[0] if action.choices else str(tmp_path / "it's a home"))
    args = parser.parse_args(given)
    assert args.unattended and args.as_json and args.to
    program, *repeated = words_of(updater.repeat_command(args))
    assert program == "dot_bridge" and vars(parser.parse_args(repeated)) == vars(args)


def test_retry_of_a_refused_update_keeps_its_safety_check(update, monkeypatch):
    args, root, home, _ = update
    args.as_json = True

    def refuse(*args, **options):
        raise ValueError("Review modified skills")

    monkeypatch.setattr(updater, "clients", refuse)
    report = updater.update_release(args)
    assert "modified skills" in report["error"] and not report["finished"]
    words = words_of(report["retry"])
    assert {"--unattended", "--json", "--to", args.to, str(home)} <= set(words)
    assert selected(root / VERSIONS) is None


@pytest.mark.parametrize(
    ("pin", "full"),
    [
        ("v1.0.0", "dot-bridge-v1.0.0"),
        ("1.0.0", "dot-bridge-v1.0.0"),
        ("abc", None),
        ("c325f3a", None),
        ("", None),
    ],
)
def test_wrong_tag_never_suggests_the_newest_release(update, monkeypatch, pin, full):
    args, _, _, _ = update
    args.to = pin
    monkeypatch.setattr(updater, "release", lambda _: pytest.fail("looked for a release"))
    report = updater.update_release(args)
    assert "dot-bridge-vX.Y.Z" in report["error"] and not report["finished"]
    if full:
        words = words_of(report["retry"])
        assert words[words.index("--to") + 1] == full and "--unattended" in words
    else:
        assert "retry" not in report


def test_publish_then_recover_and_clean(update):
    args, root, _, _ = update
    versions = root / VERSIONS
    assert "error" not in updater.update_release(args)
    assert selected(versions) == args.to
    (versions / "previous").write_text("")
    (versions / "dot-bridge-v1.0.0").mkdir()
    assert "error" not in updater.update_release(args)
    expected = {"current", args.to}
    if os.name == "posix":
        expected.add("dot-bridge-v1.0.0")  # An unmarked directory belongs to the user.
    assert {p.name for p in versions.iterdir()} == expected


def test_path_failure_rolls_back(update, monkeypatch):
    args, root, _, launcher = update

    def verify(path, tag):
        if Path(path) == launcher:
            assert selected(root / VERSIONS) == tag
            raise ValueError("failed PATH check")

    monkeypatch.setattr(updater, "verify", verify)
    assert "failed PATH check" in updater.update_release(args)["error"]
    assert selected(root / VERSIONS) is None
    assert (root / VERSIONS / args.to / "inactive-since").is_file()


@pytest.mark.parametrize("cause", ["network", "worker", "gateway", "edit", "preview"])
def test_refusals_and_preview_are_read_only(update, monkeypatch, cause):
    args, root, _, _ = update

    def fail(*a, **kw):
        raise ValueError(cause)

    if cause == "preview":
        args.dry_run = True
    elif cause == "worker":
        monkeypatch.setattr(updater, "busy_workers", lambda _: True)
    elif cause == "gateway":
        monkeypatch.setattr(updater, "gateway_info", lambda *_: dict(running=True, owned=True, in_flight=1))
    else:
        monkeypatch.setattr(updater, "clients" if cause == "edit" else "release", fail)
    assert ("error" in updater.update_release(args)) == (cause != "preview")
    assert not (root / VERSIONS).exists()


def test_unowned_gateway_is_never_stopped(tmp_path):
    result = updater.maintenance(
        tmp_path, tmp_path / "dot_bridge", {"running": True, "owned": False}, "dot-bridge-v2.0.0"
    )
    assert not result["restart_pending"] and "command" not in result and "own" in result["reason"]


def test_installer_embeds_current_standalone_helper():
    source = Path(upgrade_install.__file__).read_text().rstrip()
    assert source in (Path(__file__).parents[1] / "install.ps1").read_text()


def test_public_update_keeps_open_package_in_its_original_version(update, monkeypatch):
    args, root, _, _ = update
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.2", None))
    held = root / "Lib/site-packages/held"
    held.parent.mkdir(parents=True)
    held.write_bytes(b"original")

    def sharing_violation(_):
        raise PermissionError("open library")

    if os.name != "nt":
        monkeypatch.setattr(updater, "check_windows_locks", sharing_violation)
    with held.open("rb") as reader:
        result = updater.update_release(args)
        assert "error" not in result
        assert selected(root / VERSIONS) == args.to
        assert reader.read() == held.read_bytes() == b"original"


def test_refresh_then_keep_or_back_up_a_local_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    import sys

    from dot_bridge.install_mcp import launcher_command

    home = tmp_path / "client"
    home.mkdir()
    args = SimpleNamespace(force=False, unattended=False)
    launcher = Path(launcher_command())

    def repair(apply):
        return updater.clients(sys.executable, [home], launcher, args, apply)[str(home)]

    created = repair(True)
    key = "skills/dot-bridge/SKILL.md"
    row = created["documents"][key]
    assert row["verified_sha256"] == row["expected"]
    path = Path(row["path"])
    path.write_text("local edits")
    assert repair(True)["documents"][key]["status"] == "modified"
    assert path.read_text() == "local edits"
    args.force = args.unattended = True
    with pytest.raises(ValueError, match="modified skills"):
        repair(False)
    assert path.read_text() == "local edits"
    args.unattended = False
    row = repair(True)["documents"][key]
    assert Path(row["backup_path"]).read_text() == "local edits"
    assert row["verified_sha256"] == row["expected"]


@pytest.mark.skipif(os.name != "nt", reason="Windows installer")
@pytest.mark.parametrize(
    "arguments,tag", [(("-Ref", "dot-bridge-v9.8.7"), "dot-bridge-v9.8.7"), (("-Uninstall",), "TAG")]
)
def test_broken_uv_tool_diagnosed_outside_package(layout, monkeypatch, tmp_path, arguments, tag):
    import subprocess

    root, bins = layout
    monkeypatch.setenv("UV_TOOL_DIR", str(root.parent))
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(bins))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    script = Path(__file__).parents[1] / "install.ps1"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", script, *arguments, "-DryRun"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 5
    assert "reinstall dot_bridge" in result.stdout
    # The hint installs what the caller asked for. An uninstall names no version, so it points to the releases.
    source = f"https://github.com/Azathothas/ToolKit/archive/{tag}.zip#subdirectory=scripts/dot_bridge"
    assert f'uv tool install --force --python 3.13 "{source}"' in result.stdout
    assert ("/releases?q=dot-bridge" in result.stdout) == (tag == "TAG")


def test_ordinary_launch_recovers_abandoned_switch(update):
    from dot_bridge.release_layout import reconcile_releases

    args, root, _, _ = update
    versions = root / VERSIONS
    folder = versions / args.to
    folder.mkdir(parents=True)
    (folder / "lease").touch()
    (versions / "previous").write_text("")
    updater.point(versions, args.to)
    reconcile_releases(versions)
    assert (folder / "inactive-since").exists()
    (folder / "inactive-since").write_text("1")
    reconcile_releases(versions)
    assert not versions.exists()


def test_busy_owned_gateway_returns_exact_retry(tmp_path, monkeypatch):
    from dot_bridge import gateway

    def refuse(home, action, *, if_idle, maintenance, expected_instance):
        assert (home, action, if_idle, maintenance, expected_instance) == (tmp_path, "stop", 5, "stop", "owned")
        return {"stopped": False, "in_flight": 1}

    monkeypatch.setattr(gateway, "manage", refuse)
    previous = dict(running=True, owned=True, instance="owned", healthy=True, running_version="1.0.0")
    result = updater.maintenance(tmp_path, tmp_path / "bin/dot_bridge", previous, "dot-bridge-v2.0.0")
    assert result["restart_pending"] and str(tmp_path) in result["command"] and "--if-idle" in result["command"]
    assert "start" in result["then"]


def test_update_names_the_step_that_repairs_uv_tool_list(update, monkeypatch):
    args, root, _, _ = update
    args.dry_run = True
    assert "install_folder" not in updater.update_release(args)
    earlier = root.parent / (".dot-bridge-install-" + "1" * 32) / "tools/dot-bridge"
    earlier.mkdir(parents=True)
    (earlier / "uv-receipt.toml").touch()
    monkeypatch.setattr(updater, "install_root", lambda: earlier)
    assert "install.ps1" in updater.update_release(args)["install_folder"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_update_finds_the_uv_of_the_installer(update, monkeypatch, tmp_path, dry_run):
    args, root, _, _ = update
    args.dry_run = dry_run
    monkeypatch.setattr(updater.shutil, "which", lambda _: None)
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_DATA_HOME", str(tmp_path / "data"))
    missing = updater.update_release(args)
    assert "needs uv" in missing["error"] and not (root / VERSIONS).exists()
    folder = "DotBridge/tools/uv.exe" if os.name == "nt" else "dot-bridge/tools/uv"
    private = tmp_path / "data" / folder
    private.parent.mkdir(parents=True)
    private.touch()
    report = updater.update_release(args)
    assert "error" not in report and report["install"][0] == str(private)


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({}, "will be restarted"),
        ({"in_flight": 1}, "in flight"),
        ({"idle_seconds": 4}, "five seconds"),
        ({"owned": False}, "ownership"),
        ({"running_version": "2.0.0"}, "already runs"),
        ({"pinned": False}, "pinned"),
        ({"in_flight": None}, "unverified"),
        ({"running": False}, "stopped"),
    ],
)
def test_preview_explains_each_gateway(update, monkeypatch, changes, words):
    args, root, home, _ = update
    args.dry_run, args.unattended = True, False
    row = dict(
        running=True, owned=True, healthy=True, pinned=True, running_version="1.0.0", idle_seconds=5, in_flight=0
    )
    monkeypatch.setattr(updater, "gateway_info", lambda *_: row | changes)
    from dot_bridge import gateway

    row["port"] = 18444
    monkeypatch.setattr(gateway, "_saved_settings", lambda _: {"port": 18444})
    monkeypatch.setattr(gateway, "_wired", lambda *_: changes.get("pinned", True))
    plan = updater.update_release(args)["gateways"][str(home)]
    if plan["running"]:
        expected = "keep_running"
        if not changes:
            expected = "restart_automatically"
        elif "in_flight" in changes or "idle_seconds" in changes:
            expected = "restart_if_idle"
            assert "when you apply" in plan["preview"] and "restart this gateway automatically" in plan["preview"]
        assert plan["update_action"] == expected
    if plan.get("running") and plan.get("owned"):
        assert "--if-idle" in plan["if_idle"] and "start" in plan["then"]
    message = plan["preview"]
    assert words in message and not (root / VERSIONS).exists()


def test_same_number_development_build_pins_the_published_release(update, monkeypatch):
    """A release tag selects the public release even when a development wheel has its version number."""
    from dot_bridge import distribution

    args, root, _, _ = update
    args.to = "dot-bridge-v" + updater.__version__
    monkeypatch.setattr(updater, "release", lambda pin: pin)
    monkeypatch.setattr(updater, "base_version", real_base_version)
    monkeypatch.setattr(updater.sys, "prefix", str(root))
    monkeypatch.setattr(updater, "verify_tool", lambda *_: None)
    monkeypatch.setattr(distribution, "build_commit", lambda: "a" * 40)
    report = updater.update_release(args)
    assert "error" not in report
    assert report["install_required"]
    assert selected(root / VERSIONS) == args.to


def test_repeat_pin_of_the_public_base_version_uses_the_build_aware_updater(update, monkeypatch):
    from dot_bridge import distribution, release_layout

    _, root, _, launcher = update
    version = updater.__version__
    tag = f"dot-bridge-v{version}"
    versions = root / VERSIONS
    folder = versions / tag
    folder.mkdir(parents=True)
    (folder / "lease").touch()
    (versions / "current").write_text(tag)
    monkeypatch.setattr(release_layout.sys, "prefix", str(root))
    monkeypatch.setattr(release_layout.sys, "argv", [str(launcher), "update", "--to", tag])
    monkeypatch.setattr(release_layout, "public_launcher", lambda _: launcher)
    monkeypatch.setattr(release_layout, "has_module", lambda *_: True)
    monkeypatch.setattr(distribution, "build_commit", lambda: "a" * 40)
    monkeypatch.setattr(release_layout.subprocess, "call", lambda *_: pytest.fail("forwarded to the old updater"))
    release_layout.forward("dot_bridge")


def test_recover_install_killed_after_first_marker(tmp_path):
    import subprocess
    import sys

    versions = tmp_path / VERSIONS
    versions.mkdir()
    folder = versions / "dot-bridge-v2.0.0"
    # Terminate after the first marker reaches disk, before the installer process starts.
    script = """
import os, sys
from pathlib import Path
from dot_bridge.updater import install_version
touch = Path.touch
def stop(path, *args, **kwargs):
    touch(path, *args, **kwargs)
    os._exit(91)
Path.touch = stop
install_version(Path(sys.argv[1]), [])
"""
    done = subprocess.run([sys.executable, "-c", script, str(folder)], timeout=30)
    assert done.returncode == 91
    updater.recover(versions)
    assert not folder.exists()
    assert selected(versions) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX retirement layout")
def test_cleanup_resumes_after_removing_the_retired_lease(tmp_path):
    import subprocess
    import sys

    versions = tmp_path / VERSIONS
    folder = versions / "dot-bridge-v1.0.0.retired"
    folder.mkdir(parents=True)
    (folder / "lease").touch()
    script = """
import os, sys
from pathlib import Path
from dot_bridge.updater import clean
unlink = Path.unlink
def stop(path, *args, **kwargs):
    unlink(path, *args, **kwargs)
    if path.name == "lease":
        os._exit(92)
Path.unlink = stop
clean(Path(sys.argv[1]))
"""
    done = subprocess.run([sys.executable, "-c", script, str(versions)], timeout=30)
    assert done.returncode == 92
    updater.clean(versions)
    assert not folder.exists()


@pytest.mark.parametrize("same_build", [False, True])
def test_same_number_gateway_is_kept_only_for_the_target_build(tmp_path, monkeypatch, same_build):
    import sys

    from dot_bridge import gateway

    version = gateway._code_version()
    running = version if same_build else version.split("+")[0] + "+" + "0" * 64
    tag = "dot-bridge-v" + updater.__version__
    row = dict(
        running=True,
        healthy=True,
        owned=True,
        running_version=running,
        instance="active",
        in_flight=1,
        idle_seconds=0,
        port=18123,
    )
    candidate = Path(sys.executable)
    preview = updater.gateway_preview(tmp_path, row, tag, candidate)
    assert ("already runs" in preview) == same_build
    calls = []

    def stop(home, action, **kwargs):
        calls.append((home, action, kwargs["if_idle"], kwargs["expected_instance"]))
        return {"stopped": False}

    monkeypatch.setattr(gateway, "manage", stop)
    result = updater.maintenance(tmp_path, tmp_path / "dot_bridge", row, tag, python=candidate)
    assert bool(result.get("restart_pending")) != same_build
    assert calls == ([] if same_build else [(tmp_path, "stop", 5, "active")])


@pytest.mark.parametrize("restored_build", [False, True])
def test_recovery_recognizes_a_restarted_gateway_of_the_previous_build(tmp_path, monkeypatch, restored_build):
    import sys

    from dot_bridge import gateway

    versions = tmp_path / VERSIONS
    versions.mkdir()
    home = tmp_path / "profile"
    home.mkdir()
    journal = versions / "previous"
    journal.write_text(
        json.dumps({"selection": None, "stops": {str(home): "old-instance"}, "version": updater.__version__})
    )
    version = gateway._code_version() if restored_build else updater.__version__ + "+" + "1" * 64
    monkeypatch.setattr(updater, "python_for", lambda root: Path(sys.executable))
    monkeypatch.setattr(updater, "public_launcher", lambda root: tmp_path / "dot_bridge")
    monkeypatch.setattr(
        updater,
        "gateway_info",
        lambda *_: dict(running=True, owned=True, healthy=True, instance="new-instance", running_version=version),
    )
    pending = updater.recover(versions)
    assert bool(pending) != restored_build
    assert journal.exists() != restored_build


@pytest.mark.parametrize("matching_build", [True, False])
def test_retry_after_gateway_restart_keeps_the_requested_build(update, monkeypatch, matching_build):
    import sys

    from dot_bridge import gateway

    args, root, home, launcher = update
    args.to = "dot-bridge-v" + updater.__version__
    versions = root / VERSIONS
    candidate = versions / args.to
    candidate.mkdir(parents=True)
    (candidate / "lease").touch()
    updater.point(versions, args.to)
    previous = dict(selection=None, version="0.1.20", stops={str(home): "before"})
    (versions / "previous").write_text(json.dumps(previous))
    running = gateway._code_version() if matching_build else updater.__version__ + "+" + "0" * 64
    row = dict(running=True, owned=True, healthy=True, instance="after", running_version=running, in_flight=0)
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.1.20", None))
    monkeypatch.setattr(updater, "release", lambda tag: tag)
    monkeypatch.setattr(updater, "python_for", lambda _: Path(sys.executable))
    monkeypatch.setattr(updater, "gateway_info", lambda *_: row)
    monkeypatch.setattr(gateway, "manage", lambda *_a, **_k: pytest.fail("stopped a healthy gateway"))
    result = updater.update_release(args)
    assert ("error" not in result) == matching_build
    assert (selected(versions) == args.to) == matching_build
    assert (versions / "previous").exists() != matching_build


def test_retry_can_switch_an_idle_gateway_it_just_restored(update, monkeypatch):
    from dot_bridge import gateway

    args, root, home, _ = update
    versions = root / VERSIONS
    versions.mkdir()
    journal = dict(selection=None, version=updater.__version__, stops={str(home): "gone"})
    (versions / "previous").write_text(json.dumps(journal))
    state, clock, starts = {"running": False}, [100.0], []

    def start(python, profile):
        starts.append(python)
        version = updater.__version__ if len(starts) == 1 else "2.0.0"
        state.update(
            running=True,
            owned=True,
            healthy=True,
            instance=str(len(starts)),
            port=18123,
            running_version=version,
            in_flight=0,
            started=clock[0],
        )

    def info(*_):
        return dict(state, idle_seconds=clock[0] - state.get("started", clock[0]))

    def stop(home, action, **options):
        assert options["expected_instance"] == "1" and options["if_idle"] == 5
        stopped = info()["idle_seconds"] >= options["if_idle"]
        state["running"] = not stopped
        return {"stopped": stopped}

    def sleep(seconds):
        assert 0 < seconds <= 5
        clock[0] += seconds

    monkeypatch.setattr(
        updater, "time", SimpleNamespace(time=updater.time.time, monotonic=lambda: clock[0], sleep=sleep)
    )
    monkeypatch.setattr(updater, "start_checked", start)
    monkeypatch.setattr(updater, "guarded_start_available", lambda _: True)
    monkeypatch.setattr(updater, "gateway_info", info)
    monkeypatch.setattr(gateway, "manage", stop)
    result = updater.update_release(args)
    assert "error" not in result
    assert result["gateways"][str(home)].get("running_version") == "2.0.0"
    assert len(starts) == 2


def test_preview_plans_with_the_target_release(update, monkeypatch):
    args, root, home, _ = update
    args.dry_run = True
    interpreters = []

    def profiles(python, *_args, **_kwargs):
        interpreters.append(python)
        return {str(home): {"mcp": "repair" if python != updater.python_for(root) else "no change"}}

    monkeypatch.setattr(updater, "clients", profiles)
    result = updater.update_release(args)
    assert result["profiles"][str(home)] == {"mcp": "repair"}
    assert len(interpreters) == 1 and not interpreters[0].exists()
    assert not (root / VERSIONS).exists()


@pytest.mark.parametrize("native", [False, pytest.param(True, marks=pytest.mark.skipif(os.name != "nt", reason="nt"))])
def test_preview_survives_a_library_that_a_gateway_has_loaded(update, monkeypatch, tmp_path, native):
    """Seen on Windows build 20348: the preview was complete, and the removal of its temporary folder failed it."""
    import tempfile

    args, _, _, _ = update
    args.dry_run = True
    place = tmp_path / "temp"
    place.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(place))

    def install_version(folder, _):
        folder.mkdir()
        if native:
            import psutil._psutil_windows as loaded

            os.link(loaded.__file__, folder / "loaded.pyd")

    def denied(path, ignore_errors=False, **_kwargs):
        if not ignore_errors:
            raise PermissionError(13, "Access is denied", str(path))

    monkeypatch.setattr(updater, "install_version", install_version)
    if not native:
        monkeypatch.setattr(shutil, "rmtree", denied)
    result = updater.update_release(args)
    assert "error" not in result and result["verify"]
    assert not native or not list(place.iterdir())


@pytest.mark.parametrize("installed", [True, False])
def test_exit_code_tells_a_finished_update_from_a_failed_one(update, monkeypatch, capsys, installed):
    from dot_bridge.cli import main

    args, _, home, _ = update
    if installed:
        monkeypatch.setattr(updater, "clients", lambda *_a, **_k: {str(home): {"error": "edited"}})
    else:
        monkeypatch.setattr(updater, "verify", lambda *_: (_ for _ in ()).throw(ValueError("wrong version")))
    code = main(["--codex-home", str(home), "update", "--to", args.to, "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == (13 if installed else 1)
    assert report["error"].startswith("The release is installed. 1 client") == installed


@pytest.mark.parametrize("dry_run", [True, False])
def test_keep_gateways_reports_older_process_without_restarting(update, monkeypatch, dry_run):
    from dot_bridge.cli import _build_parser

    args, _, home, _ = update
    args.keep_gateways = _build_parser().parse_args(["update", "--keep-gateways"]).keep_gateways
    args.dry_run = dry_run
    monkeypatch.setattr(
        updater,
        "gateway_info",
        lambda *_: dict(
            running=True, owned=True, healthy=True, in_flight=0, idle_seconds=20, port=18800, running_version="0.1.15"
        ),
    )
    monkeypatch.setattr(updater, "maintenance", lambda *_a, **_k: pytest.fail("gateway touched"))
    result = updater.update_release(args)
    row = result["gateways"][str(home)]
    assert "then" not in row and "if_idle" not in row
    assert result["gateways_on_previous_versions"] == {str(home): "0.1.15"}
    assert "will keep running" in row["preview"] if dry_run else "error" not in result


def test_keep_gateways_preserves_an_interrupted_restart(update):
    args, root, home, _ = update
    args.keep_gateways = True
    versions = root / VERSIONS
    versions.mkdir()
    journal = versions / "previous"
    original = json.dumps(dict(selection=None, version="0.2.0", stops={str(home): "old"}))
    journal.write_text(original)
    result = updater.update_release(args)
    assert "--keep-gateways" in result["error"]
    assert journal.read_text() == original


def test_publish_verified_base_after_a_launcher_is_released(layout, monkeypatch):
    root, bins = layout
    held = {"dot_bridge.exe"}
    publish = upgrade_install.publish

    def swap(source, target, timeout=30):
        if target.name in held:
            raise PermissionError("held")
        publish(source, target)

    def install(candidate, private):
        candidate.mkdir(parents=True)
        private.mkdir()
        for name in upgrade_install.NAMES:
            (private / name).write_text("new")

    monkeypatch.setattr(upgrade_install, "publish", swap)
    monkeypatch.setattr(upgrade_install, "holders", lambda _: [])
    retries = []
    monkeypatch.setattr(upgrade_install, "start_publication_retry", lambda *args: retries.append(args))
    with pytest.raises(upgrade_install.PublicationDeferred):
        upgrade_install.replace(root, bins, install, lambda *_: None, finish=True)
    assert (bins / "dot_bridge.exe").read_text() == "dot_bridge.exe"
    assert len(retries) == 1
    held.clear()
    upgrade_install.recover(root, bins, immediate=True)
    assert all((bins / name).read_text() == "new" for name in upgrade_install.NAMES)
    assert (root / "Lib/held").read_text() == "working"
    assert upgrade_install.current(root)[0]


@pytest.mark.skipif(os.name != "posix", reason="uv symlink launchers")
def test_posix_first_installation_switches_all_names_at_once(tmp_path, monkeypatch):
    root = tmp_path / "tools/dot-bridge"
    scripts = root / "bin"
    scripts.mkdir(parents=True)
    bins = tmp_path / "bin"
    bins.mkdir()
    (root / "lib/python3.13/site-packages").mkdir(parents=True)
    names = sorted(n.removesuffix(".exe") for n in upgrade_install.NAMES)
    for name in names:
        (scripts / name).write_text("old")
        (bins / name).symlink_to(scripts / name)
    (root / "uv-receipt.toml").write_text(
        "\n".join("[[tool.entrypoints]]\ninstall-path = " + json.dumps(str(bins / name)) for name in names)
    )

    def install(candidate, private):
        (candidate / "bin").mkdir(parents=True)
        (candidate / "lib/python3.13/site-packages").mkdir(parents=True)
        for name in names:
            (candidate / "bin" / name).write_text("new")

    held = True
    publish = upgrade_install.publish

    def interrupt(source, target, *args, **kwargs):
        if held and target == bins / names[1]:
            raise OSError("interrupted")
        publish(source, target, *args, **kwargs)
        assert len({(bins / name).read_text() for name in names}) == 1

    monkeypatch.setattr(upgrade_install, "publish", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        upgrade_install.replace_posix(root, bins, install, lambda *_: None)
    assert all((bins / name).read_text() == "old" for name in names)
    first_link = (bins / names[0]).lstat()
    held = False
    upgrade_install.replace_posix(root, bins, install, lambda *_: None)
    assert os.path.samestat(first_link, (bins / names[0]).lstat())
    assert all((bins / name).read_text() == "new" for name in names)
    assert all((scripts / name).read_text() == "old" for name in names)


@pytest.mark.parametrize("base", ["0.1.20", "0.2.0", "0.2.1"])
def test_update_publishes_older_first_installation_once(update, monkeypatch, base):
    args, root, _, launcher = update
    monkeypatch.setattr(updater, "base_version", lambda *_: (base, None))
    calls = []
    monkeypatch.setattr(updater, "replace_first", lambda *args: calls.append(args))
    result = updater.update_release(args)
    assert calls and calls[0][:2] == (root, launcher)
    assert selected(root / VERSIONS) == args.to and result["first_installation"]["status"] == "replaced"


def test_replacement_first_installation_keeps_update_reachable_after_pin(update, monkeypatch):
    import sys
    from dot_bridge import release_layout

    monkeypatch.setattr("dot_bridge.__version__", "0.2.2")
    _, root, _, launcher = update
    tag = "dot-bridge-v0.2.1"
    versions = root / VERSIONS
    (versions / tag).mkdir(parents=True)
    (versions / tag / "lease").touch()
    updater.point(versions, tag)
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", [str(launcher), "update", "--keep-gateways", "--dry-run"])
    monkeypatch.setattr(release_layout, "has_module", lambda *_: True)
    monkeypatch.setattr(release_layout, "public_launcher", lambda _: launcher)
    monkeypatch.setattr(release_layout.subprocess, "call", lambda *_: pytest.fail("preview reached earlier updater"))
    release_layout.forward("dot_bridge")


def test_keep_gateways_checks_recovery_before_probing_path_wrapper(update, monkeypatch):
    args, root, home, launcher = update
    args.keep_gateways = True
    versions = root / VERSIONS
    versions.mkdir()
    (versions / "previous").write_text(json.dumps({"selection": None, "stops": {str(home): "old"}}))
    wrapper = launcher.with_name("wrapper")
    wrapper.touch()
    monkeypatch.setattr(updater, "path_launcher", lambda: wrapper)
    monkeypatch.setattr(updater, "launcher_info", lambda *_: pytest.fail("wrapper can trigger gateway recovery"))
    report = updater.update_release(args)
    advice, command = report["error"].split(": ")
    assert "--keep-gateways" in advice and "--keep-gateways" not in command
    assert command == report["retry"].replace(" --keep-gateways", "")


def test_preview_of_old_first_installation_preserves_its_dispatcher(update, monkeypatch):
    args, _, _, _ = update
    args.dry_run = True
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.1.15", None))
    monkeypatch.setattr(updater, "protect_scheduled_checks", lambda *_: pytest.fail("dry run wrote a startup hook"))
    assert updater.update_release(args)["first_installation"]["status"] == "planned"


@pytest.mark.skipif(os.name != "nt", reason="native Windows image publication and detached retry")
def test_held_windows_launcher_finishes_without_another_command(layout, monkeypatch):
    import subprocess

    root, bins = layout

    def install(candidate, private):
        site = candidate / "Lib/site-packages"
        site.mkdir(parents=True)
        shutil.copy2(upgrade_install.__file__, site / "_dot_bridge_publication.py")
        private.mkdir()
        for name in upgrade_install.NAMES:
            (private / name).write_text("verified")

    workers = []
    popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        proc = popen(argv, *args, **kwargs)
        if "--finish" in argv:
            workers.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(upgrade_install, "holders", lambda _: [])
    try:
        with (bins / "dot_bridge.exe").open("rb") as held:
            with pytest.raises(upgrade_install.PublicationDeferred):
                with upgrade_install.install_lock(root):
                    upgrade_install.replace(root, bins, install, lambda *_: None, finish=True)
            assert held.read() == b"dot_bridge.exe" and len(workers) == 1
        assert workers[0].wait(timeout=90) == 0
        assert upgrade_install.current(root)[0]
        assert all((bins / name).read_text() == "verified" for name in upgrade_install.NAMES)
    finally:
        for proc in workers:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=20)


def test_publication_helper_outlives_the_launcher_job(monkeypatch):
    monkeypatch.setattr(upgrade_install, "os", SimpleNamespace(name="nt"))
    for name, value in (("CREATE_NO_WINDOW", 1), ("CREATE_NEW_PROCESS_GROUP", 2), ("CREATE_BREAKAWAY_FROM_JOB", 4)):
        monkeypatch.setattr(upgrade_install.subprocess, name, value, raising=False)
    calls = []

    def launch(argv, **options):
        calls.append(options["creationflags"])
        if len(calls) == 1:
            denied = PermissionError("job forbids breakaway")
            denied.winerror = 5
            raise denied

    monkeypatch.setattr(upgrade_install.subprocess, "Popen", launch)
    upgrade_install.start_detached(["python", "finish"], ".")
    assert calls == [7, 3]


def test_update_without_a_tool_receipt_identifies_the_install_method(tmp_path, monkeypatch):
    root = tmp_path / "venv"
    root.mkdir()
    monkeypatch.setattr(updater, "install_root", lambda: root)
    monkeypatch.setattr(updater, "release", lambda pin: pin)
    args = SimpleNamespace(to="dot-bridge-v0.2.2", dry_run=False)
    report = updater.update_release(args)
    assert "pipx" in report["error"] and "checkout" in report["error"]
    assert not list(root.iterdir())


def test_update_leaves_an_editable_uv_tool_in_its_checkout(update, monkeypatch):
    args, root, _, _ = update
    receipt = root / "uv-receipt.toml"
    receipt.write_text('[tool]\nrequirements = [{name = "dot-bridge", editable = "source"}]')
    monkeypatch.setattr(updater, "release", lambda _: pytest.fail("looked up a release for an editable checkout"))
    assert "checkout" in updater.update_release(args)["error"]
    assert not (root / VERSIONS).exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_keep_reports_a_live_foreground_listener_with_a_compatible_start_line(update, dry_run):
    import socket

    args, _, home, _ = update
    args.keep_gateways = True
    args.dry_run = dry_run
    records = home / ".dot_bridge"
    records.mkdir()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        record = records / f"serve-{port}.json"
        record.write_text(json.dumps({"pid": os.getpid(), "version": "0.1.20"}))
        report = updater.update_release(args)
        assert report["foreground_gateways"] == [
            dict(
                home=str(home),
                port=port,
                pid=os.getpid(),
                running_version="0.1.20",
                update_action="keep_running",
                target_version="2.0.0",
            )
        ]
    assert not updater.update_release(args).get("foreground_gateways")


@pytest.mark.parametrize("state", ["base", "cached", "installing"])
def test_preview_counts_only_required_package_installs(update, monkeypatch, state):
    args, root, _, _ = update
    monkeypatch.setattr(updater, "release", lambda pin: pin)
    versions = root / VERSIONS
    previous = "dot-bridge-v1.0.0"
    (versions / previous).mkdir(parents=True)
    (versions / previous / "lease").touch()
    updater.point(versions, previous)
    if state == "base":
        args.to = "dot-bridge-v" + updater.__version__
    else:
        folder = versions / args.to
        if state == "installing" and os.name == "posix":
            from dot_bridge.posix_install import owned_directory, owner_file

            with owned_directory(folder):
                (folder / "installing").touch()
            marker = owner_file(folder)
            marker.write_text(json.dumps(dict(json.loads(marker.read_bytes()), boot="previous-boot")))
        else:
            folder.mkdir()
            (folder / "lease").touch()
        if state == "installing":
            (folder / "installing").touch()
        else:
            (folder / "inactive-since").write_text("1")

    installed = []

    def install(folder, _command):
        installed.append(folder)
        folder.mkdir()
        (folder / "lease").touch()

    monkeypatch.setattr(updater, "install_version", install)
    for preview in (True, False):
        args.dry_run = preview
        installed.clear()
        result = updater.update_release(args)
        assert "error" not in result
        assert result["install_required"] == (state == "installing")
        assert bool(installed) == result["install_required"]
        if preview and state == "installing":
            assert installed[0] != versions / args.to
            assert (versions / args.to / "installing").exists()


def test_publication_failure_retries_the_update_with_its_gateway_policy(update, monkeypatch):
    import errno

    args, root, _, _ = update
    args.keep_gateways = True
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.1", None))  # The first installation is replaced.

    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(updater, "replace_first", full)
    report = updater.update_release(args)
    assert "No space left" in report["error"]
    assert selected(root / VERSIONS) == args.to
    assert f"--to {args.to} --keep-gateways" in report["retry"]
    assert report["error"].endswith(report["retry"])


def test_staging_lease_outlives_an_updater_killed_during_install(tmp_path):
    import subprocess
    import sys
    import time

    versions = tmp_path / VERSIONS
    versions.mkdir()
    folder = versions / "dot-bridge-v2.0.0"
    ready, finish, done = (tmp_path / name for name in ("ready", "finish", "done"))
    child = """
import os, sys, time
from pathlib import Path
ready, finish, done = map(Path, sys.argv[1:])
ready.touch()
until = time.monotonic() + 20
while not finish.exists() and time.monotonic() < until:
    time.sleep(0.02)
# A package installer creates its --tool-dir even when recovery has removed it.
Path(os.environ["UV_TOOL_DIR"]).mkdir(parents=True, exist_ok=True)
done.touch()
"""
    entry = "import sys; from pathlib import Path; from dot_bridge.updater import install_version; install_version(Path(sys.argv[1]), sys.argv[2:])"
    with subprocess.Popen(
        [sys.executable, "-c", entry, folder, sys.executable, "-c", child, ready, finish, done]
    ) as proc:
        try:
            until = time.monotonic() + 20
            while not ready.exists():
                assert proc.poll() is None and time.monotonic() < until
                time.sleep(0.02)
            proc.kill()
            proc.wait(timeout=10)
            updater.recover(versions)
            assert (folder / "lease").is_file()
        finally:
            finish.touch()
    until = time.monotonic() + 20
    while not done.exists() or folder.exists():
        assert time.monotonic() < until
        if done.exists():
            updater.recover(versions)
        time.sleep(0.02)


@pytest.mark.skipif(os.name != "posix", reason="POSIX publication directory")
def test_linked_first_installation_is_refused_before_client_changes(update, monkeypatch):
    args, root, _, _ = update
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.1", None))  # The first installation is replaced.
    linked = root.with_name("linked")
    linked.symlink_to(root, target_is_directory=True)
    monkeypatch.setattr(updater, "install_root", lambda: linked)
    calls = []
    monkeypatch.setattr(updater, "clients", lambda *_a, **kw: calls.append(kw.get("apply")) or {})
    for preview in (True, False):
        args.dry_run = preview
        report = updater.update_release(args)
        assert report.get("status") == "unsupported_installation" and "linked" in report["error"]
    assert not calls and not (root / VERSIONS).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX publication directory")
def test_refused_publication_creates_no_store_through_a_link(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="linked"):
        upgrade_install.replace_posix(link, tmp_path / "bin", None, None)
    assert not list(real.iterdir())


@pytest.mark.parametrize("keep", [False, True])
def test_preview_preserves_pending_selection_when_path_is_a_wrapper(update, monkeypatch, keep):
    args, root, _, launcher = update
    args.dry_run = True
    args.keep_gateways = keep
    versions = root / VERSIONS
    versions.mkdir()
    journal = versions / "previous"
    state = json.dumps({"selection": None, "stops": {}, "version": "0.2.0"})
    journal.write_text(state)
    wrapper = launcher.with_name("shell-wrapper")
    wrapper.touch()
    monkeypatch.setattr(updater, "path_launcher", lambda: wrapper)

    def launch(_):
        updater.recover(versions)
        return {"launcher": str(launcher)}

    monkeypatch.setattr(updater, "launcher_info", launch)
    report = updater.update_release(args)
    assert journal.is_file() and journal.read_text() == state
    assert str(wrapper) in report["error"] and str(launcher.parent) in report["error"]


def test_probe_of_verified_wrapper_cannot_retire_a_release_during_preview(update, monkeypatch):
    from dot_bridge.release_layout import reconcile_releases

    args, root, _, launcher = update
    args.dry_run = True
    versions = root / VERSIONS
    cached = versions / "dot-bridge-v0.1.17"
    cached.mkdir(parents=True)
    (cached / "lease").touch()
    (cached / "inactive-since").write_text("1")
    wrapper = launcher.with_name("shell-wrapper")
    wrapper.touch()
    monkeypatch.setattr(updater, "path_launcher", lambda: wrapper)

    def launch(_):
        reconcile_releases(versions)
        return {"launcher": str(launcher)}

    monkeypatch.setattr(updater, "launcher_info", launch)
    report = updater.update_release(args)
    assert "error" not in report and report["path_wrapper"] == str(wrapper)
    assert (cached / "lease").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX stage ownership")
def test_update_names_an_unowned_requested_directory_once(update):
    import shlex

    args, root, _, _ = update
    folder = root / VERSIONS / args.to
    folder.mkdir(parents=True)
    (folder / "keep").touch()
    report = updater.update_release(args)
    command = shlex.join(["rm", "-rf", "--", str(folder)])
    rows = [report["error"], *report.get("installation_advisories", [])]
    assert sum(command in row for row in rows) == 1
    assert (folder / "keep").exists()


def test_pin_to_the_cloud_skill_keeps_the_receipt_for_the_compute_skill(tmp_path, monkeypatch):
    from dot_bridge import documentation, update_clients

    home = tmp_path / "profile"
    home.mkdir()
    launcher = tmp_path / "dot_bridge"
    launcher.touch()
    name = "skills/dot-bridge-compute/SKILL.md"
    old_name = "skills/dot-bridge-cloud/SKILL.md"
    docs = documentation.bundle()
    documentation.refresh(home)
    manifest = home / ".dot_bridge/docs.json"
    original = json.loads(manifest.read_bytes())[name]
    earlier = {k: v for k, v in docs.items() if k != name}
    earlier[old_name] = docs[name]
    import history
    from importlib.util import module_from_spec, spec_from_file_location

    source = "src/dot_bridge/documentation.py"
    history.unpack(tmp_path, "dot-bridge-v0.1.20", source)
    spec = spec_from_file_location("dot_bridge._earlier_documentation", tmp_path / source)
    released = module_from_spec(spec)
    spec.loader.exec_module(released)
    with monkeypatch.context() as patch:
        patch.setattr(documentation, "reconcile", released.reconcile)
        patch.setattr(documentation, "bundle", lambda *_: earlier)
        update_clients.repair([str(home)], str(launcher), True, False, False)
    assert json.loads(manifest.read_bytes())[name] == original
    assert (home / name).read_text(encoding="utf-8") == docs[name]
    assert documentation.refresh(home, preview=True)[name]["status"] == "current"
    (home / name).write_text(docs[name] + "a local edit", encoding="utf-8")
    assert documentation.refresh(home, preview=True)[name]["status"] == "modified"


def test_update_uses_release_archive(update):
    args, *_ = update
    args.dry_run = True
    plan = updater.update_release(args)
    assert plan["install"][-1] == f"{updater.REPO}/archive/{args.to}.zip#subdirectory=scripts/dot_bridge"


@pytest.mark.parametrize("sha", ["a" * 40, "invalid"])
def test_install_pins_archive_before_starting_uv(tmp_path, monkeypatch, sha):
    from io import BytesIO

    tag = "dot-bridge-v0.2.6"
    calls = []

    monkeypatch.setattr(
        updater.release_archive, "git_tag_commit", lambda ref: "a" * 40 if ref == tag else pytest.fail(ref)
    )

    def commit(url, timeout):
        assert url.endswith("/commits/refs/tags/" + tag + "?per_page=1")
        return BytesIO(json.dumps(dict(sha=sha, commit={"tree": {"sha": "b" * 40}})).encode())

    monkeypatch.setattr(updater.release_archive.release_opener, "open", commit)
    monkeypatch.setattr(updater, "_populate_release", lambda folder, cmd, tree: calls.append((cmd[-1], tree)))
    cmd = [
        "uv",
        "tool",
        "install",
        "--python",
        "3.13",
        f"{updater.REPO}/archive/{tag}.zip#subdirectory=scripts/dot_bridge",
    ]
    if sha == "invalid":
        with pytest.raises(ValueError, match="commit"):
            updater.install_version(tmp_path / tag, cmd)
        assert not calls
    else:
        updater.install_version(tmp_path / tag, cmd)
        assert calls == [(f"{updater.REPO}/archive/{sha}.zip#subdirectory=scripts/dot_bridge", "tree-" + "b" * 40)]


def test_failed_installer_reports_redacted_diagnostic(tmp_path):
    import sys

    cmd = [
        sys.executable,
        "-c",
        "import sys; print('error: archive unavailable token=example-private',file=sys.stderr); sys.exit(2)",
    ]
    with pytest.raises(ValueError, match="archive unavailable") as failure:
        updater.install_version(tmp_path / "dot-bridge-v0.2.6", cmd)
    assert "example-private" not in str(failure.value)


def test_rollback_keeps_archive_updater(update, monkeypatch):
    import sys
    from dot_bridge import release_layout

    monkeypatch.setattr("dot_bridge.__version__", "0.2.6")

    _, root, _, launcher = update
    versions = root / VERSIONS
    tag = "dot-bridge-v0.2.2"
    (versions / tag).mkdir(parents=True)
    (versions / tag / "lease").touch()
    updater.point(versions, tag)
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", [str(launcher), "update", "--dry-run"])
    monkeypatch.setattr(release_layout, "has_module", lambda *_: True)
    monkeypatch.setattr(release_layout, "public_launcher", lambda _: launcher)
    monkeypatch.setattr(release_layout.subprocess, "call", lambda *_: pytest.fail("forwarded to Git updater"))
    release_layout.forward("dot_bridge")


@pytest.mark.parametrize("terminated", [True, False])
def test_install_diagnostics_scrub_both_streams_and_multiline_values(tmp_path, capfd, terminated):
    import sys

    header = "-----BEGIN " + "PRIVATE KEY-----"
    footer = "-----END " + "PRIVATE KEY-----"
    output = "error: invalid archive token=private-fixture\n" + header + "\nfixture-body"
    if terminated:
        output += "\n" + footer + "\ncheck the archive"
    command = [sys.executable, "-c", f"import sys; print({output!r}, flush=True); sys.exit(2)"]
    with pytest.raises(ValueError) as failure:
        updater.install_version(tmp_path / "dot-bridge-v0.2.6", command)
    diagnostic = capfd.readouterr().err + str(failure.value)
    assert "invalid archive" in diagnostic
    assert "private-fixture" not in diagnostic and "fixture-body" not in diagnostic
    assert ("check the archive" in diagnostic) == terminated


@pytest.mark.parametrize(
    "response,expected",
    [("rate", "rate limit"), ("cut", "incomplete"), ("html", "release site"), ("null", "release site")],
)
def test_release_lookup_reports_retry_without_using_invalid_metadata(update, monkeypatch, response, expected):
    from http.client import IncompleteRead
    from io import BytesIO
    from urllib.error import HTTPError

    args, root, _, _ = update

    def answer(url, timeout):
        if response == "rate":
            raise HTTPError(url, 403, "Forbidden", {"X-RateLimit-Remaining": "0", "Retry-After": "30"}, None)
        if response == "cut":
            raise IncompleteRead(b"", 40)
        return BytesIO(b"<html>" if response == "html" else b"null")

    monkeypatch.setattr(updater.release_archive.release_opener, "open", answer)
    result = updater.update_release(args)
    assert expected in result["error"].lower()
    assert "retry" in result["error"].lower()
    assert not (root / VERSIONS).exists()


def test_update_refuses_an_active_bootstrap_before_staging(update, monkeypatch):
    args, root, _, launcher = update

    def busy(bins):
        assert bins == launcher.parent
        raise BlockingIOError("Another installer runs. Retry after it finishes.")

    monkeypatch.setattr(updater, "public_writer", busy, raising=False)
    result = updater.update_release(args)
    assert "Another installer runs" in result.get("error", "")
    assert not (root / VERSIONS).exists()


def test_preview_then_apply_reuses_the_verified_archive(tmp_path, monkeypatch):
    import zipfile
    import sys

    tag = "dot-bridge-v0.2.6"
    tree = "tree-c8f57ae84f04fe445ac9" + "513140095313bcc53e0e"
    archive = tmp_path / "snapshot.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.comment = b"a" * 40
        package.writestr("repo/scripts/dot_bridge/pyproject.toml", b"approved project")
    downloads = []
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))

    def fetch(url, timeout):
        downloads.append(url)
        return archive.open("rb")

    monkeypatch.setattr(updater.release_archive.release_opener, "open", fetch)

    def build(argv, **kwargs):
        output = argv[-2]
        output.mkdir()
        with zipfile.ZipFile(output / "dot_bridge-0.2.6-py3-none-any.whl", "w") as wheel:
            wheel.writestr("dot_bridge-0.2.6.dist-info/METADATA", "Name: dot-bridge\nVersion: 0.2.6\n")

    monkeypatch.setattr(updater.release_archive.subprocess, "run", build)

    class StopInstall(Exception):
        pass

    def uv(argv, **kwargs):
        assert Path(argv[-1]).is_file()
        raise StopInstall()

    monkeypatch.setattr(updater.subprocess, "Popen", uv)
    for stage in ("preview", "apply"):
        folder = tmp_path / stage / tag
        folder.mkdir(parents=True)
        (folder / "lease").touch()
        with pytest.raises(StopInstall):
            updater._populate_release(folder, [sys.executable, updater.archive_url("a" * 40)], tree)
    assert len(downloads) == 1


@pytest.mark.parametrize("preview", [False, True])
def test_update_reports_installed_wheel_and_archive_identity(update, monkeypatch, preview):
    args, _, _, _ = update
    args.dry_run = preview
    install = updater.install_version
    source = updater.archive_url("a" * 40)

    def checked(folder, cmd):
        install(folder, cmd)
        return {"url": source, "git_tree": "b" * 40, "sha256": "c" * 64, "wheel": str(folder / "w/release.whl")}

    monkeypatch.setattr(updater, "install_version", checked)
    report = updater.update_release(args)
    assert report["archive"]["url"] == source
    assert report["archive"]["sha256"] == "c" * 64
    assert report["install"][-1] == report["archive"]["wheel"]


def test_update_preserves_install_folder_advice_when_windows_target_is_too_long(update, monkeypatch):
    args, root, _, launcher = update
    args.dry_run = True
    earlier = root.parent / (".dot-bridge-install-" + "1" * 32) / "tools/dot-bridge"
    earlier.mkdir(parents=True)
    (earlier / "uv-receipt.toml").touch()
    monkeypatch.setattr(updater, "install_root", lambda: earlier)
    monkeypatch.setattr(updater, "path_launcher", lambda: launcher)
    monkeypatch.setattr(updater, "os", SimpleNamespace(name="nt", path=os.path, environ=os.environ))
    monkeypatch.setattr(
        updater, "check_windows_target", lambda path: upgrade_install.check_windows_target(path / ("x" * 180))
    )
    report = updater.update_release(args)
    assert "limit 251" in report["error"]
    assert "install.ps1" in report["install_folder"]


@pytest.mark.parametrize(("as_json", "tty"), [(False, True), (False, False), (True, True)])
def test_deferred_update_finishes_with_what_to_close(update, monkeypatch, capsys, as_json, tty):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    from dot_bridge.cli import main

    args, _, home, _ = update
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.2.2", None))

    def defer(*_):
        raise upgrade_install.PublicationDeferred({"dot_bridge.exe": [88]}, automatic=True)

    monkeypatch.setattr(updater, "replace_first", defer)
    monkeypatch.setattr(upgrade_install, "owner_names", lambda _: ["editor.exe"])
    monkeypatch.setattr(upgrade_install, "holders", lambda _: [88])
    monkeypatch.setattr(upgrade_install, "owner_counts", lambda _: {"editor.exe": 1})
    code = main(["--codex-home", str(home), "update", "--to", args.to, *(["--json"] if as_json else [])])
    out = capsys.readouterr().out
    assert code == 13
    if as_json or not tty:
        report = json.loads(out)
        assert report["finished"] is False and report["profile_errors"] == 0
        last = report["publication"]["message"]
    else:
        last = out.splitlines()[-1]
    for word in ("2.0.0", "selected", "launcher", "editor.exe", "automatically", "close", "commands"):
        assert word in last.lower()


@pytest.mark.parametrize("tty", [True, False])
def test_update_already_selected(update, monkeypatch, capsys, tty):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    from dot_bridge.cli import main

    args, _, home, _ = update
    monkeypatch.setattr(updater, "base_version", lambda *_: ("2.0.0", None))
    cmd = ["--codex-home", str(home), "update", "--to", args.to]
    assert main(cmd) == 0
    out = capsys.readouterr().out
    if tty:
        assert out.lower().startswith("already at 2.0.0")
    else:
        assert json.loads(out)["finished"] is True
    assert main([*cmd, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["finished"] is True


def test_both_old_listeners_have_restart_commands(update, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    import socket
    from filelock import FileLock
    from dot_bridge import cli, gateway

    args, _, home, launcher = update
    records = home / ".dot_bridge"
    records.mkdir()
    monkeypatch.setattr(gateway, "_probe", lambda *_: dict(code_version="0.2.3+live", idle_seconds=60, in_flight=0))
    monkeypatch.setattr(gateway, "_reusable_token", lambda *_: None)
    with socket.socket() as server, FileLock(records / "gateway.owner"):
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        (records / f"serve-{port}.json").write_text(json.dumps(dict(pid=os.getpid(), version="0.2.2")))
        (records / "managed.json").write_text(
            json.dumps(
                dict(
                    pid=os.getpid(),
                    port=18920,
                    mode="worker",
                    instance="a" * 32,
                    code_version="0.2.3+live",
                    install_launcher=str(launcher),
                )
            )
        )
        cmd = ["--codex-home", str(home), "update", "--to", args.to, "--keep-gateways"]
        assert cli.main(cmd) == 0
        lines = capsys.readouterr().out.splitlines()[-2:]
        for n, ver in [(port, "0.2.2"), (18920, "0.2.3")]:
            assert any(
                str(n) in line
                and ver in line
                and str(os.getpid()) in line
                and "--graceful" in line
                and "--port" in line
                for line in lines
            )
        assert cli.main([*cmd, "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert {row["port"] for row in report["older_gateways"]} == {port, 18920}
        assert server.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)


def test_clean_rollback_preview_has_empty_guest_list(update, monkeypatch, capsys):
    from dot_bridge.cli import main

    _, _, home, _ = update
    monkeypatch.setattr(updater, "release", lambda pin: pin)
    assert main(["--codex-home", str(home), "update", "--to", "dot-bridge-v0.2.2", "--dry-run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["guest_kits"] == []
    assert "warning" not in report
