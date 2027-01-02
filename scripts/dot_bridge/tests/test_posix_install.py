# SPDX-License-Identifier: 0BSD
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dot_bridge import updater

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX installation")
PACKAGE = Path(__file__).resolve().parents[1]


def executable(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.mark.parametrize("with_flock", [True, False])
@pytest.mark.parametrize("uninstall", [True, False])
def test_busy_installer_changes_nothing(tmp_path, with_flock, uninstall):
    if with_flock and not shutil.which("flock"):
        pytest.skip("flock utility unavailable")
    tools = tmp_path / "tools"
    root = tools / "dot-bridge"
    (root / "bin").mkdir(parents=True)
    (root / "uv-receipt.toml").write_text("[tool]\n")
    executable(root / "bin/python", "exec " + shlex.quote(sys.executable) + ' "$@"\n')
    path = tmp_path / "path"
    path.mkdir()
    for name in ("dirname", "sh", *(("flock",) if with_flock else ())):
        (path / name).symlink_to(shutil.which(name))
    executable(path / "sleep", 'echo wait >> "$TRACE"\n')
    executable(
        path / "uv",
        """case "$*" in
        --version) echo 'uv 0.13.9';;
        'tool dir') echo "$UV_TOOL_DIR";;
        'tool dir --bin') echo "$UV_TOOL_BIN_DIR";;
        *) echo changed >> "$TRACE"; exit 23;;
    esac
""",
    )
    trace = tmp_path / "trace"
    env = dict(
        os.environ,
        PATH=str(path),
        HOME=str(tmp_path),
        UV_TOOL_DIR=str(tools),
        UV_TOOL_BIN_DIR=str(path),
        TRACE=str(trace),
    )
    with updater.writer(root):
        r = subprocess.run(
            ["sh", PACKAGE / "install.sh", "--yes", *(["--uninstall"] if uninstall else [])],
            env=env,
            text=True,
            capture_output=True,
            timeout=90,
        )
    assert r.returncode == 14, (r.stdout, r.stderr)
    assert str(os.getpid()) in r.stderr and "60" in r.stderr
    assert trace.read_text().splitlines() == ["wait"] * 60


def test_published_writer_also_locks_the_anchor(tmp_path):
    anchor = tmp_path / "dot-bridge"
    candidate = anchor / ".bridge-first/release-one/tools/dot-bridge"
    candidate.mkdir(parents=True)
    for p in (anchor, candidate):
        (p / "uv-receipt.toml").touch()
    with updater.writer(candidate):
        with pytest.raises(BlockingIOError):
            with updater.writer(anchor):
                pass


def test_unmarked_staging_survives_recovery_and_has_an_exact_removal_command(tmp_path):
    root = tmp_path / "tools with spaces/dot-bridge"
    versions = root / ".bridge-versions"
    foreign = versions / "dot-bridge-v0.2.1"
    foreign.mkdir(parents=True)
    (foreign / "private").write_text("keep")
    private = root / ".bridge-first/release-old"
    private.mkdir(parents=True)
    (private / "payload").touch()
    updater.clean(versions)
    assert (foreign / "private").read_text() == "keep" and private.exists()
    from dot_bridge.posix_install import staging_advice

    advice = staging_advice(root)
    for folder in (private, foreign):
        assert any(line.endswith(shlex.join(["rm", "-rf", "--", str(folder)])) for line in advice)


def test_killed_generation_waits_for_the_inherited_uv_lease(tmp_path):
    import time
    from dot_bridge import posix_install

    anchor = tmp_path / "dot-bridge"
    store = anchor / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "a" * 32)
    (anchor / "uv-receipt.toml").touch()
    finish = tmp_path / "finish"
    ready = tmp_path / "ready"
    code = """
import os, sys
from pathlib import Path
from dot_bridge.posix_install import owned_directory, install_candidate
folder, uv = map(Path, sys.argv[1:])
with owned_directory(folder):
    install_candidate(str(uv), "source", folder / "tools/dot-bridge", folder / "bin", environment=os.environ.copy())
"""
    uv = tmp_path / "uv"
    executable(
        uv,
        "exec "
        + shlex.quote(sys.executable)
        + " -c "
        + shlex.quote(
            "from pathlib import Path; import sys,time; ready,finish=map(Path,sys.argv[1:]); ready.touch(); "
            "exec('while not finish.exists() and time.monotonic()<deadline: time.sleep(.02)',dict(finish=finish,time=time,deadline=time.monotonic()+20))"
        )
        + " "
        + shlex.quote(str(ready))
        + " "
        + shlex.quote(str(finish))
        + "\n",
    )
    with subprocess.Popen([sys.executable, "-c", code, folder, uv]) as creator:
        try:
            end = time.monotonic() + 10
            while not ready.exists():
                assert creator.poll() is None and time.monotonic() < end
                time.sleep(0.02)
            creator.kill()
            creator.wait()
            posix_install.collect_first(anchor)
            assert folder.is_dir()
        finally:
            finish.touch()
    end = time.monotonic() + 10
    while folder.is_dir():
        assert time.monotonic() < end
        posix_install.collect_first(anchor)
        time.sleep(0.02)
    assert not list(store.glob("*.owner.json"))


def test_owner_birth_and_boot_are_checked_even_with_a_free_lock(tmp_path):
    import json
    from dot_bridge import posix_install

    anchor = tmp_path / "dot-bridge"
    store = anchor / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "b" * 32)
    with posix_install.owned_directory(folder):
        pass
    marker = posix_install.owner_file(folder)
    owner = json.loads(marker.read_bytes())
    posix_install.collect_first(anchor)
    assert folder.is_dir()
    marker.write_text(json.dumps(dict(owner, started=owner["started"] - 10)))
    posix_install.collect_first(anchor)
    assert not folder.exists()
    with posix_install.owned_directory(folder):
        pass
    owner = json.loads(marker.read_bytes())
    marker.write_text(json.dumps(dict(owner, boot="previous-boot")))
    posix_install.collect_first(anchor)
    assert not folder.exists()


@pytest.fixture
def published(tmp_path):
    import json
    import site
    from dot_bridge import distribution

    anchor = tmp_path / "tools/dot-bridge"
    active = anchor / ".bridge-first/release-previous/tools/dot-bridge"
    bins = tmp_path / "public"
    bins.mkdir()
    receipt = (
        "[tool]\nentrypoints = ["
        + ",".join(
            "{name=" + json.dumps(n) + ",install-path=" + json.dumps(str(bins / n)) + "}"
            for n in ("cg_profile", "dot-bridge", "dot_bridge")
        )
        + "]\n"
    )
    for root in [anchor, active]:
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", root], check=True)
        packages = next(root.glob("lib/python*/site-packages"))
        (packages / "fixture.pth").write_text(
            "\n".join([str(Path(distribution.__file__).parents[1]), *site.getsitepackages()]) + "\n"
        )
        (root / "uv-receipt.toml").write_text(receipt)
        for n in ("cg_profile", "dot-bridge", "dot_bridge"):
            executable(root / "bin" / n, 'echo "post-install of $0"\n')
    pivot = anchor / ".bridge-first/commands"
    pivot.symlink_to(active / "bin")
    for n in ("cg_profile", "dot-bridge", "dot_bridge"):
        (bins / n).symlink_to(pivot / n)
    executable(
        bins / "uv",
        """case "$*" in
        --version) echo 'uv 0.13.9';;
        'tool dir') echo "$UV_TOOL_DIR";;
        'tool dir --bin') echo "$UV_TOOL_BIN_DIR";;
        'tool uninstall dot-bridge') rm -rf "$UV_TOOL_DIR/dot-bridge"; rm "$UV_TOOL_BIN_DIR/cg_profile" "$UV_TOOL_BIN_DIR/dot-bridge" "$UV_TOOL_BIN_DIR/dot_bridge";;
        *) exit 23;;
    esac
""",
    )
    env = dict(
        os.environ,
        PATH=str(bins) + os.pathsep + os.environ["PATH"],
        HOME=str(tmp_path),
        UV_TOOL_DIR=str(anchor.parent),
        UV_TOOL_BIN_DIR=str(bins),
    )
    return anchor, active, bins, env


@pytest.mark.parametrize("options", [["--dry-run"], ["--uninstall", "--dry-run"], ["--uninstall", "--yes"]])
def test_installer_accepts_published_commands_but_uninstalls_the_anchor(published, options):
    anchor, active, bins, env = published
    r = subprocess.run(["sh", PACKAGE / "install.sh", *options], env=env, text=True, capture_output=True, timeout=30)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "post-install of" in r.stdout
    assert anchor.is_dir() == ("--dry-run" in options)
    assert active.is_dir() == anchor.is_dir()
    assert (bins / "dot_bridge").is_symlink() == anchor.is_dir()


def test_uninstall_names_a_program_using_the_retained_python_before_detaching(published):
    anchor, active, _, env = published
    with subprocess.Popen(
        [anchor / "bin/python", "-IB", "-c", "print('ready',flush=True); input()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as reader:
        try:
            assert reader.stdout.readline().strip() == "ready"
            r = subprocess.run(
                ["sh", PACKAGE / "install.sh", "--uninstall", "--yes"], env=env, text=True, capture_output=True
            )
            assert r.returncode == 12 and str(reader.pid) in r.stderr
            assert "post-install of" not in r.stdout and active.is_dir()
        finally:
            reader.communicate("\n", timeout=5)


def test_standalone_installer_embeds_the_publication_and_verification_code():
    import inspect
    from dot_bridge import posix_install, upgrade_install

    script = (PACKAGE / "install.sh").read_text(encoding="utf-8")
    payload = script.split("<<'POSIX_INSTALL_PYTHON'\n")[1].split("\nPOSIX_INSTALL_PYTHON\n")[0]
    assert Path(posix_install.__file__).read_text(encoding="utf-8").rstrip() in payload
    assert inspect.getsource(upgrade_install.bind_candidate).rstrip() in payload
    assert inspect.getsource(upgrade_install.uninstall_schedules).rstrip() in payload


def test_uninstall_refuses_a_foreign_alias_without_detaching(published):
    _, active, bins, env = published
    foreign = bins.parent / "foreign"
    foreign.write_text("other")
    alias = bins / "cg_profile"
    alias.unlink()
    alias.symlink_to(foreign)
    r = subprocess.run(["sh", PACKAGE / "install.sh", "--uninstall", "--yes"], env=env, text=True, capture_output=True)
    assert r.returncode == 5 and "post-install of" not in r.stdout
    assert active.is_dir() and alias.samefile(foreign)


def run_installer(env, *options):
    command = ["sh", PACKAGE / "install.sh", *options]
    return subprocess.run(command, env=env, text=True, capture_output=True, timeout=60)


@pytest.fixture
def protect():
    """Folders without the right to write, which the clean-up needs back."""
    if os.geteuid() == 0:
        pytest.skip("root can write everywhere")
    folders = []

    def change(folder):
        folders.append(folder)
        folder.chmod(0o555)

    yield change
    for folder in folders:
        folder.chmod(0o755)


@pytest.mark.parametrize("options", [["--dry-run"], ["--yes"]])
@pytest.mark.parametrize("which", ["commands", "tools"])
def test_uninstall_asks_for_write_access_before_it_changes_anything(published, protect, which, options):
    anchor, active, bins, env = published
    folder = bins if which == "commands" else anchor.parent
    protect(folder)
    r = run_installer(env, "--uninstall", *options)
    assert r.returncode == 5 and f"Cannot write in {folder}." in r.stderr, (r.stdout, r.stderr)
    assert "post-install of" not in r.stdout and active.is_dir()
    assert (bins / "dot_bridge").samefile(active / "bin/dot_bridge")


def test_published_installation_needs_no_write_access_to_its_commands(published, protect):
    _, _, bins, env = published
    protect(bins)
    r = run_installer(env, "--dry-run")
    assert r.returncode == 0 and "post-install of" in r.stdout, r.stderr


def test_uninstall_finishes_what_an_interrupted_removal_left(published):
    anchor, _, bins, env = published
    shutil.rmtree(anchor)
    (bins / "dot-bridge").unlink()
    (bins / "dot-bridge").symlink_to("/another/program")
    preview = run_installer(env, "--uninstall", "--dry-run")
    assert preview.returncode == 0 and str(bins / "dot_bridge") in preview.stdout
    assert str(bins / "dot-bridge") not in preview.stdout and (bins / "dot_bridge").is_symlink()
    r = run_installer(env, "--uninstall", "--yes")
    assert r.returncode == 0 and "Removed." in r.stdout, r.stderr
    assert {p.name for p in bins.iterdir()} == {"uv", "dot-bridge"}
    again = run_installer(env, "--uninstall", "--yes")
    assert again.returncode == 0 and "No installed tool" in again.stdout


def test_uninstall_keeps_versions_without_a_receipt(published):
    anchor, active, bins, env = published
    (anchor / "uv-receipt.toml").unlink()
    r = run_installer(env, "--uninstall", "--yes")
    assert r.returncode == 5 and str(anchor) in r.stderr
    assert active.is_dir() and (bins / "dot_bridge").exists()


def test_install_replaces_dead_commands_of_an_interrupted_removal(published):
    anchor, _, bins, env = published
    shutil.rmtree(anchor)
    r = run_installer(env, "--yes")
    assert r.returncode == 23, r.stderr  # The stand-in for uv ends here. The real one refuses a name that exists.
    assert {p.name for p in bins.iterdir()} == {"uv"}


def test_install_names_a_command_of_another_program_before_the_download(published):
    anchor, _, bins, env = published
    shutil.rmtree(anchor)
    (bins / "cg_profile").unlink()
    (bins / "cg_profile").write_text("other")
    r = run_installer(env, "--yes")
    assert r.returncode == 5 and str(bins / "cg_profile") in r.stderr
    assert (bins / "cg_profile").read_text() == "other" and (bins / "dot_bridge").is_symlink()


@pytest.mark.parametrize("options", [["--dry-run"], ["--yes"]])
@pytest.mark.parametrize("which", ["commands", "tools"])
def test_first_install_asks_for_write_access_before_the_download(published, tmp_path, protect, which, options):
    anchor, _, bins, env = published
    shutil.rmtree(anchor.parent)
    closed = tmp_path / "closed"
    closed.mkdir()
    env["UV_TOOL_BIN_DIR" if which == "commands" else "UV_TOOL_DIR"] = str(closed / "not/yet")
    for name in ("cg_profile", "dot-bridge", "dot_bridge"):
        (bins / name).unlink()
    protect(closed)
    r = run_installer(env, *options)
    assert r.returncode == 5 and f"Cannot write in {closed}." in r.stderr, (r.stdout, r.stderr)


@pytest.mark.parametrize("missing", ["cg_profile", "python"])
def test_published_receipt_is_sufficient_if_the_original_script_is_missing(published, missing):
    anchor, active, bins, env = published
    (anchor / "bin" / missing).unlink()
    r = subprocess.run(["sh", PACKAGE / "install.sh", "--dry-run"], env=env, text=True, capture_output=True)
    assert r.returncode == 0 and "post-install of" in r.stdout, r.stderr
    assert (bins / "dot_bridge").samefile(active / "bin/dot_bridge")


def test_collection_keeps_unowned_staging_below_a_previous_generation(tmp_path):
    import json
    from dot_bridge import posix_install

    anchor = tmp_path / "dot-bridge"
    store = anchor / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "a" * 32)
    with posix_install.owned_directory(folder):
        (folder / "published").touch()
        debris = folder / "tools/dot-bridge/.bridge-versions/dot-bridge-v0.2.0"
        debris.mkdir(parents=True)
        (debris / "user-file").touch()
    marker = posix_install.owner_file(folder)
    marker.write_text(json.dumps(dict(json.loads(marker.read_bytes()), boot="previous-boot")))
    posix_install.collect_first(anchor)
    assert (debris / "user-file").is_file()
    assert posix_install.staging_advice(anchor) == [posix_install.removal_advice(debris)]


@pytest.mark.parametrize("setup_code", [10, 15])
def test_installer_finishes_a_published_source_without_reinstalling_it(published, setup_code):
    import hashlib
    import json
    from dot_bridge import posix_install

    anchor, active, bins, env = published
    source = bins.parent / "local.whl"
    source.write_bytes(b"fixture source")
    folder = active.parents[1]
    mark = posix_install.owner_file(folder)
    mark.write_text(
        json.dumps({"path": str(folder), "pid": os.getpid(), "started": 1, "boot": posix_install.boot_id()})
    )
    os.link(mark, folder / "lease")
    pending = folder / "installer-pending.json"
    pending.write_text(
        json.dumps(
            {
                "input": {"source": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest()},
                "version": "0.2.6",
                "receipt": hashlib.sha256((active / "uv-receipt.toml").read_bytes()).hexdigest(),
            }
        )
    )
    executable(
        active / "bin/dot_bridge",
        """if [ "$1" = version ]; then echo '{"version":"0.2.6"}'
else echo "finished post-install"; exit "$SETUP_RESULT"; fi
""",
    )
    pivot = anchor / ".bridge-first/commands"
    old = pivot.lstat()
    env["SETUP_RESULT"] = str(setup_code)
    r = subprocess.run(
        ["sh", PACKAGE / "install.sh", "--source", source, "--yes"], env=env, text=True, capture_output=True
    )
    assert r.returncode == setup_code and "finished post-install" in r.stdout, (r.stdout, r.stderr)
    if setup_code == 15:
        assert "dot_bridge is installed" in r.stdout and "dot_bridge post-install" in r.stdout
    assert os.path.samestat(pivot.lstat(), old) and not pending.exists()


def test_a_surviving_owner_file_cannot_remove_a_different_directory(tmp_path):
    import json
    from dot_bridge import posix_install

    root = tmp_path / "dot-bridge"
    store = root / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "f" * 32)
    with posix_install.owned_directory(folder):
        pass
    marker = posix_install.owner_file(folder)
    marker.write_text(json.dumps(dict(json.loads(marker.read_bytes()), boot="previous-boot")))
    folder.rename(tmp_path / "original")
    folder.mkdir()
    saved = folder / "user-file"
    saved.write_text("keep")
    posix_install.collect_first(root)
    assert saved.is_file() and saved.read_text() == "keep"
    assert posix_install.staging_advice(root) == [posix_install.removal_advice(folder)]


def test_interruption_before_the_owner_record_cannot_block_the_next_reservation(tmp_path):
    from dot_bridge import posix_install

    versions = tmp_path / ".bridge-versions"
    versions.mkdir()
    folder = versions / "dot-bridge-v0.2.2"
    marker = posix_install.reservation_file(folder)
    marker.write_text('{"pa')
    updater.clean(versions)
    assert not marker.exists()
    with posix_install.owned_directory(folder):
        assert (folder / "lease").samefile(posix_install.owner_file(folder))


@pytest.mark.parametrize("edge", ["mkdir", "inside-link", "owner-name", "last-lease", "rmdir"])
def test_kill_at_the_ownership_record_boundaries(tmp_path, edge):
    import json
    import signal
    from dot_bridge import posix_install as tx

    root = tmp_path / "dot-bridge"
    store = root / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "e" * 32)
    retiring = edge in ("last-lease", "rmdir")
    if retiring:
        with tx.owned_directory(folder):
            (folder / "payload").touch()
        marker = tx.owner_file(folder)
        marker.write_text(json.dumps(dict(json.loads(marker.read_bytes()), boot="previous-boot")))
    pid = os.fork()
    if pid == 0:
        try:

            def kill_after(fn, matches):
                def stop(path, *args, **kwargs):
                    result = fn(path, *args, **kwargs)
                    if matches(path, *args):
                        os.kill(os.getpid(), signal.SIGKILL)
                    return result

                return stop

            if edge == "mkdir":
                Path.mkdir = kill_after(Path.mkdir, lambda path, *_: path == folder)
            elif edge == "inside-link":
                os.link = kill_after(os.link, lambda _src, dest: dest == folder / "lease")
            elif edge == "owner-name":
                Path.rename = kill_after(Path.rename, lambda _src, dest: dest == tx.owner_file(folder))
            elif edge == "last-lease":
                Path.unlink = kill_after(Path.unlink, lambda path: path == folder / "lease")
            else:
                Path.rmdir = kill_after(Path.rmdir, lambda path: path == folder)
            if retiring:
                tx.collect_first(root)
            else:
                with tx.owned_directory(folder):
                    pass
        finally:
            os._exit(2)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    tx.collect_first(root)
    assert not list(store.iterdir())


def test_busy_diagnostic_can_run_while_uninstall_holds_the_reader_gate(published):
    import fcntl
    from dot_bridge import posix_install

    anchor, active, bins, env = published
    posix_install.prepare_readers(anchor, bins, active)
    executable(bins / "sleep", "exit 0\n")
    with updater.writer(anchor), (anchor / ".bridge-first/readers").open("rb") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        r = subprocess.run(
            ["sh", PACKAGE / "install.sh", "--uninstall", "--yes"], env=env, text=True, capture_output=True, timeout=90
        )
    assert r.returncode == 14 and f"process {os.getpid()}" in r.stderr, r.stderr


def test_an_older_pinned_doctor_receives_the_staging_diagnostic(tmp_path, monkeypatch, capsys):
    from dot_bridge import release_layout, posix_install

    root = tmp_path / "dot-bridge"
    versions = root / ".bridge-versions"
    tag = "dot-bridge-v0.2.0"
    folder = versions / tag
    folder.mkdir(parents=True)
    (folder / "lease").touch()
    (versions / "current").write_text(tag)
    unknown = versions / "dot-bridge-v0.1.20"
    unknown.mkdir()
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "doctor", "--local-only", "--json"])
    monkeypatch.setattr(release_layout, "reconcile_releases", lambda _v: None)
    monkeypatch.setattr(release_layout, "public_launcher", lambda _r: tmp_path / "dot_bridge")
    monkeypatch.setattr(release_layout.subprocess, "call", lambda cmd: 0)
    with pytest.raises(SystemExit) as result:
        release_layout.forward("dot_bridge")
    assert result.value.code == 0
    assert capsys.readouterr().err.splitlines() == [posix_install.removal_advice(unknown)]


def test_uninstall_removes_only_schedules_for_its_launcher(published, monkeypatch):
    import json
    from dot_bridge import user_scheduler as scheduler

    anchor, _, bins, env = published
    launcher = bins / "dot_bridge"
    home = Path(env["HOME"])
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    env["XDG_CONFIG_HOME"] = str(home / "config")
    for adapter in ("systemctl", "launchctl"):
        executable(bins / adapter, "exit 0\n")
    records = []
    for profile, command, kind in (
        (home / "personal", launcher, scheduler.GATEWAY),
        (home / "work", launcher, scheduler.LEASES),
        (home / "other", home / "another/bin/dot_bridge", scheduler.GATEWAY),
    ):
        profile.mkdir()
        spec = scheduler.settings(profile, command, kind)
        helper = Path(spec["helper"])
        helper.parent.mkdir(parents=True)
        helper.write_bytes(Path(scheduler.__file__).read_bytes())
        receipt = helper.with_name("receipt.json")
        receipt.write_text(json.dumps(spec))
        units = scheduler.units(spec)
        for path, contents in units.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        records.append([helper, receipt, *units])
    for options in (["--dry-run"], ["--yes"]):
        result = subprocess.run(["sh", PACKAGE / "install.sh", "--uninstall", *options], env=env, capture_output=True)
        assert result.returncode == 0, result.stderr
        assert all(p.exists() == ("--dry-run" in options) for group in records[:2] for p in group)
        assert all(p.exists() for p in records[2])


@pytest.mark.parametrize("reply", ["a" * 40, "<html>temporarily unavailable</html>", "abcd"])
def test_release_ref_installs_only_a_resolved_commit(tmp_path, reply):
    import hashlib
    import json
    import zipfile

    bins = tmp_path / "bin"
    bins.mkdir()
    uv_log = tmp_path / "uv-log"
    tree = "c8f57ae84f04fe445ac9" + "513140095313bcc53e0e"  # Git's tree for the fixture below.
    tag = "dot-bridge-v0.2.6"
    archive_url = updater.archive_url("a" * 40).partition("#")[0]
    with zipfile.ZipFile(tmp_path / "archive.zip", "w") as z:
        z.comment = b"a" * 40
        z.writestr("repo/scripts/dot_bridge/pyproject.toml", b"approved project")
    metadata = (
        json.dumps({"sha": reply, "commit": {"tree": {"sha": tree}}})
        if reply != "<html>temporarily unavailable</html>"
        else reply
    )
    from test_release_git import advertisement

    refs = advertisement(("a" * 40, "refs/tags/" + tag))
    # Execute the actual embedded resolver with offline HTTP replies. The build stub records the verified source bytes.
    python = bins / "python"
    python.write_text(
        f"#!{sys.executable}\n"
        "import io, os, sys, urllib.request, zipfile, subprocess\nfrom pathlib import Path\n"
        "home = Path(os.environ['HOME'])\n"
        "def fetch(url, timeout):\n"
        f"    if url.endswith('/info/refs?service=git-upload-pack'): return io.BytesIO({refs!r})\n"
        f"    if url.endswith('/commits/refs/tags/{tag}?per_page=1'): return io.BytesIO({metadata.encode()!r})\n"
        f"    assert url == {archive_url!r}\n    return (home / 'archive.zip').open('rb')\n"
        "def build(argv, **kwargs):\n"
        "    assert (argv[-1] / 'pyproject.toml').read_bytes() == b'approved project'\n"
        "    argv[-2].mkdir()\n"
        "    with zipfile.ZipFile(argv[-2] / 'dot_bridge-0.2.6-py3-none-any.whl', 'w') as wheel:\n"
        "        wheel.writestr('dot_bridge-0.2.6.dist-info/METADATA', 'Name: dot-bridge\\nVersion: 0.2.6\\n')\n"
        "subprocess.run = build\nurllib.request.OpenerDirector.open = staticmethod(fetch)\nsys.argv = sys.argv[2:]\nexec(sys.stdin.read())\n"
    )
    python.chmod(0o755)
    executable(
        bins / "uv",
        """case "$*" in
            --version) echo 'uv 0.13.15';;
            'tool dir') echo "$HOME/tools";;
            'tool dir --bin') echo "$HOME/bin";;
            'python find 3.13') echo "$HOME/bin/python";;
            *) printf '%s\\n' "$@" > "$HOME/uv-log"; exit 19;;
        esac
        """,
    )
    env = dict(
        os.environ, HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path), PATH=str(bins) + os.pathsep + os.environ["PATH"]
    )
    result = subprocess.run(["sh", PACKAGE / "install.sh", "--yes", "--ref", tag], env=env, capture_output=True)
    if reply == "a" * 40:
        assert result.returncode == 19, result.stderr
        wheel = Path(uv_log.read_text(encoding="utf-8").splitlines()[-1])
        assert wheel.is_file()
        assert (wheel.parent / "archive.sha256").read_text() == hashlib.sha256(
            (tmp_path / "archive.zip").read_bytes()
        ).hexdigest()
    else:
        assert result.returncode != 0 and not uv_log.exists()


@pytest.mark.parametrize("contents", [b"not a zip", b"PK"])
def test_checksum_failure_precedes_build_and_install(tmp_path, contents):
    import hashlib

    bins = tmp_path / "bin"
    bins.mkdir()
    log = tmp_path / "changed"
    executable(
        bins / "uv",
        """case "$*" in
        --version) echo 'uv 0.13.15';;
        'tool dir') echo "$HOME/tools";;
        'tool dir --bin') echo "$HOME/bin";;
        'python find 3.13') echo "$TEST_PYTHON";;
        *) echo changed > "$HOME/changed"; exit 19;;
        esac
        """,
    )
    archive = tmp_path / "mirror.zip"
    archive.write_bytes(contents)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        XDG_DATA_HOME=str(tmp_path),
        TEST_PYTHON=sys.executable,
        PATH=str(bins) + os.pathsep + os.environ["PATH"],
    )
    run = subprocess.run(
        [
            "sh",
            PACKAGE / "install.sh",
            "--yes",
            "--source",
            str(archive),
            "--sha256",
            hashlib.sha256(b"approved").hexdigest(),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode != 0 and "SHA-256 mismatch" in run.stderr and not log.exists()


def test_failed_detach_keeps_its_scheduled_checks(published, monkeypatch):
    import json
    from dot_bridge import user_scheduler as scheduler

    anchor, active, bins, env = published
    home = Path(env["HOME"])
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    env["XDG_CONFIG_HOME"] = str(home / "config")
    for adapter in ("systemctl", "launchctl"):
        executable(bins / adapter, "exit 0\n")
    spec = scheduler.settings(home, bins / "dot_bridge")
    helper = Path(spec["helper"])
    helper.parent.mkdir(parents=True)
    helper.write_bytes(Path(scheduler.__file__).read_bytes())
    receipt = helper.with_name("receipt.json")
    receipt.write_text(json.dumps(spec))
    for path, content in scheduler.units(spec).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    executable(active / "bin/dot_bridge", 'if [ "$*" = "post-install --uninstall" ]; then exit 6; fi\n')
    outcome = subprocess.run(["sh", PACKAGE / "install.sh", "--uninstall", "--yes"], env=env, capture_output=True)
    assert outcome.returncode == 6
    assert anchor.is_dir() and receipt.is_file() and helper.is_file()
