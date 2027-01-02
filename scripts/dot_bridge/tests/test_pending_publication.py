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
    monkeypatch.setattr(bootstrap, "bind_candidate", lambda *a: "0.2.7")
    with pytest.raises(bootstrap.PublicationDeferred):
        bootstrap.main("uv", root.parent, bins, "0.2.7", data, "dot-bridge-v0.2.7")
    plan = json.loads((stage / "plan.json").read_bytes())
    assert plan["new"] != old_id
    assert (bins / "dot_bridge.exe").read_text() == "original"
    assert (bins / "dot-bridge.exe").read_text() == "0.2.7"
    for prefix in (root, old_prefix):
        assert (prefix / "Lib/site-packages/_dot_bridge_publication.py").read_text() == Path(
            bootstrap.__file__
        ).read_text()
    held.clear()
    bootstrap.resume_publication(root, bins, plan["new"])
    assert not stage.exists()
    assert all((bins / n).read_text() == "0.2.7" for n in bootstrap.NAMES)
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
    report = updater.publication_preview(updater.pending_launchers(prefix), bins, "dot-bridge-v0.2.7", install=True)
    assert report["launchers"] == {"dot_bridge.exe": {"editor.exe": 1}}
    assert "dot-bridge-v0.2.7" in report["message"] and "editor.exe (1)" in report["message"]
    assert "install" in report["message"].lower() and "select" in report["message"].lower()
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.parametrize("held", [["dot_bridge.exe"], []])
@pytest.mark.parametrize("refusal", [ValueError("The release API is at its hourly limit."), TimeoutError("no answer")])
def test_preview_names_the_holders_without_an_answer_of_the_release_site(tmp_path, monkeypatch, capsys, held, refusal):
    from types import SimpleNamespace
    from dot_bridge import updater

    bins = tmp_path / "bin"
    receipt = {"tool": {"requirements": [{"name": "dot-bridge"}]}}
    entry = json.dumps({"install-path": str(bins / "dot_bridge.exe"), "name": "dot_bridge"}).replace('": ', '" = ')
    (tmp_path / "uv-receipt.toml").write_text(
        f'[tool]\nrequirements = [{{ name = "{receipt["tool"]["requirements"][0]["name"]}" }}]\nentrypoints = [{entry}]\n'
    )
    asked = []

    def release(pin):
        asked.append(pin)
        raise refusal

    monkeypatch.setattr(updater, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setattr("dot_bridge.release_layout.os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setattr(updater, "settled_root", lambda retry: tmp_path)
    monkeypatch.setattr(updater, "pending_launchers", lambda root: asked.append("look") or held)
    monkeypatch.setattr(updater, "release", release)
    monkeypatch.setattr("dot_bridge.upgrade_install.holders", lambda target: asked.append("search") or [21, 22])
    monkeypatch.setattr("dot_bridge.upgrade_install.owner_counts", lambda pids: {"editor.exe": len(pids)})
    report = updater.update_release(SimpleNamespace(to=None, dry_run=True, keep_gateways=False, unattended=False))
    # Only a refusal needs this look. With an answer the preview looks later, and a second search takes seconds.
    assert asked == [None, "look", *["search" for _ in held]] and str(refusal) in report["error"]
    if held:
        assert report["publication"]["launchers"] == {"dot_bridge.exe": {"editor.exe": 2}}
        assert "editor.exe (2)" in report["publication"]["message"]
    else:
        assert "publication" not in report


@pytest.mark.parametrize("intent", [True, False])
def test_version_that_started_before_the_publication_names_it(pending, monkeypatch, intent):
    """The old launcher adds the state. A call that passed it just before the publication reaches the selected release."""
    import sys
    from types import SimpleNamespace
    from dot_bridge import distribution, release_layout, updater

    root, bins, _, stage, held, _ = pending
    tag = "dot-bridge-v" + distribution.__version__
    versions = root / release_layout.VERSIONS
    private = versions / tag / "tools/dot-bridge"
    private.mkdir(parents=True)
    (versions / "current").write_text(tag)
    if intent:  # The helper removes it after the first attempt, while the launcher is still held.
        (versions / "first-publication.json").write_text(json.dumps({"tag": tag, "status": "pending"}))
    windows = SimpleNamespace(**(vars(os) | {"name": "nt"}))
    for module in (distribution, release_layout, updater):
        monkeypatch.setattr(module, "os", windows)
    monkeypatch.setattr(sys, "prefix", str(private))
    monkeypatch.setattr(distribution, "build_commit", lambda: None)
    monkeypatch.setattr(distribution, "installed_command", lambda: bins / "dot_bridge.exe")
    info = distribution.version_info()
    assert info["version"] == distribution.__version__ and info["publication_state"] == "publication_deferred"
    held.clear()
    bootstrap.recover(root, bins)
    assert not stage.exists() and "publication_state" not in distribution.version_info()


STATES = {
    "left by 0.2.2": True,
    "retargeted by this version": True,
    "without its marker": False,
    "without its plan": False,
    "with a broken plan": False,
    "with a plan that does not finish": False,
    "retired": False,
    "finished": False,
    "no transaction": False,
}


@pytest.mark.parametrize("state", STATES)
def test_a_version_query_knows_each_state_of_a_publication(pending, monkeypatch, state):
    """It looks for the marker first, without the updater. No state in which a publication goes on may lack it."""
    from types import SimpleNamespace
    from dot_bridge import distribution, release_layout
    from dot_bridge.updater import publication_under_way

    root, bins, _, stage, held, install = pending
    plan = stage / "plan.json"
    names = [json.loads(plan.read_bytes())["new"]]
    if state == "retargeted by this version":
        with pytest.raises(bootstrap.PublicationDeferred):
            bootstrap.replace(root, bins, lambda p, b: install(p, b, "0.2.7"), lambda p, b: None, finish=True)
        names.append(json.loads(plan.read_bytes())["new"])
        assert names[0] != names[1]
    elif state == "without its marker":
        (stage / "publishing").unlink()
    elif state == "without its plan":
        plan.unlink()
    elif state == "with a broken plan":
        plan.write_text("{")
    elif state == "with a plan that does not finish":
        plan.write_text(json.dumps({"old": None, "new": names[0]}))
    elif state == "retired":
        stage.rename(stage.with_name(".dot-bridge-retire-" + names[0]))
    elif state == "finished":
        held.clear()
        bootstrap.recover(root, bins)
    elif state == "no transaction":
        shutil.rmtree(stage)
    places = [root, *(bootstrap.generation(root, name) / "tools/dot-bridge" for name in names)]
    places.append(root.parent / (bootstrap.EARLIER + names[0]) / "tools/dot-bridge")
    monkeypatch.setattr(distribution, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setattr(distribution, "build_commit", lambda: None)
    monkeypatch.setattr(distribution, "installed_command", lambda: bins / "dot_bridge.exe")
    for place in places:
        monkeypatch.setattr(release_layout, "install_root", lambda place=place: place)
        try:
            going_on = publication_under_way(place)
        except ValueError:
            going_on = False
        assert going_on is STATES[state], place
        assert ("publication_state" in distribution.version_info()) is going_on, place
        assert not going_on or (bootstrap.replacement_stage(place) / "publishing").exists()


@pytest.mark.parametrize("look", ["psutil", "listing"])
@pytest.mark.parametrize(
    "held, expected",
    [
        ({21, 23}, {"editor.exe": 1}),  # Seen on Windows: the launcher and the Python of uv hold the file.
        ({21}, {"editor.exe": 1}),
        ({23}, {"editor.exe": 1}),
        ({21, 23, 24, 26}, {"editor.exe": 1}),  # One program with two servers.
        ({21, 23, 31, 33, 51, 53}, {"claude.exe": 1, "editor.exe": 2}),
        ({42}, {"editor.exe": 1}),  # A program that opened the file itself.
        ({42, 21, 23}, {"editor.exe": 1}),
    ],
)
def test_each_program_that_holds_a_launcher_counts_once(monkeypatch, look, held, expected):
    import sys
    import psutil

    table = {1: (0, "pwsh.exe"), 42: (0, "editor.exe"), 43: (0, "editor.exe"), 44: (0, "claude.exe")}
    for launcher, app in ((21, 42), (24, 42), (31, 43), (51, 44)):
        table |= {
            launcher: (app, "dot_bridge.exe"),
            launcher + 1: (launcher, "python.exe"),
            launcher + 2: (launcher + 1, "python.exe"),
        }

    class Process:
        def __init__(self, pid=1):
            self.pid = pid

        def name(self):
            return table[self.pid][1]

        def parent(self):
            return Process(table[self.pid][0]) if table[self.pid][0] else None

        def parents(self):
            above = self.parent()
            return [above, *above.parents()] if above else []

    if look == "psutil":
        monkeypatch.setattr(psutil, "Process", Process)
    else:
        rows = ['"ProcessId","ParentProcessId","Name"']
        rows += [f'"{pid}","{up}","{name}"' for pid, (up, name) in table.items()]
        monkeypatch.setitem(sys.modules, "psutil", None)
        monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "\n".join(rows)))
    assert bootstrap.owner_counts(held) == expected


def test_running_base_follows_the_pending_selection_for_a_rollback(pending):
    from dot_bridge.release_layout import newest_build, VERSIONS, selected
    from dot_bridge.updater import point

    root, _, _, stage, _, _ = pending
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    base = bootstrap.generation(root, name) / "tools/dot-bridge"
    versions = base / VERSIONS
    versions.mkdir()
    for tag in ("dot-bridge-v0.2.7", "dot-bridge-v0.2.2"):
        (versions / tag).mkdir()
        point(versions, tag)
        assert selected(newest_build(root) / VERSIONS) == tag
        assert newest_build(base) == base


def test_preview_update_and_rollback_keep_one_publication(pending, monkeypatch):
    import sys
    from types import SimpleNamespace
    from dot_bridge import distribution, release_layout, updater

    root, bins, _, stage, held, install_candidate = pending
    with pytest.raises(bootstrap.PublicationDeferred):
        bootstrap.replace(
            root,
            bins,
            lambda p, b: install_candidate(p, b, "0.2.7"),
            lambda p, b: bootstrap.install_guard(p, root, bins),
            finish=True,
        )
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    base = bootstrap.generation(root, name) / "tools/dot-bridge"
    home = root.parents[1]
    versions = base / release_layout.VERSIONS
    launcher = bins / "dot_bridge.exe"
    windows = SimpleNamespace(**(vars(os) | {"name": "nt"}))
    for module in (distribution, release_layout, updater):
        monkeypatch.setattr(module, "os", windows)
    monkeypatch.setattr(sys, "prefix", str(base))
    monkeypatch.setattr(distribution.sysconfig, "get_path", lambda key: str(base / "Scripts"))
    monkeypatch.setattr(distribution, "build_commit", lambda: None)
    monkeypatch.setattr(updater, "__version__", "0.2.7")
    monkeypatch.setattr(updater, "release", lambda pin: pin or "dot-bridge-v0.2.8")
    monkeypatch.setattr(updater, "find_uv", lambda: "uv")
    monkeypatch.setattr(updater, "path_launcher", lambda: launcher)
    monkeypatch.setattr(updater, "resolve_profile", lambda **kw: SimpleNamespace(codex_home=home, discovered=[]))
    monkeypatch.setattr(updater, "clients", lambda *a, **kw: {})
    if os.name != "nt":
        # The real public_writer uses distinct descriptors for the two update commands.
        import fcntl

        def lock(fd, mode, count):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(locking=lock, LK_NBLCK=1))
    monkeypatch.setattr(updater, "writer", lambda *_: nullcontext())
    monkeypatch.setattr(updater, "check_windows_target", lambda _: None)
    monkeypatch.setattr(bootstrap, "holders", lambda _: [])

    from dot_bridge import gateway

    running = dict(
        running=True, owned=True, healthy=True, running_version="0.2.2", in_flight=0, idle_seconds=60, port=18001
    )
    monkeypatch.setattr(updater, "gateway_info", lambda *_: running.copy())
    monkeypatch.setattr(gateway, "_saved_settings", lambda _: {"port": running["port"]})
    monkeypatch.setattr(gateway, "_wired", lambda *_: True)
    monkeypatch.setattr(updater, "maintenance", lambda *_a, **_kw: pytest.fail("attempted a gateway restart"))

    from test_release_git import COMMIT, TREE

    def limited(url):
        assert url.startswith(updater.release_archive.COMMIT_API)
        raise updater.release_archive.ReleaseLimit("Commit API quota reached.")

    monkeypatch.setattr(updater, "release_metadata", limited)
    monkeypatch.setattr(updater.release_archive, "git_tag_commit", lambda tag: COMMIT)
    monkeypatch.setattr(
        updater.release_archive, "git_commit_tree", lambda oid: TREE if oid == COMMIT else pytest.fail(oid)
    )

    contenders = []

    def install(folder, command, tree):
        if not args.dry_run and folder.name == "dot-bridge-v0.2.8":
            from concurrent.futures import ThreadPoolExecutor

            other = SimpleNamespace(**(vars(args) | {"to": "dot-bridge-v0.2.4"}))
            with ThreadPoolExecutor(max_workers=1) as pool:
                contenders.append(pool.submit(updater.update_release, other).result(timeout=10))
            assert not (versions / other.to).exists()
        assert (command[-1], tree) == updater.release_archive.archive_identity(COMMIT, TREE)
        (folder / "bin").mkdir(parents=True)
        (folder / "bin" / launcher.name).write_text(folder.name)
        (folder / "lease").touch()

    def version(path, *args):
        if path == launcher:
            prefix = bootstrap.publishing_build(root) or bootstrap.current(root)[1]
            tag = (
                release_layout.selected(prefix / release_layout.VERSIONS)
                or (prefix / "Scripts" / launcher.name).read_text()
            )
        else:
            tag = path.read_text()
        return {"version": tag.removeprefix("dot-bridge-v")}

    monkeypatch.setattr(updater, "_populate_release", install)
    monkeypatch.setattr(updater, "launcher_info", version)
    args = SimpleNamespace(
        to=None, profile=None, cg_config=None, codex_home=home, force=False, unattended=False, dry_run=True
    )
    report = updater.update_release(args)
    assert "error" not in report, report.get("error")
    assert report["publication"]["launchers"] == {"dot_bridge.exe": {}}
    gateway_preview = report["gateways"][str(home)]
    assert gateway_preview["update_action"] == "keep_running"
    assert "launcher" in gateway_preview["preview"] and "if_idle" not in gateway_preview
    assert not versions.exists()
    args.dry_run = False
    for pin, expected in (
        (None, "0.2.8"),
        ("dot-bridge-v0.2.4", "0.2.4"),
        ("dot-bridge-v0.2.2", "0.2.2"),
        ("dot-bridge-v0.2.7", "0.2.7"),
    ):
        args.to = pin
        report = updater.update_release(args)
        assert "error" not in report, report.get("error")
        assert report["path_version"] == expected
        assert report["status"] == "publication_deferred" and report["finished"] is False
        assert report["gateways"][str(home)] == running
        assert json.loads((stage / "plan.json").read_bytes())["new"] == name
        assert (bins / launcher.name).read_text() == "original"
    assert len(contenders) == 1 and "Another installer or update runs" in contenders[0]["error"]
    held.clear()
    bootstrap.resume_publication(root, bins, name)
    assert not stage.exists() and bootstrap.current(root)[1] == base


@pytest.mark.parametrize("args", [["mcp"], ["gateway", "autostart", "check"]])
def test_public_dispatch_reads_selection_after_recovery(pending, monkeypatch, args):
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
    monkeypatch.setattr(sys, "argv", [str(bins / "dot_bridge.exe"), *args])
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda argv: calls.append(argv) or 0)
    bootstrap.publication_guard(root, bins)
    assert entry.run() == 0
    assert calls == [[folder / "tools/dot-bridge/Scripts/dot_bridge.exe", *args]]


def test_pin_keeps_the_publication_aware_updater(pending, monkeypatch):
    import sys
    from types import SimpleNamespace
    import dot_bridge
    from dot_bridge import release_layout

    root, bins, _, stage, _, _ = pending
    base = bootstrap.generation(root, json.loads((stage / "plan.json").read_bytes())["new"]) / "tools/dot-bridge"
    target = base / release_layout.VERSIONS / "dot-bridge-v0.2.4"
    target.mkdir(parents=True)
    (target.parent / "current").write_text(target.name)
    (target / "lease").touch()
    monkeypatch.setattr(dot_bridge, "__version__", "0.2.7")
    monkeypatch.setattr(release_layout, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(release_layout, "has_module", lambda *_: True)
    monkeypatch.setattr(sys, "prefix", str(base))
    monkeypatch.setattr(sys, "argv", [str(bins / "dot_bridge.exe"), "update", "--dry-run"])
    monkeypatch.setattr(subprocess, "call", lambda *_: pytest.fail("delegated preview to the pinned updater"))
    release_layout.forward("dot_bridge")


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


@pytest.mark.parametrize("damage", [b"{", b"null", b'{"blocked": []}', b'{"blocked":{"dot_bridge.exe":12}}', None])
def test_damaged_holder_snapshot_is_rebuilt_from_the_verified_launchers(pending, damage):
    from dot_bridge import updater

    root, bins, _, stage, held, _ = pending
    record = stage / "pending.json"
    if damage is None:
        record.unlink()
    else:
        record.write_bytes(damage)
    assert updater.pending_launchers(root) == sorted(held)
    assert record.read_bytes() == damage if damage is not None else not record.exists()
    with pytest.raises(bootstrap.PublicationDeferred):
        bootstrap.recover(root, bins)
    assert set(json.loads(record.read_bytes())["blocked"]) == held
    assert (bins / "dot_bridge.exe").read_text() == "original"
    held.clear()
    bootstrap.recover(root, bins)
    assert not stage.exists()
    assert (bins / "dot_bridge.exe").read_text() == "0.2.2"


def test_installer_verifies_a_held_022_candidate_with_the_bootstrap(pending, tmp_path, monkeypatch):
    import sys
    from dot_bridge import distribution
    from hashlib import sha256

    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("requires PowerShell")
    root, bins, _, stage, _, _ = pending
    selected = bootstrap.publishing_build(root)
    installer = (Path(__file__).resolve().parents[1] / "install.ps1").read_text(encoding="utf-8")
    # Execute the installer's choice of verifier with the published two-argument interface.
    fragment = installer.split("    $check = 'import sys; from dot_bridge.distribution", 1)[1]
    fragment = (
        "    $check = 'import sys; from dot_bridge.distribution" + fragment.split("    $current = & $python", 1)[0]
    )
    script = tmp_path / "verifier.ps1"
    script.write_text(
        "param($store)\n$script:AllowPending=$true\nfunction Get-BridgeStore { $store }\n" + fragment + "\n$check"
    )
    code = subprocess.check_output([shell, "-NoProfile", "-File", script, stage.parent], text=True).strip()

    def old_verifier(prefix, bin_dir):
        pytest.fail("the released verifier cannot validate mixed aliases")

    monkeypatch.setattr(distribution, "verify_tool", old_verifier)
    monkeypatch.setitem(sys.modules, "_dot_bridge_publication", bootstrap)
    monkeypatch.setattr(sys, "prefix", str(selected))
    monkeypatch.setattr(sys, "argv", ["-c", str(selected), str(bins)])
    answers = []
    exec(code, {"print": answers.append})
    assert answers == [sha256((selected / "uv-receipt.toml").read_bytes()).hexdigest()]
    (bins / "cg_profile.exe").write_text("unrelated")
    with pytest.raises(ValueError, match="launcher"):
        exec(code, {"print": answers.append})


def test_doctor_names_holders_and_leases_as_issue(pending, monkeypatch, capsys):
    from dot_bridge import cli, compute_autostart, updater

    root, bins, _, _, _, _ = pending
    home = root.parents[1]
    monkeypatch.setattr(updater, "install_root", lambda: root)
    from types import SimpleNamespace

    monkeypatch.setattr(updater, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(updater, "public_launcher", lambda _: bins / "dot_bridge.exe")
    monkeypatch.setattr(bootstrap, "holders", lambda target: [42] if target == bins / "dot_bridge.exe" else [])
    monkeypatch.setattr(bootstrap, "owner_counts", lambda pids: {"editor.exe": 1} if pids else {})
    monkeypatch.setattr(compute_autostart, "leases", lambda _: {"one": {"compute": {}}})
    monkeypatch.setattr(compute_autostart, "timer_health", lambda _: dict(leases=1, running=True))
    cli.main(["--codex-home", str(home), "doctor", "--local-only", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert any("editor.exe" in line and "lease" in line and "automatically" in line for line in report["issues"])
    assert not any("editor.exe" in line for line in report["advisories"] if line)


def test_queued_publication_is_not_just_advice(tmp_path, monkeypatch, capsys):
    from dot_bridge import cli, updater

    home = tmp_path / "home/user"
    home.mkdir(parents=True)
    versions = tmp_path / updater.VERSIONS
    versions.mkdir()
    (versions / "first-publication.json").write_text(
        json.dumps(dict(tag="dot-bridge-v" + updater.__version__, status="pending"))
    )
    monkeypatch.setattr(updater, "install_root", lambda: tmp_path)
    monkeypatch.setattr(updater, "installed_base_tag", lambda _: "dot-bridge-v0.2.2")
    cli.main(["--codex-home", str(home), "doctor", "--local-only", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert any("Launcher replacement is pending" in line for line in report["issues"])
    assert not any("first installation" in line for line in report["advisories"] if line)
