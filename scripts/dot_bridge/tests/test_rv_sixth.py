# SPDX-License-Identifier: 0BSD
"""Sixth review of `compute save`: the folder of Git, objects that nothing reaches, the program over ssh, the restore."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_rv_third import end as end
from test_rv_third import pushed
from test_safe_stop import elsewhere, git

from dot_bridge import compute_checkpoint, compute_save

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")


def fault(*values, why, id=None):
    return pytest.param(*values, marks=pytest.mark.xfail(strict=True, reason="known fault " + why), id=id)


def files(saved):
    return {row["path"] for row in saved["files"]}


def out(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, input=data).stdout


def restored(machine, tmp_path, name="after"):
    folder = tmp_path / name
    folder.mkdir()
    subprocess.run([machine.dest / "restore.sh", folder], check=True, capture_output=True)
    return folder


def everything(folder):
    """All bytes that a save brought to the PC, as far as a reader can get them: files, and objects of repositories."""
    data = b""
    for path in folder.rglob("*"):
        if path.is_file() and not path.is_symlink():
            data += path.read_bytes()
        if path.name == "HEAD" and (path.parent / "objects").is_dir():
            data += subprocess.run(
                ["git", f"--git-dir={path.parent}", "cat-file", "--batch-all-objects", "--batch"], capture_output=True
            ).stdout
    return data


PW = "s3cr3tvalue"  # Put into each address, so that no line of this file holds a password.


# --- (1) the folder of Git --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param(f"url.https://me:{PW}@example.invalid/.insteadOf", "https://example.invalid/", id="insteadOf"),
        pytest.param(f"http.https://me:{PW}@example.invalid/.sslVerify", "true", id="http section"),
        pytest.param("credential.helper", "!f() { echo username=me; echo password=s3cr3tvalue; }; f", id="helper"),
        pytest.param("core.sshCommand", "sshpass -p s3cr3tvalue ssh", id="sshpass"),
        pytest.param("http.proxy", f"http://me:{PW}@proxy.invalid:3128", id="proxy"),
        pytest.param("remote.origin.url", f"https://me:{PW}@example.invalid/a.git", id="remote"),
        pytest.param("http.extraHeader", "X-Auth: s3cr3tvalue", id="header"),
    ],
)
@pytest.mark.parametrize("where", ["config", "config.worktree"])
def test_a_secret_in_a_git_setting_stays(machine, end, tmp_path, key, value, where):
    app = pushed(machine.work / "app")
    git(app, "config", "--file", str(app / ".git" / where), key, value)
    ended, saved, rows = end()
    assert b"s3cr3tvalue" not in everything(restored(machine, tmp_path)) and ended
    assert any(path == "Git settings" for path, _, _ in rows)


DRAFT = "Explain why the parser has to look ahead\n\nTwo hours of thinking went into this text.\n"


@pytest.mark.parametrize(
    "name",
    [
        "COMMIT_EDITMSG",
        "TAG_EDITMSG",
        "MERGE_MSG",
        "SQUASH_MSG",
        "EDIT_DESCRIPTION",
        "rr-cache/ab12/postimage",
        "info/attributes",
    ],
)
def test_words_of_the_user_in_the_folder_of_git(machine, end, tmp_path, name):
    """A commit that a hook refused leaves its message in COMMIT_EDITMSG only."""
    app = pushed(machine.work / "app")
    (app / ".git" / name).parent.mkdir(parents=True, exist_ok=True)
    (app / ".git" / name).write_text(DRAFT)
    ended, saved, rows = end()
    assert not ended or DRAFT.encode() in everything(restored(machine, tmp_path)) or any(name in p for p, _, _ in rows)


def test_a_comment_in_the_config(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    with (app / ".git/config").open("a") as config:
        config.write("# ask Kim before changing the mirror\n[mirror]\n\tlist = one\n")
    ended, saved, rows = end()
    assert any("comments of Git settings" in reason for _, reason, _ in rows)
    ended, saved, rows = end("--include-credentials")
    assert not ended or b"ask Kim" in everything(restored(machine, tmp_path))


@pytest.mark.parametrize("name", ["git-config", "git-config-worktree"])
def test_a_file_of_the_user_named_like_one_of_the_save(machine, end, name):
    app = pushed(machine.work / "app")
    git(app, "config", "alias.st", "status")
    git(app, "config", "--file", str(app / ".git/config.worktree"), "alias.co", "checkout")
    (app / ".git" / name).write_text("mine")
    ended, saved, rows = end()
    assert saved["repositories"], "nothing was saved"


def test_a_worktree_inside_the_folder_of_git(machine, end):
    app = pushed(machine.work / "app")
    git(app, "worktree", "add", "-q", "-b", "fix", str(app / ".git/wt/fix"))
    (app / ".git/wt/fix/a").write_text("work")
    ended, saved, rows = end()
    assert saved["repositories"], "nothing was saved"


def test_nothing_is_put_into_force(machine, end, tmp_path):
    mark, app = tmp_path / "ran", pushed(machine.work / "app")
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho ran >>'{mark}'\n")
    program.chmod(0o755)
    git(app, "config", "extensions.worktreeConfig", "true")
    git(app, "config", "--worktree", "core.fsmonitor", str(program))
    (tmp_path / "more").write_text(f"[core]\n\tfsmonitor = {program}\n\thooksPath = {tmp_path}\n")
    git(app, "config", "includeIf.gitdir:/.path", str(tmp_path / "more"))
    for name in ("post-checkout", "pre-commit.sample", "post-index-change"):
        (app / ".git/hooks").mkdir(exist_ok=True)
        (app / ".git/hooks" / name).write_text(program.read_text())
        (app / ".git/hooks" / name).chmod(0o755)
    (app / ".git/info").mkdir(exist_ok=True)
    (app / ".git/info/exclude").write_text("*.secret-plan\n")
    (app / ".git/info/attributes").write_text("* filter=evil\n")
    ended, saved, rows = end()
    mark.unlink(missing_ok=True)
    after = restored(machine, tmp_path)
    there = after / "workspace/app"
    subprocess.run(["git", "-C", there, "status"], check=True, capture_output=True)
    assert not mark.exists() and not list((there / ".git").glob("hooks/*"))
    assert not (there / ".git/info/attributes").exists()
    kept = after / "patches/workspace/app/.saved"
    assert (kept / "info/exclude").read_text() == "*.secret-plan\n" and (kept / "info/attributes").exists()
    assert (kept / "hooks/pre-commit.sample").exists() and (kept / "git-config").exists()
    assert not any(path.stat().st_mode & stat.S_IXUSR for path in kept.rglob("*") if path.is_file())


# --- (2) objects that nothing reaches ---------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["deleted", "changed", "same", "stash", "tree"])
@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_a_credential_that_was_staged_by_mistake(machine, end, tmp_path, how, fmt):
    app = machine.work / "app"
    app.mkdir()
    out(app, "init", "-q", "-b", "main", f"--object-format={fmt}")
    git(app, "config", "user.name", "me")
    git(app, "config", "user.email", "me@example.invalid")
    (app / "a").write_text("a")
    git(app, "add", "a")
    git(app, "commit", "-qm", "one")
    (app / ".env").write_text("TOKEN=s3cr3tvalue\n")
    notes = app / "notes"
    if how == "stash":
        try:
            git(app, "stash", "-u", "-q")
        except subprocess.CalledProcessError:
            # Git 2.43 says "Cannot save the current status" in any SHA-256 repository. It leaves every file where it
            # was, and a commit that nothing names. So this is work that is not committed, and the save has to keep it.
            assert fmt == "sha256" and (app / ".env").exists()
            notes.write_text("work of today")
        else:
            git(app, "stash", "drop", "-q")
            git(app, "reflog", "expire", "--expire=now", "--all")
    else:
        git(app, "add", ".env")
        if how == "tree":
            out(app, "write-tree")
        git(app, "rm", "-q", "--cached", ".env")
    if how in ("deleted", "tree"):
        (app / ".env").unlink()
    elif how == "changed":
        (app / ".env").write_text("TOKEN=another\n")
    ended, saved, rows = end()
    back = restored(machine, tmp_path)
    assert b"s3cr3tvalue" not in everything(back)
    if notes.exists():
        assert (back / "workspace/app/notes").read_text() == "work of today"


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_a_lost_object_comes_back(machine, end, tmp_path, fmt):
    app = machine.work / "app"
    app.mkdir()
    out(app, "init", "-q", "-b", "main", f"--object-format={fmt}")
    oid = out(app, "hash-object", "-w", "--stdin", data=b"work that was staged once").decode().strip()
    ended, saved, rows = end("--include-credentials")
    assert (
        ended
        and out(restored(machine, tmp_path) / "workspace/app", "cat-file", "-p", oid) == b"work that was staged once"
    )


def many(app, count, commits=0):
    feed = []
    for number in range(count):
        text = f"object {number}\n"
        feed.append(f"blob\ndata {len(text)}\n{text}\n")
    for number in range(commits):
        text = f"file {number}\n"
        feed.append(
            f"commit refs/heads/main\ncommitter me <me@example.invalid> {1700000000 + number} +0000\ndata 1\nx\n"
            f"M 100644 inline src/f{number % 50}\ndata {len(text)}\n{text}\n"
        )
    out(app, "fast-import", "--quiet", "--force", data="".join(feed).encode())


def test_five_hundred_thousand_lost_objects(machine, end):
    app = pushed(machine.work / "app")
    many(app, 500_000)
    began = time.monotonic()
    ended, saved, rows = end("--include-credentials")
    print("SPENT", round(time.monotonic() - began), "ENDED", ended)
    (row,) = [row for row in rows if "nothing reaches" in row[1]]
    left = next(row for row in saved["skipped"] if "nothing reaches" in row["reason"])
    assert left["files"] >= 480_000 and left["bytes"] > 5_000_000 and saved["repositories"][0]["unreached"]["bytes"]
    assert ended


@pytest.mark.parametrize("commits", [500, 2000])
def test_a_pushed_project_with_many_commits(machine, end, commits):
    app = machine.work / "app"
    app.mkdir()
    out(app, "init", "-q", "-b", "main")
    many(app, 0, commits)
    git(app, "reset", "-q", "--hard")
    git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(app)
    began = time.monotonic()
    ended, saved, rows = end()
    print("SPENT", commits, round(time.monotonic() - began), "ENDED", ended)
    assert ended, rows


@pytest.mark.parametrize("where", ["venv", "tmp"])
def test_a_note_in_the_folder_of_git_of_a_clean_clone(machine, end, where):
    """The clone is left out as "can be made again". Nothing makes this note again."""
    if where == "venv":
        (machine.work / "app/.venv").mkdir(parents=True)
        (machine.work / "app/.venv/pyvenv.cfg").write_text("home = /usr\n")
        (machine.work / "app/requirements.txt").write_text("x\n")
        clone = pushed(machine.work / "app/.venv/src/lib")
    else:
        clone = pushed(Path(machine.places[2]) / "clone")
    (clone / ".git/notes-of-mine").write_text("work")
    ended, saved, rows = end()
    assert not ended or any("notes-of-mine" in path for path in files(saved)), rows


def test_a_look_for_lost_objects_without_time(machine, end):
    app = pushed(machine.work / "app")
    out(app, "hash-object", "-w", "--stdin", data=b"lost")
    machine.instrument.program = "def late(*a): raise subprocess.TimeoutExpired('git', 1)\nCollection.unreached = late"
    ended, saved, rows = end()
    assert not ended and any("time limit" in reason and "nothing reaches" in reason for _, reason, _ in rows)


# --- (3) the program over the input of ssh ----------------------------------------------------------------------------


def program(*more):
    text = compute_save.collector() + "\nimport sys\nprint('END', sys.version_info[:2])"
    return compute_checkpoint.through_ssh(["python3", "-IB", "-c", text, *more], False)


def shell(tmp_path, argv, data, before=""):
    """As sshd does it: the login shell reads .bashrc, also for one command, and has the input of the connection."""
    import shlex

    (tmp_path / "rc").write_text(before + "\n")
    line = f". '{tmp_path / 'rc'}'; echo mark; {shlex.join(argv)}"
    return subprocess.run(["bash", "-c", line], input=data, capture_output=True, timeout=60)


@pytest.mark.parametrize(
    "before",
    [
        "",
        "echo Welcome",
        "printf 'no newline'",
        "stty -echo",
    ],
)
def test_a_login_file_beside_the_program(tmp_path, before):
    done = shell(tmp_path, *program(), before)
    assert done.returncode == 0 and b"END" in done.stdout, done.stderr[-300:]


@pytest.mark.parametrize("before", ["read -t 1 answer", "cat >/dev/null"])
def test_a_login_file_that_reads_the_program(tmp_path, before):
    """Nothing can give the bytes back. The program says it, and the save names the cause: see the next test."""
    done = shell(tmp_path, *program(), before)
    assert done.returncode == 1 and compute_checkpoint.NOT_WHOLE.encode() in done.stderr and b"END" not in done.stdout


def test_the_save_names_a_login_file_that_reads_the_program(machine):
    machine.instrument.program = f"sys.exit({compute_checkpoint.NOT_WHOLE!r})"
    code, receipt = machine.save()
    assert code == 1 and "~/.bashrc" in receipt["detail"] and "[ -t 0 ] || return" in receipt["detail"], receipt


@pytest.mark.parametrize("part", [0.0, 0.5, 0.999])
def test_a_program_that_breaks_in_the_middle_runs_nothing(tmp_path, part):
    argv, data = program()
    done = shell(tmp_path, argv, data[: int(len(data) * part)])
    assert done.returncode and b"END" not in done.stdout


def test_the_length_on_the_other_way():
    """The channel of the service takes the program as one argument, for a guest quoted once more."""
    import shlex

    text = compute_save.collector() + repr(compute_save.questions_of_the_look())
    lengths = len(text.encode()), len(shlex.quote(text).encode())
    print("LENGTH", lengths)
    assert max(lengths) < 131_071


# --- (5) the restore --------------------------------------------------------------------------------------------------


def listing(top):
    found = {}
    for folder, names, items in os.walk(top):
        names[:] = [name for name in names if name != ".git"]
        for name in [*items, *(n for n in names if os.path.islink(os.path.join(folder, n)))]:
            path = os.path.join(folder, name)
            place = os.path.relpath(path, top)
            if name == ".git":
                continue
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                found[place] = "link", os.readlink(path)
            else:
                found[place] = info.st_mode & 0o777, hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return found


def test_the_restore_is_the_source_file_by_file(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    (app / "src").mkdir()
    (app / "src/run.sh").write_text("#!/bin/sh\n")
    (app / "src/run.sh").chmod(0o755)
    (app / "crlf.txt").write_bytes(b"one\r\ntwo\n")
    (app / "empty").touch()
    (app / "link").symlink_to("src/run.sh")
    (app / ".gitattributes").write_text("*.txt text eol=lf\n")
    git(app, "add", "-A")
    git(app, "commit", "-qm", "all")
    (app / "src/run.sh").write_text("#!/bin/sh\nchanged\n")
    git(app, "rm", "-q", "a")
    (app / "new").write_text("untracked")
    (app / "sp ace").mkdir()
    (app / "sp ace/\u00fcn\u00ef.txt").write_text("x")
    git(app, "config", "alias.st", "status")
    (app / ".git/notes-of-mine").write_text("private")
    (machine.home / ".config/tool").mkdir(parents=True)
    (machine.home / ".config/tool/conf").write_text("x")
    (machine.shm / "scratch").write_text("x")
    subprocess.run(["git", "clone", "-q", "--bare", str(app), str(machine.work / "store.git")], check=True)
    (machine.work / "store.git/logs").mkdir()
    (machine.work / "store.git/logs/run.txt").write_text("mine")
    ended, saved, rows = end()
    after = restored(machine, tmp_path)
    before, now = listing(app), listing(after / "workspace/app")
    assert before == now
    assert out(app, "status", "--porcelain=v2") == out(after / "workspace/app", "status", "--porcelain=v2")
    assert out(app, "for-each-ref") == b"".join(
        line for line in out(after / "workspace/app", "for-each-ref").splitlines(True) if b"refs/rescue/" not in line
    )
    assert listing(machine.home / ".config") == listing(after / "home/.config")
    assert (after / "workspace/store.git/logs/run.txt").read_text() == "mine" and ended
    if keep := os.environ.get("RV6_KEEP"):
        subprocess.run(["cp", "-a", str(machine.dest), keep], check=True)
        Path(keep, "listing.json").write_text(json.dumps(now))
