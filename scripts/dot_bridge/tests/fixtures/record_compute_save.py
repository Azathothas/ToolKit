"""Regenerate compute-save.json on Linux with the package interpreter."""

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from dot_bridge.compute_unsaved import LOOK, LOOK_S
from dot_bridge.guest_kit import save_collect


def record(root):
    home, work, shm = (root / name for name in ("home", "workspace", "shm"))
    project = work / "project"
    project.mkdir(parents=True)
    home.mkdir()
    shm.mkdir()
    env = dict(
        os.environ,
        HOME=str(home),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="fixture",
        GIT_COMMITTER_NAME="fixture",
        GIT_AUTHOR_EMAIL="fixture@invalid",
        GIT_COMMITTER_EMAIL="fixture@invalid",
        GIT_AUTHOR_DATE="2001-01-01T00:00:00Z",
        GIT_COMMITTER_DATE="2001-01-01T00:00:00Z",
    )

    def git(*args):
        subprocess.run(["git", "-C", project, *args], check=True, env=env)

    git("init", "-q", "--template=", "-b", "main")
    tracked = project / "tracked"
    tracked.write_bytes(b"base\n")
    git("add", ".")
    git("commit", "-qm", "base")
    tracked.write_bytes(b"staged\n")
    git("add", "tracked")
    tracked.write_bytes(b"working\n")
    names = ["note", "two\nlines", "a:b", "final.", "CON", "case", "CASE", os.fsdecode(b"raw-\xff")]
    for name in names:
        (home / name).write_bytes(os.fsencode(name))
    (home / "shortcut").symlink_to(names[-1])
    long_dir = work / ("long-" * 30) / ("deep-" * 30)
    long_dir.mkdir(parents=True)
    (long_dir / "leaf").write_bytes(b"long path")
    output = {"objects": {}, "answers": {}}
    for choice, include in (("default", False), ("credentials", True)):
        if include:
            (home / ".env").write_bytes(b"fixture private bytes")
        stage = root / choice
        program = Path(save_collect.__file__).read_text(encoding="utf-8")
        program += f"\nprepare(Path({str(stage)!r}), {LOOK!r}, {include!r})"
        result = subprocess.run(
            [sys.executable, "-IB", "-c", program, "[]", str(LOOK_S), "fixture", str(work), str(shm)],
            env=env,
            check=True,
            capture_output=True,
        )
        raw = (stage / "manifest").read_bytes()
        assert json.loads(result.stdout) == {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        # Remove only the generating PC's temporary prefix from the recorded Linux paths.
        inventory = json.loads(raw)
        inventory["roots"] = [p.removeprefix(str(root)) for p in inventory["roots"]]
        for item in inventory["skipped"]:
            item["path"] = item["path"].removeprefix(str(root))
        inventory["files"].sort(key=lambda item: item["path"])
        output["answers"][choice] = inventory
        for path in stage.iterdir():
            if len(path.name) == 64:
                output["objects"][path.name] = base64.b64encode(path.read_bytes()).decode("ascii")
    return output


if __name__ == "__main__":
    if not sys.platform.startswith("linux"):
        sys.exit("Regenerate this fixture with the real lease collector on Linux.")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as folder:
        answer = record(Path(folder))
    Path(__file__).with_name("compute-save.json").write_bytes(
        (json.dumps(answer, indent=2, sort_keys=True) + "\n").encode()
    )
