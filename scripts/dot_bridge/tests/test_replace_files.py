import os

import pytest
from guest_files import guest_files  # noqa: F401


def test_recover_dirty_tree_and_keep_competing_destination(tmp_path):
    from dot_bridge import replace_files as files

    src, dst = tmp_path / "source", tmp_path / "dest"
    src.mkdir()
    dst.mkdir()
    tree = src / "work"
    tree.mkdir()
    (tree / ".git").mkdir()
    (tree / ".git/index").write_bytes(b"index")
    (tree / "trial").write_bytes(b"untracked")
    (tree / "trial").chmod(0o750)
    digest = files.inventory(src)["work"]
    tar = tmp_path / "copy.tar"
    files.pack(tree, tar, digest)
    files.install(dst / "work", tar, digest)
    files.install(dst / "work", tar, digest)
    assert files.inventory(dst) == {"work": digest}
    (dst / "work/trial").write_text("new work")
    with pytest.raises(ValueError, match="changed|conflict"):
        files.install(dst / "work", tar, digest)
    assert (dst / "work/trial").read_text() == "new work"
    (tree / "trial").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        files.pack(tree, tar, digest)


@pytest.mark.skipif(os.name == "nt", reason="Windows allows links to administrators only.")
def test_link_is_kept_for_inspection(tmp_path):
    from dot_bridge import replace_files as files

    (tmp_path / "link").symlink_to(tmp_path.parent)
    with pytest.raises(ValueError):
        files.inventory(tmp_path)


def test_cleanup_only_removes_the_verified_staging_file(tmp_path):
    from dot_bridge import replace_files as files

    archive = tmp_path / "copy.tar"
    archive.write_bytes(b"verified")
    files.remember_archive(archive)
    files.release_archive(archive)
    assert not archive.exists()
    files.release_archive(archive)
    archive.write_bytes(b"first")
    files.remember_archive(archive)
    archive.write_bytes(b"user edit")
    with pytest.raises(ValueError, match="staging"):
        files.release_archive(archive)
    assert archive.read_bytes() == b"user edit"


def test_repository_verification_uses_an_isolated_environment(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import replace_files as files

    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("REPLACE_TEST_SETTING", "unexpected")

    def run(argv, **kwargs):
        inherited = "REPLACE_TEST_SETTING" in kwargs["env"]
        assert not inherited
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(files.subprocess, "run", run)
    files.git_receipt(tmp_path)


def test_late_write_to_an_already_hashed_entry_never_earns_a_receipt(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    (tmp_path / "first").write_text("old")
    (tmp_path / "second").write_text("second")
    hash_file = files.hashlib.file_digest

    def observed(stream, algorithm):
        if stream.name.endswith("second"):
            (tmp_path / "first").write_text("newer")  # Another size: two writes can have one time on Windows.
        return hash_file(stream, algorithm)

    monkeypatch.setattr(files.hashlib, "file_digest", observed)
    with pytest.raises(ValueError, match="changed"):
        files.inventory(tmp_path)
