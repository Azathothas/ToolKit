# SPDX-License-Identifier: 0BSD
"""Interrupt the bootstrap process in an isolated copy of the released installer's mixed layout."""

import errno
import json
import os
from pathlib import Path
import shutil
import runpy
import subprocess
import sys

import pytest
from test_pending_publication import pending as pending

from dot_bridge import upgrade_install as bootstrap


COMPLETION = ("active", "committed", "retire-previous", "retire-selected")


def interrupt(root, bins, cut, fault):
    stage = bootstrap.store(root) / ".dot-bridge-rollback"
    old = json.loads((stage / "plan.json").read_bytes())["new"]
    paths = {
        "owner": stage / "preparing/owner.json",
        "prepare": stage / "preparing/plan.json",
        "guard": root / "Lib/site-packages/_dot_bridge_publication.py",
        "history": stage / (".dot-bridge-retire-" + old) / "plan.json",
        "selection": stage / "plan.json",
        "alias": bins / "cg_profile.exe",
        "active": root.parent / ".dot-bridge-active",
        "committed": stage / "committed",
        "retire-previous": stage.parent / (".dot-bridge-retire-" + old),
    }
    reached = False

    def cut_write(event, args):
        nonlocal reached
        if cut == "retire-selected":
            hit = event == "os.rename" and args[0] == str(stage)
        elif cut == "committed":
            hit = event == "open" and args[0] == str(paths[cut])
        else:
            hit = event == "os.rename" and args[1] == str(paths[cut])
        if hit and not reached:
            reached = True
            if fault == "kill":
                os._exit(97)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def install(prefix, private):
        (prefix / "Scripts").mkdir(parents=True)
        (prefix / "Lib/site-packages").mkdir(parents=True)
        shutil.copyfile(root / "uv-receipt.toml", prefix / "uv-receipt.toml")
        private.mkdir()
        for name in bootstrap.NAMES:
            (private / name).write_text("successor")
            shutil.copyfile(private / name, prefix / "Scripts" / name)

    def held(source, target, timeout=0):
        if target.name == "dot_bridge.exe" and (cut not in COMPLETION or source.read_text() != "successor"):
            raise PermissionError(13, "sharing violation")
        os.replace(source, target)

    bootstrap.publish = held
    bootstrap.start_publication_retry = lambda *_: None
    sys.addaudithook(cut_write)
    try:
        bootstrap.replace(root, bins, install, lambda p, b: bootstrap.install_guard(p, root, bins), finish=True)
    except OSError as exc:
        if reached and exc.errno == errno.ENOSPC:
            return 98
        raise
    return 0


@pytest.mark.parametrize("fault", ["kill", "full"])
@pytest.mark.parametrize("cut", ["owner", "prepare", "guard", "history", "selection", "alias", *COMPLETION])
def test_recover_after_cut(pending, cut, fault, monkeypatch):
    root, bins, _, stage, held, install = pending
    result = subprocess.run([sys.executable, __file__, root, bins, cut, fault], timeout=30)
    assert result.returncode == (97 if fault == "kill" else 98)
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    selected = bootstrap.generation(root, name) / "tools/dot-bridge"
    assert (selected / "Scripts/dot_bridge.exe").read_text() in {"0.2.2", "successor"}
    expected = "successor" if cut in COMPLETION else "original"
    assert (bins / "dot_bridge.exe").read_text() == expected
    # Load the actual guard embedded in each public image's own environment. The OS stand-in
    # checks which private executable that guard starts, without allowing the probe to retry the swap.
    from dot_bridge import __main__ as entry

    prefixes = [root, *stage.parent.glob("*/tools/dot-bridge")]
    with monkeypatch.context() as probe:
        probe.setattr(entry, "run", entry.run)
        probe.setattr(entry, "cg_profile", entry.cg_profile)
        calls = []
        probe.setattr(subprocess, "call", lambda args: calls.append(args[0]) or 0)
        for alias in sorted(bootstrap.NAMES):
            image = (bins / alias).read_bytes()
            prefix = next(p for p in prefixes if (p / "Scripts" / alias).read_bytes() == image)
            guard = runpy.run_path(str(prefix / "Lib/site-packages/_dot_bridge_publication.py"))
            probe.setattr(sys, "argv", [str(bins / alias), "--dry-run"])
            guard["publication_guard"](root, bins)
            assert entry.run() == 0 and calls.pop() == selected / "Scripts" / alias
    with pytest.raises(bootstrap.PublicationDeferred):
        bootstrap.replace(root, bins, lambda p, b: install(p, b, "retry"), lambda *_: None, finish=True)
    held.clear()
    bootstrap.recover(root, bins)
    assert not stage.exists() and all((bins / n).read_text() == "retry" for n in bootstrap.NAMES)


if __name__ == "__main__":
    raise SystemExit(interrupt(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:]))


def test_released_watcher_finishes_after_preparing_process_dies(pending, monkeypatch):
    root, bins, _, stage, held, _ = pending
    cut = subprocess.run([sys.executable, __file__, root, bins, "guard", "kill"], timeout=30)
    assert cut.returncode == 97
    draft = json.loads((stage / "preparing/plan.json").read_bytes())["new"]
    abandoned = bootstrap.generation(root, draft)
    assert abandoned.is_dir()
    released = runpy.run_path(str(root / "Lib/site-packages/_dot_bridge_publication.py"))
    held.clear()
    released["recover"](root, bins)
    assert not stage.exists()
    assert (bins / "dot_bridge.exe").read_text() == "0.2.2"
    monkeypatch.setattr(bootstrap, "folder_busy", lambda *_: [])
    bootstrap.retire(root, bins, uninstall=True)
    bootstrap.retire(root, bins, uninstall=True)
    assert not abandoned.exists() and not bootstrap.aside_dir(bins, draft).exists()


def test_released_guard_finishes_a_superseding_publication(pending, tmp_path, monkeypatch):
    import history

    root, bins, _, stage, held, install = pending
    history.unpack(tmp_path, "dot-bridge-v0.2.4", "src/dot_bridge/upgrade_install.py")
    released = runpy.run_path(str(tmp_path / "src/dot_bridge/upgrade_install.py"))
    first = json.loads((stage / "plan.json").read_bytes())["new"]
    with pytest.raises(bootstrap.PublicationDeferred):
        bootstrap.replace(root, bins, lambda p, b: install(p, b, "successor"), lambda *_: None, finish=True)
    # A guard loaded before the installer took the lock can acquire it after selection.
    held.clear()
    released["recover"](root, bins, immediate=True)
    monkeypatch.setattr(bootstrap, "folder_busy", lambda *_: [])
    for _ in range(2):
        bootstrap.retire(root, bins, uninstall=True)
    assert not root.exists()
    assert not bootstrap.aside_dir(bins, first).exists()
    assert all((bins / n).read_text() == "successor" for n in bootstrap.NAMES)
