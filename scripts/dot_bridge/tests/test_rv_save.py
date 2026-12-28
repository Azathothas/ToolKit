# SPDX-License-Identifier: 0BSD
"""Second review of `compute down NAME --save`: may it end a machine with work that was neither saved nor named?"""

import json
import sys

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_safe_stop import git, repository

from dot_bridge import cli, compute_fleet_end, compute_lifecycle

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")

# --- down --save ------------------------------------------------------------------------------------------------------


def down_save(machine, live, monkeypatch, capsys):  # noqa: F811
    """(whether the machine was ended, the receipt)."""
    ended = []

    def down(manager, handle, say, **options):
        ended.append(handle)
        return {"state": "released", "handle": handle}, 0

    monkeypatch.setattr(compute_lifecycle, "down", down)
    argv = ["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest)]
    code = cli.main(argv)
    out = capsys.readouterr().out
    json.loads(out)  # A receipt, not a sentence.
    assert bool(ended) == (code == 0)
    return bool(ended), out


def saved(machine):
    manifest = json.loads((machine.dest / "manifest.json").read_bytes())
    return {item["path"] for item in manifest["files"]} | {item["path"] for item in manifest["repositories"]}


def test_fault_commits_in_a_repository_inside_a_venv(machine, live, monkeypatch, capsys):  # noqa: F811
    """`pip install -e git+URL#egg=lib` puts the clone in .venv/src/lib, and people edit it there."""
    venv = machine.work / "app/.venv"
    (venv / "src").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr\n")
    repo = repository(venv / "src/lib")
    (repo / "a").write_text("the fix that nobody pushed")
    ended, out = down_save(machine, live, monkeypatch, capsys)
    assert not ended or any("lib" in name for name in saved(machine)) or "src/lib" in out, out


def test_fault_files_in_node_modules_that_no_tool_made(machine, live, monkeypatch, capsys):  # noqa: F811
    """No package.json, no lock file: nothing can make this again."""
    (machine.work / "node_modules").mkdir()
    (machine.work / "node_modules/results.csv").write_text("work")
    ended, out = down_save(machine, live, monkeypatch, capsys)
    assert not ended or "workspace/node_modules/results.csv" in saved(machine) or "results.csv" in out, out


def test_a_file_that_git_ignores_in_an_untracked_folder(machine, live, monkeypatch, capsys):  # noqa: F811
    repo = repository(machine.work / "repo")
    (repo / ".git/info/exclude").write_text("*.bin\n")
    (repo / "data/deep").mkdir(parents=True)
    (repo / "data/a.txt").write_text("a")
    (repo / "data/deep/x.bin").write_text("result")
    (repo / "alone").mkdir()
    (repo / "alone/y.bin").write_text("result")
    ended, out = down_save(machine, live, monkeypatch, capsys)
    assert (machine.dest / "manifest.json").exists(), out
    names = saved(machine)
    assert not ended or {"workspace/repo/data/deep/x.bin", "workspace/repo/alone/y.bin"} <= names, names


def test_fault_what_is_outside_the_three_folders_is_not_named(machine, live, monkeypatch, capsys, tmp_path):  # noqa: F811
    """`compute down A B` and `compute unsaved` show such a file, or a volume. `--save` says neither."""
    outside = tmp_path / "srv"
    outside.mkdir()
    (outside / "database").write_bytes(b"x" * 25_000_000)
    held = dict(jobs=[], containers=[], volumes=[["pgdata", 10**10]], files=[[str(outside / "database"), 25_000_000]])
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a, **k: ({**held, "large_files": 1, "missed": []}, None))
    ended, out = down_save(machine, live, monkeypatch, capsys)
    assert not ended or "pgdata" in out, out


@pytest.mark.parametrize("name", ["libpod_results.csv"])
def test_fault_a_user_file_in_shm_with_the_prefix_of_podman(machine, live, monkeypatch, capsys, name):  # noqa: F811
    (machine.shm / name).write_text("work")
    ended, out = down_save(machine, live, monkeypatch, capsys)
    assert not ended or name in out or "shm/" + name in saved(machine), out  # Saved is better than named.


@pytest.mark.parametrize("files", [("data/a.txt", "data/x.log"), ("data/x.log",), ("data/a.txt", "x.log")])
def test_fault_an_untracked_folder_with_an_ignored_file_can_be_saved(machine, live, monkeypatch, capsys, files):  # noqa: F811
    repo = repository(machine.work / "repo")
    (repo / ".gitignore").write_text("*.log\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    (repo / "data").mkdir()
    for name in files:
        (repo / name).write_text(name)
    ended, out = down_save(machine, live, monkeypatch, capsys)
    assert ended, out
    assert {f"workspace/repo/{name}" for name in files} <= saved(machine)
