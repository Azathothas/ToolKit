# SPDX-License-Identifier: 0BSD
"""Third review of `compute down NAME --save`. `lost`: work that must not go. `stays`: ordinary machines that must end."""

import json
import os
import sys
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_safe_stop import elsewhere, git, repository

from dot_bridge import cli, compute_lifecycle, compute_save

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")


@pytest.fixture
def end(machine, live, monkeypatch, capsys):  # noqa: F811
    """`down work --save`: (whether the machine ended, what is saved, the rows that are not saved)."""

    def run(*more):
        ended = []
        done = lambda m, handle, say, **o: (ended.append(1), ({"state": "released", "handle": handle}, 0))[1]  # noqa: E731
        monkeypatch.setattr(compute_lifecycle, "down", done)
        argv = ["--codex-home", str(live.m.home), "compute", "down", "work", "--save", str(machine.dest), *more]
        capsys.readouterr()  # What this printed the last time.
        code = cli.main(argv)
        report = json.loads(capsys.readouterr().out)
        report = report.get("save", report)
        assert bool(ended) == (code == 0)
        place = machine.dest / "manifest.json"
        saved = json.loads(place.read_text()) if place.exists() else {"files": [], "repositories": []}
        rows = [(row["path"], row["reason"], row["partial"]) for row in report.get("excluded", [])]
        print(
            "ENDED", bool(ended), "\nROWS", *rows, "\nDETAIL", report.get("detail"), "\nSECONDS", report.get("seconds")
        )
        return bool(ended), saved, rows

    return run


def pushed(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    repo = repository(path)
    git(repo, "config", "remote.origin.url", "https://example.invalid/app.git")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(repo)
    return repo


def venv(root):
    (root / ".venv/src").mkdir(parents=True)
    (root / ".venv/pyvenv.cfg").write_text("home = /usr\n")
    (root / "requirements.txt").write_text("x\n")
    return root / ".venv/src"


def repos(saved):
    return {row["path"] for row in saved["repositories"]}


# --- work that must not go --------------------------------------------------------------------------------------------


def test_lost_a_worktree_below_codex(machine, end):
    """The coding client keeps its worktrees in ~/.codex/worktrees."""
    app = pushed(machine.work / "app")
    tree = machine.home / ".codex/worktrees/1a2b/app"
    tree.parent.mkdir(parents=True)
    git(app, "worktree", "add", "-q", "-b", "fix", str(tree))
    (tree / "a").write_text("a day of work")
    ended, saved, rows = end()
    assert not ended or any("worktrees" in path for path in repos(saved))


def test_lost_a_clone_below_codex(machine, end):
    repo = pushed(machine.home / ".codex/worktrees/1a2b/app")
    (repo / "a").write_text("a day of work")
    ended, saved, rows = end()
    assert not ended or repos(saved)


def test_lost_a_new_file_of_a_project_below_codex(machine, end):
    app = pushed(machine.work / "app")
    (app / ".codex/prompts").mkdir(parents=True)
    (app / ".codex/prompts/review.md").write_text("written by hand")
    ended, saved, rows = end()
    assert not ended or any("review.md" in row["path"] for row in saved["files"])


@pytest.mark.parametrize("name", ["tmp_results/run.csv", "tmp.Ab12Cd34Ef/run.csv", "rustc-notes.md"])
def test_lost_a_file_in_tmp_whose_name_looks_like_that_of_a_tool(machine, end, name):
    path = Path(machine.places[2]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("work")
    ended, saved, rows = end()
    assert not ended or saved["files"]


def test_lost_an_ignored_result_in_a_clean_clone_in_a_venv(machine, end):
    repo = pushed(venv(machine.work / "app") / "lib")
    (repo / ".git/info/exclude").write_text("*.bin\n")
    (repo / "result.bin").write_text("work")
    ended, saved, rows = end()
    assert not ended or saved["files"] and any("result.bin" in row["path"] for row in saved["files"])


def test_lost_an_edit_in_a_clean_clone_in_a_venv_during_the_save(machine, end, monkeypatch):
    repo = pushed(venv(machine.work / "app") / "lib")
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: ((repo / "a").write_text("now"), check(*a)))
    ended, saved, rows = end()
    assert not ended


def test_lost_a_file_in_srv_during_the_save(machine, end, monkeypatch):
    srv = Path(machine.places[0])
    srv.mkdir()
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: ((srv / "x").write_text("now"), check(*a)))
    ended, saved, rows = end()
    assert not ended


@pytest.mark.parametrize("kind", ["detached", "bare", "unreadable", "submodule", "worktree", "nested"])
def test_lost_other_kinds_of_repositories_in_a_venv(machine, end, tmp_path, kind):
    src = venv(machine.work / "app")
    repo = pushed(src / "lib")
    if kind == "detached":
        git(repo, "checkout", "-q", "--detach")
        git(repo, "commit", "-qm", "own", "--allow-empty")
    elif kind == "bare":
        git(repo, "clone", "-q", "--bare", ".", str(src / "store"))
    elif kind == "unreadable":
        (repo / "a").write_text("work")
        repo.chmod(0)
    elif kind == "submodule":
        other = repository(tmp_path / "other")
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "sub")
        git(repo, "commit", "-qm", "sub")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        elsewhere(repo)
        (repo / "sub/a").write_text("work")
    elif kind == "worktree":
        git(repo, "worktree", "add", "-q", "-b", "fix", str(src / "tree"))
        (src / "tree/a").write_text("work")
    elif kind == "nested":
        (pushed(src / "deep/node_modules/x/lib") / "a").write_text("work")
    try:
        ended, saved, rows = end()
    finally:
        repo.chmod(0o755)
    word = {"bare": "store", "worktree": "tree", "nested": "deep", "submodule": "sub"}.get(kind, "lib")
    assert not ended or any(word in path for path in repos(saved))


@pytest.mark.parametrize("target", ["absolute", "relative"])
def test_lost_a_link_to_a_folder_outside(machine, end, tmp_path, target):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/x").write_text("work")
    (machine.work / "data").symlink_to(tmp_path / "elsewhere" if target == "absolute" else "../elsewhere")
    ended, saved, rows = end()
    assert not ended or any(row["path"].endswith("/elsewhere/x") for row in saved["files"])


# --- ordinary machines that must end ----------------------------------------------------------------------------------


@pytest.fixture
def project(machine, tmp_path):
    """A cloned project with .venv and node_modules, everything pushed."""

    def make(**tracked):
        app = repository(machine.work / "app")
        for name, text in {"package.json": "{}", ".gitignore": "node_modules\n.venv\n", **tracked}.items():
            (app / name).parent.mkdir(parents=True, exist_ok=True)
            (app / name).write_text(text)
        venv(app)
        (app / "node_modules/x").mkdir(parents=True)
        (app / "node_modules/x/index.js").write_text("x")
        git(app, "add", "-A")
        git(app, "commit", "-qm", "all")
        git(app, "remote", "add", "origin", "https://example.com/app.git")
        git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
        elsewhere(app)
        return app

    return make


def test_stays_a_plain_project(project, end):
    project()
    assert end()[0]


@pytest.mark.parametrize(
    "setting",
    [
        ("core.hooksPath", ".husky/_"),
        ("remote.origin.gh-resolved", "base"),
        ("branch.main.vscode-merge-base", "origin/main"),
    ],
    ids=["husky", "gh", "vscode"],
)
def test_stays_a_setting_that_a_common_tool_makes(project, end, setting):
    git(project(), "config", *setting)
    assert end("--include-credentials")[0]


def test_stays_a_hook_that_pre_commit_installed(project, end):
    hook = project() / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/usr/bin/env bash\n# File generated by pre-commit: https://pre-commit.com\n")
    assert end("--include-credentials")[0]


@pytest.mark.parametrize("name", [".codex/config.toml", ".config/nextest.toml", ".docker/app.conf"])
def test_stays_a_project_that_tracks_a_settings_folder(project, end, name):
    project(**{name: "x = 1\n"})
    assert end("--include-credentials")[0]


def test_stays_a_project_with_a_submodule(project, end, tmp_path):
    app, other = project(), repository(tmp_path / "other")
    git(app, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "sub")
    git(app, "commit", "-qm", "sub")
    git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(app)
    assert end("--include-credentials")[0]


def test_stays_a_git_dependency_of_cargo(machine, project, end):
    """Cargo leaves .cargo-ok in each checkout, so the dependency counts as changed, with all that is in its history."""
    project()
    dep = machine.home / ".cargo/git/checkouts/web-0a1b/9f8e7d6"
    dep.parent.mkdir(parents=True)
    repository(dep)
    (dep / "auth.rs").write_text("pub fn login() {}\n")
    git(dep, "add", "-A")
    git(dep, "commit", "-qm", "dependency")
    git(dep, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(dep)
    (dep / ".cargo-ok").write_text('{"v":1}')
    assert end()[0]


def test_stays_a_tool_that_uv_installed(machine, project, end):
    project()
    tool = machine.home / ".local/share/uv/tools/ruff/bin/ruff"
    tool.parent.mkdir(parents=True)
    tool.write_text("tool")
    (machine.home / ".local/bin").mkdir(parents=True)
    (machine.home / ".local/bin/ruff").symlink_to(tool)
    assert end()[0]


@pytest.mark.parametrize("count", [30_000, 150_000])
def test_stays_a_large_node_modules(machine, project, end, count):
    # The collector runs at low scheduling priority. Charge its discovery budget
    # for CPU consumed in the collector, including its filesystem calls.
    machine.instrument.program = "time.monotonic = time.process_time"
    app = project()
    for number in range(count // 15):
        folder = app / f"node_modules/p{number}/lib"
        folder.mkdir(parents=True)
        for item in range(15):
            os.close(os.open(folder / f"f{item}.js", os.O_CREAT | os.O_WRONLY))
    assert end()[0]


def test_searching_a_dependency_tree_does_not_stat_counted_files_again(machine, project, end, tmp_path):
    leaf = project() / "node_modules/x/index.js"
    reads = tmp_path / "metadata-reads"
    directory_reads = tmp_path / "directory-metadata-reads"
    machine.instrument.program = f"""
def count_stat(original):
    def counted(path, *args, **kwargs):
        if str(path) == {str(leaf)!r}:
            with open({str(reads)!r}, "a") as log: log.write("x")
        if str(path) == {str(leaf.parent)!r}:
            with open({str(directory_reads)!r}, "a") as log: log.write("x")
        return original(path, *args, **kwargs)
    return counted
os.stat = count_stat(os.stat)
os.lstat = count_stat(os.lstat)
"""
    assert end()[0]
    assert reads.read_text() == "x"
    assert len(directory_reads.read_text()) <= 2


def test_counting_rebuildable_files_does_not_consume_the_discovery_budget(machine, project, end):
    leaf = project() / "node_modules/x/index.js"
    # Spending the whole look budget on the optional size tally must not hide work in another root.
    (machine.home / "notes").write_text("keep")
    machine.instrument.program = f"""
original_time, original_stat = time.monotonic, os.lstat
offset = 0
def counted(path, *args, **kwargs):
    global offset
    if str(path) == {str(leaf)!r}: offset = 31
    return original_stat(path, *args, **kwargs)
time.monotonic = lambda: original_time() + offset
os.lstat = counted
"""
    ended, saved, rows = end()
    assert ended and "home/notes" in [row["path"] for row in saved["files"]], rows


def test_save_keeps_the_callers_priority_for_discovery_and_yields_for_collection(machine, tmp_path):
    readings = tmp_path / "priorities"
    machine.instrument.program = f"""
def record():
    with open({str(readings)!r}, "a") as log: print(os.getpriority(os.PRIO_PROCESS, 0), file=log)
record()
start, collect = machine_start, Collection.collect
def starting(scan):
    record()
    return start(scan)
def collecting(self):
    record()
    return collect(self)
machine_start, Collection.collect = starting, collecting
"""
    (machine.work / "notes").write_text("work")
    code, report = machine.save()
    assert code == 0, report
    caller, discovery, collection = map(int, readings.read_text().split())
    assert (discovery, collection) == (caller, min(caller + 15, 19))
