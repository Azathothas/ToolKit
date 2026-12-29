# SPDX-License-Identifier: 0BSD
import os
import sys
import tarfile

import pytest


def test_an_installed_program_never_hides_a_note():
    """Seen live: 4,500 files of a Python installation came first in the alphabet, and ~/notes.txt was cut off."""
    from pathlib import PurePosixPath
    from dot_bridge import replace_left as files

    home = PurePosixPath("/home/user")
    paths = [home / f".local/share/uv/f{n}" for n in range(3000)]
    paths += [home / "notes.txt", PurePosixPath("/etc/app.conf")]
    assert set(map(str, files.ranked(paths, home)[:2])) == {"/etc/app.conf", "/home/user/notes.txt"}


@pytest.mark.skipif(sys.platform == "win32", reason="Runs on a Linux lease")
def test_content_decides_and_the_archive_has_every_named_file(tmp_path, monkeypatch):
    import json
    import pwd
    from dot_bridge import replace_left as files
    from dot_bridge.guest_kit.save_rules import OWN_HOME

    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (home / ".cache").mkdir()
    host = home / ".local/state/dot-bridge-cloud-worker/leases/env/host"
    host.parent.mkdir(parents=True)
    for name in ("platform", ".config/mine", ".cache/no", "umlaut \u00fc"):
        (home / name).write_text(name)
    host.write_text("key")
    os.utime(home / "platform", (1, 1))
    owner = pwd.getpwuid(os.getuid())
    fake = pwd.struct_passwd((*owner[:5], str(home), owner.pw_shell))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: fake)
    monkeypatch.setattr(files, "OTHERS", ())
    monkeypatch.setattr(files, "began", lambda home, lease: 0)
    seen = files.main("list", "env", json.dumps(OWN_HOME))
    names = {n.removeprefix(str(home) + "/") for n in seen["files"] if n.startswith(str(home))}
    assert names == {"platform", ".config/mine", "umlaut \u00fc"} and seen["home"] == str(home)
    import json

    chosen = [str(home / ".config/mine"), str(home / "umlaut \u00fc")]
    path = files.main("archive", "a" * 24, json.dumps(chosen[:1]), "first")
    assert files.main("archive", "a" * 24, json.dumps(chosen[1:]), "more") == path
    assert ["/" + n for n in tarfile.open(path).getnames()] == chosen and os.stat(path).st_mode & 0o777 == 0o600
    assert files.main("digests", json.dumps([str(home / "gone"), chosen[0]]))[str(home / "gone")] is None


def test_report_paths_can_be_saved_and_printed():
    import json
    from dot_bridge import compute_replace_left as left

    names = ["/data/x\udcff", "/data/y\nnext"]
    lines = left.short(dict(paths=names, more=0, home="/home/user"))
    assert all(line.isprintable() for line in lines)
    json.dumps(lines, ensure_ascii=False).encode("utf8")


def test_large_file_metadata_is_not_a_content_match(monkeypatch):
    from dot_bridge import compute_replace_left as left

    files = {"/data/weights": "size:300000000:1"}

    def ask(manager, worker, verb, *args):
        if verb == "list":
            return dict(files=files, more=0, complete=True, home="/home/user")
        return files

    monkeypatch.setattr(left, "ask", ask)
    assert left.look(None, "old", "new")["paths"] == list(files)


@pytest.mark.skipif(sys.platform == "win32", reason="Linux lease")
def test_plain_lease_cannot_declare_its_unreadable_folder_empty(tmp_path, monkeypatch):
    from dot_bridge import replace_left as files

    monkeypatch.setattr(os, "getuid", lambda: tmp_path.stat().st_uid or 1000)
    monkeypatch.setattr(files.shutil, "which", lambda *a: None)

    def denied(root, onerror):
        onerror(PermissionError(13, "denied", str(root)))
        return []

    monkeypatch.setattr(os, "walk", denied)
    assert files.changed({tmp_path: ((), 0)}, 0, float("inf")) == ([], False)


@pytest.mark.parametrize("installed", [False, True])
def test_root_container_store_is_checked_even_without_user_store(monkeypatch, installed):
    from pathlib import Path
    from types import SimpleNamespace
    from dot_bridge import replace_left as files

    monkeypatch.setattr(files.shutil, "which", lambda tool: tool if installed and tool == "podman" else None)
    monkeypatch.setattr(Path, "is_dir", lambda path: path.as_posix() == "/var/lib/containers/storage")
    monkeypatch.setattr(files.os, "getuid", lambda: 0, raising=False)
    monkeypatch.setenv("SUDO_UID", "1000")

    def listing(argv, **kw):
        assert argv[0] == "podman"
        return SimpleNamespace(returncode=0, stdout="box (image)\n")

    monkeypatch.setattr(files.subprocess, "run", listing)
    names, complete = files.stopped(Path("/place"))
    assert (names, complete) == ((["box (image)"], True) if installed else ([], False))


def test_a_login_key_of_the_user_counts_and_the_key_of_the_bridge_does_not(tmp_path):
    """Each guest has a login key of its own there. Beside it a user can add keys, which no other machine has."""
    from dot_bridge import replace_left as files

    def key_file(name, *lines):
        path = tmp_path / name / ".ssh/authorized_keys"
        path.parent.mkdir(parents=True)
        path.write_text("".join(line + "\n" for line in lines))
        return files.digest(path)

    given = "ssh-ed25519 AAAApc user"
    one = key_file("one", "ssh-ed25519 AAAAone dot-bridge-guest", given)
    assert one == key_file("two", given, "", "ssh-ed25519 AAAAtwo dot-bridge-guest")
    assert one != key_file("three", "ssh-ed25519 AAAAone dot-bridge-guest", given, "ssh-ed25519 AAAAmine mine")


def test_the_file_of_login_keys_is_looked_at():
    from dot_bridge import replace_left as files
    from dot_bridge.guest_kit.save_rules import OWN_HOME

    assert not [name for name in (*files.HOME, *OWN_HOME) if name.endswith("authorized_keys")]
