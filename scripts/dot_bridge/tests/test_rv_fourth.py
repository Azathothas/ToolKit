# SPDX-License-Identifier: 0BSD
"""Fourth review of `compute down NAME --save`: what reaches "ignore", what a restore can do, and the last look."""

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import begin_lease
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_rv_third import end as end
from test_rv_third import pushed, repos
from test_safe_stop import git, repository

from dot_bridge import compute_save
from dot_bridge.errors import BridgeError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")


def files(saved):
    return {row["path"] for row in saved["files"]}


def told(name, saved, rows):
    return any(name in path for path in files(saved)) or any(name in path for path, _, _ in rows)


# --- (1) neither saved nor named --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["notes.md", "data/run.csv"])
def test_lost_a_file_beside_the_worktrees_of_a_bare_clone(machine, end, tmp_path, name):
    """`git clone --bare URL app; cd app; git worktree add main`: people keep notes and data beside the worktrees."""
    source = repository(tmp_path / "source")
    app = machine.work / "app"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(app)], check=True)
    git(app, "worktree", "add", "-q", "-b", "fix", str(app / "fix"))
    (app / name).parent.mkdir(exist_ok=True)
    (app / name).write_text("work")
    ended, saved, rows = end()
    assert not ended or told(name, saved, rows)


def test_lost_what_a_link_to_a_system_folder_leads_to(machine, end, tmp_path):
    """/workspace/data -> /var/data. No rule looks into /var/data. The first folder of this test stands for /var."""
    begin_lease(machine)
    machine.instrument.program = f"SYSTEM += {' ' + tmp_path.parts[1]!r}"
    (tmp_path / "var/data").mkdir(parents=True)
    (tmp_path / "var/data/results.csv").write_text("work")
    (machine.work / "data").symlink_to(tmp_path / "var/data")
    ended, saved, rows = end()
    assert not ended or told("results.csv", saved, rows) or told("var/data", saved, rows)


def test_lost_a_file_of_the_user_in_codex_tmp_is_named(machine, end):
    (machine.home / ".codex/tmp").mkdir(parents=True)
    (machine.home / ".codex/tmp/work.txt").write_text("work")
    ended, saved, rows = end()
    assert not ended or told(".codex/tmp", saved, rows)


def test_lost_results_below_pytest_of(machine, end):
    folder = Path(machine.places[2]) / "pytest-of-agent/pytest-0"
    folder.mkdir(parents=True)
    (folder / "x").write_text("work")
    ended, saved, rows = end()
    assert not ended or told("pytest-of-agent", saved, rows)


@pytest.mark.parametrize("where", ["home", "tmp", "venv"])
@pytest.mark.parametrize("kind", ["file", "link", "empty folder", "repository"])
def test_lost_new_things_everywhere(machine, end, tmp_path, where, kind):
    begin_lease(machine)
    top = {"home": machine.home / ".config", "tmp": Path(machine.places[2]), "venv": machine.work / "app/.venv/src"}[
        where
    ]
    top.mkdir(parents=True, exist_ok=True)
    if where == "venv":
        (top.parent / "pyvenv.cfg").write_text("home = /usr\n")
        (machine.work / "app/requirements.txt").write_text("x\n")
    thing = top / "mine"
    if kind == "file":
        thing.write_text("work")
    elif kind == "link":
        thing.symlink_to(tmp_path / "nowhere")
    elif kind == "empty folder":
        thing.mkdir()
    else:
        (pushed(thing) / "a").write_text("work")
    ended, saved, rows = end()
    links = {row["path"] for row in saved.get("links", [])}
    there = {row["path"] for row in saved.get("directories", [])}
    everything = files(saved) | repos(saved) | links | there
    assert not ended or any("mine" in p for p in everything) or any(p in str(thing) for p, _, _ in rows if p)


# --- a save that can never work ---------------------------------------------------------------------------------------


def test_stays_a_machine_without_sudo_and_with_login_keys(machine, end):
    machine.instrument.program = "ROOT_KEYS = ('no-such-program-here',)"
    (machine.home / ".ssh").mkdir()
    (machine.home / ".ssh/authorized_keys").write_text("ssh-ed25519 AAAA me\n")
    (machine.work / "notes").write_text("work")
    ended, saved, rows = end()
    assert not ended and rows, "The save has to give a receipt that names the file."
    assert "workspace/notes" in files(saved)


# --- (3) the last look ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "where", ["work", "deep", "srv", "tmp", "shm", "venv clone", "new repository in venv", "ignored", "home settings"]
)
def test_lost_a_file_that_appears_during_the_save(machine, end, monkeypatch, where):
    begin_lease(machine)
    app = pushed(machine.work / "app")
    (app / ".git/info/exclude").write_text("*.bin\n.venv\n")
    (app / "requirements.txt").write_text("x\n")
    (app / ".venv/src").mkdir(parents=True)
    (app / ".venv/pyvenv.cfg").write_text("home = /usr\n")
    clone = pushed(app / ".venv/src/lib")
    (machine.work / "deep/er").mkdir(parents=True)
    (machine.home / ".config/x").mkdir(parents=True)
    srv, tmp = Path(machine.places[0]), Path(machine.places[2])
    srv.mkdir()
    tmp.mkdir()

    def appear():
        if where == "new repository in venv":
            return (repository(app / ".venv/src/other") / "a").write_text("work")
        place = {
            "work": machine.work / "x",
            "deep": machine.work / "deep/er/x",
            "srv": srv / "x",
            "tmp": tmp / "x",
            "shm": machine.shm / "x",
            "venv clone": clone / "a",
            "ignored": app / "x.bin",
            "home settings": machine.home / ".config/x/y",
        }[where]
        return place.write_text("work")

    check = compute_save.verify_repos
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (appear(), check(*a)))
    ended, saved, rows = end()
    assert not ended


@pytest.mark.parametrize("where", ["work", "tmp"])
def test_a_program_that_writes_a_log_ends_the_save_and_does_not_hang_it(machine, end, where):
    folder = machine.work if where == "work" else Path(machine.places[2])
    folder.mkdir(exist_ok=True)
    (machine.work / "notes").write_text("work")
    writer = subprocess.Popen(["sh", "-c", f"while :; do echo x >>'{folder}/server.log'; sleep 0.02; done"])
    try:
        ended, saved, rows = end()
    finally:
        writer.kill()
        writer.wait()
    # A log is saved as it was. What is added later is no reason to keep the machine, but it is named.
    assert ended and any(path.endswith("/server.log") for path in files(saved)), rows


# --- (2) the restore --------------------------------------------------------------------------------------------------


def test_a_restore_runs_nothing_and_writes_nowhere_else(machine, end, tmp_path):
    mark = tmp_path / "ran"
    app = pushed(machine.work / "app")
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho ran >>'{mark}'\ncat\n")
    program.chmod(0o755)
    for name in ("post-checkout", "post-index-change", "reference-transaction", "post-merge", "pre-commit"):
        (app / ".git/hooks").mkdir(exist_ok=True)
        (app / ".git/hooks" / name).write_text(program.read_text())
        (app / ".git/hooks" / name).chmod(0o755)
    (app / ".gitattributes").write_text("* filter=x diff=x\n")
    git(app, "add", "-A")
    git(app, "commit", "-qm", "attributes")
    for key in (
        "core.fsmonitor",
        "filter.x.smudge",
        "filter.x.process",
        "core.sshCommand",
        "diff.x.command",
        "alias.st",
    ):
        git(app, "config", key, str(program))
    git(app, "config", "core.hooksPath", str(app / ".git/hooks"))
    git(app, "config", "include.path", str(tmp_path / "more"))
    (app / "b").write_text("work")
    outside = tmp_path / "victim"
    outside.mkdir()
    (machine.work / "way").symlink_to(outside)
    (machine.work / "up").symlink_to("../../../../..")
    mark.unlink(missing_ok=True)
    ended, saved, rows = end()
    assert saved["repositories"], rows
    mark.unlink(missing_ok=True)
    after = tmp_path / "after"
    after.mkdir()
    subprocess.run([machine.dest / "restore.sh", after], check=True)
    subprocess.run(["git", "-C", after / "workspace/app", "status"], check=True, capture_output=True)
    assert not mark.exists() and not list(outside.iterdir())
    assert not list((after / "workspace/app/.git").glob("hooks/*"))
    text = (after / "workspace/app/.git/config").read_text()
    assert str(program) not in text and "include" not in text


@pytest.mark.parametrize(
    "path", ["workspace/app/.git/hooks/post-checkout", "workspace/app/.git/config", "workspace/x/.GIT/config"]
)
def test_a_machine_in_other_hands_cannot_put_a_hook_into_the_save(path):
    item = dict(
        path=path,
        mode=0o755,
        bytes=0,
        sha256=hashlib.sha256(b"").hexdigest(),
        blocks=[],
    )
    manifest = dict(files=[item], repositories=[], skipped=[], links=[])
    with pytest.raises(BridgeError, match="Invalid recovery path"):
        list(compute_save.artifacts(manifest))
