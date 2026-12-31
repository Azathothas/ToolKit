# SPDX-License-Identifier: 0BSD
"""Exercise the manual replacement case over a local copy relay, without a provider account."""

import os
import subprocess
import time

import pytest

from dot_bridge import replace_files
from test_compute_copy import relay, run_pair


def git(repo, *args):
    return subprocess.check_output(
        [
            "git",
            "-c",
            "diff.autoRefreshIndex=false",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture",
            "-C",
            str(repo),
            *args,
        ],
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        stderr=subprocess.PIPE,
    )


def test_gitdir_outside_workspace_is_never_treated_as_recovered(tmp_path):
    tree = tmp_path / "work"
    tree.mkdir()
    (tree / ".git").write_text("gitdir: ../elsewhere\n")
    with pytest.raises(ValueError, match="repository"):
        replace_files.git_receipt(tree)


@pytest.mark.skipif(os.name != "posix", reason="The data-plane paths are on Linux guests.")
def test_tools_and_seven_work_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    src, dst = tmp_path / "source", tmp_path / "destination"
    src.mkdir()
    dst.mkdir()
    tools = src / "tools"
    tools.mkdir()
    with (tools / "data").open("wb") as f:
        f.truncate(386_000_000)
    script = tools / "try"
    script.write_text('#!/bin/sh\ntest "$(wc -c < tools/data)" = 386000000 && echo passed > result\n')
    script.chmod(0o775)
    groups = []
    for i in range(7):
        tree = src / f"repo-{i}"
        tree.mkdir()
        git(tree, "init", "--quiet")
        (tree / "tracked").write_text("original")
        git(tree, "add", "tracked")
        git(tree, "commit", "-qm", "Seed fixture")
        if i in (2, 6):
            (tree / "tracked").write_text("staged")
            git(tree, "add", "tracked")
            (tree / "tracked").write_text("unstaged")
            (tree / "untracked").write_text("untracked")
        groups.append(tree)
    copied = 0
    with relay() as (_, grant):

        def copy(tree):
            nonlocal copied
            began = time.monotonic()
            digest = replace_files.digest(tree)
            left, right = tmp_path / "source.tar", tmp_path / "destination.tar"
            replace_files.pack(tree, left, digest)
            result = run_pair(left, right, grant, kinds=("lease", "lease"))
            assert result["bytes"] == left.stat().st_size
            replace_files.install(dst / tree.name, right, digest)
            copied += time.monotonic() - began

        copy(tools)
        began = time.monotonic()
        subprocess.run([dst / "tools/try"], cwd=dst, check=True)
        assert (dst / "result").read_text().strip() == "passed"
        trial = time.monotonic() - began
        for tree in groups:
            copy(tree)
            target = dst / tree.name
            assert replace_files.git_receipt(tree) == replace_files.git_receipt(target)
            for args in (
                ("show-ref",),
                ("diff", "--cached"),
                ("diff",),
                ("ls-files", "--others", "--exclude-standard"),
            ):
                assert git(tree, *args) == git(target, *args)
            assert replace_files.digest(tree) == replace_files.digest(target)
    print(
        f"386 MB logical tools, seven repositories, two dirty. Copy and verification {copied:.2f} s. Trial {trial:.2f} s."
    )


@pytest.mark.skipif(os.name != "posix", reason="The replacement archive lives on a Linux guest.")
def test_copy_the_reserved_archive_through_the_regular_peers(tmp_path, monkeypatch):
    import sys
    from dot_bridge import compute_copy as copy
    from test_compute_copy import boot

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    operation = "a" * 24
    directory = tmp_path / ".cache" / "dot-bridge" / ("replace-" + operation)
    directory.mkdir(parents=True, mode=0o700)
    left, right = (directory / (letter * 64 + ".tar") for letter in "bc")
    left.write_bytes(b"archive")
    ends = [copy.Endpoint("lease", str(path)) for path in (left, right)]
    for end in ends:
        end.replacement = operation
    argv = [sys.executable, "-IB", "-c", boot()]
    with relay() as (_, grant):
        result = copy.transfer(ends, [argv, argv], None, grant, 1)
    assert result["bytes"] == len(b"archive")
    assert right.read_bytes() == left.read_bytes()


@pytest.mark.skipif(os.name != "posix", reason="Private files on a Linux guest")
def test_retained_source_exports_only_its_recorded_recovery_archive(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from pathlib import Path
    from dot_bridge import compute_copy as copy, compute_writers, copy_peer

    monkeypatch.setenv("HOME", str(tmp_path))
    operation = "b" * 24
    folder = tmp_path / ".cache" / "dot-bridge" / ("replace-" + operation)
    folder.mkdir(mode=0o700, parents=True)
    archive = folder / "left.tar"
    archive.write_bytes(b"recovery")
    note = {"id": operation}
    manager = SimpleNamespace(record=lambda _: {"compute": {"replacement_old": note}})
    monkeypatch.setattr(copy.compute_session, "resolve_handle", lambda *a: "old")
    monkeypatch.setattr(compute_writers, "activity", lambda *a: nullcontext())

    def transfer(ends, *args):
        _, manifest = copy_peer.listed(Path(ends[0].path), ends[0].replacement)
        assert manifest["entries"] == [([], len(b"recovery"))]
        return {}, 0

    monkeypatch.setattr(copy, "_one", transfer)
    ends = [copy.Endpoint("lease", str(archive), "old.dbr"), copy.Endpoint("local", str(tmp_path / "saved"))]
    assert copy.one(ends, None, None, 1, manager=manager) == ({}, 0)
    note["id"] = "c" * 24
    with pytest.raises(ValueError, match="machine state"):
        copy.one(ends, None, None, 1, manager=manager)
