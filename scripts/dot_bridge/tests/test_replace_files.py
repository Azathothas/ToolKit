import pytest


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


def test_link_is_kept_for_inspection(tmp_path):
    from dot_bridge import replace_files as files

    (tmp_path / "link").symlink_to(tmp_path.parent)
    with pytest.raises(ValueError):
        files.inventory(tmp_path)
