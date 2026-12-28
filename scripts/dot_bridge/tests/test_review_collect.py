"""Independent restore comparisons for files in and beside bare Git stores."""

import json
import sys

import pytest
import subprocess

from test_compute_save import bare_clone, machine as machine
from test_compute_draft import lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_rv_third import end as end

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Runs the Linux lease collector.")


def test_git_pack_prefix_does_not_hide_user_files(machine, tmp_path):  # noqa: F811
    app = bare_clone(machine, tmp_path)
    paths = ["objects/pack/pack-notes.md", "objects/pack/tmp_results.csv"]
    for name in paths:
        (app / name).write_text(name)
    code, receipt = machine.save()
    assert code == 0, receipt
    after = tmp_path / "restore"
    after.mkdir()
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    assert [(after / "workspace/app" / name).read_bytes() for name in paths] == [
        (app / name).read_bytes() for name in paths
    ]


def test_hash_named_directory_in_bare_store(machine, tmp_path):  # noqa: F811
    app = bare_clone(machine, tmp_path)
    path = "objects/reports/" + "a" * 40 + "/notes"
    (app / path).parent.mkdir(parents=True)
    (app / path).write_bytes(b"only copy")
    code, receipt = machine.save()
    assert code == 0, receipt
    after = tmp_path / "restore"
    after.mkdir()
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    assert (after / "workspace/app" / path).read_bytes() == (app / path).read_bytes()


def test_large_custom_bare_description(machine, tmp_path):  # noqa: F811
    app = bare_clone(machine, tmp_path)
    target = app / "description"
    with target.open("wb") as stream:
        stream.truncate(50 * 1024**3)
    machine.instrument.program = "import resource\nresource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2,) * 2)"
    code, receipt = machine.save()
    assert code == 2, receipt
    assert any(
        row["path"] == str(target) and row["reason"] == "one-file size limit" and row["partial"]
        for row in json.loads((machine.dest / "manifest.json").read_bytes())["skipped"]
    )


@pytest.mark.parametrize("change", ["directory", "shorter", "same size", "other inode", "longer rewrite"])
def test_rewritten_log_blocks_retirement(machine, end, monkeypatch, change):
    from dot_bridge import compute_save

    path = machine.work / "server.log"
    path.write_bytes(b"original")
    verify = compute_save.verify_repos

    def meanwhile(*args):
        if change == "directory":
            path.unlink()
            path.mkdir()
            (path / "notes").write_text("new work")
        elif change == "other inode":
            replacement = machine.work / "replacement"
            replacement.write_text("new content on a different inode")
            replacement.replace(path)
        elif change == "longer rewrite":
            path.write_bytes(b"different and longer")
        else:
            path.write_bytes(b"new" if change == "shorter" else b"replaced")
        return verify(*args)

    monkeypatch.setattr(compute_save, "verify_repos", meanwhile)
    ended, _, omissions = end()
    assert not ended and any(name == str(path) and partial for name, _, partial in omissions)


@pytest.mark.parametrize("folder", ["objects/ab", "objects/pack", "worktrees/fix/objects/reports"])
def test_file_added_in_a_bare_store_keeps_lease(machine, end, tmp_path, monkeypatch, folder):
    from dot_bridge import compute_save

    app = bare_clone(machine, tmp_path)
    place = app / folder
    place.mkdir(parents=True, exist_ok=True)
    path = place / "late-notes"
    verify = compute_save.verify_repos

    def meanwhile(*args):
        path.write_text("only copy")
        return verify(*args)

    monkeypatch.setattr(compute_save, "verify_repos", meanwhile)
    ended, _, omissions = end()
    assert not ended and any(name == str(path) and partial for name, _, partial in omissions)


@pytest.mark.parametrize("tracked", [False, True])
def test_credential_link_inside_saved_workspace(machine, tracked):
    from test_safe_stop import git, repository

    base = repository(machine.work / "project") if tracked else machine.work
    data = base / "settings.txt"
    data.write_bytes(b"synthetic private setting")
    if tracked:
        git(base, "add", data.name)
        git(base, "commit", "-qm", "fixture")
    (machine.work / "deploy.pem").symlink_to(data.relative_to(machine.work))
    code, receipt = machine.save()
    assert code == 2, receipt
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    assert not manifest["repositories"]
    skipped = manifest["skipped"]
    assert any(item["path"] == str(data) and item["reason"] == "credential" and item["partial"] for item in skipped)
    assert all(data.read_bytes() not in obj.read_bytes() for obj in (machine.dest / "objects").iterdir())
    assert machine.save("--include-credentials")[0] == 0


def test_user_files_with_names_similar_to_git_state(machine, tmp_path):
    app = bare_clone(machine, tmp_path)
    paths = ["info/sparse-checkout", "info/refs", "lfs/tmp/report", "objects/info/commit-graphs/notes", "COMMIT_NOTES"]
    for name in paths:
        path = app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("only copy of " + name)
    code, receipt = machine.save()
    assert code == 0, receipt
    after = tmp_path / "after"
    after.mkdir()
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    assert [(after / "workspace/app" / n).read_bytes() for n in paths] == [(app / n).read_bytes() for n in paths]
