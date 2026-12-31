# SPDX-License-Identifier: 0BSD
import json
import os
import pytest
from dot_bridge import compute_clone_guest as guest


def scan(root, allow=False):
    return guest.inventory(root, run=lambda *args: None, with_secrets=allow)


def test_identity_overrides_opt_in_and_only_paths_leave_source(tmp_path):
    for name in [
        "etc/ssh/ssh_host_test_key",
        "home/user/.dtn/state",
        "workspace/.dot-bridge-lease",
        "etc/netplan/01.yaml",
        "var/lib/tailscale/tailscaled.state",
        "home/user/.env",
    ]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"do not show")
    for allow in (False, True):
        result = scan(tmp_path, allow)
        files = {r["path"]: r for r in result["files"] if r["kind"] != "directory"}
        assert result["secret_files"] == 1
        assert files.pop("/home/user/.env")["reason"] == ("secret included by request" if allow else "secret excluded")
        assert set(r["reason"] for r in files.values()) == {"machine identity excluded"}
        assert "do not show" not in json.dumps(result)


def test_alias_of_host_key_is_still_identity(tmp_path):
    path = tmp_path / "etc/ssh/ssh_host_test_key"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"example")
    alias = tmp_path / "workspace/ordinary"
    alias.parent.mkdir()
    try:
        os.link(path, alias)
    except OSError:
        pytest.skip("requires hard links")
    for allow in (False, True):
        row = next(r for r in scan(tmp_path, allow)["files"] if r["path"] == "/workspace/ordinary")
        assert row["reason"] == "machine identity excluded"


def test_protected_link_excludes_target_and_other_names(tmp_path):
    work = tmp_path / "workspace"
    work.mkdir()
    target = work / "ordinary"
    target.write_bytes(b"fixture")
    ssh = tmp_path / "etc/ssh"
    ssh.mkdir(parents=True)
    try:
        (ssh / "ssh_host_test_key").symlink_to(target)
        os.link(target, work / "also-ordinary")
    except OSError:
        pytest.skip("requires symlinks and hard links")
    for allow in (False, True):
        result = scan(tmp_path, allow)
        assert all(row["reason"] == guest.IDENTITY_REASON for row in result["files"] if row["kind"] != "directory")


def test_recognize_sign_ins_and_private_key_headers_under_ordinary_names(tmp_path):
    directory = tmp_path / "workspace"
    directory.mkdir()
    (directory / "session.data").write_bytes(b'{"access_token":"fixture-only"}')
    (directory / "old-backup").write_bytes(b"-----BEGIN " + b"OPENSSH PRIVATE KEY-----\nfixture-only\n")
    (directory / "code.py").write_bytes(b'example = {"access_token":"fixture-only"}')
    for allow in (False, True):
        result = scan(tmp_path, allow)
        selected = {row["path"]: row["reason"] for row in result["files"]}
        assert result["secret_files"] == 2
        assert (
            selected["/workspace/session.data"]
            == selected["/workspace/old-backup"]
            == ("secret included by request" if allow else "secret excluded")
        )
        assert selected["/workspace/code.py"] == "present on source"
        assert "fixture-only" not in json.dumps(result)


@pytest.mark.parametrize("allow", [False, True])
def test_offline_relay_state_and_sign_in_trees(tmp_path, allow):
    state = [
        ".pod-link/name",
        ".podnet-bin/tool",
        ".local/state/podnet/node",
        ".local/state/leasekit/current",
        ".local/bin/pod-link",
        ".local/bin/pod-copy",
        ".local/bin/podnet",
    ]
    credentials = [
        ".codex/session",
        ".config/gh/other",
        ".claude/.credentials.json",
        ".git-credentials",
        ".docker/config.json",
        ".netrc",
    ]
    for name in state + credentials + ["transfer/work"]:
        path = tmp_path / "home/user" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture-only")
    seen = scan(tmp_path, allow)
    rows = {r["path"].removeprefix("/home/user/"): r["reason"] for r in seen["files"]}
    assert {rows[n] for n in state} == {guest.IDENTITY_REASON}
    assert {rows[n] for n in credentials} == {"secret included by request" if allow else "secret excluded"}
    assert seen["secret_files"] == len(credentials)
    assert rows["transfer/work"] == "present on source"
    assert "fixture-only" not in json.dumps(seen)


@pytest.mark.parametrize("allow", [False, True])
def test_previous_home_transfer_artifacts_do_not_bypass_selection(tmp_path, allow):
    from dot_bridge import compute_clone_files as files, compute_clone_proof as proof

    folder = tmp_path / "home/user/xfer"
    folder.mkdir(parents=True)
    for name in ("home.tar.zst", "processes.txt", "pack.log", "notes"):
        (folder / name).write_text("fixture-only")
    try:
        os.link(folder / "home.tar.zst", folder.parent / "ordinary")
    except OSError:
        pytest.skip("requires hard links")
    seen = guest.inventory(tmp_path, run=lambda *_: None, privileged=True, with_secrets=allow)
    selected = files.snapshot(tmp_path, seen)
    assert "/home/user/xfer/notes" in selected
    report = proof.compare(seen, selected, selected, selected, seen)
    assert {
        r["path"]
        for r in report["intentional"]
        if r["reason"] == "private transfer artifact excluded" and r["bytes"] == 12
    } == {
        "/home/user/xfer/home.tar.zst",
        "/home/user/xfer/processes.txt",
        "/home/user/xfer/pack.log",
        "/home/user/ordinary",
    }
    assert "fixture-only" not in json.dumps(report)
