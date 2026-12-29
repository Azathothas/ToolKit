# SPDX-License-Identifier: 0BSD
import os
import sys
import tarfile
from types import SimpleNamespace

import pytest


def test_an_installed_program_never_hides_a_note():
    """Seen live: 4,500 files of a Python installation came first in the alphabet, and ~/notes.txt was cut off."""
    from pathlib import PurePosixPath
    from dot_bridge import replace_left as files

    home = PurePosixPath("/home/agent")
    paths = [home / f".local/share/uv/f{n}" for n in range(3000)]
    paths += [home / "notes.txt", PurePosixPath("/etc/app.conf")]
    assert set(map(str, files.ranked(paths, home)[:2])) == {"/etc/app.conf", "/home/agent/notes.txt"}


@pytest.mark.skipif(sys.platform == "win32", reason="Runs on a Linux lease")
def test_content_decides_and_the_archive_has_every_named_file(tmp_path, monkeypatch):
    import pwd
    from dot_bridge import replace_left as files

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
    fake = SimpleNamespace(pw_dir=str(home), pw_uid=owner.pw_uid, pw_gid=owner.pw_gid)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: fake)
    monkeypatch.setattr(files, "OTHERS", ())
    monkeypatch.setattr(files, "began", lambda home, lease: 0)
    seen = files.main("list", "env")
    names = {n.removeprefix(str(home) + "/") for n in seen["files"] if n.startswith(str(home))}
    assert names == {"platform", ".config/mine", "umlaut \u00fc"} and seen["home"] == str(home)
    import json

    chosen = [str(home / ".config/mine"), str(home / "umlaut \u00fc")]
    path = files.main("archive", "a" * 24, json.dumps(chosen[:1]), "first")
    assert files.main("archive", "a" * 24, json.dumps(chosen[1:]), "more") == path
    assert ["/" + n for n in tarfile.open(path).getnames()] == chosen and os.stat(path).st_mode & 0o777 == 0o600
    assert files.main("digests", json.dumps([str(home / "gone"), chosen[0]]))[str(home / "gone")] is None
