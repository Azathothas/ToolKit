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
from test_rv_seventh import MARK, ORDINARY, SECRETS, lost
from test_rv_sixth import everything, files, listing, out, restored
from test_rv_third import end as end
from test_rv_third import pushed, repos, venv
from test_safe_stop import git, repository

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")
PW = MARK.decode()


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
    (app / name).write_text("x = " + PW)
    git(app, "add", name)
    out(app, "write-tree")
    git(app, "rm", "-q", "--cached", name)
    (app / name).unlink()
    ended, saved, rows = end()
    there = MARK in everything(restored(machine, tmp_path))
    assert (ended, there) == ((False, False) if name == ".env" else (True, True))


# --- (2) settings -----------------------------------------------------------------------------------------------------

URL = f"https://me:{PW}@example.invalid"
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
    "http.https://example.invalid/.extraHeader": f"X-Auth: {PW}",
    f"credential.{URL}.username": "me",
    f"lfs.{URL}/info/lfs.locksverify": "true",
    "remote.p.url": f"https://{PW}@example.invalid/a.git",
    "remote.q.url": f"ssh://me:{PW}@example.invalid/a.git",
    "remote.r.url": f"me:{PW}@example.invalid:a.git",
    "remote.s.url": f"https://me:a/{PW}@example.invalid/a.git",
    "remote.t.url": f"https://example.invalid/a.git?private_token={PW}",
    f"url.https://example.invalid/x?private_token={PW}.insteadOf": "https://example.invalid/",
    f"http.https://example.invalid/?sig={PW}.sslVerify": "true",
    "fetch.bundleURI": f"https://example.invalid/b?sig={PW}",
    "push.pushOption": f"ci.variable=DEPLOY_TOKEN={PW}",
    "sendemail.smtpPass": PW,
    "imap.pass": PW,
    "alias.up": f"!curl -u me:{PW} https://example.invalid",
    "filter.c.clean": f"openssl enc -pass pass:{PW}",
    "core.sshCommand": f"sshpass -p {PW} ssh",
    "core.askPass": f"echo {PW}",
    "gc.recentObjectsHook": f"list --key {PW}",
    "uploadpack.packObjectsHook": f"x {PW}",
    "diff.x.textconv": f"decode -k {PW}",
    "merge.x.driver": f"merge -k {PW}",
    "difftool.x.cmd": f"d -k {PW}",
    "gitlab.accesstoken": PW,
    "my.own.setting": PW,
}


@pytest.mark.parametrize(
    "key",
    list(SETTINGS),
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
        config.write(f"# the password is {PW}\n")
    ended, saved, rows = end()
    assert ended and MARK not in everything(restored(machine, tmp_path))
    assert any(path == "Git settings" for path, _, _ in rows)


def test_settings_in_a_file_that_the_settings_include(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    (app / ".git/more").write_text(f"[sendemail]\n\tsmtpPass = {PW}\n")
    git(app, "config", "include.path", "more")
    ended, saved, rows = end()
    after = restored(machine, tmp_path)
    assert ended and MARK not in everything(after)
    (included,) = (after / "patches/workspace/app/.saved").glob("git-config-include-*")
    assert b"sendemail.smtppass" in included.read_bytes()


@pytest.mark.parametrize("credentials", [False, True])
def test_nested_settings_in_the_work_folder(machine, end, tmp_path, credentials):
    app = pushed(machine.work / "app")
    (app / "more").write_text(f"# {PW}\n[user]\n\tname = Ordinary\n[sendemail]\n\tsmtpPass = {PW}\n")
    (app / ".git/inner").write_text("[include]\n\tpath = ../more\n")
    git(app, "config", "include.path", "inner")
    ended, saved, rows = end(*(["--include-credentials"] if credentials else []))
    after = restored(machine, tmp_path)
    assert ended and (MARK in everything(after)) == credentials
    assert b"Ordinary" in everything(after)


@pytest.mark.parametrize("through_external", [False, True])
def test_settings_of_a_dependency_clone_include_a_file_in_the_home(machine, end, tmp_path, through_external):
    clone = pushed(venv(machine.work / "app") / "lib")
    (machine.home / "extra-settings").write_text(f"[sendemail]\n\tsmtpPass = {PW}\n")
    include = "~/extra-settings"
    if through_external:
        outside = tmp_path / "outside-settings"
        outside.write_text(f"[include]\n\tpath = {include}\n")
        include = str(outside)
    git(clone, "config", "include.path", include)
    ended, saved, rows = end()
    assert ended and MARK not in everything(restored(machine, tmp_path))
    assert not repos(saved)


@pytest.mark.parametrize("pointer", ["", "gitdir: missing\n"])
def test_an_old_broken_gitfile_does_not_interrupt_a_save(machine, end, pointer):
    from test_compute_save import begin_lease

    old = Path(machine.places[2]) / "installed"
    old.mkdir(parents=True)
    (old / ".git").write_text(pointer)
    begin_lease(machine)
    (machine.work / "notes").write_text("work")
    ended, saved, rows = end()
    assert "workspace/notes" in files(saved)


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
    ["path", "file", "localhost", "::1", "127.1", "host name", "own address", "ssh alias", "helper", "git daemon"],
)
def test_a_remote_on_this_machine_is_none(machine, end, tmp_path, kind):
    origin = repository(machine.work / "origin")
    (origin / ".env").write_text("odd " + PW)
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
@pytest.mark.parametrize("origin", ["gone", "there"])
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
    ("notes", "hooks/pre-commit", "info/attributes", "info/exclude", "hooks/pre-push.sample"),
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


def test_included_settings_in_a_retained_dependency_worktree(machine, end, tmp_path):
    clone = pushed(venv(machine.work / "app") / "lib")
    (clone / "preferences").write_text("[user]\n\tname = Local preference\n")
    git(clone, "config", "include.path", "../preferences")
    ended, saved, rows = end()
    assert ended and repos(saved)
    assert b"Local preference" in everything(restored(machine, tmp_path))


def test_an_old_repository_with_a_cycle_still_saves_unrelated_work(machine):
    from test_compute_save import begin_lease

    installed = Path(machine.places[2]) / "installed"
    installed.parent.mkdir()
    repository(installed)
    (installed / ".git/more").write_text("[include]\n path = config\n")
    git(installed, "config", "include.path", "more")
    begin_lease(machine)
    (machine.work / "notes").write_text("only copy")
    code, report = machine.save()
    assert code == 0, report
    assert "workspace/notes" in files(json.loads((machine.dest / "manifest.json").read_bytes()))


@pytest.mark.parametrize("source", [".gitconfig", ".config/git/config", "damaged repository"])
def test_includes_outside_a_healthy_repository(machine, tmp_path, source):
    settings = machine.home / "preferences"
    settings.write_text(f"[user]\n name = Chosen name\n[sendemail]\n smtpPass = {PW}\n")
    if source == "damaged repository":
        app = pushed(machine.work / "app")
        git(app, "config", "include.path", str(settings))
        (app / ".git/index").write_bytes(b"broken")
    else:
        config = machine.home / source
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'[include]\n path = "{settings}"\n')
    machine.save()
    after = restored(machine, tmp_path)
    data = everything(after)
    assert MARK not in data and b"Chosen name" in data


def test_a_private_include_keeps_its_credential_omission(machine, end):
    app = pushed(machine.work / "app")
    path = app / ".git/credentials"
    path.write_text("[user]\n name = local\n")
    git(app, "config", "include.path", "credentials")
    ended, saved, rows = end()
    assert not ended
    assert (str(path), "credential", True) in rows


@pytest.mark.parametrize("preinstalled", [False, True])
@pytest.mark.parametrize("during_save", [False, True])
def test_an_edited_template_in_a_separate_dependency_store(
    machine, end, tmp_path, monkeypatch, preinstalled, during_save
):
    from test_compute_save import begin_lease

    parent = Path(machine.places[2]) if preinstalled else venv(machine.work / "app")
    clone = pushed(parent / "lib")
    store = tmp_path / "metadata"
    git(clone, "config", "core.worktree", str(clone))
    (clone / ".git").rename(store)
    (clone / ".git").write_text(f"gitdir: {store}\n")
    if preinstalled:
        begin_lease(machine)
    template = store / "info/exclude"
    if during_save:
        from dot_bridge import compute_save

        verify = compute_save.verify_repos

        def edit(*args):
            template.write_text("my generated files\n")
            return verify(*args)

        monkeypatch.setattr(compute_save, "verify_repos", edit)
        ended, _, rows = end()
        assert not ended and any(str(template) == path and partial for path, _, partial in rows)
        return
    template.write_text("my generated files\n")
    ended, saved, rows = end()
    assert ended and repos(saved)
    after = restored(machine, tmp_path)
    assert b"my generated files" in everything(after)
