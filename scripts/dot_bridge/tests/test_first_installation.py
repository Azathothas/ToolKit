# SPDX-License-Identifier: 0BSD
import os
import subprocess
import sys

import history
import pytest

from dot_bridge import updater


@pytest.mark.parametrize("version", [*(f"0.1.{n}" for n in range(14, 21)), "0.2.0", "0.2.1"])
def test_gateway_advice_matches_released_dispatch(tmp_path, monkeypatch, version):
    ref = "dot-bridge-v" + version if version != "0.2.1" else "c921732b"
    path = "src/dot_bridge/release_layout.py"
    history.unpack(tmp_path, ref, path)
    source = tmp_path / path
    scope = dict(__name__="dot_bridge.released_layout", __file__=str(source))
    exec(compile(source.read_bytes(), str(source), "exec"), scope)
    target = "dot-bridge-v0.2.2"
    versions = tmp_path / ".bridge-versions"
    folder = versions / target
    site = "Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages"
    module = folder / "tools/dot-bridge" / site / "dot_bridge/autostart.py"
    module.parent.mkdir(parents=True)
    module.touch()
    (versions / "current").write_text(target)
    (folder / "lease").touch()
    scope.update(reconcile_releases=lambda _: None, public_launcher=lambda _: tmp_path / "dot_bridge")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "gateway", "autostart", "check"])
    monkeypatch.setattr(subprocess, "call", lambda *_: 42)
    advice = updater.old_base("dot-bridge-v" + version, target)
    try:
        scope["forward"]("dot_bridge")
    except SystemExit as result:
        assert result.code == 42
        assert "gateway autostart check" not in (advice or {}).get("problem", "")
    else:
        assert "gateway autostart check" in advice["problem"]
    if version.startswith("0.1."):
        assert "configuration update" in advice["problem"]
    else:
        assert advice is None


@pytest.mark.parametrize("action", ["check", "status", "disable", "older_target"])
def test_existing_scheduler_helper_reaches_selection_after_update(tmp_path, monkeypatch, action):
    from types import ModuleType
    from dot_bridge import release_layout
    import dot_bridge

    ref = "dot-bridge-v0.1.15"
    path = "src/dot_bridge/release_layout.py"
    history.unpack(tmp_path, ref, path)
    source = tmp_path / path
    released = ModuleType("dot_bridge.release_layout")
    released.__file__ = str(source)
    exec(compile(source.read_bytes(), str(source), "exec"), released.__dict__)
    monkeypatch.setitem(sys.modules, released.__name__, released)
    monkeypatch.setattr(dot_bridge, "release_layout", released)
    site = tmp_path / ("Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages")
    module = site / "dot_bridge/release_layout.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(source.read_bytes())
    tag = "dot-bridge-v0.2.2"
    folder = tmp_path / ".bridge-versions" / tag
    folder.mkdir(parents=True)
    (folder / "lease").touch()
    (folder.parent / "current").write_text(tag)
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(released, "reconcile_releases", lambda _: None)
    monkeypatch.setattr(released, "public_launcher", lambda _: tmp_path / "dot_bridge")
    if action != "older_target":
        target_module = folder / "tools/dot-bridge" / site.relative_to(tmp_path) / "dot_bridge/autostart.py"
        target_module.parent.mkdir(parents=True)
        target_module.touch()
    monkeypatch.syspath_prepend(str(site))
    profile = ["--codex-home", str(tmp_path)] if action == "check" else ["--profile", "check"]
    argv = ["dot_bridge", *profile, "gateway", "autostart", "check" if action == "older_target" else action, "--json"]
    monkeypatch.setattr(sys, "argv", argv)
    release_layout.protect_scheduled_checks(tmp_path)
    for hook in site.glob("*.pth"):
        exec(hook.read_text(), {})
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda cmd: calls.append(cmd) or 0)
    if action != "check":
        released.forward("dot_bridge")
        assert not calls
        return
    with pytest.raises(SystemExit):
        released.forward("dot_bridge")
    assert calls[0][-len(argv[1:]) :] == argv[1:]
    assert calls[0][0].is_relative_to(folder)


@pytest.mark.parametrize("outcome", ["commit", "rollback", "unfinished", "full_disk"])
def test_first_update_from_released_updater(tmp_path, monkeypatch, capsys, outcome):
    import json
    from dot_bridge import distribution

    root = tmp_path / "tools/dot-bridge"
    versions = root / ".bridge-versions"
    tag = "dot-bridge-v" + distribution.__version__
    candidate = versions / tag / "tools/dot-bridge"
    candidate.mkdir(parents=True)
    launcher = tmp_path / "bin" / ("dot_bridge.exe" if os.name == "nt" else "dot_bridge")
    monkeypatch.setattr(sys, "prefix", str(candidate))
    site = root / ("Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages")
    (site / "dot_bridge-0.1.15.dist-info").mkdir(parents=True)
    (site / "dot_bridge").mkdir()
    (site / "dot_bridge/release_layout.py").touch()
    (root / "uv-receipt.toml").write_text("[[tool.entrypoints]]\ninstall-path = " + json.dumps(str(launcher)))
    (versions / "current").write_text(tag)
    monkeypatch.setattr(updater, "public_launcher", lambda _: launcher)
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.1.15", None))
    workers = []
    monkeypatch.setattr(updater, "start_first_publication", lambda: workers.append(tag))

    def replace(*args):
        workers.append(args[:2])
        if outcome == "full_disk":
            import errno

            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(updater, "replace_first", replace)
    distribution.version_info()
    assert not workers
    journal = versions / "previous"
    journal.write_text(json.dumps({"selection": None, "stops": {}}))
    with updater.writer(root):
        info = distribution.version_info()
        assert workers == [tag]
        message = info["first_installation"]["message"]
        assert "automatically" in message and "dot_bridge version --json" in message
        assert message in capsys.readouterr().err  # The released updater consumes stdout.

    if outcome != "unfinished":
        journal.unlink()
    if outcome == "rollback":
        (versions / "current").unlink()
    updater.finish_first_update()
    assert ((root, launcher) in workers) == (outcome in {"commit", "full_disk"})
    if outcome == "full_disk":
        state = json.loads((versions / "first-publication.json").read_bytes())
        assert "No space left" in state["message"]
        assert state["message"].endswith("dot_bridge update --to " + tag)


@pytest.mark.parametrize("done", [False, True])
def test_late_helper_does_not_report_a_replacement_of_another_update_as_failed(tmp_path, monkeypatch, done):
    """Seen on Windows: an update was cut off and repeated. The helper of the first one met mixed launchers."""
    import json
    from dot_bridge import distribution

    root = tmp_path / "tools/dot-bridge"
    tag = "dot-bridge-v" + distribution.__version__
    versions = root / ".bridge-versions"
    candidate = versions / tag / "tools/dot-bridge"
    candidate.mkdir(parents=True)
    site = root / ("Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages")
    (site / "dot_bridge-0.1.15.dist-info").mkdir(parents=True)
    (root / "uv-receipt.toml").touch()
    (versions / "current").write_text(tag)
    intent = versions / "first-publication.json"
    intent.write_text(json.dumps({"tag": tag, "status": "pending"}))
    if not done:
        stage = root.parent / ".dot-bridge-rollback"
        stage.mkdir()
        (stage / "plan.json").write_text(json.dumps({"old": "", "new": "0" * 32, "finish": True}))
        (stage / "publishing").touch()
    roots = iter([root, tmp_path / "replacement"] if done else [root, root])
    monkeypatch.setattr(updater, "install_root", lambda: next(roots))
    monkeypatch.setattr(sys, "prefix", str(candidate))
    monkeypatch.setattr(updater, "public_launcher", lambda _: tmp_path / "bin/dot_bridge.exe")

    def mixed(*_):
        raise subprocess.CalledProcessError(1, "verify_tool")

    monkeypatch.setattr(updater, "base_version", mixed)
    updater.finish_first_update()
    assert not intent.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX launcher publication")
def test_live_selected_process_sees_the_new_first_installation(tmp_path):
    from dot_bridge import release_layout

    root = tmp_path / "tools/dot-bridge"
    selected = root / ".bridge-versions/dot-bridge-v0.2.2/tools/dot-bridge"
    replacement = root / ".bridge-first/release-example/tools/dot-bridge"
    scripts = replacement / "bin"
    scripts.mkdir(parents=True)
    (scripts / "dot_bridge").touch()
    pivot = root / ".bridge-first/commands"
    pivot.symlink_to(scripts)
    public = tmp_path / "dot_bridge"
    public.symlink_to(pivot / "dot_bridge")
    import json

    receipt = "[[tool.entrypoints]]\ninstall-path = " + json.dumps(str(public))
    for prefix in (root, replacement):
        (prefix / "uv-receipt.toml").write_text(receipt)
    assert release_layout.install_root(selected) == replacement


@pytest.fixture
def generations(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from dot_bridge import release_layout

    anchor = tmp_path / "uv/dot-bridge"
    anchor.mkdir(parents=True)
    store = tmp_path / "installs"
    retired, active, staging = (c * 32 for c in "abc")
    for name in (retired, active, staging):
        root = store / name / "tools/dot-bridge"
        root.mkdir(parents=True)
        (root / "uv-receipt.toml").touch()
    (anchor.parent / ".dot-bridge-store").write_text(str(store))
    (anchor.parent / ".dot-bridge-active").write_text(active)
    receipt = store / (".dot-bridge-retire-" + active)
    receipt.mkdir()
    (receipt / "owner.json").write_text(json.dumps([str(anchor), str(tmp_path / "bin")]))
    (receipt / "plan.json").write_text(json.dumps({"old": retired, "new": active}))
    monkeypatch.setattr(release_layout, "os", SimpleNamespace(name="nt"))
    return tuple(store / name / "tools/dot-bridge" for name in (retired, active, staging))


def test_running_generation_uses_the_anchor_selection_after_a_second_publication(generations):
    from dot_bridge import release_layout

    first, second, _ = generations
    assert release_layout.install_root(first) == second
    pinned = first / release_layout.VERSIONS / "dot-bridge-v0.2.0/tools/dot-bridge"
    assert release_layout.install_root(pinned) == second


def test_unpublished_generation_uses_its_private_receipt_while_an_older_generation_retires(generations):
    from dot_bridge import release_layout

    _, _, candidate = generations
    assert release_layout.install_root(candidate) == candidate


@pytest.mark.parametrize("failure", ["truncated", "missing_status", "launch"])
def test_version_survives_a_failed_publication_handoff(tmp_path, monkeypatch, failure):
    import errno
    import json
    from dot_bridge import distribution

    tag = "dot-bridge-v" + distribution.__version__
    versions = tmp_path / ".bridge-versions"
    prefix = versions / tag / "tools/dot-bridge"
    prefix.mkdir(parents=True)
    (versions / "current").write_text(tag)
    intent = versions / "first-publication.json"
    state = {"tag": tag}
    if failure == "launch":
        state["status"] = "pending"
    original = "{" if failure == "truncated" else json.dumps(state)
    intent.write_text(original)
    monkeypatch.setattr(sys, "prefix", str(prefix))

    def unavailable():
        raise OSError(errno.EAGAIN, "Process limit reached")

    monkeypatch.setattr(updater, "start_first_publication", unavailable)
    info = distribution.version_info()
    assert info["version"] == distribution.__version__
    assert "dot_bridge update --to " + tag in info["first_installation"]["message"]
    assert intent.read_text() == original


def test_private_release_verification_prepares_checks_before_selection(tmp_path, monkeypatch):
    import json
    from dot_bridge import distribution

    root = tmp_path / "tool"
    versions = root / ".bridge-versions"
    tag = "dot-bridge-v" + distribution.__version__
    folder = versions / tag
    candidate = folder / "tools/dot-bridge"
    candidate.mkdir(parents=True)
    public = tmp_path / "bin/dot_bridge"
    (root / "uv-receipt.toml").write_text("[[tool.entrypoints]]\ninstall-path = " + json.dumps(str(public)))
    monkeypatch.setattr(sys, "prefix", str(candidate))
    monkeypatch.setattr(sys, "argv", [str(folder / "bin/dot_bridge"), "version", "--json"])
    monkeypatch.setattr(updater, "installed_base_tag", lambda _: "dot-bridge-v0.1.15")
    monkeypatch.setattr(updater, "base_version", lambda *_: ("0.1.15", None))
    monkeypatch.setattr(updater, "public_launcher", lambda _: public)
    monkeypatch.setattr(updater, "start_first_publication", lambda: pytest.fail("published before selection"))
    calls = []
    monkeypatch.setattr(updater, "protect_scheduled_checks", calls.append)
    distribution.version_info()
    assert not calls
    with updater.writer(root):
        distribution.version_info()
    assert calls == [root]
    assert not (versions / "current").exists()
    assert not (versions / "first-publication.json").exists()


@pytest.fixture
def replaced_in_the_background(tmp_path, monkeypatch):
    """An update has ended, and its helper still replaces the first installation. The commands are mixed until it ends."""
    import json
    from types import SimpleNamespace

    root = tmp_path / "tools/dot-bridge"
    versions = root / ".bridge-versions"
    versions.mkdir(parents=True)
    (root / "uv-receipt.toml").write_text('[tool]\nrequirements = [{ name = "dot-bridge" }]\n')
    intent = versions / "first-publication.json"
    intent.write_text(json.dumps({"tag": "dot-bridge-v0.2.2", "status": "pending"}))
    os.utime(intent, (os.stat(intent).st_atime, os.stat(intent).st_mtime - 60))

    def base_version(*_):
        if intent.exists():
            raise subprocess.CalledProcessError(1, [str(root / "python"), "-IB", "-c", "verify_tool"])
        return "0.2.2", None

    monkeypatch.setattr(updater, "install_root", lambda: root)
    monkeypatch.setattr(updater, "release", lambda tag: tag)
    monkeypatch.setattr(updater, "public_launcher", lambda _: tmp_path / "bin/dot_bridge")
    monkeypatch.setattr(updater, "base_version", base_version)
    monkeypatch.setattr(updater, "path_launcher", lambda: None)  # The update stops here, after the critical question.
    if os.name == "posix":
        from dot_bridge import posix_install, upgrade_install

        monkeypatch.setattr(posix_install, "staging_advice", lambda _: None)
        monkeypatch.setattr(upgrade_install, "posix_publication_directory", lambda _: None)
    args = SimpleNamespace(to="dot-bridge-v0.2.1", dry_run=False, keep_gateways=False)
    return root, intent, args


@pytest.mark.skipif(os.name != "posix", reason="A waiting command on Windows holds the launcher that is replaced")
def test_update_waits_for_the_replacement_of_the_previous_one(replaced_in_the_background, capsys):
    """Seen on Windows: the way back, seconds after an update, answered with the command line of a failed check."""
    import threading
    import time
    from filelock import FileLock

    root, intent, args = replaced_in_the_background
    held = threading.Event()

    def helper():
        with FileLock(str(root / ".bridge-first-publication.lock")):
            held.set()
            time.sleep(1)
            intent.unlink()

    worker = threading.Thread(target=helper)
    worker.start()
    held.wait(5)
    report = updater.update_release(args)
    worker.join()
    assert report["error"].endswith("first on PATH and retry.")
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    assert "previous update" in lines[0]


def test_update_names_the_command_when_the_replacement_goes_on(replaced_in_the_background, monkeypatch):
    from filelock import FileLock

    root, _, args = replaced_in_the_background
    monkeypatch.setattr(updater, "REPLACEMENT_WAIT_S", 0.5, raising=False)
    with FileLock(str(root / ".bridge-first-publication.lock")):
        report = updater.update_release(args)
    assert "Nothing was changed" in report["error"]
    assert report["error"].endswith("dot_bridge update --to dot-bridge-v0.2.1")


@pytest.mark.parametrize("held_by_others", [False, True])
def test_half_replaced_launchers_are_no_raw_error(replaced_in_the_background, monkeypatch, held_by_others):
    """The helper has ended, but an open program holds a launcher. Then the launchers fit no installation."""
    import json

    root, intent, args = replaced_in_the_background
    stage = root.parent / ".dot-bridge-rollback"
    stage.mkdir()
    (stage / "plan.json").write_text(json.dumps({"old": "", "new": "0" * 32, "finish": True}))
    (stage / "publishing").touch()
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as program:
        pid = program.pid if held_by_others else os.getpid()
        (stage / "pending.json").write_text(json.dumps({"blocked": {"dot_bridge.exe": [pid]}}))
        report = updater.update_release(args)
        program.communicate(b"\n")
    assert "Nothing was changed" in report["error"]
    assert "verify_tool" not in report["error"]
    assert ("started by" in report["error"]) == held_by_others
    assert report["error"].endswith("dot_bridge update --to dot-bridge-v0.2.1")


def test_only_a_running_replacement_is_waited_for(replaced_in_the_background):
    import json

    root, intent, _ = replaced_in_the_background
    assert not updater.replacement_runs(root)  # Its helper is gone. The update itself takes the work over.
    os.utime(intent)
    assert updater.replacement_runs(root)  # Queued just now. The helper starts.
    intent.write_text(json.dumps({"status": "manual"}))
    assert not updater.replacement_runs(root)


@pytest.mark.parametrize("patch", [2, 3, 4])
def test_first_gateway_autostart_boundary(patch):
    base = f"dot-bridge-v0.2.{patch}"
    assert updater.needs_first_publication(base, "dot-bridge-v0.2.5") == (patch < 4)
    assert not updater.needs_first_publication(base, "dot-bridge-v0.2.2")
