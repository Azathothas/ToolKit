"""Exercise the save command over both existing checkpoint transports, using local lease roots."""

import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_safe_stop import git, repository

from dot_bridge import cli, compute_checkpoint, compute_guest, compute_save


@pytest.fixture(params=["guest", "plain"])
def machine(tmp_path, live, monkeypatch, request, capsys):  # noqa: F811
    manager = live.m
    row = manager.record(HANDLE)
    row["compute"]["alias"] = "work"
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

    def execute(_env, argv, **kwargs):
        if argv[:3] == ["python3", "-IB", "-c"] and "def prepare(" in argv[3]:
            script = argv[3].replace("\nprepare(Path(", "\n" + instrument.program + "\nprepare(Path(")
            argv = [*argv[:3], script, *argv[4:], str(work), str(shm)]
        proc = subprocess.run(argv, env=env, capture_output=True)
        return dict(exit_code=proc.returncode, stdout=proc.stdout.decode(), stderr=proc.stderr.decode())

    monkeypatch.setattr(manager.service, "execute", execute)
    monkeypatch.setattr(manager.service, "read_file", lambda env, path: Path(path).read_bytes())
    monkeypatch.setattr(compute_guest, "direct", lambda manager, row, argv, **kw: execute(None, argv, **kw))
    monkeypatch.setattr(compute_checkpoint, "machine_proof", lambda *args: None)
    monkeypatch.setattr(compute_save, "check_machine", lambda *args: None)
    monkeypatch.setattr("dot_bridge.env_access.Environments", lambda *args: manager)

    def save(*args):
        code = cli.main(["--codex-home", str(manager.home), "compute", "save", "work", str(dest), *args])
        report = json.loads(capsys.readouterr().out)
        return code, report

    return SimpleNamespace(work=work, home=home, shm=shm, dest=dest, save=save, instrument=instrument)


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
    assert code == 0, report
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
    code, report = machine.save()
    assert code == 2, report
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    assert not manifest["repositories"]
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
    assert any(s["path"] == str(moving) and s["reason"] == "changed during read" for s in manifest["skipped"])
    assert any(s["path"].endswith("/outside") and "link" in s["reason"] for s in manifest["skipped"])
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
    app = restored / "workspace" / main.name
    assert git_bytes(app, "rev-parse", "refs/rescue/" + lost).strip().decode() == lost
    assert git_bytes(app, "rev-parse", "another") == git_bytes(main, "rev-parse", "another")
    assert (app / "odd\n name").stat().st_mode == (main / "odd\n name").stat().st_mode
    assert (restored / "shm/note").read_bytes() == b"loose\n"
    assert not (restored / "workspace/being edited").exists()
    assert not os.path.lexists(restored / "workspace/outside")
    assert subprocess.run([machine.dest / "restore.sh", restored]).returncode != 0
