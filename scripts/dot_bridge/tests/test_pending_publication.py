# SPDX-License-Identifier: 0BSD
import json
import os
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path

import pytest

from dot_bridge import upgrade_install as bootstrap


@pytest.fixture
def pending(tmp_path, monkeypatch):
    # Use the released writer and its guard, including the store and record names it chose.

    fixtures = Path(__file__).parent / "fixtures/update_022"
    monkeypatch.syspath_prepend(str(fixtures))
    from prepare import RELEASES

    import history

    history.unpack(tmp_path, RELEASES["0.2.2"][0], "src/dot_bridge/upgrade_install.py")
    source = (tmp_path / "src/dot_bridge/upgrade_install.py").read_text(encoding="utf-8")
    from types import ModuleType

    old = ModuleType("released_installer")
    exec(compile(source, "<released installer>", "exec"), old.__dict__)
    old.STANDALONE_SOURCE = source
    home = tmp_path / "home/user"
    root, bins, data = home / "tools/dot-bridge", home / "bin", home / "Local"
    bins.mkdir(parents=True)
    data.mkdir()
    receipt = "\n".join("[[tool.entrypoints]]\ninstall-path = " + json.dumps(str(bins / n)) for n in sorted(old.NAMES))

    def install(prefix, private, value):
        (prefix / "Lib/site-packages").mkdir(parents=True)
        (prefix / "Scripts").mkdir()
        private.mkdir(exist_ok=True)
        (prefix / "uv-receipt.toml").write_text(receipt)
        for name in old.NAMES:
            (private / name).write_text(value)
            shutil.copyfile(private / name, prefix / "Scripts" / name)

    install(root, bins, "original")
    old.open_store(root, bins, data)
    stage = old.store(root) / ".dot-bridge-rollback"
    held = {"dot_bridge.exe"}

    def publish(source, target, timeout=30):
        if target.name in held:
            error = PermissionError(13, "sharing violation")
            error.winerror = 32
            raise error
        os.replace(source, target)

    for module in (old, bootstrap):
        monkeypatch.setattr(module, "publish", publish)
        monkeypatch.setattr(module, "holders", lambda _: [])
        monkeypatch.setattr(module, "start_publication_retry", lambda *_: None)
        monkeypatch.setattr(module, "install_lock", lambda _: nullcontext())
    with pytest.raises(old.PublicationDeferred):
        old.replace(
            root,
            bins,
            lambda p, b: install(p, b, "0.2.2"),
            lambda p, b: [old.install_guard(prefix, root, bins) for prefix in (root, p)],
            finish=True,
        )
    return root, bins, data, stage, held, install


def test_retarget_verified_022_transaction(pending, monkeypatch):
    root, bins, data, stage, held, install = pending
    old_id = json.loads((stage / "plan.json").read_bytes())["new"]
    old_prefix = bootstrap.generation(root, old_id) / "tools/dot-bridge"
    monkeypatch.setattr(bootstrap, "install_candidate", lambda uv, src, p, b, **kw: install(p, b, src))
    monkeypatch.setattr(bootstrap, "bind_candidate", lambda *a: "0.2.5")
    with pytest.raises(bootstrap.PublicationDeferred):
        bootstrap.main("uv", root.parent, bins, "0.2.5", data, "dot-bridge-v0.2.5")
    plan = json.loads((stage / "plan.json").read_bytes())
    assert plan["new"] != old_id
    assert (bins / "dot_bridge.exe").read_text() == "original"
    assert (bins / "dot-bridge.exe").read_text() == "0.2.5"
    for prefix in (root, old_prefix):
        assert (prefix / "Lib/site-packages/_dot_bridge_publication.py").read_text() == Path(
            bootstrap.__file__
        ).read_text()
    held.clear()
    bootstrap.resume_publication(root, bins, plan["new"])
    assert not stage.exists()
    assert all((bins / n).read_text() == "0.2.5" for n in bootstrap.NAMES)
    monkeypatch.setattr(bootstrap, "folder_busy", lambda folder, _: [42] if folder == old_prefix.parents[1] else [])
    bootstrap.retire(root, bins, uninstall=True)
    assert old_prefix.is_dir()
    monkeypatch.setattr(bootstrap, "folder_busy", lambda *_: [])
    bootstrap.retire(root, bins, uninstall=True)
    assert not old_prefix.exists()


def test_preview_reports_live_holders_and_selection(pending, monkeypatch):
    from dot_bridge import updater
    import sys

    root, bins, _, stage, _, _ = pending
    prefix = bootstrap.generation(root, json.loads((stage / "plan.json").read_bytes())["new"]) / "tools/dot-bridge"
    monkeypatch.setattr(bootstrap, "holders", lambda target: [21, 22] if target == bins / "dot_bridge.exe" else [])
    monkeypatch.setitem(sys.modules, "psutil", None)
    rows = '"ProcessId","ParentProcessId","Name"\n"21","42","dot_bridge.exe"\n"22","42","dot_bridge.exe"\n"42","0","editor.exe"'
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, rows))
    before = {p: p.read_bytes() for p in stage.iterdir() if p.is_file()}
    report = updater.publication_preview(prefix, bins, "dot-bridge-v0.2.5", install=True)
    assert report["launchers"] == {"dot_bridge.exe": {"editor.exe": 2}}
    assert "dot-bridge-v0.2.5" in report["message"] and "editor.exe (2)" in report["message"]
    assert "install" in report["message"].lower() and "select" in report["message"].lower()
    assert before == {p: p.read_bytes() for p in before}


def test_public_dispatch_reads_selection_after_recovery(pending, monkeypatch):
    import sys
    from dot_bridge import __main__ as entry

    root, bins, _, stage, _, install = pending
    name = "a" * 16
    folder = bootstrap.generation(root, name)
    install(folder / "tools/dot-bridge", folder / "bin", "successor")

    def superseded(*args, **kwargs):
        plan = json.loads((stage / "plan.json").read_bytes())
        bootstrap.atomic_text(stage / "plan.json", json.dumps(dict(plan, old=plan["new"], new=name)))

    monkeypatch.setattr(bootstrap, "recover", superseded)
    monkeypatch.setattr(entry, "run", entry.run)
    monkeypatch.setattr(entry, "cg_profile", entry.cg_profile)
    monkeypatch.setattr(sys, "argv", [str(bins / "dot_bridge.exe"), "mcp"])
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda argv: calls.append(argv) or 0)
    bootstrap.publication_guard(root, bins)
    assert entry.run() == 0
    assert calls == [[folder / "tools/dot-bridge/Scripts/dot_bridge.exe", "mcp"]]


def test_verified_publication_takes_over_a_queued_first_installation(pending, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import updater

    root, _, _, stage, _, _ = pending
    base = bootstrap.generation(root, json.loads((stage / "plan.json").read_bytes())["new"]) / "tools/dot-bridge"
    intent = root / ".bridge-versions/first-publication.json"
    intent.parent.mkdir()
    content = '{"tag":"dot-bridge-v0.2.2","status":"pending"}'
    intent.write_text(content)
    monkeypatch.setattr(updater, "install_root", lambda: root)
    monkeypatch.setattr(updater, "os", SimpleNamespace(name="nt"))
    assert updater.settled_root("dot_bridge update --dry-run") == base
    assert intent.read_text() == content


def test_retained_process_resolves_pending_generation_via_its_receipt(pending):
    from dot_bridge.release_layout import newest_build

    root, bins, _, stage, _, install = pending
    prior = "b" * 16
    previous = bootstrap.generation(root, prior)
    install(previous / "tools/dot-bridge", previous / "bin", "former")
    retirement = stage.parent / (".dot-bridge-retire-" + "c" * 16)
    retirement.mkdir()
    (retirement / "plan.json").write_text(json.dumps({"old": prior, "new": "c" * 16}))
    (retirement / "owner.json").write_text(json.dumps([str(root), str(bins)]))
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    assert newest_build(previous / "tools/dot-bridge") == bootstrap.generation(root, name) / "tools/dot-bridge"


def test_timer_in_verified_base_stays_selected_while_its_public_alias_is_held(pending, monkeypatch):
    import sys
    from types import SimpleNamespace
    from dot_bridge import distribution, release_layout

    root, bins, _, stage, _, _ = pending
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    base = bootstrap.generation(root, name) / "tools/dot-bridge"
    windows = SimpleNamespace(name="nt")
    monkeypatch.setattr(release_layout, "os", windows)
    monkeypatch.setattr(distribution, "os", windows)
    monkeypatch.setattr(distribution.sysconfig, "get_path", lambda _: Path(sys.prefix) / "Scripts")
    monkeypatch.setattr(distribution, "installed_command", lambda: bins / "dot_bridge.exe")
    monkeypatch.setattr(sys, "prefix", str(base))
    assert distribution.is_selected()
    monkeypatch.setattr(sys, "prefix", str(root))
    assert not distribution.is_selected()
