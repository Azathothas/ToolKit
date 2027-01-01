# SPDX-License-Identifier: 0BSD
"""Drive both ordinary copy peers using an in-process channel."""

import errno
import os
import queue
import stat
import threading

import pytest

from dot_bridge import copy_files as files, copy_peer


class Channel:
    def __init__(self, outgoing, incoming):
        self.send = outgoing.put
        self.incoming = incoming

    def recv(self):
        message = self.incoming.get(timeout=30)
        if isinstance(message, Exception):
            raise message
        return message


def transfer(source, target, *, manifest_update=None, streams=1):
    rows, manifest = copy_peer.listed(source)
    if manifest_update:
        manifest_update(manifest)
    sums = files.Sums([size for _, size, _ in rows])
    channels, senders = [], []

    def serve(requests, replies):
        try:
            files.serve(Channel(replies, requests), source, rows, sums)
        except Exception as exc:
            replies.put(exc)

    for _ in range(streams):
        requests, replies = queue.Queue(), queue.Queue()
        channels.append(Channel(requests, replies))
        sender = threading.Thread(target=serve, args=(requests, replies))
        sender.start()
        senders.append(sender)
    events = []
    try:
        files.receive(channels, target, manifest, events.append)
    finally:
        for channel in channels:
            channel.send(b"")
        for sender in senders:
            sender.join(30)
            assert not sender.is_alive()
    return events[-1]


def test_metadata_only_tree_keeps_verified_files(tmp_path):
    src, dst = tmp_path / "from", tmp_path / "to"
    src.mkdir()
    dst.mkdir()
    stamp = 1_700_000_000_000_000_000
    held = {}
    for name, content in (("empty", b""), ("one", b"a"), ("two", b"other"), ("large", b"abc" * files.PIECE)):
        for directory in (dst, src):
            path = directory / name
            path.write_bytes(content)
            path.chmod(0o600 if directory == dst else 0o640)
            when = stamp + 2_000_000_000 if directory == dst else stamp
            os.utime(path, ns=(when, when))
        held[name] = (dst / name).stat()
    report = transfer(src, dst)
    assert report["sent"] == 0
    for name, original in held.items():
        info = (dst / name).stat()
        assert os.path.samestat(info, original), name
        assert info.st_mtime_ns == stamp
        if os.name != "nt":
            assert stat.S_IMODE(info.st_mode) == 0o640


def test_external_destination_alias_keeps_its_permissions(tmp_path):
    src, dst = tmp_path / "from", tmp_path / "to"
    src.mkdir()
    dst.mkdir()
    source, target = src / "data", dst / "data"
    source.write_bytes(b"known")
    target.write_bytes(source.read_bytes())
    outside = tmp_path / "outside"
    os.link(target, outside)
    before = outside.stat()
    transfer(src, dst)
    assert not outside.samefile(target)
    assert files.stamp(before)[:5] == files.stamp(outside.stat())[:5]


@pytest.mark.parametrize("size", [4, 2 * files.PIECE])
def test_changed_match_keeps_the_concurrent_edit(tmp_path, monkeypatch, size):
    src, dst = tmp_path / "from", tmp_path / "to"
    src.mkdir()
    dst.mkdir()
    data = b"x" * size
    target = dst / "item"
    (src / "item").write_bytes(data)
    target.write_bytes(data)
    (src / "sibling").write_bytes(b"y")
    install = files.install_matching_metadata
    edits = []

    def change(parent, name, *args):
        if name == "item" and not edits:
            replacement = tmp_path / "edit"
            replacement.write_bytes(b"!" * size)
            replacement.replace(target)
            edits.append(True)
        return install(parent, name, *args)

    monkeypatch.setattr(files, "install_matching_metadata", change)
    with pytest.raises(OSError, match="Destination changed"):
        transfer(src, dst)
    assert edits and target.read_bytes() == b"!" * size


def test_existing_source_link_group_is_updated_together(tmp_path):
    src, dst = tmp_path / "from", tmp_path / "to"
    for folder in (src, dst):
        folder.mkdir()
        (folder / "a").write_bytes(b"linked")
        os.link(folder / "a", folder / "b")
    original = (dst / "a").stat()
    transfer(src, dst)
    assert os.path.samestat(original, (dst / "a").stat())
    assert (dst / "b").samefile(dst / "a")


def exercise_capacity(source, volume, present):
    import shutil

    source.mkdir()
    target = volume / "tree"
    data = b"abcdefgh" * (6 * 131072)
    original = source / "file"
    original.write_bytes(data)
    dest = target / "file"
    if present:
        target.mkdir()
        dest.write_bytes(data)
    else:
        # Only eight MiB are free.
        assert transfer(source, target)["sent"] == len(data)
    original_info = dest.stat()
    os.utime(dest, ns=(1_700_000_000_000_000_000,) * 2)
    assert transfer(source, target)["sent"] == 0
    assert os.path.samestat(dest.stat(), original_info)
    assert dest.stat().st_mtime_ns == original.stat().st_mtime_ns
    # One changed piece requires a whole replacement stage. Nor may a directory
    # that precedes it in the manifest appear before the decision.
    (source / "before").mkdir()
    with original.open("r+b") as stream:
        # Even a host without non-touching comparison reads can size a new length.
        stream.seek(-1 if os.name == "nt" or hasattr(os, "O_NOATIME") else 0, os.SEEK_END)
        stream.write(b"!")
    unchanged = dest.stat()
    with pytest.raises(OSError, match="bytes") as refused:
        transfer(source, target)
    assert refused.value.errno == errno.ENOSPC
    assert str((original.stat().st_size + 4095) // 4096 * 4096 + 4096) in str(refused.value)
    after = dest.stat()
    assert (after.st_mtime_ns, after.st_atime_ns, after.st_mode) == (
        unchanged.st_mtime_ns,
        unchanged.st_atime_ns,
        unchanged.st_mode,
    )
    assert list(target.iterdir()) == [dest] and dest.read_bytes() == data
    assert (source / "before").is_dir()
    # A new root on the same volume cannot fit either.
    other = volume / "new"
    with pytest.raises(OSError, match="bytes"):
        transfer(source, other)
    assert not other.exists()
    shutil.rmtree(target)
    original.unlink()
    (source / "before").rmdir()
    target.mkdir()
    for name in ("one", "two"):
        for folder in (source, target):
            path = folder / name
            path.write_bytes(b"x" * (32 << 10))
            path.chmod(0o640 if folder == source else 0o600)
    before = [(target / n).stat() for n in ("one", "two")]
    (volume / "occupied").write_bytes(bytes((8 << 20) - (64 << 10) - 4096))
    assert transfer(source, target)["sent"] == 0
    assert all(os.path.samestat((target / n).stat(), info) for n, info in zip(("one", "two"), before))


@pytest.mark.parametrize("present", [False, True])
def test_tmpfs_copy_admission(tmp_path, monkeypatch, present):
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    volume = tmp_path / "volume"
    volume.mkdir()
    size = 8 << 20
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        argv = [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--dev-bind",
            "/dev",
            "/dev",
            "--bind",
            str(tmp_path),
            str(tmp_path),
            "--size",
            str(size),
            "--tmpfs",
            str(volume),
        ]
        if subprocess.run([*argv, "true"], capture_output=True).returncode == 0:
            subprocess.run(
                [*argv, sys.executable, "-B", str(Path(__file__)), str(tmp_path), str(int(present))], check=True
            )
            return
    # Mountless hosts model only the capacity signal. The system says whether
    # there is space for the actual fixture and reports the allocated file sizes.
    if shutil.disk_usage(tmp_path).free < (32 << 20):
        pytest.skip("The fixture requires 32 MiB of real scratch space")
    from dot_bridge import copy_space

    def available(path):
        used = sum(p.stat().st_size for p in volume.rglob("*") if p.is_file())
        return copy_space.Room(max(0, size - used), None, 4096)

    monkeypatch.setattr(copy_space, "available", available)
    exercise_capacity(tmp_path / "source", volume, present)


def test_a_nearly_full_volume_takes_what_fits(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import copy_space

    source, target = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    target.mkdir()
    (source / "file").write_bytes(b"x" * 1024)
    free = SimpleNamespace(f_frsize=4096, f_bsize=4096, f_bavail=256, f_favail=1000, f_files=2000)
    monkeypatch.setattr(os, "statvfs", lambda path: free, raising=False)
    assert copy_space.available(target).bytes == 1 << 20
    assert transfer(source, target)["sent"] == 1024


def test_inode_refusal_precedes_mkdir(tmp_path, monkeypatch):
    from dot_bridge import copy_space

    source, target = tmp_path / "from", tmp_path / "to"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "one").touch()
    (source / "sub" / "two").touch()
    monkeypatch.setattr(copy_space, "available", lambda _: copy_space.Room(1 << 30, 2, 4096))
    monkeypatch.setattr(files.Directory, "mkdir", lambda *args: pytest.fail("mkdir before refusal"))
    with pytest.raises(OSError, match="inodes") as exc:
        transfer(source, target)
    assert exc.value.errno == errno.ENOSPC and "2 free inodes" in str(exc.value)
    assert not target.exists()


def test_sparse_data_and_link_are_charged_once(tmp_path, monkeypatch):
    from dot_bridge import copy_space

    source, target = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    path = source / "data"
    with path.open("wb") as f:
        if os.name == "nt" and not files.copy_windows.set_sparse(f.fileno()):
            pytest.skip("The volume does not support sparse files")
        f.write(b"x")
        f.seek(32 * files.PIECE)
        f.write(b"y")
    if os.name != "nt" and (
        not hasattr(path.stat(), "st_blocks") or path.stat().st_blocks * 512 >= path.stat().st_size
    ):
        pytest.skip("This scratch filesystem does not report sparse allocation")
    os.link(path, source / "alias")
    unit = os.statvfs(tmp_path).f_frsize if hasattr(os, "statvfs") else 4096
    monkeypatch.setattr(copy_space, "available", lambda _: copy_space.Room(3 * unit, 5, unit, True))
    transfer(source, target)
    assert (target / "alias").samefile(target / "data")
    info = (target / "data").stat()
    if os.name == "nt":
        assert info.st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE
    else:
        assert info.st_blocks * 512 <= 2 * unit


def test_only_one_replacement_stage_needs_to_fit(tmp_path, monkeypatch):
    import contextlib
    from dot_bridge import copy_space

    source, target = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b", "c"):
        (source / name).write_bytes(name.encode() * (2 * files.PIECE))
        (target / name).write_bytes(b"!" * (2 * files.PIECE))
    monkeypatch.setattr(copy_space, "available", lambda _: copy_space.Room(2 * files.PIECE + 4096, 3, 4096))
    stage = files.stage_at
    active = set()

    @contextlib.contextmanager
    def counted(parent, name, *args, **kwargs):
        assert not active
        active.add(name)
        try:
            with stage(parent, name, *args, **kwargs) as f:
                yield f
        finally:
            active.remove(name)

    monkeypatch.setattr(files, "stage_at", counted)
    report = transfer(source, target, streams=4)
    assert report["sent"] == 6 * files.PIECE
    for path in source.iterdir():
        assert path.read_bytes() == (target / path.name).read_bytes()


@pytest.mark.parametrize("legacy", [False, True])
def test_unknown_destination_capacity_preserves_transfer(tmp_path, monkeypatch, legacy):
    from dot_bridge import copy_space

    source, target = tmp_path / "from", tmp_path / "to"
    source.mkdir()
    (source / "one").write_bytes(b"ok")
    monkeypatch.setattr(copy_space, "available", lambda _: None if not legacy else pytest.fail("legacy peer probed"))
    transfer(source, target, manifest_update=lambda m: m.pop("piece_inventory") if legacy else None)
    assert (target / "one").read_bytes() == b"ok"


if __name__ == "__main__":
    import sys
    from pathlib import Path

    root = Path(sys.argv[1])
    exercise_capacity(root / "source", root / "volume", bool(int(sys.argv[2])))


def test_matching_destination_retires_its_interrupted_stage(tmp_path):
    src, dst = tmp_path / "from", tmp_path / "to"
    src.mkdir()
    dst.mkdir()
    source, target = src / "data", dst / "data"
    source.write_bytes(b"known" * files.PIECE)
    target.write_bytes(source.read_bytes())
    before = target.stat()
    with pytest.raises(InterruptedError), files.staging(target) as partial:
        partial.write(b"interrupted")
        raise InterruptedError
    assert (dst / files.staging_name("data")).is_dir()
    transfer(src, dst)
    assert os.path.samestat(before, target.stat()) and list(dst.iterdir()) == [target]


def test_all_replaced_names_release_one_old_allocation(tmp_path, monkeypatch):
    from dot_bridge import copy_space

    src, dst = tmp_path / "from", tmp_path / "to"
    src.mkdir()
    dst.mkdir()
    (dst / "a").write_bytes(b"a" * (4 * files.PIECE))
    os.link(dst / "a", dst / "b")
    for name in ("a", "b"):
        (src / name).write_bytes(name.encode() * files.PIECE)
    (src / "new").write_bytes(b"z" * (3 * files.PIECE))
    monkeypatch.setattr(copy_space, "available", lambda _: copy_space.Room(2 * files.PIECE + 4096, 20, 4096))
    transfer(src, dst, streams=2)
    assert not (dst / "a").samefile(dst / "b")
    for p in src.iterdir():
        assert p.read_bytes() == (dst / p.name).read_bytes()


def test_empty_file_still_needs_space_for_its_stage_lock(tmp_path, monkeypatch):
    from dot_bridge import copy_space

    src, dst = tmp_path / "empty", tmp_path / "new"
    src.touch()
    monkeypatch.setattr(copy_space, "available", lambda _: copy_space.Room(0, 10, 4096))
    with pytest.raises(OSError, match="4096 staging bytes"):
        transfer(src, dst)
    assert not dst.exists() and not (dst.parent / files.staging_name(dst.name)).exists()


def test_small_copy_keeps_edit_made_while_request_is_in_flight(tmp_path, monkeypatch):
    src, dst = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    (src / "file").write_bytes(b"source")
    target = dst / "file"
    target.write_bytes(b"before")
    original = Channel.recv

    def receive(channel):
        message = original(channel)
        if len(message) == files.REQUEST.size and files.REQUEST.unpack(message)[1] == files.WHOLE:
            target.write_bytes(b"edited locally")
        return message

    monkeypatch.setattr(Channel, "recv", receive)
    with pytest.raises(OSError, match="Destination changed"):
        transfer(src, dst)
    assert target.read_bytes() == b"edited locally"


def test_external_hardlink_requires_staging_room_before_mkdir(tmp_path, monkeypatch):
    from dot_bridge import copy_space

    src, dst = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    (src / "sub").mkdir()
    (src / "item").write_bytes(b"same")
    (dst / "item").write_bytes(b"same")
    outside = tmp_path / "other"
    os.link(dst / "item", outside)
    monkeypatch.setattr(copy_space, "available", lambda _: copy_space.Room(0, 10, 4096))
    with pytest.raises(OSError) as error:
        transfer(src, dst)
    assert error.value.errno == errno.ENOSPC
    assert not (dst / "sub").exists()
    assert outside.samefile(dst / "item")




@pytest.mark.parametrize("size", [files.SMALL_FILE, 2 * files.PIECE])
def test_sparse_tree_replaces_matching_dense_file(tmp_path, size):
    src, dst = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    source, target = src / "item", dst / "item"
    with source.open("wb") as stream:
        if os.name == "nt" and not files.copy_windows.set_sparse(stream.fileno()):
            pytest.skip("No sparse file support")
        stream.seek(size - 1)
        stream.write(b"x")
    target.write_bytes(source.read_bytes())
    if os.name != "nt" and not (source.stat().st_blocks * 512 < size <= target.stat().st_blocks * 512):
        pytest.skip("Fixture needs distinguishable sparse and dense allocations")
    assert transfer(src, dst)["sent"] == 0
    if os.name == "nt":
        assert target.stat().st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE
    else:
        assert target.stat().st_blocks * 512 < size
    assert target.read_bytes() == source.read_bytes()


def test_small_batch_can_split_existing_link_group(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    original = dst / "a"
    original.write_bytes(b"before")
    for name in ("a", "b", "c"):
        (src / name).write_bytes(name.encode())
        if name != "a":
            os.link(original, dst / name)
    transfer(src, dst)
    for name in ("a", "b", "c"):
        assert (dst / name).read_bytes() == name.encode()
