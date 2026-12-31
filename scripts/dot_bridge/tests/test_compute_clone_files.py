# SPDX-License-Identifier: 0BSD
import errno
import os
import shutil
import subprocess

import pytest

from dot_bridge import compute_clone_files as files
from dot_bridge import compute_clone_guest as guest


def inventory(root):
    return guest.inventory(root, run=lambda *args: None, privileged=True)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "old"
    work = root / "workspace"
    work.mkdir(parents=True)
    (work / "hello").write_bytes(b"first")
    (work / ".env").write_bytes(b"private fixture")
    (work / ".dot-bridge-lease").write_bytes(b"private identity fixture")
    return root


def requires_gnu_tar():
    tar = shutil.which("tar")
    if not tar or os.name != "posix" or b"GNU tar" not in subprocess.check_output([tar, "--version"]):
        pytest.skip("requires GNU tar on the lease")


def test_two_pass_stage_preserves_links_attrs_and_sparse_data(source, tmp_path):
    requires_gnu_tar()
    work = source / "workspace"
    os.link(work / "hello", work / "alias")
    (work / "link").symlink_to("hello")
    (work / "hello").chmod(0o751)
    try:
        os.setxattr(work / "hello", "user.example", b"attribute")
    except OSError:
        pytest.skip("requires user xattrs")
    with (work / "sparse").open("wb") as out:
        out.seek(8 << 20)
        out.write(b"x")
    destination = tmp_path / "stage"
    base = files.snapshot(source, inventory(source))
    archive = tmp_path / "first.tar"
    first = files.pack(source, archive, base)
    files.apply(destination, archive, first)
    assert (destination / "workspace/hello").read_bytes() == b"first"
    assert (destination / "workspace/alias").samefile(destination / "workspace/hello")
    assert (destination / "workspace/link").readlink().as_posix() == "hello"
    assert os.getxattr(destination / "workspace/hello", "user.example") == b"attribute"
    assert (destination / "workspace/sparse").stat().st_blocks * 512 < 1 << 20
    assert not (destination / "workspace/.env").exists()
    assert not (destination / "workspace/.dot-bridge-lease").exists()
    (work / "hello").write_bytes(b"second")
    (work / "link").unlink()
    after = files.snapshot(source, inventory(source))
    delta = tmp_path / "second.tar"
    change = files.pack(source, delta, after, previous=base)
    assert set(change["changed"]) == {"/workspace/hello", "/workspace/alias"}
    assert change["removed"] == ["/workspace/link"]
    files.apply(destination, delta, change, previous=base)
    assert (destination / "workspace/hello").read_bytes() == b"second"
    assert (destination / "workspace/hello").samefile(destination / "workspace/alias")
    assert not (destination / "workspace/link").is_symlink()


def test_refuse_changed_source_before_transferring(source, tmp_path):
    requires_gnu_tar()
    observed = files.snapshot(source, inventory(source))
    (source / "workspace/hello").write_bytes(b"later")
    with pytest.raises(files.Changed):
        files.pack(source, tmp_path / "copy.tar", observed)
    assert not (tmp_path / "copy.tar").exists()


def test_refuse_existing_destination_and_changed_delta_base(source, tmp_path):
    requires_gnu_tar()
    observed = files.snapshot(source, inventory(source))
    archive = tmp_path / "copy.tar"
    request = files.pack(source, archive, observed)
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "own").write_text("keep")
    with pytest.raises(files.Conflict):
        files.apply(stage, archive, request)
    assert (stage / "own").read_text() == "keep"
    stage = tmp_path / "stage2"
    files.apply(stage, archive, request)
    (stage / "workspace/hello").write_bytes(b"only here")
    second = tmp_path / "second.tar"
    delta = files.pack(source, second, observed, previous=observed)
    with pytest.raises(files.Conflict):
        files.apply(stage, second, delta, previous=observed)
    assert (stage / "workspace/hello").read_bytes() == b"only here"


def test_package_restore_pins_versions_and_checks_installed_state():
    from dot_bridge import compute_clone_packages as packages

    desired = {
        "pip": [{"name": "widget", "version": "1.2"}],
        "apt": [{"name": "thing", "version": "2"}],
        "brew": [{"name": "formula", "version": "3"}],
    }
    after = {"pip": [{"name": "widget", "version": "1.3"}], "apt": desired["apt"]}
    checks = iter([{}, after])
    commands = []
    report = packages.restore(desired, lambda: next(checks), lambda argv: commands.append(argv) or 0)
    assert ["apt-get", "-y", "install", "--", "thing=2"] in commands
    assert any("widget==1.2" in argv for argv in commands)
    assert report["equal"] == [{"manager": "apt", "name": "thing", "version": "2"}]
    assert {p["manager"] for p in report["missing"]} == {"brew", "pip"}


def test_invalid_package_reference_cannot_become_an_install_option():
    from dot_bridge import compute_clone_packages as packages

    commands = []
    report = packages.restore({"npm": [{"name": "--prefix", "version": "1"}]}, lambda: {}, commands.append)
    assert commands == [] and report["missing"]


def test_language_package_trees_are_named_and_left_to_the_installer(source):
    path = source / "usr/local/lib/python3.13/site-packages/example.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"packaged")
    seen = inventory(source)
    row = next(row for row in seen["files"] if row["path"].endswith("/example.py"))
    assert row["reason"] == "restore through the package manager"
    assert row["path"] not in files.snapshot(source, seen)


def test_delta_plan_must_match_the_previous_manifest(source, tmp_path):
    requires_gnu_tar()
    current = files.snapshot(source, inventory(source))
    archive = tmp_path / "original.tar"
    stage = tmp_path / "stage"
    files.apply(stage, archive, files.pack(source, archive, current))
    delta = tmp_path / "delta.tar"
    plan = files.pack(source, delta, current, previous=current)
    plan["removed"] = ["/workspace/hello"]
    with pytest.raises(files.Conflict):
        files.apply(stage, delta, plan, previous=current)


def test_repacking_the_same_immutable_files_reuses_the_transfer_receipt(source, tmp_path):
    requires_gnu_tar()
    observed = files.snapshot(source, inventory(source))
    with (source / "workspace/hole").open("wb") as stream:
        stream.seek(1 << 20)
        stream.write(b"x")
    observed = files.snapshot(source, inventory(source))
    one = files.pack(source, tmp_path / "one.tar", observed)
    file = source / "workspace/hello"
    before = file.stat()
    os.utime(file, ns=(before.st_atime_ns + 10**9, before.st_mtime_ns))
    two = files.pack(source, tmp_path / "two.tar", observed)
    assert one["sha256"] == two["sha256"]


def test_posix_acl_survives_staging(source, tmp_path):
    import errno
    import struct

    requires_gnu_tar()
    # Linux POSIX ACL xattr with a numeric named user and a mask.
    value = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perms, ident)
        for tag, perms, ident in [
            (1, 6, 0xFFFFFFFF),
            (2, 4, 56789),
            (4, 0, 0xFFFFFFFF),
            (16, 4, 0xFFFFFFFF),
            (32, 0, 0xFFFFFFFF),
        ]
    )
    src = source / "workspace/hello"
    try:
        os.setxattr(src, "system.posix_acl_access", value)
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.EPERM):
            pytest.skip("filesystem does not support writing POSIX ACLs")
        raise
    current = files.snapshot(source, inventory(source))
    target = tmp_path / "stage"
    archive = tmp_path / "acl.tar"
    files.apply(target, archive, files.pack(source, archive, current))
    assert os.getxattr(target / "workspace/hello", "system.posix_acl_access") == value


def test_package_commands_use_proven_formula_versions_and_snap_revisions():
    from dot_bridge import compute_clone_packages as packages

    formula = dict(name="widget@2", version="2.1")
    assert packages.install_command("brew", formula, lookup=lambda *_: "2.1") == [
        "brew",
        "install",
        "--formula",
        "widget@2",
    ]
    assert packages.install_command("brew", formula, lookup=lambda *_: "2.2") is None
    assert packages.install_command("snap", dict(name="tool", version="1", revision="8"), present=True) == [
        "snap",
        "refresh",
        "--revision",
        "8",
        "tool",
    ]


def test_new_credential_content_between_inventory_and_snapshot_stops_the_copy(source):
    selected = inventory(source)
    (source / "workspace/hello").write_bytes(b'{"refresh_token":"fixture-only"}')
    with pytest.raises(files.Changed, match="inventory"):
        files.snapshot(source, selected)


def test_three_empty_disk_images_stay_empty_through_both_passes(tmp_path):
    requires_gnu_tar()
    if not hasattr(os, "SEEK_HOLE"):
        pytest.skip("requires sparse extent reporting")
    root = tmp_path / "source"
    work = root / "workspace"
    work.mkdir(parents=True)
    size = 8_600_000_000
    names = ["/workspace/disk-" + str(index) for index in range(3)]
    for name in names:
        with (root / name[1:]).open("wb") as stream:
            stream.truncate(size)
    if any((root / name[1:]).stat().st_blocks for name in names):
        pytest.skip("filesystem allocates the full truncate")
    seen = inventory(root)
    assert [(r["bytes"], r.get("allocated_bytes")) for r in seen["files"]] == [(size, 0)] * 3
    expected = files.snapshot(root, seen)
    first = tmp_path / "base.tar"
    target = tmp_path / "stage"
    files.apply(target, first, files.pack(root, first, expected))
    assert first.stat().st_size < 1 << 20
    for name in names:
        st = (target / name[1:]).stat()
        assert st.st_size == size and st.st_blocks == 0
    with (work / "disk-1").open("r+b") as stream:
        stream.seek(size - 1)
        stream.write(b"x")
    fresh = files.snapshot(root, inventory(root))
    delta = tmp_path / "delta.tar"
    plan = files.pack(root, delta, fresh, previous=expected)
    assert plan["changed"] == [names[1]]
    files.apply(target, delta, plan, previous=expected)
    assert files.matches(target, fresh) and delta.stat().st_size < 1 << 20
    assert sum((target / name[1:]).stat().st_blocks * 512 for name in names) < 1 << 20


def test_partially_inflated_hole_fails_proof_even_when_all_bytes_are_zero(tmp_path):
    requires_gnu_tar()
    if not hasattr(os, "SEEK_DATA"):
        pytest.skip("requires sparse extent reporting")
    work = tmp_path / "workspace"
    work.mkdir()
    path = work / "disk"
    with path.open("wb") as stream:
        stream.truncate(16 << 20)
    observed = files.manifest(tmp_path, ["/workspace/disk"])
    mtime = path.stat().st_mtime_ns
    with path.open("r+b") as stream:
        stream.write(bytes(1 << 20))
    os.utime(path, ns=(mtime, mtime))
    assert not files.matches(tmp_path, observed)


def test_send_each_digest_once_and_reuse_previous_disk_after_rename(source, tmp_path):
    requires_gnu_tar()
    work = source / "workspace"
    blob = os.urandom(1 << 20)
    (work / "one").write_bytes(blob)
    (work / "two").write_bytes(blob)
    (work / "two").chmod(0o750)
    os.link(work / "two", work / "third")
    if hasattr(os, "setxattr"):
        os.setxattr(work / "one", "user.test", b"private fixture")
    stage = tmp_path / "stage"
    initial = files.snapshot(source, inventory(source))
    first = tmp_path / "first"
    plan = files.pack(source, first, initial)
    assert first.stat().st_size < len(blob) + 65536
    files.apply(stage, first, plan)
    assert files.matches(stage, initial)
    dest = stage / "workspace"
    assert not (dest / "one").samefile(dest / "two")
    assert (dest / "two").samefile(dest / "third")
    (work / "one").rename(work / "renamed")
    (work / "third").unlink()
    (work / "two").unlink()
    current = files.snapshot(source, inventory(source))
    delta = tmp_path / "delta"
    plan = files.pack(source, delta, current, previous=initial)
    assert delta.stat().st_size < 65536
    files.apply(stage, delta, plan, previous=initial)
    assert files.matches(stage, current)
    assert (dest / "renamed").read_bytes() == blob


def test_reuse_sparse_extents_and_reject_an_invalid_range(source, tmp_path):
    requires_gnu_tar()
    if not hasattr(os, "SEEK_DATA"):
        pytest.skip("requires sparse extent reporting")
    work = source / "workspace"
    data = os.urandom(1 << 18)
    for name in ("alpha", "beta"):
        with (work / name).open("wb") as stream:
            stream.seek(1 << 24)
            stream.write(data)
    with (work / "alpha").open("rb") as stream:
        try:
            first_data = os.lseek(stream.fileno(), 0, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
                raise
            pytest.skip("filesystem cannot report sparse extents")
    if first_data == 0:
        pytest.skip("filesystem reports data in the hole")
    before = files.snapshot(source, inventory(source))
    assert before["/workspace/alpha"]["checksum_format"] == "sha256-sparse-extents/1"
    archive = tmp_path / "first"
    target = tmp_path / "stage"
    plan = files.pack(source, archive, before)
    assert archive.stat().st_size < len(data) + 65536
    with pytest.raises(files.Conflict):
        files.apply(target, archive, dict(plan, reuse=[(0, 1, "/outside")]))
    assert not target.exists()
    files.apply(target, archive, plan)
    (work / "alpha").rename(work / "gamma")
    after = files.snapshot(source, inventory(source))
    delta = tmp_path / "delta"
    change = files.pack(source, delta, after, previous=before)
    assert delta.stat().st_size < 65536
    files.apply(target, delta, change, previous=before)
    assert files.matches(target, after)


def test_manifest_reads_each_linked_content_once_per_scan(source, monkeypatch):
    work = source / "workspace"
    try:
        for index in range(12):
            os.link(work / "hello", work / str(index))
    except OSError:
        pytest.skip("requires hard links")
    checks = []
    checksum = files.file_checksum

    def count(stream, info):
        checks.append(info.st_ino)
        return checksum(stream, info)

    monkeypatch.setattr(files, "file_checksum", count)
    before = files.snapshot(source, inventory(source))
    assert len(before) == 13 and len(checks) == 1
    (work / "hello").write_bytes(b"other")
    after = files.snapshot(source, inventory(source))
    assert len(checks) == 2 and after != before
    assert {row["link_group"] for row in after.values()} == {"/workspace/0"}


def test_remove_last_work_folder_without_leaving_implicit_roots(source, tmp_path):
    requires_gnu_tar()
    folder = source / "home/user/transfer"
    folder.mkdir(parents=True)
    (folder / "work").write_text("done")
    before = files.snapshot(source, inventory(source))
    first = tmp_path / "first"
    target = tmp_path / "stage"
    files.apply(target, first, files.pack(source, first, before))
    shutil.rmtree(source / "home")
    after = files.snapshot(source, inventory(source))
    delta = tmp_path / "second"
    files.apply(target, delta, files.pack(source, delta, after, previous=before), previous=before)
    assert not (target / "home").exists()
    assert files.matches(target, after)


def test_clone_carries_a_package_with_an_outside_cache_name(source, tmp_path):
    requires_gnu_tar()
    path = source / "workspace/hello"
    alias = path.with_name("alias")
    os.link(path, tmp_path / "cache")
    os.link(path, alias)
    seen = inventory(source)
    selected = files.snapshot(source, seen)
    assert "/workspace/hello" in selected
    assert seen["root_sizes"]["/workspace"]["external_links"] == 1
    archive = tmp_path / "archive"
    target = tmp_path / "stage"
    files.apply(target, archive, files.pack(source, archive, selected))
    copied = target / "workspace/hello"
    assert copied.read_bytes() == path.read_bytes()
    assert copied.samefile(target / "workspace/alias") and not copied.samefile(path)
    os.link(copied, tmp_path / "unexpected")
    with pytest.raises(files.Changed):
        files.manifest(target, selected)
