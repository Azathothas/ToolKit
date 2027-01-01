# SPDX-License-Identifier: 0BSD
import json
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
    import pwd
    from dot_bridge import replace_left as files
    from dot_bridge.guest_kit.save_rules import OWN_HOME

    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (home / ".cache").mkdir()
    host = home / ".local/state/dot-bridge-cloud-worker/leases/env/host"
    host.parent.mkdir(parents=True)
    enrolled = ".local/state/dot-bridge-enrollments/0a/dispatched"  # Its name is another one on each guest.
    (home / enrolled).parent.mkdir(parents=True)
    for name in ("platform", ".config/mine", ".cache/no", "umlaut \u00fc", enrolled):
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
    chosen = [str(home / ".config/mine"), str(home / "umlaut \u00fc")]
    path = files.main("archive", "a" * 24, json.dumps(chosen[:1]), "first")
    assert files.main("archive", "a" * 24, json.dumps(chosen[1:]), "more") == path
    assert ["/" + n for n in tarfile.open(path).getnames()] == chosen and os.stat(path).st_mode & 0o777 == 0o600
    assert files.main("digests", json.dumps([str(home / "gone"), chosen[0]]))[str(home / "gone")] is None


def test_report_paths_can_be_saved_and_printed():
    from dot_bridge import compute_replace_left as left

    names = ["/data/x\udcff", "/data/y\nnext"]
    lines = left.short(dict(paths=names, more=0, home="/home/user"))
    assert all(line.isprintable() for line in lines)
    json.dumps(lines, ensure_ascii=False).encode("utf8")


def test_large_file_metadata_is_not_a_content_match(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_left as left

    files = {"/data/weights": "size:300000000:1"}

    def ask(manager, worker, verb, *args):
        if verb == "list":
            return dict(files=files, more=0, complete=True, home="/home/user")
        return files

    monkeypatch.setattr(left, "ask", ask)
    assert left.look(SimpleNamespace(home=tmp_path), "old", "new")["paths"] == list(files)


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


@pytest.mark.parametrize("added", ["", "ssh-ed25519 AAAAmine\n", "ssh-ed25519 AAAAmine me@pc\n"])
def test_two_guests_differ_in_the_keys_of_the_bridge_and_only_a_key_of_the_user_counts(tmp_path, monkeypatch, added):
    """The PC makes a new login key without a comment for each lease, so no two guests ever have the same file."""
    from types import SimpleNamespace
    from dot_bridge import compute_keys, replace_left as files
    from dot_bridge import compute_replace_left as left

    old, new = "env-" + "a" * 32, "env-" + "b" * 32
    manager, public = SimpleNamespace(home=tmp_path), {}
    for handle in (old, new):
        public[handle] = compute_keys.identity(tmp_path, handle)
        path = tmp_path / handle / ".ssh/authorized_keys"
        path.parent.mkdir(parents=True)
        path.write_text(f"ssh-ed25519 AAAA{handle[-1]} dot-bridge-guest\n{public[handle]}\n")
    assert public[old] != public[new] and len(public[old].split()) == 2
    with (tmp_path / old / ".ssh/authorized_keys").open("a") as file:
        file.write(added)

    def ask(manager, handle, verb, *args, **options):
        assert not any(key.split()[1] in arg for key in public.values() for arg in args)  # Hashes, never a key.
        own = json.loads(args[-1])
        value = files.digest(tmp_path / handle / ".ssh/authorized_keys", own)
        found = {"/home/user/.ssh/authorized_keys": value}
        return found if verb == "digests" else dict(files=found, more=0, complete=True, home="/home/user")

    monkeypatch.setattr(left, "ask", ask)
    assert bool(left.look(manager, old, new)["paths"]) == bool(added)
    # The user adds the whole old file to the new one, with the old keys of the bridge.
    with (tmp_path / new / ".ssh/authorized_keys").open("a") as file:
        file.write((tmp_path / old / ".ssh/authorized_keys").read_text())
    assert not left.look(manager, old, new)["paths"]


def test_a_lease_without_a_key_gets_none_by_the_look(tmp_path):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_left as left

    assert left.own_keys(SimpleNamespace(home=tmp_path), "env-" + "a" * 32, None) == [] == list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "name,one,two,mine",
    [
        (".ssh/config", "", "Include dot-bridge-group.conf\n", "Host mine\n"),
    ],
)
def test_what_each_machine_makes_for_itself_is_no_difference(tmp_path, name, one, two, mine):
    """The group's line stands only on the machine that is in the group now."""
    from dot_bridge import replace_left as files

    def content(folder, text):
        path = tmp_path / folder / name
        path.parent.mkdir(parents=True)
        path.write_text(text)
        return files.digest(path)

    assert content("one", one + "same\n") == content("two", two + "same\n")
    assert content("three", one + mine + "same\n") != content("four", two + "same\n")


def test_the_file_of_login_keys_is_looked_at():
    from dot_bridge import replace_left as files
    from dot_bridge.guest_kit.save_rules import OWN_HOME

    assert not [name for name in (*files.HOME, *OWN_HOME) if name.endswith("authorized_keys")]


@pytest.mark.skipif(sys.platform == "win32", reason="Linux lease")
def test_only_installed_link_files_are_omitted(tmp_path, monkeypatch):
    from pathlib import Path
    from dot_bridge import replace_left as files
    from dot_bridge.guest_kit import trust

    program = Path("/usr/local/lib/dot-bridge-link")
    unit = Path("/etc/systemd/system/dot-bridge-link.service")
    enable = unit.parent / "multi-user.target.wants" / unit.name
    paths = [program, unit, enable]
    monkeypatch.setattr(files, "changed", lambda *args: (paths, True))
    monkeypatch.setattr(files, "stopped", lambda home: ([], True))
    monkeypatch.setattr(files, "began", lambda *args: 0)
    original = files.digest
    monkeypatch.setattr(files, "digest", lambda p, own=(): original(tmp_path / p.relative_to("/"), own))
    for path, data in ((program, trust.LINK_PROGRAM), (unit, trust.LINK_UNIT)):
        local = tmp_path / path.relative_to("/")
        local.parent.mkdir(parents=True)
        local.write_bytes(data)
    link = tmp_path / enable.relative_to("/")
    link.parent.mkdir()
    link.symlink_to(unit)
    assert not files.main("list", "env")["files"]
    for path in (program, unit):
        (tmp_path / path.relative_to("/")).write_bytes(b"user edit")
    link.unlink()
    link.symlink_to("/other")
    assert set(files.main("list", "env")["files"]) == set(map(str, paths))


@pytest.mark.skipif(sys.platform == "win32", reason="Linux lease")
def test_machine_shaped_user_settings_count(tmp_path):
    from dot_bridge import replace_left as files

    path = tmp_path / "docker/key.json"
    path.parent.mkdir()
    path.write_bytes(b"user data")
    assert path in files.changed({tmp_path: (files.ETC, 0)}, 0, float("inf"))[0]
    path = tmp_path / "iscsi/initiatorname.iscsi"
    path.parent.mkdir()
    path.write_text("InitiatorName=iqn.2004-10.com.ubuntu:01:a1\n")
    first = files.digest(path)
    path.write_text("InitiatorName=iqn.2004-10.com.ubuntu:01:b2\n")
    assert files.digest(path) != first
