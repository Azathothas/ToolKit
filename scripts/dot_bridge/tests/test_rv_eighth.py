# SPDX-License-Identifier: 0BSD
"""Eighth review of `compute save`: only the four rules for what may leave the machine without the user's word."""

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_rv_seventh import MARK, ORDINARY, SECRETS, lost, marked
from test_rv_sixth import everything, files, listing, out, restored
from test_rv_third import end as end
from test_rv_third import pushed, repos, venv
from test_safe_stop import git, repository

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")
WORD = MARK.decode()


# --- (1) objects without a name ---------------------------------------------------------------------------------------


def test_all_texts_at_once_are_named_and_keep_no_machine(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    texts = [*SECRETS.values(), *ORDINARY.values()]
    ids = {lost(app, text) for text in texts}
    ended, saved, rows = end()
    after = restored(machine, tmp_path)
    assert ended and MARK not in everything(after)
    (row,) = [row for row in saved["skipped"] if "without a name" in row["reason"]]
    assert (row["files"], row["bytes"], row["partial"]) == (len(ids), sum(len(t.encode()) for t in set(texts)), False)


@pytest.mark.parametrize("name", [".env", "settings.json"])
def test_an_object_that_a_dropped_tree_names(machine, end, tmp_path, name):
    app = pushed(machine.work / "app")
    (app / name).write_text("x = " + WORD)
    git(app, "add", name)
    out(app, "write-tree")
    git(app, "rm", "-q", "--cached", name)
    (app / name).unlink()
    ended, saved, rows = end()
    there = MARK in everything(restored(machine, tmp_path))
    assert (ended, there) == ((False, False) if name == ".env" else (True, True))


# --- (2) settings -----------------------------------------------------------------------------------------------------

URL = f"https://me:{WORD}@example.invalid"
SETTINGS = {
    "remote.o.url": URL + "/a.git",
    "remote.o.pushurl": URL + "/a.git",
    "submodule.s.url": URL + "/a.git",
    "lfs.url": URL + "/lfs",
    "remote.o.lfsurl": URL + "/lfs",
    "branch.main.remote": URL + "/a.git",
    f"url.{URL}/.insteadOf": "https://example.invalid/",
    f"url.{URL}/.pushInsteadOf": "https://example.invalid/",
    f"http.{URL}/.extraHeader": "X: y",
    "http.https://example.invalid/.extraHeader": f"X-Auth: {WORD}",
    f"credential.{URL}.username": "me",
    f"lfs.{URL}/info/lfs.locksverify": "true",
    "remote.p.url": f"https://{WORD}@example.invalid/a.git",
    "remote.q.url": f"ssh://me:{WORD}@example.invalid/a.git",
    "remote.r.url": f"me:{WORD}@example.invalid:a.git",
    "remote.s.url": f"https://me:a/{WORD}@example.invalid/a.git",
    "remote.t.url": f"https://example.invalid/a.git?private_token={WORD}",
    f"url.https://example.invalid/x?private_token={WORD}.insteadOf": "https://example.invalid/",
    f"http.https://example.invalid/?sig={WORD}.sslVerify": "true",
    "fetch.bundleURI": f"https://example.invalid/b?sig={WORD}",
    "push.pushOption": f"ci.variable=DEPLOY_TOKEN={WORD}",
    "sendemail.smtpPass": WORD,
    "imap.pass": WORD,
    "alias.up": f"!curl -u me:{WORD} https://example.invalid",
    "filter.c.clean": f"openssl enc -pass pass:{WORD}",
    "core.sshCommand": f"sshpass -p {WORD} ssh",
    "core.askPass": f"echo {WORD}",
    "gc.recentObjectsHook": f"list --key {WORD}",
    "uploadpack.packObjectsHook": f"x {WORD}",
    "diff.x.textconv": f"decode -k {WORD}",
    "merge.x.driver": f"merge -k {WORD}",
    "difftool.x.cmd": f"d -k {WORD}",
    "gitlab.accesstoken": WORD,
    "my.own.setting": WORD,
}


@pytest.mark.parametrize(
    "key",
    marked(
        SETTINGS,
        (
            f"url.https://example.invalid/x?private_token={WORD}.insteadOf",
            f"http.https://example.invalid/?sig={WORD}.sslVerify",
            "push.pushOption",
            "gc.recentObjectsHook",
        ),
        "Z1",
    ),
)
def test_no_value_with_a_secret_goes_out(machine, end, tmp_path, key):
    app = pushed(machine.work / "app")
    git(app, "config", key, SETTINGS[key])
    ended, saved, rows = end()
    after = restored(machine, tmp_path)
    assert MARK not in everything(after)
    assert ended and any(path == "Git settings" for path, _, _ in rows)
    kept = (after / "patches/workspace/app/.saved/git-config").read_text().lower()
    assert key.partition(".")[0].lower() in kept


def test_a_comment_of_the_settings(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    with (app / ".git/config").open("a") as config:
        config.write(f"# the password is {WORD}\n")
    ended, saved, rows = end()
    assert ended and MARK not in everything(restored(machine, tmp_path))
    assert any(path == "Git settings" for path, _, _ in rows)


@pytest.mark.xfail(strict=True, reason="known limit Z4: a file is judged by its name only")
def test_settings_in_a_file_that_the_settings_include(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    (app / ".git/more").write_text(f"[sendemail]\n\tsmtpPass = {WORD}\n")
    git(app, "config", "include.path", "more")
    ended, saved, rows = end()
    assert MARK not in everything(restored(machine, tmp_path))


# --- (3) what a remote is ---------------------------------------------------------------------------------------------


def address(kind, origin):
    return {
        "path": str(origin),
        "file": f"file://{origin}",
        "localhost": f"ssh://localhost{origin}",
        "::1": f"ssh://me@[::1]{origin}",
        "127.1": f"ssh://127.1{origin}",
        "host name": f"{socket.gethostname()}:{origin}",
        "own address": f"ssh://{(own_addresses() or ['127.0.0.1'])[0]}{origin}",
        "ssh alias": f"home:{origin}",
        "helper": f"ext::git-upload-pack {origin}",
        "git daemon": "git://localhost/a",
    }[kind]


def own_addresses():
    done = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
    return done.stdout.split()


@pytest.mark.parametrize(
    "kind",
    marked(
        ("path", "file", "localhost", "::1", "127.1", "host name", "own address", "ssh alias", "helper", "git daemon"),
        ("own address", "ssh alias"),
        "Z3",
    ),
)
def test_a_remote_on_this_machine_is_none(machine, end, tmp_path, kind):
    origin = repository(machine.work / "origin")
    (origin / ".env").write_text("odd " + WORD)
    git(origin, "add", ".env")
    git(origin, "commit", "-qm", "with")
    app = machine.work / "app"
    subprocess.run(["git", "clone", "-q", str(origin), str(app)], check=True)
    git(app, "remote", "set-url", "origin", address(kind, origin))
    (machine.home / ".ssh").mkdir()
    (machine.home / ".ssh/config").write_text("Host home\n  HostName localhost\n")
    ended, saved, rows = end()
    assert MARK not in everything(restored(machine, tmp_path))


# --- (4) clones below folders that are left out -----------------------------------------------------------------------


@pytest.mark.parametrize("where", ["venv", "tmp"])
@pytest.mark.parametrize("origin", marked(("gone", "there"), ("gone",), "Z2"))
def test_a_clone_of_a_folder_of_this_machine_can_not_be_made_again(machine, end, tmp_path, where, origin):
    """Its commits are on "origin", and origin was a folder here. Nothing outside of this machine has them."""
    source = repository(machine.work / "source")
    (source / "plan").write_text("a day of work")
    git(source, "add", "plan")
    git(source, "commit", "-qm", "plan")
    top = venv(machine.work / "app") if where == "venv" else Path(machine.places[2])
    top.mkdir(exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(source), str(top / "copy")], check=True)
    if origin == "gone":
        shutil.rmtree(source)
    ended, saved, rows = end()
    assert not ended or any("copy" in path or "source" in path for path in repos(saved)), rows


@pytest.mark.parametrize(
    "name",
    marked(
        ("notes", "hooks/pre-commit", "info/attributes", "info/exclude", "hooks/pre-push.sample"),
        ("info/exclude", "hooks/pre-push.sample"),
        "Z5",
    ),
)
def test_a_file_of_the_user_in_a_clean_clone(machine, end, name):
    clone = pushed(venv(machine.work / "app") / "lib")
    git(clone, "config", "remote.origin.url", "https://example.invalid/a.git")
    (clone / ".git" / name).parent.mkdir(exist_ok=True)
    (clone / ".git" / name).write_text("words of the user")
    ended, saved, rows = end()
    assert not ended or any(name in path for path in files(saved)), rows


def test_a_plain_clone_in_a_venv_stays_out_and_the_machine_ends(machine, end):
    clone = pushed(venv(machine.work / "app") / "lib")
    git(clone, "config", "remote.origin.url", "https://example.invalid/a.git")
    ended, saved, rows = end()
    assert ended and not repos(saved)


# --- a save of an earlier head ----------------------------------------------------------------------------------------


@pytest.mark.skipif("RV8_OLD" not in os.environ, reason="needs a save that an earlier program made")
def test_a_save_of_an_earlier_head_goes_on_and_comes_back(machine, end, tmp_path):
    shutil.copytree(os.environ["RV8_OLD"], machine.dest)
    listed = {k: tuple(v) for k, v in json.loads((machine.dest / "listing.json").read_text()).items()}
    (machine.dest / "listing.json").unlink()
    before = json.loads((machine.dest / "manifest.json").read_text())["snapshot"]
    first = restored(machine, tmp_path, "first")  # By its own restore.sh.
    assert listing(first / "workspace/app") == listed
    (machine.work / "more").write_text("work")
    ended, saved, rows = end()
    assert ended and "workspace/more" in files(saved)
    assert (restored(machine, tmp_path, "new") / "workspace/more").read_text() == "work"
    again = tmp_path / "again"
    subprocess.run([machine.dest / "restore.sh", again, before], check=True, capture_output=True)
    assert listing(again / "workspace/app") == listed
    print("RESTORED", len(listed), "files of", before[:12])
