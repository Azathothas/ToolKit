"""Exercise the save command over both existing checkpoint transports, using local lease roots."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_safe_stop import elsewhere, git, here, repository

from dot_bridge import cli, compute_checkpoint, compute_fleet_end, compute_guest, compute_save

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Executes the Linux lease collector against a local POSIX filesystem."
)


@pytest.fixture(params=["guest", "plain"])
def machine(tmp_path, live, monkeypatch, request, capsys):  # noqa: F811
    manager = live.m
    row = manager.record(HANDLE)
    row["compute"]["alias"] = "work"
    row["compute"]["routes"] = {}
    if request.param == "guest":
        row["compute"]["guest_options"] = {}
    else:
        row["compute"].pop("guest_options", None)
    manager._store(HANDLE, row)
    work, home, shm, dest = (tmp_path / name for name in ("workspace", "home", "shm", "save"))
    for root in (home, shm, work):
        root.mkdir()
    env = dict(os.environ, HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull)
    key = home / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE / "host"
    key.parent.mkdir(parents=True)
    key.touch()
    os.utime(key, (1, 1))

    instrument = SimpleNamespace(program="")
    places = [str(tmp_path / name) for name in ("srv", "root", "tmp")]
    held = dict(jobs=[], containers=[], volumes=[], files=[], large_files=0, missed=[])
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *args: (held, None))

    def execute(_env, argv, **kwargs):
        if argv[:3] == ["python3", "-IB", "-c"] and "\nprepare(Path(" in argv[3]:
            script = argv[3].replace("\nprepare(Path(", "\n" + instrument.program + "\nprepare(Path(")
            argv = [*argv[:3], script, *argv[4:], str(work), str(shm), json.dumps(places)]
        proc = subprocess.run(argv, env=env, capture_output=True)
        return dict(exit_code=proc.returncode, stdout=proc.stdout.decode(), stderr=proc.stderr.decode())

    monkeypatch.setattr(manager.service, "execute", execute)
    monkeypatch.setattr(manager.service, "read_file", lambda env, path, **kwargs: Path(path).read_bytes())
    monkeypatch.setattr(compute_guest, "direct", lambda manager, row, argv, **kw: execute(None, argv, **kw))
    monkeypatch.setattr(compute_checkpoint, "machine_proof", lambda *args: None)
    monkeypatch.setattr(compute_save, "check_machine", lambda *args: None)
    monkeypatch.setattr("dot_bridge.env_access.Environments", lambda *args: manager)

    def save(*args):
        code = cli.main(["--codex-home", str(manager.home), "compute", "save", "work", str(dest), *args])
        report = json.loads(capsys.readouterr().out)
        return code, report

    return SimpleNamespace(
        work=work, home=home, shm=shm, dest=dest, save=save, instrument=instrument, places=places, held=held
    )


def test_verified_save_and_credential_choice(machine):
    repo = repository(machine.work / "repo")
    (repo / "a").write_bytes(b"\0index")
    git(repo, "add", "a")
    (repo / "a").write_bytes(b"\0work")
    (repo / "new\nfile").write_bytes(b"")
    (repo / ".env").write_text("excluded content")
    (machine.shm / "note with spaces").write_text("shared")
    (machine.home / "notes").write_text("home")
    code, report = machine.save()
    assert code == 2, report
    manifest = json.loads((machine.dest / "manifest.json").read_text())
    (row,) = manifest["repositories"]
    assert row["bundles"] and row["staged"] and row["unstaged"]
    assert {item["path"] for item in manifest["files"]} == {
        "workspace/repo/new\nfile",
        "shm/note with spaces",
        "home/notes",
    }
    assert any(item["path"].endswith("/.env") and item["reason"] == "credential" for item in manifest["skipped"])
    assert all(b"excluded content" not in obj.read_bytes() for obj in (machine.dest / "objects").iterdir())
    assert machine.save("--include-credentials")[0] == 0
    assert "workspace/repo/.env" in {
        item["path"] for item in json.loads((machine.dest / "manifest.json").read_bytes())["files"]
    }


def test_history_with_a_deleted_credential_is_withheld(machine):
    repo = repository(machine.work / "repo")
    (repo / ".env").write_text("excluded")
    git(repo, "add", ".env")
    git(repo, "commit", "-qm", "add")
    git(repo, "rm", ".env")
    git(repo, "commit", "-qm", "delete")
    (repo / "notes").touch()
    (repo / "a").write_text("changed")
    code, report = machine.save()
    assert code == 2, report
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    assert not manifest["repositories"]
    assert {f["path"] for f in manifest["files"]} == {
        "workspace/repo/a",
        "workspace/repo/notes",
        "patches/workspace/repo/unstaged.patch",
    }
    assert any(item["path"].endswith("/.env") for item in manifest["skipped"])


def git_bytes(repo, *cmd):
    return subprocess.check_output(["git", "-C", repo, *cmd])


def test_restore_messy_home(machine, tmp_path):
    src = repository(tmp_path / "upstream")
    git(src, "commit", "-qm", "second", "--allow-empty")
    shallow = machine.work / "short"
    subprocess.run(["git", "clone", "-q", "--depth=1", src.as_uri(), str(shallow)], check=True)
    git(shallow, "commit", "-qm", "third", "--allow-empty")
    main = repository(machine.work / "project with spaces")
    git(main, "checkout", "-q", "--detach")
    git(main, "commit", "-qm", "lost", "--allow-empty")
    lost = git_bytes(main, "rev-parse", "HEAD").strip().decode()
    git(main, "checkout", "-q", "main")
    for value in ("first", "second"):
        (main / "a").write_text(value)
        git(main, "stash", "push", "-qm", value)
    git(main, "branch", "another")
    (main / "a").write_bytes(b"\0staged\xfe")
    git(main, "add", "a")
    (main / "a").write_bytes(b"\0unstaged\xff")
    (main / "odd\n name").touch()
    (main / "odd\n name").chmod(0o750)
    third = repository(machine.home / "detached")
    git(third, "checkout", "-q", "--detach")
    git(third, "commit", "-qm", "detached", "--allow-empty")
    (machine.shm / "note").write_text("loose\n")
    (machine.work / "outside").symlink_to(src / "a")
    (machine.shm / "alias").symlink_to("note")
    (machine.home / r"notes:one\two").touch()
    moving = machine.work / "being edited"
    moving.write_bytes(b"first")
    # Interpose at the open file descriptor so the change is deterministic on both transports.
    machine.instrument.program = (
        """
original_fdopen = os.fdopen
class MutatingReader:
    def __init__(self, source):
        self.source = source
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.source.close()
    def fileno(self):
        return self.source.fileno()
    def read(self, size):
        first = self.source.read(1)
        moving.write_bytes(b'second')
        return first + self.source.read(size - 1)
def instrumented_open(fd, *args, **kwargs):
    source = original_fdopen(fd, *args, **kwargs)
    return MutatingReader(source) if os.path.samestat(os.fstat(fd), moving.stat()) else source
os.fdopen = instrumented_open
moving = Path("""
        + repr(str(moving))
        + ")"
    )
    code, report = machine.save()
    assert code == 2, report
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    (torn,) = [s for s in manifest["skipped"] if s["path"] == str(moving)]
    assert torn["reason"] == "changed while it was read" and torn["partial"]
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    for before, after in (
        (main, restored / "workspace" / main.name),
        (third, restored / "home" / third.name),
        (shallow, restored / "workspace" / shallow.name),
    ):
        for args in (
            ("rev-parse", "HEAD"),
            ("rev-parse", "--is-shallow-repository"),
            ("branch", "--show-current"),
            ("diff", "--binary"),
            ("diff", "--binary", "--cached"),
            ("status", "--porcelain=v1", "-z"),
            ("reflog", "show", "--format=%H", "refs/stash") if before == main else ("rev-list", "HEAD"),
        ):
            assert git_bytes(before, *args) == git_bytes(after, *args)
    assert git_bytes(restored / "workspace" / shallow.name, "rev-parse", "origin/main") == git_bytes(
        shallow, "rev-parse", "origin/main"
    )
    app = restored / "workspace" / main.name
    assert git_bytes(app, "rev-parse", "refs/rescue/" + lost).strip().decode() == lost
    assert git_bytes(app, "rev-parse", "another") == git_bytes(main, "rev-parse", "another")
    assert (app / "odd\n name").stat().st_mode == (main / "odd\n name").stat().st_mode
    assert (restored / "home" / r"notes:one\two").read_bytes() == b""
    assert os.readlink(restored / "shm/alias") == "note"
    assert (restored / "shm/note").read_bytes() == b"loose\n"
    assert (restored / "workspace/being edited").exists()  # As it was at that moment, and named.
    assert (restored / f"external{src}/a").read_text() == (src / "a").read_text()  # A link led there.
    assert os.readlink(restored / "workspace/outside") == str(src / "a")  # A link stays a link.
    assert subprocess.run([machine.dest / "restore.sh", restored]).returncode != 0


def test_retry_after_broken_transfer_reuses_only_verified_bytes(machine, monkeypatch):
    import hashlib

    from dot_bridge.errors import BridgeError
    from dot_bridge.guest_kit.save_collect import BLOCK

    note = machine.work / "note"
    note.write_text("previous")
    assert machine.save()[0] == 0
    previous = (machine.dest / "manifest.json").read_bytes()
    a, b = b"a" * BLOCK, b"b" * BLOCK
    note.write_bytes(a + b)
    digest = lambda data: hashlib.sha256(data).hexdigest()
    read = compute_save.read_part
    requests = []
    broken = True

    def interrupt(manager, worker, row, path, size, **kwargs):
        name = Path(path).name
        if name != "manifest":
            requests.append(name)
            if broken and name == digest(b):
                raise BridgeError("connection lost", code="env_integrity")
        return read(manager, worker, row, path, size, **kwargs)

    monkeypatch.setattr(compute_save, "read_part", interrupt)
    code, report = machine.save()
    assert code == 1 and report["state"] == "failed"
    assert (machine.dest / "manifest.json").read_bytes() == previous
    assert not (machine.dest / "objects" / digest(a + b)).exists()
    broken = False
    requests.clear()
    assert machine.save()[0] == 0
    assert requests == [digest(b)]
    requests.clear()
    assert machine.save()[0] == 0
    assert not requests
    # Truncated local data and a bad cached block cannot be reused.
    for data in (a + b, b):
        (machine.dest / "objects" / digest(data)).write_bytes(b"bad")
    assert machine.save()[0] == 0
    assert requests == [digest(b)]
    assert (machine.dest / "objects" / digest(a + b)).read_bytes() == a + b


def test_only_a_reflog_remembers_the_unpushed_commit(machine, tmp_path):
    repo = repository(machine.work / "repo", tmp_path / "upstream")
    git(repo, "commit", "--allow-empty", "-qm", "local")
    local = git_bytes(repo, "rev-parse", "HEAD").strip().decode()
    git(repo, "reset", "--hard", "origin/main")
    code, report = machine.save()
    assert code == 0, report  # The address of a remote needs no decision: it is saved.
    (row,) = json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    assert row["refs"]["refs/rescue/" + local] == local and len(row["bundles"]) == 2
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/repo"
    assert git_bytes(after, "remote", "-v") == git_bytes(repo, "remote", "-v")
    assert git_bytes(after, "status", "-b", "--porcelain") == git_bytes(repo, "status", "-b", "--porcelain")


@pytest.mark.parametrize(
    ("key", "value", "force", "kept"),
    [
        ("user.name", "somebody", "somebody", None),
        ("remote.origin.url", "https://example.invalid/a.git", "https://example.invalid/a.git", None),
        ("remote.origin.url", "git@example.invalid:a.git", "git@example.invalid:a.git", None),
        (
            "remote.origin.url",
            "https://private-fixture@example.invalid/a.git",
            "https://example.invalid/a.git",
            "https://(taken out)@example.invalid/a.git",
        ),
        (
            "remote.origin.url",
            "https://me:priv" + "ate@-fixture@example.invalid/a.git",
            "https://example.invalid/a.git",
            "https://(taken out)@example.invalid/a.git",
        ),
        ("remote.origin.url", "https://me:x/private-fixture@example.invalid/a.git", None, "(not saved)"),
        ("remote.origin.url", "https://example.invalid/a.git?token=private-fixture", None, "(not saved)"),
        ("remote.origin.url", "me:private-fixture@example.invalid:a.git", None, "(not saved)"),
        ("remote.origin.url", "ext::private-fixture", None, "(not saved)"),
        ("branch.main.description", "waits for the token service", None, "waits for the token service"),
        ("core.sshcommand", "private-fixture", None, "(not saved)"),
        ("http.extraheader", "private-fixture", None, "(not saved)"),
        ("sendemail.smtppass", "private-fixture", None, "(not saved)"),
        ("user.password", "private-fixture", None, "(not saved)"),
        ("alias.up", "!curl -u me:private-fixture x", None, "(not saved)"),
        ("merge.mine.driver", "private-fixture", None, "(not saved)"),
        ("a.setting-of-mine", "private-fixture", None, "(not saved)"),
    ],
)
def test_a_git_setting_is_restored_kept_or_only_named(machine, tmp_path, key, value, force, kept):
    """`force`: what the restored repository has. `kept`: what stands in the copy to be read."""
    repo = repository(machine.work / "repo")
    git(repo, "config", key, value)
    code, receipt = machine.save()
    left = [row for row in receipt["excluded"] if row["path"] == "Git settings"]
    assert code == 0 and bool(left) == (kept is not None and kept != value), receipt
    assert not left or left[0]["files"] == 1 and "--include-credentials" in left[0]["reason"]
    after = tmp_path / "after"
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    now = subprocess.run(
        ["git", "-C", after / "workspace/repo", "config", "--local", key], capture_output=True, text=True
    )
    assert now.stdout.strip() == (force or "")
    copy = after / "patches/workspace/repo/.saved/git-config"
    assert (copy.read_text() == f"{key}\n{kept}\0") if kept else not copy.exists()
    if "private" in value:
        assert not [p for p in (machine.dest / "objects").iterdir() if b"private" in p.read_bytes()]
    assert machine.save("--include-credentials")[0] == 0
    data = [
        (machine.dest / "manifest.json").read_bytes(),
        *(p.read_bytes() for p in (machine.dest / "objects").iterdir()),
    ]
    assert "private" not in value or any(value.encode() in some for some in data)


def test_matching_transport_hash_cannot_certify_a_broken_bundle(machine):
    repository(machine.work / "repo")
    machine.instrument.program = """
original_artifact = Collection.artifact
def corrupt_bundle(self, data):
    if data.startswith(b'# v2 git bundle'):
        data = data[:-12]
    return original_artifact(self, data)
Collection.artifact = corrupt_bundle
"""
    code, report = machine.save()
    assert code == 1 and report["state"] == "failed"
    assert "git fsck" in report["detail"] and "Repeat the save" in report["recovery"]
    assert not (machine.dest / "manifest.json").exists()


def test_limits_and_pruned_directories_are_named(machine):
    (machine.work / "build").mkdir()
    (machine.work / "build/result").write_text("generated")
    (machine.home / ".cache").mkdir()
    (machine.work / "outputs").mkdir()
    (machine.work / "large").write_bytes(b"123456789")
    (machine.work / "first").write_bytes(b"12345")
    (machine.work / "second").write_bytes(b"67890")
    machine.instrument.program = "FILE_LIMIT = 8\nTOTAL_LIMIT = 9"
    # Keep the system limit for writing the inventory independent of this tiny payload limit.
    machine.instrument.program += "\nimport resource\nresource.setrlimit = lambda *args: None"
    code, report = machine.save()
    assert code == 2, report
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    reasons = {Path(item["path"]).name: item["reason"] for item in manifest["skipped"]}
    assert reasons["large"] == "one-file size limit"
    assert reasons["outputs"] == "declared output"
    assert reasons[".cache"] == "can be made again" and "build" not in reasons
    assert reasons["result"] == "one-file size limit"  # "generated" has 9 bytes, and it can be the only copy.
    assert "total size limit" in reasons.values()
    assert len(manifest["files"]) == 1


def small_limits(machine, one, total):
    machine.instrument.program = f"FILE_LIMIT = {one}\nTOTAL_LIMIT = {total}\nimport resource"
    machine.instrument.program += "\nresource.setrlimit = lambda *args: None"


def begin_lease(machine):
    """The first start of the lease is now: everything so far came with the machine."""
    (key,) = machine.home.glob(".local/state/*/leases/*/host")
    (machine.home / "clock").touch()
    begun = (machine.home / "clock").stat().st_ctime_ns
    (machine.home / "clock").unlink()
    os.utime(key, ns=(begun, begun))
    while True:  # The clock of a file system can stand for some ms.
        (machine.home / "clock").touch()
        if (machine.home / "clock").stat().st_ctime_ns > begun:
            break
    (machine.home / "clock").unlink()


def bake(machine, count=40):
    """The tools, settings and platform state of a fresh plain machine, in the places of a real one."""
    home = machine.home
    for name in (
        *(f".local/opt/go-1/src/{n}.go" for n in range(count)),
        ".local/opt/go-1/src/crypto/testdata/key.pem",
        ".local/opt/node/lib/node_modules/npm/index.js",
        ".local/opt/go-1/lib/time/build/x",
        ".local/bin/claude",
        ".local/share/tool/data",
        ".cargo/bin/cargo",
        ".cargo/registry/index",
        ".rustup/toolchains/x/bin/rustc",
        ".config/editor/settings",
        ".docker/config.json",
        ".gitconfig",
        ".profile",
        ".agents/skills/x/SKILL.md",
        ".pki/nssdb/key4.db",
        ".cache/x",
        ".dtn/state/node.key",
        ".local/state/browser/credentials.json",
    ):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("came with the machine: " + name)
    (home / ".local/bin/go").symlink_to(home / ".local/opt/go-1/bin/go")
    (home / ".local/bin/env").symlink_to("/usr/bin/env")
    (machine.shm / "codex-orbit-desktop").mkdir()
    (machine.shm / "codex-orbit-desktop/token").write_text("of the platform")
    begin_lease(machine)


def saved_paths(machine):
    return {item["path"] for item in json.loads((machine.dest / "manifest.json").read_bytes())["files"]}


def test_what_came_with_the_machine_is_no_work_of_the_user(machine, tmp_path):
    bake(machine)
    (machine.home / ".dtn/daemon.log").write_text("new, but of the platform")
    (machine.home / ".cache/x").write_text("new, but a cache")
    (machine.work / "notes").write_text("work")
    code, receipt = machine.save()
    assert code == 0 and receipt["state"] == "saved_with_exclusions", receipt
    assert saved_paths(machine) == {"workspace/notes"}
    (tools,) = [row for row in receipt["excluded"] if row["path"] == str(machine.home / ".local/opt")]
    assert tools["reason"] == "came with the machine" and tools["files"] == 43 and tools["bytes"] > 43 * 20
    assert b"node.key" not in (machine.dest / "manifest.json").read_bytes()
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/notes").read_text() == "work" and not (restored / "home").exists()


def test_a_tool_that_the_user_installed_or_changed_is_saved_or_named(machine):
    bake(machine)
    home = machine.home
    # An archive or cp -p gives the files old times. Nothing gives them an old ctime.
    for name in (".local/opt/go-1/src/3.go", ".local/opt/mine/bin/tool", ".local/bin/mine", ".profile"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("of the user")
        os.utime(home / name, (1, 1))
    (home / ".local/opt/go-1/src/5.go").chmod(0o700)
    (home / ".local/bin/linked").symlink_to("/usr/bin/env")
    (home / ".local/opt/node/lib/node_modules/npm/index.js").write_text("patched")
    (home / ".config/editor/settings").write_text("of the user")
    (home / ".cargo/registry/index").write_text("a cache")
    code, receipt = machine.save()
    assert code == 0, receipt
    assert saved_paths(machine) == {
        "home/.config/editor/settings",
        "home/.local/opt/node/lib/node_modules/npm/index.js",  # No package.json: nothing can make it again.
        "home/.local/opt/go-1/src/3.go",
        "home/.local/opt/go-1/src/5.go",
        "home/.local/opt/mine/bin/tool",
        "home/.local/bin/mine",
        "home/.profile",
    }
    (link,) = json.loads((machine.dest / "manifest.json").read_bytes())["links"]
    assert link == {"path": "home/.local/bin/linked", "target": "/usr/bin/env"}


def test_the_oldest_mark_of_the_lease_counts(machine):
    """A host key can be made again later. Tools that the user installed before that stay the user's."""
    mark = machine.work / ".dot-bridge-lease"
    mark.write_text("a" * 32)
    os.utime(mark, (1000, 1000))
    tool = machine.home / ".local/opt/mine/tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("of the user")
    begin_lease(machine)
    assert machine.save()[0] == 0
    assert saved_paths(machine) == {"home/.local/opt/mine/tool"}


def test_a_machine_without_a_mark_keeps_everything(machine, monkeypatch):
    # Let the guest probe its own empty /etc, even on a PC with an SSH server.
    fallback = 'Path("/etc/ssh/ssh_host_ed25519_key")'
    assert fallback in compute_save.LOOK
    monkeypatch.setattr(
        compute_save, "LOOK", compute_save.LOOK.replace(fallback, '(home.parent / "etc/ssh/ssh_host_ed25519_key")')
    )
    tool = machine.home / ".local/opt/mine/tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("of the user")
    (key,) = machine.home.glob(".local/state/*/leases/*/host")
    key.unlink()
    assert machine.save()[0] == 0
    assert saved_paths(machine) == {"home/.local/opt/mine/tool"}


def test_a_changed_tool_after_the_save_stops_the_end(machine):
    bake(machine)
    run = compute_save.run_in_target

    def change(manager, row, argv, **kwargs):
        reply = run(manager, row, argv, **kwargs)
        if len(argv) > 3 and "\nprepare(Path(" in argv[3]:
            (machine.home / ".local/opt/go-1/src/3.go").write_text("changed now")
            (machine.home / ".dtn/state/node.key").write_text("the platform may")
        return reply

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compute_save, "run_in_target", change)
        code, receipt = machine.save()
    assert code == 2 and "3.go" in receipt["detail"] and "node.key" not in json.dumps(receipt), receipt


def test_a_size_limit_drops_tools_before_work(machine):
    """The walk meets the home after /workspace, and Git before both. The limit does not follow that order."""
    small_limits(machine, 1000, 3000)
    for number in range(30):
        tool = machine.home / f".local/opt/mine/{number}"
        tool.parent.mkdir(parents=True, exist_ok=True)
        tool.write_bytes(bytes([number]) * 400)
    repo = repository(machine.home / "app")
    (repo / "draft").write_bytes(b"d" * 500)
    (machine.home / "large").write_bytes(b"l" * 900)
    (machine.home / "small").write_bytes(b"s" * 100)
    (machine.work / "data").write_bytes(b"w" * 900)
    (machine.work / "copy of data").write_bytes(b"w" * 900)
    code, receipt = machine.save()
    assert code == 2, receipt
    saved = saved_paths(machine)
    assert {"workspace/data", "workspace/copy of data", "home/app/draft", "home/small"} <= saved
    (dropped,) = [row for row in receipt["excluded"] if row["path"] == str(machine.home / ".local/opt")]
    kept = sum(path.startswith("home/.local/opt") for path in saved)
    assert dropped["files"] == 30 - kept >= 28 and dropped["bytes"] == 400 * dropped["files"]
    full = json.loads((machine.dest / "manifest.json").read_bytes())["skipped"]
    assert sum(row["reason"] == "total size limit" for row in full) >= dropped["files"]
    assert receipt["omissions"]["total size limit"] == sum(row["reason"] == "total size limit" for row in full)
    assert f"{dropped['files']} files, " in receipt["detail"] and ".local/opt" in receipt["detail"]


def test_a_receipt_stays_short(machine, tmp_path):
    for number in range(300):
        path = machine.work / f"certificates/{number % 40}/{number}.pem"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private fixture")
    code, receipt = machine.save()
    assert code == 2 and receipt["skipped"] >= 300 and len(receipt["excluded"]) < 10
    (row,) = [row for row in receipt["excluded"] if row["partial"]]
    assert row["path"] == str(machine.work / "certificates") and row["files"] == 300
    assert receipt["omissions"]["credential"] == 300
    restored = tmp_path / "after"
    restored.mkdir()
    output = subprocess.check_output([machine.dest / "restore.sh", restored], text=True)
    assert json.loads(output.splitlines()[-1])["excluded"] == receipt["excluded"]


REMADE = {
    "node_modules/pkg/index.js": ["package.json"],
    ".venv/lib/x.py": [".venv/pyvenv.cfg", "requirements-dev.txt"],
    "venv/lib/x.py": ["venv/pyvenv.cfg", "pyproject.toml"],
    "target/debug/x": ["Cargo.toml"],
    "__pycache__/x.pyc": [],
    ".pytest_cache/x": [],
    ".ruff_cache/x": [],
    ".mypy_cache/x": [],
}
PACKAGES = (".cache/uv/x", ".cache/pip/x", ".npm/_cacache/x", ".cargo/registry/x", ".cargo/git/x", "go/pkg/x")


def make_again(root, name):
    """One folder that a tool can make again, with the files that say how."""
    for item in (name, *REMADE.get(name, ())):
        (root / item).parent.mkdir(parents=True, exist_ok=True)
        (root / item).write_text("made by a tool")
    return root / name


@pytest.mark.parametrize("change", ["changed", "untracked", "commit", "stash", "nothing"])
@pytest.mark.parametrize("name", [*REMADE, *PACKAGES])
def test_a_repository_in_any_folder_that_is_left_out_keeps_its_work(machine, name, change):
    """`pip install -e git+...` puts one into .venv/src. The name of its folder is no reason to pass by."""
    root = machine.home if name in PACKAGES else machine.work / "app"
    folder = make_again(root, name).parent / "src/auth-lib"
    folder.parent.mkdir(exist_ok=True)
    repo = repository(folder)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(repo)
    if change == "untracked":
        (repo / "draft").write_text("nobody has this")
    elif change != "nothing":
        (repo / "a").write_text("nobody has this")
        if change != "changed":
            git(repo, *(["commit", "-qam", "own"] if change == "commit" else ["stash"]))
    code, receipt = machine.save()
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    saved = [row["path"] for row in manifest["repositories"] if row["path"].endswith("/src/auth-lib")]
    named = [row for row in receipt["excluded"] if row["path"] == str(repo) and row["partial"]]
    if change == "nothing":
        assert code == 0 and not saved and not named, receipt
    else:  # Its name is one of a credential. Then it is named, and the machine stays.
        assert saved or (code == 2 and named), receipt


def test_a_repository_in_a_virtual_environment_comes_back(machine, tmp_path):
    folder = make_again(machine.work / "app", ".venv/lib/x.py").parent.parent / "src/lib"
    folder.parent.mkdir()
    repo = repository(folder)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(repo)
    (repo / "a").write_text("the fix that nobody pushed")
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/app/.venv/src/lib/a").read_text() == "the fix that nobody pushed"


@pytest.mark.parametrize("name", ["node_modules/results.csv", ".venv/results.csv", "venv/pyvenv.cfg", "target/x"])
def test_a_folder_that_nothing_describes_is_the_users(machine, name):
    (machine.work / name).parent.mkdir()
    (machine.work / name).write_text("the only copy")
    assert machine.save()[0] == 0
    assert saved_paths(machine) == {"workspace/" + name}


@pytest.mark.parametrize("git_ignores", [None, False, True])
def test_folders_that_a_tool_makes_again_are_named_and_no_reason_to_stay(machine, git_ignores):
    app = machine.work / "app"
    repository(app) if git_ignores is not None else app.mkdir()
    for name in REMADE:
        make_again(app, name)
    # Names of ordinary packages. Inside such a folder they are no credentials and no lost folders.
    (app / "node_modules/keys").mkdir()
    (app / "node_modules/keys/test.pem").write_text("made by a tool")
    (app / "node_modules/empty").mkdir()
    if git_ignores:
        (app / ".gitignore").write_text("".join(name.split("/")[0] + "/\n" for name in REMADE))
    for name in (".cache/uv/x", ".cache/pip/x", ".npm/_cacache/x", ".cargo/registry/x"):
        (machine.home / name).parent.mkdir(parents=True, exist_ok=True)
        (machine.home / name).write_text("a package")
    code, receipt = machine.save()
    assert code == 0 and receipt["state"] == "saved_with_exclusions", receipt
    again = {row["path"]: row for row in json.loads((machine.dest / "manifest.json").read_bytes())["skipped"]}
    folders = {str(app / name.split("/")[0]) for name in REMADE}
    folders |= {str(machine.home / name) for name in (".cache", ".npm/_cacache", ".cargo/registry")}
    assert {path for path, row in again.items() if row["reason"] == "can be made again"} == folders
    row = again[str(app / "node_modules")]
    assert row["files"] == 2 and row["bytes"] == 2 * len("made by a tool") and row["partial"] is False
    assert not any(path.split("/")[2] in {name.split("/")[0] for name in REMADE} for path in saved_paths(machine))


def test_a_repository_inside_node_modules_keeps_its_work(machine):
    (machine.work / "app/node_modules").mkdir(parents=True)
    repo = repository(machine.work / "app/node_modules/linked")
    (repo / "draft").write_text("of the user")
    assert machine.save()[0] == 0
    assert saved_paths(machine) == {"workspace/app/node_modules/linked/draft"}


def test_the_name_of_a_folder_alone_does_not_make_it_a_cache(machine, tmp_path):
    names = ("build/x", "dist/x", "out/x", "bin/x", "rootfs/x", "target/x", "venv/x", ".venv/x", ".cargo/config.toml")
    for name in names:
        (machine.work / "app" / name).parent.mkdir(parents=True, exist_ok=True)
        (machine.work / "app" / name).write_text("the only copy")
    (machine.work / "app/node_modules").write_text("a file")
    code, receipt = machine.save()
    assert code == 0, receipt
    assert saved_paths(machine) == {"workspace/app/" + name for name in (*names, "node_modules")}


def test_files_that_git_ignores_are_saved(machine, tmp_path):
    repo = repository(machine.work / "app")
    (repo / ".gitignore").write_text("data/\n*.log\nbuild/\nempty/\n")
    names = ("data/deep/set", "run.log", "build/result", "data/.env", "data/node_modules/x", "data/package.json")
    for name in names:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("ignored: " + name)
    (repo / "empty").mkdir()
    inner = repository(repo / "data/inner")
    (inner / "draft").write_text("of the inner one")
    code, receipt = machine.save()
    assert code == 2 and {row["path"] for row in receipt["excluded"] if row["partial"]} == {str(repo / "data/.env")}
    (repo / "data/.env").unlink()
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/app"
    for name in ("data/deep/set", "run.log", "build/result"):
        assert (after / name).read_text() == "ignored: " + name
    assert (after / "empty").is_dir() and not (after / "data/node_modules").exists()
    assert (after / "data/inner/draft").read_text() == "of the inner one"
    for path, copy in ((repo, after), (inner, after / "data/inner")):
        assert git_bytes(path, "status", "--porcelain") == git_bytes(copy, "status", "--porcelain")


def test_a_build_tree_over_the_limit_costs_no_source_file_and_is_named(machine):
    small_limits(machine, 1000, 2500)
    repo = repository(machine.work / "app")
    (repo / ".gitignore").write_text("build/\n")
    (repo / "build").mkdir()
    for number in range(20):
        (repo / f"build/{number}").write_bytes(bytes([number]) * 300)
    (repo / "draft").write_bytes(b"d" * 900)
    (machine.home / "notes").write_bytes(b"n" * 800)
    code, receipt = machine.save()
    assert code == 2, receipt
    assert {"workspace/app/draft", "home/notes"} <= saved_paths(machine)
    (row,) = [row for row in receipt["excluded"] if row["reason"] == "total size limit"]
    assert row["path"] == str(repo / "build") and row["files"] >= 17 and row["bytes"] == 300 * row["files"]


def test_a_tracked_build_folder_does_not_withhold_the_history(machine, tmp_path):
    repo = repository(machine.work / "app")
    (repo / "build").mkdir()
    (repo / "build/x").write_text("committed")
    git(repo, "add", "-f", "build")
    git(repo, "commit", "-qm", "build folder")
    (repo / "build/x").write_text("changed")
    assert machine.save()[0] == 0
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert git_bytes(restored / "workspace/app", "log", "--all") == git_bytes(repo, "log", "--all")
    assert (restored / "workspace/app/build/x").read_text() == "changed"


def test_what_can_be_made_again_is_told_with_its_size(machine, live, capsys):  # noqa: F811
    folder = machine.work / "app/node_modules"
    folder.mkdir(parents=True)
    (machine.work / "app/package.json").write_text("{}")
    (folder / "x").write_bytes(b"x" * 5000)
    assert cli.main(["--codex-home", str(live.m.home), "compute", "save", "work", str(machine.dest)]) == 0
    assert f"Not saved, can be made again: 5.0 kB in {folder}" in capsys.readouterr().err


def test_places_beside_the_saved_folders_are_named(machine):
    """A user with sudo has data in /srv or in the home of root. No save takes it, so it has to be said."""
    srv, root, tmp = (Path(place) for place in machine.places)
    for name in ("www/index", "www/deep/page"):
        (srv / name).parent.mkdir(parents=True, exist_ok=True)
        (srv / name).write_text("of the image")
    begin_lease(machine)
    assert machine.save()[0] == 0
    root.mkdir()
    (root / "empty").touch()
    code, receipt = machine.save()
    assert code == 0, receipt
    reasons = {row["path"]: row["reason"] for row in receipt["excluded"]}
    assert str(root / "empty") in reasons and not tmp.exists()
    (srv / "www/deep/page").write_text("new words")
    code, receipt = machine.save()
    assert code == 2, receipt
    lost = {row["path"]: row["bytes"] for row in receipt["excluded"] if row["partial"]}
    assert lost == {str(srv / "www/deep/page"): 9}  # The file, not only its folder.
    for number in range(11):
        (srv / f"www/{number}").write_text("x")
    lost = {row["path"]: row["files"] for row in machine.save()[1]["excluded"] if row["partial"]}
    assert lost == {str(srv / "www"): 12}
    assert "outside the saved folders" in receipt["detail"]


def test_new_files_for_a_while_are_saved_too(machine, tmp_path):
    """Agents put real work into /tmp. Files of the platform there are no reason to keep a machine."""
    import socket

    tmp = Path(machine.places[2])
    tmp.mkdir()
    (tmp / "of the image").write_text("old")
    begin_lease(machine)
    (tmp / "run").mkdir()
    (tmp / "run/results.csv").write_text("work")
    (machine.shm / "notes").write_text("work")
    for name in ("codex-daemon-1000/state", "hsperfdata_root/1", "node_modules/x"):
        (tmp / name).parent.mkdir()
        (tmp / name).write_text("of the platform")
    (tmp / "package.json").write_text("{}")
    (tmp / "uv-0123456789abcdef.lock").touch()
    (tmp / "server.lock").touch()
    (tmp / "link").symlink_to("/etc/hostname")
    clone, edited = (repository(tmp / name) for name in ("clone", "edited"))
    for repo in (clone, edited):
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        elsewhere(repo)
    (edited / "a").write_text("the fix that nobody pushed")
    with socket.socket(socket.AF_UNIX) as sock:
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(tmp)
            sock.bind("control")
        code, receipt = machine.save()
    assert code == 0, receipt
    where = "external" + str(tmp)
    assert saved_paths(machine) == {f"{where}/run/results.csv", f"{where}/package.json", "shm/notes"}
    rows = {(row["path"], row["reason"]): row for row in receipt["excluded"]}
    platform = "files of the platform and locks"
    assert rows[str(tmp), platform]["files"] == 2
    assert {(str(tmp / name), platform) for name in ("codex-daemon-1000", "hsperfdata_root")} <= rows.keys()
    assert rows[str(tmp), "came with the machine"]["files"] == 1 and (str(clone), "can be made again") in rows
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / where / "run/results.csv").read_text() == "work"
    assert (restored / where / "edited/a").read_text() == "the fix that nobody pushed"


def test_files_for_a_while_come_after_everything_else(machine):
    small_limits(machine, 1000, 1500)
    begin_lease(machine)
    tmp = Path(machine.places[2])
    tmp.mkdir()
    (tmp / "early").write_bytes(b"t" * 10)
    (tmp / "dump").write_bytes(b"d" * 900)
    (machine.shm / "scratch").write_bytes(b"s" * 800)
    (machine.home / "notes").write_bytes(b"n" * 950)
    code, receipt = machine.save()
    assert code == 2 and "home/notes" in saved_paths(machine)
    lost = {row["path"]: row["reason"] for row in receipt["excluded"] if row["partial"]}
    assert lost == {str(tmp / "dump"): "total size limit", str(machine.shm / "scratch"): "total size limit"}


def test_a_credential_in_a_folder_for_a_while_is_named(machine):
    tmp = Path(machine.places[2])
    tmp.mkdir()
    (tmp / "old.pem").write_text("of the image")
    begin_lease(machine)
    (tmp / "new.pem").write_text("private fixture")
    code, receipt = machine.save()
    assert code == 2 and [row["path"] for row in receipt["excluded"] if row["partial"]] == [str(tmp / "new.pem")]


def test_stopped_containers_are_counted(machine, tmp_path):
    tool = tmp_path / "bin/docker"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\necho aaa\necho bbb\n")
    tool.chmod(0o755)
    machine.instrument.program = (
        f"DOCKER = {str(tool)!r}\nos.environ['PATH'] = {str(tool.parent)!r} + ':' + os.environ['PATH']"
    )
    code, receipt = machine.save()
    assert code == 0 and "2 stopped docker containers" in {row["path"] for row in receipt["excluded"]}


def test_the_search_for_repositories_runs_without_its_module(tmp_path):
    """The look of `compute down` is a program of its own. It can take the same rule as a text."""
    from dot_bridge.guest_kit import save_rules

    program = {}
    exec(save_rules.search_source(), program)
    make_again(tmp_path / "app", ".venv/lib/x.py")
    (tmp_path / "app/build").mkdir()
    for name, inside in ((".venv", True), (".venv/lib", True), ("build", False)):
        assert program["searched"](tmp_path / "app" / name, [tmp_path], tmp_path / "home") is inside
    assert program["own_work"]({"unpushed": 1}) and not program["own_work"]({"unpushed": 0})


@pytest.mark.parametrize(
    ("held", "code"),
    [
        (dict(volumes=[["pgdata", 10**10]]), 2),
        (dict(volumes=[["pgdata", None]]), 2),
        (dict(volumes=[["empty", 4096]]), 0),
        (dict(containers=["db (postgres)"]), 2),
        (dict(missed=["docker"]), 2),
        (dict(jobs=[["server", True], ["setup", False]]), 0),
    ],
)
def test_volumes_and_containers_are_named(machine, held, code):
    machine.held.update(held)
    (machine.work / "notes").write_text("work")
    result, receipt = machine.save()
    assert result == code, receipt
    (value,) = held.values()
    word = "docker" if value == ["docker"] else value[0][0] if isinstance(value[0], list) else value[0]
    assert any(word in row["path"] for row in receipt["excluded"])


def test_what_nobody_could_look_at_keeps_the_machine(machine, monkeypatch):
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *args: (None, "no_answer"))
    code, receipt = machine.save()
    assert code == 2 and "no_answer" in receipt["detail"]


GIVEN = "ssh-ed25519 AAAAgiven dot-bridge-guest"


@pytest.mark.parametrize(
    ("files", "named"),
    [
        ({"authorized_keys": GIVEN + "\n"}, []),
        ({"authorized_keys": GIVEN + "\n", "known_hosts": ""}, []),
        ({"authorized_keys": GIVEN + "\nssh-ed25519 AAAAown me\n"}, ["authorized_keys"]),
        ({"authorized_keys": GIVEN + "\n", "config": "Host x\n", "id_ed25519": "private"}, ["config", "id_ed25519"]),
    ],
)
def test_the_login_keys_of_a_guest_are_no_work(machine, tmp_path, files, named):
    """The first boot gives the same keys to root and to the account of the user."""
    (tmp_path / "keys of root").write_text(GIVEN + "\n")
    machine.instrument.program = f"ROOT_KEYS = ('cat', {str(tmp_path / 'keys of root')!r})"
    folder = machine.home / ".ssh"
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text)
    code, receipt = machine.save()
    assert code == (2 if named else 0), receipt
    assert [row["path"] for row in receipt["excluded"] if row["partial"]] == [str(folder / name) for name in named]


def test_an_empty_new_file_in_the_settings_is_no_work(machine):
    bake(machine)
    (machine.home / ".config/made-by-login").touch()
    assert machine.save()[0] == 0


def test_the_receipt_says_where_the_time_went(machine):
    code, receipt = machine.save()
    assert code == 0 and {"lease check", "look and collect", "transfer", "recipe"} <= receipt["seconds"].keys()
    assert receipt["seconds"]["on the machine"].keys() == {"look", "read"}


def test_a_long_inventory_comes_with_the_answer(machine, monkeypatch):
    for number in range(400):
        (machine.work / f"{number:03}").write_text(str(number))
    calls = []
    original = compute_save.read_part
    monkeypatch.setattr(compute_save, "read_part", lambda *a, **kw: calls.append(a[3]) or original(*a, **kw))
    assert machine.save()[0] == 0
    assert (machine.dest / "manifest.json").stat().st_size > 64 * 1024
    assert calls and not any(path.endswith("/manifest") for path in calls)


def test_no_place_is_left_out_without_a_word(machine):
    """The rule over all: a file of the user is in the save, or the receipt names it or the folder that holds it."""
    from dot_bridge.guest_kit import save_rules as rules

    home, work, shm = machine.home, machine.work, machine.shm
    srv, root, tmp = (Path(place) for place in machine.places)
    begin_lease(machine)
    folders = [home / name for name in (*rules.RUNTIME, *rules.BROUGHT, *rules.CACHES, *rules.CARGO_LOCKS)]
    folders += [work / name for name in rules.RUNTIME_WORK]
    folders += [shm / "codex-orbit-desktop", srv, root / "deep", tmp, work / "outputs", home / rules.JOBS]
    folders += [tmp / name for name in ("codex-daemon-1000", "hsperfdata_me", "tmp.Ab12Cd34Ef", "rustc-x", "pip-x")]
    folders += [work / "app" / name for name in (each.split("/")[0] for each in REMADE)]
    hidden = (
        ".codex/prompts",
        ".config",
        ".docker",
        ".vscode",
        ".husky",
        ".dw",
        ".leasekit-x",
        ".dot-bridge-x",
        ".ssh",
    )
    folders += [place / name for name in hidden for place in (home, work / "app", work / "repo", tmp)]
    folders += [work / "app" / name for name in ("build", "dist", "out", "bin", "rootfs", "keys", "auth")]
    repository(work / "repo")
    for name in ("package.json", "Cargo.toml", "pyproject.toml"):
        (work / "app").mkdir(exist_ok=True)
        (work / "app" / name).write_text("{}")
    files = []
    for folder in folders:
        if any(folder == path or folder in path.parents or path in folder.parents for path in files):
            continue  # Some of the exact paths are files.
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("work.txt", "deep/work.txt", ".env"):
            (folder / name).parent.mkdir(exist_ok=True)
            (folder / name).write_text("made by the user: " + name)
            files.append(folder / name)
    assert len(files) > 200
    code, receipt = machine.save()
    assert code == 2, receipt
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    saved = {row["path"] for row in manifest["files"]}
    named = {row["path"] for row in manifest["skipped"]}
    calm = {row["reason"] for row in manifest["skipped"] if not row["partial"]}
    allowed = {"platform state", rules.LEFT, rules.AGAIN, rules.BROUGHT_BY, "declared output", "Git metadata"}
    assert calm <= allowed
    for path in files:
        for top, label in ((work, "workspace"), (home, "home"), (shm, "shm"), (Path("/"), "external")):
            if path.is_relative_to(top):
                inside = f"{label}/{path.relative_to(top)}"
                break
        assert inside in saved or any(str(part) in named for part in (path, *path.parents)), path


def test_every_path_that_find_sees_is_saved_named_or_ignored(machine, tmp_path):
    """The walk comes first, and Git only adds what it knows. Nothing that lies there may be missing from all lists."""
    work, home = machine.work, machine.home
    source = repository(tmp_path / "source")
    app = work / "app"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(app)], check=True)
    git(app, "worktree", "add", "-q", "-b", "fix", str(app / "fix"))
    (app / "fix/a").write_text("changed")
    plain = repository(work / "plain")
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(plain / "store")], check=True)
    git(plain, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    for name in (
        "app/notes.md",
        "app/data/run.csv",
        "app/.env",
        "plain/store/notes.md",
        "plain/sub/new",
        "plain/x.log",
    ):
        (work / name).parent.mkdir(exist_ok=True)
        (work / name).write_text("work")
    (plain / ".gitignore").write_text("*.log\n")
    make_again(work / "py", ".venv/lib/x.py")
    (home / ".codex/tmp").mkdir(parents=True)
    (home / ".codex/tmp/x").write_text("x")
    (work / "way").symlink_to("app/data")
    code, receipt = machine.save()
    assert code == 2, receipt
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    known = {row["path"] for row in (*manifest["files"], *manifest["links"])}
    named = {row["path"] for row in manifest["skipped"]}
    for repo in manifest["repositories"]:
        if not repo["bare"]:
            folder = work / repo["path"].removeprefix("workspace/")
            known |= {
                f"{repo['path']}/{name}" for name in git_bytes(folder, "ls-files", "-z").decode().split("\0") if name
            }
    found = subprocess.check_output(["find", work, home, machine.shm, "!", "-type", "d", "-print0"]).decode()
    paths = [Path(name) for name in found.split("\0") if name]
    assert len(paths) > 60
    for path in paths:
        root, label = next(
            (r, n) for r, n in ((work, "workspace"), (home, "home"), (machine.shm, "shm")) if r in path.parents
        )
        covered = f"{label}/{path.relative_to(root)}" in known or not named.isdisjoint(map(str, (path, *path.parents)))
        assert covered, path
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    for name in ("app/notes.md", "app/data/run.csv", "plain/store/notes.md", "plain/sub/new"):
        assert (restored / "workspace" / name).read_text() == "work"
    assert (restored / "workspace/app/fix/a").read_text() == "changed"


def test_what_a_link_leads_to_is_saved_once(machine, tmp_path):
    data = tmp_path / "var/data"
    (data / "deep").mkdir(parents=True)
    (data / "old").write_text("of the system")
    begin_lease(machine)
    (data / "results.csv").write_text("work")
    (data / "deep/more").write_text("work")
    (data / "loop").symlink_to(data)
    (data / "back").symlink_to(machine.work)
    (data / "key.pem").write_text("private fixture")
    alone = tmp_path / "alone.txt"
    alone.write_text("work")
    for name, target in (("one", data), ("two", data / "deep"), ("alone", alone), ("none", tmp_path / "nowhere")):
        (machine.work / name).symlink_to(target)
    code, receipt = machine.save()
    assert code == 2, receipt
    assert [row["path"] for row in receipt["excluded"] if row["partial"]] == [str(data / "key.pem")]
    assert saved_paths(machine) == {f"external{path}" for path in (data / "results.csv", data / "deep/more", alone)}


def test_a_link_to_everything_or_to_a_closed_folder_is_named(machine, tmp_path):
    closed = tmp_path / "closed"
    closed.mkdir()
    (closed / "x").write_text("work")
    (machine.work / "up").symlink_to("/")
    (machine.work / "closed").symlink_to(closed)
    closed.chmod(0)
    try:
        code, receipt = machine.save()
    finally:
        closed.chmod(0o700)
    lost = {row["path"] for row in receipt["excluded"] if row["partial"]}
    assert code == 2 and str(machine.work / "up") in lost and str(closed) in lost, receipt


@pytest.mark.parametrize("sudo", ["missing", "refuses"])
def test_every_step_works_without_sudo(machine, tmp_path, sudo):
    """A plain machine has none. No step may need it, and what it would have told is named."""
    import shutil

    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("git", "find", "sh", "cat"):
        (tools / name).symlink_to(shutil.which(name))
    if sudo == "refuses":
        (tools / "sudo").write_text("#!/bin/sh\nexit 1\n")
        (tools / "sudo").chmod(0o755)
    machine.instrument.program = f"os.environ['PATH'] = {str(tools)!r}"
    bake(machine)
    (machine.home / ".ssh").mkdir()
    (machine.home / ".ssh/authorized_keys").write_text("ssh-ed25519 AAAA me\n")
    srv = Path(machine.places[0])
    srv.mkdir()
    (srv / "x").write_text("work")
    repo = repository(machine.work / "app")
    (repo / "a").write_text("changed")
    code, receipt = machine.save()
    lost = {row["path"] for row in receipt["excluded"] if row["partial"]}
    assert code == 2 and lost == {str(machine.home / ".ssh/authorized_keys"), str(srv / "x")}, receipt


@pytest.mark.parametrize("name", ["server.log", "data.bin"])
def test_a_file_that_a_program_writes_on(machine, live, monkeypatch, capsys, name):  # noqa: F811
    """After the look: a log is no reason to keep the machine, anything else is. Both are saved as they were."""
    target = machine.work / name
    target.write_text("first")
    read = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (target.open("a").write(" more"), read(*a)))
    ended = []
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda m, h, s, **o: (ended.append(o), ({}, 0))[1])
    argv = ["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest)]
    code = cli.main(argv)
    report = json.loads(capsys.readouterr().out)
    (row,) = [row for row in report.get("save", report)["excluded"] if row["path"] == str(target)]
    assert row["reason"].startswith("changed") and row["partial"] is (name != "server.log")
    assert (code, bool(ended)) == ((0, True) if name == "server.log" else (2, False))
    assert saved_paths(machine) == {"workspace/" + name}


def test_a_file_that_a_job_of_ours_has_open(machine):
    target = machine.work / "progress"
    env = dict(os.environ, DOT_BRIDGE_JOB="build")
    with subprocess.Popen(["sh", "-c", f"exec >'{target}'; echo begun; exec sleep 60"], env=env) as job:
        while not target.exists() or not target.read_text():
            pass
        machine.instrument.program = f"""
once = Collection.collect
def collect(self):
    done = once(self)
    with open({str(target)!r}, "a") as out: out.write("more")
    return done
Collection.collect = collect"""
        try:
            code, receipt = machine.save()
        finally:
            job.kill()
    assert code == 0 and any(row["path"] == str(target) for row in receipt["excluded"]), receipt


@pytest.mark.parametrize(
    ("link", "target"),
    [
        ("settings", "vault/deploy.pem"),
        ("settings", "vault/.env"),
        ("settings", "secrets/app.conf"),
        ("folder", "secrets"),
        ("deploy.pem", "vault/plain.txt"),
        (".aws", "vault"),
    ],
)
@pytest.mark.parametrize("second", [False, True])
def test_a_credential_behind_a_link_is_named(machine, tmp_path, link, target, second):
    """The name of the link counts and the name of what it leads to, whichever link the walk meets first."""
    begin_lease(machine)
    for name in ("vault/deploy.pem", "vault/.env", "vault/plain.txt", "secrets/app.conf"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("private fixture")
    (machine.work / link).symlink_to(tmp_path / target)
    if second:
        for name in ("- first", "zz last"):
            (machine.work / name).symlink_to(tmp_path / target)
    code, receipt = machine.save()
    lost = [row["path"] for row in receipt["excluded"] if row["partial"] and row["reason"] == "credential"]
    assert code == 2 and any(path.startswith(str(tmp_path / target)) for path in lost), receipt
    assert not [path for path in saved_paths(machine) if "private" in path or target in path]
    assert all(b"private fixture" not in p.read_bytes() for p in (machine.dest / "objects").iterdir())
    assert machine.save("--include-credentials")[0] == 0
    assert any(target in path for path in saved_paths(machine))


def test_an_ordinary_file_behind_a_link_is_saved(machine, tmp_path):
    begin_lease(machine)
    (tmp_path / "data").mkdir()
    (tmp_path / "data/results.csv").write_text("work")
    (machine.work / "way").symlink_to(tmp_path / "data")
    assert machine.save()[0] == 0 and saved_paths(machine) == {f"external{tmp_path}/data/results.csv"}


@pytest.mark.parametrize(
    ("name", "ends"),
    [("results.log", False), ("run.log/results.csv", False), ("job", True), ("known.log", True)],
)
def test_what_appears_during_the_save_was_never_read(machine, monkeypatch, name, ends):
    """A log that grows is no reason to keep the machine. One that begins after the look is in no save."""
    jobs = machine.home / ".local/state/dot-bridge/jobs/build"
    jobs.mkdir(parents=True)
    (machine.work / "known.log").write_text("begun")
    target = jobs / "log-000000000000000001" if name == "job" else machine.work / name
    check = compute_save.verify_repos

    def meanwhile(*args):
        target.parent.mkdir(exist_ok=True)
        with target.open("a") as out:
            out.write("all of it is new")
        return check(*args)

    monkeypatch.setattr(compute_save, "verify_repos", meanwhile)
    code, receipt = machine.save()
    rows = {row["path"]: row for row in receipt["excluded"] if "new after the look" in row["reason"]}
    (path,) = rows
    assert Path(path) in (target, target.parent) and rows[path]["partial"] is not ends
    assert code == (0 if ends else 2), receipt


@pytest.mark.parametrize(("mode", "ends"), [(">>", True), ("<>", True), ("<", False)])
def test_only_a_file_that_a_job_writes_is_its_own(machine, monkeypatch, mode, ends):
    data = machine.work / "results.csv"
    data.write_text("first line\n")
    env = {**os.environ, "DOT_BRIDGE_JOB": "x"}
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (data.write_text("newer"), check(*a)))
    with subprocess.Popen(["sh", "-c", f"exec 5{mode}'{data}'; echo ready; exec sleep 60"], env=env, stdout=-1) as job:
        try:
            job.stdout.readline()
            code, receipt = machine.save()
        finally:
            job.kill()
    (row,) = [row for row in receipt["excluded"] if row["path"] == str(data)]
    assert code == (0 if ends else 2) and row["partial"] is not ends, receipt


@pytest.mark.parametrize("ending", [False, True])
def test_a_running_job_is_said_before_it_ends_with_the_machine(machine, live, monkeypatch, capsys, ending):  # noqa: F811
    machine.held["jobs"] = [["server", True], ["setup", False], ["train", True]]
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: ({}, 0))
    words = ["down", "work", "--yes", "--save"] if ending else ["save", "work"]
    assert cli.main(["--codex-home", str(live.m.home), "compute", *words, str(machine.dest)]) == 0
    said = capsys.readouterr().err
    assert ("Still running, and ended with the machine: job server, train" in said) is ending


@pytest.mark.parametrize("name", ["data*", "data?", "[data]x", "back\\\\slash"])
def test_a_pattern_in_the_name_of_a_target_hides_nothing(machine, name):
    begin_lease(machine)
    srv = Path(machine.places[0])
    for folder in (name, "data-of-last-week", "dataX", "ax", "backslash"):
        (srv / folder).mkdir(parents=True)
        (srv / folder / "x").write_text("work")
    (machine.work / "way").symlink_to(srv / name)
    code, receipt = machine.save()
    assert code == 2 and saved_paths(machine) == {f"external{srv / name}/x"}
    lost = {row["path"] for row in receipt["excluded"] if row["partial"]}
    assert lost == {str(srv / folder / "x") for folder in ("data-of-last-week", "dataX", "ax", "backslash")}


def test_a_look_without_time_says_so(machine, monkeypatch):
    monkeypatch.setattr(compute_save, "LOOK_S", 0)
    (machine.work / "notes").write_text("work")
    code, receipt = machine.save()
    assert code == 2 and "not looked at, because the time for the look was over" in receipt["detail"]


def test_a_list_that_is_too_long_is_refused_in_words(machine, monkeypatch):
    monkeypatch.setattr(compute_save, "INVENTORY_BYTES", 20_000)
    for number in range(200):
        (machine.work / str(number)).write_text(str(number))
    code, receipt = machine.save()
    assert code == 1 and "too many files for one save" in receipt["detail"] and "archive" in receipt["detail"]
    assert not (machine.dest / "manifest.json").exists()


def bare_clone(machine, tmp_path):
    """`git clone --bare URL app; cd app; git worktree add fix`, used for a while: reflogs, a submodule, packed objects."""
    source = repository(tmp_path / "source")
    app = machine.work / "app"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(app)], check=True)
    git(app, "config", "core.logAllRefUpdates", "true")
    git(app, "worktree", "add", "-q", "-b", "fix", str(app / "fix"))
    (app / "fix/a").write_text("two")
    git(app / "fix", "commit", "-qam", "two")
    git(app / "fix", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    git(app / "fix", "commit", "-qm", "sub")
    git(app, "gc", "-q")
    git(app, "branch", "later", "fix")
    git(app, "worktree", "lock", str(app / "fix"))
    return app


def test_what_git_made_in_a_bare_clone_is_no_file_of_the_user(machine, tmp_path):
    app = bare_clone(machine, tmp_path)
    assert (app / "worktrees/fix/modules/sub/HEAD").is_file() and (app / "logs/refs/heads/fix").is_file()
    code, receipt = machine.save()
    assert code == 0, receipt
    assert not [path for path in saved_paths(machine) if not path.startswith("patches/")]
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    assert {row["path"] for row in manifest["repositories"]} == {f"workspace/app{x}" for x in ("", "/fix", "/fix/sub")}
    assert not [row for row in manifest["directories"] if row["path"].startswith("workspace/app")]


def test_everything_else_in_a_bare_clone_is_the_users(machine, tmp_path):
    """Names, kind and place, against a fresh repository of the same Git."""
    app = bare_clone(machine, tmp_path)
    mine = (
        *("notes.md", "description", "MY_HEAD", "HEAD.txt", "info/exclude", "info/notes.md", "logs/run.txt"),
        *(
            "logs/refs/heads/results.csv",
            "objects/readme",
            "objects/ab/work",
        ),
        *("objects/pack/work.txt", "hooks/lib/common.sh", "hooks/mine.sample", "hooks/pre-commit.sample"),
        *("modules/tool/x", "modules/x.csv", "worktrees/notes.md", "worktrees/other/x", "worktrees/fix/notes.md"),
        *("worktrees/fix/logs/run.txt", "worktrees/fix/modules/sub/logs/run.txt", "branches/x", "lfs/notes"),
    )
    for name in mine:
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        (app / name).write_text("work of the user: " + name)
    (app / "logs/link").symlink_to("run.txt")
    (app / "hooks/pre-push").write_text("a hook")
    code, receipt = machine.save()
    assert code == 0, receipt
    saved = {path for path in saved_paths(machine) if not path.startswith("patches/")}
    assert saved == {f"workspace/app/{name}" for name in (*mine, "logs/link")}
    assert "patches/workspace/app/.saved/hooks/pre-push" in saved_paths(machine)
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/app"
    for name in mine:
        assert (after / name).read_text() == "work of the user: " + name
    assert git_bytes(after / "fix", "log", "--format=%s") == b"sub\ntwo\nfirst\n"
    # Git finds fault with texts among its objects. It says the same about the machine and about what comes back.
    codes = [subprocess.run(["git", "-C", path, "fsck"], capture_output=True).returncode for path in (app, after)]
    assert codes[0] == codes[1]
    git(after, "rev-list", "--objects", "--all")


def test_a_text_among_the_refs_is_saved_and_named_by_git_itself(machine, tmp_path):
    """Git refuses a repository with such a file. The text is in the save, and the machine stays."""
    app = bare_clone(machine, tmp_path)
    (app / "refs/heads/readme.txt").write_text("work of the user")
    code, receipt = machine.save()
    assert code == 2 and "workspace/app/refs/heads/readme.txt" in saved_paths(machine)
    assert any(row["path"].startswith(str(app)) for row in receipt["excluded"] if row["partial"])


def test_a_bare_clone_inside_a_repository_keeps_the_same_rule(machine, tmp_path):
    outer = repository(machine.work / "outer")
    store = outer / "store"
    subprocess.run(["git", "clone", "-q", "--bare", str(repository(tmp_path / "source")), str(store)], check=True)
    for name in ("logs/run.txt", "info/notes.md"):
        (store / name).parent.mkdir(exist_ok=True)
        (store / name).write_text("work")
    assert machine.save()[0] == 0
    assert saved_paths(machine) == {"workspace/outer/store/logs/run.txt", "workspace/outer/store/info/notes.md"}


def test_a_bare_repository_of_the_user_below_a_name_of_git(machine, tmp_path):
    app = bare_clone(machine, tmp_path)
    for name in ("modules/own.git", "logs/own.git"):
        (app / name).parent.mkdir(exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(tmp_path / "source"), str(app / name)], check=True)
    assert machine.save()[0] == 0
    rows = json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    assert {"workspace/app/modules/own.git", "workspace/app/logs/own.git"} <= {row["path"] for row in rows}


def with_submodule(machine, tmp_path):
    app = repository(machine.work / "app", tmp_path / "remote")
    source = repository(tmp_path / "source")
    git(app, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    git(app, "commit", "-qm", "sub")
    return app


def git_files(base):
    """Every file in the folder that Git keeps, without its objects."""
    return {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file() and "objects" not in p.parts}


def test_an_ordinary_repository_has_nothing_of_the_user_in_its_own_folder(machine, tmp_path):
    repo = with_submodule(machine, tmp_path)
    (repo / "a").write_text("two")
    git(repo, "stash")
    git(repo, "stash", "pop")
    git(repo, "commit", "-qam", "two")
    git(repo, "checkout", "-qb", "side")
    git(repo, "worktree", "add", "-q", "-b", "tree", str(machine.work / "tree"))
    git(repo, "pack-refs", "--all")
    git(repo, "gc", "-q")
    here(repo, tmp_path / "remote")
    git(repo, "fetch", "-q")
    code, receipt = machine.save()
    assert code == 0, receipt
    assert not [path for path in saved_paths(machine) if "/.saved/" in path and not path.endswith("git-config")]


PRIVATE = (
    *("info/exclude", "info/notes.md", "hooks/pre-commit.sample", "hooks/lib/common.sh", "user-notes/draft"),
    *("description", "logs/run.txt", "refs-of-mine.txt", "objects/readme", "objects/pack/work.txt", "COMMIT_NOTES"),
)


@pytest.mark.parametrize("where", ["app", "tree", "sub", "bare"])
def test_what_the_user_keeps_in_the_folder_of_git_is_saved_to_read(machine, tmp_path, where):
    """A linked worktree and a submodule have folders of their own there, and share the one of the repository."""
    if where == "bare":
        app = bare_clone(machine, tmp_path)
        base, label = app, "app"
    else:
        app = with_submodule(machine, tmp_path)
        git(app, "worktree", "add", "-q", "-b", "tree", str(machine.work / "tree"))
        base = app / {"app": ".git", "tree": ".git/worktrees/tree", "sub": ".git/modules/sub"}[where]
        label = "app/sub" if where == "sub" else "app"
    names = ("notes.md", "logs/run.txt", "info/mine") if where == "tree" else PRIVATE
    for name in names:
        (base / name).parent.mkdir(parents=True, exist_ok=True)
        (base / name).write_text("work of the user: " + name)
    if where != "tree":
        (base / "hooks/pre-push").write_text("#!/bin/sh\ntouch /tmp/ran\n")
        (base / "hooks/pre-push").chmod(0o755)
        (base / "hooks/shared").symlink_to("lib/common.sh")
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    kept = restored / f"patches/workspace/{label}/.saved"
    for name in names:
        place = (
            restored / "workspace/app" / name
            if where == "bare"
            else kept / ("worktrees/tree/" if where == "tree" else "") / name
        )
        assert place.read_text() == "work of the user: " + name
        assert where == "bare" or not place.stat().st_mode & 0o111
    if where != "tree":
        assert (kept / "hooks/pre-push").read_text().startswith("#!/bin/sh") and os.readlink(kept / "hooks/shared")
        assert not (kept / "hooks/pre-push").stat().st_mode & 0o111
    for path in restored.rglob(".git"):  # Nothing of it is in force.
        if path.is_dir():
            assert not {"info/exclude", "hooks/pre-push", "user-notes/draft"} & git_files(path)


def test_credentials_in_the_folder_of_git_follow_the_rule(machine, tmp_path):
    repo = repository(machine.work / "app")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "--worktree", "http.extraheader", "private fixture")
    git(repo, "config", "--worktree", "core.sshCommand", "ssh -v")
    (repo / ".git/deploy.pem").write_text("private fixture")
    (repo / ".git/user").mkdir()
    (repo / ".git/user/.env").write_text("private fixture")
    vault = machine.home / "vault"
    vault.mkdir()
    (vault / "deploy.key").write_text("private fixture")
    (repo / ".git/hooks").mkdir(exist_ok=True)
    (repo / ".git/hooks/pre-push").symlink_to(vault / "deploy.key")
    code, receipt = machine.save()
    assert code == 2, receipt
    lost = {row["path"]: row["reason"] for row in receipt["excluded"] if row["partial"]}
    names = {repo / ".git" / name for name in ("deploy.pem", "user/.env", "hooks/pre-push")}
    assert set(map(str, names)) <= lost.keys() and lost[str(repo / ".git/hooks/pre-push")] == "credential"
    assert all(b"private fixture" not in p.read_bytes() for p in (machine.dest / "objects").iterdir())
    assert "patches/workspace/app/.saved/git-config-worktree" in saved_paths(machine)
    assert machine.save("--include-credentials")[0] == 0
    assert {f"patches/workspace/app/.saved/{x}" for x in ("deploy.pem", "user/.env")} <= saved_paths(machine)


@pytest.mark.parametrize("name", ["draft", "info/draft", "objects/draft"])
def test_a_draft_that_begins_in_the_folder_of_git_during_the_save(machine, monkeypatch, name):
    repo = repository(machine.work / "app")
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: ((repo / ".git" / name).write_text("new"), check(*a)))
    code, receipt = machine.save()
    assert code == 2 and str(repo / ".git" / name) in {row["path"] for row in receipt["excluded"] if row["partial"]}


@pytest.mark.parametrize("own", [False, True])
def test_a_deleted_submodule_of_a_bare_clone(machine, tmp_path, own):
    app = bare_clone(machine, tmp_path)
    if own:
        (app / "fix/sub/a").write_text("nobody has this")
        git(app / "fix/sub", "commit", "-qam", "own")
    elsewhere(app / "fix/sub")
    shutil.rmtree(app / "fix/sub")
    (app / "fix/sub").mkdir()
    code, receipt = machine.save()
    (row,) = [row for row in receipt["excluded"] if row["path"] == str(app / "worktrees/fix/modules/sub")]
    assert code == (2 if own else 0) and row["partial"] is own, receipt


@pytest.mark.parametrize("own", [False, True])
def test_a_submodule_without_its_work_folder(machine, tmp_path, own):
    app = with_submodule(machine, tmp_path)
    (app / ".git/modules/sub/notes.md").write_text("work of the user")
    git(app / "sub", "config", "alias.mine", "log")
    if own:
        (app / "sub/a").write_text("nobody has this")
        git(app / "sub", "commit", "-qam", "own")
    elsewhere(app / "sub")
    git(app, "submodule", "deinit", "-f", "sub")
    code, receipt = machine.save()
    rows = {row["path"]: row for row in receipt["excluded"]}
    row = rows[str(app / ".git/modules/sub")]
    assert code == (2 if own else 0) and row["partial"] is own, receipt
    kept = "patches/workspace/app/.saved/modules/sub/"
    assert {kept + "notes.md", kept + "git-config"} <= saved_paths(machine)


def dropped(repo, name, text):
    """The name of a file that was staged, taken back and deleted."""
    (repo / name).write_text(text)
    git(repo, "add", "-f", name)
    oid = git_bytes(repo, "rev-parse", ":" + name).decode().strip()
    git(repo, "reset", "-q", "--", name)
    (repo / name).unlink()
    return oid


@pytest.mark.parametrize("kind", ["app", "bare", "worktree", "gone", "unborn"])
def test_what_was_staged_and_dropped_comes_back(machine, tmp_path, kind):
    """git cat-file still gives it on the machine, and nothing else does."""
    app = repo = machine.work / "app"
    if kind == "bare":
        bare_clone(machine, tmp_path)
        repo = app / "fix"
    elif kind == "unborn":
        app.mkdir()
        git(app, "init", "-q")
        git(app, "commit", "--allow-empty", "-qm", "first")
        git(app, "update-ref", "-d", "HEAD")
    else:
        repository(app)
    if kind in ("worktree", "gone"):
        repo = machine.work / "tree"
        git(app, "worktree", "add", "-q", "--detach", str(repo))
    texts = {}
    if kind != "unborn":
        texts[dropped(repo, "scratch", "only staged version")] = b"only staged version"
        (repo / "a").write_text("a dropped stash")
        git(repo, "stash")
        texts[git_bytes(repo, "rev-parse", "stash:a").decode().strip()] = b"a dropped stash"
        git(repo, "stash", "drop")
    else:
        (repo / "scratch").write_text("only staged version")
        git(repo, "add", "scratch")
        texts[git_bytes(repo, "rev-parse", ":scratch").decode().strip()] = b"only staged version"
        git(repo, "rm", "-q", "--cached", "scratch")
        (repo / "scratch").unlink()
    if kind == "gone":  # A commit that only the work folder had, which is deleted now.
        (repo / "a").write_text("a detached commit")
        git(repo, "commit", "-qam", "detached")
        texts[git_bytes(repo, "rev-parse", "HEAD:a").decode().strip()] = b"a detached commit"
        shutil.rmtree(repo)
    code, receipt = machine.save("--include-credentials")
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    for oid, text in texts.items():
        assert git_bytes(restored / "workspace/app", "cat-file", "-p", oid) == text
    git(restored / "workspace/app", "fsck")


@pytest.mark.parametrize(
    "limit", ["UNREACHED_COUNT, UNREACHED_BYTES = 3, 10_000", "UNREACHED_COUNT, UNREACHED_BYTES = 99, 200"]
)
def test_too_many_objects_that_nothing_reaches_are_named_and_never_block(machine, limit):
    repo = repository(machine.work / "app")
    small = [dropped(repo, f"s{i}", f"small {i}") for i in range(3)]
    large = [dropped(repo, f"l{i}", f"{i}" * 500) for i in range(4)]
    machine.instrument.program = limit
    code, receipt = machine.save("--include-credentials")
    assert code == 0, receipt
    (row,) = [row for row in receipt["excluded"] if row["reason"] == "Git objects that nothing reaches"]
    assert row == dict(path=str(repo / ".git/objects"), reason=row["reason"], partial=False, files=4, bytes=2000)
    (saved,) = json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    assert small and large and saved["unreached"]["bytes"] < 400


def test_a_clean_repository_has_no_such_objects(machine, tmp_path):
    repo = with_submodule(machine, tmp_path)
    git(repo, "worktree", "add", "-q", "--detach", str(machine.work / "tree"))
    (repo / "a").write_text("amended")
    git(repo, "commit", "-qa", "--amend", "-m", "again")
    (repo / "staged").write_text("staged")
    git(repo, "add", "staged")
    code, receipt = machine.save()
    assert code == 0, receipt
    assert "nothing reaches" not in json.dumps(receipt)
    assert not [
        row for row in json.loads((machine.dest / "manifest.json").read_bytes())["repositories"] if "unreached" in row
    ]


def test_objects_of_a_shared_store_are_not_counted_twice(machine, tmp_path):
    source = repository(tmp_path / "source")
    dropped(source, "x", "of the other repository")
    git(tmp_path, "clone", "-q", "--shared", str(source), str(machine.work / "app"))
    code, receipt = machine.save()
    assert code == 0 and "nothing reaches" not in json.dumps(receipt), receipt
    (row,) = json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    assert "unreached" not in row


@pytest.mark.parametrize("where", ["disk", "tree", "folder"])
def test_a_dropped_credential_is_not_saved_without_a_word(machine, where):
    """By the name that a dropped commit gives it, or because it is the file that the save leaves out."""
    repo = repository(machine.work / "app")
    name = ".ssh/mine" if where == "folder" else ".env"
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text("private fixture")
    git(repo, "add", "-f", name)
    if where == "disk":
        git(repo, "reset", "-q", "--", name)
    else:
        git(repo, "commit", "-qm", "oops")
        git(repo, "reset", "-q", "--hard", "HEAD~1")
        git(repo, "reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
    keep = dropped(repo, "scratch", "only staged version")
    code, receipt = machine.save()
    assert code == 2, receipt
    assert all(row["reason"].startswith("credential") for row in receipt["excluded"] if row["partial"]), receipt
    assert "--include-credentials" in receipt["next_argv"]
    (row,) = json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    check = machine.dest.parent / "check"
    subprocess.run(["git", "init", "-q", "--bare", str(check)], check=True)
    if "unreached" in row:
        with (machine.dest / "objects" / row["unreached"]["sha256"]).open("rb") as pack:
            subprocess.run(["git", "-C", check, "index-pack", "--stdin"], stdin=pack, check=True, capture_output=True)
        objects = git_bytes(check, "cat-file", "--batch-all-objects", "--batch")
        assert keep.encode() not in objects and b"private fixture" not in objects
    else:
        assert where == "disk"
    assert machine.save("--include-credentials")[0] == 0


PASSING = (  # What Git has in a store for a moment, by the places in its own sources.
    *("index.lock", "HEAD.lock", "config.lock", "packed-refs.lock", "packed-refs.new", "shallow.lock", "gc.pid"),
    *("gc.pid.lock", "gc.log.lock", "shallow_aB3dE6", "sharedindex_aB3dE6", "index.stash.123", "next-index-123.lock"),
    *("refs/heads/main.lock", "refs/heads/new/topic.lock", "info/refs_aB3dE6", "objects/maintenance.lock"),
    *("objects/schedule.lock", "objects/ab/tmp_obj_aB3dE6", "objects/incoming-aB3dE6/ab/tmp_obj_aB3dE6"),
    *("objects/tmp_objdir-incoming-aB3dE6/pack/tmp_pack_aB3dE6", "objects/info/commit-graph.lock"),
    *("objects/info/commit-graphs/commit-graph-chain.lock", "objects/info/commit-graphs/tmp_graph_aB3dE6"),
    *("objects/pack/tmp_pack_aB3dE6", "objects/pack/tmp_idx_aB3dE6", "objects/pack/tmp_rev_aB3dE6"),
    *("objects/pack/.tmp-123-pack-" + "a" * 40 + ".pack", "objects/pack/multi-pack-index.lock"),
    "objects/info/packs_aB3dE6",
)


def store_for(machine, tmp_path, kind):
    if kind == "bare":
        return bare_clone(machine, tmp_path)
    return repository(machine.work / "app") / ".git"


@pytest.mark.parametrize("kind", ["app", "bare"])
@pytest.mark.parametrize("when", ["there", "gone", "later"])
def test_the_short_lived_files_of_git_are_no_work(machine, tmp_path, monkeypatch, kind, when):
    """They lie there, are gone between the list and the look, or come while the save runs."""
    store = store_for(machine, tmp_path, kind)

    def make():
        for name in PASSING:
            (store / name).parent.mkdir(parents=True, exist_ok=True)
            (store / name).write_bytes(b"")

    if when == "there":
        make()
        for name in ("index.lock", "HEAD.lock"):  # Empty ones of these are left of a crash, and Git waits for them.
            (store / name).unlink()
    elif when == "gone":
        names = {}
        for name in PASSING:
            folder, _, last = str(store / name).rpartition("/")
            names.setdefault(folder, []).append(last)
        machine.instrument.program = f"""
passing = {names!r}
real = os.listdir
os.listdir = lambda path=".": real(path) + passing.get(str(path), [])
"""
    else:
        check = compute_save.verify_repos
        monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (make(), check(*a)))
    code, receipt = machine.save()
    assert not [row for row in receipt["excluded"] if row["partial"]]
    assert code == 0, receipt
    assert not [
        path for path in saved_paths(machine) if path.rpartition("/")[2] in {n.rpartition("/")[2] for n in PASSING}
    ]


def put_object(store, folder):
    """An object of Git in this folder, for which the text is searched."""
    import hashlib

    for n in range(100_000):
        text = b"object %d" % n
        if hashlib.sha1(b"blob %d\0" % len(text) + text).hexdigest().startswith(folder):
            asked = ["git", f"--git-dir={store}", "hash-object", "-w", "--stdin"]
            return subprocess.run(asked, input=text, capture_output=True, check=True).stdout.decode().strip()


@pytest.mark.parametrize("kind", ["app", "bare"])
def test_a_new_folder_with_only_objects_is_of_git(machine, tmp_path, monkeypatch, kind):
    """The maintenance of Git, or a command of the user, makes one between the look and the last check."""
    store = store_for(machine, tmp_path, kind)
    missing = next(f"{n:02x}" for n in range(256) if not (store / f"objects/{n:02x}").exists())
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (put_object(store, missing), check(*a)))
    code, receipt = machine.save()
    assert (store / "objects" / missing).is_dir()
    assert code == 0 and not [row for row in receipt["excluded"] if row["partial"]], receipt


@pytest.mark.parametrize("kind", ["app", "bare"])
@pytest.mark.parametrize("when", ["there", "later", "later, beside an object"])
def test_a_text_with_such_a_name_or_beside_it_is_the_users(machine, tmp_path, monkeypatch, kind, when):
    for name, value in (("COUNT", "1"), ("KEY_0", "maintenance.auto"), ("VALUE_0", "false")):
        monkeypatch.setenv("GIT_CONFIG_" + name, value)  # Else Git deletes the text with the name of its lock.
    store = store_for(machine, tmp_path, kind)
    names = ("objects/maintenance.lock", "objects/tmp_objects.md", "objects/pack/tmp_notes", "objects/ef/work")

    def make():
        for name in names:
            (store / name).parent.mkdir(exist_ok=True)
            (store / name).write_text("work of the user")

    # One commit in some hundred has an object in that folder by chance. It is not a new one then.
    if when == "later, beside an object":
        put_object(store, "ef")
    if when == "there":
        make()
        code, receipt = machine.save()
        assert code == 0, receipt
        base = "workspace/app/" if kind == "bare" else "patches/workspace/app/.saved/"
        assert {base + name for name in names} <= saved_paths(machine)
    else:
        check = compute_save.verify_repos
        monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (make(), check(*a)))
        code, receipt = machine.save()
        lost = {row["path"] for row in receipt["excluded"] if row["partial"]}
        last = "objects/ef" if when == "later" and str(store / "objects/ef") in lost else "objects/ef/work"
        assert code == 2 and {str(store / name) for name in (*names[1:3], last)} <= lost, receipt


def test_the_maintenance_of_git_during_a_save(machine, tmp_path, monkeypatch):
    """It packs loose objects and deletes them. Nothing of the user changes with that."""
    repo = repository(machine.work / "app")
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (git(repo, "repack", "-adq"), check(*a)))
    code, receipt = machine.save()
    assert not [row for row in receipt["excluded"] if row["partial"]]
    assert code == 0, receipt


def history(repo, count, start=0):
    """So many commits on the branch, each with a file of its own."""
    parts = []
    for n in range(start, start + count):
        note, text = b"commit %d\n" % n, b"text %d\n" % n
        parts.append(
            b"commit refs/heads/main\ncommitter t <t@e.invalid> %d +0000\ndata %d\n%s"
            % (1700000000 + n, len(note), note)
        )
        parts.append(b"from refs/heads/main^0\n" if n == start else b"")
        parts.append(b"M 100644 inline d%d/f%d\ndata %d\n%s\n" % (n % 7, n, len(text), text))
    subprocess.run(["git", "-C", repo, "fast-import", "--quiet", "--force"], input=b"".join(parts), check=True)
    git(repo, "reset", "-q", "--hard")


@pytest.mark.parametrize("remote", ["none", "half", "all"])
def test_the_number_of_git_processes_does_not_grow_with_the_history(machine, tmp_path, remote):
    repo = repository(machine.work / "app", tmp_path / "remote")
    log = tmp_path / "processes"
    machine.instrument.program = f"""
class Counted(subprocess.Popen):
    def __init__(self, *args, **kw):
        with open({str(log)!r}, "a") as out:
            print("x", file=out)
        super().__init__(*args, **kw)
subprocess.Popen = Counted
"""
    used = []
    for count in (4, 5, 60):  # The first save has no commit yet that only the reflog knows.
        here(repo, tmp_path / "remote")
        history(repo, count, start=count * 100)
        if remote != "none":
            git(repo, "push", "-q", "origin", "main~2:refs/heads/main" if remote == "half" else "main")
            git(repo, "fetch", "-q")
            elsewhere(repo)
        else:
            git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        log.write_text("")
        code, receipt = machine.save()
        assert code == 0, receipt
        used.append(len(log.read_text().splitlines()))
    assert used[2] <= used[1] + 2 and used[2] < 80, used
    after = tmp_path / "after"
    after.mkdir()
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    for args in (("log", "--format=%H"), ("status", "-b", "--porcelain"), ("fsck",)):
        assert git_bytes(after / "workspace/app", *args) == git_bytes(repo, *args)


@pytest.mark.parametrize("kind", ["twice", "merge", "deleted", "pushed", "pushed to a folder"])
def test_the_name_of_a_credential_in_the_stream_of_the_history(machine, tmp_path, kind):
    repo = repository(machine.work / "app", tmp_path / "remote")
    (repo / "plain.txt").write_text("the same bytes")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "plain")
    if kind == "merge":  # Only the merge itself brings the file.
        git(repo, "checkout", "-qb", "side", "HEAD~1")
        git(repo, "commit", "-q", "--allow-empty", "-m", "side")
        git(repo, "merge", "-q", "--no-commit", "--no-ff", "main")
    (repo / "deep").mkdir()
    (repo / "deep/server.pem").write_text("the same bytes")
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-qm", "oops")
    git(repo, "rm", "-q", "deep/server.pem")
    git(repo, "commit", "-qm", "gone")
    if kind.startswith("pushed"):
        here(repo, tmp_path / "remote")
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q")
        if kind == "pushed":
            elsewhere(repo)
        (repo / "plain.txt").write_text("mine")
        git(repo, "commit", "-qam", "mine")
    code, receipt = machine.save()
    lost = {row["path"]: row["reason"] for row in receipt["excluded"] if row["partial"]}
    if kind == "pushed":  # Whoever has the remote has it.
        assert code == 0 and not lost, receipt
    else:
        assert code == 2 and lost[str(repo / "deep/server.pem")] == "credential in Git history", receipt
    assert machine.save("--include-credentials")[0] == 0


@pytest.mark.parametrize("why", ["size", "time"])
def test_a_long_history_of_the_remote_is_cut_and_the_own_work_is_saved(machine, tmp_path, why):
    repo = repository(machine.work / "app", tmp_path / "remote")
    for n in range(3):
        (repo / "data").write_bytes(os.urandom(200_000))
        git(repo, "add", "data")
        git(repo, "commit", "-qm", f"data {n}")
    git(repo, "rm", "-q", "data")
    git(repo, "commit", "-qm", "without")
    here(repo, tmp_path / "remote")
    git(repo, "push", "-q", "origin", "main", "HEAD~2:refs/heads/old")
    git(repo, "fetch", "-q")
    elsewhere(repo)
    for n in range(2):
        (repo / "a").write_text(f"own {n}")
        git(repo, "commit", "-qam", f"own {n}")
    git(repo, "tag", "-a", "mine", "-m", "mine", "HEAD~1")
    (repo / "a").write_text("a stash")
    git(repo, "stash")
    (repo / "note").write_text("work")
    if why == "size":
        machine.instrument.program = "FILE_LIMIT = 300_000"
    else:
        machine.instrument.program = """
real = Collection.git
def slow(self, repo, *args, **kw):
    if args[0] == "bundle" and "base" in str(args[2]):
        raise subprocess.TimeoutExpired("git", 1)
    return real(self, repo, *args, **kw)
Collection.git = slow
"""
    code, receipt = machine.save()
    assert code == 0, receipt
    (row,) = [row for row in receipt["excluded"] if "on the remote" in row["reason"]]
    assert row == dict(path=str(repo), reason="older history, which is on the remote", partial=False)
    after = tmp_path / "after"
    after.mkdir()
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    app = after / "workspace/app"
    assert git_bytes(app, "log", "--format=%s") == b"own 1\nown 0\nwithout\n"
    for args in (
        ("status", "-b", "--porcelain"),
        ("rev-parse", "HEAD", "mine", "stash"),
        ("stash", "list", "--format=%gs"),
    ):
        assert git_bytes(app, *args) == git_bytes(repo, *args)
    assert (app / "note").read_text() == "work"
    git(app, "fsck")
    git(app, "remote", "set-url", "origin", str(tmp_path / "remote"))
    git(app, "fetch", "-q", "--unshallow")
    assert git_bytes(app, "rev-list", "HEAD") == git_bytes(repo, "rev-list", "HEAD")


def test_a_history_over_the_limit_that_no_remote_has_says_so(machine):
    repo = repository(machine.work / "app")
    for n in range(2):
        (repo / "data").write_bytes(os.urandom(200_000))
        git(repo, "add", "data")
        git(repo, "commit", "-qm", f"data {n}")
    machine.instrument.program = "FILE_LIMIT = 300_000"
    code, receipt = machine.save()
    (row,) = [row for row in receipt["excluded"] if row["reason"].startswith("Git history")]
    assert code == 2 and "no remote has it. Push it" in row["reason"], receipt


def test_a_remote_that_pushes_into_a_folder_here_is_none(machine, tmp_path):
    Path(machine.places[2]).mkdir()
    clone = repository(Path(machine.places[2]) / "copy")
    elsewhere(clone)
    git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert machine.save()[0] == 0
    assert not json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    git(clone, "config", "remote.origin.pushurl", str(tmp_path / "remote"))
    assert machine.save()[0] == 0
    assert json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]


@pytest.mark.parametrize("how", ["clone", "fetch"])
@pytest.mark.parametrize("then", ["nothing", "push"])
def test_another_address_alone_brings_no_commit_out_of_the_machine(machine, tmp_path, how, then):
    """Cloned from a folder here, then git remote set-url. The branches look like those of the new remote."""
    source = repository(tmp_path / "source")
    clone = Path(machine.places[2]) / "copy"
    clone.parent.mkdir(exist_ok=True)
    if how == "clone":
        subprocess.run(["git", "clone", "-q", str(source), str(clone)], check=True)
    else:
        clone.mkdir()
        git(clone, "init", "-q", "-b", "main")
        git(clone, "remote", "add", "origin", str(source))
        git(clone, "fetch", "-q")
        git(clone, "checkout", "-q", "-B", "main", "origin/main")
    shutil.rmtree(source)
    git(clone, "config", "remote.origin.url", "https://example.invalid/app.git")
    if then == "push":  # What git push notes, without a network.
        log = clone / ".git/logs/refs/remotes/origin/main"
        log.parent.mkdir(parents=True, exist_ok=True)
        os.utime(clone / ".git/config", (1700000000, 1700000000))
        with log.open("a") as out:
            out.write(f"{'0' * 40} {'0' * 40} t <t@e.invalid> 1800000000 +0000\tupdate by push\n")
    code, receipt = machine.save()
    rows = json.loads((machine.dest / "manifest.json").read_bytes())["repositories"]
    assert code == 0 and bool(rows) == (then == "nothing"), receipt


def test_new_and_changed_files_come_before_any_history(machine):
    """A history that takes all the time does not cost the work of today its place."""
    repo = repository(machine.work / "app")
    (repo / "a").write_text("changed")
    (repo / "new").write_text("new")
    machine.instrument.program = """
def late(self, *args):
    self.until = 0
    raise subprocess.TimeoutExpired("git", 1)
Collection.history = late
Collection.within = contextmanager(lambda self, part: (yield))
"""
    code, receipt = machine.save()
    assert code == 2 and str(repo) in {row["path"] for row in receipt["excluded"] if "time limit" in row["reason"]}
    saved = json.loads((machine.dest / "manifest.json").read_bytes())
    texts = b"".join((machine.dest / "objects" / row["sha256"]).read_bytes() for row in saved["files"])
    assert {"workspace/app/new", "patches/workspace/app/unstaged.patch"} <= saved_paths(
        machine
    ) and b"+changed" in texts


PW = "private-fixture"  # Put into each address, so that no line of this file holds a password.


def test_a_dropped_file_without_a_name_waits_for_the_word_of_the_user(machine, tmp_path, capsys):
    """Nobody can tell whether it is a credential. It is named, and never a reason to keep the machine."""
    repo = repository(machine.work / "app")
    ids = {dropped(repo, f"x{n}", text): text for n, text in enumerate(("PASSWORD=abcd", "work of an hour"))}
    code, receipt = machine.save()
    (row,) = [row for row in receipt["excluded"] if "without a name" in row["reason"]]
    assert code == 0 and row["files"] == 2 and row["bytes"] == 28 and not row["partial"], receipt
    assert "only --include-credentials saves them" in row["reason"]
    assert not [p for p in (machine.dest / "objects").iterdir() if b"PASSWORD=abcd" in p.read_bytes()]
    assert machine.save("--include-credentials")[0] == 0
    after = tmp_path / "after"
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    for oid, text in ids.items():
        assert git_bytes(after / "workspace/app", "cat-file", "-p", oid).decode() == text


@pytest.mark.parametrize("name", ["note.txt", ".env"])
def test_the_index_of_a_deleted_work_folder_still_names_its_files(machine, tmp_path, name):
    repo = repository(machine.work / "app")
    tree = machine.work / "tree"
    git(repo, "worktree", "add", "-q", "-b", "tree", str(tree))
    (tree / name).write_text("staged there only")
    git(tree, "add", "-f", name)
    oid = git_bytes(tree, "rev-parse", ":" + name).decode().strip()
    shutil.rmtree(tree)
    code, receipt = machine.save()
    if name == ".env":
        assert code == 2 and "--include-credentials" in receipt["next_argv"], receipt
        return
    assert code == 0, receipt
    after = tmp_path / "after"
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    assert git_bytes(after / "workspace/app", "cat-file", "-p", oid) == b"staged there only"


def test_only_the_secret_is_taken_out_of_the_git_settings(machine, tmp_path):
    repo = repository(machine.work / "app")
    for key, value in (
        (f"url.https://me:{PW}@example.invalid/.insteadOf", "https://example.invalid/"),
        ("url.ssh://git@example.invalid/.insteadOf", "https://other.invalid/"),
        ("http.proxy", f"http://me:{PW}@proxy.invalid:3128"),
        ("core.sshCommand", "sshpass -p private-fixture ssh"),
        ("http.extraHeader", "X-Auth: private-fixture"),
        ("alias.st", "status --short"),
    ):
        git(repo, "config", key, value)
    code, receipt = machine.save()
    (row,) = [row for row in receipt["excluded"] if row["path"] == "Git settings"]
    assert code == 0 and row["files"] == 6 and not row["partial"], receipt
    after = tmp_path / "after"
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    kept = (after / "patches/workspace/app/.saved/git-config").read_text().split("\0")
    assert set(filter(None, kept)) == {
        "url.https://(taken out)@example.invalid/.insteadof\n(not saved)",
        "url.ssh://git@example.invalid/.insteadof\n(not saved)",
        "http.proxy\n(not saved)",
        "core.sshcommand\n(not saved)",
        "http.extraheader\n(not saved)",
        "alias.st\n(not saved)",
    }


@pytest.mark.parametrize("kind", ["app", "bare", "tree"])
def test_the_message_of_a_refused_commit_is_saved_and_that_of_a_commit_is_not(machine, tmp_path, kind):
    if kind == "bare":
        repo = bare_clone(machine, tmp_path) / "fix"
    else:
        repo = repository(machine.work / "app")
        if kind == "tree":
            git(repo, "worktree", "add", "-q", "-b", "tree", str(machine.work / "tree"))
            repo = machine.work / "tree"
    (repo / "a").write_text("new")
    git(repo, "commit", "-qa", "-m", "Say why\n\nWith two lines\nof text.")
    code, receipt = machine.save()
    assert code == 0 and not [path for path in saved_paths(machine) if path.endswith("EDITMSG")], receipt
    folder = Path(git_bytes(repo, "rev-parse", "--path-format=absolute", "--git-dir").decode().strip())
    (folder / "COMMIT_EDITMSG").write_text("Another thought\n\n# Please enter the commit message\n")
    code, receipt = machine.save()
    assert code == 0 and [path for path in saved_paths(machine) if path.endswith("COMMIT_EDITMSG")], receipt


def test_a_work_folder_inside_the_folder_of_git_comes_back(machine, tmp_path):
    repo = repository(machine.work / "app")
    inner = repo / ".git/wt/fix"
    git(repo, "worktree", "add", "-q", "-b", "fix", str(inner))
    (inner / "a").write_text("changed")
    (inner / "note").write_text("new")
    git(repo, "config", "alias.st", "status")
    (repo / ".git/git-config").write_text("mine")
    code, receipt = machine.save()
    assert code == 0, receipt
    after = tmp_path / "after"
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    there = Path(f"{after}/external{inner}".replace("/.git/", "/dot.git/"))
    assert git_bytes(there, "status", "--porcelain") == b" M a\n?? note\n" and (there / "a").read_text() == "changed"
    kept = after / "patches/workspace/app/.saved"
    assert (kept / "git-config").read_text() == "mine" and "alias.st" in (kept / "git-config-settings").read_text()


def test_a_history_that_only_the_machine_has_is_never_cut(machine):
    repo = repository(machine.work / "app")
    (repo / "data").write_bytes(os.urandom(400_000))
    git(repo, "add", "data")
    git(repo, "commit", "-qm", "data")
    machine.instrument.program = "FILE_LIMIT = 300_000"
    code, receipt = machine.save()
    assert code == 2 and "one-file size limit in Git history" in receipt["omissions"], receipt


def test_the_restore_makes_its_folder(machine, tmp_path):
    (machine.work / "note").write_text("work")
    assert machine.save()[0] == 0
    target = tmp_path / "not there/after it"
    done = subprocess.run([machine.dest / "restore.sh", target], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert (target / "workspace/note").read_text() == "work" and target.stat().st_mode & 0o777 == 0o700
    again = subprocess.run([machine.dest / "restore.sh", target], capture_output=True, text=True)
    assert again.returncode == 1 and "needs an empty destination directory" in again.stderr


def test_a_job_may_have_the_name_of_a_build_folder(machine):
    log = machine.home / ".local/state/dot-bridge/jobs/build/log-0"
    log.parent.mkdir(parents=True)
    log.write_text("output")
    assert machine.save()[0] == 0
    assert saved_paths(machine) == {"home/.local/state/dot-bridge/jobs/build/log-0"}


def test_a_socket_is_no_lost_work(machine, monkeypatch):
    import socket

    monkeypatch.chdir(machine.work)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("control")
        code, receipt = machine.save()
    assert code == 0 and receipt["omissions"]["special file"] == 1


@pytest.mark.parametrize("large", [False, True])
def test_a_refused_end_says_what_is_missing_and_how_to_go_on(machine, live, monkeypatch, capsys, large):  # noqa: F811
    (machine.work / ".env").write_text("private fixture")
    if large:
        small_limits(machine, 1000, 1000)
        (machine.work / "data").write_bytes(b"w" * 1200)
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    argv = ["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest)]
    assert cli.main(argv) == 2
    out, err = capsys.readouterr()
    receipt = json.loads(out)
    said = receipt["detail"]
    assert said in err and said.startswith("work keeps running, because this is not saved: ")
    assert str(machine.work / ".env") in said and "\n" not in said
    if large:
        assert str(machine.work / "data") in said and "compute down work --yes" in said
        assert receipt["next_argv"][-4:] == ["compute", "copy", f"work:{machine.work / 'data'}", "."]
    else:
        end = ["compute", "down", "work", "--save", str(machine.dest), "--include-credentials"]
        assert receipt["next_argv"][-6:] == end and said.endswith("--include-credentials")


def test_receipt_counts_every_exclusion_and_credentials_block_retirement(machine, live, monkeypatch, capsys):  # noqa: F811
    from collections import Counter

    (machine.work / ".env").write_text("private fixture")
    code, receipt = machine.save()
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    counts = Counter(row["reason"] for row in manifest["skipped"])
    assert code == 2 and receipt["state"] == "partial"
    assert counts == receipt["omissions"] == manifest["omissions"]
    assert counts["credential"] == 1 and sum(counts.values()) == receipt["skipped"]
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    assert (
        cli.main(["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest), "--yes"])
        == 2
    )
    assert json.loads(capsys.readouterr().out)["omissions"] == counts
    (machine.work / ".env").unlink()
    code, receipt = machine.save()
    assert code == 0 and receipt["state"] == "saved_with_exclusions"


def test_bare_repository_uses_inspected_history(machine, tmp_path):
    src = repository(tmp_path / "before")
    bare = machine.work / "archive"
    git(src, "clone", "--bare", ".", str(bare))
    git(bare, "config", "test.private", "private config fixture")
    code, receipt = machine.save()
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    # Only the copy of the settings, without the secret.
    assert {row["path"] for row in manifest["files"]} == {"patches/workspace/archive/.saved/git-config"}, receipt
    assert code == 0 and manifest["repositories"][0]["bare"], receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/archive"
    assert git_bytes(after, "log", "--all") == git_bytes(bare, "log", "--all")
    git(after, "fsck", "--full")
    assert all(b"private config fixture" not in p.read_bytes() for p in (machine.dest / "objects").iterdir())


def test_complete_git_refs_and_unborn_head(machine, tmp_path):
    empty = machine.work / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "draft")
    main = repository(machine.work / "app")
    git(main, "commit", "--allow-empty", "-qm", "remote only")
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(main)
    git(main, "reset", "--hard", "HEAD~")
    git(main, "checkout", "--detach", "main")
    assert machine.save()[0] == 0
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    for source in (empty, main):
        target = restored / "workspace" / source.name
        for args in (("fsck", "--full"), ("log", "--all"), ("stash", "list"), ("status", "--porcelain", "-b")):
            assert git_bytes(target, *args) == git_bytes(source, *args)


def test_local_repository_state_is_named(machine, tmp_path):
    project = repository(machine.work / "app")
    git(project, "config", "test.local", "private config fixture")
    hook = project / ".git/hooks/pre-commit"
    hook.write_text("private hook fixture")
    git(project, "checkout", "-qb", "side")
    (project / "other").touch()
    git(project, "add", ".")
    git(project, "commit", "-qm", "side")
    git(project, "checkout", "main")
    git(project, "merge", "--no-ff", "--no-commit", "side")
    code, receipt = machine.save()
    assert code == 2
    (row,) = [row for row in receipt["excluded"] if row["partial"]]
    assert row["path"] == str(project / ".git/MERGE_HEAD") and row["reason"] == "unfinished Git operation"
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/app"
    for args in (("fsck",), ("log", "--all"), ("stash", "list"), ("status", "--porcelain")):
        assert git_bytes(after, *args) == git_bytes(project, *args)
    assert not (after / ".git/hooks/pre-commit").exists()  # It is kept to read, and it does not run here.
    kept = restored / "patches/workspace/app/.saved"
    assert (kept / "hooks/pre-commit").read_text() == "private hook fixture"
    assert (kept / "git-config").read_bytes() == b"test.local\n(not saved)\0"


def test_stash_list_matches_source(machine, tmp_path):
    project = repository(machine.work / "project")
    for subject in ("first saved change", "second user's change"):
        (project / "a").write_text(subject)
        git(project, "stash", "push", "-qm", subject)
    assert machine.save()[0] == 0
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/project"
    for args in (("fsck", "--full"), ("stash", "list"), ("status", "--porcelain"), ("log", "--all")):
        assert git_bytes(after, *args) == git_bytes(project, *args)


def test_hard_links_and_private_alias(machine, tmp_path):
    a = machine.work / "a"
    a.write_text("linked bytes")
    os.link(a, machine.home / "b")
    private = machine.work / ".env"
    private.write_text("private alias fixture")
    os.link(private, machine.work / "innocent")
    code, receipt = machine.save()
    assert code == 2
    rows = json.loads((machine.dest / "manifest.json").read_bytes())
    assert "workspace/innocent" not in {row["path"] for row in rows["files"]}
    assert receipt["omissions"]["hard link with uncollected or changed aliases"] == 1
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/a").samefile(restored / "home/b")
    assert (restored / "home/b").read_bytes() == a.read_bytes()
    assert all(b"private alias fixture" not in p.read_bytes() for p in (machine.dest / "objects").iterdir())


def test_lfs_pointer_is_named_even_after_deletion(machine, tmp_path):
    project = repository(machine.work / "project")
    data = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 1234\n"
    (project / "asset").write_text(data)
    git(project, "add", "asset")
    git(project, "commit", "-qm", "pointer")
    git(project, "rm", "asset")
    git(project, "commit", "-qm", "removed")
    code, receipt = machine.save()
    assert code == 2 and receipt["omissions"]["LFS payload outside Git history"] == 1
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/project"
    assert git_bytes(after, "show", "HEAD~:asset") == data.encode()
    for args in (("fsck",), ("log", "--all"), ("stash", "list"), ("status", "--porcelain")):
        assert git_bytes(after, *args) == git_bytes(project, *args)


def test_lfs_payload_of_a_pushed_commit_is_named(machine, tmp_path):
    repo = repository(machine.work / "app", tmp_path / "remote")
    (repo / "asset").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 4\n")
    git(repo, "add", "asset")
    git(repo, "commit", "-qm", "pointer")
    payload = repo / ".git/lfs/objects/00/00" / ("0" * 64)
    payload.parent.mkdir(parents=True)
    payload.write_text("data")
    assert machine.save()[0] == 2
    here(repo, tmp_path / "remote")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q")
    elsewhere(repo)
    code, receipt = machine.save()
    (row,) = [row for row in receipt["excluded"] if "LFS" in row["reason"]]
    assert code == 0 and row["path"] == str(repo / ".git/lfs/objects") and not row["partial"], receipt


def test_nested_and_external_worktrees(machine, tmp_path):
    project = repository(machine.work / "app")
    seed = repository(tmp_path / "seed")
    git(project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(seed), "module")
    git(project, "commit", "-qam", "module")
    for target in (machine.home / "inside", tmp_path / "outside"):
        git(project, "worktree", "add", "-q", "--detach", str(target))
        (target / "a").write_text(target.name)
    (project / "module/a").write_text("submodule bytes")
    code, receipt = machine.save()
    assert code == 0 and receipt["omissions"]["linked worktree restored independently"] == 2, receipt
    assert receipt["omissions"]["submodule restored independently"] == 1
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    for src, dest in (
        (project, "workspace/app"),
        (project / "module", "workspace/app/module"),
        (machine.home / "inside", "home/inside"),
        (tmp_path / "outside", "external/" + str(tmp_path / "outside").lstrip("/")),
    ):
        after = restored / dest
        assert (after / "a").read_bytes() == (src / "a").read_bytes()
        for args in (("fsck",), ("log", "--all"), ("stash", "list"), ("status", "--porcelain")):
            assert git_bytes(after, *args) == git_bytes(src, *args)


def test_tracked_file_mode_and_byte_name(machine, tmp_path):
    project = repository(machine.work / "project")
    file = project / os.fsdecode(b"odd-\xff")
    file.write_bytes(b"committed")
    git(project, "add", ".")
    git(project, "commit", "-qm", "byte path")
    file.chmod(0o750)
    file.write_bytes(b"index")
    git(project, "add", ".")
    file.write_bytes(b"worktree")
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/project"
    assert (after / file.name).stat().st_mode == file.stat().st_mode
    assert (after / file.name).read_bytes() == file.read_bytes()
    for args in (
        ("fsck",),
        ("log", "--all"),
        ("stash", "list"),
        ("status", "--porcelain", "-z"),
        ("diff", "--cached"),
        ("diff",),
    ):
        assert git_bytes(after, *args) == git_bytes(project, *args)


def test_save_respects_git_ownership(machine, tmp_path):
    project = repository(machine.work / "project")
    # The settings of some computers trust every folder (safe.directory = *). Those are not the ones of this test.
    machine.instrument.program = "os.environ.update(GIT_TEST_ASSUME_DIFFERENT_OWNER='1', GIT_CONFIG_NOSYSTEM='1')"
    code, receipt = machine.save()
    assert code == 2, receipt
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    assert manifest["repositories"] == []
    assert any(row["path"] == str(project) and "ownership" in row["reason"] for row in manifest["skipped"])
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert not (restored / "workspace/project").exists()


def test_corrupt_recipe_cannot_be_restored_or_recertified(machine, tmp_path):
    (machine.work / "note").write_bytes(b"unique archive payload")
    assert machine.save()[0] == 0
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    archive = machine.dest / "recipes" / manifest["snapshot"] / "files.tar"
    original = archive.read_bytes()
    archive.write_bytes(original.replace(b"unique archive payload", b"broken archive payload"))
    restored = tmp_path / "after"
    restored.mkdir()
    assert subprocess.run([machine.dest / "restore.sh", restored]).returncode != 0
    assert not list(restored.iterdir())
    code, receipt = machine.save()
    assert code == 1 and "recipe" in receipt["detail"]


def test_local_home_files_and_private_platform_state(machine, tmp_path):
    data = machine.home / ".local/share/notes"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"user work")
    assert machine.save()[0] == 0
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "home/.local/share/notes").read_bytes() == data.read_bytes()
    assert not (restored / "home/.local/state/dot-bridge-cloud-worker").exists()


def test_gitconfig_requires_credential_choice(machine, tmp_path):
    setting = machine.home / ".gitconfig"
    setting.write_text("[example]\n  value = private-value-fixture\n")
    code, receipt = machine.save()
    assert code == 2 and receipt["omissions"]["credential"] == 1
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert not (restored / "home/.gitconfig").exists()
    assert all(b"private-value-fixture" not in p.read_bytes() for p in (machine.dest / "objects").iterdir())
    assert machine.save("--include-credentials")[0] == 0


def test_sparse_and_oversized_files(machine, tmp_path):
    for name, size in (("sparse", 1 << 20), ("huge", 1 << 30)):
        with (machine.work / name).open("wb") as stream:
            stream.seek(size)
            stream.write(b"end")
    code, receipt = machine.save()
    assert code == 2 and receipt["omissions"]["sparse file restored densely"] == 1
    assert receipt["omissions"]["one-file size limit"] == 1
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/sparse").read_bytes() == (machine.work / "sparse").read_bytes()
    assert not (restored / "workspace/huge").exists()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX process signals")
def test_resume_after_kill_at_first_rename(machine, tmp_path):
    import signal

    (machine.work / "only").write_text("first save")
    pid = os.fork()
    if pid == 0:
        original = os.replace

        def interrupt(src, dst, **kwargs):
            if machine.dest in Path(dst).parents:
                os.kill(os.getpid(), signal.SIGKILL)
            return original(src, dst, **kwargs)

        os.replace = interrupt
        try:
            machine.save()
        finally:
            os._exit(1)
    assert os.waitpid(pid, 0)[1] == signal.SIGKILL
    assert not (machine.dest / "manifest.json").exists()
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/only").read_text() == "first save"


def test_old_credentials_cannot_hide_in_a_new_save(machine, tmp_path):
    secret = machine.work / ".env"
    secret.write_text("private fixture")
    assert machine.save("--include-credentials")[0] == 0
    previous = (machine.dest / "manifest.json").read_bytes()
    secret.unlink()
    code, receipt = machine.save()
    assert code == 1 and "credentials" in receipt["detail"]
    assert (machine.dest / "manifest.json").read_bytes() == previous
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/.env").read_text() == "private fixture"


def test_final_receipt_names_each_omitted_path(machine):
    for name in (".env", os.fsdecode(b"token-\xff")):
        (machine.work / name).touch()
    code, receipt = machine.save()
    assert code == 2
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    assert receipt["excluded"] == manifest["skipped"]
    assert receipt["omissions"]["credential"] == 2


def test_small_files_recover_in_bounded_reads(machine, tmp_path, monkeypatch):
    for i in range(80):
        (machine.work / str(i)).write_bytes(bytes([i]))
    calls = []
    original = compute_save.read_part

    def record(*args, **kwargs):
        calls.append(args[3])
        return original(*args, **kwargs)

    monkeypatch.setattr(compute_save, "read_part", record)
    assert machine.save()[0] == 0
    assert len(calls) <= 3
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    for i in range(80):
        assert (restored / "workspace" / str(i)).read_bytes() == bytes([i])


def test_worktree_line_endings_survive_git_normalization(machine, tmp_path):
    repo = repository(machine.work / "app")
    (repo / ".gitattributes").write_text("a text eol=lf\n")
    (repo / "a").write_bytes(b"one\r\ntwo\r\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "normalized")
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/app"
    assert (after / "a").read_bytes() == (repo / "a").read_bytes()
    for args in (("fsck",), ("log", "--all"), ("stash", "list"), ("status", "--porcelain")):
        assert git_bytes(after, *args) == git_bytes(repo, *args)


def test_conflict_preserves_manual_resolution(machine, tmp_path):
    repo = repository(machine.work / "project")
    git(repo, "checkout", "-qb", "feature")
    (repo / "a").write_text("feature")
    git(repo, "commit", "-qam", "feature")
    git(repo, "checkout", "main")
    (repo / "a").write_text("main")
    git(repo, "commit", "-qam", "main")
    assert (
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t", "merge", "feature"]).returncode
        == 1
    )
    (repo / "a").write_text("manual resolution in progress")
    code, receipt = machine.save()
    assert code == 2 and receipt["omissions"]["worktree: unmerged index"] == 1
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/project"
    assert (after / "a").read_bytes() == (repo / "a").read_bytes()
    for args in (("log", "--all"), ("stash", "list")):
        assert git_bytes(after, *args) == git_bytes(repo, *args)
    git(after, "fsck")


def test_empty_directories_are_restored(machine, tmp_path):
    folder = machine.home / "nested/empty"
    folder.mkdir(parents=True)
    folder.chmod(0o710)
    assert machine.save()[0] == 0
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "home/nested/empty"
    assert list(after.iterdir()) == [] and after.stat().st_mode == folder.stat().st_mode


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="needs descriptor names")
def test_delayed_disk_error_preserves_the_previous_manifest(machine, tmp_path, monkeypatch):
    import errno

    note = machine.work / "note"
    note.write_text("previous")
    assert machine.save()[0] == 0
    previous = (machine.dest / "manifest.json").read_bytes()
    note.write_text("replacement")
    sync = os.fsync

    def full(fd):
        if os.readlink(f"/proc/self/fd/{fd}").endswith("/files.tar"):
            raise OSError(errno.ENOSPC, "No space left on device")
        sync(fd)

    monkeypatch.setattr(os, "fsync", full)
    code, receipt = machine.save()
    assert code == 1 and "No space" in receipt["detail"]
    assert (machine.dest / "manifest.json").read_bytes() == previous
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/note").read_text() == "previous"


def test_restore_prints_omissions(machine, tmp_path):
    (machine.work / ".env").touch()
    code, receipt = machine.save()
    assert code == 2
    restored = tmp_path / "after"
    restored.mkdir()
    output = subprocess.check_output([machine.dest / "restore.sh", restored], text=True)
    result = json.loads(output.splitlines()[-1])
    assert result["state"] == "restored_with_exclusions"
    assert result["omissions"] == receipt["omissions"] and result["excluded"] == receipt["excluded"]


def test_change_during_download_blocks_retirement(machine, live, monkeypatch, capsys):  # noqa: F811
    note = machine.work / "note"
    note.write_text("previous")
    assert machine.save()[0] == 0
    previous = (machine.dest / "manifest.json").read_bytes()
    note.write_text("snapshot")
    read = compute_save.read_part

    def grow(*args, **kwargs):
        data = read(*args, **kwargs)
        if not args[3].endswith("/manifest"):
            note.write_text("snapshot plus more work")
            (machine.work / "new draft").touch()
        return data

    monkeypatch.setattr(compute_save, "read_part", grow)
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    assert cli.main(["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest)]) == 2
    receipt = json.loads(capsys.readouterr().out)
    lost = {row["path"] for row in receipt["excluded"] if row["reason"] == "changed or new after the look"}
    assert lost == {str(note), str(machine.work / "new draft")} and str(note) in receipt["detail"]
    assert receipt["next_argv"][-4:] == ["down", "work", "--save", str(machine.dest)]
    # What was read is published all the same.
    assert (machine.dest / "manifest.json").read_bytes() != previous


def test_commit_created_after_inventory_is_not_certified(machine, monkeypatch):
    repo = repository(machine.work / "project")
    run = compute_save.run_in_target

    def commit(*args, **kwargs):
        data = run(*args, **kwargs)
        if len(args[2]) > 3 and "\nprepare(Path(" in args[2][3]:
            git(repo, "commit", "--allow-empty", "-qm", "after collection")
        return data

    monkeypatch.setattr(compute_save, "run_in_target", commit)
    code, receipt = machine.save()
    assert code == 2 and "changed or new after the look" in receipt["detail"]
    assert any("/.git/" in row["path"] for row in receipt["excluded"] if row["partial"])


def test_settings_of_the_user_are_saved(machine):
    config = machine.home / ".config/editor"
    config.mkdir(parents=True)
    (config / "settings").write_text("local settings")
    code, receipt = machine.save()
    assert code == 0 and saved_paths(machine) == {"home/.config/editor/settings"}, receipt


def test_filtered_bytes_restore_without_history(machine, tmp_path):
    repo = repository(machine.work / "project")
    (repo / ".env").write_text("private")
    (repo / ".gitattributes").write_text("a text\n")
    (repo / "a").write_bytes(b"both\r\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "private history")
    code, receipt = machine.save()
    assert code == 2, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/project/a").read_bytes() == b"both\r\n"
    assert not (restored / "workspace/project/.env").exists()


def test_withheld_history_keeps_safe_working_files(machine, tmp_path):
    repo = repository(machine.work / "project")
    (repo / ".env").write_text("private")
    git(repo, "add", ".env")
    git(repo, "commit", "-qm", "private")
    code, receipt = machine.save()
    assert code == 2, receipt
    restored = tmp_path / "after"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/project/a").read_bytes() == (repo / "a").read_bytes()
    assert not (restored / "workspace/project/.env").exists()


def test_receipt_explains_screening_scope(machine):
    (machine.work / "notes").write_text("synthetic private value")
    for args in ([], ["--include-credentials"]):
        code, receipt = machine.save(*args)
        assert code == 0
        manifest = json.loads((machine.dest / "manifest.json").read_bytes())
        assert manifest["credential_policy"] == receipt["credential_policy"]
        assert ("included" if args else "filename") in receipt["credential_policy"]
        assert "contents" in receipt["credential_policy"]


def test_credential_named_ancestor_of_home(machine, tmp_path):
    # The fixture root inherits this test's name. Its parent is outside the recovery namespace.
    assert "credential" in str(machine.home.parent)
    note = machine.home / "notes"
    note.write_text("keep")
    repo = repository(machine.work / "project")
    code, receipt = machine.save()
    assert code == 0, receipt
    dest = tmp_path / "after"
    dest.mkdir()
    subprocess.run([machine.dest / "restore.sh", dest], check=True)
    assert (dest / "home/notes").read_bytes() == note.read_bytes()
    assert git_bytes(dest / "workspace/project", "log", "--all") == git_bytes(repo, "log", "--all")


def test_previous_receipt_restores_after_a_new_save(machine, tmp_path):
    note = machine.work / "note"
    receipts = []
    for value in ("first", "second"):
        note.write_text(value)
        code, receipt = machine.save()
        assert code == 0
        receipts.append(receipt)
    for value, receipt in zip(("first", "second"), receipts):
        target = tmp_path / value
        target.mkdir()
        subprocess.run(
            [str(target) if arg == "EMPTY_DIRECTORY" else arg for arg in receipt["restore_argv"]], check=True
        )
        assert (target / "workspace/note").read_text() == value


def test_hard_links_between_tracked_files(machine, tmp_path):
    project = repository(machine.work / "project")
    os.link(project / "a", project / "alias")
    git(project, "add", "alias")
    git(project, "commit", "-qm", "linked files")
    (project / "a").write_bytes(b"staged")
    git(project, "add", "a")
    (project / "alias").write_bytes(b"working")
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/project"
    assert (after / "a").samefile(after / "alias")
    assert (after / "alias").read_bytes() == b"working"
    assert git_bytes(after, "show", ":a") == b"staged"
    for args in (("fsck",), ("log", "--all"), ("stash", "list"), ("status", "--porcelain", "-z")):
        assert git_bytes(project, *args) == git_bytes(after, *args)


def test_unstaged_tracked_file_with_excluded_alias(machine, tmp_path):
    project = repository(machine.work / "project")
    private = machine.home / ".env"
    os.link(project / "a", private)
    private.write_bytes(b"private unstaged bytes")
    code, receipt = machine.save()
    assert code == 2 and receipt["omissions"].get("hard link with uncollected or changed aliases") == 1, receipt
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/project/a").read_bytes() == git_bytes(project, "show", "HEAD:a")
    assert all(b"private unstaged bytes" not in obj.read_bytes() for obj in (machine.dest / "objects").iterdir())


def test_tracked_sparse_file_discloses_dense_restore(machine, tmp_path):
    project = repository(machine.work / "project")
    sparse = project / "holes"
    with sparse.open("wb") as stream:
        stream.truncate(1 << 20)
    git(project, "add", "holes")
    git(project, "commit", "-qm", "sparse file")
    code, receipt = machine.save()
    assert code == 0 and receipt["omissions"]["sparse file restored densely"] == 1, receipt
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "workspace/project/holes").read_bytes() == sparse.read_bytes()


def test_hard_link_replacing_a_tracked_symlink(machine, tmp_path):
    project = repository(machine.work / "project")
    alias = project / "alias"
    alias.symlink_to("a")
    git(project, "add", "alias")
    git(project, "commit", "-qm", "symlink")
    alias.unlink()
    os.link(project / "a", alias)
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    after = restored / "workspace/project"
    assert not (after / "alias").is_symlink()
    assert (after / "alias").samefile(after / "a")
    assert git_bytes(after, "status", "--porcelain") == git_bytes(project, "status", "--porcelain")


def test_save_keeps_user_files_older_than_the_lease_key(machine, tmp_path):
    note = machine.home / "draft"
    note.write_bytes(b"only copy")
    (key,) = machine.home.glob(".local/state/*/leases/*/host")
    later = note.stat().st_ctime_ns + 1_000_000_000
    os.utime(key, ns=(later, later))
    code, receipt = machine.save()
    assert code == 0, receipt
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored], check=True)
    assert (restored / "home/draft").read_bytes() == note.read_bytes()


@pytest.mark.parametrize("extra_files", [0, 180])
def test_changes_during_final_output_copy_cancel_retirement(machine, live, monkeypatch, capsys, extra_files):  # noqa: F811
    from test_compute_draft import HANDLE

    from dot_bridge import compute_draft

    first, second = (machine.work / name for name in ("first", "second"))
    first.write_bytes(b"saved")
    second.write_bytes(b"saved too")
    added = machine.work / "new\nfile"
    extra = [machine.work / ("x" * 100 + str(number)) for number in range(extra_files)]
    manager = live.m
    row = manager.record(HANDLE)
    row["compute"]["checkpoint_required"] = True
    manager._store(HANDLE, row)
    monkeypatch.setattr(compute_draft, "retirement_proof", lambda *a: (1, {"phase": "running"}))
    monkeypatch.setattr(compute_draft, "has_ended", lambda *a, **kw: False)
    monkeypatch.setattr("dot_bridge.compute_maintenance.time_for_repair", lambda: True)

    def copy_outputs(*args, **kwargs):
        first.write_bytes(b"edited")
        second.unlink()
        added.write_bytes(b"new")
        for path in extra:
            path.touch()
        return {"files": []}

    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy_outputs)
    monkeypatch.setattr(live.service, "_call", lambda *a: pytest.fail("reached discard"))
    code = cli.main(
        ["--codex-home", str(manager.home), "compute", "down", "work", "--save", str(machine.dest), "--yes"]
    )
    receipt = json.loads(capsys.readouterr().out)
    assert code == 1 and receipt["reason"] == "saved_source_changed", receipt
    assert {str(first), str(second), str(added), *map(str, extra)} <= set(receipt["changed_paths"])
    assert manager.record(HANDLE)["state"] == "running"
    assert not manager.record(HANDLE)["compute"].get("final_copy")
    restored = machine.work.parent / "restored"
    restored.mkdir()
    subprocess.run([machine.dest / "restore.sh", restored, receipt["save"]["restore_argv"][2]], check=True)
    assert (restored / "workspace/first").read_bytes() == b"saved"
    assert (restored / "workspace/second").read_bytes() == b"saved too"


def test_save_shows_phases_and_checked_bytes_on_stderr(machine, live, capsys):  # noqa: F811
    (machine.work / "notes").write_bytes(b"verified work")
    argv = ["--codex-home", str(live.m.home), "compute", "save", "work", str(machine.dest)]
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["state"] in ("saved", "saved_with_exclusions")
    steps = ["Collecting", "0/13 bytes", "13/13 bytes", "Preparing", "Rechecking", "Publishing"]
    assert [captured.err.index(step) for step in steps] == sorted(captured.err.index(step) for step in steps)
    assert cli.main(argv) == 0
    assert "All payload bytes already verified" in capsys.readouterr().err


def test_partial_save_retry_still_includes_outputs(machine, capsys):
    outputs = machine.work / "outputs"
    outputs.mkdir()
    (outputs / "note").write_text("keep")
    (machine.work / ".env").write_text("fixture")
    code, report = machine.save("--include-outputs")
    assert code == 2
    assert cli.main(report["next_argv"][1:]) == 0
    saved = json.loads(capsys.readouterr().out)
    manifest = json.loads(Path(saved["manifest"]).read_bytes())
    assert "workspace/outputs/note" in {item["path"] for item in manifest["files"]}


def test_changed_save_retry_keeps_explicit_choices(machine, live, monkeypatch, capsys):  # noqa: F811
    note = machine.work / "note"
    note.write_text("before")
    read = compute_save.read_part

    def change(*args, **kwargs):
        data = read(*args, **kwargs)
        if not args[3].endswith("/manifest"):
            note.write_text("after the look")
        return data

    monkeypatch.setattr(compute_save, "read_part", change)
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    args = ["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest)]
    assert cli.main([*args, "--include-credentials", "--skip-copy"]) == 2
    receipt = json.loads(capsys.readouterr().out)
    retry = cli._build_parser().parse_args(receipt["next_argv"][1:])
    assert retry.skip_copy and retry.include_credentials
    assert retry.save == str(machine.dest) and retry.handle == "work"


def test_down_save_needs_consent_to_end_unfinished_jobs(machine, live, monkeypatch, capsys):  # noqa: F811
    ended = []
    machine.held["jobs"] = [["train", True]]
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: (ended.append(True) or {}, 0))
    code = cli.main(["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest)])
    out = json.loads(capsys.readouterr().out)
    assert not ended and code and Path(out["manifest"]).is_file()
    assert out["state"] == "partial" and out["next_argv"][-4:] == ["job", "wait", "work", "train"]
    assert "repeat it with --yes to end it" in out["detail"]
