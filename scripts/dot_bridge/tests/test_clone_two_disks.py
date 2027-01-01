# SPDX-License-Identifier: 0BSD
import hashlib
import os
import shutil
import subprocess
import sys

import pytest

from dot_bridge import compute_clone_guest as guest, compute_clone_wire as wire


@pytest.mark.skipif(os.name != "posix" or not shutil.which("tar"), reason="the lease runs GNU tar")
def test_two_disk_copy_installs_files_and_proves_both_live_trees(tmp_path, monkeypatch):
    if b"GNU tar" not in subprocess.check_output(["tar", "--version"]):
        pytest.skip("the lease runs GNU tar")
    old, new = tmp_path / "old", tmp_path / "new"
    private, scratch = tmp_path / "target-cache", tmp_path / "source-cache"
    for root in (old, new):
        (root / "workspace").mkdir(parents=True)
        (root / "etc").mkdir()
        (root / "proc/self").mkdir(parents=True)
        (root / "proc/self/mountinfo").write_text("1 0 0:1 / / rw - ext4 disk rw\n")
        (root / "var/lib/dpkg/info").mkdir(parents=True)
        (root / "var/lib/dpkg/info/base.list").write_text("/etc/passwd\n")
        (root / "workspace/.dot-bridge-lease").write_text(root.name)
        (root / "etc/passwd").write_text("user:x:1000:1000::/home/user:/bin/sh\n")
        (root / "etc/group").write_text("user:x:1000:\n")
    (old / "workspace/data").write_text("project file")
    (old / "workspace/.env").write_text("private fixture")
    monkeypatch.setattr(wire, "installed_packages", lambda: {})
    inspect = guest.inventory
    monkeypatch.setattr(guest, "inventory", lambda root, **kw: inspect(root, run=lambda *_: "", **kw))
    monkeypatch.setattr(wire.activate, "units", lambda: [])

    def disk(root):
        return dict(kind="workspace", disk_hash=hashlib.sha256(root.name.encode()).hexdigest())

    ident = "b" * 24

    def request(root, verb, body):
        return dict(disk(root), id=ident, verb=verb, body=body)

    roads = {"direct": [sys.executable, "-IB", wire.routes.__file__, "receive", str(private)]}
    monkeypatch.setattr(wire.routes, "ssh_roads", lambda *a, **kw: roads)
    transfer = wire.routes.transfer
    monkeypatch.setattr(
        wire.routes, "transfer", lambda archive, ways: transfer(archive, ways, sample_seconds=0.01, streams=(1,))
    )

    def remote(argv, req, **kw):
        reply = wire.serve(req, new, private)
        assert "error" not in reply, reply.get("error")
        return reply["value"]

    monkeypatch.setattr(wire, "call", remote)
    body = dict(config="test", aliases={"direct": "target"}, target=disk(new), activate=True)
    staged = wire.serve(request(old, "stage", body), old, scratch)["value"]
    assert staged["activation"]["state"] == "verified", staged["proof"]
    assert len(staged["passes"]) == 2 and staged["passes"][1]["bytes"] == 0
    assert (new / "workspace/data").read_text() == "project file"
    assert not (new / "workspace/.env").exists()
    assert (new / "workspace/.dot-bridge-lease").read_text() == "new"
    assert "private fixture" not in str(staged)
    confirm = dict(
        units=staged["enabled_units"],
        packages=staged["packages"]["equal"],
        digest=staged["digest"],
        source_settings=staged["source_settings"],
        host_pins=[],
        with_secrets=False,
    )
    assert wire.serve(request(new, "confirm-live", confirm), new, private) == {"value": True}
    assert wire.serve(request(old, "confirm-source", confirm), old, scratch) == {"value": True}
    # Account files are deliberately outside the selected file manifest.
    with (old / "etc/group").open("a") as groups:
        groups.write("added:x:1001:user\n")
    assert wire.serve(request(old, "confirm-source", confirm), old, scratch) == {"value": False}
    (new / "workspace/data").write_text("changed after service restart")
    assert wire.serve(request(new, "confirm-live", confirm), new, private) == {"value": False}


def test_incomplete_process_or_mount_scan_blocks_activation():
    from dot_bridge.compute_clone_proof import inventory_blockers

    assert inventory_blockers(
        [
            guest.BASELINE,
            "running programs and open files",
            "mount boundaries unavailable",
            "open files of process 4",
            "npm metadata",
        ]
    ) == ["running programs and open files", "mount boundaries unavailable", "open files of process 4", "npm metadata"]


def test_plain_scope_distinguishes_another_account_from_unreadable_user_work():
    from dot_bridge.compute_clone_proof import scoped_blockers

    observed = dict(
        files=[dict(path="/home/user", reason="present on source", plain_limit="requires another owner")],
        unknown=["/root", "/home/user", "/workspace/unreadable", "open files of process 2"],
    )
    assert scoped_blockers(observed, privileged=False) == ["/workspace/unreadable", "open files of process 2"]
    assert "open files of process 2" in scoped_blockers(observed, privileged=True)


def test_failed_package_probe_and_missing_restored_dependency_block_publication():
    from dot_bridge import compute_clone_proof as proof

    assert proof.inventory_blockers([guest.BASELINE, "cargo install"]) == ["cargo install"]
    row = dict(
        path="/workspace/project/node_modules/lib/main.js",
        kind="file",
        bytes=24,
        reason="restore through the package manager",
    )
    assert proof.package_paths_missing([row], []) == [row["path"]]
    assert proof.package_paths_missing([row], [dict(row, bytes=23)]) == [row["path"]]
    assert not proof.package_paths_missing([row], [dict(row)])


def test_absent_optional_tool_is_distinct_from_a_failed_probe(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(guest, "login_command", lambda argv, settings=None: argv)

    def absent(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(guest.subprocess, "run", absent)
    assert guest.query("brew", "info") == ""
    monkeypatch.setattr(guest.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=b""))
    assert guest.query("brew", "info") is None


def test_equal_size_package_files_need_equal_checksums(tmp_path):
    from dot_bridge.compute_clone_activate import package_digest

    name = "/workspace/project/node_modules/tool/run"
    file = tmp_path / name.lstrip("/")
    file.parent.mkdir(parents=True)
    file.write_text("first")
    before = package_digest(tmp_path, [name])
    file.write_text("other")
    assert package_digest(tmp_path, [name]) != before


def test_elevated_package_survey_disables_login_cache_and_logs(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(guest.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setenv("SUDO_USER", "user")
    monkeypatch.setenv("SUDO_UID", "1000")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=b"{}")

    monkeypatch.setattr(guest.subprocess, "run", run)
    assert guest.query("npm", "list", "--global", "--json") == "{}"
    assert "npm_config_logs_max=0" in calls[0] and "PIP_NO_CACHE_DIR=1" in calls[0]


def test_cancellation_removes_only_this_sources_abandoned_pass(tmp_path):
    root = tmp_path / "disk"
    private = tmp_path / "private"
    marker = root / "workspace/.dot-bridge-lease"
    marker.parent.mkdir(parents=True)
    marker.write_text("same")
    ident = "1" * 24
    private.mkdir(mode=0o700)
    folder = private / ident
    folder.mkdir(mode=0o700)
    abandoned = folder / "pass-01234567"
    abandoned.mkdir(mode=0o700)
    (abandoned / "1.tar").write_text("fixture")
    other = private / ("2" * 24)
    other.mkdir(mode=0o700)
    (other / "1.tar").write_text("other")
    request = dict(
        id=ident, kind="workspace", disk_hash=hashlib.sha256(b"same").hexdigest(), verb="clean-source", body={}
    )
    wire.prepared.save(folder / "source.receipt", dict(disk_hash=request["disk_hash"]))
    assert wire.serve(request, root, private) == {"value": True}
    assert not abandoned.exists() and (other / "1.tar").read_text() == "other"
    assert wire.serve(request, root, private) == {"value": True}
    assert wire.serve(dict(request, verb="stage"), root, private) == {"error": "clone_staging_conflict"}
    abandoned.mkdir(mode=0o700)
    untouched = abandoned / "unexpected"
    untouched.write_text("keep")
    assert wire.serve(request, root, private) == {"error": "clone_staging_conflict"}
    assert untouched.read_text() == "keep"
