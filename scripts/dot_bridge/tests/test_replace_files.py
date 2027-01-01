import os
import sys

import pytest
from linked_venv import linked_venv
from guest_files import guest_files  # noqa: F401
from dot_bridge.replace_files import publish as guest_publish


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
def test_links_arrive_as_they_are(tmp_path):
    """Seen live: a local git clone makes hard links, and npm and Python environments make symbolic ones."""
    import os
    from dot_bridge import replace_files as files

    src, dst = tmp_path / "source", tmp_path / "dest"
    tree = src / "work"
    (tree / "bin").mkdir(parents=True)
    dst.mkdir()
    (tree / "one").write_bytes(b"shared")
    os.link(tree / "one", tree / "two")
    texts = {"bin/python": "/usr/bin/python3", "up": "../../outside", "gone": "no such file", "folder": "bin"}
    for name, target in texts.items():
        (tree / name).symlink_to(target)
    digest = files.inventory(src)["work"]
    tar = tmp_path / "copy.tar"
    files.pack(tree, tar, digest)
    files.install(dst / "work", tar, digest)
    assert files.inventory(dst) == {"work": digest}
    assert {name: os.readlink(dst / "work" / name) for name in texts} == texts
    assert (dst / "work/one").read_bytes() == (dst / "work/two").read_bytes() == b"shared"
    assert (dst / "work/bin").stat().st_mtime == (tree / "bin").stat().st_mtime
    (dst / "work/up").unlink()
    (dst / "work/up").symlink_to("../../elsewhere")
    assert files.inventory(dst) != {"work": digest}


@pytest.mark.skipif(os.name == "nt", reason="Runs on a Linux lease.")
def test_a_special_file_is_refused_by_its_name(tmp_path, capsys, monkeypatch):
    import json
    import os
    from types import SimpleNamespace
    from dot_bridge import compute_replace_work as work, replace_files as files
    from dot_bridge.errors import BridgeError

    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(files.Unmovable) as caught:
        files.inventory(tmp_path)
    assert caught.value.path == str(tmp_path / "pipe")
    said = json.dumps({"path": "/workspace/pipe", "why": caught.value.why})
    monkeypatch.setattr(work, "recorded_disk", lambda *a: ({}, {"workspace": "d"}))
    monkeypatch.setattr(work.compute_fleet_look, "on_machine", lambda *a: {"exit_code": 43, "stdout": said})
    with pytest.raises(BridgeError, match="/workspace/pipe on old is a socket, a pipe"):
        work.remote(SimpleNamespace(), {"id": "op", "handle": "old"}, "old", "inventory")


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


def test_the_state_of_the_bridge_is_no_part_of_the_work(tmp_path, monkeypatch):
    """Seen live: .dot-bridge-setup.json differs between two configurations, so each plain lease ended in a conflict."""
    from dot_bridge import replace_files as files

    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "id").write_text("disk")
    for name in files.OWN:
        (root / name).write_text("disk" if name == ".dot-bridge-lease" else "of one machine")
    (root / "work").write_text("mine")
    places = {"/workspace": root, "/etc/machine-id": tmp_path / "id"}
    real = files.Path

    class Proc:
        def read_bytes(self):
            return b"1 2 0:1 / / rw"

    monkeypatch.setattr(files, "Path", lambda p: Proc() if p == "/proc/self/mountinfo" else places.get(p) or real(p))
    monkeypatch.setattr(files.os, "listxattr", lambda *a, **k: [], raising=False)
    for kind in ("workspace", "machine_id"):
        assert set(files.main("inventory", "a" * 24, kind, "disk")) == {"work"}


@pytest.mark.skipif(os.name == "nt", reason="Linux renameat2 publication")
@pytest.mark.parametrize("interrupt", [True, False])
def test_previous_tree_keeps_its_name_until_verified_exchange(tmp_path, monkeypatch, interrupt):
    from dot_bridge import replace_files as files

    src, target = tmp_path / "src", tmp_path / "work"
    for path, content in ((src, "new"), (target, "old")):
        path.mkdir()
        (path / "file").write_text(content)
    archive = tmp_path / "transfer.tar"
    before, after = files.digest(target), files.digest(src)
    files.pack(src, archive, after)
    publish = files.publish

    def exchange(tree, dest, *args):
        assert (dest / "file").read_text() == "old"
        assert files.digest(tree) == after
        if interrupt:
            raise InterruptedError()
        publish(tree, dest, *args)
        assert (tree / "file").read_text() == "old"

    monkeypatch.setattr(files, "publish", exchange)
    if interrupt:
        with pytest.raises(InterruptedError):
            files.install(target, archive, after, before)
        assert files.digest(target) == before
    else:
        files.install(target, archive, after, before)
        assert files.digest(target) == after


def test_change_while_packing_retries_without_publishing_archive(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    source = tmp_path / "note"
    source.write_text("original")
    archive = tmp_path / "workspace.tar"
    expected = files.digest(source)
    add = files.Archive.add

    def edited(tar, path, *args, **kw):
        source.write_text("saved during copy")
        return add(tar, path, *args, **kw)

    monkeypatch.setattr(files.Archive, "add", edited)
    with pytest.raises(files.Changed):
        files.pack(source, archive, expected)
    assert not archive.exists()


@pytest.mark.skipif(os.name == "nt", reason="Linux ACL and xattr interfaces")
def test_privileged_copy_preserves_numeric_owners_acls_and_binary_attributes(tmp_path, monkeypatch):
    import struct
    from dot_bridge import replace_files as files

    monkeypatch.delenv("SUDO_UID", raising=False)
    source = tmp_path / "source"
    source.mkdir()
    note = source / "note"
    note.write_bytes(b"work")
    # Linux POSIX ACL version 2, with a named numeric user in addition to the mode entries.
    acl = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perm, uid)
        for tag, perm, uid in (
            (1, 6, 0xFFFFFFFF),
            (2, 4, 34567),
            (4, 4, 0xFFFFFFFF),
            (16, 4, 0xFFFFFFFF),
            (32, 0, 0xFFFFFFFF),
        )
    )
    if os.getuid() == 0:
        os.chown(note, 12345, 23456)
    os.setxattr(note, "system.posix_acl_access", acl)
    os.setxattr(source, "user.example", b"\xff\x00")
    assert files.survey(source)["count"] == 1
    monkeypatch.setattr(files, "privileged", lambda: True, raising=False)
    assert files.survey(source)["count"] == 0
    archive = tmp_path / "transfer.tar"
    restored = tmp_path / "restored"
    expected = files.digest(source)
    files.pack(source, archive, expected)
    owners = []
    chown = os.chown

    def record(path, uid, gid, **kw):
        owners.append((os.path.basename(path), uid, gid))
        chown(path, uid, gid, **kw)

    monkeypatch.setattr(files.os, "chown", record)
    files.install(restored, archive, expected)
    info = note.lstat()
    assert owners == [
        ("receipt", os.getuid(), -1),
        ("note", info.st_uid, info.st_gid),
        ("tree", source.stat().st_uid, source.stat().st_gid),
    ]
    recovered = (restored / "note").lstat()
    assert (recovered.st_uid, recovered.st_gid) == (info.st_uid, info.st_gid)
    assert os.getxattr(restored / "note", "system.posix_acl_access") == acl
    assert os.getxattr(restored, "user.example") == b"\xff\x00"
    os.setxattr(note, "user.edit", b"same contents")
    assert files.digest(source) != expected


@pytest.mark.skipif(os.name == "nt", reason="Guest workspace metadata is POSIX.")
def test_move_notice_survives_retry_and_preserves_an_occupied_name(tmp_path):
    from dot_bridge import replace_files as files

    target = tmp_path / "MOVED-TO-THE-NEW-MACHINE.txt"
    dest = "env-" + "a" * 32
    digest = files.move_notice(tmp_path, dest)
    assert dest in target.read_text()
    assert files.move_notice(tmp_path, dest) == digest == files.digest(target)
    target.write_text("personal note")
    with pytest.raises(ValueError):
        files.move_notice(tmp_path, dest)
    assert target.read_text() == "personal note"


@pytest.mark.parametrize("number", [None, 38, 95, 18, 28], ids=["missing", "ENOSYS", "EOPNOTSUPP", "EXDEV", "ENOSPC"])
def test_publication_refusal_keeps_both_public_entries(tmp_path, monkeypatch, number):
    import errno
    from types import SimpleNamespace
    from dot_bridge import replace_files as files

    incoming, target = tmp_path / "incoming", tmp_path / "work"
    incoming.write_bytes(b"new")
    target.write_bytes(b"previous")

    def refused(*args):
        files.ctypes.set_errno(number)
        return -1

    library = SimpleNamespace() if number is None else SimpleNamespace(renameat2=refused)
    monkeypatch.setattr(files.ctypes, "CDLL", lambda *a, **kw: library)
    with pytest.raises(files.PublishRefused) as caught:
        # The Windows guest fixture replaces files.publish with os.rename for transfer tests.
        guest_publish(incoming, target, exchange=True)
    assert caught.value.errno == (errno.ENOSYS if number is None else number)
    assert incoming.read_bytes() == b"new" and target.read_bytes() == b"previous"


def test_retention_finding_names_nested_changes_and_deletions(tmp_path):
    from dot_bridge import replace_files as files

    root = tmp_path / "workspace"
    (root / "project").mkdir(parents=True)
    for leaf in ("kept", "edited", "deleted"):
        (root / "project" / leaf).write_bytes(b"first")
    manifest = tmp_path / "baseline"
    assert files.save_baseline(root, manifest) == files.inventory(root)
    (root / "project" / "edited").write_bytes(b"new")
    (root / "project" / "deleted").unlink()
    assert files.changed_paths(root, manifest, ["project"]) == ["project/deleted", "project/edited"]


@pytest.mark.skipif(os.name == "nt", reason="Linux exchange operation")
def test_keep_winner_edit_that_arrives_inside_publication(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    src, target, archive = (tmp_path / n for n in ("source", "work", "copy.tar"))
    src.write_text("new source")
    target.write_text("previous")
    before, expected = files.digest(target), files.digest(src)
    files.pack(src, archive, expected)
    publish = files.publish

    def edit_then_exchange(tree, dest, exchange):
        if dest.read_text() == "previous":
            dest.write_text("independent save")
        publish(tree, dest, exchange)

    monkeypatch.setattr(files, "publish", edit_then_exchange)
    with pytest.raises(ValueError, match="kept"):
        files.install(target, archive, expected, before)
    assert target.read_text() == "independent save"
    assert src.read_text() == "new source"
    with pytest.raises(files.DisplacedChanged):
        files.install(target, archive, expected, before)
    assert target.read_text() == "independent save"


@pytest.mark.skipif(os.name == "nt", reason="Linux exchange operation")
def test_resume_partial_cleanup_of_a_verified_displaced_directory(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    target, src, archive = (tmp_path / n for n in ("target", "source", "archive.tar"))
    target.mkdir()
    for name in ("one", "two"):
        (target / name).write_text(name)
    src.write_text("new file")
    before, expected = files.digest(target), files.digest(src)
    files.pack(src, archive, expected)
    rmtree = files.shutil.rmtree

    def interrupt(folder, *args, **kwargs):
        for partial in files.Path(folder).rglob("one"):
            partial.unlink()
            raise KeyboardInterrupt
        return rmtree(folder, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(files.shutil, "rmtree", interrupt)
        with pytest.raises(KeyboardInterrupt):
            files.install(target, archive, expected, before)
    files.install(target, archive, expected, before)
    assert target.read_text() == "new file"
    assert not list(tmp_path.glob("dot-bridge-incoming-*"))


@pytest.mark.skipif(os.name == "nt", reason="Linux exchange operation")
def test_same_public_bytes_do_not_authorize_deleting_displaced_work(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    src, target, archive = (tmp_path / n for n in ("source", "work", "copy.tar"))
    src.write_text("incoming")
    target.write_text("before")
    previous, expected = files.digest(target), files.digest(src)
    files.pack(src, archive, expected)
    publish = files.publish

    def writes_on_both_inodes(tree, dest, exchange):
        dest.write_text("winner save")
        publish(tree, dest, exchange)
        dest.write_text("before")

    monkeypatch.setattr(files, "publish", writes_on_both_inodes)
    with pytest.raises(files.DisplacedChanged) as conflict:
        files.install(target, archive, expected, previous)
    assert conflict.value.path.read_text() == "winner save"
    assert target.read_text() == "before"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Guest open file descriptions")
def test_late_open_descriptor_keeps_its_public_name(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    src, target, archive = (tmp_path / n for n in ("source", "work", "copy.tar"))
    src.write_text("new")
    target.write_text("old")
    previous, expected = files.digest(target), files.digest(src)
    files.pack(src, archive, expected)
    publish = files.publish
    opened = []

    def open_during_exchange(tree, dest, exchange):
        if not opened:
            opened.append(dest.open("ab"))
        publish(tree, dest, exchange)

    monkeypatch.setattr(files, "publish", open_during_exchange)
    try:
        try:
            files.install(target, archive, expected, previous)
        except files.DisplacedChanged:
            pass
        opened[0].write(b" late write")
    finally:
        for stream in opened:
            stream.close()
    assert target.read_text() == "old late write" and src.read_text() == "new"


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or sys.version_info < (3, 13), reason="Untracked Linux mapping"
)
def test_mapped_writer_keeps_its_name_after_closing_the_descriptor(tmp_path, monkeypatch):
    import mmap
    from dot_bridge import replace_files as files

    src, target, archive = (tmp_path / n for n in ("source", "work\nentry", "copy.tar"))
    src.write_bytes(b"new")
    target.write_bytes(b"old")
    previous, expected = files.digest(target), files.digest(src)
    files.pack(src, archive, expected)
    publish = files.publish
    mappings = []

    def map_then_exchange(tree, dest, exchange):
        if not mappings:
            with dest.open("r+b") as stream:
                mappings.append(mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE, trackfd=False))
        publish(tree, dest, exchange)

    monkeypatch.setattr(files, "publish", map_then_exchange)
    try:
        try:
            files.install(target, archive, expected, previous)
        except files.DisplacedChanged:
            pass
        mappings[0][:] = b"map"
    finally:
        for mapping in mappings:
            mapping.close()
    assert target.read_bytes() == b"map" and src.read_bytes() == b"new"


@pytest.mark.skipif(sys.platform != "linux", reason="The replacement filesystem is Linux")
def test_replacement_preserves_sparse_allocation_links_and_nanosecond_times(tmp_path):
    from dot_bridge import replace_files as files

    tree = tmp_path / "original"
    tree.mkdir()
    sparse = tree / "disk"
    with sparse.open("wb") as output:
        output.write(b"begin")
        output.seek(16 << 20)
        output.write(b"end")
    os.link(sparse, tree / "alias")
    (tree / "link").symlink_to("disk")
    when = 1700000000123456789
    os.utime(sparse, ns=(when, when))
    os.utime(tree / "link", ns=(when, when), follow_symlinks=False)
    os.utime(tree, ns=(when, when))
    archive = tmp_path / "entry.tar"
    restored = tmp_path / "restored"
    expected = files.digest(tree)
    files.pack(tree, archive, expected)
    files.install(restored, archive, expected)
    assert archive.stat().st_size < 128 << 10
    disk = restored / "disk"
    assert disk.stat().st_blocks == sparse.stat().st_blocks
    assert disk.samefile(restored / "alias")
    assert disk.stat().st_mtime_ns == restored.stat().st_mtime_ns == (restored / "link").lstat().st_mtime_ns == when
    assert disk.read_bytes() == sparse.read_bytes()


def test_machine_state_inside_a_tree_cannot_travel_in_a_replacement_archive(tmp_path):
    from dot_bridge import replace_files as files

    root = tmp_path / "work"
    state = root / ".ssh" / "authorized_keys"
    state.parent.mkdir(parents=True)
    state.write_bytes(b"fixture")
    archive = tmp_path / "transfer.tar"
    with pytest.raises(files.Unmovable, match="machine state"):
        files.pack(root, archive, files.digest(root))
    assert not archive.exists()


@pytest.mark.skipif(os.name == "nt", reason="Linux guest inode and hard-link accounting")
def test_survey_names_a_hard_link_outside_the_workspace_entry(tmp_path):
    from dot_bridge import replace_files as files

    root = tmp_path / "workspace"
    (root / "work").mkdir(parents=True)
    source = root / "work" / "file"
    source.write_text("data")
    os.link(source, tmp_path / "outside")
    os.link(source, source.with_name("second"))
    findings = files.survey(root)
    assert not findings["entries"] and findings["external_links"] == 1
    assert findings["size"] == 4 and findings["largest"] == ("work", 4)
    archive = tmp_path / "copy.tar"
    digest = files.digest(root / "work")
    files.pack(root / "work", archive, digest)
    target = tmp_path / "winner"
    files.install(target, archive, digest)
    assert (target / "file").samefile(target / "second")
    assert not (target / "file").samefile(source)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux workspace publication")
def test_replacement_copies_a_cache_linked_environment(tmp_path):
    from dot_bridge import replace_files as files

    root = tmp_path / "workspace"
    source = root / "project"
    source.mkdir(parents=True)
    linked_venv(source)
    found = files.survey(root)
    assert found["external_links"] and not found["entries"]
    archive = tmp_path / "copy.tar"
    target = tmp_path / "winner"
    digest = files.digest(source)
    files.pack(source, archive, digest)
    files.install(target, archive, digest)

    def contents(tree):
        return {p.relative_to(tree): p.read_bytes() for p in tree.rglob("*") if not p.is_symlink() and p.is_file()}

    original = contents(source)
    assert contents(target) == original
    assert found["size"] == sum(map(len, original.values()))
    print("Verified", len(original), "files and", found["size"], "bytes")


@pytest.mark.skipif(os.name == "nt", reason="Linux guest inode and hard-link accounting")
def test_recopied_entry_verifies_links_and_modification_times(tmp_path):
    from dot_bridge import replace_files as files

    path = tmp_path / "file"
    path.write_bytes(b"version")
    alias = tmp_path / "alias"
    os.link(path, alias)
    before = files.digest(tmp_path)
    original = path.stat()
    alias.unlink()
    alias.write_bytes(path.read_bytes())
    os.utime(alias, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert files.digest(tmp_path) != before
    before = files.digest(tmp_path)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns - 1000000000))
    assert files.digest(tmp_path) != before


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux guest access timestamps")
def test_workspace_transfer_preserves_file_and_directory_access_times(tmp_path):
    from dot_bridge import replace_files as files

    source = tmp_path / "work"
    source.mkdir()
    path = source / "input"
    path.write_bytes(b"input")
    accessed = 1600000000123456789
    modified = 1700000000987654321
    for entry in (path, source):
        os.utime(entry, ns=(accessed, modified))

    expected = files.digest(source)
    archive = tmp_path / "work.tar"
    files.pack(source, archive, expected)
    target = tmp_path / "winner"
    files.install(target, archive, expected)
    assert files.digest(target) == expected
    for entry in (target / "input", target):
        assert entry.stat().st_atime_ns == accessed
        assert entry.stat().st_mtime_ns == modified


def test_regular_file_times_without_nofollow_utime(tmp_path, monkeypatch):
    from dot_bridge import replace_files as files

    source = tmp_path / "input"
    source.write_bytes(b"work")
    os.utime(source, ns=(1600000000000000000, 1600000000000000000))
    digest = files.digest(source)
    archive = tmp_path / "work.tar"
    files.pack(source, archive, digest)
    utime = os.utime

    def limited(path, *args, **kwargs):
        if not kwargs.get("follow_symlinks", True):
            raise NotImplementedError
        return utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", limited)
    copied = tmp_path / "copied"
    files.install(copied, archive, digest)
    assert copied.stat().st_mtime_ns == source.stat().st_mtime_ns


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inode flags")
@pytest.mark.parametrize("directory", [True, False])
def test_nodump_flag_is_named_before_copy(tmp_path, directory):
    import array
    import fcntl
    from dot_bridge import replace_files as files

    path = tmp_path / "keep"
    if directory:
        path.mkdir()
    else:
        path.write_bytes(b"data")
    fd = os.open(path, os.O_RDONLY)
    try:
        flags = array.array("I", [0])
        fcntl.ioctl(fd, 0x80086601, flags)
        flags[0] |= 0x40
        fcntl.ioctl(fd, 0x40086602, flags)
    finally:
        os.close(fd)
    (entry,) = files.survey(tmp_path)["entries"]
    assert entry["path"] == str(path) and "chattr" in entry["why"]
    with pytest.raises(files.Unmovable, match="chattr"):
        files.digest(path)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux filesystem encryption policy")
def test_encrypted_inode_cannot_enter_a_plain_archive(tmp_path, monkeypatch):
    import fcntl
    from dot_bridge import replace_files as files

    path = tmp_path / "data"
    path.write_bytes(b"contents")
    # A mounted fscrypt tree with its key loaded exposes ordinary readable bytes.
    monkeypatch.setattr(fcntl, "ioctl", lambda *args: (0x800).to_bytes(4, sys.byteorder))
    with pytest.raises(files.Unmovable, match="0x800"):
        files.digest(path)
    assert files.survey(tmp_path)["entries"][0]["kinds"] == ["flags"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX workspace hard links")
def test_cross_entry_hard_links_are_reported_within_the_workspace(tmp_path):
    from dot_bridge import compute_replace, replace_files

    first = tmp_path / "first"
    first.write_bytes(b"shared")
    os.link(first, tmp_path / "second")
    count = replace_files.survey(tmp_path)["external_links"]
    assert count == 2
    machine = dict(
        source_name="old",
        source="source",
        stage="complete",
        detail="",
        state="replaced",
        external_links=count,
        candidates=[],
    )
    message = compute_replace.display({"machines": [machine]})
    assert "top-level /workspace entry" in message
    assert "outside /workspace" not in message
