# SPDX-License-Identifier: 0BSD
"""Fifth review of `compute down NAME --save`: the check of the collector itself, links that lead out, and quiet changes."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import begin_lease
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_rv_third import end as end
from test_rv_third import pushed
from test_safe_stop import git, repository

from dot_bridge import compute_save

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")


def files(saved):
    return {row["path"] for row in saved["files"]}


def told(name, saved, rows):
    return any(name in path for path in files(saved)) or any(name in path for path, _, _ in rows)


# --- (1) the walk and the check ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["new\nline", " -rf", "\udcff\udcfe", "a*b?[c]", "\u00fcn\u00ef", "HEAD\n"])
@pytest.mark.parametrize("where", ["plain", "untracked", "ignored", "tracked", "bare"])
def test_strange_names(machine, end, tmp_path, name, where):
    folder = machine.work / "app"
    if where == "bare":
        subprocess.run(["git", "clone", "-q", "--bare", str(repository(tmp_path / "s")), str(folder)], check=True)
    elif where == "plain":
        folder.mkdir()
    else:
        pushed(folder)
    if where == "ignored":
        (folder / ".git/info/exclude").write_text("*\n")
    (folder / name).write_text("work")
    if where == "tracked":
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", "own")
    ended, saved, rows = end()
    text = os.fsdecode(os.fsencode(name))
    if where == "tracked":
        assert any(row["path"] == "workspace/app" and row["bundles"] for row in saved["repositories"])
    else:
        assert not ended or f"workspace/app/{text}" in files(saved), sorted(files(saved))


@pytest.mark.parametrize("where", ["plain", "repo", "bare"])
def test_a_folder_that_the_login_cannot_read(machine, end, tmp_path, where):
    folder = machine.work / "app"
    if where == "bare":
        subprocess.run(["git", "clone", "-q", "--bare", str(repository(tmp_path / "s")), str(folder)], check=True)
    elif where == "repo":
        pushed(folder)
    closed = folder / "closed"
    closed.mkdir(parents=True)
    (closed / "x").write_text("work")
    closed.chmod(0)
    try:
        ended, saved, rows = end()
    finally:
        closed.chmod(0o755)
    assert not ended and told("closed", saved, rows)


@pytest.mark.parametrize("name", ["logs/run.txt", "info/notes.md", "modules/tool/x", "description"])
def test_a_folder_of_the_user_with_a_name_of_git_beside_worktrees(machine, end, tmp_path, name):
    app = machine.work / "app"
    subprocess.run(["git", "clone", "-q", "--bare", str(repository(tmp_path / "s")), str(app)], check=True)
    (app / name).parent.mkdir(parents=True, exist_ok=True)
    (app / name).write_text("work of the user")
    ended, saved, rows = end()
    assert not ended or name in "\n".join(files(saved)), rows


@pytest.mark.parametrize("kind", ["tracked", "untracked"])
def test_twenty_thousand_files(machine, end, kind):
    app = pushed(machine.work / "app")
    if kind == "untracked":
        (app / ".git/info/exclude").write_text("big\n")
    for number in range(200):  # The review used ten times as many. Then the list of ignored ones is refused in words.
        folder = app / f"big/{number}"
        folder.mkdir(parents=True)
        for item in range(100):
            os.close(os.open(folder / f"{item}", os.O_CREAT | os.O_WRONLY))
    if kind == "tracked":
        git(app, "add", "-A")
        git(app, "commit", "-qm", "many")
    began = time.monotonic()
    ended, saved, rows = end()
    spent = time.monotonic() - began
    print("SPENT", round(spent), "FILES", len(saved["files"]))
    assert spent < 300 and (ended or rows)


# --- (2) links --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["/", "/home", "/workspace", "/usr", "/proc", "/etc", "/var", "/run"])
def test_a_link_to_a_folder_of_the_system(machine, end, target):
    begin_lease(machine)
    (machine.work / "way").symlink_to(target)
    (machine.work / "notes").write_text("work")
    began = time.monotonic()
    ended, saved, rows = end()
    size = sum(row["bytes"] for row in saved["files"])
    print("SPENT", target, round(time.monotonic() - began), "ENDED", ended, "FILES", len(saved["files"]), "BYTES", size)
    assert time.monotonic() - began < 200 and "workspace/notes" in files(saved)


def test_two_links_and_a_parent_that_comes_later(machine, end, tmp_path):
    begin_lease(machine)
    data = tmp_path / "data"
    (data / "deep").mkdir(parents=True)
    (data / "deep/x").write_text("work")
    (data / "y").write_text("work")
    (data / "deep/loop").symlink_to(data)
    for name, target in (("a", data / "deep"), ("b", data), ("c", data / "deep")):
        (machine.work / name).symlink_to(target)
    ended, saved, rows = end()
    assert ended and {path.rsplit("/", 1)[1] for path in files(saved)} >= {"x", "y"}


@pytest.mark.parametrize("count", [300])
def test_many_links_to_different_files(machine, end, tmp_path, count):
    begin_lease(machine)
    (tmp_path / "data").mkdir()
    for number in range(count):
        (tmp_path / f"data/{number}").write_text(str(number))
        (machine.work / f"l{number}").symlink_to(tmp_path / f"data/{number}")
    # Count ancestry checks for the distinct targets in the collector process.
    # Comparing every target with all earlier ones needs count*(count-1)/2.
    evidence = tmp_path / "ancestry-checks"
    machine.instrument.program = f"""
import atexit
time.monotonic = time.process_time
target_dir = Path({str(tmp_path / "data")!r})
target_parents = Path.parents
visits = 0
def parents(path):
    global visits
    if path.parent == target_dir:
        visits += 1
    return target_parents.__get__(path)
Path.parents = property(parents)
atexit.register(lambda: Path({str(evidence)!r}).write_text(str(visits)))
"""
    ended, saved, rows = end()
    assert 0 < int(evidence.read_text()) <= count * 32
    assert ended and len(saved["files"]) == count


@pytest.mark.parametrize("name", ["deploy.pem", ".env", "id_ed25519"])
def test_a_credential_behind_a_link_is_no_part_of_a_save_without_credentials(machine, end, tmp_path, name):
    begin_lease(machine)
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault" / name).write_text("private fixture")
    (machine.work / "settings").symlink_to(tmp_path / "vault" / name)
    ended, saved, rows = end()
    assert not ended and not any(name in path for path in files(saved))


def test_a_star_in_the_name_of_a_target_hides_no_other_folder(machine, end):
    begin_lease(machine)
    srv = Path(machine.places[0])
    for name in ("data*", "data-of-last-week"):
        (srv / name).mkdir(parents=True)
        (srv / name / "x").write_text("work")
    (machine.work / "way").symlink_to(srv / "data*")
    ended, saved, rows = end()
    assert not ended and told("data-of-last-week", saved, rows)


# --- (4) quiet changes ------------------------------------------------------------------------------------------------


def during(monkeypatch, act):
    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (act(), check(*a)))


def test_a_missing_file_keeps_the_machine(machine, end, monkeypatch):
    (machine.work / "notes").write_text("work")
    during(
        monkeypatch, lambda: ((machine.work / "late").write_text("work"), (machine.work / "notes").write_text("new"))
    )
    ended, saved, rows = end()
    assert not ended and files(saved) == {"workspace/notes"}
    assert {(Path(p).name, partial) for p, r, partial in rows if "changed" in r} == {("late", True), ("notes", True)}


@pytest.mark.parametrize("name", ["results.log", "run.log/results.csv"])
def test_a_new_log_that_was_never_saved(machine, end, monkeypatch, name):
    def act():
        (machine.work / name).parent.mkdir(exist_ok=True)
        (machine.work / name).write_text("all of it is new")

    during(monkeypatch, act)
    ended, saved, rows = end()
    assert not ended or f"workspace/{name}" in files(saved), rows


@pytest.mark.parametrize("how", ["writes", "only reads"])
def test_a_file_that_a_running_job_has_open(machine, end, monkeypatch, how):
    data = machine.work / "results.csv"
    data.write_text("first line\n")
    mode = ">>" if how == "writes" else "<"
    env = {**os.environ, "DOT_BRIDGE_JOB": "x"}
    job = subprocess.Popen(["sh", "-c", f"exec 5{mode}'{data}'; sleep 60"], env=env)
    time.sleep(0.5)
    during(monkeypatch, lambda: data.write_text("the result of the user, written meanwhile\n"))
    try:
        ended, saved, rows = end()
    finally:
        job.kill()
        job.wait()
    # What a job writes is its own: the machine ends, and the receipt names the file.
    assert ended is (how == "writes") and any(path == str(data) for path, _, _ in rows), rows


def test_old_files_below_followed_directories_find_their_root_without_scanning(tmp_path, monkeypatch):
    from dot_bridge.guest_kit import save_rules

    roots = [tmp_path / str(n) for n in range(80)]
    path = roots[-1] / "file"
    path.parent.mkdir()
    path.touch()
    info = path.stat()
    scan = dict(
        home=tmp_path / "home",
        work=tmp_path / "work",
        shm=tmp_path / "shm",
        temporary=[],
        declared=[],
        start=info.st_ctime_ns,
        extra=dict.fromkeys(roots),
    )
    probes = 0
    original = Path.__eq__

    def counted(left, right):
        nonlocal probes
        probes += 1
        return original(left, right)

    monkeypatch.setattr(Path, "__eq__", counted)
    assert save_rules.verdict(scan, path, info) == (save_rules.IGNORE, save_rules.BROUGHT_BY, path.parent)
    assert probes < len(roots)
