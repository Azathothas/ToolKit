# SPDX-License-Identifier: 0BSD
"""A lease with its own login service under a previously unrecognized home folder."""

import json
import os
from pathlib import Path
import socket
import pytest

from dot_bridge import compute_clone_guest as guest, compute_clone_files as files

HOME_DIR = "/home/user"
STATE = HOME_DIR + "/.local/state/door"


def put(root, path, data):
    file = root / path.lstrip("/")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(data if isinstance(data, bytes) else data.encode())
    return file


def proc_link(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(value, path)
    except OSError:
        pytest.skip("fixture requires symbolic links")


@pytest.fixture
def lease(tmp_path):
    # All process and network data belongs to this fixture, including the socket inode.
    root = tmp_path / "disk"
    put(root, "/etc/passwd", "user:x:1000:1000::/home/user:/bin/sh\n")
    put(root, STATE + "/sshd_config", f'HostKey "{STATE}/signing material"\nAuthorizedKeysFile {STATE}/allow\n')
    key = "-----BEGIN " + "PRIVATE KEY-----\nfixture-only\n-----END PRIVATE KEY-----\n"
    put(root, STATE + "/signing material", key)
    put(root, "/workspace/backup", key)
    put(root, STATE + "/allow", "fixture-only")
    put(root, STATE + "/host_key", key)
    put(root, STATE + "/authorized_keys", "fixture-only")
    put(root, STATE + "/port.json", '{"port":2323}')
    put(root, STATE + "/listener.pid", "41")
    put(root, STATE + "/listener.lock", "")
    put(root, STATE + "/opaque", "fixture-only")
    put(root, STATE + "/argument", "fixture-only")
    put(root, "/workspace/private-relay", '{"name":"fixture-only","connect_token":"fixture-only","expires":90}')
    put(root, "/workspace/unknown-node", '{"PrivateNodeKey":"fixture-only","NodeID":"fixture-only"}')
    put(root, "/workspace/uv.lock", "version = 1")
    put(root, "/workspace/note", "work")
    put(root, HOME_DIR + "/.dot_bridge/env/leases.json", "{}")
    put(root, "/proc/net/tcp", "header\n0: 0100007F:0913 0:0 0A 0 0 0 1000 0 987\n")
    proc_link(root / "proc/41/exe", "/usr/sbin/sshd")
    proc_link(root / "proc/41/fd/5", "socket:[987]")
    proc_link(root / "proc/41/fd/6", STATE + "/opaque")
    put(
        root,
        "/proc/41/cmdline",
        ("sshd\0-f\0" + STATE + "/sshd_config\0--extra=" + STATE + "/argument\0--comment=fixture-only\0").encode(),
    )
    # An unrelated server with another executable also owns listening state.
    proc_link(root / "proc/42/exe", "/usr/bin/unlisted")
    proc_link(root / "proc/42/fd/3", "socket:[987]")
    proc_link(root / "proc/42/fd/4", STATE + "/unknown-open")
    put(root, STATE + "/unknown-open", "fixture-only")
    put(root, "/proc/42/cmdline", b"unlisted\0")
    # A regular program reading user work does not make it machine identity.
    proc_link(root / "proc/43/exe", "/bin/cat")
    proc_link(root / "proc/43/fd/0", "/workspace/note")
    put(root, "/proc/43/cmdline", b"cat\0/workspace/note\0")
    return root


@pytest.mark.parametrize("opt_in", [False, True])
def test_listener_state_is_named_but_never_selected(lease, opt_in):
    data = guest.inventory(lease, run=lambda *_: None, privileged=True, with_secrets=opt_in)
    rows = {row["path"]: row["reason"] for row in data["files"] if row["kind"] != "directory"}
    paths = [
        STATE + "/" + name
        for name in (
            "sshd_config",
            "signing material",
            "allow",
            "host_key",
            "authorized_keys",
            "port.json",
            "listener.pid",
            "listener.lock",
            "opaque",
            "argument",
            "unknown-open",
        )
    ]
    paths += [
        "/workspace/backup",
        "/workspace/private-relay",
        "/workspace/unknown-node",
        HOME_DIR + "/.dot_bridge/env/leases.json",
    ]
    assert [(p, rows.get(p)) for p in paths if rows.get(p) != guest.IDENTITY_REASON] == []
    selected = files.snapshot(lease, data)
    assert not set(paths).intersection(selected)
    assert {"/workspace/uv.lock", "/workspace/note"} <= selected.keys()
    assert "fixture-only" not in json.dumps(data)


def test_socket_is_named_as_runtime_state(tmp_path):
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix sockets unavailable")
    # Create the socket with a short relative address even under a long pytest path.
    root = tmp_path
    path = root / "workspace"
    path.mkdir()
    previous = Path.cwd()
    try:
        os.chdir(path)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind("door")
            result = guest.inventory(root, run=lambda *_: None)
    finally:
        os.chdir(previous)
    (row,) = result["files"]
    assert row["reason"] == guest.IDENTITY_REASON


def test_public_host_pin_matches_a_private_container_with_another_name(tmp_path):
    import base64
    import hashlib

    def field(data):
        return len(data).to_bytes(4, "big") + data

    public = field(b"ssh-ed25519") + field(bytes(range(32)))
    container = (
        b"openssh-key-v1\0"
        + field(b"none")
        + field(b"none")
        + field(b"")
        + b"\0\0\0\1"
        + field(public)
        + field(b"fixture")
    )
    put(
        tmp_path,
        "/workspace/renamed",
        b"-----BEGIN "
        + b"OPENSSH PRIVATE KEY-----\n"
        + base64.b64encode(container)
        + b"\n-----END OPENSSH PRIVATE KEY-----\n",
    )
    pin = "SHA256:" + base64.b64encode(hashlib.sha256(public).digest()).decode().rstrip("=")
    report = guest.inventory(tmp_path, run=lambda *_: None, privileged=True, with_secrets=True, host_pins=[pin])
    assert report["files"][0]["reason"] == guest.IDENTITY_REASON
    assert pin not in json.dumps(report)


def test_podnet_runtime_directory_is_excluded_under_its_own_name(lease):
    private = HOME_DIR + "/.local/state/unrelated"
    put(lease, private + "/run/live", "fixture-only")
    proc_link(lease / "proc/44/exe", "/usr/bin/podnet")
    (lease / "proc/44/fd").mkdir()
    put(lease, "/proc/44/cmdline", b"podnet\0relay\0node\0fixture-only\0")
    put(lease, "/proc/44/environ", ("PODNET_STATE_DIR=" + private + "\0").encode())
    report = guest.inventory(lease, run=lambda *_: None, with_secrets=True)
    assert (
        next(row["reason"] for row in report["files"] if row["path"] == private + "/run/live") == guest.IDENTITY_REASON
    )
    assert "fixture-only" not in json.dumps(report)


@pytest.mark.parametrize("path", ["/workspace/note", "/home/user/.env"])
def test_reject_new_node_identity_between_inventory_and_snapshot(lease, path):
    file = put(lease, path, "ordinary")
    seen = guest.inventory(lease, run=lambda *_: None, privileged=True, with_secrets=True)
    assert path in files.snapshot(lease, seen)
    file.write_text('{"PrivateNodeKey":"fixture-only","NodeID":"fixture-only"}')
    with pytest.raises(files.Changed):
        files.snapshot(lease, seen)


def test_attached_login_options_protect_relocated_state(lease):
    put(lease, STATE + "/custom", f"HostKey {STATE}/private\nAuthorizedKeysFile {STATE}/entries\n")
    for name in ("private", "entries", "other"):
        put(lease, STATE + "/" + name, "fixture-only")
    put(lease, "/proc/41/cmdline", ("sshd\0-f" + STATE + "/custom\0-h" + STATE + "/other\0").encode())
    seen = guest.inventory(lease, run=lambda *_: None, privileged=True, with_secrets=True)
    rows = {r["path"]: r["reason"] for r in seen["files"]}
    for name in ("private", "entries", "other", "custom"):
        assert rows[STATE + "/" + name] == guest.IDENTITY_REASON
