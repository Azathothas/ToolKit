# SPDX-License-Identifier: 0BSD
"""Drive both ordinary copy peers using an in-process channel."""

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


def transfer(source, target, *, manifest_update=None):
    requests, replies = queue.Queue(), queue.Queue()
    rows, manifest = copy_peer.listed(source)
    if manifest_update:
        manifest_update(manifest)

    def serve():
        try:
            files.serve(Channel(replies, requests), source, rows)
        except Exception as exc:
            replies.put(exc)

    sender = threading.Thread(target=serve)
    sender.start()
    events = []
    try:
        files.receive([Channel(requests, replies)], target, manifest, events.append)
    finally:
        requests.put(b"")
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
def test_changed_match_is_replaced_with_verified_source(tmp_path, monkeypatch, size):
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
    transfer(src, dst)
    assert edits and target.read_bytes() == data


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
